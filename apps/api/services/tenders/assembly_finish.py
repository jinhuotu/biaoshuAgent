"""组卷落盘后的处理。写入器可能直接重写文件，下一步必须读取最新版本。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from docx import Document
from docx.document import Document as WordDocument
from docx.text.paragraph import Paragraph

from api.services.tenders.assembly_plan import AssemblyInputs
from api.services.tenders.schema import BidBrief, DocumentFormat
from api.services.tenders.title_cleanup import toc_source_title
from api.services.tenders.word_fields import normalize_document_colors

logger = logging.getLogger("api.tenders.assemble")


def _complete_content(
    path: Path, inputs: AssemblyInputs, notes: list[str], preserve_headings: bool
) -> None:
    """技术包、材料实放检查、商务响应依赖前一步已保存的结果。"""
    brief, vol = inputs.brief, inputs.volume
    if inputs.render_package:
        from api.services.tenders.technical_render import render

        document = Document(path)
        named = inputs.named.model_copy(update={"technicalPackage": brief.technicalPackage})
        notes.extend(render(document, named, preserve_headings=preserve_headings))
        document.save(path)
    if brief.materialDemands:
        from api.services.tenders.material_intents import enforce_material_outcomes

        document = Document(path)
        notes.extend(
            enforce_material_outcomes(
                document, brief, media=inputs.media, slots=inputs.slots, volume=vol or "business"
            )
        )
        document.save(path)
    if brief.autoDraftBizResp and vol != "technical":
        from api.services.tenders.business_render import finalize_business_responses

        document = Document(path)
        options = {"full_bid": True} if vol == "full" else {}
        notes.extend(finalize_business_responses(document, brief, **options))
        document.save(path)


def _reconcile_format(
    path: Path, inputs: AssemblyInputs, notes: list[str], preserve_headings: bool
) -> None:
    """合卷重建统一目录。单卷原件重新定位后才可撤掉旧的定位提示。"""
    brief, vol = inputs.brief, inputs.volume
    if vol == "full":
        from api.services.tenders.pdf_format import unify_full_docx

        unify_full_docx(path, brief, link_toc=inputs.verbatim, preserve_headings=preserve_headings)
    elif inputs.native:
        from api.services.tenders.native_format import drop_legacy_toc_bookmarks, ensure_toc_rows
        from api.services.tenders.pdf_format import _word_format_file

        document = Document(path)
        drop_legacy_toc_bookmarks(document)
        ensure_toc_rows(
            document,
            brief,
            volume=vol,
            preserve_headings=preserve_headings,
            resolve_format=_word_format_file,
        )
        document.save(path)
        notes[:] = [note for note in notes if "目录未定位条目" not in note]
    if brief.requirementsDriven:
        from api.services.tenders.requirement_bid import complete_requirements_docx

        notes.extend(complete_requirements_docx(path, brief, vol))


def _finalize_directory(
    path: Path, inputs: AssemblyInputs, notes: list[str], preserve_headings: bool
) -> None:
    """先校验资料唯一性，再依据最终正文定位目录。技术卷可单独设置起始页。"""
    from api.services.tenders.material_layout import mark_repeating_headers
    from api.services.tenders.section_materials import (
        remove_repeated_child_modules,
        validate_material_uniqueness,
    )
    from api.services.tenders.technical_toc import finalize

    document = Document(path)
    removed = remove_repeated_child_modules(document)
    validate_material_uniqueness(document)
    mark_repeating_headers(document)
    page_format = inputs.brief.documentFormat
    if inputs.volume == "technical":
        spec = page_format.technicalFormat
        page_format = DocumentFormat(
            pageNumberStart=spec.pageNumberStart if spec.pageStartSet else "body"
        )
    notes.extend(
        finalize(
            document,
            inputs.brief,
            page_format,
            facts=inputs.facts,
            slots=inputs.slots,
            media=inputs.media,
            layout=False,
            preserve_headings=preserve_headings,
        )
    )
    document.save(path)
    if removed:
        notes.append(
            f"Removed {removed} repeated child modules already present in the source section"
        )


def _finalize_technical(path: Path, inputs: AssemblyInputs, notes: list[str]) -> None:
    """先对完整正文脱敏，再按原有文件名写入技术卷评分明细。"""
    if inputs.anonymous:
        from api.services.tenders.classifier import ANON_DEFER_NOTE
        from api.services.tenders.pdf_format import scrub_anonymous_docx

        scrub_anonymous_docx(path, inputs.named)
        if ANON_DEFER_NOTE not in notes:
            notes.append(ANON_DEFER_NOTE)
    vol = inputs.volume
    qa = inputs.brief.technicalPackage.get("qa") if vol == "technical" else None
    if qa:
        qa_row = {
            "volume": vol,
            "source": "generated",
            "scoringUniqueness": qa["scoringUniqueness"],
            "scoringGeneration": {"sections": [{"items": qa.get("scoringItems", [])}]},
        }
        Path(path).with_suffix(".qa.json").write_text(
            json.dumps({vol: qa_row}, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def _heading_size(paragraph: Paragraph) -> float | None:
    for run in paragraph.runs:
        if run.font.size is not None:
            return run.font.size.pt
    style = paragraph.style
    while style is not None and style.font.size is None:
        style = style.base_style
    return style.font.size.pt if style is not None and style.font.size is not None else None


def _normalize_headings(document: WordDocument, named: BidBrief, notes: list[str]) -> None:
    from api.services.tenders.heading_style import (
        apply_heading_styles,
        normalize_heading_paragraphs,
        resolve_heading_points,
    )

    points = resolve_heading_points(document)
    apply_heading_styles(document, points)
    heading_changes = normalize_heading_paragraphs(document, points)
    violations = []
    for index, paragraph in enumerate(document.paragraphs):
        if paragraph.style.name not in {"Heading 1", "Heading 2"}:
            continue
        size = _heading_size(paragraph)
        if size is not None and size > 22:
            violations.append((index, paragraph.text[:20], size))
    if violations:
        _, title, size = violations[0]
        notes.append(f"标题字号未归一化：{len(violations)} 处（示例 {title}={size} pt）")
        logger.warning("heading size violation: %s", violations[:5])
    logger.info("heading style normalize: %s", points)
    object.__setattr__(
        named,
        "_heading_style_report",
        {
            **points,
            "changes": len(heading_changes),
            "violations": len(violations),
        },
    )


def finish_assembly(
    path: Path,
    inputs: AssemblyInputs,
    notes: list[str],
    *,
    preserve_headings: bool = False,
) -> tuple[Path, list[str]]:
    """所有非重定向路径在这里收尾。延后排版时仍需完成资料、目录和标题检查。"""
    _complete_content(path, inputs, notes, preserve_headings)
    _reconcile_format(path, inputs, notes, preserve_headings)
    _finalize_directory(path, inputs, notes, preserve_headings)
    _finalize_technical(path, inputs, notes)

    document = Document(path)
    normalize_document_colors(document, preserve_headings=preserve_headings)
    if not inputs.defer_layout:
        from api.services.tenders.word_cleanup import finalize_body_layout

        finalize_body_layout(
            document, inputs.brief.documentFormat, preserve_headings=preserve_headings
        )
        notes.extend(getattr(document.element, "_layout_notes", []))
    notes.extend(
        f"目录待确认（缺少来源标题）：{item.id}"
        for item in inputs.brief.outlineItems
        if not item.skipped and item.tocEligible is not False and not toc_source_title(item)
    )
    if preserve_headings:
        object.__setattr__(
            inputs.named,
            "_heading_style_report",
            {
                "source": "original",
                "changes": 0,
                "violations": 0,
            },
        )
    else:
        _normalize_headings(document, inputs.named, notes)
    document.save(path)
    return path, notes
