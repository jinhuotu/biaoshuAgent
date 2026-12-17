"""表单字段、落款、单元格和字体的共用 Word 操作。"""

from __future__ import annotations

import re
from copy import deepcopy

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, Twips
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from api.services.tenders.form_blanks import _two_digit_md as _two_digit_md
from api.services.tenders.form_blanks import _ymd as _ymd
from api.services.tenders.schema import BidBrief
from api.services.tenders.word_bookmarks import (
    _clear_runs,
    _drawing_height_cm,
    _font,
    _paragraph_has_page_break,
)
from api.services.tenders.word_structure import _title_style_name, is_word_heading
from api.services.tenders.word_structure import inline_nodes as _inline_nodes


def normalize_document_colors(doc: Document, *, preserve_headings: bool = False) -> int:
    """Make title styles and every explicit run color deterministic black."""
    style_names = {style.style_id: style.name for style in doc.styles}
    from api.services.tenders.directory_guard import cover_nodes

    cover = cover_nodes(doc)
    cover_styles = {
        value
        for node in cover
        if node.tag == qn("w:p")
        for value in node.xpath("./w:pPr/w:pStyle/@w:val")
    }
    changed = 0

    def blacken(rpr) -> None:
        nonlocal changed
        color = rpr.find(qn("w:color"))
        if color is None:
            color = OxmlElement("w:color")
            rpr.append(color)
            changed += 1
        if color.get(qn("w:val")) != "000000":
            color.set(qn("w:val"), "000000")
            changed += 1
        for attr in ("themeColor", "themeShade", "themeTint"):
            key = qn(f"w:{attr}")
            if key in color.attrib:
                del color.attrib[key]
                changed += 1

    if not preserve_headings:
        for style in doc.styles:
            if _title_style_name(style.name) and style.style_id not in cover_styles:
                blacken(style.element.get_or_add_rPr())

    for part in doc.part.package.parts:
        root = getattr(part, "element", None)
        if root is None:
            continue
        if preserve_headings and root.tag in {qn("w:styles"), qn("w:numbering")}:
            # Headings may inherit color from a base style or list definition.
            continue
        headings = set()
        if preserve_headings:
            headings = {
                node for node in root.iter(qn("w:p")) if is_word_heading(doc, Paragraph(node, doc))
            }
        for rpr in root.iter(qn("w:rPr")):
            if rpr in cover or (headings and next(rpr.iterancestors(qn("w:p")), None) in headings):
                continue
            if rpr.find(qn("w:color")) is not None:
                blacken(rpr)
        for paragraph in root.iter(qn("w:p")):
            if paragraph in cover or paragraph in headings:
                continue
            ppr = paragraph.find(qn("w:pPr"))
            style_id = (
                ppr.find(qn("w:pStyle")).get(qn("w:val"))
                if ppr is not None and ppr.find(qn("w:pStyle")) is not None
                else None
            )
            if not _title_style_name(style_names.get(style_id)):
                continue
            for run in paragraph.iter(qn("w:r")):
                blacken(run.get_or_add_rPr())
    return changed


def _clear_bold(rpr) -> None:
    for tag in (qn("w:b"), qn("w:bCs")):
        for old in list(rpr.findall(tag)):
            rpr.remove(old)


def _clone_fill_rpr(source_rpr, *, underline: bool = True):
    """从相邻正文复制字号/字体/字距，填空只加下划线、不加粗、不放大。"""
    rpr = OxmlElement("w:rPr")
    keep = {
        qn("w:rFonts"),
        qn("w:sz"),
        qn("w:szCs"),
        qn("w:spacing"),
        qn("w:kern"),
        qn("w:color"),
    }
    if source_rpr is not None:
        for child in list(source_rpr):
            if child.tag in keep:
                rpr.append(deepcopy(child))
    _clear_bold(rpr)
    if underline:
        for old in list(rpr.findall(qn("w:u"))):
            rpr.remove(old)
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        rpr.append(u)
    return rpr


def _neighbor_rpr(para: Paragraph, skip_run) -> object | None:
    for run in para.runs:
        if run._element is skip_run._element:
            continue
        text = (run.text or "").strip()
        if not text:
            continue
        if _run_underlined(run) and (run._element.find(qn("w:tab")) is not None or not text):
            continue
        rpr = run._element.find(qn("w:rPr"))
        if rpr is not None:
            return rpr
    p_pr = para._p.find(qn("w:pPr"))
    if p_pr is not None:
        return p_pr.find(qn("w:rPr"))
    return None


def _clear_tab_stops(para: Paragraph) -> None:
    p_pr = para._p.find(qn("w:pPr"))
    if p_pr is None:
        return
    for old in p_pr.findall(qn("w:tabs")):
        p_pr.remove(old)


