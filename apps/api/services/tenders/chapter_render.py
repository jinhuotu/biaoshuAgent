"""大纲和原版共用的封面、章节边界、标题与目录写入。"""

from __future__ import annotations

import logging
import re

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor, Twips

from api.services.tenders.format_rules import (
    apply_section_page,
    flatten_toc_tree,
    peel_toc_lead,
    toc_numbered_lines,
    toc_page_cache,
)
from api.services.tenders.outline import (
    bid_item_title,
    build_outline_toc_tree,
    compact_title,
    fill_copy_blanks,
    normalize_subset_outline,
    subset_toc_titles,
)
from api.services.tenders.schema import BidBrief, DocumentFormat, OutlineItem
from api.services.tenders.title_cleanup import display_title as _display_title
from api.services.tenders.title_cleanup import strip_title_tail
from api.services.tenders.title_cleanup import toc_source_title as _toc_source_title
from api.services.tenders.word_bookmarks import (
    _apply_toc_page_numbers,
    _bookmark_paragraph,
    _ensure_subset_toc_caches,
    _estimate_bookmark_pages,
    _p_sectpr,
    _paragraph_has_page_break,
    _sect_starts_new_page,
    _write_toc_line,
)
from api.services.tenders.word_fields import _add_bottom_sign_spacer

logger = logging.getLogger("api.tenders.assemble")


_SONG = "宋体"


def _add_next_section(doc: Document, fmt: DocumentFormat):
    section = doc.add_section(WD_SECTION.NEW_PAGE)
    apply_section_page(section, fmt)
    return section


def _clear_keep_next(p_el) -> None:
    p_pr = p_el.find(qn("w:pPr"))
    if p_pr is None:
        return
    for el in p_pr.findall(qn("w:keepNext")):
        p_pr.remove(el)


def _chapter_break(doc: Document) -> None:
    """上一节已经是分页/新节时不要再插一次，否则会多出一页只有页眉。"""
    body = list(doc.element.body)
    for child in reversed(body):
        if child.tag == qn("w:sectPr"):
            continue
        if child.tag == qn("w:tbl"):
            break
        if child.tag != qn("w:p"):
            continue
        if _paragraph_has_page_break(child):
            return
        sect = _p_sectpr(child)
        if sect is not None and _sect_starts_new_page(sect):
            return
        text = (
            "".join(node.text or "" for node in child.iter(qn("w:t"))).replace("\u200b", "").strip()
        )
        if text or _p_has_drawing(child):
            # 末段 keep_with_next 会把分页符粘走，整页只剩页眉
            _clear_keep_next(child)
            break
        _clear_keep_next(child)
    doc.add_page_break()


def _p_has_drawing(el) -> bool:
    return next(el.iter(qn("w:drawing")), None) is not None


def fill_toc_pages(
    doc: Document, fmt: DocumentFormat, *, subset: bool = False, estimate=_estimate_bookmark_pages
) -> None:
    """Seed the in-memory TOC cache before the final Word layout pass."""
    if subset:
        _ensure_subset_toc_caches(doc)
    raw = estimate(doc)
    if not raw:
        return
    if fmt.pageNumberStart == "body":
        base = min(raw.values())
        pages = {k: max(1, v - base + 1) for k, v in raw.items()}
    elif fmt.pageNumberStart == "cover":
        pages = {k: max(1, v) for k, v in raw.items()}
    else:
        pages = {k: max(1, v - 1) for k, v in raw.items()}
    _apply_toc_page_numbers(doc, pages, pending="待更新")


