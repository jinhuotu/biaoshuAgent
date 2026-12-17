"""知识库检索。向量、关键词和相邻分块都按数据库中的归属与审核状态过滤。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.knowledge import rerank
from api.services.knowledge.chunking import is_layout_case_card
from api.services.knowledge.classify import has_skip_rag_tag, should_skip_kb_retrieval
from api.services.knowledge.qdrant_store import QdrantKnowledgeStore
from common.config import get_settings
from db.models.knowledge import KnowledgeBase, KnowledgeDocument

logger = logging.getLogger(__name__)
Hit = dict[str, Any]


def _merge_hits(*groups: list[Hit]) -> list[Hit]:
    """同一分块保留得分最高的一项。分数相同则沿用原召回顺序。"""
    merged: dict[tuple[str, int], Hit] = {}
    for group in groups:
        for item in group:
            key = (str(item.get("doc_id") or ""), int(item.get("chunk_index") or 0))
            prev = merged.get(key)
            if prev is None or float(item.get("score") or 0) > float(prev.get("score") or 0):
                merged[key] = item
    return list(merged.values())


async def retrieve_chunks(
    db: AsyncSession,
    store: QdrantKnowledgeStore,
    *,
    query: str,
    vector: list[float],
    top_k: int,
    min_score: float,
    kb_id: str | None,
    kb_ids: list[str] | None,
    company_ids: list[str],
) -> list[Hit]:
    settings = get_settings()
    scope = kb_ids or ([kb_id] if kb_id else [])
    mult = max(1, int(settings.kb_search_candidate_multiplier or 1))
    hits = store.search(
        vector=vector, top_k=top_k * mult, min_score=min_score, kb_id=kb_id, kb_ids=kb_ids
    )
    needles = rerank.extract_lookup_needles(query)
    if needles:
        lexical = store.search_text_contains(
            needles=needles, kb_id=kb_id, kb_ids=kb_ids, limit=max(8, top_k)
        )
        hits = _merge_hits(lexical, hits)
    hits = await filter_approved_hits(db, hits, company_ids=company_ids, scope=scope)
    ranked = rerank.hybrid_rerank(
        query, hits, top_k=top_k, keyword_weight=float(settings.kb_search_keyword_weight)
    )
    ranked = rerank.filter_weak_hits(
        ranked, floor=float(settings.kb_score_floor), keep_ratio=float(settings.kb_keep_ratio)
    )
    ranked = await _fill_chunk_names(db, ranked)
    ranked = rerank.restrict_topic_hits(query, ranked)
    ranked = rerank.restrict_slot_hits(query, ranked)
    ranked = rerank.filter_unrelated_tender_hits(query, ranked)

    window = int(settings.kb_neighbor_window or 0)
    if window <= 0 or not ranked:
        return ranked
    try:
        neighbors = store.fetch_neighbor_chunks(ranked, window=window)
    except Exception as exc:
        logger.warning("neighbor expand failed: %s", exc)
        return ranked
    # 邻接扩展只能补充已入选文档的上下文，不能引入其他文档。
    selected = {h["doc_id"] for h in ranked}
    neighbors = [h for h in neighbors if h.get("doc_id") in selected]
    neighbors = await filter_approved_hits(db, neighbors, company_ids=company_ids, scope=scope)
    neighbors = await _fill_chunk_names(db, neighbors)
    return sorted(
        _merge_hits(ranked, neighbors), key=lambda h: float(h.get("score") or 0.0), reverse=True
    )[: top_k + window * 2]


async def filter_approved_hits(
    db: AsyncSession,
    hits: list[Hit],
    *,
    company_ids: list[str] | None = None,
    scope: list[str] | None = None,
) -> list[Hit]:
    from api.services.knowledge.access import COMPANY_TENDER_LIB_PREFIX

    ids = {str(h.get("doc_id") or "").strip() for h in hits} - {""}
    if not ids:
        return []
    stmt = (
        select(KnowledgeDocument.public_id, KnowledgeDocument.tags)
        .join(KnowledgeBase, KnowledgeDocument.base_id == KnowledgeBase.id)
        .where(
            KnowledgeDocument.public_id.in_(ids),
            KnowledgeDocument.status == "ready",
            KnowledgeDocument.review_status == "approved",
            KnowledgeDocument.kind != "drawing",
            KnowledgeBase.status == "active",
            (~KnowledgeBase.public_id.startswith(COMPANY_TENDER_LIB_PREFIX))
            | KnowledgeBase.public_id.in_(company_ids or []),
            # 向量服务中断时可能还留有旧分块，不能冒充新正文。
            (KnowledgeDocument.error_msg.is_(None))
            | (~KnowledgeDocument.error_msg.startswith("待向量化")),
        )
    )
    if scope:
        stmt = stmt.where(KnowledgeBase.public_id.in_(scope))
    result = await db.execute(stmt)
    allowed = {str(pid) for pid, tags in result.all() if not has_skip_rag_tag(tags)}
    return [
        h
        for h in hits
        if str(h.get("doc_id") or "").strip() in allowed and not has_skip_rag_tag(h.get("tags"))
    ]


_PREVIEW_IMAGE = frozenset({"png", "jpg", "jpeg", "webp", "gif", "bmp"})
_PREVIEW_VIDEO = frozenset({"mp4", "webm"})


def _chunk_preview_kind(file_type: str | None, *, has_file: bool) -> str:
    if not has_file:
        return ""
    ext = (file_type or "").lower().lstrip(".")
    if ext == "pdf":
        return "pdf"
    if ext in _PREVIEW_IMAGE:
        return "image"
    if ext in _PREVIEW_VIDEO:
        return "video"
    return "file"


async def _fill_chunk_names(db: AsyncSession, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用 MySQL 资料名称覆盖/补全 Qdrant payload，聊天引用才带得上名字。"""
    ids = [str(h.get("doc_id") or "").strip() for h in hits]
    ids = [x for x in ids if x]
    if not ids:
        return hits
    result = await db.execute(
        select(
            KnowledgeDocument.public_id,
            KnowledgeDocument.name,
            KnowledgeDocument.file_type,
            KnowledgeDocument.file_key,
            KnowledgeDocument.storage_path,
            KnowledgeDocument.tags,
            KnowledgeDocument.kind,
            KnowledgeBase.public_id,
        )
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeDocument.base_id)
        .where(KnowledgeDocument.public_id.in_(ids))
    )
    rows = {
        str(pid): (
            name,
            (ft or "").strip().lower(),
            bool((file_key or storage_path or "").strip()),
            tags if isinstance(tags, list) else [],
            (kind or "").strip().lower(),
            base_id,
        )
        for pid, name, ft, file_key, storage_path, tags, kind, base_id in result.all()
    }
    out: list[dict[str, Any]] = []
    for h in hits:
        item = dict(h)
        pid = str(item.get("doc_id") or "").strip()
        if pid not in rows:
            continue
        name, ft, has_file, tags, kind, base_id = rows[pid]
        if item.get("kb_id") and item["kb_id"] != base_id:
            continue
        item["kb_id"] = base_id
        if name:
            item["name"] = name
        elif not str(item.get("name") or "").strip():
            item["name"] = "未命名资料"
        item["file_type"] = ft or str(item.get("file_type") or "")
        item["has_file"] = has_file
        if kind:
            item["kind"] = kind
        item["preview_kind"] = _chunk_preview_kind(item["file_type"], has_file=has_file)
        if item.get("startMs") is not None:
            try:
                item["startMs"] = int(item["startMs"])
            except (TypeError, ValueError):
                item.pop("startMs", None)
        if item.get("endMs") is not None:
            try:
                item["endMs"] = int(item["endMs"])
            except (TypeError, ValueError):
                item.pop("endMs", None)
        if not item.get("tags") and tags:
            item["tags"] = tags
        out.append(item)
    return out


