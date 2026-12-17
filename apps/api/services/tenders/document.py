"""单卷渲染和固定模板填充。原件、大纲和模板共用同一个卷别选择流程。"""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from api.services.tenders import (
    word_bookmarks,
    word_cleanup,
    word_fields,
    word_sections,
    word_structure,
)
from api.services.tenders.assembly_finish import finish_assembly
from api.services.tenders.assembly_plan import (
    AssemblyInputs,
    select_outline,
)
from api.services.tenders.assets import find_chapter5_template
from api.services.tenders.categories import (
    tech_plan_body,
    tech_plan_text,
)
from api.services.tenders.chapter_render import (
    _add_next_section,
    _chapter_break,
    _write_cover,
    _write_heading,
    _write_toc,
    fill_toc_pages,
)
from api.services.tenders.commitment import append_commitment_letter
from api.services.tenders.format_rules import (
    apply_footer_page_number,
    apply_section_page,
    flatten_toc_tree,
    format_brief_notes,
    section_page_flags,
    title_canon,
    toc_page_cache,
)
from api.services.tenders.money import (
    rmb_figure,
    rmb_pair,
    rmb_uppercase,
)
from api.services.tenders.original_content import (
    _fill_business_format_sections,
    _fill_drafted_format_sections,
)
from api.services.tenders.outline import (
    tech_chapter_titles,
    toc_title_key,
)
from api.services.tenders.outline_writer import (
    _OutlineWriter,
    _save_outline,
)
from api.services.tenders.placeholders import (
    draw_placeholder_box,
    fill_perf_placeholders,
    id_slot,
    inline_id_scans,
)
from api.services.tenders.schema import (
    BidBrief,
    DocumentFormat,
    OutlineItem,
    PerformanceLine,
)
from api.services.tenders.slots import attachments_for_slots
from api.services.tenders.title_cleanup import display_title as _display_title
from api.services.tenders.value_policy import should_fill
from api.services.tenders.word_bookmarks import (
    _apply_toc_page_numbers,
    _bookmark_paragraph,
    _clear_runs,
    _ensure_header,
    _estimate_bookmark_pages,
    _font,
    _has_page_break_before,
    _p_has_page_br,
    _p_sectpr,
    _pageref_bookmark,
    _sect_starts_new_page,
    _set_bookmark_outline,
    _subset_bookmarks,
    _write_toc_line,
)
from api.services.tenders.word_cleanup import (
    clean_visible_prompts,
    fill_inline_labeled_blanks,
    normalize_signoff_block,
    normalize_table_layout,
)
from api.services.tenders.word_fields import (
    _LETTER_SIGN_RIGHT_KW,
    _SIGN_OFF_KW,
    _SIGNING_LABELS,
    _SIGNOFF_DATE,
    _add_form_pad,
    _apply_sign_spacer_paragraph,
    _auth_text,
    _blank_runs,
    _clear_bold,
    _fill_blanks,
    _form_run,
    _glue_sign_off,
    _insert_bottom_sign_spacer_before,
    _pin_cjk_fonts,
    _rewrite_date_line,
    _rewrite_labeled_underline,
    _set_word_wrap,
    _sign_spacer_cm,
    _strip_para_bottom,
    _style_fill_run,
    _use_body_style,
    _write_cell,
    _ymd,
    normalize_document_colors,
)
from api.services.tenders.word_sections import (
    _deviation_rows,
    _embed_tech_drawings,
    _fill_quote_section,
    _insert_paragraph_after,
    _ordered_perf_lines,
    _perf_amount_text,
    _write_factory_commitment,
)

logger = logging.getLogger("api.tenders")


_HEADING_BOOKMARKS: tuple[tuple[str, str], ...] = (
    ("投标函及投标函附录", "toc_letter"),
    ("分项报价表", "toc_quote"),
    ("法定代表人身份证明", "toc_legal"),
    ("授权委托书", "toc_auth"),
    ("技术偏差表", "toc_dev"),
    ("原厂生产承诺", "toc_factory"),
    ("其他材料", "toc_other"),
    ("技术标（实施方案）", "toc_other"),
    ("投标函附录", "toc_letter_app"),
    ("支付条件", "toc_pay"),
)


def _compact(text: str) -> str:
    """去掉空白与括号，便于「技术标（实施方案）」与「技术标实施方案」互认。"""
    return re.sub(r"[\s/（）()]+", "", text or "")


def _remove_line_drawings(para: Paragraph) -> int:
    """去掉模板里的形状/VML 手绘横线（比字符下划线更粗）。"""
    removed = 0
    for run in list(para.runs):
        r = run._element
        for child in list(r):
            tag = child.tag
            if tag == qn("w:drawing") or tag == qn("w:pict") or tag.endswith("}AlternateContent"):
                r.remove(child)
                removed += 1
        if any(c.tag in (qn("w:t"), qn("w:tab"), qn("w:br"), qn("w:cr")) for c in r):
            continue
        parent = r.getparent()
        if parent is not None:
            parent.remove(r)
    return removed


def _ensure_blank_underline(para: Paragraph) -> None:
    """若段落有制表空位但无下划线，补上与其它填空一致的单线、不加粗。"""
    if _blank_runs(para):
        return
    for run in para.runs:
        if run._element.find(qn("w:tab")) is None:
            continue
        if (run.text or "").strip():
            continue
        rpr = run._element.get_or_add_rPr()
        _clear_bold(rpr)
        if rpr.find(qn("w:u")) is None:
            u = OxmlElement("w:u")
            u.set(qn("w:val"), "single")
            rpr.append(u)
        return


def _normalize_blank_underlines(doc: Document) -> None:
    """签字空位等未填下划线：去掉加粗，避免比其它横线更粗。

    只扫正文段落，不进表格：报价/偏差表单元格很长时 row.cells/text 极慢。
    """
    for para in doc.paragraphs:
        for run in _blank_runs(para):
            rpr = run._element.find(qn("w:rPr"))
            if rpr is None:
                continue
            _clear_bold(rpr)


def _put_on_line(run, text: str, *, para: Paragraph | None = None) -> None:
    """把文字写进原有下划线空白：跟相邻正文字体字号一致，不加粗、不放大。"""
    from api.services.tenders.form_blanks import _blank_tokens, _write_blank_span

    para = para or getattr(run, "_parent", None)
    if para is not None:
        para.part.document.element._fill_styles = para.part.document.styles.element
    el = para._p if para is not None else run._element.getparent()
    owned = [token for token in _blank_tokens(el) if token[0] is run._element]
    if owned and (text or "").strip():
        _write_blank_span(el, owned[0][2], owned[-1][3], text)


_INLINE_LABELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("lotName", ("分标名称", "分标名", "标段名称")),
    ("lotNo", ("分标编号", "分标号", "标段编号", "标段号")),
    ("packageName", ("包名称", "包名")),
    ("packageNo", ("包号", "包编号")),
    ("bidDate", ("投标日期", "投标日 期", "日期")),
)


def _write_tenderer_line(para: Paragraph, name: str) -> None:
    """公司名下划线填空，其后保留完整「（招标人名称）：」。与正文字体一致。"""
    align = para.alignment
    _clear_runs(para)
    name_run = para.add_run((name or "").strip())
    _style_fill_run(name_run, para, underline=True)
    hint_run = para.add_run("（招标人名称）：")
    _style_fill_run(hint_run, para, underline=False)
    if align is not None:
        para.alignment = align


def _set_fill_tab_stop(para: Paragraph, pos_twips: int) -> None:
    """图三空栏：无前导符的左制表位，下划线 tab 拉成贴字底的长实线。"""
    p_pr = para._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:tabs")):
        p_pr.remove(old)
    tabs = OxmlElement("w:tabs")
    tab = OxmlElement("w:tab")
    tab.set(qn("w:val"), "left")
    tab.set(qn("w:leader"), "none")
    tab.set(qn("w:pos"), str(int(pos_twips)))
    tabs.append(tab)
    rpr = p_pr.find(qn("w:rPr"))
    if rpr is not None:
        rpr.addprevious(tabs)
    else:
        p_pr.append(tabs)


def _add_form_blank(para: Paragraph) -> None:
    """空栏：全角空格实线下划线。不用制表符，避免预览把 tab 拉出页边。"""
    _add_form_pad(para, 8)


_LETTER_CONTACT_KW: dict = {
    "align": WD_ALIGN_PARAGRAPH.LEFT,
    "left_indent_cm": 3.2,
    "line_spacing": 1.5,
    "space_before": 6,
    "space_after": 4,
    "line_em": 8,
}


# 投标函网址/电话/传真/邮编：四字标签对齐，下划线拉到同一右缘
_LETTER_FIELD_KW: dict = {
    **_LETTER_CONTACT_KW,
    "line_em": 22,
    "nowrap": True,
}


_COVER_SIGN_KW: dict = {
    **_LETTER_CONTACT_KW,
    "left_indent_cm": 3.6,
    "space_before": 8,
    "space_after": 6,
    "line_em": 8,
}


_LETTER_ADDR_KW: dict = {
    **_LETTER_CONTACT_KW,
    "line_spacing": 2.0,
    "space_before": 8,
    "space_after": 8,
    "line_em": 8,
}


_SIGN_BOTTOM_PAD_CM = 2.2


_EMU_PER_CM = 360000.0


def _scrub_hints(para: Paragraph, hints: tuple[str, ...]) -> None:
    for run in para.runs:
        raw = run.text
        if not raw:
            continue
        text = raw
        for hint in hints:
            text = text.replace(hint, "")
        text = text.replace("（）：", "").replace("（）", "")
        if text.strip() in {"）", "（", "："}:
            text = ""
        if text != raw:
            run.text = text


def _write_para(
    para: Paragraph,
    text: str,
    *,
    size: float | None = None,
    bold: bool | None = False,
) -> None:
    """整段替换：与正文同字号，仅下划线、不加粗。"""
    del size, bold
    align = para.alignment
    _clear_runs(para)
    run = para.add_run(text)
    _style_fill_run(run, para, underline=True)
    if align is not None:
        para.alignment = align


def _insert_bottom_sign_spacer_after(para: Paragraph, *, sign_cm: float) -> Paragraph | None:
    doc = para.part.document
    height = _sign_spacer_cm(doc, sign_cm=sign_cm, stop_el=para._element.getnext())
    if height < 0.35:
        return None
    spacer = doc.add_paragraph()
    _apply_sign_spacer_paragraph(spacer, height)
    para._element.addnext(spacer._element)
    spacer.paragraph_format.keep_with_next = True
    return spacer


def _write_plain(para: Paragraph, text: str, *, size: float = 12, bold: bool = False) -> None:
    _clear_runs(para)
    run = para.add_run(text)
    _font(run, size, bold=bold)


def _is_toc_list_line(para: Paragraph) -> bool:
    """目录条目：一、 / 1.1 / 第一章。不要把正文里 List Paragraph 标题当成目录。"""
    style = para.style.name if para.style else ""
    if style in {"toc 1", "TOC 1", "toc 2", "TOC 2"}:
        return True
    raw = (para.text or "").strip()
    if re.match(r"^[一二三四五六七八九十]+[、.．]", raw):
        return True
    if re.match(r"^\d+(?:\.\d+)+", raw):
        return True
    if re.match(r"^第[一二三四五六七八九十0-9]+章", raw):
        return True
    return False


def _find_technical_heading(doc: Document) -> Paragraph | None:
    """定位正文「其他材料 / 技术标」标题，跳过目录里的同名条目。"""
    candidates: list[Paragraph] = []
    for para in doc.paragraphs:
        if _compact(para.text) not in {"其他材料", "技术标实施方案"}:
            continue
        if _is_toc_list_line(para):
            continue
        style = para.style.name if para.style else ""
        if style.startswith("Heading") or style in {"Title", "Body Text"}:
            return para
        candidates.append(para)
    return candidates[0] if candidates else None


