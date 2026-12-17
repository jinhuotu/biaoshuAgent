"""Redis Stream 消费组：批量归档对话消息到 MySQL。

能力：
  - XREADGROUP 长轮询批量拉取
  - stream_msg_id 幂等防重
  - 失败 XADD 死信队列 + XACK（避免毒消息卡死）
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from datetime import UTC
from typing import Any

from redis.typing import EncodableT, FieldT
from sqlalchemy import select

from common.config import get_settings
from common.logging import get_logger, setup_logging
from common.redaction import redact_text
from common.redis_client import close_redis, get_redis
from db.models.chat import ChatMessage, ChatSession
from db.session import AsyncSessionLocal

logger = get_logger(__name__)


class ChatStreamConsumer:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.redis = get_redis()
        self.consumer_name = (
            f"{self.settings.chat_stream_consumer_prefix}-{os.getpid()}"
        )
        self._stopping = asyncio.Event()

    def request_stop(self) -> None:
        self._stopping.set()

    async def ensure_group(self) -> None:
        """创建消费组（已存在则忽略）。宿主机 Docker 端口转发偶发未就绪时重试。"""
        last_exc: Exception | None = None
        for attempt in range(1, 11):
            try:
                self.redis = get_redis()
                await self.redis.xgroup_create(
                    name=self.settings.chat_stream_key,
                    groupname=self.settings.chat_stream_group,
                    id="0",
                    mkstream=True,
                )
                logger.info(
                    "created stream group %s on %s",
                    self.settings.chat_stream_group,
                    self.settings.chat_stream_key,
                )
                return
            except Exception as exc:  # noqa: BLE001
                if "BUSYGROUP" in str(exc):
                    logger.info(
                        "stream group already exists: %s",
                        self.settings.chat_stream_group,
                    )
                    return
                last_exc = exc
                logger.warning(
                    "redis not ready attempt=%s/10 error=%s",
                    attempt,
                    type(exc).__name__,
                )
                try:
                    await close_redis()
                except Exception:  # noqa: BLE001
                    get_redis.cache_clear()
                await asyncio.sleep(min(1.5 * attempt, 8))
        raise last_exc or RuntimeError("redis unavailable")

    async def run_forever(self) -> None:
        await self.ensure_group()
        logger.info(
            "chat stream consumer started name=%s batch=%s",
            self.consumer_name,
            self.settings.chat_stream_batch_size,
        )
        while not self._stopping.is_set():
            try:
                await self._poll_once()
            except Exception:  # noqa: BLE001
                logger.exception("poll cycle failed; sleep and retry")
                await asyncio.sleep(2)
        logger.info("chat stream consumer stopped")

    async def _poll_once(self) -> None:
        resp = await self.redis.xreadgroup(
            groupname=self.settings.chat_stream_group,
            consumername=self.consumer_name,
            streams={self.settings.chat_stream_key: ">"},
            count=self.settings.chat_stream_batch_size,
            block=self.settings.chat_stream_block_ms,
        )
        if not resp:
            return

        for _stream_name, messages in resp:
            for msg_id, fields in messages:
                try:
                    await self._archive_one(str(msg_id), fields)
                    await self.redis.xack(
                        self.settings.chat_stream_key,
                        self.settings.chat_stream_group,
                        msg_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("archive failed id=%s: %s", msg_id, exc)
                    await self._to_dlq(str(msg_id), fields, str(exc))
                    await self.redis.xack(
                        self.settings.chat_stream_key,
                        self.settings.chat_stream_group,
                        msg_id,
                    )

    async def _to_dlq(self, msg_id: str, fields: dict[str, Any], err: str) -> None:
        payload: dict[FieldT, EncodableT] = {
            k: (v if isinstance(v, str) else str(v)) for k, v in fields.items()
        }
        payload["originId"] = msg_id
        # 原始消息留给重试。异常中的连接地址等凭据须在截断前先脱敏。
        payload["error"] = redact_text(err)[:2000]
        await self.redis.xadd(self.settings.chat_stream_dlq_key, payload)

    async def _archive_one(self, stream_msg_id: str, fields: dict[str, Any]) -> None:
        message_raw = fields.get("message") or "{}"
        session_public_id = fields.get("sessionId") or ""
        session_db_id_raw = fields.get("sessionDbId") or ""
        try:
            message = json.loads(message_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid message json: {exc}") from exc

        async with AsyncSessionLocal() as db:
            exists = await db.execute(
                select(ChatMessage.id).where(ChatMessage.stream_msg_id == stream_msg_id)
            )
            if exists.scalar_one_or_none() is not None:
                logger.debug("skip duplicate stream_msg_id=%s", stream_msg_id)
                return

            session: ChatSession | None = None
            if session_db_id_raw.isdigit():
                session = await db.get(ChatSession, int(session_db_id_raw))
            if session is None and session_public_id:
                result = await db.execute(
                    select(ChatSession).where(ChatSession.public_id == session_public_id)
                )
                session = result.scalar_one_or_none()
            if session is None:
                raise ValueError(f"session not found: {session_public_id}")

            public_id = str(message.get("id") or "")
            if public_id:
                dup_pub = await db.execute(
                    select(ChatMessage.id).where(ChatMessage.public_id == public_id)
                )
                if dup_pub.scalar_one_or_none() is not None:
                    existing = (
                        await db.execute(
                            select(ChatMessage).where(ChatMessage.public_id == public_id)
                        )
                    ).scalar_one()
                    if not existing.stream_msg_id:
                        existing.stream_msg_id = stream_msg_id
                        await db.commit()
                    return

            created_ms = int(message.get("createdAt") or 0)
            from datetime import datetime

            created_at = (
                datetime.fromtimestamp(created_ms / 1000, tz=UTC)
                if created_ms > 0
                else datetime.now(UTC)
            )

            from api.services.ai.chat_images import merge_images_with_attachments

            images_payload = merge_images_with_attachments(
                message.get("images") if isinstance(message.get("images"), list) else None,
                message.get("attachments")
                if isinstance(message.get("attachments"), list)
                else None,
            )
            row = ChatMessage(
                public_id=public_id or stream_msg_id.replace("-", "")[:32],
                session_id=session.id,
                role=str(message.get("role") or "user")[:16],
                content=str(message.get("content") or ""),
                mode=message.get("mode"),
                refs=message.get("refs") if isinstance(message.get("refs"), list) else None,
                images=images_payload or None,
                stream_msg_id=stream_msg_id,
                model_name=message.get("modelName"),
                prompt_tokens=message.get("promptTokens"),
                completion_tokens=message.get("completionTokens"),
                total_tokens=message.get("totalTokens"),
                tool_name=message.get("toolName"),
                tool_input=message.get("toolInput"),
                tool_output=message.get("toolOutput"),
                tool_error=message.get("toolError"),
                tool_duration_ms=message.get("toolDurationMs"),
                created_at=created_at,
            )
            db.add(row)
            session.last_message_at = created_at
            await db.commit()
            logger.debug(
                "archived stream_id=%s session=%s role=%s",
                stream_msg_id,
                session.public_id,
                row.role,
            )


async def run_consumer() -> None:
    settings = get_settings()
    setup_logging(settings.effective_log_level)
    consumer = ChatStreamConsumer()
    loop = asyncio.get_running_loop()

    def _signal_handler() -> None:
        logger.info("signal received, shutting down consumer…")
        consumer.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            signal.signal(sig, lambda *_: _signal_handler())

    try:
        await consumer.run_forever()
    finally:
        await close_redis()
