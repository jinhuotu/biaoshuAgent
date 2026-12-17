"""报价表 / 偏离表表头：从招标书格式章或清单抽取，不用 LLM。"""

from __future__ import annotations

import re

from api.services.document_rules import quote_headers
from api.services.document_rules.quote_headers import (
    HeaderLayout,
    classify_quote_headers,
    compact_header,
    quote_role,
    trim_titles,
)
from api.services.tenders.schema import BidBrief, OutlineItem

group_indexes = quote_headers.group_indexes

CHARGER_QUOTE_HEADERS: tuple[str, ...] = (
    "序号",
    "设备",
    "技术参数要求",
    "单位",
    "数量",
    "不含税综合单价（元）",
    "合价",
)
GENERIC_QUOTE_HEADERS: tuple[str, ...] = (
    "序号",
    "名称",
    "规格型号",
    "单位",
    "数量",
    "单价（元）",
    "合价",
)
GENERIC_DEV_HEADERS: tuple[str, ...] = (
    "序号",
    "招标文件要求",
    "投标文件响应",
    "偏差",
)

_WIDTH = {
    "seq": 8,
    "group": 16,
    "name": 22,
    "spec": 40,
    "unit": 8,
    "qty": 10,
    "price": 16,
    "amount": 16,
    "requirement": 36,
    "response": 36,
    "deviation": 12,
    "explanation": 14,
    "extra": 14,
    "skip": 10,
}


def dev_role(cell: object) -> str | None:
    n = compact_header(cell)
    if not n:
        return None
    if n in {"序号", "编号", "no"} or n.startswith("序号"):
        return "seq"
    if n in {"说明", "备注", "响应说明"}:
        return "explanation"
    if any(k in n for k in ("偏差说明", "偏离说明", "偏离情况", "偏差情况")):
        return "deviation"
    if n in {"偏差", "偏离"} or n.endswith("偏差") or n.endswith("偏离"):
        return "deviation"
    if any(
        k in n
        for k in (
            "投标文件响应",
            "投标响应",
            "响应内容",
            "响应情况",
            "响应条款",
            "供应商响应",
        )
    ):
        return "response"
    if any(
        k in n
        for k in (
            "招标文件要求",
            "招标要求",
            "招标文件规定",
            "条款内容",
            "商务条款",
            "技术要求",
            "规范要求",
            "采购要求",
        )
    ):
        return "requirement"
    if "响应" in n:
        return "response"
    if "要求" in n or "规定" in n or "条款" in n:
        return "requirement"
    return None


def classify_dev_headers(cells: list[object]) -> HeaderLayout | None:
    titles = trim_titles(cells)
    if len(titles) < 2:
        return None
    roles = [dev_role(title) or "extra" for title in titles]
    if "requirement" not in roles:
        return None
    if "response" not in roles and "deviation" not in roles:
        return None
    return HeaderLayout(titles=titles, roles=tuple(roles))


def extract_quote_headers(text: str) -> HeaderLayout | None:
    return _extract_layout(text, classify_quote_headers)


def extract_dev_headers(text: str) -> HeaderLayout | None:
    return _extract_layout(text, classify_dev_headers)


def resolve_quote_layout(brief: BidBrief, item: OutlineItem | None = None) -> HeaderLayout:
    body = (item.body if item is not None else "") or ""
    from_body = extract_quote_headers(body)
    if from_body is not None:
        return from_body
    stored = _layout_from_stored(brief.quoteHeaders, brief.quoteRoles, classify_quote_headers)
    if stored is not None:
        return stored
    return HeaderLayout(titles=GENERIC_QUOTE_HEADERS, roles=tuple(quote_role(h) or "extra" for h in GENERIC_QUOTE_HEADERS))


def resolve_dev_layout(brief: BidBrief, item: OutlineItem) -> HeaderLayout:
    from_body = extract_dev_headers(item.body or "")
    if from_body is not None:
        return from_body
    stored_headers = brief.techDevHeaders if item.kind == "tech_dev" else brief.bizDevHeaders
    stored = _layout_from_stored(stored_headers, [], classify_dev_headers)
    if stored is not None:
        return stored
    return HeaderLayout(titles=GENERIC_DEV_HEADERS, roles=tuple(dev_role(h) or "extra" for h in GENERIC_DEV_HEADERS))


