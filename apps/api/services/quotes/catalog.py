"""从所选知识库的 Excel 抽出价目行，再按名称/规格匹配。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from api.services.document_rules.quote_headers import quote_role
from api.services.document_rules.quote_sheet import parse_money
from api.services.quotes.packs import QuotePack, load_pack

_TWO = Decimal("0.01")
_SKIP = ("不含税合计", "含税合计", "税率", "合计", "小计", "总计", "备注")
_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.I)


@dataclass(frozen=True)
class CatalogItem:
    name: str
    spec: str
    unit: str
    unit_price: Decimal
    cost_price: Decimal = Decimal("0")
    sell_price: Decimal = Decimal("0")
    source: str = ""
    category: str = ""
    scene: str = ""


def parse_catalog_xlsx(path: Path, *, pack_id: str = "default_charger") -> list[CatalogItem]:
    from openpyxl import load_workbook

    # 不用 read_only：不少价目表 dimension 仍是 A1，只读模式会整表丢行
    wb = load_workbook(path, data_only=True)
    try:
        rows: list[CatalogItem] = []
        for ws in wb.worksheets:
            rows.extend(_sheet_items(ws, path.name, load_pack(pack_id)))
        return rows
    finally:
        wb.close()


def _sheet_items(ws, source: str, pack: QuotePack) -> list[CatalogItem]:
    mapping: dict[str, int] | None = None
    out: list[CatalogItem] = []
    for row in ws.iter_rows(values_only=True):
        cells = list(row or ())
        if mapping is None:
            mapping = _header_map(cells)
            continue
        item = _row_item(cells, mapping, source, pack)
        if item is not None:
            out.append(item)
    return out


def _header_map(cells: list[object]) -> dict[str, int] | None:
    roles = [quote_role(c) for c in cells]
    if "name" not in roles:
        return None
    if "price" not in roles and "cost_price" not in roles and "sell_price" not in roles:
        return None
    mapping: dict[str, int] = {}
    for i, role in enumerate(roles):
        if role and role not in mapping:
            mapping[role] = i
    return mapping


def _cell(cells: list[object], idx: int | None) -> object:
    if idx is None or idx < 0 or idx >= len(cells):
        return None
    return cells[idx]


def _txt(value: object) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").strip()


def _row_item(cells: list[object], mapping: dict[str, int], source: str, pack: QuotePack) -> CatalogItem | None:
    name = _txt(_cell(cells, mapping.get("name")))
    if not name or any(k in name for k in _SKIP):
        return None
    spec = _txt(_cell(cells, mapping.get("spec")))
    unit = pack.normalize_unit(_cell(cells, mapping.get("unit"))) or pack.fallback_unit()
    price = parse_money(_cell(cells, mapping.get("price")))
    cost = parse_money(_cell(cells, mapping.get("cost_price")))
    sell = parse_money(_cell(cells, mapping.get("sell_price")))
    if price <= 0:
        price = sell if sell > 0 else cost
    if price <= 0:
        return None
    if cost <= 0:
        cost = price
    if sell <= 0:
        sell = price
    return CatalogItem(
        name=name,
        spec=spec,
        unit=unit,
        unit_price=price,
        source=source,
        category=_txt(_cell(cells, mapping.get("group"))),
        scene=_txt(_cell(cells, mapping.get("scene"))),
        cost_price=cost,
        sell_price=sell,
    )


OFFICIAL_SCORE = 0.7


def load_catalog(paths: list[Path], *, pack_id: str = "default_charger") -> tuple[list[CatalogItem], list[str]]:
    items: list[CatalogItem] = []
    errors: list[str] = []
    for path in paths:
        if path.suffix.lower() not in {".xlsx", ".xlsm"}:
            continue
        try:
            rows = parse_catalog_xlsx(path, pack_id=pack_id)
        except Exception as exc:
            errors.append(f"价目文件「{path.name}」无法解析：{exc}")
            continue
        if not rows:
            errors.append(f"价目文件「{path.name}」未读到有效行（需含名称和单价列）")
            continue
        items.extend(rows)
    return items, errors


def _norm(text: str) -> str:
    return re.sub(r"[\s\-_/／（）()【】\[\]]+", "", (text or "").lower())


def _tokens(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN.finditer(text or "") if len(m.group(0)) >= 2}


def _spec_values(text: str, pack: QuotePack) -> dict[str, set[Decimal]]:
    values: dict[str, set[Decimal]] = {}
    normalized = _norm(text)
    for pattern in pack.spec_patterns:
        try:
            matches = re.findall(pattern.regex, normalized, re.IGNORECASE)
        except re.error:
            continue
        extracted: set[Decimal] = set()
        for match in matches:
            value = match[0] if isinstance(match, tuple) else match
            try:
                extracted.add(Decimal(str(value)))
            except Exception:
                continue
        if extracted:
            values[pattern.key] = extracted
    return values


def _rating_conflict(query: str, item: CatalogItem, pack: QuotePack) -> bool:
    blob = f"{item.category} {item.name} {item.spec}"
    query_values = _spec_values(query, pack)
    item_values = _spec_values(blob, pack)
    return any(query_values.get(key) and item_values.get(key) and query_values[key].isdisjoint(item_values[key]) for key in query_values)


def match_score(query: str, code: str, item: CatalogItem, *, pack_id: str = "default_charger", pack: QuotePack | None = None) -> float:
    pack = pack or load_pack(pack_id)
    blob = f"{item.category} {item.name} {item.spec}"
    name_blob = f"{item.category} {item.name}"
    qn = _norm(query)
    bn = _norm(blob)
    if not qn or not bn:
        return 0.0
    if _rating_conflict(query, item, pack):
        return 0.0
    score = 0.0
    if qn == bn:
        score = 1.0
    elif qn in bn or bn in qn:
        score = 0.86
    else:
        qt = _tokens(query)
        bt = _tokens(blob)
        if qt and bt:
            score = len(qt & bt) / max(len(qt), 1)
    bn_name = _norm(name_blob)
    for hint in pack.synonyms.get((code or "").strip().lower(), ()):
        if _norm(hint) and _norm(hint) in bn_name:
            score = max(score, 0.78)
    return score


def _spec_rank(item: CatalogItem) -> int:
    spec = item.spec or ""
    n = len(spec)
    if re.search(r"[（(]\s*1\s*[）)]", spec) or "输入电压" in spec or "输出功率" in spec:
        n += 8000
    return n


def list_catalog_hits(
    *,
    name: str,
    spec: str,
    code: str,
    catalog: list[CatalogItem],
    limit: int = 8,
    pack_id: str = "default_charger",
) -> list[dict]:
    pack = load_pack(pack_id)
    query = f"{name} {spec}".strip()
    scored: list[tuple[float, CatalogItem]] = []
    for item in catalog:
        s = match_score(query, code, item, pack=pack)
        if s < 0.25:
            continue
        scored.append((s, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    out: list[dict] = []
    for s, it in scored[: max(1, min(limit, 20))]:
        out.append(
            {
                "name": it.name,
                "spec": it.spec,
                "unit": it.unit,
                "unitPrice": float(it.unit_price),
                "costPrice": float(it.cost_price),
                "sellPrice": float(it.sell_price),
                "score": round(s, 3),
                "official": s >= OFFICIAL_SCORE,
                "source": it.source,
                "category": it.category,
                "scene": it.scene,
            }
        )
    return out


def pick_catalog(
    *,
    name: str,
    spec: str,
    code: str,
    catalog: list[CatalogItem],
    pack_id: str = "default_charger",
) -> tuple[CatalogItem | None, float]:
    pack = load_pack(pack_id)
    query = f"{name} {spec}".strip()
    passed: list[tuple[float, CatalogItem]] = []
    best_s = 0.0
    for item in catalog:
        s = match_score(query, code, item, pack=pack)
        if s < 0.42:
            continue
        passed.append((s, item))
        if s > best_s:
            best_s = s
    if not passed:
        return None, best_s
    query_values = _spec_values(query, pack)
    same = passed
    for key, values in query_values.items():
        pattern_hit = [
            (s, it)
            for s, it in passed
            if values & _spec_values(f"{it.category} {it.name} {it.spec}", pack).get(key, set())
        ]
        if pattern_hit:
            same = pattern_hit
    same.sort(key=lambda x: x[0], reverse=True)
    hit = same[0][1]
    rich = max(same, key=lambda x: _spec_rank(x[1]))[1]
    if rich.spec and _spec_rank(rich) > _spec_rank(hit):
        hit = CatalogItem(
            name=hit.name,
            spec=rich.spec,
            unit=hit.unit,
            unit_price=hit.unit_price,
            source=hit.source,
            category=hit.category or rich.category,
            scene=hit.scene or rich.scene,
            cost_price=hit.cost_price or rich.cost_price,
            sell_price=hit.sell_price or rich.sell_price,
        )
    return hit, best_s


def money(qty: Decimal, price: Decimal) -> Decimal:
    return (qty * price).quantize(_TWO, rounding=ROUND_HALF_UP)
