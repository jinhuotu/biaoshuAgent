"""Embedding 客户端：只读模型管理表；向量结果可走 Redis embed:cache。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.models import transport
from api.services.models.urls import normalize_api_base
from common import redis_tools
from common.config import get_settings
from common.errors import AppError, ErrorCode
from common.logging import get_logger

logger = get_logger(__name__)

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text) if t.strip()]


def local_hash_embed(text: str, dim: int) -> list[float]:
    vec = [0.0] * dim
    tokens = _tokenize(text) or ["empty"]
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        for i in range(0, min(len(digest), 32), 4):
            idx = int.from_bytes(digest[i : i + 4], "little") % dim
            sign = 1.0 if digest[i] % 2 == 0 else -1.0
            vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _parse_vectors(data: dict[str, Any], count: int) -> list[list[float]]:
    """有 index 时按它恢复输入顺序。无 index 时要求整个批次都按原顺序返回。"""
    items = data.get("data")
    if (
        not isinstance(items, list)
        or len(items) != count
        or not all(isinstance(x, dict) for x in items)
    ):
        raise AppError(ErrorCode.INTERNAL, "Embedding 返回条数或格式不正确", status_code=502)
    if any("index" in item for item in items):
        indices = [item.get("index") for item in items]
        if not all(type(i) is int for i in indices) or sorted(indices) != list(range(count)):
            raise AppError(
                ErrorCode.INTERNAL, "Embedding 返回索引缺失、重复或越界", status_code=502
            )
        items = sorted(items, key=lambda x: x["index"])
    vectors = []
    for item in items:
        raw = item.get("embedding")
        if not isinstance(raw, list) or not raw:
            raise AppError(ErrorCode.INTERNAL, "Embedding 返回了空向量", status_code=502)
        try:
            if any(isinstance(x, bool) for x in raw):
                raise ValueError
            vector = [float(v) for v in raw]
            if not all(math.isfinite(v) for v in vector):
                raise ValueError
        except (ValueError, TypeError, OverflowError) as exc:
            raise AppError(ErrorCode.INTERNAL, "Embedding 返回了无效向量", status_code=502) from exc
        vectors.append(vector)
    return vectors


class EmbeddingClient:
    """只使用模型管理中的配置。每次调用独立管理连接，批次间复用同一客户端。"""

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        dim: int = 1536,
        batch_size: int | None = None,
        max_chars: int | None = None,
        timeout_seconds: float = 90.0,
        config_id: str = "",
    ) -> None:
        settings = get_settings()
        self.dim = int(dim or 1536)
        self._api_key = (api_key or "").strip()
        self._api_base = normalize_api_base(api_base)
        self._model = model
        self._batch_size = max(1, int(batch_size or settings.embedding_batch_size or 8))
        self._max_chars = max(256, int(max_chars or settings.embedding_max_chars or 6000))
        self._timeout = transport.model_timeout(float(timeout_seconds or 90))
        # 按服务地址、配置、模型及请求维度隔离缓存。Redis key 不包含明文地址或凭据。
        self._scope = json.dumps(
            ["v2", self._api_base, config_id, model, self.dim], ensure_ascii=False
        )
        self._configured_dim = self.dim
        self._send_dimensions = self.dim > 0
        if not self._api_base:
            raise AppError(
                ErrorCode.INTERNAL,
                "Embedding not configured: 请在「模型管理」中配置并启用 Embedding 模型",
                status_code=503,
            )

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """先按实际发送的文本去重，再按原始下标返回。缓存故障不能重放远端调用。"""
        if not texts:
            return []
        prepared = self._prepare_texts(texts)
        unique = list(dict.fromkeys(prepared))
        found = await self._read_cache(unique)
        missing = [text for text in unique if text not in found]
        if missing:
            fresh = await self._remote_embed(missing)
            actual = len(fresh[0])
            if any(len(v) != actual for v in fresh) or (found and actual != self.dim):
                raise AppError(
                    ErrorCode.INTERNAL, "Embedding 批次之间的向量维度不一致", status_code=502
                )
            if self.dim != actual:
                logger.warning("embedding dim mismatch config=%s actual=%s", self.dim, actual)
                self.dim = actual
            found.update(zip(missing, fresh, strict=True))
            if self.dim == self._configured_dim:
                await self._write_cache(missing, fresh)
        # 同一文本只请求一次，调用方原地处理某条向量时不能影响其他位置。
        if len(unique) != len(prepared):
            return [found[text].copy() for text in prepared]
        return [found[text] for text in prepared]

    async def _read_cache(self, texts: list[str]) -> dict[str, list[float]]:
        if self.dim != self._configured_dim:
            return {}
        try:
            cached, _ = await redis_tools.get_cached_embeddings_batch(self._scope, texts)
            return {
                text: vec
                for text, vec in zip(texts, cached, strict=True)
                if vec is not None and len(vec) == self.dim
            }
        except Exception as exc:
            logger.warning("embedding cache read skipped: %s", type(exc).__name__)
            return {}

    async def _write_cache(self, texts: list[str], vectors: list[list[float]]) -> None:
        try:
            await redis_tools.set_cached_embeddings_batch(self._scope, texts, vectors)
        except Exception as exc:
            logger.warning("embedding cache write skipped: %s", type(exc).__name__)

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed_documents([text])
        return vectors[0]

    def _prepare_texts(self, texts: list[str]) -> list[str]:
        out: list[str] = []
        for t in texts:
            s = (t or "").strip() or " "
            if len(s) > self._max_chars:
                logger.warning(
                    "embedding truncate chars=%s -> %s",
                    len(s),
                    self._max_chars,
                )
                s = s[: self._max_chars]
            out.append(s)
        return out

    async def _remote_embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        with transport.translate_http_errors(
            self._timeout, api_base=self._api_base, service="Embedding"
        ):
            async with transport.http_client(timeout=self._timeout) as client:
                for start in range(0, len(texts), self._batch_size):
                    batch = texts[start : start + self._batch_size]
                    response = await self._post_embeddings(client, batch)
                    if response.status_code == 400 and len(batch) > 1:
                        # 部分网关只支持单条输入。只对真实 HTTP 400 分拆，不能从错误文案猜状态。
                        for text in batch:
                            single = await self._post_embeddings(client, [text])
                            vectors.extend(self._read_response(single, 1))
                    else:
                        vectors.extend(self._read_response(response, len(batch)))
        return vectors

    async def _post_embeddings(self, client: httpx.AsyncClient, texts: list[str]) -> httpx.Response:
        url = f"{self._api_base}/embeddings"
        headers = transport.model_headers(self._api_key)
        payload: dict[str, Any] = {"model": self._model, "input": texts}
        if self._send_dimensions:
            payload["dimensions"] = self.dim
        response = await client.post(url, headers=headers, json=payload)
        if (
            "dimensions" in payload
            and response.status_code in {400, 422}
            and (
                "dimension" in response.text.lower()
                or (response.status_code == 400 and not response.text.strip())
            )
        ):
            # 只在网关拒绝维度参数时回退，鉴权失败、限流和服务故障均直接返回。
            payload.pop("dimensions")
            response = await client.post(url, headers=headers, json=payload)
            if response.is_success or response.status_code == 400:
                self._send_dimensions = False
        return response

    @staticmethod
    def _read_response(response: httpx.Response, count: int) -> list[list[float]]:
        if response.status_code in {401, 403}:
            raise AppError(
                ErrorCode.INTERNAL,
                "Embedding 鉴权失败，请在「模型管理」检查用于知识库的 API Key",
                status_code=502,
            )
        if not response.is_success:
            raise AppError(
                ErrorCode.INTERNAL,
                f"Embedding 请求失败（HTTP {response.status_code}）",
                status_code=502,
            )
        data = transport.response_object(response, service="Embedding")
        return _parse_vectors(data, count)


async def get_embedding_client(db: AsyncSession) -> EmbeddingClient:
    from api.services.models.runtime import build_embedding_client

    return await build_embedding_client(db)
