"""将正文、管道表和需求清单写入 Word，不决定组卷路径。"""

from __future__ import annotations

import logging
import re

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

from api.services.tenders.body_tables import insert_table, markdown_blocks
from api.services.tenders.chapter_render import _run
from api.services.tenders.outline import (
    compact_title,
    drop_ocr_junk_lines,
    split_mashed_zhi_line,
    unfold_form_sign_lines,
    unmash_invitation_text,
)
from api.services.tenders.schema import DocumentFormat
from api.services.tenders.word_fields import (
    _em_len,
    _set_word_wrap,
    _usable_width_twips,
)

logger = logging.getLogger("api.tenders.assemble")

_SONG = "宋体"


_DATE_YMD = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


_ATTACH_LINE = re.compile(r"^(附(?:件)?[（(]?[一二三四五六七八九十0-9]+[)）]?[：:]?)(.*)$")


_SECTION_HEAD = re.compile(r"^[(（][0-9一二三四五六七八九十]+[)）]")


_REQ_NAME = (
    r"(?:设备数采|系统拓展性|[A-Za-z]{2,12}系统|"
    r"[\u4e00-\u9fff]{2,10}(?:系统|数采|拓展性))"
)


_REQ_ROW = re.compile(rf"^({_REQ_NAME})[：:\s]+(.+)$")


_REQ_SPLIT = re.compile(rf"(?=(?:(?<=\s)|(?<=；)|(?<=;))(?:{_REQ_NAME})[：:\s]*[1１一])")


_REQ_GROUP = re.compile(r"^[一二三四五六七八九十]、.{2,40}[：:]$")


def _pipe_cells(line: str) -> list[str] | None:
    s = (line or "").strip()
    if "|" not in s:
        return None
    keep_lead = s.startswith("|")
    cells = [c.strip() for c in s.split("|")]
    if not keep_lead and cells and cells[0] == "":
        cells = cells[1:]
    if len(cells) < 2:
        return None
    if not any(cells):
        # 「 |  | 」是表里的空行
        if re.fullmatch(r"[\s|｜]+", s):
            return cells
        return None
    return cells


def _trim_trailing_empty(cells: list[str]) -> list[str]:
    out = list(cells)
    while len(out) > 2 and not (out[-1] or "").strip():
        out.pop()
    return out


def _unglue_header_cells(cells: list[str]) -> list[str]:
    marks = ("实现目标", "建设要求", "模块")
    out: list[str] = []
    for c in cells:
        hit = next((h for h in marks if c.startswith(h) and len(c) > len(h)), None)
        if hit:
            rest = c[len(hit) :].strip()
            out.append(hit)
            if rest:
                out.append(rest)
        else:
            out.append(c)
    return out


_NOTE_SITE = re.compile(r"^(备注)([\u4e00-\u9fff]{2,8})$")


_QUOTE_CAP_SEQ = re.compile(
    r"^((?:（[0-9一二三四五六七八九十]+）)?[\u4e00-\u9fffA-Za-z]{1,16}报价)(序号)$"
)


def _peel_note_site(cells: list[str]) -> tuple[list[str], list[str] | None]:
    if not cells:
        return cells, None
    m = _NOTE_SITE.match((cells[-1] or "").strip())
    if not m:
        return cells, None
    head = cells[:-1] + [m.group(1)]
    site = [m.group(2)] + [""] * (len(head) - 1)
    return head, site


def _peel_quote_caption(cells: list[str]) -> tuple[list[str], str]:
    if not cells:
        return cells, ""
    m = _QUOTE_CAP_SEQ.match((cells[0] or "").strip())
    if not m:
        return cells, ""
    return [m.group(2)] + list(cells[1:]), m.group(1)


def _pipe_header_row(cells: list[str]) -> bool:
    blob = compact_title("".join(cells))
    if not any(
        k in blob
        for k in (
            "模块",
            "建设要求",
            "实现目标",
            "序号",
            "项目内容",
            "金额",
            "数据采集",
            "品牌",
            "单价",
        )
    ):
        return False
    return all(len(compact_title(c)) <= 18 for c in cells if (c or "").strip())


