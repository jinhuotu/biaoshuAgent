"""OpenAI 兼容 Chat Completions 客户端。

配置只来自「模型管理」表，不读 .env 的 LLM_*。
支持标准 tool_calls，以及豆包等模型把工具调用写成 DSML 正文的情况。
"""

from __future__ import annotations

import asyncio as asyncio  # 兼容既有连接重试测试的 sleep 替身
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from api.services.ai.tool_call_text import (
    looks_like_dsml,
    normalize_dsml_delimiters,
    parse_tool_calls_from_content,
    strip_tool_call_markup,
)
from api.services.models import transport
from api.services.models.urls import normalize_api_base
from common.errors import AppError, ErrorCode
from common.logging import get_logger

logger = get_logger(__name__)
_http_client = transport.http_client
_http_error_message = transport.http_error_message

_DEFAULT_MAX_TOKENS = 8192
_REASONING_MAX_TOKENS = 16384


def _is_reasoning_model(name: str) -> bool:
    n = (name or "").lower()
    if "reasoner" in n:
        return True
    if "deepseek" in n and "r1" in n:
        return True
    return False


def _looks_like_jsonish(text: str) -> bool:
    s = text or ""
    return "{" in s and "}" in s


def _prefer_json_text(content: str, reason: str) -> str:
    """R1 常把 JSON 放在 reasoning_content，content 只是「好的」或截断思考。"""
    content = (content or "").strip()
    reason = (reason or "").strip()
    if not reason:
        return content
    if not content:
        return reason
    content_json = _looks_like_jsonish(content)
    reason_json = _looks_like_jsonish(reason)
    if reason_json and not content_json:
        return reason
    if content_json and not reason_json:
        return content
    return f"{content}\n{reason}"


def _choice_piece_text(choice: dict[str, Any]) -> tuple[str, str]:
    """流式/非流式 chunk：正文 vs 思考链。DeepSeek-R1 常把答案放在 reasoning_content。"""
    delta = choice.get("delta")
    message = choice.get("message")
    content = ""
    reason = ""
    for src in (delta, message):
        if not isinstance(src, dict):
            continue
        raw = src.get("content")
        if raw is None:
            raw = src.get("text")
        if isinstance(raw, str) and raw:
            content += raw
        for key in ("reasoning_content", "reasoning"):
            piece = src.get(key)
            if isinstance(piece, str) and piece:
                reason += piece
    return content, reason


def _status_error_message(status_code: int, body: str) -> str:
    text = (body or "")[:400]
    lowered = text.lower()
    if status_code in {401, 403} or "unauthorized" in lowered:
        return "模型接口鉴权失败，请检查「模型管理」中的 API Key"
    if "either 'text' or 'image'" in lowered or "not both" in lowered:
        return (
            "当前接口把请求当成文生图：不能同时传文字和图片。"
            "请把读图/LLM 节点改用 Qwen 等多模态视觉对话模型，不要用 wan2.7-image-pro。"
        )
    return f"LLM request failed ({status_code}): {text[:300]}"


