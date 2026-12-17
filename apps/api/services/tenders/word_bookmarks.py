"""Word 书签、页眉、目录域及页码缓存的读写和估算。"""

from __future__ import annotations

import re

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from docx.table import Table
from docx.text.paragraph import Paragraph

from api.services.tenders.format_rules import cn_ordinal, toc_display_title

_SONG = "宋体"


def _font(run, size_pt: float | None = None, *, bold: bool | None = None) -> None:
    if bold is not None:
        run.bold = bold
    if size_pt is not None:
        run.font.size = Pt(size_pt)
    run.font.name = _SONG
    run.font.color.rgb = RGBColor(0, 0, 0)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), _SONG)
    rfonts.set(qn("w:hAnsi"), _SONG)
    rfonts.set(qn("w:eastAsia"), _SONG)
    for old in list(rpr.findall(qn("w:lang"))):
        rpr.remove(old)
    lang = OxmlElement("w:lang")
    lang.set(qn("w:val"), "zh-CN")
    lang.set(qn("w:eastAsia"), "zh-CN")
    rpr.append(lang)
    for old in list(rpr.findall(qn("w:noProof"))):
        rpr.remove(old)
    rpr.append(OxmlElement("w:noProof"))


def _clear_runs(para: Paragraph) -> None:
    for run in list(para.runs):
        parent = run._element.getparent()
        if parent is not None:
            parent.remove(run._element)


def _paragraph_has_page_break(p_el) -> bool:
    for br in p_el.iter(qn("w:br")):
        if br.get(qn("w:type")) == "page":
            return True
    return False


def _no_underline(run) -> None:
    run.underline = False
    rpr = run._element.get_or_add_rPr()
    for uel in list(rpr.findall(qn("w:u"))):
        rpr.remove(uel)
    uel = OxmlElement("w:u")
    uel.set(qn("w:val"), "none")
    rpr.append(uel)


def _set_dot_tab(paragraph: Paragraph, pos_cm: float, *, normalize_runs: bool = False) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:tabs")):
        p_pr.remove(old)
    tabs = OxmlElement("w:tabs")
    tab = OxmlElement("w:tab")
    tab.set(qn("w:val"), "right")
    tab.set(qn("w:leader"), "dot")
    tab.set(qn("w:pos"), str(int(Cm(pos_cm).twips)))
    tabs.append(tab)
    p_pr.append(tabs)
    if normalize_runs:
        # 原格式章复制来的左制表位和 Tab 字体不能与新增页码行混用。
        title_nodes = []
        for run in paragraph.runs:
            if any(True for _ in run._r.iter(qn("w:tab"))):
                _set_dot_leader_font(run)
                _no_underline(run)
            if not title_nodes or title_nodes[-1] is not None:
                if (
                    next(run._r.iter(qn("w:tab")), None) is not None
                    or next(run._r.iter(qn("w:fldChar")), None) is not None
                ):
                    title_nodes.append(None)
                else:
                    title_nodes.extend(run._r.iter(qn("w:t")))
        label_nodes = title_nodes[: title_nodes.index(None)] if None in title_nodes else title_nodes
        label = "".join(node.text or "" for node in label_nodes)
        leader = re.search(r"[.．·…]{3,}\s*$", label)
        if leader:
            remove = len(label) - leader.start()
            for node in reversed(label_nodes):
                old = node.text or ""
                count = min(remove, len(old))
                node.text = old[: len(old) - count]
                remove -= count
                if not remove:
                    break


def _toc_tab_pos_cm(para: Paragraph) -> float:
    for section in para.part.document.sections:
        usable = (
            float(section.page_width.cm)
            - float(section.left_margin.cm)
            - float(section.right_margin.cm)
        )
        if usable > 10:
            return max(usable - 0.15, 12.0)
    return 16.8