def _cell_chunks(text: str) -> list[str]:
    s = (text or "").strip()
    if len(s) < 80:
        return [s] if s else [""]
    parts = re.split(
        r"(?<=[。；;])\s*(?=(?:\d+[．.、]|（[一二三四五六七八九十0-9]+）|[一二三四五六七八九十]、))",
        s,
    )
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) <= 1 and len(s) > 240:
        parts = [p.strip() for p in re.split(r"(?<=[。；;])", s) if p.strip()]
    return parts or [s]


def _req_item_lines(text: str) -> list[str]:
    s = (text or "").strip()
    if not s:
        return [""]
    parts = [p.strip() for p in re.split(r"(?<=[；;])\s*", s) if p.strip()]
    return parts or [s]


def _cell_text(
    cell,
    text: str,
    *,
    bold: bool = False,
    center: bool = False,
    valign: str = "center",
    items: bool = False,
    font: str = _SONG,
    wrap: bool = True,
) -> None:
    cell.text = ""
    chunks = _req_item_lines(text) if items else _cell_chunks(text)
    for i, chunk in enumerate(chunks):
        para = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
        para.paragraph_format.space_before = Pt(0)
        para.paragraph_format.space_after = Pt(0)
        para.paragraph_format.line_spacing = 1.0
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT
        _run(para, chunk, size=10.5, bold=bold, font=font or _SONG)
        _set_word_wrap(para, enabled=wrap)
    if valign == "top":
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
    elif valign == "bottom":
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
    else:
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER


_STRETCH_HEAD = (
    "建设要求",
    "实现目标",
    "项目内容",
    "规格型号",
    "规格",
    "偏离内容",
    "响应内容",
    "条款内容",
    "概况",
)


def _should_wrap_cell(text: str, *, header: bool) -> bool:
    # 长文必须换行，否则会撑破页宽
    em = _em_len((text or "").replace("\n", "").replace("\r", ""))
    return em > (10 if header else 8)


def _copied_col_ratios(kind: str, cols: int, table) -> tuple[int, ...]:
    _ = kind
    heads = [(c.text or "").strip() for c in table.rows[0].cells] if table.rows else []
    need: list[float] = []
    stretch: list[bool] = []
    for c in range(cols):
        head = heads[c] if c < len(heads) else ""
        h_em = _em_len(compact_title(head))
        body_max = 0.0
        for row in list(table.rows)[1:]:
            if c < len(row.cells):
                # 只取「单行观感」上限，避免超长正文把比例撑飞
                body_max = max(body_max, min(48.0, _em_len((row.cells[c].text or "").strip())))
        floor = max(2.2, h_em + 2.0)
        if 0 < body_max <= 10:
            floor = max(floor, body_max + 1.6)
        named = any(k in compact_title(head) for k in _STRETCH_HEAD)
        stretch.append(body_max > 12 or named or (kind in {"mom", "focus"} and c == cols - 1))
        need.append(floor)
    extra = max(cols * 2.5, 10.0)
    idxs = [i for i, on in enumerate(stretch) if on]
    if idxs:
        add = extra / len(idxs)
        for i in idxs:
            need[i] += add
    else:
        add = extra / cols
        for i in range(cols):
            need[i] += add
    return tuple(max(1, int(round(x * 10))) for x in need)


def _col_header_min_twips(text: str) -> int:
    em = max(_em_len(compact_title(text or "")), 1.6)
    return int(round(em * 220)) + 160