def _message_from_response(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            return message
    raise AppError(ErrorCode.INTERNAL, "模型未返回有效消息", status_code=502)


def _standard_tool_calls(raw: Any) -> list[dict[str, Any]]:
    """兼容 JSON 字符串与对象，避免下游把损坏的参数当作无参调用执行。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AppError(ErrorCode.INTERNAL, "模型工具调用列表无效", status_code=502)
    calls = []
    for call in raw:
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            raise AppError(ErrorCode.INTERNAL, "模型工具调用格式无效", status_code=502)
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            raise AppError(ErrorCode.INTERNAL, "模型工具调用缺少有效名称", status_code=502)
        original = fn.get("arguments")
        try:
            if original is None or original == "":
                args = {}
            else:
                args = json.loads(original) if isinstance(original, str) else original
            if not isinstance(args, dict):
                raise ValueError
            # 序列化校验嵌套数值，回传模型时仍保留原 JSON 的空格、转义等细节。
            encoded = json.dumps(args, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise AppError(
                ErrorCode.INTERNAL, "模型工具参数应为 JSON 对象", status_code=502
            ) from exc
        arguments = original if isinstance(original, str) and original else encoded
        calls.append({"id": str(call.get("id") or ""), "name": name, "arguments": arguments})
    return calls


async def _stream_choices(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """只接受明确结束的回答。部分兼容服务只给 finish_reason，不发送 [DONE]。"""
    if "application/json" in response.headers.get("content-type", ""):
        await response.aread()
        data = transport.response_object(response, service="模型")
        yield {"message": _message_from_response(data)}
        return

    finished = False
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            return
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise AppError(
                ErrorCode.INTERNAL, "模型返回的流式数据格式无效", status_code=502
            ) from exc
        if not isinstance(obj, dict) or obj.get("error"):
            raise AppError(ErrorCode.INTERNAL, "模型流式响应报错，请检查模型服务", status_code=502)
        choices = obj.get("choices")
        if not choices:
            # 计费用量、心跳等事件没有正文。
            continue
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise AppError(ErrorCode.INTERNAL, "模型返回的流式消息格式无效", status_code=502)
        choice = choices[0]
        if choice.get("finish_reason"):
            finished = True
        yield choice
    if not finished:
        raise AppError(ErrorCode.INTERNAL, "模型响应中断，未收到结束标记", status_code=502)


class LLMClient:
    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        temperature: float | None = None,
        timeout_seconds: float = 120.0,
        mode: str = "fast",
    ) -> None:
        self.api_base = normalize_api_base(api_base)
        self.api_key = (api_key or "").strip()
        self.fixed_model = model
        self.fixed_temperature = temperature
        self.timeout_seconds = float(timeout_seconds or 120.0)
        self.default_mode = mode
        if not self.api_base or not self.fixed_model:
            raise AppError(
                ErrorCode.INTERNAL,
                "LLM not configured: 请在「模型管理」中配置并启用对话模型",
                status_code=503,
            )

    def _headers(self) -> dict[str, str]:
        return transport.model_headers(self.api_key)

    def _model(self, mode: str) -> str:
        _ = mode
        return self.fixed_model

    def _temperature(self, mode: str) -> float:
        _ = mode
        if self.fixed_temperature is not None:
            return float(self.fixed_temperature)
        return 0.6 if self.default_mode != "deep" else 0.4

    def _http_timeout(self) -> httpx.Timeout:
        """流式时 read 是「两段数据间隔」；连接失败应尽快报错。"""
        read = max(30.0, float(self.timeout_seconds or 120.0))
        return transport.model_timeout(read)

    def _apply_generation_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = (self.fixed_model or "").lower()
        payload.setdefault(
            "max_tokens",
            _REASONING_MAX_TOKENS if _is_reasoning_model(name) else _DEFAULT_MAX_TOKENS,
        )
        if "qwen" in name or _is_reasoning_model(name):
            # 关闭默认思考选项，为结构化输出预留足够的生成额度。
            payload["enable_thinking"] = False
            payload["chat_template_kwargs"] = {
                "enable_thinking": False,
                "thinking": False,
            }
            payload["thinking"] = {"type": "disabled"}
        return payload

    @staticmethod
    def _has_thinking_options(payload: dict[str, Any]) -> bool:
        return any(
            key in payload for key in ("enable_thinking", "chat_template_kwargs", "thinking")
        )

    @staticmethod
    def _drop_thinking_options(payload: dict[str, Any]) -> dict[str, Any]:
        payload.pop("enable_thinking", None)
        payload.pop("chat_template_kwargs", None)
        payload.pop("thinking", None)
        return payload

    def _chat_payload(
        self,
        messages: list[dict[str, Any]],
        *,
        mode: str,
        stream: bool,
        response_format: dict | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        model = self._model(mode)
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self._temperature(mode),
            "stream": stream,
        }
        if response_format is not None:
            payload["response_format"] = response_format
            # 部分 DeepSeek 型号的名称不含 reasoner 或 r1，结构化提取仍需关闭思考。
            if "deepseek" in model.lower():
                payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        logger.info(
            "llm request model=%s mode=%s stream=%s tools=%s", model, mode, stream, len(tools or [])
        )
        return self._apply_generation_options(payload)

    @asynccontextmanager
    async def _chat_response(self, payload: dict[str, Any]) -> AsyncIterator[httpx.Response]:
        """SSE 与 MCP 的非流式对话使用相同的网关兼容策略。只在读取正文前回退一次。"""
        url = f"{self.api_base}/chat/completions"
        timeout = self._http_timeout()
        with transport.translate_http_errors(timeout, api_base=self.api_base):
            async with _http_client(timeout=timeout) as client:
                for attempt in range(2):
                    async with client.stream(
                        "POST", url, headers=self._headers(), json=payload
                    ) as resp:
                        if resp.is_success:
                            yield resp
                            return
                        await resp.aread()
                        if (
                            attempt == 0
                            and resp.status_code == 400
                            and self._has_thinking_options(payload)
                        ):
                            logger.warning(
                                "llm retry without thinking options model=%s", self.fixed_model
                            )
                            payload = self._drop_thinking_options(payload)
                            continue
                        body = resp.text
                        if self.api_key:
                            body = body.replace(self.api_key, "***")
                        raise AppError(
                            ErrorCode.INTERNAL,
                            _status_error_message(resp.status_code, body),
                            status_code=502,
                        )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        mode: str = "fast",
        response_format: dict | None = None,
    ) -> AsyncIterator[str]:
        """SSE 流式输出纯文本 delta；内联 DSML 工具标记会被剥离。"""
        payload = self._chat_payload(
            messages, mode=mode, stream=True, response_format=response_format
        )
        buf = ""
        reason_buf: list[str] = []
        had_content = False
        async with self._chat_response(payload) as response:
            async for choice in _stream_choices(response):
                content, reason = _choice_piece_text(choice)
                if content:
                    had_content = True
                    buf += content
                    if looks_like_dsml(buf):
                        if "</|DSML|tool_calls>" not in normalize_dsml_delimiters(buf):
                            continue
                        cleaned = strip_tool_call_markup(buf)
                        if cleaned:
                            yield cleaned
                    else:
                        yield content
                    buf = ""
                elif reason and not had_content:
                    reason_buf.append(reason)
        if buf.strip():
            cleaned = strip_tool_call_markup(buf)
            if cleaned:
                yield cleaned
        if not had_content and (reason_text := "".join(reason_buf).strip()):
            yield reason_text

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        mode: str = "fast",
        response_format: dict | None = None,
    ) -> str:
        """工作流读图/出 JSON 走流式，避免思考模型长时间零输出触发整段超时。"""
        parts: list[str] = []
        async for text in self.stream_chat(messages, mode=mode, response_format=response_format):
            if text:
                parts.append(text)
        text = "".join(parts)
        if text.strip():
            return text
        logger.warning("llm stream empty, falling back to non-stream complete")
        result = await self.complete_message(messages, mode=mode, response_format=response_format)
        fallback = str(result.get("content") or "").strip()
        if fallback:
            return fallback
        return str(result.get("reasoning") or "")

    async def generate_image(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
    ) -> tuple[str, bytes]:
        """OpenAI 兼容 /images/generations；返回 (mime, bytes)。"""
        url = f"{self.api_base}/images/generations"
        payload: dict[str, Any] = {
            "model": self.fixed_model,
            "prompt": (prompt or "").strip() or "image",
            "n": 1,
            "size": size,
            "response_format": "b64_json",
        }
        timeout = transport.model_timeout(self.timeout_seconds)
        with transport.translate_http_errors(timeout, api_base=self.api_base, service="文生图"):
            async with _http_client(timeout=timeout) as client:
                resp = await client.post(url, headers=self._headers(), json=payload)
                if not resp.is_success:
                    raise AppError(
                        ErrorCode.INTERNAL, f"文生图失败 ({resp.status_code})", status_code=502
                    )
                data = transport.response_object(resp, service="文生图")

        items = data.get("data") if isinstance(data, dict) else None
        first = items[0] if isinstance(items, list) and items else {}
        if not isinstance(first, dict):
            raise AppError(ErrorCode.INTERNAL, "文生图未返回图片", status_code=502)
        b64 = str(first.get("b64_json") or first.get("b64Json") or "").strip()
        if b64:
            try:
                raw = base64.b64decode(b64, validate=False)
            except Exception as exc:  # noqa: BLE001
                raise AppError(ErrorCode.INTERNAL, "文生图 Base64 无效", status_code=502) from exc
            if not raw:
                raise AppError(ErrorCode.INTERNAL, "文生图内容为空", status_code=502)
            return "image/png", raw
        img_url = str(first.get("url") or "").strip()
        if img_url.startswith("data:") and "," in img_url:
            header, payload_b64 = img_url.split(",", 1)
            mime = "image/png"
            if ";base64" in header:
                mime = header[5:].split(";", 1)[0].strip() or mime
            try:
                raw = base64.b64decode("".join(payload_b64.split()), validate=False)
            except Exception as exc:  # noqa: BLE001
                raise AppError(ErrorCode.INTERNAL, "文生图 data URL 无效", status_code=502) from exc
            return mime, raw
        if img_url.startswith("http://") or img_url.startswith("https://"):
            try:
                async with _http_client(timeout=timeout) as client:
                    fetched = await client.get(img_url)
                    fetched.raise_for_status()
            except httpx.HTTPError as exc:
                raise AppError(ErrorCode.INTERNAL, "下载生成图片失败", status_code=502) from exc
            ctype = str(fetched.headers.get("content-type") or "image/png").split(";")[0]
            mime = ctype.strip() if ctype.startswith("image/") else "image/png"
            return mime, fetched.content
        raise AppError(ErrorCode.INTERNAL, "文生图未返回可用图片数据", status_code=502)

    async def complete_message(
        self,
        messages: list[dict[str, Any]],
        *,
        mode: str = "fast",
        tools: list[dict[str, Any]] | None = None,
        response_format: dict | None = None,
    ) -> dict[str, Any]:
        """非流式补全，供 MCP 提取工具调用，或供空流式结果回退。"""
        payload = self._chat_payload(
            messages, mode=mode, stream=False, tools=tools, response_format=response_format
        )
        async with self._chat_response(payload) as response:
            await response.aread()
            data = transport.response_object(response, service="模型")
        message = _message_from_response(data)
        content, reason = _choice_piece_text({"message": message})
        content = _prefer_json_text(content, reason)
        tool_calls = _standard_tool_calls(message.get("tool_calls"))

        # 部分模型（如豆包）把工具调用写成 DSML 文本而非标准 tool_calls
        if content and (not tool_calls or looks_like_dsml(content)):
            cleaned, parsed = parse_tool_calls_from_content(content)
            if parsed:
                logger.info(
                    "llm parsed %s inline tool call(s) from content (DSML/XML)",
                    len(parsed),
                )
                if not tool_calls:
                    tool_calls = parsed
                content = cleaned
            else:
                content = strip_tool_call_markup(content)

        return {
            "content": content,
            "reasoning": reason,
            "tool_calls": tool_calls,
        }
