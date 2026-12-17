"""模型服务共用的 HTTP 连接、超时与错误转换。业务重试由各调用方决定。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from api.services.models.urls import is_loopback_api_base
from common.errors import AppError, ErrorCode
from common.logging import get_logger

logger = get_logger(__name__)
_CONNECT_DELAYS = (0.5, 1.0)


class _ConnectRetryTransport(httpx.AsyncHTTPTransport):
    """只重试连接建立失败。读取超时、响应错误、任务取消都不能重放生成或工具调用。"""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for delay in _CONNECT_DELAYS:
            try:
                return await super().handle_async_request(request)
            except (httpx.ConnectTimeout, httpx.ConnectError):
                logger.warning(
                    "model connect failed host=%s retry_in=%.1fs", request.url.host, delay
                )
                await asyncio.sleep(delay)
        return await super().handle_async_request(request)


def http_client(**kwargs: Any) -> httpx.AsyncClient:
    """内网模型默认直连，避免本机系统代理劫持内网请求。"""
    kwargs.setdefault("trust_env", False)
    if "transport" not in kwargs:
        kwargs["transport"] = _ConnectRetryTransport(trust_env=kwargs["trust_env"])
    return httpx.AsyncClient(**kwargs)


def model_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def model_timeout(seconds: float) -> httpx.Timeout:
    """读取超时指相邻两次接收数据之间的等待时间。"""
    return httpx.Timeout(
        connect=min(seconds, 20.0), pool=min(seconds, 20.0), write=min(seconds, 60.0), read=seconds
    )


def http_error_message(exc: BaseException, *, api_base: str = "") -> str:
    detail = (str(exc) or "").strip() or type(exc).__name__
    lowered = detail.lower()
    if "getaddrinfo" in lowered or "name or service not known" in lowered:
        return (
            "无法解析 API 地址（DNS 失败）。请检查「模型管理」里的 API Base："
            "不要写成 https://https://，应填 OpenAI 兼容根路径"
            "（例如 https://xxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1）"
        )
    if "nodename nor servname" in lowered or "failed to resolve" in lowered:
        return "无法解析 API 地址，请检查 API Base 是否填写正确"
    if (
        "all connection attempts failed" in lowered
        or "connection refused" in lowered
        or "connecterror" in lowered
        or "errno 111" in lowered
        or "errno 10061" in lowered
    ):
        if is_loopback_api_base(api_base):
            return (
                "无法连接到模型服务。当前 API Base 使用 127.0.0.1/localhost，"
                "只指向运行本系统 API 的这台电脑。"
                "若算力在局域网另一台机器，请改成 http://<那台机器的IP>:<端口>/v1，"
                "并确认推理服务监听 0.0.0.0。"
            )
        return (
            "无法连接到模型服务（连接被拒绝或不可达）。"
            "请检查「模型管理」中的 API Base：IP/端口是否正确、推理进程是否已启动、"
            "是否监听 0.0.0.0，以及防火墙是否放行该端口。"
        )
    return f"模型请求失败：{type(exc).__name__}"


@contextmanager
def translate_http_errors(
    timeout: httpx.Timeout, *, api_base: str, service: str = "模型"
) -> Iterator[None]:
    """统一业务状态码，区分连接未建立和请求发出后超时。"""
    try:
        yield
    except httpx.ConnectTimeout as exc:
        msg = f"连接{service}服务超时（单次建立连接超过{timeout.connect or 20:g}秒）"
        raise AppError(ErrorCode.INTERNAL, msg, status_code=503) from exc
    except httpx.PoolTimeout as exc:
        raise AppError(
            ErrorCode.INTERNAL, f"等待{service}连接超时，请稍后重试", status_code=503
        ) from exc
    except httpx.TimeoutException as exc:
        seconds = timeout.write if isinstance(exc, httpx.WriteTimeout) else timeout.read
        raise AppError(
            ErrorCode.INTERNAL, f"{service}请求超时（{seconds or 0:g}s）", status_code=504
        ) from exc
    except httpx.HTTPError as exc:
        raise AppError(
            ErrorCode.INTERNAL, http_error_message(exc, api_base=api_base), status_code=502
        ) from exc


def response_object(response: httpx.Response, *, service: str) -> dict[str, Any]:
    """部分兼容网关即便 HTTP 成功也会返回错误对象或非 JSON 页面。"""
    try:
        obj = response.json()
    except ValueError as exc:
        raise AppError(
            ErrorCode.INTERNAL, f"{service}接口未返回有效 JSON", status_code=502
        ) from exc
    if not isinstance(obj, dict) or obj.get("error"):
        raise AppError(
            ErrorCode.INTERNAL, f"{service}接口返回异常，请检查模型服务", status_code=502
        )
    return obj