def _lift_header_min_widths(table, widths: list[int], total: int) -> list[int]:
    from api.services.tenders.word_fields import _distribute_twips

    if not table.rows or not widths:
        return widths
    heads = table.rows[0].cells
    mins = [
        _col_header_min_twips(heads[i].text if i < len(heads) else "") for i in range(len(widths))
    ]
    if sum(mins) > total:
        return _distribute_twips(total, tuple(max(1, m) for m in mins))
    out = list(widths)
    gap = 0
    for i, m in enumerate(mins):
        if out[i] < m:
            gap += m - out[i]
            out[i] = m
    if gap <= 0:
        return out
    slack = [(i, out[i] - mins[i]) for i in range(len(out)) if out[i] > mins[i]]
    slack.sort(key=lambda x: -x[1])
    for i, extra in slack:
        take = min(extra, gap)
        out[i] -= take
        gap -= take
        if gap <= 0:
            break
    drift = total - sum(out)
    if drift:
        out[-1] += drift
    return out


def _tight_tbl_margins(table) -> None:
    tbl = table._tbl
    tbl_pr = tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        tbl.insert(0, tbl_pr)
    for old in tbl_pr.findall(qn("w:tblCellMar")):
        tbl_pr.remove(old)
    mar = OxmlElement("w:tblCellMar")
    for edge, val in (("top", "40"), ("left", "80"), ("bottom", "40"), ("right", "80")):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:w"), val)
        el.set(qn("w:type"), "dxa")
        mar.append(el)
    tbl_pr.append(mar)


def _cell_set_nowrap(cell, on: bool) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    for old in tc_pr.findall(qn("w:noWrap")):
        tc_pr.remove(old)
    if on:
        el = OxmlElement("w:noWrap")
        tc_pr.append(el)


def _lock_copied_cell_wrap(table, kind: str = "") -> None:
    header_row = 0
    if table.rows:
        texts = [(c.text or "").strip() for c in table.rows[0].cells]
        if any(_em_len(t) > 14 for t in texts if t):
            header_row = -1
    for r_i, row in enumerate(table.rows):
        is_head = r_i == header_row
        for cell in row.cells:
            wrap = _should_wrap_cell(cell.text or "", header=is_head)
            _cell_set_nowrap(cell, not wrap)
            for p in cell.paragraphs:
                _set_word_wrap(p, enabled=wrap)


def _table_needs_row_split(table, kind: str = "") -> bool:
    """长文需求表必须允许跨页拆行，否则整格撑破页边；印鉴等短表仍整表一页。"""
    if kind in {"mom", "focus", "text", "quote", "quote_matrix"}:
        return True
    for row in table.rows:
        for cell in row.cells:
            if _em_len((cell.text or "").replace("\n", "")) > 36:
                return True
    return False


def _apply_table_page_policy(table, kind: str = "") -> None:
    from api.services.tenders.word_fields import _forbid_row_split

    if _table_needs_row_split(table, kind):
        _allow_row_split(table)
    else:
        _forbid_row_split(table)


def _fit_copied_table(doc: Document, table, *, kind: str = "") -> None:
    from api.services.tenders.word_fields import _apply_fixed_table_widths, _distribute_twips

    cols = len(table.columns) if table.columns else 1
    total = _usable_width_twips(doc)
    ratios = _copied_col_ratios(kind, cols, table)
    if len(ratios) < cols:
        ratios = ratios + (1,) * (cols - len(ratios))
    widths = _lift_header_min_widths(table, _distribute_twips(total, ratios[:cols]), total)
    # 再保险：总宽不得超过版心
    if sum(widths) > total:
        widths = _distribute_twips(total, tuple(max(1, w) for w in widths))
    _apply_fixed_table_widths(table, widths)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _tight_tbl_margins(table)
    _lock_copied_cell_wrap(table, kind)
    _apply_table_page_policy(table, kind)


def _pipe_kind(rows: list[list[str]]) -> str:
    if not rows:
        return "text"
    blob = compact_title("".join(rows[0]))
    if "模块" in blob and "建设要求" in blob:
        return "focus"
    if (
        "合计" in blob
        and sum(bool(re.search(r"数量|单价|金额|费用|报价", cell)) for cell in rows[0]) >= 2
    ):
        return "quote_matrix"
    if "序号" in blob and any(k in blob for k in ("项目内容", "金额", "单价", "品牌")):
        return "quote"
    plats = [(r[0] if r else "").strip() for r in rows]
    if len(plats) >= 2 and len({v for v in plats if v}) == 1 and len(plats[0]) <= 12:
        return "mom"
    return "text"