def _fill_technical_section(
    doc: Document, brief: BidBrief, catalog_media: dict | None = None
) -> list[str]:
    heading = _find_technical_heading(doc)
    if heading is None:
        return []
    _write_plain(heading, "技术标（实施方案）", size=16, bold=True)
    _bookmark_paragraph(heading, "toc_other")
    cursor = heading
    intro = _insert_paragraph_after(cursor)
    _write_plain(
        intro,
        "本部分为技术标。按本次招标要求提供方案说明及所需图纸。"
        "不响应技术要求会大量扣分。公司资格、业绩、报价与函件见商务标及附件。",
        size=12,
        bold=False,
    )
    cursor = intro
    sub = _insert_paragraph_after(cursor)
    _write_plain(sub, "一、文字描述", size=14, bold=True)
    _bookmark_paragraph(sub, "toc_other_text")
    body = _insert_paragraph_after(sub)
    _write_plain(body, tech_plan_body(brief), size=12, bold=False)
    cursor = body
    draw_title = _insert_paragraph_after(cursor)
    _write_plain(draw_title, "二、图纸", size=14, bold=True)
    _bookmark_paragraph(draw_title, "toc_other_draw")
    cursor = draw_title
    warnings = _embed_tech_drawings(doc, draw_title, catalog_media)
    if not tech_plan_text(brief):
        warnings.append("技术标实施方案文字说明待补，已在 Word 中标注或按供货期写入工期")
    return warnings


def _drop_para(para: Paragraph) -> None:
    el = para._element
    parent = el.getparent()
    if parent is not None:
        parent.remove(el)


def _date_line(iso: str) -> str:
    year, month, day = _ymd(iso)
    return f"{year}    年    {month}    月    {day}    日"


def _chapter5_toc_tree(brief: BidBrief) -> list[dict]:
    note = tech_plan_text(brief)
    chaps = tech_chapter_titles(note)
    if len(chaps) >= 2:
        tech_kids = [{"title": t, "bookmark": "toc_other"} for t in chaps]
    else:
        tech_kids = [
            {"title": "文字描述", "bookmark": "toc_other_text"},
            {"title": "图纸", "bookmark": "toc_other_draw"},
        ]
    tree = [
        {
            "title": "投标函及投标函附录",
            "bookmark": "toc_letter",
            "children": [
                {"title": "投标函", "bookmark": "toc_letter"},
                {
                    "title": "投标函附录",
                    "bookmark": "toc_letter_app",
                    "children": [
                        {"title": "分项报价表", "bookmark": "toc_quote"},
                        {"title": "支付条件", "bookmark": "toc_pay"},
                    ],
                },
            ],
        },
        {
            "title": "法定代表人身份证明及授权委托书",
            "bookmark": "toc_legal",
            "children": [
                {"title": "法定代表人身份证明", "bookmark": "toc_legal"},
                {"title": "授权委托书", "bookmark": "toc_auth"},
            ],
        },
        {"title": "技术偏差表", "bookmark": "toc_dev"},
        {"title": "企业业绩", "bookmark": "toc_perf"},
        {"title": "原厂生产承诺", "bookmark": "toc_factory"},
        {
            "title": "技术标（实施方案）",
            "bookmark": "toc_other",
            "children": tech_kids,
        },
    ]
    if brief.includeCommitment:
        tree.append({"title": "投标承诺书", "bookmark": "toc_commit"})
    return tree


def _toc_region(doc: Document) -> tuple[Paragraph | None, list[Paragraph]]:
    """旧目录区：目录标题后到目录条目结束，或显式换页/分节/Heading 正文为止。"""
    toc_title: Paragraph | None = None
    lines: list[Paragraph] = []
    marked = False
    for para in doc.paragraphs:
        n = _compact(para.text)
        if n == "目录":
            toc_title = para
            continue
        if toc_title is None:
            continue
        # Body boundaries take precedence over the permissive legacy TOC matcher.
        style = para.style.name if para.style else ""
        explicit_entry = "PAGEREF" in para._p.xml or style.upper().startswith("TOC")
        if not explicit_entry and (
            (style.startswith("Heading") and n)
            or _p_sectpr(para._p) is not None
            or _p_has_page_br(para._p)
            or _has_page_break_before(para._p)
        ):
            break
        if _looks_like_toc_entry(para):
            marked = True
            lines.append(para)
            continue
        if marked:
            text = (para.text or "").strip()
            if not text or any(mark in text for mark in ("备注", "应编制", "页码及内容")):
                lines.append(para)
                continue
            break
        style = para.style.name if para.style else ""
        if style.startswith("Heading") and n and n != "目录":
            break
        if _p_sectpr(para._p) is not None:
            break
        if _p_has_page_br(para._p) or _has_page_break_before(para._p):
            break
        lines.append(para)
    return toc_title, lines


def _scrub_toc_title_bookmarks(toc_title: Paragraph) -> None:
    for start in list(toc_title._p.findall(qn("w:bookmarkStart"))):
        name = start.get(qn("w:name")) or ""
        if name.startswith("toc_"):
            continue
        bid = start.get(qn("w:id"))
        toc_title._p.remove(start)
        for end in list(toc_title._p.findall(qn("w:bookmarkEnd"))):
            if end.get(qn("w:id")) == bid:
                toc_title._p.remove(end)


_TOC_TITLE_ALIASES = {
    "其他材料": "技术标",
    "技术标": "技术标",
    "技术标实施方案": "技术标",
    "技术标（实施方案）": "技术标",
    "企业业绩": "企业业绩",
    "近年完成的类似项目": "企业业绩",
    "类似项目业绩": "企业业绩",
    "类似业绩": "企业业绩",
    "技术偏差表": "技术偏差表",
    "技术偏离表": "技术偏差表",
    "商务和技术偏差表": "技术偏差表",
    "技术和商务差异表": "技术偏差表",
    "投标承诺书": "投标承诺书",
    "投标承诺函": "投标承诺书",
    "响应承诺书": "投标承诺书",
    "响应承诺函": "投标承诺书",
    "分项报价表": "分项报价表",
    "投标报价及分项报价表": "分项报价表",
    "投标报价表": "分项报价表",
    "原厂生产承诺": "原厂生产承诺",
    "原厂生产承诺书": "原厂生产承诺",
    "原厂承诺": "原厂生产承诺",
    "法定代表人身份证明": "法定代表人身份证明",
    "法定代表人身份证明文件": "法定代表人身份证明",
    "授权委托书": "授权委托书",
    "法定代表人授权委托书": "授权委托书",
}


def _toc_match_key(text: str) -> str:
    """目录与正文对齐用的标题键；仅做称谓归一，不改显示文字。"""
    key = toc_title_key(text)
    if key in _TOC_TITLE_ALIASES:
        return _TOC_TITLE_ALIASES[key]
    if "近年完成的类似项目" in key or "类似项目业绩" in key or "企业业绩" in key:
        return "企业业绩"
    if key.startswith("技术偏差") or key.startswith("技术偏离"):
        return "技术偏差表"
    if key.startswith("投标承诺") or key.startswith("响应承诺"):
        return "投标承诺书"
    return key


def _looks_like_toc_entry(para: Paragraph) -> bool:
    """目录行只认 PAGEREF 或 TOC 样式，避免把带「一、」的正文标题当成目录。"""
    if _pageref_bookmark(para) is not None:
        return True
    style = para.style.name if para.style else ""
    return style.lower().startswith("toc")


def _active_outline_items(brief: BidBrief | None) -> list:
    if brief is None:
        return []
    out = []
    for item in brief.outlineItems or []:
        title = (item.title or "").strip()
        if item.skipped or not title:
            continue
        if _compact(title) in {"目录", "封面"}:
            continue
        out.append(item)
    return out


def _body_paragraphs_after_toc(doc: Document, old: list[Paragraph]) -> list[Paragraph]:
    """目录区之后的正文档落；正文标题常带「一、」，不能再靠 _is_toc_list_line 判断。"""
    paragraphs = doc.paragraphs
    toc_idx = next(
        (i for i, para in enumerate(paragraphs) if _compact(para.text) == "目录"),
        None,
    )
    if toc_idx is None:
        return []
    old_elements = [para._p for para in old]
    body: list[Paragraph] = []
    for para in paragraphs[toc_idx + 1 :]:
        if any(para._p is element for element in old_elements):
            continue
        if _looks_like_toc_entry(para):
            continue
        body.append(para)
    return body


def _find_outline_body_heading(
    paragraphs: list[Paragraph],
    title: str,
    used: list[Paragraph],
) -> Paragraph | None:
    key = _toc_match_key(title)
    if not key:
        return None

    def available(para: Paragraph) -> bool:
        return para not in used and not _looks_like_toc_entry(para)

    bookmark = next(
        (bm for name, bm in _HEADING_BOOKMARKS if _compact(name) == _compact(title)),
        None,
    )
    if bookmark:
        for para in paragraphs:
            if not available(para):
                continue
            if any(
                start.get(qn("w:name")) == bookmark
                for start in para._p.findall(qn("w:bookmarkStart"))
            ):
                return para

    for para in paragraphs:
        if available(para) and _toc_match_key(para.text) == key:
            return para
    if len(key) < 4:
        return None
    for para in paragraphs:
        if not available(para):
            continue
        other = _toc_match_key(para.text)
        if len(other) >= 4 and (other in key or key in other):
            return para
    return None


def _ensure_outline_bookmark(
    para: Paragraph,
    item,
    assigned: set[str],
    all_names: set[str],
) -> str:
    """正文章节已有 toc_ 书签就复用；否则用大纲条目 ID 生成稳定书签。"""
    for start in para._p.findall(qn("w:bookmarkStart")):
        name = start.get(qn("w:name")) or ""
        if name.startswith("toc_") and name not in assigned:
            assigned.add(name)
            return name
    stem = "toc_" + re.sub(r"[^\w]", "_", (getattr(item, "id", "") or "").strip())[:30]
    if stem in {"toc_", "toc"}:
        stem = "toc_" + re.sub(r"[^\w]", "_", _toc_match_key(item.title) or "section")[:24]
    name = stem
    suffix = 2
    while name in all_names or name in assigned:
        name = f"{stem}_{suffix}"
        suffix += 1
    all_names.add(name)
    assigned.add(name)
    _bookmark_paragraph(para, name)
    return name


def _outline_toc_tree(matched: list[tuple]) -> list[dict]:
    levels = [max(1, min(4, int(getattr(item, "level", 1) or 1))) for item, _bm, _para in matched]
    base = min(levels) if levels else 1
    roots: list[dict] = []
    stack: list[tuple[int, dict]] = []
    for (item, bookmark, para), level in zip(matched, levels, strict=True):
        level = max(1, level - base + 1)
        title = (item.title or "").strip() or (para.text or "").strip()
        node = {"title": title, "bookmark": bookmark}
        if title_canon(title)[0]:
            node["bare"] = True
        while stack and stack[-1][0] >= level:
            stack.pop()
        if stack:
            stack[-1][1].setdefault("children", []).append(node)
        else:
            roots.append(node)
        stack.append((level, node))
    return roots


def _outline_toc_rows(
    doc: Document,
    brief: BidBrief,
    scheme: str,
    old: list[Paragraph],
) -> tuple[list[tuple[str, str, int, str]], list[str]]:
    """目录与正文同源：只收录 outlineItems 中、且正文确有同名标题的章节。"""
    items = _active_outline_items(brief)
    if not items:
        return [], []
    body = _body_paragraphs_after_toc(doc, old)
    if not body:
        return [], []
    all_names = {
        start.get(qn("w:name"))
        for start in doc.element.iter(qn("w:bookmarkStart"))
        if start.get(qn("w:name"))
    }
    assigned: set[str] = set()
    used: list[Paragraph] = []
    matched: list[tuple] = []
    skipped: list[str] = []
    for item in items:
        para = _find_outline_body_heading(body, item.title, used)
        if para is None:
            skipped.append(item.title)
            continue
        bookmark = _ensure_outline_bookmark(para, item, assigned, all_names)
        used.append(para)
        matched.append((item, bookmark, para))
    if not matched:
        return [], skipped
    return flatten_toc_tree(_outline_toc_tree(matched), scheme), skipped