def _run_underlined(run) -> bool:
    rpr = run._element.find(qn("w:rPr"))
    line = rpr.find(qn("w:u")) if rpr is not None else None
    return line is not None and line.get(qn("w:val"), "single") not in {"none", "0", "false", "off"}


def _blank_runs(para: Paragraph) -> list:
    """模板空白栏：带下划线、且几乎只有制表符的 run。"""
    blanks = []
    for run in para.runs:
        if not _run_underlined(run):
            continue
        text = (run.text or "").strip()
        if text and text not in {"元"}:
            continue
        if run._element.find(qn("w:tab")) is None and text:
            continue
        blanks.append(run)
    return blanks


def _fill_blanks(para: Paragraph, *values: str) -> int:
    from api.services.tenders.form_blanks import (
        _blank_ranges,
        _blank_tokens,
        _run_under,
        _write_blank_span,
    )

    para.part.document.element._fill_styles = para.part.document.styles.element
    tokens = list(_blank_tokens(para._p))
    blanks = [
        span
        for span in _blank_ranges(para._p)
        if any(
            _run_under(run) and a < span.end() and b > span.start() for run, _, a, b, _ in tokens
        )
    ]
    filled = 0
    for span, val in reversed(list(zip(blanks, values, strict=False))):
        if not (val or "").strip():
            continue
        _write_blank_span(para._p, span.start(), span.end(), val)
        filled += 1
    return filled


def _style_fill_run(run, para: Paragraph | None = None, *, underline: bool = True) -> None:
    """新建填空 run：样式对齐段落正文，仅下划线。"""
    ref = None
    if para is not None:
        ref = _neighbor_rpr(para, run)
        if ref is None:
            p_pr = para._p.find(qn("w:pPr"))
            if p_pr is not None:
                ref = p_pr.find(qn("w:rPr"))
    r = run._element
    old = r.find(qn("w:rPr"))
    if old is not None:
        r.remove(old)
    r.insert(0, _clone_fill_rpr(ref, underline=underline))


def _use_body_style(para: Paragraph) -> None:
    """封面落款在模板里是 Heading1，OnlyOffice 会当大纲标题转换，又慢还容易「下载失败」。"""
    p_pr = para._p.get_or_add_pPr()
    for old in list(p_pr.findall(qn("w:pStyle"))):
        p_pr.remove(old)
    style = OxmlElement("w:pStyle")
    style.set(qn("w:val"), "BodyText")
    p_pr.insert(0, style)
    rpr = p_pr.find(qn("w:rPr"))
    if rpr is not None:
        p_pr.remove(rpr)


def _em_len(text: str) -> float:
    """宋体 12pt 下汉字≈1em、西文≈0.55em，用来估算填空线长度。"""
    n = 0.0
    for ch in text or "":
        code = ord(ch)
        if ch in {"\u3000", "\u2003"}:
            n += 1.0
        elif code <= 32:
            continue
        elif code < 127:
            n += 0.55
        else:
            n += 1.0
    return n


def _add_form_pad(para: Paragraph, ems: float, *, blank: bool = False) -> None:
    """空栏/补线一律全角空格 + 单实线下划线（w:u single），不用＿/短横，预览里才是实线。"""
    del blank
    n = int(round(max(0.0, ems)))
    if n <= 0:
        return
    _form_run(para, "\u3000" * n, underline=True)


def _set_word_wrap(para: Paragraph, *, enabled: bool) -> None:
    p_pr = para._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:wordWrap")):
        p_pr.remove(old)
    if enabled:
        return
    el = OxmlElement("w:wordWrap")
    el.set(qn("w:val"), "off")
    p_pr.append(el)


def _form_run(para: Paragraph, text: str, *, underline: bool = False) -> None:
    """与图三身份证明同款：继承正文，只加单实线下划线。"""
    run = para.add_run(text)
    _style_fill_run(run, para, underline=underline)
    _clear_bold(run._element.get_or_add_rPr())


def _underline_value(para: Paragraph, value: str, target_em: int) -> None:
    """有字则字下划线再补空；空栏用全角空格+单实线下划线。绝不超出 target。"""
    target = max(0, int(target_em or 0))
    text = (value or "").strip()
    if text:
        _form_run(para, text, underline=True)
        return
    if target >= 1:
        _add_form_pad(para, target)


