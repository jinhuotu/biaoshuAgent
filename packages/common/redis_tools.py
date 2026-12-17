"""Redis 通用能力：滑动窗口限流、会话互斥锁、Embedding 向量缓存。

Key 规范：
  ratelimit:chat:{user_id}           ZSet（score=时间戳）
  lock:chat:session:{session_id}     String（SET NX EX）
  embed:cache:{sha256(scope|text)}   String（JSON float[]）
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import cast

from common.config import get_settings
from common.errors import AppError, ErrorCode
from common.logging import get_logger
from common.redis_client import get_redis

logger = get_logger(__name__)

# 仅当锁仍由本 token 持有时才删除，避免误删别人的锁
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
else
  return 0
end
"""

_RENEW_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
else
  return 0
end
"""


async def check_sliding_rate_limit(
    *,
    scope: str,
    subject: str,
    max_requests: int | None = None,
    window_seconds: int | None = None,
) -> None:
    """ZSet 滑动窗口限流；超限抛 429。"""
    settings = get_settings()
    limit = max_requests if max_requests is not None else settings.chat_rate_limit_max
    window = (
        window_seconds if window_seconds is not None else settings.chat_rate_limit_window_seconds
    )
    if limit <= 0:
        return

    redis = get_redis()
    key = f"ratelimit:{scope}:{subject}"
    now = time.time()
    member = f"{now}:{uuid.uuid4().hex}"
    pipe = redis.pipeline(transaction=True)
    pipe.zremrangebyscore(key, 0, now - window)
    pipe.zadd(key, {member: now})
    pipe.zcard(key)
    pipe.expire(key, window + 1)
    _rem, _add, count, _exp = await pipe.execute()
    if int(count) > limit:
        await redis.zrem(key, member)
        raise AppError(
            ErrorCode.TOO_MANY_REQUESTS,
            f"请求过于频繁，请 {window} 秒后再试",
            status_code=429,
        )


class SessionLock:
    """单 Redis 实例下的会话互斥锁（多 API 实例防同一会话并发打 LLM）。"""

    def __init__(self, session_id: str, *, ttl_seconds: int | None = None) -> None:
        settings = get_settings()
        self.key = f"lock:chat:session:{session_id}"
        self.ttl = ttl_seconds or settings.chat_session_lock_ttl_seconds
        self.token = secrets.token_hex(16)
        self._held = False

    async def acquire(self, *, wait_seconds: float = 0.0) -> bool:
        redis = get_redis()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            ok = await redis.set(self.key, self.token, nx=True, ex=self.ttl)
            if ok:
                self._held = True
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)

    async def _eval_owned(self, script: str, *args: str) -> bool:
        """续租和释放共用持有者校验。redis-py 的 eval 注解同时包含同步和异步结果。"""
        result = get_redis().eval(script, 1, self.key, self.token, *args)
        return bool(await cast(Awaitable[int], result))

    async def renew(self) -> bool:
        """延长锁 TTL；仅当仍由本 token 持有时成功。"""
        if not self._held:
            return False
        try:
            return await self._eval_owned(_RENEW_LOCK_LUA, str(int(self.ttl)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("session lock renew failed key=%s: %s", self.key, exc)
            return False

    async def release(self) -> None:
        if not self._held:
            return
        try:
            await self._eval_owned(_RELEASE_LOCK_LUA)
        finally:
            self._held = False


async def force_release_session_lock(session_id: str) -> bool:
    """强制删除会话锁（用户点停止 / 客户端断开时用，不校验 token）。"""
    sid = (session_id or "").strip()
    if not sid:
        return False
    redis = get_redis()
    key = f"lock:chat:session:{sid}"
    try:
        deleted = await redis.delete(key)
        if deleted:
            logger.info("force released chat session lock key=%s", key)
        return bool(deleted)
    except Exception as exc:  # noqa: BLE001
        logger.warning("force release session lock failed key=%s: %s", key, exc)
        return False


@asynccontextmanager
async def session_lock(
    session_id: str,
    *,
    wait_seconds: float = 15.0,
) -> AsyncIterator[SessionLock]:
    lock = SessionLock(session_id)
    acquired = await lock.acquire(wait_seconds=wait_seconds)
    if not acquired:
        raise AppError(
            ErrorCode.CONFLICT,
            "该会话正在生成回复，请稍后再试（若刚点过停止，请再试一次或新建会话）",
            status_code=409,
        )
    try:
        yield lock
    finally:
        await lock.release()


def _embed_cache_key(model: str, text: str) -> str:
    digest = hashlib.sha256(f"{model}|{text}".encode()).hexdigest()
    return f"embed:cache:{digest}"


def _cached_vector(raw: str | bytes | None) -> list[float] | None:
    """缓存可能来自旧版本或中断写入，单项损坏按未命中处理。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, list) or not data:
            return None
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in data):
            return None
        return [float(x) for x in data]
    except (ValueError, TypeError, OverflowError):
        return None


async def get_cached_embedding(model: str, text: str) -> list[float] | None:
    return _cached_vector(await get_redis().get(_embed_cache_key(model, text)))


async def set_cached_embedding(model: str, text: str, vector: list[float]) -> None:
    settings = get_settings()
    redis = get_redis()
    await redis.set(
        _embed_cache_key(model, text),
        json.dumps(vector, allow_nan=False),
        ex=settings.chat_embed_cache_ttl_seconds,
    )


async def get_cached_embeddings_batch(
    model: str, texts: list[str]
) -> tuple[list[list[float] | None], list[int]]:
    """返回与 texts 等长的向量列表（未命中为 None）及未命中下标。"""
    redis = get_redis()
    keys = [_embed_cache_key(model, t) for t in texts]
    if not keys:
        return [], []
    raws = await redis.mget(keys)
    vectors = [_cached_vector(raw) for raw in raws]
    return vectors, [i for i, vector in enumerate(vectors) if vector is None]


async def set_cached_embeddings_batch(
    model: str, texts: list[str], vectors: list[list[float]]
) -> None:
    if not texts:
        return
    settings = get_settings()
    redis = get_redis()
    pipe = redis.pipeline(transaction=False)
    for text, vec in zip(texts, vectors, strict=True):
        pipe.set(
            _embed_cache_key(model, text),
            json.dumps(vec, allow_nan=False),
            ex=settings.chat_embed_cache_ttl_seconds,
        )
    await pipe.execute()
