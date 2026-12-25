"""通用标书的单卷生成、双卷合并与交付。Word 写入顺序见 volume_document.py。"""

from __future__ import annotations

import logging
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from api.services.tenders.assets import (
    chapter5_template_status,
    find_qualification_pdf,
    tenders_output_dir,
)
from api.services.tenders.assets import (
    resolve_output_file as resolve_output_file,
)
from api.services.tenders.schema import BidBrief, PlaceholderItem, default_brief
from api.services.tenders.slots import list_slots_status
from api.services.tenders.volume_document import VolumeDocument
from common.config import get_settings

logger = logging.getLogger("api.tenders.generate")

_UNSAFE = re.compile(r'[\\/:*?"<>|\s]+')


def safe_download_name(project_name: str, *, suffix: str) -> str:
    stem = _UNSAFE.sub("-", (project_name or "").strip())[:40].strip("-") or "bid"
    return f"{stem}-{suffix}"


def qualification_status() -> dict[str, object]:
    path = find_qualification_pdf()
    return {
        "found": path is not None,
        "pathHint": str(path) if path else "storage/tender-assets/qualifications.pdf",
        "sizeBytes": path.stat().st_size if path else 0,
    }


def generate_volume(brief: BidBrief) -> str:
    v = (getattr(brief, "generateVolume", None) or "").strip()
    return v if v in {"business", "technical", "full"} else "business"


def generate_bid(
    brief: BidBrief,
    *,
    catalog_slots: list[PlaceholderItem] | None = None,
    catalog_media: dict[str, list[Path]] | None = None,
    catalog_facts: list | None = None,
    word_bindings: list[dict] | None = None,
    word_sources: dict | None = None,
) -> dict[str, object]:
    """生成一卷并返回文件引用、告警与质量报告。记录保存和审批由 records 负责。

    会回写 brief 的生成日期、资料需求和标题来源。双卷调用必须分别传入各自的 brief。
    """
    from api.services.tenders.company_identity import guard_draft_subjects, missing_company_notes
    from api.services.tenders.material_intents import coverage, prepare_structural_demands
    from api.services.tenders.native_outline import prefer_native_format

    # 先核对草稿主体，再允许组卷器接触文件。封面日期不沿用历史草稿。
    brief.bidDate = date.today().isoformat()
    prepare_structural_demands(brief, catalog_slots)
    native = prefer_native_format(brief)
    warnings = list(guard_draft_subjects(brief))
    volume = generate_volume(brief)
    stem = uuid4().hex[:12]
    doc = VolumeDocument(
        brief=brief,
        path=tenders_output_dir() / f"{stem}.docx",
        volume=volume,
        catalog_slots=catalog_slots,
        catalog_media=catalog_media,
        catalog_facts=catalog_facts,
        warnings=warnings,
    )
    qualification, attachment_notes = _qualification_for_volume(brief, volume)
    doc.assemble(qualification)
    word_outcomes = doc.fill_word_materials(word_bindings, word_sources)
    form_cleanup = doc.fill_forms_and_invitation()

    # 资料匹配可能在组卷过程中补充缺件提示，按既有展示顺序汇总。
    warnings.extend(note for note in brief.materialIntentNotes if note not in warnings)
    warnings.extend(attachment_notes)
    warnings.extend(note for note in missing_company_notes(brief) if note not in warnings)

    doc.recover_toc(native=native)
    toc = doc.finalize_layout()
    images = _inspect_images(doc.path, warnings)
    quality, scoring = _check_scoring(doc)

    return {
        **_delivery_files(doc, qualification),
        "warnings": warnings,
        "imageQuality": {volume: images},
        "tocAudit": {volume: toc},
        "wordMaterialOutcomes": word_outcomes,
        "formPlaceholderCleanup": {volume: form_cleanup},
        "defaultsUsed": brief.bidderName,
        "generateVolume": volume,
        "materialCoverage": {volume: coverage(brief, volume)},
        "materialIntentComplete": brief.materialIntentComplete,
        "scoringUniqueness": quality,
        "scoringGeneration": scoring,
        "headingStyleReport": getattr(brief, "_heading_style_report", {}),
    }