def _merge_platform_col(table) -> None:
    if len(table.columns) < 3 or len(table.rows) < 2:
        return
    vals = [(row.cells[0].text or "").strip() for row in table.rows]
    plats = [v for v in vals if v]
    if len(set(plats)) != 1:
        return
    plat = plats[0]
    if len(plat) > 8:
        return
    table.cell(0, 0).merge(table.cell(len(table.rows) - 1, 0))
    _cell_text(table.rows[0].cells[0], plat, center=True)


def _is_table_stop(line: str) -> bool:
    s = (line or "").strip()
    if not s:
        return True
    if _is_invite_attach_label(s):
        return True
    if _REQ_GROUP.match(s):
        return True
    n = compact_title(s)
    if n.startswith(("项目总报价", "注：", "注:")):
        return True
    if re.match(r"^（[0-9一二三四五六七八九十]+）", s) and any(
        k in n for k in ("报价", "明细", "硬件", "数采", "设备管理")
    ):
        return True
    if re.match(r"^[一二三四五六七八九十]、", s) and any(
        k in n
        for k in (
            "重点需求",
            "明细",
            "报价",
            "清单",
            "响应方案",
            "偏差",
            "偏离",
            "承诺",
            "授权",
            "身份",
            "响应书",
        )
    ):
        return True
    # 表后落款/日期，勿拼进末格
    if "|" not in s and (
        re.match(r"^日期[：:]", s)
        or (
            any(k in n for k in ("盖章", "签字"))
            and any(k in n for k in ("供应商", "投标人", "法定代表人", "授权代表", "委托代理人"))
        )
        or bool(_DATE_YMD.fullmatch(n))
    ):
        return True
    return False


def _split_unit_caption(line: str) -> tuple[str, str] | None:
    raw = (line or "").strip()
    m = re.search(r"(单位[：:]\s*\S+)\s*$", raw)
    if not m:
        return None
    head = raw[: m.start()].strip()
    n = compact_title(head)
    if not any(k in n for k in ("明细", "报价", "清单", "费用", "表")):
        return None
    return head, m.group(1).strip()


def _write_unit_caption(doc: Document, title: str, unit: str, fmt: DocumentFormat) -> None:
    para = doc.add_paragraph()
    pf = para.paragraph_format
    pf.space_before = Pt(8)
    pf.space_after = Pt(2)
    pf.line_spacing = 1.0
    _set_word_wrap(para, enabled=False)
    p_pr = para._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:tabs")):
        p_pr.remove(old)
    tabs = OxmlElement("w:tabs")
    tab = OxmlElement("w:tab")
    tab.set(qn("w:val"), "right")
    tab.set(qn("w:pos"), str(_usable_width_twips(doc)))
    tabs.append(tab)
    p_pr.append(tabs)
    font = fmt.fontName or _SONG
    _run(para, title, size=10.5, font=font)
    para.add_run("\t")
    _run(para, unit, size=10.5, font=font)


def _span_mark(val: str) -> bool:
    return (val or "") in {">>", "^^"}


def _apply_span_marks(table, grid: list[list[str]]) -> None:
    if not any(_span_mark(c) for row in grid for c in row):
        return
    nrows = len(grid)
    ncols = max((len(r) for r in grid), default=0)
    for r, row in enumerate(grid):
        for c, val in enumerate(row):
            if not _span_mark(val):
                continue
            if r < len(table.rows) and c < len(table.rows[r].cells):
                _cell_text(table.rows[r].cells[c], "")
    for r in range(nrows):
        row = grid[r]
        for c in range(min(ncols, len(row))):
            if _span_mark(row[c]):
                continue
            c2 = c
            while c2 + 1 < len(row) and row[c2 + 1] == ">>":
                c2 += 1
            r2 = r
            while r2 + 1 < nrows:
                below = grid[r2 + 1]
                if c >= len(below) or below[c] != "^^":
                    break
                if any(
                    (below[k] if k < len(below) else "") not in {">>", "^^"}
                    for k in range(c, c2 + 1)
                ):
                    break
                r2 += 1
            if r2 != r or c2 != c:
                table.cell(r, c).merge(table.cell(r2, c2))