def _rebuild_toc(doc: Document, brief: BidBrief, *, with_pages: bool, fmt=None) -> list[str]:
    toc_title, old = _toc_region(doc)
    if toc_title is None:
        return []
    _scrub_toc_title_bookmarks(toc_title)
    scheme = fmt.tocNumbering if fmt is not None else "cn"
    rows, skipped = _outline_toc_rows(doc, brief, scheme, old)
    if not rows:
        # 没有可用大纲时保留原固定模板目录，避免生成空目录。
        rows = flatten_toc_tree(_chapter5_toc_tree(brief), scheme)
    for para in old:
        _drop_para(para)
    anchor = toc_title
    for i, (label, title, level, bm) in enumerate(rows):
        cache = toc_page_cache(i, fmt) if fmt is not None else "1"
        neo = _insert_paragraph_after(anchor)
        _write_toc_line(
            neo,
            i,
            title,
            bm,
            cache,
            label=label,
            with_pages=with_pages,
            level=level,
        )
        anchor = neo
    return skipped


def _ensure_toc_entries(
    doc: Document,
    *,
    include_commitment: bool = True,
    with_pages: bool = True,
    fmt=None,
    brief: BidBrief | None = None,
) -> list[str]:
    if brief is None:
        brief = BidBrief(includeCommitment=include_commitment)
    return _rebuild_toc(doc, brief, with_pages=with_pages, fmt=fmt)


def _is_factory_body(n: str) -> bool:
    if not n:
        return False
    if any(mark in n for mark in ("见模", "投标产品生产厂商", "承担原厂责任")):
        return True
    if n.endswith("：") and any(k in n for k in ("公司", "局", "中心", "院")):
        return True
    return False


def _append_right_sign_block(after: Paragraph, brief: BidBrief, *, unit: str) -> None:
    # 标签是“法定代表人或其委托代理人”，用户只填法人时优先使用法人。
    signer = (brief.legalPersonName or "").strip() or (brief.agentName or "").strip()
    year, month, day = _ymd(brief.bidDate)
    spacer = _insert_bottom_sign_spacer_after(after, sign_cm=4.2)
    p1 = _insert_paragraph_after(spacer or after)
    _rewrite_labeled_underline(
        p1,
        [(unit, (brief.bidderName or "").strip(), "")],
        align=WD_ALIGN_PARAGRAPH.RIGHT,
        space_before=4,
        space_after=6,
    )
    p2 = _insert_paragraph_after(p1)
    _rewrite_labeled_underline(
        p2,
        [("法定代表人或其委托代理人（签字或盖章）：", signer, "")],
        align=WD_ALIGN_PARAGRAPH.RIGHT,
        space_before=8,
        space_after=6,
    )
    p3 = _insert_paragraph_after(p2)
    _rewrite_labeled_underline(
        p3,
        [("日期：", f"{year}年{month}月{day}日", "")],
        align=WD_ALIGN_PARAGRAPH.RIGHT,
        space_before=8,
        space_after=4,
    )
    _glue_sign_off(after.part.document, spacer, [p1, p2, p3])


def _write_auth_paragraph(para: Paragraph, brief: BidBrief) -> None:
    """用唯一的整段授权书路径写入角色槽位，避免按空位顺序错配。"""
    # 调用统一文本生成器作为内容判据；下面仅把其四个结构化槽位恢复为版式下划线。
    _auth_text(brief)
    _clear_runs(para)
    para.paragraph_format.line_spacing = 1.5
    para.paragraph_format.space_before = Pt(6)
    para.paragraph_format.space_after = Pt(6)
    _use_body_style(para)
    legal = (brief.legalPersonName or "").strip()
    agent = (brief.agentName or "").strip()
    bidder = (brief.bidderName or "").strip()
    project = (brief.projectName or "").strip()
    _form_run(para, "本人 ", underline=False)
    _form_run(para, legal or "　　　", underline=True)
    _form_run(para, " （姓名）系 ", underline=False)
    _form_run(para, bidder, underline=True)
    _form_run(para, " （投标人名称）的法定代表人，现委托 ", underline=False)
    _form_run(para, agent or "　　　", underline=True)
    _form_run(
        para,
        " （姓名）为我方代理人。代理人根据授权，以我方名义签署、澄清、说明、"
        "补正、递交、撤回、修改 ",
        underline=False,
    )
    _form_run(para, project or "　　　", underline=True)
    _form_run(para, " 投标文件、签订合同和处理有关事宜，其法律后果由我方承担。", underline=False)
    _set_word_wrap(para, enabled=False)
    _scrub_hints(para, ("（姓名）", "（投标人名称）"))


def _auth_role_names(text: str) -> tuple[str, str]:
    """从授权书正文提取法人和代理人槽位，不依赖任何具体人名。"""
    raw = re.sub(r"[\r\n\t]", "", text or "")
    legal = ""
    agent = ""
    if "法定代表人" in raw:
        head = raw.split("法定代表人", 1)[0]
        if "本人" in head and "系" in head:
            legal = head.split("本人", 1)[1].rsplit("系", 1)[0]
    if "现委托" in raw and "为我方代理人" in raw:
        agent = raw.split("现委托", 1)[1].split("为我方代理人", 1)[0]
    for key in ("（姓名）", "(姓名)", "姓名", "：", ":"):
        legal = legal.replace(key, "")
        agent = agent.replace(key, "")
    legal = re.sub(r"[_＿—\-－]+", "", legal)
    agent = re.sub(r"[_＿—\-－]+", "", agent)
    return legal.replace(" ", "").replace("　", "").strip(), agent.replace(" ", "").replace(
        "　", ""
    ).strip()


def normalize_auth_role_paragraphs(doc: Document, brief: BidBrief) -> int:
    """统一授权委托书正文的法人/代理人槽位，按语义一次性写入。"""
    changed = 0
    from api.services.tenders.directory_guard import cover_nodes

    cover = cover_nodes(doc)
    for para in doc.paragraphs:
        if para._p in cover:
            continue
        raw = para.text or ""
        if not (raw.strip().startswith("本人") and "法定代表人" in raw and "现委托" in raw):
            continue
        _write_auth_paragraph(para, brief)
        _validate_auth_paragraph(para, brief)
        changed += 1
    return changed


def _validate_auth_paragraph(para: Paragraph, brief: BidBrief) -> None:
    legal_in_text, agent_in_text = _auth_role_names(para.text)
    expected_legal = (brief.legalPersonName or "").strip()
    expected_agent = (brief.agentName or "").strip()
    if legal_in_text and legal_in_text != expected_legal:
        logger.error("授权委托书法人角色错位：text=%r brief=%r", legal_in_text, expected_legal)
    if agent_in_text and agent_in_text != expected_agent:
        logger.error("授权委托书代理人角色错位：text=%r brief=%r", agent_in_text, expected_agent)
    if not expected_agent and agent_in_text:
        logger.error("授权委托书代理人字段为空但正文出现人名，自动清空代理人槽位")
        _write_auth_paragraph(
            para, brief.model_copy(update={"agentName": "", "agentAuthUntil": ""})
        )