def _qualification_for_volume(brief: BidBrief, volume: str) -> tuple[Path | None, list[str]]:
    """只有商务卷可以附带单独的资质 PDF，且必须先核对所属公司。"""
    if not brief.attachQualifications or volume != "business":
        return None, []
    source = find_qualification_pdf()
    if source is None:
        return None, []

    from api.services.tenders.assets import qualification_matches_company

    if not qualification_matches_company(source, brief.bidderName):
        return None, ["资质附件所属公司不符或尚未核验，未采用；请在资料库按本次投标人上传并核验"]
    return source, []


def _delivery_files(doc: VolumeDocument, qualification: Path | None) -> dict[str, str | None]:
    """只在终检完成后复制附件。下游记录依赖未生成的卷保留原来的空值。"""
    project = doc.brief.projectName
    files: dict[str, str | None] = {
        "docxFile": None,
        "techDocxFile": None,
        "pdfFile": None,
        "downloadName": "",
        "techDownloadName": None,
        "pdfDownloadName": None,
    }
    if doc.volume == "technical":
        files["techDocxFile"] = doc.path.name
        files["techDownloadName"] = safe_download_name(project, suffix="技术标.docx")
        return files

    files["docxFile"] = doc.path.name
    suffix = "投标文件.docx" if doc.volume == "full" else "商务标.docx"
    files["downloadName"] = safe_download_name(project, suffix=suffix)
    if qualification is not None:
        pdf_path = doc.path.with_suffix(".pdf")
        shutil.copy2(qualification, pdf_path)
        files["pdfFile"] = pdf_path.name
        files["pdfDownloadName"] = safe_download_name(project, suffix="资质文件.pdf")
    return files


def _inspect_images(dest: Path, warnings: list[str]) -> dict:
    """依据最终排版尺寸提示低清图片，保持逐图告警顺序。"""
    from api.services.tender_shared.image_quality import inspect_docx

    image_quality = inspect_docx(dest)
    for image in image_quality["images"]:
        if image.get("lowResolution"):
            warnings.append(
                f"附件图片清晰度不足：{image['part']}，像素 {image['pixels']}，"
                f"排版 {image['widthCm']}×{image['heightCm']} cm，"
                f"有效 DPI {image['effectiveDpi']}，建议至少 220 DPI。"
            )
        elif image.get("error"):
            warnings.append(f"附件图片检查失败：{image['part']}，{image['error']}")
    return image_quality


def _is_scoring_body(text: str) -> bool:
    return (
        "我方" in text
        and (len(text) >= 60 or "我方针对" in text)
        and not text.startswith(("投标人", "法定代表人", "日期"))
    )


def _section_scoring_texts(paragraphs: list[str], sections: list) -> list[str]:
    """同名标题通常先出现在目录里，从后往前找正文，再按该节评分项数截取。"""
    selected = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        title = str(section.get("section") or "").strip()
        wanted = len(section.get("items") or [])
        if not title or not wanted:
            continue
        start = next(
            (
                i
                for i in reversed(range(len(paragraphs)))
                if paragraphs[i].split("\t", 1)[0].strip() == title
            ),
            None,
        )
        if start is None:
            continue
        for i in range(start + 1, len(paragraphs)):
            text = paragraphs[i]
            if re.match(r"^[一二三四五六七八九十百]+、", text):
                break
            if _is_scoring_body(text):
                selected.append(text)
                wanted -= 1
                if not wanted:
                    break
    return selected


