"""聊天 SSE 生命周期。模型负责生成，只有完整的最终答复可以进入会话历史。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
from starlette.requests import Request

from api.services.ai.chat_context import ChatTurn, Event
from api.services.ai.llm import LLMClient
from common.errors import AppError, ErrorCode
from common.logging import get_logger
from common.redis_tools import SessionLock

logger = get_logger(__name__)


def _event(name: str, **payload: Any) -> Event:
    return {"event": name, "data": json.dumps(payload, ensure_ascii=False)}


async def _renew(lock: SessionLock, session_id: str) -> None:
    interval = float(lock.ttl or 300) / 3
    while True:
        await asyncio.sleep(interval)
        if not await lock.renew():
            logger.warning("chat session lock renew failed session=%s", session_id)
            return


@asynccontextmanager
async def _session_scope(
    manager: AbstractAsyncContextManager[SessionLock], session_id: str
) -> AsyncIterator[asyncio.Task[None]]:
    """断线时 SSE 会取消请求。只释放自己持有的锁，等待锁期间取消不会影响其他请求。"""
    stack = AsyncExitStack()
    try:
        lock = await stack.enter_async_context(manager)
        renewal = asyncio.create_task(_renew(lock, session_id))
        try:
            yield renewal
        finally:
            renewal.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(renewal, return_exceptions=True)
    finally:
        # AnyIO 在断线后会反复取消 await。保护带 token 的 Redis 解锁操作。
        with anyio.CancelScope(shield=True):
            try:
                await stack.aclose()
            except Exception:
                # Redis 故障时由 TTL 兜底，已保存的回复不应因解锁失败提示用户重发。
                logger.exception("chat session lock release failed session=%s", session_id)


async def _disconnected(request: Request, renewal: asyncio.Task[None]) -> bool:
    if await request.is_disconnected():
        return True
    if renewal.done():
        raise AppError(ErrorCode.CONFLICT, "会话生成锁已失效，请重新提问", status_code=409)
    return False


def _final_content(event: Event) -> str:
    try:
        payload = json.loads(event["data"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError(ErrorCode.INTERNAL, "模型回复格式异常，请重试") from exc
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise AppError(ErrorCode.INTERNAL, "模型未返回完整回复，请重试")
    return content


async def _model_events(turn: ChatTurn, client: LLMClient) -> AsyncIterator[Event]:
    options = turn.bindings
    return turn.providers.run_model(
        turn.db,
        client=client,
        llm_messages=await turn.model_messages(),
        mode=options["mode"],
        session=turn.session,
        user_id=turn.user.id,
        kb_ids=turn.kb_ids,
        chunks=turn.chunks,
        tools_enabled=options["toolsEnabled"] and not turn.automatic,
        allowed_tool_ids=options["allowedToolIds"],
    )


def _done(turn: ChatTurn, title: str | None) -> Event:
    payload: dict[str, Any] = {"ok": True, "sessionId": turn.session.public_id}
    if title:
        payload["title"] = title
    if agent_id := turn.bindings["agentId"]:
        payload["agentId"] = agent_id
    return _event("done", **payload)


async def chat_events(
    turn: ChatTurn,
    request: Request,
    manager: AbstractAsyncContextManager[SessionLock],
    client: LLMClient | None,
) -> AsyncGenerator[Event, None]:
    """refs → delta/tool → 唯一的 done 或 error。取消和断线不补发终止事件。"""
    try:
        async with _session_scope(manager, turn.session.public_id) as renewal:
            await turn.prepare()
            yield _event("refs", **turn.references())
            if await _disconnected(request, renewal):
                return

            error = None
            answer = turn.notice
            if answer:
                yield _event("delta", text=answer)
            else:
                if client is None:
                    client = await turn.providers.build_client(
                        turn.db, turn.bindings["mode"], model_id=turn.bindings["modelId"]
                    )
                upstream = await _model_events(turn, client)
                try:
                    async for item in upstream:
                        if await _disconnected(request, renewal):
                            return
                        kind = item.get("event")
                        if kind == "__final__":
                            answer = _final_content(item)
                            continue
                        # tool 事件里的单次调用错误可由模型继续处理。顶层 error 终止整轮。
                        if kind == "error":
                            error = item
                            break
                        yield item
                finally:
                    if close := getattr(upstream, "aclose", None):
                        with anyio.CancelScope(shield=True):
                            await close()

            if await _disconnected(request, renewal):
                return
            if error is None:
                if not answer:
                    raise AppError(ErrorCode.INTERNAL, "模型未返回完整回复，请重试")
                title = await turn.save_answer(answer, getattr(client, "fixed_model", None))
                terminal = _done(turn, title)
            else:
                terminal = error
        yield terminal
    except AppError as exc:
        yield _event("error", msg=exc.msg, code=exc.code)
    except Exception:
        logger.exception("ai chat failed")
        yield _event("error", msg="对话处理失败，请稍后重试")