def _strip_toc_numbering(para: Paragraph) -> None:
    try:
        para.style = "Normal"
    except (KeyError, ValueError):
        pass
    p_pr = para._p.get_or_add_pPr()
    for tag in ("w:numPr", "w:ind", "w:pBdr"):
        for el in p_pr.findall(qn(tag)):
            p_pr.remove(el)
    rpr = p_pr.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        p_pr.append(rpr)
    for uel in list(rpr.findall(qn("w:u"))):
        rpr.remove(uel)
    none = OxmlElement("w:u")
    none.set(qn("w:val"), "none")
    rpr.append(none)
    para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    fmt = para.paragraph_format
    fmt.space_before = Pt(2)
    fmt.space_after = Pt(2)


def _set_dot_leader_font(run) -> None:
    """点线必须用西文字体，宋体会被 WPS 画成实线。"""
    run.bold = False
    run.underline = False
    run.font.size = Pt(10.5)
    run.font.color.rgb = RGBColor(0, 0, 0)
    rpr = run._element.get_or_add_rPr()
    for uel in list(rpr.findall(qn("w:u"))):
        rpr.remove(uel)
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), "Times New Roman")
    rfonts.set(qn("w:hAnsi"), "Times New Roman")
    rfonts.set(qn("w:cs"), "Times New Roman")


def _next_bookmark_id(doc: Document) -> int:
    # 缓存在 document part，避免每次打书签都全表扫描
    cache_attr = "_weitai_next_bookmark_id"
    cached = getattr(doc, cache_attr, None)
    if isinstance(cached, int):
        setattr(doc, cache_attr, cached + 1)
        return cached
    used: list[int] = []
    for el in doc.element.iter(qn("w:bookmarkStart")):
        raw = el.get(qn("w:id"))
        if raw is None:
            continue
        try:
            used.append(int(raw))
        except ValueError:
            continue
    nxt = (max(used) + 1) if used else 1
    setattr(doc, cache_attr, nxt + 1)
    return nxt


def _set_bookmark_outline(doc: Document, levels: dict[str, int]) -> None:
    """只补正文标题的大纲元数据，不改变样式、字号、间距。"""
    for para in doc.paragraphs:
        for mark in para._p.findall(qn("w:bookmarkStart")):
            level = levels.get(mark.get(qn("w:name")))
            if level is None:
                continue
            ppr = para._p.get_or_add_pPr()
            for old in list(ppr.findall(qn("w:outlineLvl"))):
                ppr.remove(old)
            node = OxmlElement("w:outlineLvl")
            node.set(qn("w:val"), str(max(0, min(8, int(level) - 1))))
            ppr.append(node)


def _bookmark_paragraph(para: Paragraph, name: str) -> None:
    """在标题段打书签，供目录 PAGEREF 定位。"""
    body = para._p.getparent()
    if body is None:
        return
    # 只清理本段上的同名书签，避免每次全文档 iter（分页书签多时极慢）
    for start in list(para._p.findall(qn("w:bookmarkStart"))):
        if start.get(qn("w:name")) != name:
            continue
        bid = start.get(qn("w:id"))
        para._p.remove(start)
        for end in list(para._p.findall(qn("w:bookmarkEnd"))):
            if end.get(qn("w:id")) == bid:
                para._p.remove(end)
                break
    bookmark_id = str(_next_bookmark_id(para.part.document))
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), bookmark_id)
    start.set(qn("w:name"), name)
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), bookmark_id)
    para._p.insert(0, start)
    para._p.append(end)


def _subset_bookmarks(doc: Document, items) -> list[str]:
    """目录与正文共用分配：缺失、重复或不合法 ID 不生成同名书签。"""
    used = {el.get(qn("w:name")) for el in doc.element.iter(qn("w:bookmarkStart"))}
    names: list[str] = []
    for i, item in enumerate(items):
        stem = "toc_" + re.sub(r"[^\w]", "_", item.id or f"o{i + 1:02d}")[:30]
        name = stem
        suffix = 2
        while name in used:
            name = f"{stem}_{suffix}"
            suffix += 1
        used.add(name)
        names.append(name)
    return names