def _align_sign_label(label: str, width: int = 5) -> str:
    """短标签左右撑满与长标签同宽：空格插在字中间，冒号对齐。"""
    raw = (label or "").strip()
    if raw.endswith("：") or raw.endswith(":"):
        raw = raw[:-1]
    compact = "".join(ch for ch in raw if ch not in {"\u3000", " ", "\t"})
    if not compact:
        return "："
    n = len(compact)
    if n >= width:
        return compact + "："
    extra = width - n
    if n == 1:
        return compact + ("\u3000" * extra) + "："
    gaps = n - 1
    base, rem = divmod(extra, gaps)
    parts: list[str] = []
    for i, ch in enumerate(compact):
        parts.append(ch)
        if i < gaps:
            parts.append("\u3000" * (base + (1 if i < rem else 0)))
    return "".join(parts) + "："


def _line_em_budget(para: Paragraph, label: str, suffix: str, *, size_pt: float = 12.0) -> int:
    """当前段左右缩进后还能排下多少个汉字，用来截断填空线。"""
    doc = para.part.document
    sec = doc.sections[-1]
    usable = float(sec.page_width.cm) - float(sec.left_margin.cm) - float(sec.right_margin.cm)
    pf = para.paragraph_format
    if pf.left_indent:
        usable -= float(pf.left_indent.cm)
    if pf.right_indent:
        usable -= float(pf.right_indent.cm)
    # OnlyOffice/宋体略宽，多留余量，避免最后一个全角空格掉到下一行
    em_cm = max(0.36, size_pt * 2.54 / 72.0)
    remain = usable / em_cm - _em_len(label) - _em_len(suffix) - 1.2
    return max(0, int(remain))


# 落款块靠右半页：短标签冒号轴对齐，横线拉到同一右缘；长度按行宽预算，禁止换行
_LETTER_SIGN_RIGHT_KW: dict = {
    "align": WD_ALIGN_PARAGRAPH.LEFT,
    "left_indent_cm": 4.6,
    "right_indent_cm": 0.7,
    "line_spacing": 1.15,
    "space_before": 2,
    "space_after": 1,
    "nowrap": True,
    "line_em": 18,
    "label_width": 5,
    "fill_to_edge": True,
}


# 身份证明 / 授权委托书落款：标签冒号对齐、单行不换行
_SIGN_LABEL_WIDTH = 5


_SIGN_OFF_KW: dict = {
    "align": WD_ALIGN_PARAGRAPH.LEFT,
    "left_indent_cm": 3.2,
    "right_indent_cm": 0.25,
    "line_spacing": 1.5,
    "space_before": 4,
    "space_after": 4,
    "line_em": 8,
    "nowrap": True,
    "label_width": _SIGN_LABEL_WIDTH,
}


_SIGN_MIN_GAP_CM = 1.5


# 手写签字格目标宽度；实际以行宽为准，宁短不挤换行
_SIGN_BLANK_MIN_EM = 10


_TWIPS_PER_CM = 567


def _is_hand_sign_blank(label: str, value: str, suffix: str) -> bool:
    blob = f"{label}{suffix}{value}"
    return any(k in blob for k in ("签字", "签名", "手签"))


def _fit_hand_sign_fill(para: Paragraph, display: str, suffix: str, *, want_em: int) -> int:
    """签字横线长度：先保证「标签+线+（签字或盖章）」同排，再尽量拉长。"""
    room = _line_em_budget(para, display, suffix)
    if room >= want_em:
        return want_em
    # 预算不够时略减左缩进再量一次
    pf = para.paragraph_format
    cur = float(pf.left_indent.cm) if pf.left_indent else 0.0
    if cur > 2.0 and room < want_em:
        em_cm = 0.38
        need = want_em - room
        shrink = min(cur - 2.0, need * em_cm + 0.3)
        if shrink >= 0.2:
            pf.left_indent = Cm(cur - shrink)
            room = _line_em_budget(para, display, suffix)
    # 至少留一点签字空位，但绝不超过 room（否则后缀必换行）
    return max(4, min(want_em, room))