def _try_write_pipe_table(
    doc: Document, lines: list[str], i: int, fmt: DocumentFormat | None = None, title: str = ""
) -> int | None:
    end = i
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    if end > i + 1:
        block = next(markdown_blocks("\n".join(lines[i:end])), None)
        if isinstance(block, dict):
            cursor = doc.element.body[-1].getprevious()
            insert_table(doc, cursor, block, Pt((fmt or DocumentFormat()).bodySizePt))
            return end
    first = _pipe_cells(lines[i] if i < len(lines) else "")
    if not first:
        return None
    first = _unglue_header_cells(first)
    first, caption = _peel_quote_caption(first)
    first = _trim_trailing_empty(first)
    first, site_row = _peel_note_site(first)
    if (
        len(first) >= 6
        and compact_title(first[0]) == "模块"
        and compact_title(first[1]) == "建设要求"
    ):
        rows = [first[:3], first[3:6]]
        ncols = 3
    else:
        rows = [first]
        if site_row:
            rows.append(site_row)
        ncols = len(first)
    j = i + 1
    while j < len(lines):
        if _is_table_stop(lines[j]):
            break
        nxt = _pipe_cells(lines[j])
        if nxt:
            nxt, nxt_cap = _peel_quote_caption(nxt)
            if nxt_cap and len(rows) >= 2:
                break
            if _pipe_header_row(nxt) and len(rows) >= 2 and not any(_span_mark(c) for c in nxt):
                break
            if len(nxt) > ncols:
                extra = nxt[ncols:]
                if any((c or "").strip() for c in extra):
                    break
                nxt = nxt[:ncols]
            if len(nxt) < ncols:
                nxt = nxt + [""] * (ncols - len(nxt))
            rows.append(nxt[:ncols])
            j += 1
            continue
        if rows and (rows[-1][-1] or "").strip() and not _is_table_stop(lines[j]):
            rows[-1][-1] = ((rows[-1][-1] or "") + lines[j]).strip()
            j += 1
            continue
        break
    if len(rows) < 2 and len(rows[0]) < 3:
        return None
    if caption:
        para = doc.add_paragraph()
        para.paragraph_format.space_before = Pt(8)
        para.paragraph_format.space_after = Pt(2)
        para.paragraph_format.line_spacing = 1.0
        _set_word_wrap(para, enabled=False)
        _run(para, caption, size=10.5, bold=False, font=(fmt.fontName if fmt else _SONG))
    kind = _pipe_kind(rows)
    ncols = max(3 if kind in {"focus", "mom"} else 1, len(rows[0]))
    padded = [(r + [""] * (ncols - len(r)))[:ncols] for r in rows]
    font = (fmt.fontName if fmt else _SONG) or _SONG
    marked = any(_span_mark(c) for row in padded for c in row)
    if _pipe_header_row(padded[0]) and not marked:
        table = _write_simple_table(doc, padded[0], padded[1:], font=font, title=title)
    else:
        table = doc.add_table(rows=len(padded), cols=ncols)
        table.style = "Table Grid"
        for r_i, row in enumerate(padded):
            for c_i, val in enumerate(row):
                _cell_text(
                    table.rows[r_i].cells[c_i],
                    "" if _span_mark(val) else val,
                    center=(kind in {"mom", "focus"} and c_i <= 1),
                    items=(kind in {"mom", "focus"} and c_i == 1),
                    font=font,
                    wrap=_should_wrap_cell(val, header=False),
                    valign="top" if _em_len(val) > 40 else "center",
                )
        if marked:
            _apply_span_marks(table, padded)
        else:
            _merge_platform_col(table)
            _fill_blank_table(table, title)
    _fit_copied_table(doc, table, kind=kind)
    return j