def _ensure_subset_toc_caches(doc: Document) -> None:
    """仅子集兜底；不可更新的引用显示明确占位，避免空白或伪造第 1 页。"""
    for para in doc.paragraphs:
        bookmark = _pageref_bookmark(para)
        if not bookmark or not bookmark.startswith("toc_"):
            continue
        in_result = False
        texts = []
        separator = None
        for run in para._p.iter(qn("w:r")):
            field = run.find(qn("w:fldChar"))
            if field is not None:
                kind = field.get(qn("w:fldCharType"))
                if kind == "separate":
                    in_result = True
                    separator = run
                elif kind == "end":
                    in_result = False
                continue
            if in_result:
                texts.extend(run.findall(qn("w:t")))
        if any((node.text or "").strip() for node in texts):
            continue
        if texts:
            texts[0].text = "待更新"
        elif separator is not None:
            result = OxmlElement("w:r")
            node = OxmlElement("w:t")
            node.text = "待更新"
            result.append(node)
            separator.addnext(result)


def _add_pageref_run(para: Paragraph, bookmark: str, cache: str) -> None:
    """插入 PAGEREF 域，打开 Word/WPS 后按实际页码更新。"""
    begin = para.add_run()
    fld = OxmlElement("w:fldChar")
    fld.set(qn("w:fldCharType"), "begin")
    begin._r.append(fld)
    _font(begin, 10.5)
    _no_underline(begin)

    instr = para.add_run()
    text = OxmlElement("w:instrText")
    text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    text.text = f" PAGEREF {bookmark} \\h "
    instr._r.append(text)
    _font(instr, 10.5)
    _no_underline(instr)

    sep = para.add_run()
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    sep._r.append(fld_sep)
    _font(sep, 10.5)
    _no_underline(sep)

    cache_run = para.add_run(cache)
    _font(cache_run, 10.5)
    _no_underline(cache_run)

    end = para.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    end._r.append(fld_end)
    _font(end, 10.5)
    _no_underline(end)


def _clear_toc_tabs(para: Paragraph) -> None:
    p_pr = para._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:tabs")):
        p_pr.remove(old)


def _apply_toc_indent(para: Paragraph, level: int, *, preserve_spacing: bool = False) -> None:
    pf = para.paragraph_format
    pf.left_indent = Cm(0.74 * max(0, int(level) - 1))
    pf.first_line_indent = Cm(0)
    if not preserve_spacing:
        pf.space_before = Pt(3 if level <= 1 else 1)
        pf.space_after = Pt(3 if level <= 1 else 1)


def _write_toc_line(
    para: Paragraph,
    index: int,
    title: str,
    bookmark: str,
    cache: str,
    *,
    label: str | None = None,
    with_pages: bool = True,
    level: int = 1,
    preserve_title: bool = False,
) -> None:
    title = title.strip() if preserve_title else toc_display_title(title)
    if not title:
        _clear_runs(para)
        return
    _strip_toc_numbering(para)
    _apply_toc_indent(para, level)
    if label is not None:
        prefix = label
    else:
        prefix = f"{cn_ordinal(index + 1)}、"
    size = 12.0 if level <= 1 else 10.5
    bold = level <= 1
    # with_pages 留作调用兼容；每条目录都保留点线和页码域，未估页用 cache 占位。
    _set_dot_tab(para, _toc_tab_pos_cm(para))
    _clear_runs(para)
    title_run = para.add_run(f"{prefix}{title}")
    _font(title_run, size, bold=bold)
    _no_underline(title_run)
    tab_run = para.add_run()
    _set_dot_leader_font(tab_run)
    _no_underline(tab_run)
    tab_run.add_tab()
    _add_pageref_run(para, bookmark, cache)


# 模板第 9、12 节 header=0，页眉贴顶，OnlyOffice/部分 Word 会裁掉字头只剩横线。
_HEADER_DISTANCE = Cm(1.75)


_HEADER_TOP_MIN = Cm(2.6)


def _header_bottom_border(para: Paragraph) -> None:
    p_pr = para._p.get_or_add_pPr()
    for old in list(p_pr.findall(qn("w:pBdr"))):
        p_pr.remove(old)
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    # space 过大会把文字往页顶推，裁切更明显；1pt 让字紧贴横线
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "4F4F4F")
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _reset_header_para(para: Paragraph) -> None:
    fmt = para.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(0)
    fmt.line_spacing = 1.0
    fmt.line_spacing_rule = WD_LINE_SPACING.SINGLE