def apply_format_table_headers(brief: BidBrief) -> list[str]:
    """格式章表头覆盖清单表头，供大纲组卷使用。"""
    notes: list[str] = []
    quote_set = False
    biz_set = False
    tech_set = False
    for item in brief.outlineItems or []:
        if item.skipped:
            continue
        if item.kind == "quote" and not quote_set:
            layout = extract_quote_headers(item.body or "")
            if layout is not None:
                brief.quoteHeaders = list(layout.titles)
                brief.quoteRoles = list(layout.roles)
                quote_set = True
                notes.append("报价表表头已按招标书格式章抽取：" + " / ".join(layout.titles))
        elif item.kind == "biz_dev" and not biz_set:
            layout = extract_dev_headers(item.body or "")
            if layout is not None:
                brief.bizDevHeaders = list(layout.titles)
                biz_set = True
                notes.append("商务偏离表表头已按招标书抽取：" + " / ".join(layout.titles))
        elif item.kind == "tech_dev" and not tech_set:
            layout = extract_dev_headers(item.body or "")
            if layout is not None:
                brief.techDevHeaders = list(layout.titles)
                tech_set = True
                notes.append("技术偏离表表头已按招标书抽取：" + " / ".join(layout.titles))
    return notes


def width_ratios(roles: tuple[str, ...] | list[str]) -> tuple[int, ...]:
    weights = [_WIDTH.get(role, 12) for role in roles]
    return tuple(weights or (12,))


def name_amount_indexes(roles: tuple[str, ...] | list[str]) -> tuple[int, int]:
    amount_i = next((i for i, role in enumerate(roles) if role == "amount"), max(len(roles) - 1, 0))
    name_i = next((i for i, role in enumerate(roles) if role in {"name", "group"}), 1 if len(roles) > 1 else 0)
    return name_i, amount_i


def _layout_from_stored(
    headers: list[str] | None,
    roles: list[str] | None,
    classify,
) -> HeaderLayout | None:
    titles = tuple((h or "").strip() for h in (headers or []) if (h or "").strip())
    if not titles:
        return None
    stored_roles = [r for r in (roles or []) if r]
    if len(stored_roles) == len(titles):
        if "name" in stored_roles or "requirement" in stored_roles:
            return HeaderLayout(titles=titles, roles=tuple(stored_roles))
    return classify(list(titles))


def _extract_layout(text: str, classify) -> HeaderLayout | None:
    best: HeaderLayout | None = None
    for row in _iter_header_rows(text):
        layout = classify(row)
        if layout is None:
            continue
        if best is None or len(layout.titles) > len(best.titles):
            best = layout
    return best


def _iter_header_rows(text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.count("|") >= 2:
            rows.append([part.strip() for part in line.strip("|").split("|")])
            continue
        if "\t" in line:
            parts = [part.strip() for part in line.split("\t") if part.strip()]
            if len(parts) >= 3:
                rows.append(parts)
                continue
        cells = split_quote_header_line(line)
        if cells and len(cells) >= 3:
            rows.append(cells)
    return rows


_QUOTE_HEAD_MARKS = (
    "不含税综合单价",
    "不含税单价",
    "规格型号",
    "分项名称",
    "项目内容",
    "项目名称",
    "功能模块",
    "系统名称",
    "序号",
    "名称",
    "单位",
    "数量",
    "单价",
    "总价",
    "合价",
    "金额",
    "备注",
)


def split_quote_header_line(line: str) -> list[str] | None:
    raw = (line or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^[\d.．、]+\s*", "", raw)
    n = compact_header(raw)
    n = re.sub(r"^[\d.．、]*分项报价表(?:说明|单位)?人民币元?", "", n)
    if raw.count("|") >= 2:
        cells = [c.strip() for c in raw.strip("|").split("|")]
        return cells if _quote_header_ok(cells) else None
    parts = [p.strip() for p in re.split(r"[\t]| {2,}", raw) if p.strip()]
    if len(parts) >= 3 and _quote_header_ok(parts):
        return parts
    if "序号" not in n:
        return None
    hits: list[str] = []
    i = 0
    keys = sorted(_QUOTE_HEAD_MARKS, key=len, reverse=True)
    while i < len(n):
        matched = next((k for k in keys if n.startswith(k, i)), None)
        if matched:
            if matched == "序号" and i > 0 and n[i - 1] in "元币位":
                i += 1
                continue
            extra = ""
            j = i + len(matched)
            if j < len(n) and n[j] in "（(":
                close = n.find("）", j)
                if close < 0:
                    close = n.find(")", j)
                if close >= 0:
                    extra = n[j : close + 1]
                    j = close + 1
            hits.append(matched + extra)
            i = j
            continue
        i += 1
    return hits if _quote_header_ok(hits) else None


def _quote_header_ok(cells: list[str]) -> bool:
    blob = compact_header("".join(cells))
    if "序号" not in blob:
        return False
    return any(
        k in blob
        for k in ("项目内容", "项目名称", "分项名称", "金额", "单价", "合价", "总价", "名称", "备注", "功能模块")
    )