def _write_cover(doc: Document, brief: BidBrief, fmt: DocumentFormat, *, volume: str = "") -> None:
    font = fmt.fontName
    if volume == "technical" and bool(getattr(brief, "techAnonymous", False)):
        for _ in range(4):
            doc.add_paragraph()
        sub = doc.add_paragraph()
        sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(sub, "技术标", size=fmt.coverDocSizePt, bold=True, font=font)
        return
    if fmt.coverShowCopyMark:
        mark = doc.add_paragraph()
        mark.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        pf = mark.paragraph_format
        pf.space_before = Pt(0)
        pf.space_after = Pt(6)
        _run(mark, fmt.coverCopyMark or "正本", size=16, bold=True, font=font)
    for _ in range(4):
        doc.add_paragraph()
    if fmt.coverShowProject:
        title = doc.add_paragraph()
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(
            title,
            (brief.projectName or "投标项目").strip() or "投标项目",
            size=fmt.coverTitleSizePt,
            bold=True,
            font=font,
        )
    sub = doc.add_paragraph()
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if volume == "technical":
        doc_title = "技 术 标 投 标 文 件"
    elif volume == "business":
        doc_title = "商 务 标 投 标 文 件"
    else:
        doc_title = "投 标 文 件"
    _run(sub, doc_title, size=fmt.coverDocSizePt, bold=True, font=font)
    # 标题留在上半页；招标人/投标人/日期落到封面下半区，不贴页脚。
    _add_bottom_sign_spacer(doc, sign_cm=3.8, bottom_pad_cm=3.6)
    if fmt.coverShowTenderNo:
        no = (brief.tenderNo or "").strip() or "—"
        line = doc.add_paragraph()
        line.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(line, f"招标编号：{no}", size=14, font=font)
    meta = doc.add_paragraph()
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _run(meta, f"招标人：{(brief.tenderer or '').strip() or '—'}", size=14, font=font)
    if fmt.coverShowBidder:
        meta2 = doc.add_paragraph()
        meta2.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(meta2, f"投标人：{(brief.bidderName or '').strip() or '—'}", size=14, font=font)
    if fmt.coverShowDate:
        meta3 = doc.add_paragraph()
        meta3.alignment = WD_ALIGN_PARAGRAPH.CENTER
        date_cn = fill_copy_blanks(
            "年 月 日",
            bidder="",
            project="",
            tenderer="",
            legal="",
            bid_date=brief.bidDate,
        )
        _run(meta3, date_cn, size=14, font=font)
    if fmt.coverNeedSeal:
        seal = doc.add_paragraph()
        seal.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(seal, "（封面加盖公章）", size=12, font=font)
    if brief.requirementsDriven:
        sign = doc.add_paragraph()
        sign.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run(sign, "法定代表人或委托代理人（签字）：", size=12, font=font)


def _anchor_section(
    doc: Document,
    before: int,
    title: str,
    bookmark: str,
    fmt: DocumentFormat,
    *,
    subset: bool = False,
) -> None:
    """书签打在章节标题段上。整节只有表时，先在表前补标题段再打。"""
    from docx.text.paragraph import Paragraph

    if subset:
        starts = [
            start
            for start in doc.element.body.iter(qn("w:bookmarkStart"))
            if start.get(qn("w:name")) == bookmark
        ]
        if len(starts) == 1:
            host = starts[0].getparent()
            kids = [c for c in doc.element.body if c.tag != qn("w:sectPr")]
            if (
                host.tag == qn("w:p")
                and host.getparent() is doc.element.body
                and host in kids[before:]
            ):
                return
        # 表内书签不是正文级锚点；迁移同一映射而不是另外拼一个名字。
        ids = {start.get(qn("w:id")) for start in starts}
        for start in starts:
            start.getparent().remove(start)
        for end in list(doc.element.body.iter(qn("w:bookmarkEnd"))):
            if end.get(qn("w:id")) in ids:
                end.getparent().remove(end)
    kids = [c for c in doc.element.body if c.tag != qn("w:sectPr")]
    new = kids[before:]
    key = compact_title(peel_toc_lead(title)) or compact_title(title)
    hit = None
    for el in new:
        if el.tag != qn("w:p"):
            continue
        # Paragraph.text 不包含文本框表格的内文，避免长表体掩盖外层标题。
        para = Paragraph(el, doc)
        text = compact_title(para.text or "".join(t.text or "" for t in el.iter(qn("w:t"))))
        if not text or len(text) > 48:
            continue
        if key and (text == key or text.endswith(key) or key.endswith(text)):
            hit = el
            break
    if hit is not None:
        _bookmark_paragraph(Paragraph(hit, doc), bookmark)
        return
    for el in new:
        if el.tag == qn("w:tbl"):
            para = _write_heading(doc, title, fmt, bookmark)
            el.addprevious(para._p)
            return
        if el.tag == qn("w:p"):
            text = "".join(t.text or "" for t in el.iter(qn("w:t"))).strip()
            if text:
                if subset:
                    para = _write_heading(doc, title, fmt, bookmark)
                    el.addprevious(para._p)
                    return
                _bookmark_paragraph(Paragraph(el, doc), bookmark)
                return
    _write_heading(doc, title, fmt, bookmark)