def _rewrite_labeled_underline(
    para: Paragraph,
    rows: list[tuple[str, str, str]],
    *,
    align=WD_ALIGN_PARAGRAPH.RIGHT,
    line_spacing: float = 1.5,
    space_before: float | None = 8,
    space_after: float | None = 4,
    left_indent_cm: float | None = None,
    right_indent_cm: float | None = 0.55,
    blank_width: int = 16,
    line_em: int = 8,
    nowrap: bool = False,
    label_width: int | None = None,
    fill_to_edge: bool = False,
) -> None:
    """标签 + 单实线下划线 + 后缀。空栏不换行，后缀与横线同一行。"""
    # Existing forms already define the label, underline and tab positions.
    # Reuse those slots; the construction path below is only for a new line.
    from api.services.tenders.form_blanks import (
        _blank_ranges,
        _blank_tokens,
        _fit_filled_run,
        _relax_signature_flow,
        _run_under,
    )

    tokens = list(_blank_tokens(para._p))
    has_blank = any(
        re.search(r"[_＿]", span.group())
        or any(
            _run_under(run) and a < span.end() and b > span.start() for run, _, a, b, _ in tokens
        )
        for span in _blank_ranges(para._p)
    )
    if has_blank:
        _fill_blanks(para, *[value for _, value, _ in rows])
        _relax_signature_flow(para._p)
        return
    if (
        rows
        and all(not value.strip() or value.strip() in para.text for _, value, _ in rows)
        and any(run.underline for run in para.runs)
    ):
        for run in para.runs:
            if any(value.strip() == run.text for _, value, _ in rows if value.strip()):
                _fit_filled_run(para._p, run._r)
        _relax_signature_flow(para._p)
        return
    del blank_width
    _clear_runs(para)
    _clear_tab_stops(para)
    if align is not None:
        para.alignment = align
    pf = para.paragraph_format
    if space_before is not None:
        pf.space_before = Pt(space_before)
    if space_after is not None:
        pf.space_after = Pt(space_after)
    pf.line_spacing = line_spacing
    pf.first_line_indent = Cm(0)
    if left_indent_cm is not None:
        pf.left_indent = Cm(left_indent_cm)
    pf.right_indent = Cm(0.0 if right_indent_cm is None else right_indent_cm)
    _use_body_style(para)
    # 落款/填空一律禁止软换行，避免「（签字或盖章）」掉到下一行
    _set_word_wrap(para, enabled=False)
    soft_cap = max(0, int(line_em or 0))
    for i, (label, value, suffix) in enumerate(rows):
        if i:
            para.add_run().add_break()
        display = _align_sign_label(label, label_width) if label_width else label
        hand = _is_hand_sign_blank(label, value, suffix)
        fill = value
        if hand:
            fill_target = _fit_hand_sign_fill(para, display, suffix, want_em=_SIGN_BLANK_MIN_EM)
        else:
            room = _line_em_budget(para, display, suffix)
            if fill_to_edge:
                fill_target = room
            elif soft_cap:
                fill_target = min(soft_cap, room)
            else:
                fill_target = room
        _form_run(para, display, underline=False)
        _underline_value(para, fill, fill_target)
        if suffix:
            _form_run(para, suffix, underline=False)
    from api.services.tenders.form_blanks import _fit_filled_run, _relax_signature_flow

    for run in para.runs:
        if run.underline and (run.text or "").strip():
            _fit_filled_run(para._p, run._r)
    _relax_signature_flow(para._p)


def _rewrite_date_line(
    para: Paragraph,
    year: str,
    month: str,
    day: str,
    **kw,
) -> None:
    """日期与上方落款同一左缘；年/月/日数字下划线，不用制表虚线。"""
    from api.services.tenders.form_blanks import (
        _blank_ranges,
        _fill_date_placeholders,
        _relax_signature_flow,
    )

    if _blank_runs(para) or (
        all(mark in para.text for mark in ("年", "月", "日")) and _blank_ranges(para._p)
    ):
        if all(str(part or "").strip().isdigit() for part in (year, month, day)):
            if all(mark in para.text for mark in ("年", "月", "日")):
                from types import SimpleNamespace

                _fill_date_placeholders(para._p, SimpleNamespace(bidDate=f"{year}-{month}-{day}"))
            else:
                _fill_blanks(para, f"{year}年{month}月{day}日")
        _relax_signature_flow(para._p)
        return
    align = kw.get("align", WD_ALIGN_PARAGRAPH.LEFT)
    line_spacing = kw.get("line_spacing", 1.75)
    space_before = kw.get("space_before", 6)
    space_after = kw.get("space_after", 6)
    left_indent_cm = kw.get("left_indent_cm")
    _clear_runs(para)
    _clear_tab_stops(para)
    if align is not None:
        para.alignment = align
    pf = para.paragraph_format
    pf.space_before = Pt(space_before)
    pf.space_after = Pt(space_after)
    pf.line_spacing = line_spacing
    pf.first_line_indent = Cm(0)
    if left_indent_cm is not None:
        pf.left_indent = Cm(left_indent_cm)
    right_indent_cm = kw.get("right_indent_cm", 0.55)
    pf.right_indent = Cm(0.0 if right_indent_cm is None else right_indent_cm)
    _use_body_style(para)
    if kw.get("nowrap"):
        _set_word_wrap(para, enabled=False)
    if "label" in kw:
        label = str(kw.get("label") or "")
    else:
        label = "日期："
    label_width = kw.get("label_width")
    if label_width:
        label = _align_sign_label(label, int(label_width))
    soft_cap = int(kw.get("line_em") or 0)
    month = _two_digit_md(month) or month
    day = _two_digit_md(day) or day
    _form_run(para, label, underline=False)
    date_text = f"{year}年{month}月{day}日"
    room = _line_em_budget(para, label, "")
    if soft_cap >= 8 or kw.get("fill_to_edge"):
        fill_target = room if kw.get("fill_to_edge") else min(soft_cap, room)
        _underline_value(para, date_text, fill_target)
        return
    # 预算不够整段日期时，拆成年/月/日，仍不超出 room
    used = 0.0
    for val, tail in ((year, " 年 "), (month, " 月 "), (day, " 日")):
        chunk = f" {val} "
        if used + _em_len(chunk) + _em_len(tail) > room + 0.2:
            break
        _form_run(para, chunk, underline=True)
        _form_run(para, tail, underline=False)
        used += _em_len(chunk) + _em_len(tail)


