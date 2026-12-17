"""工作流输入和对话上下文。图执行只读写本次运行的 state。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.ai import memory as memory_svc
from api.services.ai import sessions as sessions_svc
from api.services.ai.chat_images import (
    DEFAULT_IMAGE_PROMPT,
    ingest_input_images,
    output_images_to_blobs,
    persist_chat_images,
)
from api.services.workflows import nodes as nodes_svc
from common.logging import get_logger
from db.models.chat import ChatSession

logger = get_logger(__name__)


def _input_query(input_data: Any) -> str:
    if isinstance(input_data, dict):
        return str(input_data.get("query") or input_data.get("text") or "").strip()
    return str(input_data or "").strip()


async def initial_state(
    input_data: Any, *, session: ChatSession | None, created_by: int | None, run_id: str
) -> dict[str, Any]:
    images: list[dict[str, str]] = []
    draft_plan = None
    if isinstance(input_data, dict) and input_data.get("images"):
        images, draft_plan = ingest_input_images(input_data.get("images"))

    prior_layout = None
    if session is not None:
        from api.services.layouts.session_store import load_prior_layout

        prior_layout = await load_prior_layout(session.public_id)

    from api.services.layouts.revise import has_spatial_revise_intent, is_layout_revise_query

    query_text = _input_query(input_data)
    has_prior = isinstance(prior_layout, dict)
    layout_revise = is_layout_revise_query(
        query_text,
        has_prior=has_prior,
        has_images=bool(images),
    )
    # 有上一张图且明确要求改图时，即使 Redis 标记不完整也应走程序修订。
    if has_prior and not layout_revise and has_spatial_revise_intent(query_text):
        layout_revise = True
    if not layout_revise and not has_prior and has_spatial_revise_intent(query_text):
        logger.info(
            "layout spatial intent without priorLayout session=%s q=%s",
            getattr(session, "public_id", None),
            query_text[:80],
        )

    return {
        "input": input_data,
        "query": query_text,
        "context": "",
        "output": None,
        "refs": [],
        "vars": {},
        "lastToolResult": None,
        "images": images,
        "refImages": [],
        "outputImages": [],
        "visionText": "",
        "lastSavedPath": "",
        "lastCondition": None,
        "chatSession": session,
        "persistHot": bool(session),
        "userId": int(created_by or 0),
        "runId": run_id,
        "priorLayout": prior_layout,
        "layoutRevise": layout_revise,
        "draftPlan": draft_plan,
        "preferredModelId": (
            str(input_data.get("modelId") or "").strip() if isinstance(input_data, dict) else ""
        ),
    }


async def persist_user_turn(
    db: AsyncSession,
    *,
    session: ChatSession,
    state: dict[str, Any],
    mode: str,
) -> None:
    await memory_svc.ensure_hot_context(db, session=session)
    blobs = output_images_to_blobs(state.get("images"))
    msg_id = memory_svc.short_msg_id()
    saved = (
        persist_chat_images(
            session_public_id=session.public_id,
            msg_id=msg_id,
            blobs=blobs,
        )
        if blobs
        else []
    )
    caption = _input_query(state.get("input")) or (DEFAULT_IMAGE_PROMPT if saved else "")
    user_hot = memory_svc.build_hot_message(
        role="user",
        content=caption,
        mode=mode,
        images=saved,
        msg_id=msg_id,
    )
    await memory_svc.append_hot_and_enqueue(session=session, message=user_hot)
    await memory_svc.bump_session_meta(db, session=session, mode=mode)


async def persist_assistant_turn(
    db: AsyncSession,
    *,
    session: ChatSession,
    state: dict[str, Any],
    mode: str,
) -> str | None:
    content = nodes_svc.as_text(state.get("output")).strip()
    blobs = output_images_to_blobs(state.get("outputImages"))
    if not content and not blobs:
        return None
    msg_id = memory_svc.short_msg_id()
    saved = (
        persist_chat_images(
            session_public_id=session.public_id,
            msg_id=msg_id,
            blobs=blobs,
        )
        if blobs
        else []
    )
    refs = state.get("refs") if isinstance(state.get("refs"), list) else []
    layout_plan = state.get("layout") if isinstance(state.get("layout"), dict) else None
    assistant_hot = memory_svc.build_hot_message(
        role="assistant",
        content=content or "（见附图）",
        mode=mode,
        refs=refs,
        images=saved,
        msg_id=msg_id,
        attachments=state.get("layoutFiles")
        if isinstance(state.get("layoutFiles"), list)
        else None,
        layout_plan=layout_plan,
    )
    await memory_svc.append_hot_and_enqueue(session=session, message=assistant_hot)
    await memory_svc.bump_session_meta(db, session=session, mode=mode)
    try:
        await memory_svc.maybe_roll_trim(db, session=session)
    except Exception as exc:  # noqa: BLE001
        logger.warning("workflow chat roll trim failed: %s", exc)
    try:
        return await sessions_svc.maybe_auto_title(db, session=session)
    except Exception as exc:  # noqa: BLE001
        logger.warning("workflow chat title failed: %s", exc)
        return None
