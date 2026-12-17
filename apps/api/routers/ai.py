"""AI 对话与会话路由。

在开启 SSE 前检查请求与当前用户权限。传 agentId 时以智能体配置覆盖模式、提示词、
知识库和工具白名单。聊天上下文见 chat_context，流式事件和锁的生命周期见 chat_stream。
"""

from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask

from api.deps import CurrentUser, DbSession
from api.services.ai import memory as memory_svc  # noqa: F401 - 兼容已有路由集成测试
from api.services.ai import sessions as sessions_svc
from api.services.ai.chat_context import ChatBindings, ChatProviders, ChatTurn
from api.services.ai.chat_images import decode_chat_images
from api.services.ai.chat_stream import chat_events
from api.services.ai.kb_originals import load_tender_original_blobs
from api.services.ai.knowledge_routing import resolve_knowledge_route
from api.services.knowledge import access as kb_access
from api.services.knowledge.ingest import search_chunks
from api.services.mcp.runtime import run_chat_with_mcp
from api.services.models.runtime import build_llm_client
from common.errors import AppError, ErrorCode
from common.logging import get_logger
from common.redis_tools import (
    check_sliding_rate_limit,
    force_release_session_lock,
    session_lock,
)
from common.response import ok

router = APIRouter(prefix="/ai", tags=["ai"])
logger = get_logger(__name__)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system", "tool"] = "user"
    content: str


class ChatImageIn(BaseModel):
    mimeType: str = Field(default="image/jpeg", max_length=128)
    data: str = Field(min_length=8)
    fileName: str | None = Field(default=None, max_length=200)


class ChatRequest(BaseModel):
    """优先 content + sessionId；messages 仅兼容旧客户端（取最后一条 user）。"""

    content: str | None = Field(default=None, max_length=20000)
    messages: list[ChatMessage] | None = None
    images: list[ChatImageIn] = Field(default_factory=list, max_length=4)
    mode: Literal["fast", "deep"] = "fast"
    sessionId: str = Field(min_length=1, max_length=32)
    useKnowledge: bool = False
    knowledgeMode: Literal["auto", "manual", "off"] | None = None
    knowledgeBaseIds: list[str] = Field(default_factory=list, max_length=32)
    promptId: str | None = Field(default=None, max_length=32)
    agentId: str | None = Field(default=None, max_length=32)
    modelId: str | None = Field(default=None, max_length=32)


class RelatedRequest(BaseModel):
    question: str
    answer: str = ""


class CreateSessionRequest(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    mode: Literal["fast", "deep"] = "fast"


class UpdateSessionRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=128)
    mode: Literal["fast", "deep"] | None = None


def _normalize_kb_ids(raw: list[str] | None) -> list[str]:
    return [str(x).strip() for x in (raw or []) if str(x).strip()][:32]


async def _resolve_chat_bindings(db: DbSession, body: ChatRequest) -> ChatBindings:
    """有 agentId 时以智能体配置为准，否则用请求体字段。"""
    agent_id = (body.agentId or "").strip() or None
    if not agent_id:
        kb_ids = (
            []
            if body.knowledgeMode in ("auto", "off")
            else _normalize_kb_ids(body.knowledgeBaseIds)
        )
        return {
            "agentId": None,
            "agentName": None,
            "mode": body.mode,
            "promptId": (body.promptId or "").strip() or None,
            "knowledgeBaseIds": kb_ids,
            "toolsEnabled": True,
            "allowedToolIds": None,
            "modelId": (body.modelId or "").strip() or None,
        }

    from api.services.agents import configs as agent_configs

    bundle = await agent_configs.get_enabled_bundle(db, agent_id)
    mode: Literal["fast", "deep"] = "deep" if bundle.get("mode") == "deep" else "fast"
    tools_enabled = bool(bundle.get("toolsEnabled", True))
    mcp_ids = [str(x).strip() for x in (bundle.get("mcpToolIds") or []) if str(x).strip()][:64]
    if not tools_enabled:
        allowed: list[str] | None = []
    elif mcp_ids:
        allowed = mcp_ids
    else:
        allowed = None

    return {
        "agentId": bundle["id"],
        "agentName": bundle.get("name"),
        "mode": mode,
        "promptId": (bundle.get("promptId") or "").strip() or None,
        "knowledgeBaseIds": _normalize_kb_ids(bundle.get("knowledgeBaseIds") or []),
        "toolsEnabled": tools_enabled,
        "allowedToolIds": allowed,
        "modelId": (body.modelId or "").strip() or None,
    }


@router.get("/status")
async def ai_status(db: DbSession, user: CurrentUser) -> dict:
    _ = user
    from api.services.models import configs as model_configs

    runtime = await model_configs.runtime_status(db)
    return ok(
        {
            "llm_configured": runtime["llm_configured"],
            "embedding_configured": runtime["embedding_configured"],
            "llm_fast": runtime["llm_fast"],
            "llm_deep": runtime["llm_deep"],
            "embedding": runtime["embedding"],
            "source": "model_configs",
        }
    )


@router.get("/sessions")
async def sessions_list(db: DbSession, user: CurrentUser) -> dict:
    items = await sessions_svc.list_sessions(db, user_id=user.id)
    return ok({"items": items})


@router.post("/sessions")
async def sessions_create(body: CreateSessionRequest, db: DbSession, user: CurrentUser) -> dict:
    item = await sessions_svc.create_session(
        db,
        user_id=user.id,
        title=body.title,
        mode=body.mode,
    )
    return ok({"item": item})