async def resolve_cases(
    db: AsyncSession,
    hits: list[Hit],
    *,
    max_docs: int,
    max_images: int,
    load_text: Callable[[str, str], str | None],
    preview_drawing: Callable[[KnowledgeDocument], bytes | None],
) -> list[Hit]:
    """按首次命中的顺序合并同一文档，案例卡保留全文，普通正文限制为 4000 字。"""
    groups: dict[str, list[Hit]] = {}
    for hit in hits:
        if pid := str(hit.get("doc_id") or "").strip():
            groups.setdefault(pid, []).append(hit)
    if not groups:
        return []
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.public_id.in_(list(groups)),
            KnowledgeDocument.kind != "drawing",
            KnowledgeDocument.status == "ready",
            KnowledgeDocument.review_status == "approved",
        )
    )
    rows = {d.public_id: d for d in result.scalars()}
    cases: list[Hit] = []
    for pid, group in groups.items():
        doc = rows.get(pid)
        if doc is None or has_skip_rag_tag(doc.tags):
            continue
        kb_id = group[0]["kb_id"]
        text = load_text(kb_id, pid)
        if text:
            content = text if is_layout_case_card(text) else text[:4000]
        else:
            parts = [str(hit.get("content") or "").strip() for hit in group]
            content = "\n\n".join(filter(None, parts))
        title = doc.name or group[0].get("name") or "未命名资料"
        if not content.strip() or should_skip_kb_retrieval(
            name=title, content=content, tags=doc.tags
        ):
            continue
        cases.append(
            {
                "doc_id": pid,
                "name": title,
                "content": content,
                "score": max(0.0, max(float(hit.get("score") or 0) for hit in group)),
                "kind": doc.kind or "doc",
                "kb_id": kb_id,
                "images": [],
            }
        )
        if len(cases) >= max_docs:
            break
    if cases and max_images > 0:
        await _attach_drawings(db, cases, rows, max_images, preview_drawing)
    return cases


async def _attach_drawings(
    db: AsyncSession,
    cases: list[Hit],
    parents: dict[str, KnowledgeDocument],
    max_images: int,
    preview: Callable[[KnowledgeDocument], bytes | None],
) -> None:
    """一次查齐附件，按案例优先级和创建时间分配整次检索的图片额度。"""
    from api.services.ai.chat_images import blobs_to_state_images

    ids = [case["doc_id"] for case in cases]
    result = await db.execute(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.parent_id.in_(ids),
            KnowledgeDocument.review_status == "approved",
            KnowledgeDocument.kind == "drawing",
            KnowledgeDocument.status == "ready",
        )
        .order_by(KnowledgeDocument.created_at.asc(), KnowledgeDocument.id.asc())
    )
    grouped: dict[str, list[KnowledgeDocument]] = {}
    for child in result.scalars():
        pid = child.parent_id
        if pid and pid in parents and child.base_id == parents[pid].base_id:
            grouped.setdefault(pid, []).append(child)
    for case in cases:
        for child in grouped.get(case["doc_id"], []):
            blob = preview(child)
            if not blob:
                continue
            case["images"].extend(blobs_to_state_images([("image/jpeg", blob)]))
            max_images -= 1
            if max_images == 0:
                return