def _fill_paragraphs(
    doc: Document,
    brief: BidBrief,
    media: dict | None = None,
    inlined: set[str] | None = None,
) -> Paragraph | None:
    from api.services.tenders.pdf_format import _compact_signature_flow, _self_sign_note

    doc.element._fill_styles = doc.styles.element
    note = _self_sign_note(brief)
    if note:
        logger.info(note)
    price_cn = rmb_uppercase(brief.bidPriceYuan)
    price_en = rmb_figure(brief.bidPriceYuan)
    extra = (brief.extraNote or "").strip()
    year, month, day = _ymd(brief.bidDate)
    section = "cover"
    drop: list[Paragraph] = []
    quote_anchor: Paragraph | None = None
    letter_date_done = False
    letter_sign_gapped = False
    legal_sign_gapped = False
    auth_legal_id_done = False
    auth_agent_id_done = False
    auth_agent_line_done = False
    auth_body_para: Paragraph | None = None
    auth_sign_started = False
    hints_project = ("（项目名称）", "（项目名称")
    hints_bidder = ("（投标人名称）",)

    for para in doc.paragraphs:
        raw = para.text
        n = _compact(raw)
        style = para.style.name if para.style else ""
        heading = style.startswith("Heading")

        if n.startswith("第五章"):
            drop.append(para)
            continue
        if n.startswith("目录") or n == "目录":
            section = "toc"
            continue
        if section == "toc" and not heading:
            if "备注" in n or "应编制" in n or "页码及内容" in n:
                drop.append(para)
            continue
        if heading:
            for title, bookmark in _HEADING_BOOKMARKS:
                if n == _compact(title):
                    _bookmark_paragraph(para, bookmark)
                    break
        if n == "投标函及投标函附录" and heading:
            section = "letter"
            continue
        if n == "投标函附录":
            section = "appendix"
            _bookmark_paragraph(para, "toc_letter_app")
            continue
        if n == "投标函" and section == "letter":
            _bookmark_paragraph(para, "toc_letter")
        if n == "支付条件" and heading:
            section = "pay"
            continue
        if n == "分项报价表" and heading:
            section = "quote"
            continue
        if n == "法定代表人身份证明" and heading:
            section = "legal"
            continue
        if n == "授权委托书" and heading:
            section = "auth"
            continue
        if n == "技术偏差表" and heading:
            section = "dev"
            continue
        if "近年完成的类似项目" in n:
            section = "perf"
            _bookmark_paragraph(para, "toc_perf")
            continue
        if "正在供货和新承接" in n:
            section = "perf"
            continue
        if n == "原厂生产承诺" and heading:
            section = "factory"
            continue
        if n == "其他材料" and heading:
            section = "other"
            continue

        if section == "cover":
            if "项目名称" in n:
                _fill_blanks(para, brief.projectName)
                _scrub_hints(para, hints_project)
            elif n.startswith("投标人") and "盖单位公章" in n:
                mashed_legal = "法定代表人" in n
                _remove_line_drawings(para)
                _rewrite_labeled_underline(
                    para,
                    [("投标人：", brief.bidderName, "（盖单位公章）")],
                    **_COVER_SIGN_KW,
                )
                from api.services.tenders.style_roles import (
                    build_style_profile,
                    classify_paragraph,
                    most_common_body_style,
                    normalize_body_paragraph,
                )

                profile = build_style_profile(doc)
                role = classify_paragraph(para, profile)
                if role.role != "body":
                    logger.warning(
                        "落款段按 style_roles 判定为 %s，仍清理继承样式：%s",
                        role.role,
                        para.text[:40],
                    )
                if not normalize_body_paragraph(para, profile, most_common_body_style(doc)):
                    logger.warning("正文样式未取得正文大小，保留原字号：%s", para.text[:40])
                if mashed_legal and "法定代表人" not in _compact(para.text):
                    legal_p = _insert_paragraph_after(para)
                    _rewrite_labeled_underline(
                        legal_p,
                        [("法定代表人或其委托代理人：", "", "（签字）")],
                        **_COVER_SIGN_KW,
                    )
            elif "法定代表人或其委托代理人" in n and "盖单位公章" not in n:
                _rewrite_labeled_underline(
                    para,
                    [("法定代表人或其委托代理人：", "", "（签字）")],
                    **_COVER_SIGN_KW,
                )
            elif n.startswith("日期") or n == "年月日":
                _rewrite_date_line(para, year, month, day, **_COVER_SIGN_KW)
            continue

        if section == "letter":
            if "招标人名称" in n:
                _write_tenderer_line(para, brief.tenderer)
            elif "投标保证金" in n:
                if brief.bidBondYuan is None:
                    logger.warning("投标函未解析到投标保证金金额，保留空白")
                else:
                    _fill_blanks(
                        para,
                        rmb_uppercase(brief.bidBondYuan),
                        f"¥{rmb_figure(brief.bidBondYuan)}",
                    )
            elif (
                "愿意以人民币投标总报价" in n or "我方已认真研究了" in n or "我方已仔细研究了" in n
            ):
                _fill_blanks(
                    para,
                    brief.projectName,
                    price_cn,
                    price_en,
                    f"{brief.deliveryDays}日历天" if brief.deliveryDays else "",
                    brief.quality,
                )
                _scrub_hints(para, hints_project)
            elif "其他补充说明" in n:
                if extra:
                    appended = _insert_paragraph_after(para)
                    _clear_runs(appended)
                    run = appended.add_run(f"9．（其他补充说明）：{extra}。")
                    _style_fill_run(run, appended, underline=False)
            elif n.startswith("投标人") and "盖单位公章" in n:
                if not letter_sign_gapped:
                    _insert_bottom_sign_spacer_before(para, sign_cm=3.2)
                    letter_sign_gapped = True
                _rewrite_labeled_underline(
                    para,
                    [("投标人：", brief.bidderName, "（盖单位公章）")],
                    **{**_LETTER_SIGN_RIGHT_KW, "space_before": 16},
                )
                para.paragraph_format.keep_with_next = True
            elif "法定代表人或其委托代理人" in n:
                _rewrite_labeled_underline(
                    para,
                    [
                        (
                            "法定代表人或其委托代理人：",
                            (brief.agentName or "").strip(),
                            "（签字或盖章）",
                        )
                    ],
                    **_LETTER_SIGN_RIGHT_KW,
                )
                para.paragraph_format.keep_with_next = True
            elif n in {"签字或盖章", "签字", "盖章"} or n.startswith("签字或盖章"):
                drop.append(para)
            elif n.startswith(
                (
                    "地址",
                    "网址",
                    "电话",
                    "传真",
                    "邮政编码",
                    "邮编",
                    "邮箱",
                    "电子信箱",
                    "电子邮箱",
                    "项目联系人",
                )
            ):
                drop.append(para)
            elif n.startswith("日期") or n == "年月日":
                if letter_date_done:
                    drop.append(para)
                else:
                    _rewrite_date_line(
                        para,
                        year,
                        month,
                        day,
                        **{**_LETTER_SIGN_RIGHT_KW, "label": "日期："},
                    )
                    letter_date_done = True
            continue

        if section in {"appendix", "pay"}:
            if "盖单位公章" in n or "盖单位章" in n or (n.startswith("投标人") and "签字" in n):
                mashed_legal = "法定代表人" in n
                seal = "（盖单位公章）" if "公章" in n else "（盖单位章）"
                label = "投标人名称：" if "名称" in n else "投标人："
                _rewrite_labeled_underline(
                    para,
                    [(label, brief.bidderName, seal)],
                    **_LETTER_SIGN_RIGHT_KW,
                )
                if mashed_legal and "法定代表人" not in _compact(para.text):
                    legal_p = _insert_paragraph_after(para)
                    sign_hint = "（签字）" if "签字" in n else "（签字或盖章）"
                    _rewrite_labeled_underline(
                        legal_p,
                        [("法定代表人或委托代理人：", "", sign_hint)],
                        **_LETTER_SIGN_RIGHT_KW,
                    )
            elif n == "年月日" or n.startswith("日期"):
                _rewrite_date_line(para, year, month, day, **_LETTER_SIGN_RIGHT_KW)
            continue

        if section == "quote":
            if "附表" in n:
                quote_anchor = para
                align = para.alignment
                _clear_runs(para)
                run = para.add_run("备注：详见附表。工程量与招标清单一致，综合单价按投标总价折算。")
                _font(run, 10.5)
                run.underline = False
                if align is not None:
                    para.alignment = align
            continue

        if section == "legal":
            if n.startswith("投标人名称"):
                _fill_blanks(para, brief.bidderName)
            elif n.startswith("单位性质"):
                _fill_blanks(para, brief.bidderNature)
            elif n.startswith("地址"):
                _fill_blanks(para, (brief.bidderAddress or "").strip())
                pf = para.paragraph_format
                pf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
                pf.line_spacing = 2.0
                pf.space_before = Pt(12)
                pf.space_after = Pt(12)
            elif "成立时间" in n:
                fy, fm, fd = (
                    _ymd(brief.foundedDate) if (brief.foundedDate or "").strip() else ("", "", "")
                )
                _fill_blanks(para, fy, fm, fd, (brief.businessTerm or "").strip())
            elif n.startswith("姓名"):
                _fill_blanks(
                    para,
                    (brief.legalPersonName or "").strip(),
                    (brief.legalPersonGender or "").strip(),
                    (brief.legalPersonAge or "").strip(),
                    (brief.legalPersonTitle or "").strip(),
                )
            elif "的法定代表人" in n:
                _fill_blanks(para, brief.bidderName)
                _scrub_hints(para, hints_bidder)
            elif n.startswith("投标人：") and "盖单位公章" in n:
                if not legal_sign_gapped:
                    inline_id_scans(
                        doc,
                        (media or {}).get("id_legal") if media else None,
                        empty_slot=id_slot("id_legal"),
                        before=para,
                    )
                    if inlined is not None:
                        inlined.add("id_legal")
                    _insert_bottom_sign_spacer_before(para, sign_cm=4.4)
                    legal_sign_gapped = True
                para.paragraph_format.keep_with_next = True
                para.paragraph_format.keep_together = True
                _rewrite_labeled_underline(
                    para,
                    [("投标人：", brief.bidderName, "（盖单位公章）")],
                    **_SIGN_OFF_KW,
                )
            elif n == "年月日":
                _rewrite_date_line(para, year, month, day, **_SIGN_OFF_KW)
            continue

        if section == "auth":
            if n.startswith("本人") and "法定代表人" in n:
                # 授权委托书正文统一走整段生成；同一段不再叠加旧的按位置填空路径。
                _write_auth_paragraph(para, brief)
                auth_body_para = para
            elif n.startswith("委托期限"):
                until = (brief.agentAuthUntil or "").strip() or "至本项目投标有效期届满"
                if not (brief.agentName or "").strip():
                    # 未委托时保留模板空线，不能写默认期限或任何解释性占位词。
                    until = ""
                    _clear_runs(para)
                _rewrite_labeled_underline(
                    para,
                    [("委托期限：", until, "。代理人无转委托权。" if until else "")],
                    align=WD_ALIGN_PARAGRAPH.LEFT,
                    line_spacing=1.5,
                    space_before=6,
                    space_after=6,
                )
            elif n.startswith("投标人") and (
                "法定代表人" in n or "盖单位公章" in n or "盖单位章" in n
            ):
                if not auth_sign_started:
                    if (brief.agentName or "").strip():
                        inline_id_scans(
                            doc,
                            (media or {}).get("id_agent") if media else None,
                            empty_slot=id_slot("id_agent"),
                            before=para,
                        )
                        if inlined is not None:
                            inlined.add("id_agent")
                    _insert_bottom_sign_spacer_before(para, sign_cm=6.6)
                auth_sign_started = True
                para.paragraph_format.keep_with_next = True
                para.paragraph_format.keep_together = True
                mashed_legal = "法定代表人" in n
                _rewrite_labeled_underline(
                    para,
                    [("投标人：", brief.bidderName, "（盖单位公章）")],
                    **_SIGN_OFF_KW,
                )
                if mashed_legal and "法定代表人" not in _compact(para.text):
                    legal_p = _insert_paragraph_after(para)
                    _rewrite_labeled_underline(
                        legal_p,
                        [
                            (
                                "法定代表人：",
                                "",
                                "（签字）",
                            )
                        ],
                        **_SIGN_OFF_KW,
                    )
            elif n.startswith("身份证号码") and "委托代理人" not in n:
                # 委托期限后、落款前的身份证行与签字区重复，丢掉。
                if not auth_sign_started:
                    drop.append(para)
                elif not auth_legal_id_done:
                    _rewrite_labeled_underline(
                        para,
                        # 本轮明确要求授权委托书中的法人证号留空，不从资料库或其它字段推导。
                        [("身份证号码：", "", "")],
                        **{**_SIGN_OFF_KW, "line_em": 18},
                    )
                    auth_legal_id_done = True
                elif auth_agent_id_done:
                    drop.append(para)
                else:
                    _rewrite_labeled_underline(
                        para,
                        # 代理人证号与代理人姓名同源；姓名为空时始终保持空线。
                        [("身份证号码：", "", "")],
                        **{**_SIGN_OFF_KW, "line_em": 18},
                    )
                    auth_agent_id_done = True
            elif "委托代理人" in n and "法定代表人" not in n:
                mashed_id = "身份证" in n
                if not auth_sign_started or auth_agent_line_done:
                    drop.append(para)
                else:
                    _rewrite_labeled_underline(
                        para,
                        [("委托代理人：", "", "（签字）")],
                        **{**_SIGN_OFF_KW, "line_em": 18},
                    )
                    auth_agent_line_done = True
                    if mashed_id:
                        if "身份证" in _compact(para.text):
                            _fill_blanks(para, "", "")
                        else:
                            id_p = _insert_paragraph_after(para)
                            _rewrite_labeled_underline(
                                id_p,
                                [("身份证号码：", "", "")],
                                **{**_SIGN_OFF_KW, "line_em": 18},
                            )
                        auth_agent_id_done = True
            elif n == "年月日":
                _rewrite_date_line(para, year, month, day, **_SIGN_OFF_KW)
            continue

        if section == "factory":
            if _is_factory_body(n):
                last = _write_factory_commitment(para, brief)
                _append_right_sign_block(last, brief, unit="承诺单位（盖章）：")
            continue

        if section == "other":
            # 去掉模板里「本部分附企业介绍…」说明段，待补资料改用后文小标题+方框
            if n:
                drop.append(para)
            continue

    for para in drop:
        _drop_para(para)
    if auth_body_para is not None:
        _validate_auth_paragraph(auth_body_para, brief)
    _compact_signature_flow(doc)
    return quote_anchor


def _fill_tables(doc: Document, brief: BidBrief, facts=None) -> list[str]:
    notes: list[str] = []
    price_cn = rmb_uppercase(brief.bidPriceYuan)
    price_en = rmb_figure(brief.bidPriceYuan)
    perf_iter = iter(_ordered_perf_lines(brief))
    for table in doc.tables:
        kind = _table_kind(table)
        if kind == "appendix":
            notes.extend(_fill_appendix_table(table, brief, price_cn, price_en, facts))
        elif kind == "pay":
            _fill_payment_table(table, brief)
        elif kind == "dev":
            _fill_deviation_table(table, brief)
        elif kind == "perf":
            _fill_perf_table(table, next(perf_iter, None))
    return notes


def _table_kind(table: Table) -> str:
    if not table.rows or not table.rows[0].cells:
        return ""
    joined = "".join(_compact(c.text) for c in table.rows[0].cells)
    if "招标文件要求" in joined:
        return "dev"
    if "支付阶段" in joined or "支付比例" in joined:
        return "pay"
    if "不含税综合单价" in joined or "技术参数要求" in joined:
        return "quote"
    first = _compact(table.rows[0].cells[0].text)
    if first.startswith("项目名称"):
        if len(table.rows[0].cells) >= 3:
            return "appendix"
        return "perf"
    return ""


def _hide_proofing_marks(doc: Document) -> None:
    """关闭拼写/语法红波浪线，避免中文技术用语被标红。

    注意：不要开启 w:updateFields。分页改造后目录使用 PAGEREF，
    若强制打开时更新全部域，OnlyOffice/WPS 预览会卡住数秒到数十秒。
    目录页码已写入域缓存；需要精确页码时可在 Word 里手动更新域。
    """
    root = doc.settings.element
    for tag in ("hideSpellingErrors", "hideGrammaticalErrors"):
        el_tag = qn(f"w:{tag}")
        for old in list(root.findall(el_tag)):
            root.remove(old)
        el = OxmlElement(f"w:{tag}")
        el.set(qn("w:val"), "true")
        root.append(el)
    for old in list(root.findall(qn("w:updateFields"))):
        root.remove(old)


