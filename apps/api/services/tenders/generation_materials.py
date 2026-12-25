"""为一次标书生成解析资料。调用方已选定公司资料库，本模块不切换库或写入生成记录。"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.tenders.schema import BidBrief, OutlineItem, PlaceholderItem
from common.errors import AppError, ErrorCode
from db.models.knowledge import KnowledgeDocument

Media = dict[str, list[Path]]
logger = logging.getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class GenerationMaterials:
    """保留目录全量和本标子集。缺项检查用原始附件，渲染和有效期检查只用扫描件。"""

    catalog: list[PlaceholderItem]
    slots: list[PlaceholderItem]
    required_keys: list[str]
    include_keys: list[str]
    media: Media
    company_file_ids: set[str]
    reference_ids: list[str]
    pending_performance: int
    notes: list[str]

    def scan_media(self) -> Media:
        # 保留过滤后为空的键，避免下游从默认目录重新加载被排除的文件。
        return {
            key: [path for path in files if Path(path).suffix.lower() not in {".doc", ".docx"}]
            for key, files in self.media.items()
        }

    async def scoped_facts(self, db: AsyncSession, word_sources: dict[str, Path]) -> list[dict]:
        """已走原文绑定通道的 Word 不再作为 OCR 事实重复传给模型。"""
        from api.services.tenders.library_kb import library_facts

        return [
            fact
            for fact in await library_facts(db)
            if fact.get("fileId") in self.company_file_ids
            and fact.get("fileId") not in word_sources
        ]


def word_candidates(
    brief: BidBrief,
    documents: list[KnowledgeDocument],
) -> tuple[list[dict], dict[str, Path]]:
    """保留不合格候选供复核，只有公司匹配且内容未变的文件可以交给生成器。"""
    from api.services.tenders import library_kb as library
    from api.services.tenders.company_materials import document_matches_company

    by_id = {document.public_id: document for document in documents}
    entries, sources = [], {}
    for document in documents:
        path = library._doc_file_path(document)
        parent = by_id.get(document.parent_id)
        if path is None or path.suffix.lower() not in {".doc", ".docx"} or parent is None:
            continue
        actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        eligible = document_matches_company(document, brief, key=library.key_from_tags(parent.tags))
        eligible = eligible and (not document.content_hash or document.content_hash == actual_hash)
        entries.append(
            dict(
                documentId=document.public_id,
                itemId=parent.public_id,
                title=parent.name,
                hash=actual_hash,
                eligible=eligible,
            )
        )
        if eligible:
            sources[document.public_id] = path
    return entries, sources


def _binding_section(item: OutlineItem) -> dict:
    from api.services.tenders.categories import item_volume

    volume = item_volume(kind=item.kind, title=item.title, key=item.id)
    return dict(item.model_dump(), volume=volume)


def word_binding_outline(brief: BidBrief, entries: list[dict]) -> list[dict]:
    """补入格式章里有原件的漏识别标题，保留原文位置，但不增加目录项。"""
    from docx import Document
    from docx.oxml.ns import qn

    from api.services.tender_shared.word_materials import _region, _toc, section_key, text
    from api.services.tenders.outline import classify_kind
    from api.services.tenders.pdf_format import _word_format_file

    # 历史章节无 ID 时必须可复现，重试时已有绑定仍能定位到同一标题。
    for index, item in enumerate(brief.outlineItems):
        if not item.id:
            item.id = (
                "section_" + hashlib.sha256((str(index) + item.title).encode()).hexdigest()[:20]
            )
    outline = [_binding_section(item) for item in brief.outlineItems]
    original = _word_format_file(brief.invitationId)
    if original is None:
        return outline

    template = Document(original)
    represented = {section_key(item["rawTitle"] or item["title"]) for item in outline}
    source_keys = {section_key(entry["title"]) for entry in entries if entry["eligible"]}
    for index, node in enumerate(template.element.body):
        if node.tag != qn("w:p") or _toc(node):
            continue
        heading = text(node)
        key = section_key(heading)
        if key not in source_keys or key in represented:
            continue
        if len(heading) > 255 or not re.match(r"^\s*\d+[.．、]", heading):
            continue
        seed = (brief.invitationId + str(index) + heading).encode()
        item = OutlineItem(
            id="source_" + hashlib.sha256(seed).hexdigest()[:20],
            title=heading,
            rawTitle=heading,
            kind=classify_kind(heading),
            source="copy",
            tocEligible=False,
        )
        brief.outlineItems.append(item)
        outline.append(_binding_section(item))
        represented.add(key)

    # 同名承诺函需要正文上下文。原文区域无法定位时仍可按标题匹配。
    titles = [row["rawTitle"] or row["title"] for row in outline]
    for row in outline:
        if "承诺函" not in row["title"]:
            continue
        try:
            _, members = _region(template, row["rawTitle"] or row["title"], titles)
            row["context"] = "".join(text(node) for node in members)[:1000]
        except ValueError:
            continue
    return outline


async def _merge_cached_performance(db: AsyncSession, brief: BidBrief) -> int:
    """仅合并已有摘要，未提取的合同留待生成后提示。"""
    from api.services.tenders.extract import merge_performance_lines
    from api.services.tenders.library_kb import (
        count_uncached_performance_files,
        performance_from_library,
    )
    from api.services.tenders.performance import pad_performance_placeholders

    lib_perf = await performance_from_library(
        db, extract_missing=False, bidder_name=brief.bidderName
    )
    pending_perf = await count_uncached_performance_files(db)
    if lib_perf:
        brief.performanceLines = merge_performance_lines(
            brief.performanceLines,
            lib_perf,
            requirement=brief.performanceRequirement,
            preserve_flags=True,
        )

    brief.performanceLines = pad_performance_placeholders(
        brief.performanceLines,
        brief.performanceRequirement,
    )
    return pending_perf


def _select_slots(
    brief: BidBrief, catalog: list[PlaceholderItem]
) -> tuple[list[str], list[str], list[PlaceholderItem]]:
    from api.services.tenders.placeholders import collect_slots, this_bid_keys
    from api.services.tenders.requirement_bid import invitation_text

    required_keys, include_keys = this_bid_keys(
        extra=brief.extraPlaceholders,
        catalog=catalog,
        required_keys=brief.requiredSlotKeys,
        include_keys=brief.includeSlotKeys,
        has_agent=bool(brief.authEnabled),
        outline_items=brief.outlineItems,
        requirements=brief.bidRequirements,
        source_text=invitation_text(brief),
        invitation_id=brief.invitationId,
        material_demands=brief.materialDemands,
    )
    brief.requiredSlotKeys = required_keys
    brief.includeSlotKeys = include_keys
    slots = collect_slots(
        brief.extraPlaceholders,
        catalog=catalog,
        include_keys=include_keys,
        outline_items=brief.outlineItems,
    )
    return required_keys, include_keys, slots


async def _filter_performance(db: AsyncSession, brief: BidBrief, media: Media) -> None:
    from api.services.tenders.library_kb import (
        filter_performance_attachments,
        group_performance_attachments,
    )
    from api.services.tenders.performance import bid_performance_lines

    if "perf" not in media:
        return
    # 分项目附件和总览必须从同一批原始扫描件取数。
    selected = bid_performance_lines(brief.performanceLines)
    grouped = await group_performance_attachments(db, media["perf"], selected)
    media["perf"] = await filter_performance_attachments(db, media["perf"], selected)
    if not media["perf"]:
        media.pop("perf", None)
    for name_key, files in grouped.items():
        if files:
            media[f"perf:{name_key}"] = files


def _replacement_person(brief: BidBrief, persons: list[dict]) -> dict | None:
    """旧键失效时先按证号，再按姓名查找。多条匹配不能任选一人。"""
    number = (brief.legalPersonIdNo or "").strip().upper()
    candidates = []
    if number:
        candidates = [p for p in persons if str(p.get("idNo") or "").strip().upper() == number]
    if not candidates:
        name = "".join((brief.legalPersonName or "").split())
        if name:
            candidates = [p for p in persons if "".join(str(p.get("name") or "").split()) == name]
    if len(candidates) == 1:
        return candidates[0]
    # 兼容早期未保存人员键、库里仅一人的记录。
    return persons[0] if len(persons) == 1 else None


def _resolve_legal_person(brief: BidBrief, persons: list[dict]) -> str:
    """显式人员选择独立于企业证照范围。只有重绑成功才回写人员字段。"""
    picked = (brief.legalPersonKey or "").strip()
    if picked not in {str(p.get("key") or "").strip() for p in persons}:
        if not (brief.legalPersonIdNo or "").strip():
            logger.warning("法定代表人缺少证号，尝试重绑：候选人数=%d", len(persons))
        selected = _replacement_person(brief, persons)
        if selected is not None:
            picked = str(selected.get("key") or "").strip()
            brief.legalPersonKey = picked
            brief.legalPersonName = str(selected.get("name") or "")
            brief.legalPersonGender = str(selected.get("gender") or "")
            brief.legalPersonAge = str(selected.get("age") or "")
            brief.legalPersonIdNo = str(selected.get("idNo") or "")
    if len(persons) > 1 and not picked:
        raise AppError(
            ErrorCode.VALIDATION, "资料库有多位法定代表人，请先选择本标使用的人", status_code=422
        )
    if picked and picked not in {str(p.get("key") or "") for p in persons}:
        raise AppError(
            ErrorCode.VALIDATION, "所选法定代表人不在资料库，请重新选择", status_code=422
        )
    return picked


async def _filter_legal_id(db: AsyncSession, brief: BidBrief, media: Media) -> None:
    from api.services.tenders.library_kb import (
        filter_legal_id_attachments,
        legal_persons_from_library,
    )

    persons = await legal_persons_from_library(db, extract_missing=False)
    picked = _resolve_legal_person(brief, persons)
    if picked and "id_legal" in media:
        media["id_legal"] = await filter_legal_id_attachments(db, media["id_legal"], picked)
        if not media["id_legal"]:
            media.pop("id_legal")


async def prepare_materials(
    db: AsyncSession,
    brief: BidBrief,
    catalog: list[PlaceholderItem],
    *,
    material_owner_id: int | None,
    workbench_attachments: Media | None,
) -> GenerationMaterials:
    """先限定公司资料，再加入本次授权资料。最后由工作台同名附件覆盖库中候选。"""
    from api.services.tenders.company_materials import scoped_library_media
    from api.services.tenders.library_kb import resolve_attachments
    from api.services.tenders.slots import attach_invitation_drawings, list_slot_files

    pending = await _merge_cached_performance(db, brief)
    required_keys, include_keys, slots = _select_slots(brief, catalog)
    # 使用本次组卷的附件目录，确保旧版上传和生成时的本地读取指向同一位置。
    media = await resolve_attachments(db, slots, local_files=list_slot_files)
    media = attach_invitation_drawings(media, brief.invitationId)
    media, company_file_ids, _, company_notes = await scoped_library_media(db, brief, media)
    material_notes, reference_ids = [], []
    if any(c.enabled for c in brief.materialSelections.values()):
        from api.services.tenders.material_store import generation_inputs

        if material_owner_id is None:
            raise AppError(
                ErrorCode.VALIDATION, "新资料缺少所属用户，无法参与生成", status_code=422
            )
        slots, media, material_notes, reference_ids = generation_inputs(
            material_owner_id, brief, slots, media
        )

    await _filter_performance(db, brief, media)
    await _filter_legal_id(db, brief, media)
    if workbench_attachments:
        media.update(workbench_attachments)
    return GenerationMaterials(
        catalog=catalog,
        slots=slots,
        required_keys=required_keys,
        include_keys=include_keys,
        media=media,
        company_file_ids=company_file_ids,
        reference_ids=reference_ids,
        pending_performance=pending,
        notes=[*company_notes, *material_notes],
    )


async def match_attachments(
    db: AsyncSession,
    materials: GenerationMaterials,
    media: Media,
    outcomes: list[dict],
    word_bindings: list[dict],
) -> dict:
    """按实际送入生成器的附件计数，已成功放置的 Word 由装配结果单独核销。"""
    from api.services.tender_shared.word_materials import reconcile_match
    from api.services.tenders.library_kb import list_library_items
    from api.services.tenders.match import build_attachment_match
    from api.services.tenders.placeholders import collect_slots

    library_items = [
        {
            "key": item.key,
            "title": item.title,
            "hint": item.hint,
            "fileCount": len(media.get(item.key) or []),
            "files": [],
        }
        for item in collect_slots(catalog=materials.catalog)
    ]
    report = build_attachment_match(
        library_items or await list_library_items(db),
        required_keys=materials.required_keys,
        include_keys=materials.include_keys,
    )
    return reconcile_match(report, outcomes, word_bindings)