def _allow_row_split(table) -> None:
    for row in table.rows:
        tr = row._tr
        tr_pr = tr.get_or_add_trPr()
        for old in tr_pr.findall(qn("w:cantSplit")):
            tr_pr.remove(old)


def _write_body(doc: Document, text: str, fmt: DocumentFormat) -> None:
    from api.services.tenders.style_roles import (
        build_style_profile,
        classify_paragraph,
        most_common_body_style,
        normalize_body_paragraph,
    )

    start = len(doc.paragraphs)
    profile = build_style_profile(doc)
    body_style = most_common_body_style(doc)
    lines = _paragraphs_from_body(text)
    i = 0
    while i < len(lines):
        if _is_invite_attach_label(lines[i]):
            i += 1
            continue
        nxt = _try_write_pipe_table(doc, lines, i, fmt=fmt)
        if nxt is not None:
            i = nxt
            continue
        nxt = _try_write_req_table(doc, lines, i)
        if nxt is not None:
            i = nxt
            continue
        cells = _header_cells(lines[i])
        if cells:
            rows, i = _collect_table_rows(lines, i + 1, len(cells))
            _write_simple_table(doc, cells, rows, font=fmt.fontName)
            continue
        cap = _split_unit_caption(lines[i])
        if cap:
            _write_unit_caption(doc, cap[0], cap[1], fmt)
            i += 1
            continue
        para = doc.add_paragraph()
        if body_style:
            para.style = body_style
        pf = para.paragraph_format
        pf.space_before = Pt(0)
        pf.space_after = Pt(6)
        pf.line_spacing = 1.15
        _run(para, lines[i], size=fmt.bodySizePt, font=fmt.fontName)
        i += 1
    for para in list(doc.paragraphs)[start:]:
        if classify_paragraph(para, profile).role != "body":
            continue
        if not normalize_body_paragraph(para, profile, body_style):
            logger.warning("正文样式未取得正文大小，保留原字号：%s", para.text[:40])


def _is_invite_attach_label(line: str) -> bool:
    raw = (line or "").strip()
    m = _ATTACH_LINE.match(raw)
    if not m:
        return False
    label = compact_title(m.group(1) or "")
    rest = compact_title(m.group(2) or "")
    if re.match(r"^附[一二三四五六七八九十0-9]", label) and "附件" not in label:
        return True
    return rest.endswith("模板") or rest.endswith("稿")


