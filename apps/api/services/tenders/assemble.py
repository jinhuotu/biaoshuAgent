"""大纲组卷入口。先识别需求模式，再向本卷传递已经确认的渲染参数。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unicodedata import normalize

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.tenders import body_render, chapter_render, copied_forms, outline_writer
from api.services.tenders.original_content import (
    _fill_business_format_sections,
    _fill_drafted_format_sections,
)
from api.services.tenders.schema import (
    BidBrief,
    DocumentFormat,
)
from api.services.tenders.slots import attachments_for_slots
from api.services.tenders.word_bookmarks import _estimate_bookmark_pages

logger = logging.getLogger("api.tenders.assemble")


def assemble_bid_docx(
    brief: BidBrief,
    dest: Path,
    *,
    qualification_pdf: Path | None = None,
    catalog_slots: list | None = None,
    catalog_media: dict | None = None,
    catalog_facts: list | None = None,
    volume: str | None = None,
    defer_layout: bool = False,
) -> tuple[Path, list[str]]:
    """按需求清单、原版格式章或大纲组卷，返回实际文件路径与有序提示。"""
    from api.services.tenders.document import check_volume, render_volume

    checks = check_volume(brief)
    vol = (volume or "").strip()
    options = {
        "qualification_pdf": qualification_pdf,
        "catalog_slots": catalog_slots,
        "catalog_media": catalog_media,
        "catalog_facts": catalog_facts,
        "volume": vol,
        "defer_layout": defer_layout,
    }
    # 技术包有自己的章节范围。其他模式只在原始表单的副本上试探一次需求清单。
    if (
        not (vol == "technical" and brief.technicalPackage)
        and (brief.layoutMode or "").strip() != "requirements"
    ):
        redirected = _try_requirement_assembly(brief, dest, **options)
        if redirected is not None:
            return redirected
    return render_volume(
        brief,
        dest,
        **options,
        checks=checks,
        load_media=attachments_for_slots,
        fill_technical=_fill_drafted_format_sections,
        fill_business=_fill_business_format_sections,
    )


def _try_requirement_assembly(
    named: BidBrief,
    dest: Path,
    **options,
) -> tuple[Path, list[str]] | None:
    """只在副本上识别要求，命中后直接进入需求渲染，不重复选择附件。"""
    from api.services.tenders.requirement_bid import prepare_requirements_bid

    prepared = named.model_copy(deep=True)
    requirement_notes = prepare_requirements_bid(prepared)
    if not prepared.requirementsDriven:
        return None
    from api.services.tenders.document import build_bid_docx
    from api.services.tenders.material_intents import sync_material_outcomes

    path, notes = build_bid_docx(prepared, dest, **options)
    sync_material_outcomes(named, prepared)
    return path, list(dict.fromkeys([*requirement_notes, *notes]))


def _center_cover_structure(doc: Document, bookmarks: set[str]) -> bool:
    """Compatibility entry point: preserve every original front paragraph property."""
    from api.services.tenders.directory_guard import cover_nodes

    cover_nodes(doc)
    return False


def _toc_title_key(text: str) -> str:
    from api.services.tenders.outline import _strip_outline_prefix

    return "".join(_strip_outline_prefix(normalize("NFKC", text)).split()).replace("\u00ad", "")


def _freeze_render_directory(doc: Document) -> None:
    """Flatten only directory fields in the render copy, keeping their visible text."""
    doc.settings.element.find(qn("w:updateFields")).set(qn("w:val"), "false")
    stack = []
    for node in list(doc.element.body.iter(qn("w:fldChar"), qn("w:instrText"), qn("w:fldSimple"))):
        if node.tag == qn("w:fldSimple"):
            if node.get(qn("w:instr"), "").lstrip().upper().startswith("TC "):
                node.getparent().remove(node)
        elif node.tag == qn("w:instrText"):
            if stack:
                stack[-1].append(node)
        else:
            kind = node.get(qn("w:fldCharType"))
            if kind == "begin":
                stack.append([node])
            elif stack:
                stack[-1].append(node)
                if kind == "end":
                    field = stack.pop()
                    code = "".join(n.text or "" for n in field if n.tag == qn("w:instrText"))
                    if re.match(r"\s*(?:TOC|PAGEREF|TC)\b", code, re.I):
                        for part in field:
                            part.getparent().remove(part)


def finalize_word_layout(
    path: Path, volume: str, fmt=None, *, preserve_headings: bool = False
) -> list[str]:
    """Finalize the cover and replace provisional TOC caches on the delivered DOCX."""
    from docx.text.paragraph import Paragraph

    from api.services.tenders.preview_pdf import export_word_pagination
    from api.services.tenders.word_bookmarks import _pageref_bookmark, _set_pageref_cache

    doc = Document(path)
    from api.services.tenders.word_cleanup import finalize_body_layout

    changed = finalize_body_layout(doc, fmt, preserve_headings=preserve_headings)
    warnings = list(getattr(doc.element, "_layout_notes", []))
    entries = []
    for node in doc.element.body.iter(qn("w:p")):
        paragraph = Paragraph(node, doc)
        name = _pageref_bookmark(paragraph)
        if name:
            entries.append((paragraph, name, paragraph.text.split("\t", 1)[0].strip()))
    centered = _center_cover_structure(doc, {name for _, name, _ in entries})
    if not entries:
        if centered or changed:
            doc.save(path)
        return warnings

    settings = doc.settings.element
    update = settings.find(qn("w:updateFields"))
    if update is None:
        update = OxmlElement("w:updateFields")
        settings.insert_element_before(
            update,
            "w:hdrShapeDefaults",
            "w:footnotePr",
            "w:endnotePr",
            "w:compat",
            "w:docVars",
            "w:rsids",
        )
    update.set(qn("w:val"), "true")
    missing = []
    with TemporaryDirectory(dir=path.parent, ignore_cleanup_errors=True) as raw:
        snapshot = Path(raw) / "layout.docx"
        pdf = snapshot.with_suffix(".pdf")
        # Freeze the TOC result in the read-only render so field updates cannot
        # change how many pages it occupies before the body starts.
        doc.save(snapshot)
        render_doc = Document(snapshot)
        _freeze_render_directory(render_doc)
        render_doc.save(snapshot)
        try:
            import fitz

            layout = export_word_pagination(snapshot, pdf)
            with fitz.open(pdf) as rendered:
                pages = [
                    "".join(normalize("NFKC", page.get_text()).split()).replace("\u00ad", "")
                    for page in rendered
                ]
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            logger.warning("Word layout render failed for %s: %s", path.name, exc)
            warnings.append(f"目录未能按 Word 实际分页回填：{exc}")
            missing.extend(title for _, _, title in entries)
        else:
            for paragraph, name, title in entries:
                anchor = layout["bookmarks"].get(name)
                key = _toc_title_key(title)
                # Use the bookmark to distinguish repeated headings and exclude
                # the TOC's own text. Word's adjusted page reflects the section's
                # numbering restart, including any pages before the numbered section.
                matches = [index + 1 for index, page in enumerate(pages) if key and key in page]
                if anchor and matches:
                    physical = min(matches, key=lambda value: abs(value - anchor["physical"]))
                    if abs(physical - anchor["physical"]) <= 1:
                        _set_pageref_cache(paragraph, str(anchor["numbered"]))
                    else:
                        missing.append(title)
                else:
                    missing.append(title)
    # Keep the replacement in the output directory so it inherits the delivery
    # permissions, rather than the private ACL of the render directory.
    with NamedTemporaryFile(dir=path.parent, suffix=".docx", delete=False) as output:
        replacement = Path(output.name)
    try:
        doc.save(replacement)
        replacement.replace(path)
    finally:
        replacement.unlink(missing_ok=True)
    if missing:
        warnings.append("目录未定位条目（保留原页码）：" + "；".join(missing))
    return warnings


def _fill_toc_pages(doc: Document, fmt: DocumentFormat, *, subset: bool = False) -> None:
    from api.services.tenders.chapter_render import fill_toc_pages

    fill_toc_pages(doc, fmt, subset=subset, estimate=_estimate_bookmark_pages)


# 保留旧入口已被调用方使用的名称。新增渲染代码直接依赖各自的实现模块。
_is_table_stop = body_render._is_table_stop
_paragraphs_from_body = body_render._paragraphs_from_body
_try_write_pipe_table = body_render._try_write_pipe_table
_write_body = body_render._write_body
_write_simple_table = body_render._write_simple_table
_anchor_section = chapter_render._anchor_section
_chapter_break = chapter_render._chapter_break
_run = chapter_render._run
_write_heading = chapter_render._write_heading
_write_toc = chapter_render._write_toc
_form_line_role = copied_forms._form_line_role
_norm_resp_body = copied_forms._norm_resp_body
_body_mark = outline_writer._body_mark
_collapse_extra_page_breaks = outline_writer._collapse_extra_page_breaks
_media_keys_for_item = outline_writer._media_keys_for_item
