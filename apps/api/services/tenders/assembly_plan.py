"""组卷规则。按来源选择大纲，逐节确定正文写法，不读写 Word 文件。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

from api.services.tenders.modules import COPY_KINDS, MODULE_KINDS, is_seal_register
from api.services.tenders.money import rmb_figure, rmb_pair, rmb_uppercase
from api.services.tenders.outline import (
    _trim_copied_form_tail,
    can_copy_invite_body,
    compact_title,
    cut_invite_pack_body,
    dedupe_letter_items,
    dedupe_outline_items,
    ensure_appendix_fields,
    ensure_works_letter_fixed,
    fill_copy_blanks,
    is_invite_pack_title,
    is_outline_junk,
    is_policy_statement_title,
    items_for_full,
    items_for_volume,
    letter_role,
    looks_like_quote_form,
    normalize_subset_outline,
    slice_copied_letter_body,
    subset_toc_titles,
)
from api.services.tenders.schema import BidBrief, OutlineItem, PlaceholderItem
from api.services.tenders.title_cleanup import display_title as display_title
from api.services.tenders.title_cleanup import toc_source_title as toc_source_title

# 函/授权/承诺书/印鉴表/邀请书清单有原文就复制，不替换原版结构或自绘格子。
FORM_LAYOUT_KINDS = frozenset({"letter", "auth", "factory", "commitment_copy"})
_COPY_BODY_KINDS = FORM_LAYOUT_KINDS | COPY_KINDS | {"company", "unknown"}
_MODULE_ONLY_KINDS = frozenset(
    {"legal_id", "scan", "performance", "biz_dev", "tech_dev", "tech_plan", "tech_chapter"}
)
_QUAL_PACK_MARKS = ("企业资质", "资质证明", "资质文件", "资格审查资料", "资格证明资料")
# 按标书大纲仍允许按招标表头填报价/偏离；其余函件、身份证明、印鉴、业绩禁止套公司模板
_OUTLINE_FILL_KINDS = frozenset({"quote", "biz_dev", "tech_dev"})
DRAFT_KINDS = frozenset({"tech_plan", "tech_chapter"})


@dataclass(frozen=True, slots=True, kw_only=True)
class AssemblyInputs:
    """一卷的输入。named 保留原始身份供最终脱敏，正文一律使用本卷的 brief。"""

    named: BidBrief
    brief: BidBrief
    volume: str
    native: bool
    anonymous: bool
    render_package: bool
    defer_layout: bool
    qualification_pdf: Path | None
    slots: list[PlaceholderItem]
    media: dict[str, list[Path]]
    facts: list[dict] | None

    @property
    def verbatim(self) -> bool:
        return (self.brief.layoutMode or "").strip() == "outline"

    @property
    def subset(self) -> bool:
        return self.verbatim and (
            self.volume == "technical" or (self.volume == "business" and self.brief.splitSlice)
        )


class Action(Enum):
    GROUP = auto()
    DECLARATION = auto()
    EMPTY_QUOTE = auto()
    QUALIFICATION = auto()
    SCAN = auto()
    BUSINESS_DRAFT = auto()
    TECHNICAL_DRAFT = auto()
    MODULE = auto()
    COPY = auto()
    TITLE = auto()


@dataclass(frozen=True, slots=True)
class Chapter:
    """index 始终指向未过滤的目录位置，正文跳过一节不能让后续书签错位。"""

    index: int
    item: OutlineItem
    kind: str
    action: Action
    raw_body: str = ""


def select_outline(brief: BidBrief, volume: str) -> list[OutlineItem]:
    """需求清单自带分组。未指定卷别时遵循前端传来的顺序。"""
    if brief.requirementsDriven:
        from api.services.tenders.requirement_bid import volume_items

        return volume_items(brief, volume)
    if volume == "full":
        return items_for_full(brief)
    if volume in {"business", "technical"}:
        return items_for_volume(brief, volume)
    items = [
        item
        for item in (brief.outlineItems or [])
        if not item.skipped and (item.kind or "").strip() != "" and not is_outline_junk(item)
    ]
    items = dedupe_letter_items(dedupe_outline_items(items))
    if (brief.layoutMode or "").strip() == "outline":
        items = [item for item in items if not item.skipped]
    return items


def subset_outline(items: list[OutlineItem], volume: str) -> list[OutlineItem]:
    """裁卷后重建层级。技术卷独立编号，不覆盖原始大纲的标题。"""
    normalized = normalize_subset_outline(items)
    if volume != "technical":
        return normalized
    return [
        item.model_copy(update={"rawTitle": shown})
        for item, shown in zip(normalized, subset_toc_titles(normalized), strict=True)
    ]


def _header_only_table(body: str) -> bool:
    raw = (body or "").strip()
    if "|" not in raw:
        return False
    lines = [ln for ln in raw.splitlines() if "|" in ln]
    if len(lines) < 2:
        return True
    for ln in lines[1:]:
        for cell in ln.split("|"):
            t = re.sub(r"\s+", "", cell)
            if not t or re.fullmatch(r"\d{1,2}", t):
                continue
            return False
    return True


def _is_qual_pack_item(item: OutlineItem) -> bool:
    kind = (item.kind or "").strip()
    if kind not in {"scan", "company"}:
        return False
    n = compact_title(item.title)
    return any(k in n for k in _QUAL_PACK_MARKS)


def _content_action(
    brief: BidBrief, item: OutlineItem, kind: str, raw: str, verbatim: bool
) -> Action:
    """已有草稿优先。原版空表可按表头填写，普通卷的偏离表必须走模块。"""
    drafted = bool((item.draftBody or "").strip())
    if brief.autoDraftBizResp:
        if kind == "biz_dev" and brief.bizDeviationLines:
            return Action.MODULE
        if not raw and drafted and is_business_response(item):
            return Action.BUSINESS_DRAFT
    if brief.autoDraftTechPlan and kind in DRAFT_KINDS and drafted:
        return Action.TECHNICAL_DRAFT

    if verbatim:
        if kind in _OUTLINE_FILL_KINDS and (not raw or _header_only_table(raw)):
            return Action.MODULE
        if kind in DRAFT_KINDS and (not raw or drafted):
            return Action.MODULE
        return Action.COPY if raw else Action.TITLE

    if is_seal_register(item):
        return Action.MODULE
    copyable = kind in _COPY_BODY_KINDS or (
        kind == "quote" and bool(raw) and looks_like_quote_form(raw)
    )
    if copyable and kind not in _MODULE_ONLY_KINDS and can_copy_invite_body(kind, raw):
        return Action.COPY
    return Action.MODULE if kind in MODULE_KINDS else Action.TITLE


def is_business_response(item: OutlineItem) -> bool:
    from api.services.tenders.business_draft_policy import chapter_role

    return chapter_role(item) in {"offer", "commitment"}


def iter_chapters(inputs: AssemblyInputs, items: list[OutlineItem]) -> Iterator[Chapter]:
    """过滤只约束正文。需求分组、重复报价以及投标函附录各有独立的保留规则。"""
    brief = inputs.brief
    required = brief.requirementsDriven
    verbatim = inputs.verbatim
    quote_seen = False
    letter_roles: set[str] = set()
    qualification_pending = brief.attachQualifications and inputs.volume != "technical"

    for index, item in enumerate(items):
        kind = (item.kind or "unknown").strip() or "unknown"
        if required and item.id.startswith("req-group-"):
            yield Chapter(index, item, kind, Action.GROUP)
            continue
        if not required:
            if is_policy_statement_title(item.title):
                continue
            if not verbatim and is_invite_pack_title(item.title):
                continue
            if kind == "quote":
                if quote_seen:
                    continue
                quote_seen = True
        if kind == "letter":
            role = letter_role(item.title)
            if verbatim and role == "pack" and not (item.body or "").strip():
                continue
            if not verbatim:
                key = "appendix" if role == "appendix" else "letter"
                if key in letter_roles:
                    continue
                letter_roles.add(key)
            item = item.model_copy(update={"body": slice_copied_letter_body(item.body, item.title)})

        body = (item.body or "").strip()
        if required and kind in {"commitment_copy", "unknown"} and not body:
            yield Chapter(index, item, kind, Action.DECLARATION)
            continue
        if required and kind == "quote" and not brief.quoteLines:
            yield Chapter(index, item, kind, Action.EMPTY_QUOTE)
            continue

        raw = cut_invite_pack_body(body, item.title)
        if qualification_pending and _is_qual_pack_item(item):
            action = Action.QUALIFICATION
            qualification_pending = False
        elif kind == "scan":
            action = Action.SCAN
        else:
            action = _content_action(brief, item, kind, raw, verbatim)
        yield Chapter(index, item, kind, action, raw)


def filled_copy_body(chapter: Chapter, brief: BidBrief, *, works: bool, verbatim: bool) -> str:
    """只填已有函件的空位，工程投标函与附录分别补齐各自的字段。"""
    item, kind, raw_body = chapter.item, chapter.kind, chapter.raw_body
    # 普通函件的“联系人”允许法人回退；授权委托书代理人槽位使用独立判据。
    contact = (brief.agentName or "").strip() or (brief.legalPersonName or "").strip()
    # 费用为零和费用未提供是两种情况。主函与附录使用同一组金额文本。
    safety_fee = rmb_pair(brief.safetyFeeYuan) if brief.safetyFeeYuan is not None else ""
    provisional = rmb_pair(brief.provisionalYuan) if brief.provisionalYuan is not None else ""
    prime_cost = rmb_pair(brief.primeCostYuan) if brief.primeCostYuan is not None else ""
    bid_bond = rmb_pair(brief.bidBondYuan) if brief.bidBondYuan is not None else ""
    filled = fill_copy_blanks(
        raw_body,
        bidder=brief.bidderName,
        project=brief.projectName,
        tenderer=brief.tenderer,
        legal=brief.legalPersonName,
        bid_date=brief.bidDate,
        phone=brief.bidderPhone,
        address=brief.bidderAddress,
        contact=contact,
        agent=(brief.agentName or "").strip(),
        delivery_days=brief.deliveryDays,
        validity_days=brief.bidValidityDays,
        quality=brief.quality,
        price_cn=rmb_uppercase(brief.bidPriceYuan) if brief.bidPriceYuan else "",
        price_en=rmb_figure(brief.bidPriceYuan) if brief.bidPriceYuan else "",
        extra_note=(brief.extraNote or "").strip() or "无",
        website=brief.bidderWebsite or "",
        fax=brief.bidderFax or "",
        postcode=brief.bidderPostcode or "",
        email=brief.bidderEmail or "",
        works=works,
        safety_fee=safety_fee,
        provisional=provisional,
        prime_cost=prime_cost,
        bid_bond=bid_bond,
        pm_name=brief.pmName or "",
        pm_cert=brief.pmCertNo or "",
        pm_grade=brief.pmGrade or "",
        defect_period=(brief.defectPeriod or "").strip(),
        perf_bond=(brief.perfBond or "").strip(),
    ).strip()
    role = letter_role(item.title) if kind == "letter" else ""
    if filled and kind == "letter" and works and role != "appendix" and not verbatim:
        filled = ensure_works_letter_fixed(
            filled,
            quality=brief.quality or "",
            valid_days=brief.bidValidityDays,
            bid_bond=bid_bond,
        ).strip()
    if filled and kind == "letter" and role == "appendix" and not verbatim:
        valid = ""
        if brief.bidValidityDays:
            valid = f"自投标截止之日起{int(brief.bidValidityDays)}日历天"
        filled = ensure_appendix_fields(
            filled,
            project=brief.projectName,
            bidder=brief.bidderName,
            scope=brief.bidContent or "",
            price=rmb_pair(brief.bidPriceYuan) if brief.bidPriceYuan else "",
            safety_fee=safety_fee,
            provisional=provisional,
            prime_cost=prime_cost,
            pm_name=brief.pmName or "",
            pm_cert=brief.pmCertNo or "",
            valid=valid,
            defect=(brief.defectPeriod or "").strip(),
            perf_bond=(brief.perfBond or "").strip(),
            grade=(brief.pmGrade or "").strip(),
        ).strip()
    filled = cut_invite_pack_body(filled, item.title)
    if kind == "commitment_copy" or "响应书" in compact_title(item.title):
        filled = _trim_copied_form_tail(filled, item.title)
    return filled