def _el_plain_text(el) -> str:
    return "".join(node.text or "" for node in el.iter(qn("w:t")))


def _page_body_cm(doc: Document) -> float:
    sec = doc.sections[-1]
    return max(
        16.0,
        float(sec.page_height.cm) - float(sec.top_margin.cm) - float(sec.bottom_margin.cm) - 0.6,
    )


def _tbl_height_cm(tbl) -> float:
    h = 0.0
    rows = tbl.findall(qn("w:tr"))
    for tr in rows:
        val = 0
        tr_pr = tr.find(qn("w:trPr"))
        if tr_pr is not None:
            th = tr_pr.find(qn("w:trHeight"))
            if th is not None:
                val = int(th.get(qn("w:val")) or 0)
        h += val / _TWIPS_PER_CM if val > 0 else 0.72
        h += _drawing_height_cm(tr)
    return max(h, 0.72)


def _p_spacing_cm(child) -> float:
    p_pr = child.find(qn("w:pPr"))
    if p_pr is None:
        return 0.0
    sp = p_pr.find(qn("w:spacing"))
    if sp is None:
        return 0.0
    before = int(sp.get(qn("w:before")) or 0)
    after = int(sp.get(qn("w:after")) or 0)
    return (before + after) / _TWIPS_PER_CM


def _estimate_cm_on_current_page(doc: Document, stop_el=None) -> float:
    """从本页开头估正文高度，用于把落款推到接近页脚且不翻页。"""
    used = 0.0
    body = doc.element.body
    for child in body:
        if stop_el is not None and child is stop_el:
            break
        if child.tag == qn("w:sectPr"):
            continue
        if child.tag == qn("w:tbl"):
            used += _tbl_height_cm(child)
            continue
        if child.tag != qn("w:p"):
            continue
        if _paragraph_has_page_break(child):
            used = 0.35
            continue
        p_pr = child.find(qn("w:pPr"))
        if p_pr is not None and (
            p_pr.find(qn("w:pageBreakBefore")) is not None or p_pr.find(qn("w:sectPr")) is not None
        ):
            used = 0.35
            continue
        draw_h = _drawing_height_cm(child)
        if draw_h > 0:
            used += draw_h + _p_spacing_cm(child) + 0.15
            continue
        text = _el_plain_text(child).strip()
        if not text:
            if p_pr is not None:
                sp = p_pr.find(qn("w:spacing"))
                if sp is not None and (sp.get(qn("w:lineRule")) or "") == "exact":
                    line = int(sp.get(qn("w:line")) or 0)
                    if line:
                        used += line / _TWIPS_PER_CM
                        continue
            used += 0.22
            continue
        lines = max(1, (len(text) + 29) // 30)
        used += 0.48 * lines + 0.22
        if len(text) <= 18:
            used += 0.2
    return used


def _sign_spacer_cm(
    doc: Document,
    *,
    sign_cm: float,
    stop_el=None,
    bottom_pad_cm: float | None = None,
    reserve_cm: float = 0.0,
    max_cm: float = 10.0,
) -> float:
    """No automatic signature padding; retain explicitly configured cover spacing."""
    if bottom_pad_cm is None:
        return 0.0
    # The cover renderer explicitly supplies its lower-page spacing. Ordinary
    # signature callers use the default and must not gain elastic blank space.
    used = _estimate_cm_on_current_page(doc, stop_el=stop_el)
    page = _page_body_cm(doc)
    remain = page - used
    reserve = max(0.0, float(reserve_cm or 0.0))
    cap = max(0.35, float(max_cm or 10.0))
    if remain < sign_cm + _SIGN_MIN_GAP_CM + reserve:
        return 0.0
    budget = remain - sign_cm - bottom_pad_cm - reserve
    if used > page * 0.78 or budget < 0.35:
        return 0.0
    return min(budget, cap)


def _glue_sign_off(doc: Document, spacer: Paragraph | None, lines: list[Paragraph]) -> None:
    """Allow natural breaks within a signature block; only glue split line hints."""
    del doc
    first = spacer or (lines[0] if lines else None)
    if first is None:
        return
    chain = ([spacer] if spacer is not None else []) + lines
    from api.services.tenders.form_blanks import _relax_signature_flow

    for p in chain:
        if p is None:
            continue
        p.paragraph_format.keep_with_next = False
        p.paragraph_format.keep_together = False
        _relax_signature_flow(p._p)


def _apply_sign_spacer_paragraph(para: Paragraph, height_cm: float) -> None:
    """用精确行距撑开空白。不用空表，避免预览把无边框表画成虚线方框。"""
    pf = para.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    pf.first_line_indent = Cm(0)
    pf.left_indent = Cm(0)
    pf.right_indent = Cm(0)
    p_pr = para._p.get_or_add_pPr()
    for old in list(p_pr.findall(qn("w:spacing"))):
        p_pr.remove(old)
    spacing = OxmlElement("w:spacing")
    twips = str(max(240, int(height_cm * _TWIPS_PER_CM)))
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    spacing.set(qn("w:line"), twips)
    spacing.set(qn("w:lineRule"), "exact")
    p_pr.append(spacing)
    _clear_runs(para)
    run = para.add_run("\u200b")
    rpr = run._element.get_or_add_rPr()
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), "2")
    rpr.append(sz)
    sz_cs = OxmlElement("w:szCs")
    sz_cs.set(qn("w:val"), "2")
    rpr.append(sz_cs)