def _write_toc(
    doc: Document,
    items: list[OutlineItem],
    brief: BidBrief,
    fmt: DocumentFormat,
    bookmarks: list[str],
    *,
    subset: bool = False,
) -> None:
    from dataclasses import replace

    from api.services.tenders.style_roles import build_style_profile, classify_paragraph
    from api.services.tenders.tech_text import tech_plan_text

    def write_toc_line(
        para, index, title, bookmark, cache, *, label, with_pages, level, preserve_title=False
    ):
        level = max(1, min(3, int(level or 1)))
        style_name = f"TOC {level}"
        _write_toc_line(
            para,
            index,
            title,
            bookmark,
            cache,
            label=label,
            with_pages=with_pages,
            level=level,
            preserve_title=preserve_title,
        )
        try:
            toc_style = doc.styles[style_name]
        except KeyError:
            toc_style = doc.styles.add_style(style_name, WD_STYLE_TYPE.PARAGRAPH)
        para.style = toc_style
        para.paragraph_format.left_indent = Twips(420 * (level - 1))

    # The directory is projected from the runtime skeleton only.  Probe the
    # learned heading role without retaining the temporary paragraph, so body
    # prose can never become a directory entry by accident.
    technical_projection = (
        getattr(brief, "generateVolume", "") or ""
    ).strip() == "technical" or any(
        (getattr(item, "kind", "") or "").strip() in {"tech_plan", "tech_chapter", "tech_dev"}
        for item in items
    )
    if technical_projection:
        profile = build_style_profile(doc)
        probe_profile = replace(profile, head_max=0)
        probe_document = Document()
        selected: list[tuple[OutlineItem, str]] = []
        for item, bookmark in zip(items, bookmarks, strict=True):
            title = _toc_source_title(item)
            if not title:
                continue
            item_level = max(1, int(getattr(item, "level", 1) or 1))
            style = (
                "Heading 1" if item_level <= 1 else "Heading 2" if item_level == 2 else "Heading 9"
            )
            probe = probe_document.add_paragraph(title, style=style)
            role = classify_paragraph(probe, probe_profile)
            probe._element.getparent().remove(probe._element)
            if role.role not in {"chapter", "item"}:
                logger.warning("目录条目非标题角色，跳过：%s", title[:40])
                continue
            selected.append((item.model_copy(update={"title": title, "rawTitle": title}), bookmark))
    else:
        selected = [
            (item, bookmark)
            for item, bookmark in zip(items, bookmarks, strict=True)
            if _toc_source_title(item)
        ]
    items = [item for item, _ in selected]
    bookmarks = [bookmark for _, bookmark in selected]

    head = doc.add_paragraph()
    head.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _run(head, "目录", size=fmt.tocTitleSizePt, bold=True, font=fmt.fontName)
    if brief.requirementsDriven:
        for i, (item, bookmark) in enumerate(zip(items, bookmarks, strict=True)):
            write_toc_line(
                doc.add_paragraph(),
                i,
                _display_title(item),
                bookmark,
                toc_page_cache(i, fmt),
                label="",
                level=item.level,
                with_pages=True,
                preserve_title=technical_projection,
            )
        return
    verbatim = (brief.layoutMode or "").strip() == "outline"
    if verbatim:
        pairs = [
            (max(1, int(getattr(item, "level", 1) or 1)), _toc_source_title(item)) for item in items
        ]
        if subset:
            items = normalize_subset_outline(items)
            pairs = [(item.level, _toc_source_title(item)) for item in items]
            shows = subset_toc_titles(
                [
                    item.model_copy(update={"rawTitle": title})
                    for item, (_level, title) in zip(items, pairs, strict=True)
                ]
            )
        else:
            shows = toc_numbered_lines(pairs)
        for i in range(len(items)):
            para = doc.add_paragraph()
            write_toc_line(
                para,
                i,
                shows[i],
                bookmarks[i],
                "待更新" if subset else toc_page_cache(i, fmt),
                label="",
                with_pages=True,
                level=pairs[i][0],
                preserve_title=technical_projection,
            )
        return
    tree = build_outline_toc_tree(items, bookmarks, tech_text=tech_plan_text(brief))
    rows = flatten_toc_tree(tree, fmt.tocNumbering)
    for i, (label, title, level, bm) in enumerate(rows):
        para = doc.add_paragraph()
        write_toc_line(
            para,
            i,
            bid_item_title(title),
            bm,
            toc_page_cache(i, fmt),
            label=label,
            with_pages=True,
            level=level,
            preserve_title=technical_projection,
        )


def _write_heading(doc: Document, title: str, fmt: DocumentFormat, bookmark: str | None = None):
    para = doc.add_paragraph()
    normalized_title = (bid_item_title(title) or "").strip() or "附件"
    normalized_title = strip_title_tail(normalized_title)
    child = bool(
        re.match(
            r"^\s*(?:[（(][一二三四五六七八九十百零〇0-9]+[）)]|\d+(?:[.．]\d+)+)",
            normalized_title,
        )
    )
    try:
        para.style = "Heading 2" if child else "Heading 1"
    except KeyError:
        pass
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pf = para.paragraph_format
    pf.space_before = Pt(6)
    pf.space_after = Pt(12)
    _run(
        para,
        normalized_title,
        size=fmt.headingSizePt,
        bold=True,
        font=fmt.fontName,
    )
    if bookmark:
        _bookmark_paragraph(para, bookmark)
    return para


def _run(
    para, text: str, *, size: float | None = 12, bold: bool = False, font: str = _SONG
) -> None:
    name = font or _SONG
    run = para.add_run(text or "")
    run.bold = bold
    if size is not None:
        run.font.size = Pt(size)
    run.font.name = name
    run.font.color.rgb = RGBColor(0, 0, 0)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), name)
    rfonts.set(qn("w:hAnsi"), name)
    rfonts.set(qn("w:eastAsia"), name)
    proof = OxmlElement("w:noProof")
    rpr.append(proof)
