"""商务标 / 技术标：资格项废标，技术方案扣分。"""

from __future__ import annotations

from api.services.tenders import tech_text
from api.services.tenders.material_slots import TECH_DRAWING_KEY
from api.services.tenders.schema import BidBrief, PlaceholderItem
from api.services.tenders.tech_text import tech_outline_items, tech_plan_text
from api.services.tenders.volume_rules import (
    BUSINESS_SLOT_KEYS as BUSINESS_SLOT_KEYS,
    TECHNICAL_SLOT_KEYS as TECHNICAL_SLOT_KEYS,
    is_volume_label as is_volume_label,
    item_volume as item_volume,
    slot_volume,
    title_goes_technical as title_goes_technical,
)

HIGH_DISQUALIFY_KEYS = frozenset({"id_legal", "id_agent", "bond", "seal", "finance", "credit"})

LEGACY_TECH_FIELDS = tech_text.LEGACY_TECH_FIELDS
TECH_CHAPTERS: tuple[tuple[str, str, str], ...] = (
    ("techPlanNote", "技术方案说明", "按本邀请书各技术章起草，缺事实标待补充，不要编造数量"),
)

PENDING_DRAFT = tech_text.PENDING_DRAFT
PENDING_FACT = tech_text.PENDING_FACT
TECH_CHAPTER_KINDS = tech_text.TECH_CHAPTER_KINDS
is_tech_chapter_kind = tech_text.is_tech_chapter_kind
chapter_draft_text = tech_text.chapter_draft_text


def is_high_disqualify(key: str) -> bool:
    return key in HIGH_DISQUALIFY_KEYS


def tech_plan_body(brief: BidBrief) -> str:
    text = tech_plan_text(brief)
    if text:
        return text
    return PENDING_DRAFT


def technical_soft_issues(
    brief: BidBrief,
    *,
    slots: list[PlaceholderItem] | None = None,
    media: dict | None = None,
    required_keys: list[str] | None = None,
) -> list[str]:
    """技术标缺项：生成时写入警告，不阻止出 Word。"""
    issues: list[str] = []
    if not any((row.requirement or "").strip() for row in (brief.deviationLines or [])):
        issues.append("技术标：尚未填写技术偏差表，未响应招标技术要求会大量扣分")
    empty_chaps = [
        item.title
        for item in tech_outline_items(brief)
        if not str(getattr(item, "draftBody", "") or "").strip()
    ]
    if empty_chaps:
        issues.append(f"技术标：{len(empty_chaps)} 章尚未起草（{empty_chaps[0]}）")
    elif not tech_plan_text(brief):
        issues.append("技术标：技术方案尚未起草")
    if getattr(brief, "autoDraftTechPlan", False):
        body = "\n".join((item.draftBody or "") for item in tech_outline_items(brief))
        from api.services.tenders.assets import load_invitation_text
        from api.services.tenders.technical_scoring import is_scoring, technical_requirements

        reqs = technical_requirements(brief, load_invitation_text(brief.invitationId))
        covered = {"".join((line.requirement or "").split()) for line in brief.deviationLines}
        # 评分点只核对目标章节，偏离表只核对非评分要求。
        missing = [
            r.text for r in reqs if not is_scoring(r) and "".join(r.text.split()) not in covered
        ]
        if missing:
            issues.append(f"技术标：{len(missing)} 条技术要求未列入偏离表（{missing[0][:32]}）")
        titles_with_body = {
            item.title for item in tech_outline_items(brief) if (item.draftBody or "").strip()
        }
        score_gaps = [
            r.text
            for r in reqs
            if is_scoring(r) and r.targetTitle and r.targetTitle not in titles_with_body
        ]
        if score_gaps:
            issues.append(f"技术标：{len(score_gaps)} 个评分点对应章节正文仍为空（{score_gaps[0][:32]}）")
        unlocated = [line.requirement for line in brief.deviationLines
                     if "章节位置【待补充】" in (line.response or "")]
        if unlocated:
            issues.append(f"技术标：{len(unlocated)} 条技术偏离尚未定位正文章节")
        if brief.projectName and brief.projectName not in body:
            issues.append("技术标：正文未引用本项目名称，请核对项目事实")
        if "【待补充】" in body:
            issues.append(f"技术标：正文有 {body.count('【待补充】')} 处事实待补充")
    drawing_files = media.get(TECH_DRAWING_KEY) or [] if isinstance(media, dict) else []
    if not drawing_files:
        issues.append("技术标：尚未上传本项目图纸")
    from api.services.tenders.performance import (
        bid_performance_lines,
        is_perf_placeholder,
        performance_match_issues,
        requirement_active,
    )

    selected = bid_performance_lines(brief.performanceLines or [])
    real = [row for row in selected if not is_perf_placeholder(row)]
    if requirement_active(brief.performanceRequirement):
        if not real:
            issues.append("商务标：类似业绩未从资料库匹配到，已按招标要求占位")
        else:
            issues.extend(performance_match_issues(brief.performanceLines, brief.performanceRequirement))
    required = set(required_keys or [])
    for item in slots or []:
        if slot_volume(item.key, item.title) != "technical":
            continue
        if item.key in required or item.key == TECH_DRAWING_KEY:
            continue
        files = media.get(item.key) if isinstance(media, dict) else None
        if not files:
            issues.append(f"技术标：{item.title or item.key}未上传，可能扣分")
    return issues


def business_soft_issues(brief: BidBrief) -> list[str]:
    """Report unanswered commercial clauses without rewriting bid content."""
    if not getattr(brief, "autoDraftBizResp", False):
        return []
    from api.services.tenders.assets import load_invitation_text
    from api.services.tenders.gen_biz_resp import business_requirements, _chapter_role

    requirements = business_requirements(brief, load_invitation_text(brief.invitationId))
    covered = {"".join((row.requirement or "").split()) for row in brief.bizDeviationLines
               if (row.response or "").strip() and "【待补充】" not in row.response
               and (row.deviation or "").strip() != "待确认"}
    missing = [r.text for r in requirements if "".join(r.text.split()) not in covered]
    notes = [f"商务标：{len(missing)} 条商务要求仍待核实或响应（{missing[0][:32]}）"] if missing else []
    roles = {_chapter_role(i) for i in brief.outlineItems if not i.skipped and (i.draftBody or "").strip()}
    for role, label in (("offer", "商务优惠及特殊承诺"), ("commitment", "响应承诺正文")):
        if role not in roles:
            notes.append(f"商务标：{label}正文未生成或需人工补充")
    return notes