def _write_header_para(para: Paragraph, project_name: str) -> None:
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _reset_header_para(para)
    title = (project_name or "").strip()
    if len(title) > 28:
        title = title[:28] + "…"
    _clear_runs(para)
    if title:
        run = para.add_run(title)
        _font(run, 10.5)
    _header_bottom_border(para)


def _ensure_header(section, project_name: str, *, cover: bool = False) -> None:
    """每一节都写页眉。封面节首页留空，其后各页显示项目名。"""
    section.header_distance = _HEADER_DISTANCE
    try:
        top = int(section.top_margin or 0)
    except (TypeError, ValueError):
        top = 0
    if top < int(_HEADER_TOP_MIN):
        section.top_margin = _HEADER_TOP_MIN
    header = section.header
    header.is_linked_to_previous = False
    para = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
    _write_header_para(para, project_name)
    if not cover:
        section.different_first_page_header_footer = False
        return
    section.different_first_page_header_footer = True
    first = section.first_page_header
    first.is_linked_to_previous = False
    first_para = first.paragraphs[0] if first.paragraphs else first.add_paragraph()
    _reset_header_para(first_para)
    _clear_runs(first_para)


_PAGE_BODY_CM = 22.0


def _p_has_page_br(p_el) -> bool:
    return any(br.get(qn("w:type")) == "page" for br in p_el.iter(qn("w:br")))


def _p_sectpr(p_el):
    p_pr = p_el.find(qn("w:pPr"))
    if p_pr is None:
        return None
    return p_pr.find(qn("w:sectPr"))


def _sect_starts_new_page(sect_pr) -> bool:
    if sect_pr is None:
        return False
    types = [el.get(qn("w:val")) for el in sect_pr.findall(qn("w:type"))]
    if not types:
        return True
    return types[0] not in {"continuous", "evenPage", "oddPage"}


def _drawing_height_cm(el) -> float:
    total = 0.0
    for child in el.iter():
        if child.tag.split("}")[-1] != "extent":
            continue
        cy = child.get("cy")
        if cy:
            total += int(cy) / 914400 * 2.54
    return total


