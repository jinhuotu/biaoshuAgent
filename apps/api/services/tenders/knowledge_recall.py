"""标书检索共用的知识库筛选与技术写作参考。历史资料只提供写作结构。"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.knowledge.classify import should_skip_kb_retrieval
from api.services.knowledge.ingest import search_knowledge_docs
from common.errors import AppError

logger = logging.getLogger("api.tenders.extract")
_KB_MAX_CHARS = 6000
_KB_QUAL_TAIL = " 投标资格 保证金 交货期 付款比例 类似业绩"


async def recall_knowledge(
    db: AsyncSession,
    invitation: str,
    kb_ids: list[str],
    *,
    query: str | None = None,
    quiet: bool = False,
    bidder_name: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    ids = [x.strip() for x in kb_ids if str(x).strip()]
    if not ids:
        return [], notes
    q = (query or "").strip() or (" ".join(invitation.split())[:240] + _KB_QUAL_TAIL)
    try:
        docs = await search_knowledge_docs(db, query=q, top_k=3, kb_ids=ids, max_drawings=0)
    except AppError as exc:
        notes.append(f"知识库未检索：{exc.msg}。已仅根据邀请书抽取")
        return [], notes
    except Exception as exc:  # noqa: BLE001
        logger.warning("tender kb search failed: %s", exc)
        detail = str(exc)
        if "unauthorized" in detail.lower() or "401" in detail:
            notes.append("知识库检索鉴权失败（Embedding 或向量库密钥）。已仅根据邀请书抽取")
        else:
            notes.append("知识库检索失败，已仅根据邀请书抽取")
        return [], notes

    kept: list[dict[str, Any]] = []
    skipped = 0
    used = 0
    for doc in docs:
        content = str(doc.get("content") or "")
        if should_skip_kb_retrieval(
            name=str(doc.get("name") or ""),
            bidder_name=bidder_name,
            content=content,
            tags=doc.get("tags") if isinstance(doc.get("tags"), list) else None,
        ):
            skipped += 1
            continue
        clip = content[:2000]
        used += len(clip)
        if used > _KB_MAX_CHARS:
            break
        kept.append(
            {
                "name": doc.get("name"),
                "docId": doc.get("doc_id"),
                "content": clip,
                "tags": doc.get("tags") or [],
            }
        )
    if skipped:
        notes.append(f"已忽略 {skipped} 篇疑似投标书或其他公司材料的知识库文档")
    if quiet:
        return kept, notes
    if kept:
        notes.append("已结合知识库 " + "、".join(str(x.get("name") or "资料") for x in kept))
    elif ids:
        notes.append("所选知识库没有可用摘录，已仅根据邀请书抽取")
    return kept, notes


def style_guide(samples: list[str]) -> str:
    """技术方案仅提取写法和结构，不带入历史项目名称、金额和数量。"""
    if not samples:
        return "（无）"
    blob = "\n".join(samples)
    cues = []
    if re.search(r"(?:^|\n)\s*(?:[一二三四五六七八九十]|\d+)[、.)．]", blob):
        cues.append("按编号步骤组织")
    for label, words in (
        ("施工工序与技术控制点", ("工序", "工艺", "技术措施")),
        ("质量检查与验收记录", ("质量", "验收", "检查")),
        ("安全风险与应急处置", ("安全", "风险", "应急")),
        ("进度节点与资源协调", ("进度", "资源", "协调")),
        ("文明施工与环境保护", ("文明施工", "环保", "扬尘")),
    ):
        if any(word in blob for word in words):
            cues.append(label)
    return "；".join(cues) or "采用先说明部署、再说明实施措施、最后说明检查办法的段落结构"