_CONTACT_FIELDS = {
    "bidderAddress",
    "bidderPhone",
    "bidderFax",
    "bidderPostcode",
    "bidderWebsite",
    "bidderEmail",
}


def _is_signoff_line(text: str) -> bool:
    compact = re.sub(r"\s+", "", text or "")
    match = re.match(r"([^:：]+)[:：]", compact)
    return bool((match and match[1] in _SIGNING_LABELS) or _SIGNOFF_DATE.fullmatch(compact))


def _fill_appendix_table(
    table: Table, brief: BidBrief, price_cn: str, price_en: str, facts=None
) -> list[str]:
    from api.services.tenders.outline import _clean_pm_name

    notes: list[str] = []
    pm = _clean_pm_name(brief.pmName or "")
    cert = (brief.pmCertNo or "").strip()
    if cert in {"", "/", "／", "无"}:
        cert = ""
    grade = (brief.pmGrade or "").strip()
    if grade in {"/", "／", "无"}:
        grade = ""
    valid = ""
    if brief.bidValidityDays:
        valid = f"自投标截止之日起{int(brief.bidValidityDays)}日历天"
    if price_cn and price_en:
        total_price = f"（大写）{price_cn}（¥{price_en}元）"
    elif price_cn:
        total_price = f"（大写）{price_cn}"
    elif price_en:
        total_price = f"（¥{price_en}元）"
    else:
        total_price = ""
    invitation = "invitation:"
    mapping = {
        "项目名称": (brief.projectName or "", invitation),
        "投标人": (brief.bidderName or "", invitation),
        "投标总报价": (total_price, invitation),
        "投标范围": ((brief.bidContent or "").strip(), invitation),
        "投标内容": ((brief.bidContent or "").strip(), invitation),
        "投标质量": (brief.quality, invitation),
        "交货期": (f"{brief.deliveryDays}日历天" if brief.deliveryDays else "", invitation),
        "工期": (f"{brief.deliveryDays}日历天" if brief.deliveryDays else "", invitation),
        "投标工期": (f"{brief.deliveryDays}日历天" if brief.deliveryDays else "", invitation),
        "质保期": (f"基础要求{brief.warrantyYears}年" if brief.warrantyYears else "", invitation),
        "投标有效期": (valid, invitation),
        "安全生产措施费": (
            rmb_pair(brief.safetyFeeYuan) if brief.safetyFeeYuan is not None else "",
            invitation,
        ),
        "暂列金额": (
            rmb_pair(brief.provisionalYuan) if brief.provisionalYuan is not None else "",
            invitation,
        ),
        "专业工程暂估价": (
            rmb_pair(brief.primeCostYuan) if brief.primeCostYuan is not None else "",
            invitation,
        ),
        "项目经理": (pm, "qual:"),
        "注册证号": (cert, "qual:"),
        "专业等级": (grade, "qual:"),
        "缺陷责任期": ((brief.defectPeriod or "").strip(), invitation),
        "履约担保金额": ((brief.perfBond or "").strip(), invitation),
        "履约担保": ((brief.perfBond or "").strip(), invitation),
        "需要说明的问题": ((brief.extraNote or "").strip(), ""),
    }
    if facts:
        from api.services.tenders.facts import fact_fill

        for key in ("项目经理", "注册证号", "专业等级"):
            cur = mapping.get(key, ("", ""))[0]
            blank = {"", "________", "无"} if key == "专业等级" else {"", "________"}
            if cur and cur not in blank:
                continue
            val, note = fact_fill(key, "pm", facts)
            if note and note not in notes:
                notes.append(note)
            if val:
                mapping[key] = (val, "qual:")
    seen: set[str] = set()
    for row in table.rows:
        label = _compact(row.cells[0].text)
        for key, (raw_value, source) in sorted(
            mapping.items(), key=lambda item: len(item[0]), reverse=True
        ):
            if key in label:
                value = raw_value if should_fill(key, source, raw_value) else ""
                if not value:
                    warning = f"{key} 无依据，已留空"
                    if warning not in notes:
                        notes.append(warning)
                _write_cell(row.cells[-1], value, underline=False)
                seen.add(key)
                break
    need = (
        "项目名称",
        "投标人",
        "投标范围",
        "投标总报价",
        "安全生产措施费",
        "暂列金额",
        "专业工程暂估价",
        "项目经理",
        "注册证号",
        "投标有效期",
        "缺陷责任期",
        "履约担保金额",
        "专业等级",
    )
    for key in need:
        if key in seen:
            continue
        if key == "投标范围" and "投标内容" in seen:
            continue
        if key == "履约担保金额" and "履约担保" in seen:
            continue
        row = table.add_row()
        _write_cell(row.cells[0], key, underline=False, bold=True, center=True, bottom_line=False)
        if len(row.cells) > 1:
            raw_value, source = mapping.get(key, ("", ""))
            value = raw_value if should_fill(key, source, raw_value) else ""
            if not value:
                warning = f"{key} 无依据，已留空"
                if warning not in notes:
                    notes.append(warning)
            _write_cell(row.cells[-1], value, underline=False)
    return notes


def _fill_payment_table(table: Table, brief: BidBrief) -> None:
    pcts = {
        "预付款": brief.prepaidPct,
        "到货款": brief.arrivalPct,
        "结算款": brief.settlementPct,
        "质保金": brief.warrantyPct,
    }
    template_p = None
    for row in table.rows[1:]:
        if len(row.cells) < 3:
            continue
        for para in row.cells[2].paragraphs:
            if _blank_runs(para) and "支付" in (para.text or ""):
                template_p = deepcopy(para._p)
                break
        if template_p is not None:
            break

    for row in table.rows[1:]:
        stage = _compact(row.cells[1].text) if len(row.cells) > 1 else ""
        for key, pct in pcts.items():
            if key not in stage:
                continue
            cell = row.cells[2]
            if template_p is not None:
                para = _replace_cell_paragraph(cell, template_p)
                _fill_blanks(para, str(pct))
            else:
                target = next((p for p in cell.paragraphs if _blank_runs(p)), None)
                if target is not None:
                    _fill_blanks(target, str(pct))
                else:
                    _write_payment_pct(cell, pct)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            break


def _replace_cell_paragraph(cell: _Cell, p_element) -> Paragraph:
    tc = cell._tc
    for child in list(tc):
        if child.tag == qn("w:p"):
            tc.remove(child)
    tc.append(deepcopy(p_element))
    return cell.paragraphs[0]


def _write_payment_pct(cell: _Cell, pct: int | str) -> None:
    """无模板空位时，按预付款格：支付至（常规）+ 下划线数字（不加粗）+ %。"""
    cell.text = ""
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    para = cell.paragraphs[0]
    _strip_para_bottom(para)
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    head = para.add_run("支付至")
    _font(head, 10.5, bold=False)
    num = para.add_run(f" {pct} ")
    _font(num, 10.5, bold=False)
    num.underline = True
    tail = para.add_run("%")
    _font(tail, 10.5, bold=False)


def _strip_cell_underline(cell: _Cell) -> None:
    for para in cell.paragraphs:
        p_pr = para._p.find(qn("w:pPr"))
        if p_pr is not None:
            p_bdr = p_pr.find(qn("w:pBdr"))
            if p_bdr is not None:
                p_pr.remove(p_bdr)
        for run in para.runs:
            run.underline = False
            rpr = run._element.find(qn("w:rPr"))
            if rpr is None:
                continue
            for uel in rpr.findall(qn("w:u")):
                rpr.remove(uel)


def _center_cell(cell: _Cell, *, horizontal: bool) -> None:
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    align = WD_ALIGN_PARAGRAPH.CENTER if horizontal else WD_ALIGN_PARAGRAPH.LEFT
    for para in cell.paragraphs:
        para.alignment = align


def _is_short_cell(text: str) -> bool:
    compact = _compact(text)
    if not compact:
        return True
    if compact in {"无偏差", "……", "...", "序号"}:
        return True
    return len(compact) <= 12


def _fill_deviation_table(table: Table, brief: BidBrief) -> None:
    rows = _deviation_rows(brief)
    _ensure_deviation_rows(table, len(rows))
    data_rows = [row for row in table.rows[1:] if "…" not in _compact(row.cells[0].text)]
    for i, item in enumerate(rows):
        if i >= len(data_rows):
            break
        row = data_rows[i]
        for j, val in enumerate(item):
            if j >= len(row.cells):
                continue
            center = j in (0, 3) or _is_short_cell(val)
            _write_cell(
                row.cells[j],
                val,
                size=9,
                bold=(j == 0),
                underline=False,
                center=center,
                bottom_line=False,
            )
    for extra in data_rows[len(rows) :]:
        for j, cell in enumerate(extra.cells):
            if j == 0:
                continue
            _write_cell(cell, "", size=9, bold=False, underline=False, bottom_line=False)


def _ensure_deviation_rows(table: Table, needed: int) -> None:
    """保证偏差表有足够数据行（最后一行省略号保留）。"""
    if needed <= 0 or len(table.rows) < 2:
        return
    last = table.rows[-1]
    ellipsis = "…" in _compact(last.cells[0].text)
    data_count = len(table.rows) - 1 - (1 if ellipsis else 0)
    while data_count < needed:
        src = table.rows[-2] if ellipsis and len(table.rows) > 2 else table.rows[-1]
        new_tr = deepcopy(src._tr)
        if ellipsis:
            last._tr.addprevious(new_tr)
        else:
            table._tbl.append(new_tr)
        data_count += 1


def _fill_perf_table(table: Table, line: PerformanceLine | None) -> None:
    from api.services.tenders.performance import is_perf_placeholder

    if line is None or not (line.projectName or "").strip():
        fill_perf_placeholders(table)
        return
    pending = is_perf_placeholder(line)
    amount = _perf_amount_text(float(line.amountYuan or 0))
    name_hits = 0
    for row in table.rows:
        if len(row.cells) < 2:
            continue
        label = _compact(row.cells[0].text)
        value = ""
        if "项目概况" in label or "履约情况" in label:
            value = (line.summary or "").strip()
        elif "规格" in label:
            value = (line.spec or "").strip()
        elif "买方联系人" in label:
            value = (line.contact or "").strip()
        elif "买方名称" in label:
            value = (line.client or "").strip()
        elif "合同价格" in label or "签约合同价" in label:
            value = amount
        elif "备注" in label:
            value = (line.note or "").strip()
        elif "项目名称" in label:
            name_hits += 1
            value = (
                (line.projectName or "").strip()
                if name_hits == 1
                else (line.location or line.projectName or "").strip()
            )
        if not value and pending and "项目名称" not in label:
            value = "待补充"
        if value:
            _write_cell(row.cells[-1], value, size=10.5, bold=False, underline=False)


def _append_pdf_pages(
    doc: Document,
    pdf_path: Path,
    *,
    max_pages: int = 6,
    title: bool = True,
    leading_break: bool = True,
) -> int:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        logger.warning("pypdfium2 missing, skip qualification pages")
        return 0

    try:
        pdf = pdfium.PdfDocument(str(pdf_path))
    except Exception:
        logger.exception("open qualification pdf failed")
        return 0

    try:
        count = min(len(pdf), max_pages)
        if count <= 0:
            return 0
        from api.services.tenders.placeholders import _render_pdf_page_jpeg

        if leading_break:
            doc.add_page_break()
        if title:
            para = doc.add_paragraph()
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = para.add_run("附件：企业资质文件扫描件")
            _font(run, 16, bold=True)
        inserted = 0
        for i in range(count):
            try:
                page = pdf[i]
                buf = _render_pdf_page_jpeg(page)
                if i > 0:
                    doc.add_page_break()
                cap = doc.add_paragraph()
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
                cap_run = cap.add_run(f"资质文件 第 {i + 1} 页")
                _font(cap_run, 10.5)
                pic = doc.add_paragraph()
                pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
                pic.add_run().add_picture(buf, width=Cm(15.5))
                inserted += 1
            except Exception:
                logger.exception("render qualification page %s failed", i + 1)
        return inserted
    finally:
        try:
            pdf.close()
        except Exception:
            pass