def _scoring_texts_for_quality(
    dest: Path,
    catalog_facts: list | None,
    generation_metadata: dict | None = None,
) -> list[str]:
    """重复度比较需要至少两段。依次尝试本卷章节、全部正文、资料库草稿。"""
    from docx import Document

    try:
        paragraphs = [str(p.text or "").strip() for p in Document(str(dest)).paragraphs]
        if isinstance(generation_metadata, dict):
            sections = generation_metadata.get("sections")
            if isinstance(sections, list):
                selected = _section_scoring_texts(paragraphs, sections)
                if len(selected) >= 2:
                    return selected
        candidates = [text for text in paragraphs if _is_scoring_body(text)]
        if len(candidates) >= 2:
            return candidates
    except Exception:
        logger.debug("评分正文读取失败，回退到评分草稿", exc_info=True)

    texts = []
    for fact in catalog_facts or []:
        if not isinstance(fact, dict) or not isinstance(fact.get("_scoring_drafts"), dict):
            continue
        for value in fact["_scoring_drafts"].values():
            if isinstance(value, dict):
                value = value.get("text") or ""
            if str(value or "").strip():
                texts.append(str(value).strip())
    return texts


def _has_degraded_scoring(generation: dict | None) -> bool:
    if not isinstance(generation, dict):
        return False
    for section in generation.get("sections", []):
        if not isinstance(section, dict):
            continue
        if any(
            isinstance(item, dict) and item.get("degraded") for item in section.get("items") or []
        ):
            return True
    return False


def _check_scoring(doc: VolumeDocument) -> tuple[dict, dict]:
    """技术卷优先采用组卷时保存的评分结果，避免用整卷文本覆盖分节诊断。"""
    from api.services.tenders.qa import load_qa_bundle
    from api.services.tenders.scoring_quality import scoring_uniqueness

    stem = doc.path.stem
    metadata = getattr(doc.brief, "scoringMetadata", {})
    texts = _scoring_texts_for_quality(doc.path, doc.catalog_facts, metadata)
    technical_qa = load_qa_bundle(stem).get(doc.volume, {}) if doc.volume == "technical" else {}
    scoring_quality = technical_qa.get("scoringUniqueness") or scoring_uniqueness(texts)
    logger.warning(
        "scoring uniqueness: max Jaccard = %.3f (pair=%s), dup_count=%d, severe_count=%d",
        scoring_quality["max_jaccard"],
        scoring_quality["max_pair"],
        scoring_quality["dup_count"],
        scoring_quality["severe_count"],
    )
    if scoring_quality["severe_count"] > 0 and "内容重复度超标" not in doc.warnings:
        doc.warnings.append("内容重复度超标")

    scoring_generation = technical_qa.get("scoringGeneration") or metadata
    if _has_degraded_scoring(scoring_generation):
        doc.warnings.append("评分项正文生成不足，已按兜底模式输出，请核对")
    try:
        from api.services.tenders.qa import save_scoring_generation_quality

        save_scoring_generation_quality(
            stem, doc.volume, scoring_quality, generation=scoring_generation
        )
    except Exception:
        # 单独保存诊断信息失败不影响已生成文件，调用方仍能取得下方返回的指标。
        logger.exception("评分重复度 QA sidecar 写入失败")
    return scoring_quality, scoring_generation


_MERGE_KEYS = (
    "docxFile",
    "techDocxFile",
    "pdfFile",
    "downloadName",
    "techDownloadName",
    "pdfDownloadName",
)


def merge_generated(base: dict[str, object], extra: dict[str, object]) -> dict[str, object]:
    """以商务卷为主，按既有白名单合并文件、缺件与质量信息，不覆盖已存在的文件名。"""
    out = dict(base)
    for key in _MERGE_KEYS:
        if extra.get(key) and not out.get(key):
            out[key] = extra[key]
    notes = list(out.get("warnings") or [])
    for note in extra.get("warnings") or []:
        if note not in notes:
            notes.append(note)
    out["warnings"] = notes
    out["materialCoverage"] = {
        **(base.get("materialCoverage") or {}),
        **(extra.get("materialCoverage") or {}),
    }
    out["imageQuality"] = {**(base.get("imageQuality") or {}), **(extra.get("imageQuality") or {})}
    out["wordMaterialOutcomes"] = [
        *(base.get("wordMaterialOutcomes") or []),
        *(extra.get("wordMaterialOutcomes") or []),
    ]
    out["formPlaceholderCleanup"] = {
        **(base.get("formPlaceholderCleanup") or {}),
        **(extra.get("formPlaceholderCleanup") or {}),
    }
    out["generateBoth"] = True
    return out


