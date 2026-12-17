"""招标报价清单：只用本次邀请书/工程量文件或页面分项。工程量固定，单价可随投标总价折算。"""

from __future__ import annotations

import re
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from api.services.document_rules.quote_sheet import (
    MONEY_QUANTUM,
    QuoteLine,
    QuoteSheet,
    is_summary_row,
    load_quote_sheet,
    parse_money,
    parse_quote_from_text,
    parse_quote_path,
    parse_tax_rate,
    sheet_from_rows,
)
from api.services.quotes.schema import load_quote_lines
from api.services.tenders.schema import BidBrief


def sheet_from_quote_records(rows: list) -> QuoteSheet | None:
    lines: list[QuoteLine] = []
    titles: list[str] = []
    tax = Decimal("0")
    total_inc = Decimal("0")
    for row in rows:
        title = str(getattr(row, "project_name", "") or "").strip()
        if title:
            titles.append(title)
        tax = parse_money(getattr(row, "tax_rate", 0) or 0)
        if tax > 1:
            tax = tax / Decimal("100")
        if tax <= 0:
            tax = Decimal("0")
        total_inc += parse_money(getattr(row, "total_inc_tax", 0))
        for ln in load_quote_lines(getattr(row, "lines_json", None)):
            name = str(ln.name or "").strip()
            if not name or is_summary_row(name):
                continue
            qty = Decimal(str(ln.qty or 0))
            price = parse_money(ln.unitPrice)
            amount = parse_money(ln.amount)
            if amount <= 0 and qty and price:
                amount = (price * qty).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            if qty <= 0 and amount <= 0 and price <= 0:
                continue
            lines.append(
                QuoteLine(
                    seq=str(len(lines) + 1),
                    name=name,
                    spec=str(ln.spec or "").strip(),
                    unit=str(ln.unit or "").strip() or "项",
                    qty=qty,
                    unit_price=price,
                    amount=amount,
                )
            )
    if not lines:
        return None
    if len(titles) == 1:
        title = f"{titles[0]}-报价清单"
    elif titles:
        title = f"报价清单（{len(titles)} 份记录）"
    else:
        title = "报价清单"
    total_ex = sum((ln.amount for ln in lines), Decimal("0"))
    if total_inc <= 0:
        total_inc = (total_ex * (1 + tax)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return QuoteSheet(
        title=title,
        lines=tuple(lines),
        tax_rate=tax,
        total_ex_tax=total_ex,
        total_inc_tax=total_inc,
        note="",
        source_inc_tax=total_inc,
        headers=("序号", "名称", "规格型号", "单位", "数量", "不含税单价（元）", "合价"),
        roles=("seq", "name", "spec", "unit", "qty", "price", "amount"),
        source_projects=tuple(titles),
    )


def sheet_from_brief(brief: BidBrief) -> QuoteSheet | None:
    items = list(brief.quoteLines or [])
    if not items:
        return None
    lines: list[QuoteLine] = []
    for i, item in enumerate(items, 1):
        name = (item.name or "").strip()
        if not name or is_summary_row(name):
            continue
        qty = Decimal(str(item.qty or 0))
        price = parse_money(item.unitPrice)
        amount = parse_money(item.amount)
        if amount <= 0 and qty and price:
            amount = (price * qty).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        if qty <= 0 and amount <= 0 and price <= 0:
            continue
        lines.append(
            QuoteLine(
                seq=(item.seq or str(i)).strip() or str(i),
                name=name,
                spec=(item.spec or "").strip(),
                unit=(item.unit or "").strip(),
                qty=qty,
                unit_price=price,
                amount=amount,
                groups=tuple(str(g or "").strip() for g in (item.groups or [])),
            )
        )
    if not lines:
        return None
    rate = Decimal(str(brief.quoteTaxRate or 0))
    if rate > 1:
        rate = rate / Decimal("100")
    if rate <= 0:
        rate = Decimal("0")
    total_ex = sum((ln.amount for ln in lines), Decimal("0"))
    stored_inc = parse_money(brief.quoteSourceIncTax)
    total_inc = (
        stored_inc
        if stored_inc > 0
        else (total_ex * (1 + rate)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    )
    return QuoteSheet(
        title=(brief.quoteTitle or "").strip() or "工程量清单",
        lines=tuple(lines),
        tax_rate=rate,
        total_ex_tax=total_ex,
        total_inc_tax=total_inc,
        note="",
        source_inc_tax=total_inc,
        headers=tuple(h for h in (brief.quoteHeaders or []) if str(h).strip()),
        roles=tuple(brief.quoteRoles or ()),
        source_projects=tuple(brief.quoteSourceProjects),
    )


def _match_sheet(brief: BidBrief, sheet: QuoteSheet | None, *, source: str, source_name: str):
    from api.services.tenders.source_match import match_source, require_source_match

    result = match_source(
        brief, title=sheet.title if sheet is not None else brief.quoteTitle,
        headers=sheet.headers if sheet is not None else brief.quoteHeaders,
        projects=sheet.source_projects if sheet is not None else brief.quoteSourceProjects,
        source_name=source_name,
        rows=((ln.name, '\n'.join((ln.spec, *ln.groups, ln.unit)))
              for ln in (sheet.lines if sheet is not None else brief.quoteLines)),
    )
    return require_source_match(result) if source in {'file', 'record'} else result


def _reject_sheet(brief: BidBrief, reason: str) -> None:
    if brief.quoteAutoPrice and float(brief.bidPriceYuan or 0) == float(brief.quoteSourceIncTax):
        brief.bidPriceYuan = 0
    brief.quoteSourceTitle = brief.quoteSourceTitle or brief.quoteTitle
    brief.quoteLines = []
    brief.quoteTitle = ''
    brief.quoteHeaders = []
    brief.quoteRoles = []
    brief.quoteSourceIncTax = 0
    brief.quoteAutoPrice = False
    brief.quoteMatchStatus = 'unmatched'
    brief.quoteMatchNote = reason


def quote_source_notes(brief: BidBrief) -> list[str]:
    if not brief.quoteMatchStatus:
        return []
    label = brief.quoteSourceName or brief.quoteSourceTitle or '当前表单分项'
    status = {'matched': '已匹配', 'unmatched': '未匹配', 'unverified': '待核验'}
    note = f'报价清单来源：{label}；{status.get(brief.quoteMatchStatus, "待核验")}'
    if brief.quoteMatchStatus == 'unmatched':
        note += '。清单与本次标书不匹配，未采用；生成时不填写报价分项'
    if brief.quoteMatchNote:
        note += '（' + brief.quoteMatchNote + '）'
    return [note]


def resolve_quote_sheet(brief: BidBrief, template_path: Path | None = None) -> tuple[QuoteSheet | None, str]:
    del template_path
    # Validate raw rows first: zero-quantity/price rows are filtered by the
    # table parser but can still influence other modules or model queries.
    if brief.quoteLines:
        result = _match_sheet(brief, None, source=brief.quoteSource,
                              source_name=brief.quoteSourceName)
        brief.quoteMatchStatus = result.status
        brief.quoteMatchNote = result.reason
        if result.status == 'unmatched':
            _reject_sheet(brief, result.reason)
            return None, 'template'
    custom = sheet_from_brief(brief)
    if custom is not None:
        return custom, (brief.quoteSource or "form")
    if brief.quoteMatchStatus == 'unmatched':
        return None, 'template'
    return None, "none"


def validate_quote_source(brief: BidBrief) -> list[str]:
    """Recheck mutable/legacy form data before any module or LLM can consume it."""
    resolve_quote_sheet(brief)
    notes = quote_source_notes(brief)
    if brief.quoteLines and not brief.quoteTaxRate:
        notes.append('报价税率未核验，未套用默认税率；保留来源金额，请在定稿前核对含税口径与税率')
    return notes


def attach_sheet(
    brief: BidBrief, sheet: QuoteSheet, *, source: str, source_name: str = '',
) -> BidBrief:
    data = brief.model_dump()
    data['quoteAutoPrice'] = (brief.quoteAutoPrice
                              and float(brief.bidPriceYuan or 0) == float(brief.quoteSourceIncTax))
    data.update(quoteSource=source, quoteSourceName=source_name,
                quoteSourceTitle=sheet.title, quoteSourceProjects=list(sheet.source_projects))
    result = _match_sheet(brief, sheet, source=source, source_name=source_name)
    data.update(quoteMatchStatus=result.status, quoteMatchNote=result.reason)
    if result.status == 'unmatched':
        rejected = BidBrief.model_validate(data)
        _reject_sheet(rejected, result.reason)
        return rejected
    data["quoteLines"] = [
        {
            "seq": ln.seq,
            "name": ln.name,
            "spec": ln.spec,
            "unit": ln.unit,
            "qty": float(ln.qty),
            "unitPrice": float(ln.unit_price),
            "amount": float(ln.amount),
            "groups": list(ln.groups),
        }
        for ln in sheet.lines
    ]
    data["quoteTitle"] = sheet.title
    data["quoteTaxRate"] = float(sheet.tax_rate)
    data["quoteSourceIncTax"] = float(sheet.source_inc_tax)
    data["quoteSource"] = source
    if sheet.headers:
        data["quoteHeaders"] = list(sheet.headers)
        data["quoteRoles"] = list(sheet.roles)
    if float(data.get("bidPriceYuan") or 0) <= 0 and sheet.total_inc_tax > 0:
        data["bidPriceYuan"] = float(sheet.total_inc_tax)
        data['quoteAutoPrice'] = True
    return BidBrief.model_validate(data)


def quote_payload_from_patch(patch: dict[str, Any]) -> QuoteSheet | None:
    """把模型 JSON 清单转成表。识别邀请书不再调用，避免用其它项目台数顶替。"""
    raw = patch.get("quoteLines")
    if not isinstance(raw, list) or not raw:
        return None
    rows: list[list[object]] = [["序号", "设备", "技术参数要求", "单位", "数量", "单价", "合价"]]
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        rows.append(
            [
                item.get("seq") or i,
                name,
                item.get("spec") or "",
                item.get("unit") or "",
                item.get("qty") or 0,
                item.get("unitPrice") or item.get("unit_price") or 0,
                item.get("amount") or 0,
            ]
        )
    title = str(patch.get("quoteTitle") or "").strip()
    sheet = sheet_from_rows(rows, title_hint=title)
    if sheet is None:
        return None
    tax = parse_tax_rate(patch.get("quoteTaxRate"))
    if tax > 0:
        total_ex = sheet.total_ex_tax
        total_inc = (total_ex * (1 + tax)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        sheet = replace(sheet, tax_rate=tax, total_inc_tax=total_inc, source_inc_tax=total_inc)
    return sheet


def scale_quote(sheet: QuoteSheet, target_inc_tax: Decimal) -> QuoteSheet:
    """工程量不变，单价/合价按含税总价比例折算，并使含税合计等于目标总价。"""
    target = parse_money(target_inc_tax)
    source = sheet.total_inc_tax if sheet.total_inc_tax > 0 else sheet.source_inc_tax
    if target <= 0 or source <= 0:
        return sheet
    if target == parse_money(source):
        return sheet
    factor = target / source
    scaled: list[QuoteLine] = []
    for line in sheet.lines:
        if line.qty:
            unit = (line.unit_price * factor).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            amt = (unit * line.qty).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        else:
            unit = (line.unit_price * factor).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            amt = (line.amount * factor).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        scaled.append(replace(line, unit_price=unit, amount=amt))
    rate = sheet.tax_rate if sheet.tax_rate > 0 else Decimal("0")
    target_ex = (target / (1 + rate)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    drift = target_ex - sum((ln.amount for ln in scaled), Decimal("0"))
    if scaled and drift != 0:
        last = scaled[-1]
        new_amt = last.amount + drift
        new_unit = (
            (new_amt / last.qty).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            if last.qty
            else last.unit_price
        )
        scaled[-1] = replace(last, unit_price=new_unit, amount=new_amt)
    return replace(sheet, lines=tuple(scaled), total_ex_tax=target_ex, total_inc_tax=target)


def apply_traffic_note(spec: str, note: str) -> str:
    text = (note or "").strip()
    if not text:
        return spec
    return re.sub(r'[（(]备注[^（）()]*流量[^（）()]*[？?][）)]', lambda _: text, spec or '')


def money_text(value: Decimal) -> str:
    return f"{parse_money(value):,.2f}"


def qty_text(value: Decimal) -> str:
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value.normalize()}"


__all__ = [
    "QuoteLine",
    "QuoteSheet",
    "apply_traffic_note",
    "attach_sheet",
    "load_quote_sheet",
    "money_text",
    "parse_quote_from_text",
    "parse_quote_path",
    "qty_text",
    "quote_payload_from_patch",
    "resolve_quote_sheet",
    "scale_quote",
    "sheet_from_brief",
    "sheet_from_quote_records",
    "sheet_from_rows",
]


def merge_quote_files(paths):
    """Parse uploads in order; reject incompatible headers before matching once."""
    accepted = []
    notes = []
    names = []
    for path, name in paths:
        try:
            sheet = parse_quote_path(path)
            if sheet is None or not sheet.lines:
                raise ValueError("未识别到报价分项")
            if accepted and sheet.headers != accepted[0].headers:
                raise ValueError("表头与第一份清单不一致")
        except Exception as exc:
            notes.append(f"报价清单《{name}》已跳过：{exc}")
            continue
        accepted.append(sheet)
        names.append(name)
    if not accepted:
        return None, notes, names
    first = accepted[0]
    if len(accepted) == 1:
        return first, notes, names
    lines = tuple(replace(line, seq=str(i)) for i, line in enumerate(
        (line for sheet in accepted for line in sheet.lines), 1))
    return replace(first, lines=lines,
        total_ex_tax=sum((s.total_ex_tax for s in accepted), Decimal(0)),
        total_inc_tax=sum((s.total_inc_tax for s in accepted), Decimal(0)),
        source_inc_tax=sum((s.source_inc_tax for s in accepted), Decimal(0)),
        source_projects=tuple(dict.fromkeys(p for s in accepted for p in s.source_projects))), notes, names