def qualification_attach_notes(
    doc: Document,
    pdf_path: Path | None,
    *,
    title: bool = True,
    leading_break: bool = True,
) -> list[str]:
    if pdf_path and pdf_path.is_file():
        pages = _append_pdf_pages(doc, pdf_path, title=title, leading_break=leading_break)
        if pages:
            return [
                f"已插入资质文件 {pages} 页扫描件",
                "资质彩页/扫描件未单独编页，装订时请按招标书对图纸、彩页的约定处理",
            ]
        return ["资质 PDF 未能渲染为图片，Word 中未插入扫描件"]
    return [
        "未找到资质 PDF。可将本次投标人的资质 PDF复制到 "
        "storage/tender-assets/weitai-qualifications.pdf 后重新生成"
    ]


# 与目录条目对应的章标题；投标函附录 / 支付条件也另起一页，避免挤在上一节签字盖章区。
_CHAPTER_PAGE_TITLES = {
    "目录",
    "投标函及投标函附录",
    "投标函附录",
    "支付条件",
    "分项报价表",
    "法定代表人身份证明",
    "授权委托书",
    "技术偏差表",
    "原厂生产承诺",
    "其他材料",
    "技术标实施方案",
    "投标承诺书",
}


# 签字盖章块起始：在其前插入空段，给盖章留出空间
_SIGN_BLOCK_MARKS = ("盖单位公章", "盖单位章")


def _set_section_type(sect_pr, value: str) -> None:
    if sect_pr is None:
        return
    for old in list(sect_pr.findall(qn("w:type"))):
        sect_pr.remove(old)
    typ = OxmlElement("w:type")
    typ.set(qn("w:val"), value)
    sect_pr.append(typ)


def _set_section_next_page(sect_pr) -> None:
    _set_section_type(sect_pr, "nextPage")


def _set_section_continuous(sect_pr) -> None:
    _set_section_type(sect_pr, "continuous")


def _normalize_section_page_numbers(doc: Document) -> None:
    """封面节原先从第 11 页起算（第五章残稿），改为全书从 1 连续编号。"""
    for i, section in enumerate(doc.sections):
        sp = section._sectPr
        for old in list(sp.findall(qn("w:pgNumType"))):
            sp.remove(old)
        if i == 0:
            pg = OxmlElement("w:pgNumType")
            pg.set(qn("w:start"), "1")
            sp.append(pg)


def _normalize_body_section_breaks(doc: Document) -> None:
    """
    节间一律 continuous：模板里附录/支付条件等默认 nextPage 会多占页，
    导致目录 PAGEREF 与正文分页对不上。真正换页改由显式分页符完成。
    """
    for child in list(doc.element.body):
        if child.tag == qn("w:sectPr"):
            _set_section_continuous(child)
            continue
        if child.tag != qn("w:p"):
            continue
        sect = _p_sectpr(child)
        if sect is not None:
            _set_section_continuous(sect)


def _insert_page_break_paragraph_before(para: Paragraph) -> None:
    """插入仅含分页符的空段。比 pageBreakBefore / 分节 nextPage 更兼容各编辑器。"""
    if _prev_is_explicit_page_break(para):
        return
    br_p = OxmlElement("w:p")
    br_r = OxmlElement("w:r")
    br = OxmlElement("w:br")
    br.set(qn("w:type"), "page")
    br_r.append(br)
    br_p.append(br_r)
    para._p.addprevious(br_p)


def _plain_sectpr(doc: Document):
    sp = deepcopy(doc.sections[0]._sectPr)
    for tag in ("w:headerReference", "w:footerReference", "w:pgNumType", "w:titlePg"):
        for el in list(sp.findall(qn(tag))):
            sp.remove(el)
    _set_section_continuous(sp)
    return sp


def _end_section_at_p(p_el, sect_pr) -> None:
    p_pr = p_el.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        p_el.insert(0, p_pr)
    for old in list(p_pr.findall(qn("w:sectPr"))):
        p_pr.remove(old)
    p_pr.append(deepcopy(sect_pr))


def _para_section_index(doc: Document, para: Paragraph) -> int:
    idx = 0
    target = para._p
    for child in doc.element.body:
        if child is target:
            return idx
        if child.tag == qn("w:p") and _p_sectpr(child) is not None:
            idx += 1
    return idx


def _first_body_section_index(doc: Document, brief: BidBrief | None = None) -> int:
    items = _active_outline_items(brief)
    if items:
        key = _toc_match_key(items[0].title)
        if key:
            for para in doc.paragraphs:
                if _looks_like_toc_entry(para):
                    continue
                if _toc_match_key(para.text) == key:
                    return _para_section_index(doc, para)
    for para in doc.paragraphs:
        if _compact(para.text) != "投标函及投标函附录":
            continue
        if _looks_like_toc_entry(para):
            continue
        return _para_section_index(doc, para)
    return 2


def _toc_title_and_last_entry(doc: Document) -> tuple[Paragraph | None, Paragraph | None]:
    """目录标题与最后一条 PAGEREF 条目；正文标题带「一、」也不会被误认成目录。"""
    paragraphs = doc.paragraphs
    toc_title = next(
        (para for para in paragraphs if _compact(para.text) == "目录"),
        None,
    )
    if toc_title is None:
        return None, None
    last = toc_title
    started = False
    toc_idx = next(i for i, para in enumerate(paragraphs) if para._p is toc_title._p)
    for para in paragraphs[toc_idx + 1 :]:
        if _looks_like_toc_entry(para):
            last = para
            started = True
            continue
        text = (para.text or "").strip()
        if not text:
            continue
        if any(mark in text for mark in ("备注", "应编制", "页码及内容")):
            continue
        break
    return toc_title, (last if started else None)


def _body_start_after_toc(doc: Document, last_entry: Paragraph) -> Paragraph | None:
    """目录最后一条 PAGEREF 之后的第一段正文，不猜 Heading 或「一、」标题。"""
    paragraphs = doc.paragraphs
    start = next(
        (i for i, para in enumerate(paragraphs) if para._p is last_entry._p),
        None,
    )
    if start is None:
        return None
    for para in paragraphs[start + 1 :]:
        if _looks_like_toc_entry(para):
            continue
        text = (para.text or "").strip()
        if not text:
            continue
        if any(mark in text for mark in ("备注", "应编制", "页码及内容")):
            continue
        return para
    return None


def _force_page_break_paragraph_before(para: Paragraph):
    """确保目标段前是独立分页段，并返回该段，供分节使用。"""
    _set_page_break_before(para, False)
    prev = para._p.getprevious()
    if prev is not None and prev.tag == qn("w:p") and _p_has_page_br(prev):
        text = "".join(node.text or "" for node in prev.iter(qn("w:t"))).strip()
        if not text:
            return prev
    br_p = OxmlElement("w:p")
    br_r = OxmlElement("w:r")
    br = OxmlElement("w:br")
    br.set(qn("w:type"), "page")
    br_r.append(br)
    br_p.append(br_r)
    para._p.addprevious(br_p)
    return br_p


def _isolate_toc_section(doc: Document, brief: BidBrief | None = None) -> None:
    """目录独占一页：按 PAGEREF 目录块定位正文，前后各插显式分页符。"""
    toc_title, last_entry = _toc_title_and_last_entry(doc)
    if toc_title is None:
        return
    body_start = _body_start_after_toc(doc, last_entry) if last_entry is not None else None

    # 模板常为「目\t录」，规范成「目录」便于检索与排版
    if (toc_title.text or "").replace("\t", "").strip() == "目录":
        _write_plain(toc_title, "目录", size=16, bold=True)
    prev = _force_page_break_paragraph_before(toc_title)
    _end_section_at_p(prev, _plain_sectpr(doc))
    if body_start is not None:
        prev = _force_page_break_paragraph_before(body_start)
        _end_section_at_p(prev, _plain_sectpr(doc))


def _set_page_break_before(para: Paragraph, on: bool = True) -> None:
    p_pr = para._p.get_or_add_pPr()
    for old in list(p_pr.findall(qn("w:pageBreakBefore"))):
        p_pr.remove(old)
    if on:
        el = OxmlElement("w:pageBreakBefore")
        el.set(qn("w:val"), "true")
        p_pr.append(el)


def _is_chapter_start(text: str) -> bool:
    n = _compact(text)
    if not n:
        return False
    if n == "目录":
        return True
    if n in _CHAPTER_PAGE_TITLES:
        return True
    # 「（三）支付条件」「（二）投标函附录」等带序号标题
    if n.endswith("支付条件") and "投标函及" not in n:
        return True
    if n.endswith("投标函附录") and "及" not in n:
        return True
    if "近年完成的类似项目" in n:
        return True
    # 「正在供货」是业绩子表，不单独强制另起一页
    if n.startswith("附件：企业资质") or n.startswith("附件企业资质"):
        return True
    return False


def _prev_is_explicit_page_break(para: Paragraph) -> bool:
    el = para._p.getprevious()
    while el is not None:
        if el.tag == qn("w:tbl"):
            return False
        if el.tag == qn("w:p"):
            if _p_has_page_br(el) or _has_page_break_before(el):
                return True
            if _p_sectpr(el) is not None and _sect_starts_new_page(_p_sectpr(el)):
                return True
            text = "".join(t.text or "" for t in el.iter(qn("w:t"))).strip()
            if text:
                return False
            el = el.getprevious()
            continue
        el = el.getprevious()
    return False


def _outline_chapter_keys(brief: BidBrief | None) -> set[str]:
    items = _active_outline_items(brief)
    if not items:
        return set()
    levels = [max(1, int(getattr(item, "level", 1) or 1)) for item in items]
    base = min(levels)
    return {
        _toc_match_key(item.title)
        for item, level in zip(items, levels, strict=True)
        if level <= base
    }


def _mark_chapter_page_starts(doc: Document, brief: BidBrief | None = None) -> None:
    """各章标题另起一页。优先显式分页符，已有换页则不重复。"""
    outline_keys = _outline_chapter_keys(brief)
    for para in doc.paragraphs:
        n = _compact(para.text)
        if n == "目录" or _looks_like_toc_entry(para):
            continue
        if not (para.text or "").strip():
            continue
        is_start = bool(outline_keys and _toc_match_key(para.text) in outline_keys)
        if not is_start and _is_chapter_start(para.text):
            is_start = True
        if not is_start:
            continue
        if _prev_is_explicit_page_break(para):
            _set_page_break_before(para, False)
            continue
        _insert_page_break_paragraph_before(para)
        _set_page_break_before(para, False)


def _is_signature_block_start(text: str) -> bool:
    raw = text or ""
    n = _compact(raw)
    if not any(mark in n for mark in _SIGN_BLOCK_MARKS):
        return False
    return (
        n.startswith("投标人")
        or n.startswith("投标人名称")
        or "投标人" in n[:12]
        or "投 标 人" in raw
        or "投　标　人" in raw
    )


def _count_blank_paras_before(para: Paragraph, *, limit: int = 6) -> int:
    n = 0
    el = para._p.getprevious()
    while el is not None and n < limit:
        if el.tag != qn("w:p"):
            break
        if _p_has_page_br(el) or _has_page_break_before(el):
            break
        if _p_sectpr(el) is not None:
            break
        text = "".join(t.text or "" for t in el.iter(qn("w:t"))).strip()
        if text:
            break
        n += 1
        el = el.getprevious()
    return n


def _sign_follows_letter_body(para: Paragraph) -> bool:
    """投标函/附录正文已经很长，再垫空段会把落款挤到下一页。"""
    el = para._p.getprevious()
    for _ in range(36):
        if el is None:
            break
        if el.tag == qn("w:p"):
            t = "".join(n.text or "" for n in el.iter(qn("w:t")))
            if any(
                k in t
                for k in (
                    "我方已仔细研究",
                    "我方已认真研究",
                    "承包工程",
                    "不撤销投标",
                    "投标函附录",
                    "愿意以人民币",
                )
            ):
                return True
        el = el.getprevious()
    return False