def _looks_req_desc(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return bool(re.match(r"^[1１一][.．、]", s) or re.search(r"[1１][.．、].+[2２][.．、]", s))


def _req_rows_from_line(line: str) -> list[tuple[str, str]]:
    s = (line or "").strip()
    if not s:
        return []
    bits = [p.strip() for p in _REQ_SPLIT.split(s) if p.strip()]
    out: list[tuple[str, str]] = []
    for bit in bits or [s]:
        m = _REQ_ROW.match(bit)
        if not m:
            continue
        desc = m.group(2).strip()
        if not _looks_req_desc(desc):
            continue
        out.append((m.group(1), desc))
    return out


def _platform_cell(group: str) -> str:
    g = re.sub(r"^[一二三四五六七八九十]、", "", (group or "").strip()).rstrip("：:")
    m = re.match(r"^([A-Za-z]{2,12})", g)
    return m.group(1) if m else (g[:12] if g else "")


def _try_write_req_table(doc: Document, lines: list[str], i: int) -> int | None:
    if i >= len(lines):
        return None
    group = ""
    cur = i
    if _REQ_GROUP.match((lines[cur] or "").strip()):
        group = lines[cur].strip()
        cur += 1
    rows: list[tuple[str, str]] = []
    while cur < len(lines):
        got = _req_rows_from_line(lines[cur])
        if not got:
            break
        rows.extend(got)
        cur += 1
    if len(rows) < 2:
        return None
    plat = _platform_cell(group)
    _write_req_table(doc, plat, rows)
    return cur


def _write_req_table(doc: Document, platform: str, rows: list[tuple[str, str]]) -> None:
    cols = 3 if platform else 2
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Table Grid"
    for r_i, (mod, desc) in enumerate(rows):
        if cols == 3:
            _cell_text(table.rows[r_i].cells[0], platform if r_i == 0 else "", center=True)
            _cell_text(table.rows[r_i].cells[1], mod, center=True)
            _cell_text(table.rows[r_i].cells[2], desc, items=True)
        else:
            _cell_text(table.rows[r_i].cells[0], mod, center=True)
            _cell_text(table.rows[r_i].cells[1], desc, items=True)
    if cols == 3 and len(rows) > 1:
        table.cell(0, 0).merge(table.cell(len(rows) - 1, 0))
        _cell_text(table.rows[0].cells[0], platform, center=True)
    _fit_copied_table(doc, table, kind="mom" if platform else "text")


def _header_cells(line: str) -> list[str] | None:
    from api.services.tenders.tables import split_quote_header_line

    return split_quote_header_line(line)


def _is_data_row(line: str) -> bool:
    s = (line or "").strip()
    if not s or _header_cells(s):
        return False
    n = compact_title(s)
    if _ATTACH_LINE.match(s) or _SECTION_HEAD.match(s):
        return False
    if re.match(r"^\d+", s) or n.startswith("合计"):
        return True
    return len(re.split(r"[\t]| {2,}", s)) >= 2


def _split_row(line: str, ncols: int) -> list[str]:
    raw = (line or "").strip()
    ncols = max(ncols, 1)
    if raw.count("|") >= 1:
        parts = [p.strip() for p in raw.strip("|").split("|")]
        while len(parts) < ncols:
            parts.append("")
        return parts[:ncols]
    m = re.match(r"^(\d+)\s*[,.．、]?\s*(.*)$", raw)
    if m:
        rest = (m.group(2) or "").strip()
        extra = [p.strip() for p in re.split(r"[\t]| {2,}", rest) if p.strip()] if rest else []
        parts = [m.group(1), *(extra or ([rest] if rest else []))]
        while len(parts) < ncols:
            parts.append("")
        return parts[:ncols]
    parts = [p.strip() for p in re.split(r"[\t]| {2,}", raw) if p.strip()]
    if not parts:
        parts = [raw]
    while len(parts) < ncols:
        parts.append("")
    return parts[:ncols]


def _collect_table_rows(lines: list[str], start: int, ncols: int) -> tuple[list[list[str]], int]:
    rows: list[list[str]] = []
    i = start
    while i < len(lines):
        s = (lines[i] or "").strip()
        if not _is_data_row(s):
            break
        rows.append(_split_row(s, ncols))
        i += 1
    return rows, i


_APPENDIX_FEE_MARK = (
    "\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39",
    "\u6682\u5217\u91d1\u989d",
    "暂估价",
    "投标保证金",
    "保证金",
)


_APPENDIX_UNDER_MARK = ("项目经理", "注册证号", "证书编号", "履约担保", "缺陷责任期")


def _fill_blank_table(table, title: str = "") -> None:
    n = compact_title(title)
    if "附录" not in n:
        return
    for ri, row in enumerate(table.rows):
        if ri == 0:
            continue
        label = compact_title(row.cells[0].text) if row.cells else ""
        if any(k in label for k in _APPENDIX_FEE_MARK):
            continue
        fill = "/"
        if any(k in label for k in _APPENDIX_UNDER_MARK):
            fill = "________"
        elif "专业等级" in label or "注册专业" in label:
            fill = "无"
        for cell in row.cells:
            if (cell.text or "").strip():
                continue
            cell.text = ""
            para = cell.paragraphs[0]
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = para.add_run(fill)
            run.font.size = Pt(10.5)
            run.font.name = _SONG


def _write_simple_table(
    doc: Document, headers: list[str], rows: list[list[str]], font: str = _SONG, title: str = ""
):
    cols = max(len(headers), 1)
    data = rows or [[""] * cols]
    blob = compact_title("".join(headers))
    kind = "text"
    if "建设要求" in blob or ("模块" in blob and "实现目标" in blob):
        kind = "focus"
    elif (
        "合计" in blob
        and sum(bool(re.search(r"数量|单价|金额|费用|报价", cell)) for cell in headers) >= 2
    ):
        kind = "quote_matrix"
    elif "序号" in blob and any(k in blob for k in ("项目内容", "金额", "单价", "品牌")):
        kind = "quote"
    face = font or _SONG
    table = doc.add_table(rows=1 + len(data), cols=cols)
    table.style = "Table Grid"
    for i, h in enumerate(headers[:cols]):
        _cell_text(
            table.rows[0].cells[i],
            h,
            bold=True,
            center=True,
            font=face,
            wrap=_should_wrap_cell(h, header=True),
        )
    for r_i, row in enumerate(data):
        for c_i in range(cols):
            val = row[c_i] if c_i < len(row) else ""
            center = False
            if kind == "focus":
                center = c_i <= 1
            elif kind == "quote_matrix":
                center = True
            elif kind == "quote":
                center = c_i == 0
            _cell_text(
                table.rows[r_i + 1].cells[c_i],
                val,
                center=center,
                items=(kind == "focus" and c_i == 1),
                font=face,
                wrap=_should_wrap_cell(val, header=False),
                valign="top" if _em_len(val) > 40 else "center",
            )
    _fill_blank_table(table, title)
    _fit_copied_table(doc, table, kind=kind)
    return table


def _paragraphs_from_body(text: str) -> list[str]:
    raw = unmash_invitation_text(text or "")
    lines = [ln.strip() for ln in raw.split("\n")]
    lines = [ln for ln in lines if ln]
    # 原文已有换行就保持段落；只有 OCR 粘成一整段时才按句号拆开
    if len(lines) <= 1 and len(raw) > 240 and "|" not in raw:
        lines = [p.strip() for p in re.split(r"(?<=[。；;])", raw) if p.strip()]
    spread: list[str] = []
    for ln in lines:
        if "|" in ln:
            spread.append(ln)
            continue
        spread.extend(split_mashed_zhi_line(ln))
    merged = _coalesce_broken_form_lines(drop_ocr_junk_lines(spread))
    out: list[str] = []
    for ln in merged:
        parts = unfold_form_sign_lines(ln).splitlines()
        out.extend(p.strip() for p in parts if p.strip())
    return out or merged


_UNDER_ONLY = re.compile(r"^[-—–_＿\s]{2,}$")


_YMD_BIT = re.compile(r"^[年月日]([：:].*)?$")


_FRAG_HEAD = re.compile(r"[时日名址性]$")


_FRAG_TAIL = re.compile(r"^[间期称址质][：:]?")


def _coalesce_broken_form_lines(lines: list[str]) -> list[str]:
    """把 OCR/PDF 拆开的「成立时」「间：」「年」「月」「日」拼回一行。"""
    out: list[str] = []
    for ln in lines:
        s = (ln or "").strip()
        if not s or _UNDER_ONLY.match(s):
            continue
        s = re.sub(r"(日)(经营期限)", r"\1\n\2", s)
        chunks = [p.strip() for p in s.split("\n") if p.strip()]
        for chunk in chunks:
            if out and (
                _YMD_BIT.match(chunk) or (_FRAG_HEAD.search(out[-1]) and _FRAG_TAIL.match(chunk))
            ):
                out[-1] += chunk
                continue
            if (
                out
                and len(chunk) <= 3
                and chunk.endswith(("：", ":"))
                and compact_title(chunk) not in {"致：", "致:"}
                and not out[-1].endswith(("：", ":", "。", "；"))
            ):
                out[-1] += chunk
                continue
            out.append(chunk)
    return out
