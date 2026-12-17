"""读取报价清单并计算原表金额。项目归属校验和投标调价由调用方负责。"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from api.services.document_rules.quote_headers import (
    classify_quote_headers,
    group_indexes,
    quote_role,
)

MONEY_QUANTUM = Decimal("0.01")
_MAX_LINES = 80

_SKIP_NAME = ("不含税合计", "含税合计", "税率", "合计", "小计", "总计", "备注")


def parse_money(value: object) -> Decimal:
    """按分四舍五入。沿用原表规则，空值、公式和不可解析的金额按零处理。"""
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("￥", "").replace("¥", "").replace("元", "")
        if not text or text.startswith("="):
            return Decimal("0")
        text = text.replace("%", "")
        try:
            return Decimal(text).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        except Exception:
            return Decimal("0")
    try:
        return Decimal(str(value)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal("0")


@dataclass(frozen=True)
class QuoteLine:
    seq: str
    name: str
    spec: str
    unit: str
    qty: Decimal
    unit_price: Decimal
    amount: Decimal
    groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuoteSheet:
    title: str
    lines: tuple[QuoteLine, ...]
    tax_rate: Decimal
    total_ex_tax: Decimal
    total_inc_tax: Decimal
    note: str
    source_inc_tax: Decimal
    headers: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    source_projects: tuple[str, ...] = ()


def _qty(value: object) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text or text.startswith("="):
            return Decimal("0")
        try:
            return Decimal(text)
        except Exception:
            return Decimal("0")
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _cell_text(value: object) -> str:
    """把单元格转成可读文本，保留技术参数多行换行。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int | float | Decimal):
        return str(value)
    # openpyxl CellRichText / TextBlock 序列
    try:
        from openpyxl.cell.rich_text import CellRichText

        if isinstance(value, CellRichText):
            return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    except Exception:
        pass
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _header_map(cells: list[object]) -> dict[str, int] | None:
    # 取数时保留原始列号，避免前导空列使金额错位。相同角色只取第一列。
    mapping: dict[str, int] = {}
    for i, cell in enumerate(cells):
        kind = quote_role(cell)
        if kind and kind not in mapping:
            mapping[kind] = i
    if "name" in mapping and ("qty" in mapping or "price" in mapping or "amount" in mapping):
        return mapping
    return None


def is_summary_row(name: str) -> bool:
    compact = re.sub(r"\s+", "", name or "")
    return compact.startswith(_SKIP_NAME)


def parse_tax_rate(value: object) -> Decimal:
    raw = parse_money(value)
    if raw <= 0:
        return Decimal("0")
    if raw > 1:
        return (raw / Decimal("100")).quantize(Decimal("0.0001"))
    return raw


def _normalize_cell(value: object) -> object:
    if value is None or isinstance(value, int | float | Decimal | bool):
        return value
    return _cell_text(value)