@router.get("/sessions/{session_id}")
async def sessions_get(session_id: str, db: DbSession, user: CurrentUser) -> dict:
    item = await sessions_svc.get_session_item_merged(db, public_id=session_id, user_id=user.id)
    return ok({"item": item})


@router.patch("/sessions/{session_id}")
async def sessions_update(
    session_id: str,
    body: UpdateSessionRequest,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    item = await sessions_svc.update_session(
        db,
        public_id=session_id,
        user_id=user.id,
        title=body.title,
        mode=body.mode,
    )
    return ok({"item": item})


@router.delete("/sessions/{session_id}")
async def sessions_delete(session_id: str, db: DbSession, user: CurrentUser) -> dict:
    await sessions_svc.delete_session(db, public_id=session_id, user_id=user.id)
    await force_release_session_lock(session_id)
    return ok({"deleted": True})


@router.post("/sessions/{session_id}/cancel")
async def sessions_cancel(session_id: str, db: DbSession, user: CurrentUser) -> dict:
    """前端点「停止」时调用：强制释放会话生成锁，便于立即重问。"""
    await sessions_svc.get_session_for_user(
        db,
        public_id=session_id,
        user_id=user.id,
        with_messages=False,
    )
    released = await force_release_session_lock(session_id)
    return ok({"cancelled": True, "lockReleased": released})


@router.post("/sessions/{session_id}/summarize-title")
async def sessions_summarize_title(session_id: str, db: DbSession, user: CurrentUser) -> dict:
    item = await sessions_svc.summarize_session_title(
        db,
        public_id=session_id,
        user_id=user.id,
        force=True,
    )
    return ok({"item": item})


def _extract_user_content(body: ChatRequest) -> str:
    if body.content and body.content.strip():
        return body.content.strip()
    if body.messages:
        last_user = next((m for m in reversed(body.messages) if m.role == "user"), None)
        if last_user and last_user.content.strip():
            return last_user.content.strip()
    return ""


@router.post("/chat")
async def ai_chat(
    body: ChatRequest,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> EventSourceResponse:
    """SSE 对话：Redis 热窗口 + RAG + 提示词 + MCP 工具循环。"""
    await check_sliding_rate_limit(scope="chat", subject=str(user.id))
    bindings = await _resolve_chat_bindings(db, body)
    bindings["knowledgeBaseIds"] = await kb_access.require_usable_ids(
        db, user, bindings["knowledgeBaseIds"]
    )
    automatic = body.knowledgeMode == "auto" and not bindings["agentId"]

    # 非自动模式在开启 SSE 前校验模型并复用同一客户端。自动模式可能直接返回选库提示。
    client = None
    if not automatic:
        client = await build_llm_client(db, bindings["mode"], model_id=bindings["modelId"])
    user_text = _extract_user_content(body)
    image_blobs = decode_chat_images([img.model_dump() for img in (body.images or [])])
    logger.info(
        "chat request session=%s images_in=%s text_len=%s",
        body.sessionId,
        len(image_blobs),
        len(user_text),
    )
    if not user_text and not image_blobs:
        raise AppError(ErrorCode.VALIDATION, "请输入问题或上传图片", status_code=422)

    session = await sessions_svc.get_session_for_user(
        db,
        public_id=body.sessionId,
        user_id=user.id,
        with_messages=False,
    )

    providers = ChatProviders(
        resolve_route=resolve_knowledge_route,
        search=search_chunks,
        load_originals=load_tender_original_blobs,
        build_client=build_llm_client,
        run_model=run_chat_with_mcp,
    )
    turn = ChatTurn(
        db=db,
        user=user,
        session=session,
        bindings=bindings,
        text=user_text,
        images=image_blobs,
        automatic=automatic,
        providers=providers,
    )
    events = chat_events(turn, request, session_lock(session.public_id, wait_seconds=1.0), client)

    async def close_stream() -> None:
        # 网络发送阶段断开时，生成器可能正停在 yield，显式关闭才能立即释放锁。
        await events.aclose()

    return EventSourceResponse(events, background=BackgroundTask(close_stream))


@router.post("/chat/related")
async def ai_chat_related(body: RelatedRequest, db: DbSession, user: CurrentUser) -> dict:
    _ = user
    prompt = (
        "你是智能助手。基于用户的「原问题」和「AI 回答」，"
        "生成 4 条用户可能进一步追问的相关问题。要求：\n"
        "1. 每条不超过 30 字；\n"
        "2. 紧扣原问题主题；\n"
        "3. 不要重复原问题；\n"
        '4. 只输出 JSON 数组字符串，例如 ["问题1","问题2","问题3","问题4"]。'
    )
    messages = [
        {"role": "system", "content": prompt},
        {
            "role": "user",
            "content": f"原问题：{body.question}\n\nAI 回答：{body.answer[:2000]}",
        },
    ]
    client = await build_llm_client(db, "fast")
    raw = await client.complete(messages, mode="fast")
    questions: list[str] = []
    try:
        start = raw.find("[")
        end = raw.rfind("]")
        if start >= 0 and end > start:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, list):
                questions = [str(x).strip() for x in parsed if str(x).strip()][:4]
    except json.JSONDecodeError:
        questions = []
    return ok({"questions": questions})
