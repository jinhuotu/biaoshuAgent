"""报价、偏离表、业绩、技术图纸及承诺内容的写入。"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.table import _Cell
from docx.text.paragraph import Paragraph

from api.services.tenders.placeholders import (
    TECH_DRAWING_KEY,
    TECH_DRAWING_SLOT,
    _set_row_height,
    draw_placeholder_box,
)
from api.services.tenders.quote import (
    QuoteSheet,
    apply_traffic_note,
    money_text,
    qty_text,
    resolve_quote_sheet,
    scale_quote,
)
from api.services.tenders.schema import BidBrief, DeviationLine, PerformanceLine
from api.services.tenders.tables import (
    CHARGER_QUOTE_HEADERS,
    classify_quote_headers,
    name_amount_indexes,
    quote_role,
    width_ratios,
)
from api.services.tenders.word_bookmarks import _clear_runs
from api.services.tenders.word_fields import (
    _apply_fixed_table_widths,
    _distribute_twips,
    _insert_table_after,
    _set_tbl_borders,
    _style_fill_run,
    _usable_width_twips,
    _write_cell,
)

logger = logging.getLogger("api.tenders")


def _insert_paragraph_after(para: Paragraph) -> Paragraph:
    new_p = OxmlElement("w:p")
    para._element.addnext(new_p)
    return Paragraph(new_p, para._parent)


def _tech_drawing_files(catalog_media: dict | None) -> list[Path]:
    if isinstance(catalog_media, dict):
        return list(catalog_media.get(TECH_DRAWING_KEY) or [])
    return []


def _insert_picture_after(para: Paragraph, source, *, width_cm: float = 15.5) -> Paragraph:
    pic = _insert_paragraph_after(para)
    pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pic.paragraph_format.space_before = Pt(4)
    pic.paragraph_format.space_after = Pt(4)
    pic.add_run().add_picture(source, width=Cm(width_cm))
    return pic


_DRAWING_MAX_FILES = 12


_DRAWING_PDF_PAGES = 4


def _insert_drawings_after(
    cursor: Paragraph, files: list[Path], *, max_pages: int = _DRAWING_PDF_PAGES
) -> tuple[Paragraph, int]:
    """按排版尺寸准备高清图纸并嵌入。"""

    from api.services.tender_shared.image_quality import image_png
    from api.services.tenders.placeholders import _render_pdf_page_jpeg

    inserted = 0
    for path in files[:_DRAWING_MAX_FILES]:
        suf = path.suffix.lower()
        try:
            if suf in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"} and path.is_file():
                from PIL import Image

                pic = _insert_paragraph_after(cursor)
                pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
                pic.paragraph_format.space_before = Pt(4)
                pic.paragraph_format.space_after = Pt(4)
                with Image.open(path) as raw:
                    buf = image_png(raw, width_cm=15.5, height_cm=15.5 * raw.height / raw.width)
                    pic.add_run().add_picture(buf, width=Cm(15.5))
                cursor = pic
                inserted += 1
                continue
            if suf != ".pdf" or not path.is_file():
                continue
            try:
                import pypdfium2 as pdfium
            except ImportError:
                logger.warning("pypdfium2 missing, skip drawing pdf %s", path.name)
                continue
            pdf = pdfium.PdfDocument(str(path))
            count = min(len(pdf), max_pages)
            for i in range(count):
                page = pdf[i]
                buf = _render_pdf_page_jpeg(page)
                cursor = _insert_picture_after(cursor, buf)
                inserted += 1
        except Exception:
            logger.exception("insert tech drawing failed: %s", path)
    return cursor, inserted


def _embed_tech_drawings(doc: Document, after: Paragraph, catalog_media: dict | None) -> list[str]:
    files = [p for p in _tech_drawing_files(catalog_media) if p.is_file()]
    n = 0
    if files:
        _, n = _insert_drawings_after(after, files)
    if n > 0:
        notes = [f"已将 {n} 张实施方案图纸写入技术标"]
        skipped = max(0, len(files) - _DRAWING_MAX_FILES)
        if skipped:
            notes.append(f"另有 {skipped} 个图纸文件未写入，装订时可另附")
        return notes
    draw_placeholder_box(doc, TECH_DRAWING_SLOT, after=after)
    if files:
        return ["实施方案图纸未能写入 Word，已用虚线框占位"]
    return ["技术标实施方案尚未上传图纸，已用虚线框占位"]


def _keep_one_para(cell: _Cell) -> None:
    tc = cell._tc
    paras = [child for child in list(tc) if child.tag == qn("w:p")]
    for extra in paras[1:]:
        tc.remove(extra)


def _deviation_rows(brief: BidBrief) -> list[tuple[str, str, str, str]]:
    lines = list(brief.deviationLines or [])
    if not lines:
        lines = [
            DeviationLine(
                seq="1",
                requirement="【待响应】尚未抽出技术条款",
                response="【待响应】",
                deviation="\u5f85\u786e\u8ba4",
            ),
        ]
    rows: list[tuple[str, str, str, str]] = []
    for i, line in enumerate(lines, start=1):
        req = (line.requirement or "").strip()
        if not req:
            continue
        rows.append(
            (
                str(i),
                req,
                (line.response or "【待响应】").strip() or "【待响应】",
                (line.deviation or "\u5f85\u786e\u8ba4").strip() or "\u5f85\u786e\u8ba4",
            )
        )
    return rows or [("1", "【待响应】尚未抽出技术条款", "【待响应】", "\u5f85\u786e\u8ba4")]


def _technical_dev_rows(brief: BidBrief) -> list[tuple[str, str, str, str, str]]:
    """Build technical deviations from parameter excerpts, independently of business rows."""
    pattern = re.compile(
        r"(?P<name>[\u4e00-\u9fff]{2,12}[：:]?)?\s*"
        r"(?P<val>[≤≥<>＝=±]?\s*[\d.]+(?:\s*[~～-]\s*[\d.]+)?\s*"
        r"(?:mm|kV|V|A|Ω|℃|kg|m|%|次|年|min|h)?)"
    )
    rows: list[tuple[str, str, str, str, str]] = []
    for item in brief.outlineItems or []:
        if item.kind not in {"tech_dev", "tech_chapter", "tech_plan"}:
            continue
        source = (item.inviteExcerpt or item.body or "").strip()
        for match in pattern.finditer(source):
            value = match.group("val").strip()
            if not value or not re.search(r"[≤≥±]", value):
                continue
            name = (match.group("name") or "参数项").rstrip("：:").strip()
            clause = f"{item.title}"
            rows.append(
                (
                    str(len(rows) + 1),
                    clause,
                    f"{name}：{value}",
                    f"完全响应，满足{name}{value}",
                    "无偏差",
                )
            )
    if rows:
        return rows
    return [("1", "", "其他：—", "", "")]


def _commercial_dev_rows(brief: BidBrief) -> list[tuple[str, ...]]:
    """商务偏离只写交货/质保/付款等条款，不用报价单技术参数顶。"""
    if getattr(brief, "bizDeviationLines", None):
        rows = []
        for index, line in enumerate(brief.bizDeviationLines, 1):
            requirement = (line.requirement or "").strip()
            if not requirement:
                continue
            clause = (
                requirement if re.search(r"\b\d+[.．]\d+", requirement) else f"商务条款-{index}"
            )
            response = (line.response or "").strip()
            rows.append(
                (
                    str(len(rows) + 1),
                    clause,
                    response,
                    (line.deviation or "\u5f85\u786e\u8ba4").strip(),
                    (line.explanation or "").strip(),
                )
            )
        if rows:
            return rows
    rows: list[tuple[str, str, str, str]] = []

    def add(title: str, req: str, resp: str) -> None:
        req = (req or "").strip()
        if not req:
            return
        rows.append((str(len(rows) + 1), f"{title}：{req}", (resp or req).strip(), "无偏差"))

    if brief.deliveryDays:
        add(
            "交货期",
            f"{brief.deliveryDays}天内交货",
            f"响应：中标通知后{brief.deliveryDays}天内交货",
        )
    if brief.warrantyYears:
        add("质保期", f"{brief.warrantyYears}年", f"响应：质保期{brief.warrantyYears}年")
    if brief.bidValidityDays:
        add(
            "投标有效期",
            f"{brief.bidValidityDays}日历天",
            f"响应：投标有效期{brief.bidValidityDays}日历天",
        )
    quality = (brief.quality or "").strip()
    if quality:
        add("质量要求", quality, f"响应：{quality}")
    pay = []
    if brief.prepaidPct:
        pay.append(f"预付款{brief.prepaidPct}%")
    if brief.arrivalPct:
        pay.append(f"到货款{brief.arrivalPct}%")
    if brief.settlementPct:
        pay.append(f"验收款{brief.settlementPct}%")
    if brief.warrantyPct:
        pay.append(f"质保金{brief.warrantyPct}%")
    if pay:
        add("付款条件", "、".join(pay), "响应：" + "、".join(pay))
    return rows or [("1", "按招标文件商务条款执行", "完全响应招标文件商务条款，无偏差", "无偏差")]


def infer_factory_role(brief: BidBrief) -> str:
    role = (brief.factoryRole or "").strip()
    if role:
        return role
    return "投标产品生产厂商"


def _factory_addressee(brief: BidBrief) -> str:
    """致送对象：优先招标人，空则用项目名称（投标项目名称）。"""
    return (brief.tenderer or "").strip() or (brief.projectName or "").strip()


def _add_factory_run(para: Paragraph, text: str, *, underline: bool) -> None:
    if not text:
        return
    run = para.add_run(text)
    _style_fill_run(run, para, underline=underline)


def _write_factory_commitment(para: Paragraph, brief: BidBrief) -> Paragraph:
    """原厂承诺：致送单位单独一行，正文缩进，仅填空处下划线。返回正文段，便于后续落款。"""
    addressee = _factory_addressee(brief) or "　　　　"
    project = (brief.projectName or "").strip()
    _clear_runs(para)
    para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf = para.paragraph_format
    pf.first_line_indent = Cm(0)
    pf.space_before = Pt(12)
    pf.space_after = Pt(8)
    pf.line_spacing = 1.5
    _add_factory_run(para, addressee, underline=True)
    _add_factory_run(para, "：", underline=False)

    body = _insert_paragraph_after(para)
    body.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    bf = body.paragraph_format
    bf.first_line_indent = Cm(0.74)
    bf.line_spacing = 1.5
    bf.space_before = Pt(6)
    bf.space_after = Pt(12)
    _add_factory_run(body, "我单位 ", underline=False)
    _add_factory_run(body, brief.bidderName, underline=True)
    _add_factory_run(body, " 作为", underline=False)
    _add_factory_run(body, infer_factory_role(brief), underline=True)
    _add_factory_run(
        body,
        "，承诺具备加工生产条件，在人员、设备、资金等方面具备相应的供货能力，对",
        underline=False,
    )
    if project:
        _add_factory_run(body, f"「{project}」", underline=True)
    else:
        _add_factory_run(body, "本次", underline=False)
    _add_factory_run(
        body, "投标产品的质量、供货期、质保期及售后服务承担原厂责任。本项目供货期 ", underline=False
    )
    _add_factory_run(body, str(brief.deliveryDays) if brief.deliveryDays else "", underline=True)
    _add_factory_run(body, " 日历天内，质保期 ", underline=False)
    _add_factory_run(body, str(brief.warrantyYears) if brief.warrantyYears else "", underline=True)
    _add_factory_run(body, " 年。特此承诺。", underline=False)
    return body


def _quote_warnings(sheet: QuoteSheet, target: Decimal, *, origin: str) -> list[str]:
    notes: list[str] = []
    n = len(sheet.lines)
    if origin == "template":
        notes.append(
            f"未解析到本次工程量清单，分项暂用内置模板《{sheet.title}》共 {n} 项。"
            "请上传招标工程量 Excel/Word，或在页面改分项后再生成"
        )
    else:
        source_name = origin if origin in {"file", "llm", "text", "form"} else "清单"
        label = {
            "file": "上传的工程量/邀请书表格",
            "llm": "邀请书正文抽取",
            "text": "邀请书表格文本",
            "form": "页面分项明细",
        }.get(source_name, "工程量清单")
        notes.append(f"分项报价来自{label}《{sheet.title}》，共 {n} 项")
    if target <= 0:
        notes.append(
            f"分项报价表暂按清单含税 {money_text(sheet.source_inc_tax)} 元填写，"
            "生成前请填写投标总价"
        )
    elif target != sheet.source_inc_tax and sheet.source_inc_tax > 0:
        notes.append(f"分项单价已按投标总价从清单含税 {money_text(sheet.source_inc_tax)} 元折算")
    if sheet.source_inc_tax <= 0 and any(ln.unit_price <= 0 for ln in sheet.lines):
        notes.append("清单单价为空，无法按总价折算，请补单价或确认投标总价")
    return notes


def _fill_quote_section(
    doc: Document,
    brief: BidBrief,
    anchor: Paragraph | None,
    *,
    headers: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    sheet, origin = resolve_quote_sheet(brief)
    if sheet is None or not sheet.lines:
        if origin == "template":
            from api.services.tenders.quote import quote_source_notes

            return quote_source_notes(brief)
        return ["未上传报价清单，未填写报价表"]
    target = Decimal(str(brief.bidPriceYuan or 0)).quantize(Decimal("0.01"))
    filled = scale_quote(sheet, target)
    notes = _quote_warnings(sheet, target, origin=origin)
    if anchor is None:
        notes.append("未找到「分项报价表」备注段，未能插入报价明细")
        return notes

    charger = headers is None
    if charger:
        titles = list(CHARGER_QUOTE_HEADERS)
        roles = [quote_role(title) or "extra" for title in titles]
        ratios = (11, 20, 58, 10, 12, 26, 23)
    else:
        titles = [str(h).strip() for h in headers if str(h).strip()]
        layout = classify_quote_headers(titles) if titles else None
        if layout is not None:
            titles = list(layout.titles)
            roles = list(layout.roles)
        else:
            titles = list(CHARGER_QUOTE_HEADERS) if not titles else titles
            roles = [quote_role(title) or "extra" for title in titles]
        ratios = width_ratios(roles)

    extra = 3
    cols = len(titles)
    table = _insert_table_after(doc, anchor, rows=1 + len(filled.lines) + extra, cols=cols)
    _set_tbl_borders(table)
    table.autofit = False
    col_twips = _distribute_twips(_usable_width_twips(doc), ratios)
    for i, title in enumerate(titles):
        _write_cell(
            table.rows[0].cells[i],
            title,
            size=9,
            bold=True,
            underline=False,
            center=True,
            bottom_line=False,
            tight=True,
        )
    for i, line in enumerate(filled.lines, start=1):
        values = _quote_row_values(line, roles, traffic_note=brief.trafficFeeNote)
        for j, val in enumerate(values):
            if j >= cols:
                break
            center = roles[j] != "spec"
            _write_cell(
                table.rows[i].cells[j],
                val,
                size=8 if roles[j] == "spec" else 9,
                bold=False,
                underline=False,
                center=center,
                bottom_line=False,
                tight=True,
            )
    summaries = (
        ("不含税合计", money_text(filled.total_ex_tax)),
        (
            "税率",
            f"{(filled.tax_rate * 100).normalize()}%" if filled.tax_rate > 0 else "【待核验】",
        ),
        ("含税合计", money_text(filled.total_inc_tax)),
    )
    base = 1 + len(filled.lines)
    start_seq = len(filled.lines) + 1
    name_i, amount_i = name_amount_indexes(roles)
    if amount_i >= cols:
        amount_i = cols - 1
    if name_i >= cols:
        name_i = 1 if cols > 1 else 0
    for offset, (label, value) in enumerate(summaries):
        row = table.rows[base + offset]
        if amount_i > name_i + 1:
            row.cells[name_i].merge(row.cells[amount_i - 1])
            _keep_one_para(row.cells[name_i])
        if "seq" in roles:
            _write_cell(
                row.cells[0],
                str(start_seq + offset),
                size=9,
                bold=True,
                underline=False,
                center=True,
                bottom_line=False,
                tight=True,
            )
        _write_cell(
            row.cells[name_i],
            label,
            size=9,
            bold=True,
            underline=False,
            center=False,
            bottom_line=False,
            tight=True,
        )
        _write_cell(
            row.cells[amount_i],
            value,
            size=9,
            bold=True,
            underline=False,
            center=True,
            bottom_line=False,
            tight=True,
        )
        _set_row_height(row, 0.62)
    _apply_fixed_table_widths(table, col_twips)
    return notes


def _quote_row_values(line, roles: list[str], *, traffic_note: str) -> list[str]:
    spec = apply_traffic_note(line.spec, traffic_note)
    groups = list(line.groups or ())
    gi = 0
    values: list[str] = []
    for role in roles:
        if role == "seq":
            values.append(line.seq)
        elif role == "group":
            values.append(groups[gi] if gi < len(groups) else "")
            gi += 1
        elif role == "name":
            values.append(line.name)
        elif role == "spec":
            values.append(spec)
        elif role == "unit":
            values.append(line.unit)
        elif role == "qty":
            values.append(qty_text(line.qty))
        elif role == "price":
            values.append(money_text(line.unit_price))
        elif role == "amount":
            values.append(money_text(line.amount))
        else:
            values.append("")
    return values


def _ordered_perf_lines(brief: BidBrief) -> list[PerformanceLine]:
    from api.services.tenders.performance import bid_performance_lines, rank_performance_lines

    lines = bid_performance_lines(brief.performanceLines)
    req = brief.performanceRequirement
    done = rank_performance_lines([item for item in lines if not item.ongoing], requirement=req)
    doing = rank_performance_lines([item for item in lines if item.ongoing], requirement=req)
    return done + doing


def _perf_amount_text(amount: float) -> str:
    if amount <= 0:
        return ""
    if amount >= 10000:
        wan = amount / 10000
        if abs(wan - round(wan)) < 0.005:
            return f"{int(round(wan))}万元"
        compact = f"{wan:.2f}".rstrip("0").rstrip(".")
        return f"{compact}万元"
    return f"{amount:,.2f}元"
