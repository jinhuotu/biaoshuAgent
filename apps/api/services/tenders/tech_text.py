"""从标书表单读取技术方案正文，供历史记录摘要和当前组卷共用。"""

from __future__ import annotations

from api.services.tenders.schema import BidBrief, OutlineItem

LEGACY_TECH_FIELDS: tuple[str, ...] = (
    "constructionPlan",
    "layoutPlan",
    "powerPlan",
    "omPlan",
    "schedulePlan",
)
PENDING_DRAFT = "【待响应】请按招标文件补充本章响应，缺事实处勿编造。"
PENDING_FACT = "【待补充】"
TECH_CHAPTER_KINDS = frozenset({"tech_plan", "tech_chapter"})


def is_tech_chapter_kind(kind: str) -> bool:
    return (kind or "").strip() in TECH_CHAPTER_KINDS


def tech_outline_items(brief: BidBrief) -> list[OutlineItem]:
    return [
        item
        for item in (brief.outlineItems or [])
        if not item.skipped and is_tech_chapter_kind(item.kind)
    ]


def tech_plan_text(brief: BidBrief) -> str:
    """优先使用未跳过章节的草稿，再读统一说明，最后兼容旧表单分项。"""
    drafts = [
        str(getattr(item, "draftBody", "") or "").strip()
        for item in tech_outline_items(brief)
        if str(getattr(item, "draftBody", "") or "").strip()
    ]
    if drafts:
        return "\n\n".join(drafts)
    note = str(getattr(brief, "techPlanNote", "") or "").strip()
    if note:
        return note
    parts = [str(getattr(brief, field, "") or "").strip() for field in LEGACY_TECH_FIELDS]
    return "\n\n".join(part for part in parts if part)


def chapter_draft_text(item, brief: BidBrief) -> str:
    draft = str(getattr(item, "draftBody", "") or "").strip()
    if draft:
        return draft
    note = tech_plan_text(brief)
    if note:
        items = tech_outline_items(brief)
        if len(items) <= 1:
            return note
        n = "".join((getattr(item, "title", "") or "").split())
        if "实施方案" in n or "技术方案" in n or n.endswith("技术标"):
            return note
    return PENDING_DRAFT