def generate_pair(
    brief: BidBrief,
    *,
    catalog_slots: list[PlaceholderItem] | None = None,
    catalog_media: dict[str, list[Path]] | None = None,
    catalog_facts: list | None = None,
    word_bindings: list[dict] | None = None,
    word_sources: dict | None = None,
) -> dict[str, object]:
    """并发生成商务卷和技术卷，按商务、技术的固定顺序合并结果及错误。"""
    kw = dict(
        catalog_slots=catalog_slots,
        catalog_media=catalog_media,
        catalog_facts=catalog_facts,
        word_bindings=word_bindings,
        word_sources=word_sources,
    )
    # 报价留在商务卷，不另出一册。显式分册优先于识别建议，普通单卷调用保持原样。
    slice_biz = (
        bool(brief.splitSlice) or (getattr(brief, "volumeAdvice", None) or "").strip() == "split"
    )
    biz = brief.model_copy(
        update={"generateVolume": "business", "generateBoth": False, "splitSlice": slice_biz}
    )
    tech = brief.model_copy(
        update={"generateVolume": "technical", "generateBoth": False, "splitSlice": False}
    )
    # 两卷各自写文件。先提交两个任务再等待，避免先完成的技术卷改变合并顺序。
    pair_started = perf_counter()
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="tender-volume") as pool:
        business_future = pool.submit(generate_bid, biz, **kw)
        technical_future = pool.submit(generate_bid, tech, **kw)
    # 退出线程池时两卷都已结束。按业务顺序取结果，确保双失败时优先报告商务卷。
    business = business_future.result()
    technical = technical_future.result()
    logger.info(
        "perf stage=组卷 volumes=business,technical seconds=%.3f", perf_counter() - pair_started
    )
    from api.services.tenders.material_intents import sync_material_outcomes

    sync_material_outcomes(brief, biz)
    sync_material_outcomes(brief, tech)
    return merge_generated(business, technical)


def volume_pair_status(
    vol: str, *, business_ready: bool, technical_ready: bool
) -> dict[str, object]:
    if (vol or "").strip() == "full":
        return {
            "generateVolume": "full",
            "otherVolume": "",
            "otherVolumeReady": True,
            "otherVolumeNote": "",
        }
    cur = vol if vol in {"business", "technical"} else "business"
    other = "technical" if cur == "business" else "business"
    ready = technical_ready if other == "technical" else business_ready
    cur_label = "技术标" if cur == "technical" else "商务标"
    other_label = "技术标" if other == "technical" else "商务标"
    note = "" if ready else f"本次生成的是{cur_label}，{other_label}尚未生成"
    return {
        "generateVolume": cur,
        "otherVolume": other,
        "otherVolumeReady": ready,
        "otherVolumeNote": note,
    }


def defaults_payload(extra: list[PlaceholderItem] | None = None) -> dict[str, object]:
    brief = default_brief()
    data = brief.model_dump()
    data["qualification"] = qualification_status()
    data["chapter5Template"] = chapter5_template_status()
    data["slots"] = list_slots_status(extra)
    data["docPreview"] = get_settings().doc_preview_engine
    return data


async def defaults_payload_kb(
    db,
    extra: list[PlaceholderItem] | None = None,
    *,
    created_by: int | None = None,
) -> dict[str, object]:
    from api.services.tenders.library_kb import library_payload_kb, list_slots_status_kb

    del created_by
    data = defaults_payload(extra)
    data["slots"] = await list_slots_status_kb(db, extra)
    lib = await library_payload_kb(db)
    data["libraryBaseId"] = lib.get("baseId")
    return data