def _add_bottom_sign_spacer(
    doc: Document,
    *,
    sign_cm: float,
    bottom_pad_cm: float | None = None,
) -> Paragraph:
    """在当前页正文后插入弹性空白，把随后落款压到接近页脚、且尽量不翻页。"""
    height = _sign_spacer_cm(doc, sign_cm=sign_cm, bottom_pad_cm=bottom_pad_cm)
    if height < 0.35:
        return None
    para = doc.add_paragraph()
    _apply_sign_spacer_paragraph(para, height)
    para.paragraph_format.keep_with_next = True
    return para


def _insert_bottom_sign_spacer_before(
    para: Paragraph,
    *,
    sign_cm: float,
    reserve_cm: float = 0.0,
    max_cm: float = 10.0,
) -> Paragraph | None:
    doc = para.part.document
    height = _sign_spacer_cm(
        doc,
        sign_cm=sign_cm,
        stop_el=para._element,
        reserve_cm=reserve_cm,
        max_cm=max_cm,
    )
    if height < 0.35:
        return None
    spacer = doc.add_paragraph()
    _apply_sign_spacer_paragraph(spacer, height)
    para._element.addprevious(spacer._element)
    spacer.paragraph_format.keep_with_next = True
    return spacer


def _insert_min_sign_gap(para: Paragraph, *, height_cm: float = 0.45) -> Paragraph:
    """弹性留白不够时，至少跟正文留一点空隙。"""
    doc = para.part.document
    spacer = doc.add_paragraph()
    _apply_sign_spacer_paragraph(spacer, max(0.35, height_cm))
    para._element.addprevious(spacer._element)
    spacer.paragraph_format.keep_with_next = True
    return spacer


def _strip_para_bottom(para: Paragraph) -> None:
    p_pr = para._p.find(qn("w:pPr"))
    if p_pr is None:
        return
    p_bdr = p_pr.find(qn("w:pBdr"))
    if p_bdr is not None:
        p_pr.remove(p_bdr)


def _write_cell(
    cell: _Cell,
    text: str,
    *,
    size: float = 10.5,
    bold: bool = False,
    underline: bool = True,
    center: bool = False,
    bottom_line: bool = False,
    tight: bool = False,
) -> None:
    """单元格填空：默认下划线、不加粗；表头等需加粗时显式传 bold=True。"""
    cell.text = ""
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    para = cell.paragraphs[0]
    _strip_para_bottom(para)
    pad = Pt(0) if tight else Pt(2)
    para.paragraph_format.space_before = pad
    para.paragraph_format.space_after = pad
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT
    lines = (text or "").split("\n")
    for i, line in enumerate(lines):
        if i:
            para.add_run().add_break()
        run = para.add_run(line)
        # 填空内容不加粗；仅表头等显式 bold=True 时加粗。字号不大于正文常用值。
        _font(run, size, bold=bool(bold))
        if underline:
            run.underline = True
        else:
            run.underline = False
            rpr_u = run._element.get_or_add_rPr()
            for uel in list(rpr_u.findall(qn("w:u"))):
                rpr_u.remove(uel)
        if not bold:
            rpr = run._element.get_or_add_rPr()
            _clear_bold(rpr)
    if bottom_line:
        _cell_bottom_line(para)