def sheet_from_rows(rows: Sequence[Sequence[object]], *, title_hint: str = "") -> QuoteSheet | None:
    """从二维表抽出报价行。表头需能识别名称+数量/单价。"""
    header_i = -1
    layout = None
    mapping: dict[str, int] = {}
    title = (title_hint or "").strip()
    normalized_rows: list[list[object]] = [[_normalize_cell(c) for c in row] for row in rows]
    for i, row in enumerate(normalized_rows[:20]):
        found_layout = classify_quote_headers(row)
        if found_layout:
            header_i = i
            layout = found_layout
            mapping = _header_map(row) or {}
            if not title:
                for prev in reversed(normalized_rows[:i]):
                    head = _cell_text(prev[0] if prev else "")
                    if head and classify_quote_headers(prev) is None:
                        title = head
                        break
            break
    if header_i < 0 or layout is None or "name" not in mapping:
        return None

    group_cols = group_indexes(layout)
    lines: list[QuoteLine] = []
    tax_rate = Decimal("0")
    total_ex = Decimal("0")
    total_inc = Decimal("0")
    note = ""
    prev_groups: list[str] = [""] * len(group_cols)
    for row in normalized_rows[header_i + 1 :]:
        cells = list(row) + [None] * max(8, len(layout.titles))
        name = _cell_text(cells[mapping["name"]]) if "name" in mapping else ""
        seq_raw = cells[mapping["seq"]] if "seq" in mapping else None
        raw_groups = [_cell_text(cells[idx]) for idx in group_cols]
        groups = _carry_groups(raw_groups, prev_groups)
        label = name or next((g for g in groups if g), "") or _cell_text(seq_raw)
        if str(seq_raw or "").startswith("备注") or (label.startswith("备注") and not name):
            note = _cell_text(seq_raw or name)
            continue
        if is_summary_row(name) or is_summary_row(label):
            amount_cell = cells[mapping["amount"]] if "amount" in mapping else None
            qty_cell = cells[mapping["qty"]] if "qty" in mapping else None
            if name.startswith("不含税合计") or label.startswith("不含税合计"):
                total_ex = parse_money(amount_cell)
            elif name.startswith("含税合计") or label.startswith("含税合计"):
                total_inc = parse_money(amount_cell) or parse_money(qty_cell)
            elif "税率" in name or "税率" in label:
                total_inc_or_rate = amount_cell if amount_cell not in (None, "") else qty_cell
                parsed = parse_tax_rate(total_inc_or_rate)
                if parsed > 0:
                    tax_rate = parsed
            continue
        if not name:
            continue
        qty = _qty(cells[mapping["qty"]]) if "qty" in mapping else Decimal("0")
        price = parse_money(cells[mapping["price"]]) if "price" in mapping else Decimal("0")
        amount = parse_money(cells[mapping["amount"]]) if "amount" in mapping else Decimal("0")
        if amount <= 0 and qty and price:
            amount = (price * qty).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        if qty <= 0 and amount <= 0 and price <= 0:
            continue
        spec = _cell_text(cells[mapping["spec"]]) if "spec" in mapping else ""
        unit = _cell_text(cells[mapping["unit"]]) if "unit" in mapping else ""
        seq = _cell_text(seq_raw) if seq_raw not in (None, "") else str(len(lines) + 1)
        if seq.endswith(".0") and seq[:-2].isdigit():
            seq = seq[:-2]
        prev_groups = list(groups)
        lines.append(
            QuoteLine(
                seq=seq,
                name=name,
                spec=spec,
                unit=unit,
                qty=qty,
                unit_price=price,
                amount=amount,
                groups=tuple(groups),
            )
        )
        if len(lines) >= _MAX_LINES:
            break
    if not lines:
        return None
    projects = []
    for row in normalized_rows[:header_i]:
        for col, value in enumerate(row):
            label = _cell_text(value)
            match = re.search(r"(?:项目名称|工程名称)\s*[:：]\s*(.+)", label)
            if match:
                projects.append(match.group(1).strip())
            elif re.fullmatch(r"(?:项目名称|工程名称)\s*[:：]?", label) and col + 1 < len(row):
                name = _cell_text(row[col + 1])
                if name:
                    projects.append(name)
    if tax_rate <= 0 and total_inc > 0 and total_ex > 0 and total_inc >= total_ex:
        tax_rate = ((total_inc / total_ex) - 1).quantize(Decimal("0.0001"))
    if total_ex <= 0:
        total_ex = sum((ln.amount for ln in lines), Decimal("0"))
    if tax_rate <= 0:
        tax_rate = Decimal("0")
    if total_inc <= 0:
        total_inc = (total_ex * (1 + tax_rate)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return QuoteSheet(
        title=title or "工程量清单",
        lines=tuple(lines),
        tax_rate=tax_rate,
        total_ex_tax=total_ex,
        total_inc_tax=total_inc,
        note=note,
        source_inc_tax=total_inc,
        headers=layout.titles,
        roles=layout.roles,
        source_projects=tuple(projects),
    )


def _carry_groups(current: list[str], previous: list[str]) -> list[str]:
    out: list[str] = []
    for i, value in enumerate(current):
        if value:
            out.append(value)
        elif i < len(previous):
            out.append(previous[i])
        else:
            out.append("")
    return out


def parse_quote_path(path: Path | None) -> QuoteSheet | None:
    if path is None or not path.is_file():
        return None
    ext = path.suffix.lower().lstrip(".")
    if ext in {"xlsx", "xlsm"}:
        return _parse_xlsx(path)
    if ext == "csv":
        return _parse_csv(path)
    if ext == "docx":
        return _parse_docx(path)
    return None


def parse_quote_from_text(text: str, *, title_hint: str = "") -> QuoteSheet | None:
    """从抽字结果里找用 | 拼出的表格（Word/PDF 入库文本）。"""
    best: QuoteSheet | None = None
    block: list[str] = []

    def flush() -> None:
        nonlocal best, block
        if len(block) >= 2:
            rows = [[c.strip() for c in line.split("|")] for line in block]
            sheet = sheet_from_rows(rows, title_hint=title_hint)
            if sheet is not None and (best is None or len(sheet.lines) > len(best.lines)):
                best = sheet
        block = []

    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.count("|") >= 2:
            block.append(line.strip("|"))
        else:
            flush()
    flush()
    return best


def load_quote_sheet(path: Path | None) -> QuoteSheet:
    parsed = parse_quote_path(path)
    if parsed is not None:
        return parsed
    raise ValueError("未能解析工程量清单")


def _worksheet_matrix(ws, *, max_col: int = 16, max_row: int = 300) -> list[list[object]]:
    """读取工作表为二维表；合并单元格取左上角值，避免技术参数列落空。"""
    merge_values: dict[tuple[int, int], object] = {}
    merged_cells = getattr(ws, "merged_cells", None)
    for rng in merged_cells.ranges if merged_cells else ():
        top = ws.cell(rng.min_row, rng.min_col).value
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                merge_values[(r, c)] = top

    last_row = min(max_row, int(ws.max_row or 0) or max_row)
    last_col = min(max_col, int(ws.max_column or 0) or max_col)
    rows: list[list[object]] = []
    for r in range(1, last_row + 1):
        row: list[object] = []
        for c in range(1, last_col + 1):
            val = ws.cell(r, c).value
            if val is None and (r, c) in merge_values:
                val = merge_values[(r, c)]
            row.append(val)
        rows.append(row)
    return rows


def _parse_xlsx(path: Path) -> QuoteSheet | None:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(path, data_only=False, rich_text=True)
    except TypeError:
        wb = load_workbook(path, data_only=False)
    try:
        best: QuoteSheet | None = None
        for ws in wb.worksheets:
            rows = _worksheet_matrix(ws)
            title_hint = _cell_text(ws.cell(1, 1).value)
            sheet = sheet_from_rows(rows, title_hint=title_hint)
            # 优先保留带技术参数明细的表；行数相同则取有 spec 更多的
            if sheet is None:
                continue
            if best is None:
                best = sheet
                continue
            best_specs = sum(1 for ln in best.lines if (ln.spec or "").strip())
            cur_specs = sum(1 for ln in sheet.lines if (ln.spec or "").strip())
            if len(sheet.lines) > len(best.lines) or (
                len(sheet.lines) == len(best.lines) and cur_specs > best_specs
            ):
                best = sheet
        return best
    finally:
        wb.close()


def _parse_csv(path: Path) -> QuoteSheet | None:
    raw = path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return None
    reader = csv.reader(io.StringIO(text))
    rows = [list(row) for row in reader]
    return sheet_from_rows(rows)


def _parse_docx(path: Path) -> QuoteSheet | None:
    from docx import Document

    doc = Document(str(path))
    title = next(
        (
            p.text.strip()
            for p in doc.paragraphs[:20]
            if p.text.strip() and re.search(r"项目|采购|报价|清单", p.text)
        ),
        "",
    )
    projects = tuple(
        re.findall(
            r"(?:项目名称|工程名称)\s*[:：]\s*([^\n；;]{2,120})",
            "\n".join(p.text for p in doc.paragraphs[:20]),
        )
    )
    best: QuoteSheet | None = None
    for table in doc.tables:
        rows = [[c.text for c in row.cells] for row in table.rows]
        sheet = sheet_from_rows(rows, title_hint=title)
        if sheet is not None:
            sheet = replace(
                sheet, source_projects=tuple(dict.fromkeys((*projects, *sheet.source_projects)))
            )
        if sheet is not None and (best is None or len(sheet.lines) > len(best.lines)):
            best = sheet
    return best