def _para_height_cm(para: Paragraph) -> float:
    drawn = _drawing_height_cm(para._p)
    if drawn:
        return min(drawn + 0.6, _PAGE_BODY_CM)
    text = (para.text or "").strip()
    if not text:
        return 0.28
    size = 12.0
    for run in para.runs:
        if run.font.size:
            size = max(size, float(run.font.size.pt))
            break
    line_h = max(0.55, size / 72 * 2.54 * 1.55)
    lines = max(1, (len(text) + 31) // 32)
    return min(line_h * lines, _PAGE_BODY_CM)


def _table_height_cm(table: Table) -> float:
    """估算表高。不读 cell.text（长技术参数/合并格在 python-docx 里很慢）。"""
    total = 0.35
    for row in table.rows:
        tr_pr = row._tr.find(qn("w:trPr"))
        row_cm = 0.0
        if tr_pr is not None:
            tr_h = tr_pr.find(qn("w:trHeight"))
            if tr_h is not None:
                raw = tr_h.get(qn("w:val"))
                if raw:
                    row_cm = int(raw) / 1440 * 2.54
        if row_cm <= 0:
            # 按 XML 文本长度粗估，避免 Table.cell.text 展开合并单元格
            longest = 0
            for tc in row._tr.findall(qn("w:tc")):
                text_len = sum(len(t.text or "") for t in tc.iter(qn("w:t")))
                longest = max(longest, text_len)
            lines = max(1, (longest + 17) // 18)
            row_cm = min(2.2, 0.52 * lines)
        total += max(row_cm, 0.45)
    return total


def _bookmark_names(el) -> list[str]:
    names: list[str] = []
    for start in el.iter(qn("w:bookmarkStart")):
        name = start.get(qn("w:name"))
        if name and not name.startswith("_"):
            names.append(name)
    return names


def _has_page_break_before(p_el) -> bool:
    p_pr = p_el.find(qn("w:pPr"))
    if p_pr is None:
        return False
    el = p_pr.find(qn("w:pageBreakBefore"))
    if el is None:
        return False
    return el.get(qn("w:val")) not in {"0", "false"}


def _next_page_section_starts(doc: Document) -> set[int]:
    """各节起始子节点下标。第一节是封面，其后 type=nextPage 的节另起一页。"""
    body = list(doc.element.body)
    starts: set[int] = set()
    first = 0
    section_i = 0
    for i, child in enumerate(body):
        sect = (
            _p_sectpr(child)
            if child.tag == qn("w:p")
            else child
            if child.tag == qn("w:sectPr")
            else None
        )
        if sect is None:
            continue
        if section_i > 0 and _sect_starts_new_page(sect):
            starts.add(first)
        section_i += 1
        first = i + 1
    return starts


def _estimate_bookmark_pages(doc: Document) -> dict[str, int]:
    """按显式分页符、nextPage 分节和下一块高度估算书签所在页，写入目录缓存。"""
    page = 1
    used = 0.0
    pages: dict[str, int] = {}
    new_section_at = _next_page_section_starts(doc)

    def force_new_page(*, hard: bool = False) -> None:
        """soft：仅在本页已有内容时换页；hard：正文中的强制分页一律 +1。"""
        nonlocal page, used
        if hard:
            page += 1
            used = 0.0
            return
        if used > 0.05:
            page += 1
            used = 0.0

    def consume(cm: float) -> None:
        nonlocal page, used
        remain = max(cm, 0.0)
        while remain > 0:
            space = _PAGE_BODY_CM - used
            if space <= 0.35:
                page += 1
                used = 0.0
                space = _PAGE_BODY_CM
            take = min(remain, space)
            used += take
            remain -= take

    for index, child in enumerate(list(doc.element.body)):
        if child.tag == qn("w:sectPr"):
            continue
        if child.tag == qn("w:tbl"):
            if index in new_section_at:
                force_new_page(hard=index > 0)
            table = Table(child, doc)
            for name in _bookmark_names(child):
                pages[name] = page
            consume(_table_height_cm(table))
            continue
        if child.tag != qn("w:p"):
            continue
        para = Paragraph(child, doc)
        bare_break = (
            _p_has_page_br(child)
            and not (para.text or "").strip()
            and _drawing_height_cm(child) <= 0
        )
        hard_break = index in new_section_at or _has_page_break_before(child) or bare_break
        if hard_break:
            if index > 0:
                force_new_page(hard=True)
            if bare_break:
                continue
        for name in _bookmark_names(child):
            if name.startswith("toc_"):
                pages[name] = page
        if not bare_break:
            consume(_para_height_cm(para))
    return pages


def _pageref_bookmark(para: Paragraph) -> str | None:
    for el in para._p.iter(qn("w:instrText")):
        parts = (el.text or "").split()
        if len(parts) >= 2 and parts[0].upper() == "PAGEREF":
            return parts[1]
    return None


def _set_pageref_cache(para: Paragraph, number: str) -> None:
    in_result = False
    for run in para._p.iter(qn("w:r")):
        fld = run.find(qn("w:fldChar"))
        if fld is not None:
            kind = fld.get(qn("w:fldCharType"))
            if kind == "separate":
                in_result = True
            elif kind == "end":
                in_result = False
            continue
        if not in_result:
            continue
        text_el = run.find(qn("w:t"))
        if text_el is not None:
            text_el.text = number
            return


def _apply_toc_page_numbers(
    doc: Document,
    pages: dict[str, int],
    *,
    pending: str | None = None,
) -> None:
    for para in doc.paragraphs:
        bookmark = _pageref_bookmark(para)
        if not bookmark:
            continue
        if bookmark in pages:
            _set_pageref_cache(para, str(pages[bookmark]))
        elif pending is not None:
            # 估不到页码就明确标待更新，不写伪造的 1 把锚点问题盖住。
            _set_pageref_cache(para, pending)