def _cell_bottom_line(para: Paragraph) -> None:
    p_pr = para._p.get_or_add_pPr()
    p_bdr = p_pr.find(qn("w:pBdr"))
    if p_bdr is None:
        p_bdr = OxmlElement("w:pBdr")
        p_pr.append(p_bdr)
    for old in list(p_bdr):
        if old.tag == qn("w:bottom"):
            p_bdr.remove(old)
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "12")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "000000")
    p_bdr.append(bottom)


def _auth_text(brief: BidBrief) -> str:
    legal = (brief.legalPersonName or "").strip() or "　　　"
    agent = (brief.agentName or "").strip()
    project = (brief.projectName or "").strip() or "　　　"
    if not agent:
        # 模板路径仍保留授权委托书原文的角色槽位；代理人槽位为空，
        # 不用“（不委托）”等机器说明文字代替用户未填内容。
        return (
            f"本人 {legal} （姓名）系 {brief.bidderName} （投标人名称）的法定代表人，"
            f"现委托 　　　（姓名）为我方代理人。代理人根据授权，以我方名义签署、澄清、说明、"
            f"补正、递交、撤回、修改 {project} 投标文件、签订合同和处理有关事宜，"
            "其法律后果由我方承担。"
        )
    until = (brief.agentAuthUntil or "").strip() or "至本项目投标有效期届满"
    return (
        f"本人 {legal} （姓名）系 {brief.bidderName} （投标人名称）的法定代表人，"
        f"现委托 {agent} （姓名）为我方代理人。代理人根据授权，以我方名义签署、澄清、说明、"
        f"补正、递交、撤回、修改 {brief.projectName} 投标文件、签订合同和处理有关事宜，"
        f"其法律后果由我方承担。委托期限：{until}。代理人无转委托权。"
    )


def _usable_width_twips(doc: Document) -> int:
    """版心宽度（页宽减左右边距），再留一点余量避免表格画出页边。"""
    for section in doc.sections:
        usable = (
            int(section.page_width.twips)
            - int(section.left_margin.twips)
            - int(section.right_margin.twips)
        )
        if usable > 5000:
            return max(usable - 120, 5000)
    return int(Cm(16.0).twips)


def _distribute_twips(total: int, ratios: tuple[int, ...]) -> list[int]:
    weight = sum(ratios)
    parts = [total * r // weight for r in ratios]
    parts[-1] += total - sum(parts)
    return parts


def _apply_fixed_table_widths(table: Table, widths_twips: list[int]) -> None:
    """固定列宽并限制表宽，避免 OnlyOffice / Word 按内容撑出页边。"""
    total = sum(widths_twips)
    table.autofit = False
    tbl = table._tbl
    tbl_pr = tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        tbl.insert(0, tbl_pr)
    for old in tbl_pr.findall(qn("w:tblW")):
        tbl_pr.remove(old)
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)
    for old in tbl_pr.findall(qn("w:tblLayout")):
        tbl_pr.remove(old)
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tbl_pr.append(layout)

    grid = tbl.find(qn("w:tblGrid"))
    if grid is None:
        grid = OxmlElement("w:tblGrid")
        tbl_pr.addnext(grid)
    for child in list(grid):
        grid.remove(child)
    for width in widths_twips:
        col = OxmlElement("w:gridCol")
        col.set(qn("w:w"), str(width))
        grid.append(col)

    for row in table.rows:
        for cell, width in zip(row.cells, widths_twips, strict=False):
            cell.width = Twips(width)


def _pin_cjk_fonts(doc: Document) -> None:
    """去掉主题西文字体映射，正文固定 SimSun/宋体，避免 OnlyOffice 用 Liberation 撑高分页。"""
    styles = doc.styles.element
    defaults = styles.find(qn("w:docDefaults"))
    if defaults is None:
        return
    rpr_default = defaults.find(qn("w:rPrDefault"))
    if rpr_default is None:
        return
    rpr = rpr_default.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        rpr_default.append(rpr)
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for attr in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
        key = qn(f"w:{attr}")
        if key in rfonts.attrib:
            del rfonts.attrib[key]
    rfonts.set(qn("w:ascii"), "SimSun")
    rfonts.set(qn("w:hAnsi"), "SimSun")
    rfonts.set(qn("w:eastAsia"), "SimSun")
    rfonts.set(qn("w:cs"), "SimSun")
    lang = rpr.find(qn("w:lang"))
    if lang is None:
        lang = OxmlElement("w:lang")
        rpr.append(lang)
    lang.set(qn("w:eastAsia"), "zh-CN")