def _pad_signature_blocks(doc: Document, *, blanks: int = 3) -> None:
    """Compatibility entry: compact existing gaps, never add signature blanks."""
    from api.services.tenders.pdf_format import _compact_signature_flow

    _compact_signature_flow(doc)


def _relative_toc_pages(raw: dict[str, int], fmt=None) -> dict[str, int]:
    if not raw:
        return {}
    start = fmt.pageNumberStart if fmt is not None else "body"
    if start == "body":
        base = min(raw.values())
        return {name: max(1, page - base + 1) for name, page in raw.items()}
    if start == "cover":
        return {name: max(1, page) for name, page in raw.items()}
    return {name: max(1, page - 1) for name, page in raw.items()}


def _finalize_pagination(doc: Document, fmt=None, brief: BidBrief | None = None) -> dict[str, int]:
    """分页：分节 continuous + 章标题显式分页；目录页码按正文书签实测估算。"""
    from api.services.tenders.material_layout import mark_repeating_headers

    mark_repeating_headers(doc)
    _normalize_section_page_numbers(doc)
    _normalize_body_section_breaks(doc)
    _isolate_toc_section(doc, brief)
    _mark_chapter_page_starts(doc, brief)
    _pad_signature_blocks(doc)
    pages = _relative_toc_pages(_estimate_bookmark_pages(doc), fmt)
    _apply_toc_page_numbers(doc, pages, pending="待更新")
    return pages


def _apply_template_format(doc: Document, brief: BidBrief, volume: str = "") -> list[str]:
    """公司模板：页脚仍按原规则。页边距和正文字体只在该卷标书写明时改。"""
    from api.services.tenders.format_rules import apply_volume_format
    from api.services.tenders.schema import VolumeFormat

    fmt = brief.documentFormat
    notes = format_brief_notes(fmt)
    if fmt.coverNeedSeal:
        notes.append("招标书要求封面加盖公章，请在打印后于封面预留处盖章")
    vol = (volume or "").strip().lower()
    spec: VolumeFormat | None = None
    if vol == "technical":
        spec = fmt.technicalFormat
    elif vol == "business":
        spec = fmt.businessFormat
    body_si = _first_body_section_index(doc, brief)
    for i, section in enumerate(doc.sections):
        if spec is not None and spec.marginSet:
            section.left_margin = Cm(spec.marginLeftCm)
            section.right_margin = Cm(spec.marginRightCm)
            section.top_margin = Cm(spec.marginTopCm)
            section.bottom_margin = Cm(spec.marginBottomCm)
        numbered, restart = section_page_flags(i, fmt, body_section=body_si)
        apply_footer_page_number(section, fmt, numbered=numbered, restart=restart)
    if spec is not None and (spec.fontSet or spec.bodySizeSet):
        font_only = VolumeFormat(
            fontSet=spec.fontSet,
            fontName=spec.fontName,
            bodySizeSet=spec.bodySizeSet,
            bodySizePt=spec.bodySizePt,
        )
        painted = apply_volume_format(doc, font_only, where="公司模板")
        notes.extend(n for n in painted if "正文" in n)
    if spec is not None and spec.marginSet:
        notes.append(
            "已按标书改公司模板页边距"
            f" 上{spec.marginTopCm:g} 下{spec.marginBottomCm:g}"
            f" 左{spec.marginLeftCm:g} 右{spec.marginRightCm:g}cm"
        )
    return notes


def _blank_person_brief(brief: BidBrief) -> BidBrief:
    fmt = brief.documentFormat.model_copy(update={"coverShowBidder": False})
    return brief.model_copy(
        update={
            "bidderName": "",
            "legalPersonName": "",
            "agentName": "",
            "pmName": "",
            "documentFormat": fmt,
        }
    )


def _normalize_assembly_agent(brief: BidBrief) -> None:
    # 只有本次用户来源的代理人字段能进入任何渲染路径；历史来源一律清空。
    if (getattr(brief, "agentNameSource", "") or "").strip().lower() == "history":
        brief.agentName = ""
        brief.agentIdNo = ""
        brief.agentNameSource = ""
        brief.agentIdNoSource = ""
    elif not (brief.agentName or "").strip():
        brief.agentIdNo = ""
        brief.agentIdNoSource = ""
    else:
        brief.agentNameSource = "user"
        brief.agentIdNoSource = "user" if (brief.agentIdNo or "").strip() else ""


def _assembly_materials(
    brief: BidBrief,
    volume: str,
    catalog_slots: list | None,
    catalog_media: dict | None,
    load_media: Callable,
) -> tuple[BidBrief, list, dict]:
    """None 表示需要查找附件，空字典表示调用方已过滤，禁止从本地目录回填。"""
    if catalog_slots is None:
        from api.services.tenders.slots import prepare_bid_slots

        catalog_slots, local_media = prepare_bid_slots(brief)
        if catalog_media is None:
            catalog_media = local_media
    elif catalog_media is None:
        catalog_media = load_media(catalog_slots)
    if volume == "technical":
        from api.services.tenders.technical_package import scoped_inputs

        brief, catalog_slots, catalog_media = scoped_inputs(brief, catalog_slots, catalog_media)
    return brief, catalog_slots, catalog_media


def _try_original_format(
    inputs: AssemblyInputs, dest: Path, fill_technical: Callable, fill_business: Callable
) -> tuple[Path, list[str]] | None:
    """优先填写原件副本。有上传记录却没有可用格式章时，禁止切换到固定模板。"""
    from api.services.tenders.pdf_format import assemble_from_word_format

    brief, vol = inputs.brief, inputs.volume
    hit = assemble_from_word_format(
        brief,
        dest,
        volume=vol,
        catalog_slots=inputs.slots,
        catalog_media=inputs.media,
        catalog_facts=inputs.facts,
    )
    if hit is None:
        if (brief.invitationId or "").strip():
            from common.errors import AppError, ErrorCode

            raise AppError(
                ErrorCode.VALIDATION,
                "未截到投标文件格式章，请上传带格式章的 Word 后重新识别。未改用公司固定模板。",
                status_code=422,
            )
        return None

    path, notes = hit
    options = {"full_bid": True} if vol == "full" else {}
    if brief.autoDraftTechPlan and vol in {"technical", "full"} and not inputs.render_package:
        inserted, missing = fill_technical(path, brief, **options)
        if inserted:
            notes[:] = [note for note in notes if "未写入技术草稿" not in note]
            notes.append(f"已在格式章既有章节填入 {inserted} 段技术正文")
        notes.extend(missing)
    if brief.autoDraftBizResp and vol in {"business", "full", ""}:
        inserted, missing = fill_business(path, brief, **options)
        if inserted:
            notes.append(f"已在格式章既有章节填入 {inserted} 处商务响应")
        notes.extend(missing)
    return path, notes


