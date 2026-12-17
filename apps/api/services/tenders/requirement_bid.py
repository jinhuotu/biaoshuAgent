"""决定是否采用需求模式，并在生成后检查交付结构。"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

from api.services.tenders import format_source
from api.services.tenders.format_index import missing_format_parts
from api.services.tenders.format_source import invitation_text
from api.services.tenders.native_outline import prefer_native_format
from api.services.tenders.requirement_outline import (
    _GROUPS as _GROUPS,
)
from api.services.tenders.requirement_outline import (
    has_submission_requirements,
    synthesize_outline,
    volume_items,
)
from api.services.tenders.schema import BidBrief


def format_completeness(brief: BidBrief) -> tuple[bool, list[str]]:
    path = format_source.word_format_file(brief.invitationId)
    if path is None:
        return False, ["封面要素", "目录骨架"]
    missing = missing_format_parts(Document(str(path)), brief.projectName)
    return not missing, missing


def prepare_requirements_bid(brief: BidBrief, *, text: str | None = None) -> list[str]:
    """先恢复原版，再判断是否需要合成大纲。无上传依据时沿用已有流程。"""
    if prefer_native_format(brief):
        return []
    if not brief.requirementsDriven and not brief.invitationId:
        return []
    text = invitation_text(brief) if text is None else text
    missing: list[str] = []
    # 原版已在入口优先处理。显式需求模式跳过自动触发条件和完整性检查。
    if not brief.requirementsDriven:
        if not has_submission_requirements(brief, text):
            return []
        complete, missing = format_completeness(brief)
        if complete:
            return []

    brief.requirementsDriven = True
    brief.layoutMode = "requirements"
    added = synthesize_outline(brief, text)
    brief.documentFormat = brief.documentFormat.model_copy(
        update={
            "coverRequired": True,
            "coverShowProject": True,
            "coverShowTenderNo": True,
            "coverShowBidder": True,
            "coverShowDate": True,
            "coverNeedSeal": True,
            "tocNeedPageNos": True,
            "pageNumberPos": (
                "bottom-center"
                if brief.documentFormat.pageNumberPos == "none"
                else brief.documentFormat.pageNumberPos
            ),
        }
    )
    notes = [
        "格式章不完整，已按全文招标要求综合大纲并生成完整封面、目录和正文"
        + ("（缺少：" + "、".join(missing) + "）" if missing else "")
    ]
    if added:
        notes.append("按招标要求补齐章节：" + "、".join(added))
    return notes


def complete_requirements_docx(path: Path, brief: BidBrief, volume: str) -> list[str]:
    """Check generated structures and report missing facts/evidence without asserting compliance."""
    from api.services.tenders.word_bookmarks import _pageref_bookmark

    doc = Document(path)
    body = doc.element.body
    text = "\n".join(p.text for p in doc.paragraphs)
    notes = ["综合组卷章节：" + "、".join(item.title for item in volume_items(brief, volume))]
    missing = []
    if "投 标 文 件" not in text and "投标文件" not in text:
        missing.append("封面")
    entries = [p for p in doc.paragraphs if _pageref_bookmark(p)]
    if not entries:
        missing.append("目录页码域")
    names = {n.get(qn("w:name")) for n in body.iter(qn("w:bookmarkStart"))}
    if any(
        _pageref_bookmark(p) not in names or not p.text.rsplit("\t", 1)[-1].isdigit()
        for p in entries
    ):
        missing.append("目录页码/正文书签待核对")
    if not any(
        "PAGE" in (n.text or "")
        for sec in doc.sections
        for n in sec.footer._element.iter(qn("w:instrText"))
    ):
        missing.append("页码")
    if "盖章" not in text and "公章" not in text:
        missing.append("盖章位")
    if "签字" not in text and "签章" not in text:
        missing.append("签字位")
    if volume != "technical":
        if not any(item.kind == "quote" for item in volume_items(brief, volume)):
            missing.append("报价章节")
        if not brief.quoteLines:
            notes.append("【待补充】未提供分项报价清单，已保留报价章节；须核对投标总价及报价明细")
        if brief.bidPriceYuan <= 0:
            notes.append("【待补充】投标总价未填写，请核实后定稿")
    if missing:
        notes.append("完整性自检待核对：" + "、".join(missing))
    else:
        notes.append(
            "完整性结构自检：封面、目录页码域、正文书签、签字盖章位、连续页码"
            + ("、报价章节齐全" if volume != "technical" else "齐全")
        )
    pending = [
        item.title
        for item in volume_items(brief, volume)
        if not item.id.startswith("req-group-")
        and item.kind
        in {
            "tech_plan",
            "tech_chapter",
            "commitment_copy",
        }
        and not item.draftBody.strip()
    ]
    if pending:
        notes.append("【待补充】资料或响应正文仍需核验：" + "、".join(pending))
    skipped = [item.title for item in brief.outlineItems if item.skipped and item.required]
    if skipped:
        notes.append("完整性自检：已手动跳过必需章节，请核对提交要求：" + "、".join(skipped))
    notes.append("结构齐全不代表资格或响应已满足；证照、声明事实、签章和报价须核实后定稿")
    return notes