_SIGNING_LABELS = {
    "投标人",
    "投标人名称",
    "供应商",
    "供应商名称",
    "联合体牵头人",
    "联合体成员",
    "法定代表人",
    "法定代表人或其委托代理人",
    "法定代表人或委托代理人",
    "委托代理人",
    "授权委托人",
    "承诺人",
    "承诺单位",
    "项目经理",
    "授权代表",
    "投标人或联合体牵头人",
    "牵头人名称",
    "联合体牵头人名称",
    "联合体成员名称",
    "成员名称",
    "联合体名称",
}


_INFORMATION_FIELDS = {
    "bidderNature",
    "bidderAddress",
    "companyEstablished",
    "companyBusinessTerm",
    "companyRegisteredCapital",
    "bidderCreditCode",
    "legalPersonName",
    "legalPersonGender",
    "legalPersonAge",
    "legalPersonTitle",
    "legalPersonIdNo",
    "bidderPhone",
    "bidderFax",
    "bidderPostcode",
    "bidderWebsite",
    "bidderEmail",
}


_INFORMATION_LABELS = {"联系人", "身份证号码", "身份证号"}


_NOTE_LEAD = re.compile(r"^\s*(?:附注|说明|备注|注|(?:本表后)?附)\s*[:：]")


def _paragraph_role(paragraph):
    """Semantic roles precede inherited alignment or a nearby signing keyword."""
    from api.services.tenders.form_blanks import _inline_label_field

    text = "".join(value for _, value in _inline_nodes(paragraph)).strip()
    if _NOTE_LEAD.match(text):
        return "note", None
    match = _SIGNOFF_FIELD.fullmatch(text)
    if match is None:
        bare = re.fullmatch(
            r"(?P<label>[^:：()（）\n]+)\s*(?P<value>[（(][^（）()]+[）)])\s*", text
        )
        if (
            bare
            and re.sub(r"\s+", "", bare["label"]) in _SIGNING_LABELS
            and _SIGNOFF_SEAL.search(bare["value"])
        ):
            match = _SIGNOFF_FIELD.fullmatch(bare["label"].strip() + "：" + bare["value"])
    prefix = re.match(r"^\s*(?P<label>[^:：\n]+)[:：]", text)
    label = (
        re.sub(r"\s+", "", match["label"] if match else prefix["label"]) if match or prefix else ""
    )
    role_label = re.sub(r"[（(][^（）()]*[）)]", "", label)
    role_label = re.sub(r"(?<=成员)[零〇一二三四五六七八九十百\d]+(?=名称)", "", role_label)
    value = match["value"].strip() if match else text
    field = _inline_label_field(label)
    if _SIGNOFF_DATE.fullmatch(value) and (not match or field == "bidDate"):
        return "date", match
    if match is not None and any(role_label.endswith(label) for label in _SIGNING_LABELS):
        return "signing", match
    if field in _INFORMATION_FIELDS or label in _INFORMATION_LABELS:
        return "information", match
    return "body", match


_SIGNOFF_DATE_TEXT = (
    r"\d{4}[ \t\u3000]*年[ \t\u3000]*\d{1,2}[ \t\u3000]*月[ \t\u3000]*\d{1,2}[ \t\u3000]*日"
)


_SIGNOFF_DATE = re.compile(rf"[ \t\u3000]*{_SIGNOFF_DATE_TEXT}[ \t\u3000]*")


_SIGNOFF_FIELD = re.compile(
    # A date followed by a copied note and prose with sentence punctuation
    # are not individual label/value rows.
    rf"(?![ \t\u3000]*{_SIGNOFF_DATE_TEXT})"
    r"(?P<label>[^：:。！？；;，,\n]+?)[ \t\u3000]*(?P<colon>[：:])(?P<value>[^。！？；\n]*)"
)


_SIGNOFF_SEAL = re.compile(r"签字|签名|签章|盖单位公章|盖单位章|盖章|印章|公章")


def _set_tbl_borders(table: Table) -> None:
    tbl_pr = table._tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        table._tbl.insert(0, tbl_pr)
    for old in tbl_pr.findall(qn("w:tblBorders")):
        tbl_pr.remove(old)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "000000")
        borders.append(el)
    tbl_pr.append(borders)


def _forbid_row_split(table: Table) -> None:
    """表行不拆页；整表优先落在一页（印鉴备案等格子表）。"""
    for row in table.rows:
        tr_pr = row._tr.get_or_add_trPr()
        for old in tr_pr.findall(qn("w:cantSplit")):
            tr_pr.remove(old)
        tr_pr.append(OxmlElement("w:cantSplit"))


def _insert_table_after(doc: Document, para: Paragraph, rows: int, cols: int) -> Table:
    table = doc.add_table(rows=rows, cols=cols)
    para._p.addnext(table._tbl)
    return table