def _assemble_outline(
    inputs: AssemblyInputs,
    dest: Path,
    warnings: list[str],
) -> tuple[Path, list[str]]:
    brief = inputs.brief
    items = select_outline(brief, inputs.volume)
    if not items:
        warnings.append("组卷大纲为空或已全部跳过，未按大纲生成")
        if brief.requirementsDriven:
            # 空卷仍需真实的正文和目录锚点，避免固定模板与需求入口互相调用。
            items = [
                OutlineItem(
                    id="empty-volume-review",
                    title="本卷待核对事项",
                    kind="unknown",
                    source="generate",
                    draftBody="【待补充】本卷未识别到适用正文章节，请核对本次招标要求与所选卷别后补充。",
                    draftStatus="drafted",
                )
            ]
        elif not inputs.verbatim:
            # 这里已经决定回退到固定模板，不能再次触发大纲或原件分流。
            return _build_fixed_template(
                brief,
                dest,
                qualification_pdf=inputs.qualification_pdf,
                catalog_slots=inputs.slots,
                catalog_media=inputs.media,
                catalog_facts=inputs.facts,
                volume=inputs.volume,
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    fmt = brief.documentFormat or DocumentFormat()
    apply_section_page(doc.sections[0], fmt)
    _pin_cjk_fonts(doc)
    writer = _OutlineWriter(doc, fmt, inputs, warnings, qualification_attach_notes)
    writer.write(items)
    _save_outline(doc, dest)
    return dest, warnings


def check_volume(brief: BidBrief) -> tuple[bool, list[str]]:
    """先清理代理人来源，再按原件和主体校验结果决定本卷的输入。"""
    from api.services.tenders.company_identity import guard_draft_subjects
    from api.services.tenders.native_outline import prefer_native_format
    from api.services.tenders.quote import validate_quote_source

    _normalize_assembly_agent(brief)
    native = prefer_native_format(brief)
    common_notes = [*guard_draft_subjects(brief), *validate_quote_source(brief)]
    return native, common_notes


def render_volume(
    brief: BidBrief,
    dest: Path,
    *,
    qualification_pdf: Path | None = None,
    catalog_slots: list | None = None,
    catalog_media: dict | None = None,
    catalog_facts: list | None = None,
    volume: str | None = None,
    defer_layout: bool = False,
    checks: tuple[bool, list[str]] | None = None,
    load_media: Callable = attachments_for_slots,
    fill_technical: Callable = _fill_drafted_format_sections,
    fill_business: Callable = _fill_business_format_sections,
) -> tuple[Path, list[str]]:
    """按需求清单、原版格式章或大纲组卷，返回实际文件路径与有序提示。"""
    native, common_notes = checks if checks is not None else check_volume(brief)
    vol = (volume or "").strip()
    anonymous = vol == "technical" and bool(brief.techAnonymous)
    render_package = bool(brief.technicalPackage) and vol in {"technical", "full"}
    named = brief
    if anonymous:
        brief = _blank_person_brief(brief)
    if vol == "technical" and brief.technicalPackage:
        brief = brief.model_copy(update={"layoutMode": "outline", "requirementsDriven": False})

    # 重定向必须先于选材。原版和固定模板只合并公共提示，大纲路径另有空卷和保证金提示。
    outline_notes = list(common_notes)
    if named.bidBondYuan is None:
        outline_notes.append("未解析到投标保证金金额，投标函保留空白")
    brief, slots, media = _assembly_materials(brief, vol, catalog_slots, catalog_media, load_media)
    if vol == "technical":
        common_notes.extend(
            n for n in brief.materialIntentNotes if n.startswith("技术暗标：技术扫描件")
        )
    from api.services.tenders.slots import missing_library_notes

    missing = missing_library_notes(slots, media, volume=vol)
    common_notes.extend(missing)
    outline_notes.extend(missing)
    inputs = AssemblyInputs(
        named=named,
        brief=brief,
        volume=vol,
        native=native,
        anonymous=anonymous,
        render_package=render_package,
        defer_layout=defer_layout,
        qualification_pdf=qualification_pdf,
        slots=slots,
        media=media,
        facts=catalog_facts,
    )
    original = None
    if inputs.verbatim:
        original = _try_original_format(inputs, dest, fill_technical, fill_business)
    path, notes = (
        original if original is not None else _assemble_outline(inputs, dest, outline_notes)
    )
    merged = list(dict.fromkeys([*common_notes, *(notes or [])]))
    return finish_assembly(path, inputs, merged, preserve_headings=original is not None)


def build_bid_docx(
    brief: BidBrief,
    dest: Path,
    *,
    qualification_pdf: Path | None = None,
    catalog_slots: list | None = None,
    catalog_media: dict | None = None,
    catalog_facts: list | None = None,
    volume: str = "",
    defer_layout: bool = False,
) -> tuple[Path, list[str]]:
    """兼容固定模板入口。原版和需求清单只分流一次，不再调用大纲入口。"""
    from api.services.tenders.native_outline import prefer_native_format
    from api.services.tenders.quote import validate_quote_source

    _normalize_assembly_agent(brief)
    quote_notes = validate_quote_source(brief)
    # 兼容原入口的排版时机。这里仅固定模板允许延后排版，原版和需求卷要立即清理正文。
    if prefer_native_format(brief):
        return render_volume(
            brief,
            dest,
            qualification_pdf=qualification_pdf,
            catalog_slots=catalog_slots,
            catalog_media=catalog_media,
            catalog_facts=catalog_facts,
            volume=volume,
            defer_layout=False,
        )
    if brief.requirementsDriven:
        from api.services.tenders.material_intents import sync_material_outcomes
        from api.services.tenders.requirement_bid import prepare_requirements_bid

        prepared = brief.model_copy(deep=True)
        notes = []
        if prepared.layoutMode != "requirements" or not prepared.outlineItems:
            notes = prepare_requirements_bid(prepared)
        render_brief = prepared.model_copy(update={"layoutMode": "requirements"})
        path, rendered_notes = render_volume(
            render_brief,
            dest,
            qualification_pdf=qualification_pdf,
            catalog_slots=catalog_slots,
            catalog_media=catalog_media,
            catalog_facts=catalog_facts,
            volume=volume,
            defer_layout=False,
        )
        sync_material_outcomes(brief, render_brief)
        return path, list(dict.fromkeys([*notes, *rendered_notes]))
    return _build_fixed_template(
        brief,
        dest,
        qualification_pdf=qualification_pdf,
        catalog_slots=catalog_slots,
        catalog_media=catalog_media,
        catalog_facts=catalog_facts,
        volume=volume,
        defer_layout=defer_layout,
        quote_notes=quote_notes,
    )


def _build_fixed_template(
    brief: BidBrief,
    dest: Path,
    *,
    qualification_pdf: Path | None = None,
    catalog_slots: list | None = None,
    catalog_media: dict | None = None,
    catalog_facts: list | None = None,
    volume: str = "",
    defer_layout: bool = False,
    quote_notes: list[str] | None = None,
) -> tuple[Path, list[str]]:
    """只复制和填写第五章模板。大纲为空回退到此时仍重新校验本卷报价。"""
    if quote_notes is None:
        from api.services.tenders.quote import validate_quote_source

        _normalize_assembly_agent(brief)
        quote_notes = validate_quote_source(brief)
    warnings: list[str] = list(quote_notes)
    if brief.bidPriceYuan <= 0:
        warnings.append("投标总价为 0，请确认是否已填写报价")
    if brief.bidBondYuan is None:
        warnings.append("未解析到投标保证金金额，投标函保留空白")
    if not (brief.legalPersonName or "").strip():
        warnings.append("未填写法定代表人姓名，身份证明中该栏为空白")
    pct = brief.prepaidPct + brief.arrivalPct + brief.settlementPct + brief.warrantyPct
    if pct != 100:
        warnings.append(f"支付比例合计为 {pct}%，建议为 100%")

    template = find_chapter5_template()
    if template is None:
        raise FileNotFoundError(
            "未找到第五章投标文件格式模板。请将空白稿保存为 "
            "apps/api/services/tenders/templates/chapter5.docx"
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template, dest)
    doc = Document(str(dest))
    _pin_cjk_fonts(doc)
    _hide_proofing_marks(doc)
    if catalog_slots is None:
        from api.services.tenders.slots import prepare_bid_slots

        slots, local_media = prepare_bid_slots(brief)
        media = catalog_media if catalog_media is not None else local_media
    else:
        slots = catalog_slots
        media = catalog_media if catalog_media is not None else attachments_for_slots(slots)
    from api.services.tenders.slots import missing_library_notes

    warnings.extend(missing_library_notes(slots, media, volume=volume))
    inlined_ids: set[str] = set()
    quote_anchor = _fill_paragraphs(doc, brief, media=media, inlined=inlined_ids)
    if not (brief.extraNote or "").strip():
        warnings.append("其他补充说明 无依据，已留空")
    # 先清掉模板旧目录，避免填写技术标时把目录行的「其他材料」当成正文标题。
    _ensure_toc_entries(
        doc,
        include_commitment=bool(brief.includeCommitment),
        with_pages=True,
        fmt=brief.documentFormat,
        brief=brief,
    )
    warnings.extend(_fill_technical_section(doc, brief, media))
    warnings.extend(_fill_tables(doc, brief, catalog_facts))
    warnings.extend(_fill_quote_section(doc, brief, quote_anchor))
    inline_records = fill_inline_labeled_blanks(doc, brief)
    inline_filled = sum(int(item.get("filled", 0)) for item in inline_records)
    inline_missing = sorted({str(item["field"]) for item in inline_records if item.get("missing")})
    if inline_filled:
        warnings.append(f"行内标签填空已填 {inline_filled} 处")
    if inline_missing:
        warnings.append("行内标签字段缺失，保留原下划线：" + "、".join(inline_missing))
    _normalize_blank_underlines(doc)

    if brief.includeCommitment:
        append_commitment_letter(doc, brief)
        for para in reversed(doc.paragraphs):
            if _compact(para.text) == "投标承诺书":
                _bookmark_paragraph(para, "toc_commit")
                break
        warnings.append("已附「投标承诺书」（附件五），请核对后签字盖章")

    if brief.attachQualifications:
        warnings.extend(qualification_attach_notes(doc, qualification_pdf))

    from api.services.tenders.placeholders import place_unmatched_slots

    warnings.extend(
        place_unmatched_slots(
            doc,
            slots=slots,
            media=media,
            required_keys=brief.requiredSlotKeys,
            volume=volume,
            skip_keys=inlined_ids,
            requirements=list(brief.bidRequirements or []),
        )
    )
    # 正文（含承诺书、附件、占位资料）全部落位后再定稿目录，确保目录与章节同源。
    toc_skipped = _ensure_toc_entries(
        doc,
        include_commitment=bool(brief.includeCommitment),
        with_pages=True,
        fmt=brief.documentFormat,
        brief=brief,
    )
    if toc_skipped:
        warnings.append(
            "目录仅收录正文存在的章节，以下大纲条目正文缺失，未写入目录："
            + "、".join(dict.fromkeys(toc_skipped))
        )
    from api.services.tenders.business_render import finalize_business_responses

    if volume != "technical":
        warnings.extend(
            finalize_business_responses(
                doc, brief, **({"full_bid": True} if volume == "full" else {})
            )
        )
    if brief.materialDemands:
        from api.services.tenders.material_intents import enforce_material_outcomes

        warnings.extend(
            enforce_material_outcomes(
                doc, brief, media=media, slots=slots, volume=volume or "business"
            )
        )
    _finalize_pagination(doc, brief.documentFormat, brief)
    for i, section in enumerate(doc.sections):
        _ensure_header(section, brief.projectName, cover=(i == 0))
    warnings.extend(_apply_template_format(doc, brief, volume))
    _set_bookmark_outline(
        doc,
        {
            "toc_letter": 1,
            "toc_letter_app": 2,
            "toc_pay": 1,
            "toc_quote": 1,
            "toc_legal": 1,
            "toc_auth": 1,
            "toc_dev": 1,
            "toc_factory": 1,
            "toc_other": 1,
            "toc_other_draw": 2,
            "toc_other_text": 2,
            "toc_commit": 1,
            "toc_perf": 1,
        },
    )
    from api.services.tenders.section_materials import validate_material_uniqueness

    validate_material_uniqueness(doc)
    clean_visible_prompts(doc)
    normalize_signoff_block(doc.paragraphs)
    normalize_table_layout(doc)
    normalize_document_colors(doc)
    from api.services.tenders.technical_toc import finalize

    warnings.extend(
        finalize(doc, brief, facts=catalog_facts, slots=slots, media=media, layout=not defer_layout)
    )
    doc.save(str(dest))
    warnings.append(
        "封面与目录不编页码，从正文首页起编。目录条目已预填页码；"
        "若与正文不符，可在 Word/WPS 中右键目录域「更新域」。"
        "目录独占一页；投标函附录/支付条件等签字节另起一页，签章前已留白。"
    )
    return dest, warnings


def build_bid_format_skeleton(brief: BidBrief, dest: Path) -> Path:
    """Preview the generated outline's layout without responses, prices or private facts."""
    from api.services.tenders.requirement_bid import volume_items
    from api.services.tenders.schema import PlaceholderItem

    preview = brief.model_copy(deep=True)
    preview.bidderName = "【待填写】"
    preview.legalPersonName = ""
    preview.agentName = ""
    preview.bidDate = ""
    preview.techPlanNote = ""
    preview.outlineItems = [
        item.model_copy(
            update={
                "body": "",
                "draftBody": "",
                "inviteExcerpt": "",
            }
        )
        for item in preview.outlineItems
    ]
    volume = (
        preview.generateVolume if preview.generateVolume in {"business", "technical"} else "full"
    )
    items = volume_items(preview, volume)
    doc = Document()
    fmt = preview.documentFormat
    apply_section_page(doc.sections[0], fmt)
    _pin_cjk_fonts(doc)
    _write_cover(doc, preview, fmt, volume=volume)
    _add_next_section(doc, fmt)
    bookmarks = _subset_bookmarks(doc, items)
    _write_toc(doc, items, preview, fmt, bookmarks)
    body_section = 1
    if fmt.pageNumberStart == "body":
        _add_next_section(doc, fmt)
        body_section = 2
    for index, (item, bookmark) in enumerate(zip(items, bookmarks, strict=True)):
        if index or fmt.pageNumberStart != "body":
            _chapter_break(doc)
        _write_heading(doc, _display_title(item), fmt, bookmark)
        if item.id.startswith("req-group-"):
            continue
        doc.add_paragraph("【待生成】本章仅展示格式和落位，正文及资料将在正式生成时填写。")
        if item.kind == "scan":
            draw_placeholder_box(
                doc, PlaceholderItem(key=item.id, title=item.title, hint="证明材料待正式生成时匹配")
            )
    for index, section in enumerate(doc.sections):
        numbered, restart = section_page_flags(index, fmt, body_section=body_section)
        _ensure_header(section, preview.projectName, cover=(index == 0))
        apply_footer_page_number(section, fmt, numbered=numbered, restart=restart)
    _set_bookmark_outline(doc, {bm: item.level for bm, item in zip(bookmarks, items, strict=True)})
    fill_toc_pages(doc, fmt)
    dest.parent.mkdir(parents=True, exist_ok=True)
    normalize_document_colors(doc)
    doc.save(dest)
    return dest


# 保留旧入口已被调用方使用的名称。新增渲染代码直接依赖各自的实现模块。
_add_pageref_run = word_bookmarks._add_pageref_run
_apply_toc_indent = word_bookmarks._apply_toc_indent
_no_underline = word_bookmarks._no_underline
_paragraph_has_page_break = word_bookmarks._paragraph_has_page_break
_set_dot_leader_font = word_bookmarks._set_dot_leader_font
_set_dot_tab = word_bookmarks._set_dot_tab
apply_uniform_border = word_cleanup.apply_uniform_border
clamp_table_width = word_cleanup.clamp_table_width
finalize_body_layout = word_cleanup.finalize_body_layout
postprocess_business_document = word_cleanup.postprocess_business_document
postprocess_document = word_cleanup.postprocess_document
_add_bottom_sign_spacer = word_fields._add_bottom_sign_spacer
_align_sign_label = word_fields._align_sign_label
_apply_fixed_table_widths = word_fields._apply_fixed_table_widths
_distribute_twips = word_fields._distribute_twips
_em_len = word_fields._em_len
_estimate_cm_on_current_page = word_fields._estimate_cm_on_current_page
_forbid_row_split = word_fields._forbid_row_split
_insert_table_after = word_fields._insert_table_after
_line_em_budget = word_fields._line_em_budget
_paragraph_role = word_fields._paragraph_role
_set_tbl_borders = word_fields._set_tbl_borders
_two_digit_md = word_fields._two_digit_md
_usable_width_twips = word_fields._usable_width_twips
_commercial_dev_rows = word_sections._commercial_dev_rows
_technical_dev_rows = word_sections._technical_dev_rows
infer_factory_role = word_sections.infer_factory_role
is_word_heading = word_structure.is_word_heading
