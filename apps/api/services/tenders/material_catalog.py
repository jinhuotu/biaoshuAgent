"""合并资料目录与本次邀请书要求，不访问文件系统，也不执行 Word 排版。"""

from __future__ import annotations

import re
from collections.abc import Iterable

from api.services.tenders.material_identity import material_key_aliases
from api.services.tenders.material_slots import DEFAULT_SLOTS, normalize_slot_keys
from api.services.tenders.schema import PlaceholderItem

# 仅以本标章节、要求和原文为依据，资料库自己的说明不能制造招标要求。
_MATERIAL_SECTION_MARKS = (
    ("id_legal", ("法定代表人身份证", "法人身份证", "法人代表身份证")),
    ("id_agent", ("代理人身份证", "被授权人身份证", "委托人身份证")),
    ("license", ("营业执照", "独立承担民事责任", "独立法人资格")),
    ("bank_permit", ("开户许可", "基本账户", "基本存款账户", "基本户")),
    (
        "finance",
        (
            "财务状况",
            "财务审计",
            "审计报告",
            "财务报告",
            "财务报表",
            "财务会计制度",
            "完税证明",
            "纳税证明",
            "纳税凭证",
            "依法缴纳税收",
            "税收及社会保障",
        ),
    ),
    ("social", ("社保缴纳", "社保缴费", "社保证明", "社会保障资金")),
    ("credit", ("信用中国", "信用记录", "信用查询", "失信查询", "企业信用信息公示")),
    ("perf", ("业绩", "类似项目", "合同及发票", "履约证明")),
    ("iso", ("资质证书", "资质证明", "资质材料", "质量体系", "体系认证", "iso")),
    ("bond", ("投标保证金", "保证金回单", "保证金缴存", "保证金缴纳")),
    ("seal", ("签章页", "盖章页", "印鉴备案", "印鉴及签字")),
)


def section_material_keys(text: str) -> list[str]:
    compact = re.sub(r"\s+", "", text or "").lower()
    keys = []
    for key, marks in _MATERIAL_SECTION_MARKS:
        for mark in marks:
            start = compact.find(mark)
            if start < 0:
                continue
            before, after = compact[max(0, start - 12) : start], compact[start + len(mark) :]
            if re.search(r"(?:无需|无须|免交|免缴|不收取|不要求).{0,4}$", before) or re.match(
                r"[：:]?(?:不收取|免交|免缴|无需提供|无须提供)", after
            ):
                continue
            keys.append(key)
            break
    keys.extend(_paste_box_keys(compact))
    if compact in {"资质", "资质要求"} and "iso" not in keys:
        keys.append("iso")
    return keys


def _paste_box_keys(compact: str) -> list[str]:
    if "此处粘贴" not in compact and "在此粘贴" not in compact:
        return []
    keys = []
    if "营业执照" in compact:
        keys.append("license")
    if any(word in compact for word in ("纳税", "完税", "税收", "财务", "审计")):
        keys.append("finance")
    if "社保" in compact or "社会保障" in compact:
        keys.append("social")
    if "身份证" in compact:
        keys.append("id_agent" if ("委托" in compact or "代理" in compact) else "id_legal")
    return keys


def _catalog_items(
    catalog: list[PlaceholderItem] | None,
    extra: list[PlaceholderItem] | None,
) -> dict[str, PlaceholderItem]:
    """复制后再补充本标数据，避免污染默认资料和其他投标任务。"""
    base_items = list(catalog) if catalog is not None else list(DEFAULT_SLOTS)
    present = {item.key for item in base_items}
    base_items.extend(item for item in DEFAULT_SLOTS if item.key not in present)
    by_key: dict[str, PlaceholderItem] = {
        item.key: item.model_copy() for item in base_items if item.key
    }
    for item in extra or []:
        title = (item.title or "").strip()
        if not title:
            continue
        key = (item.key or "").strip() or f"extra_{len(by_key) + 1}"
        hint = (item.hint or "").strip()
        if key in by_key:
            current = by_key[key]
            by_key[key] = PlaceholderItem(
                key=key,
                title=item.title if item.demandIds else current.title,
                hint=hint or current.hint,
                attachToSection=(item.attachToSection or current.attachToSection or ""),
                demandIds=list(item.demandIds or current.demandIds),
            )
        else:
            by_key[key] = PlaceholderItem(
                key=key,
                title=title,
                hint=hint or "请按招标文件要求补附",
                attachToSection=item.attachToSection or "",
                demandIds=list(item.demandIds),
            )
    return by_key


def _merge_aliases(
    by_key: dict[str, PlaceholderItem],
    aliases: dict[str, str],
    hidden: set[str],
) -> dict[str, PlaceholderItem]:
    merged: dict[str, PlaceholderItem] = {}
    for key, item in by_key.items():
        canonical = aliases[key]
        if canonical in hidden:
            continue
        current = merged.get(canonical)
        if current is None:
            merged[canonical] = item.model_copy(update={"key": canonical})
        else:
            current.demandIds = list(dict.fromkeys([*current.demandIds, *item.demandIds]))
            current.attachToSection = current.attachToSection or item.attachToSection
            current.hint = current.hint or item.hint
    return merged


def _route_sections(slots: Iterable[PlaceholderItem], outline_items: list | None) -> None:
    """保留显式章节。先查标题再查正文，避免投标函中偶然提及的资料抢占专章。"""
    candidates = [item for item in outline_items or [] if not getattr(item, "skipped", False)]
    pending = {slot.key: slot for slot in slots if not slot.attachToSection}
    # 每个章节的标题、正文各识别至多一次。先命中的章节拥有该资料项。
    for attrs in (("title", "rawTitle"), ("body", "inviteExcerpt")):
        for item in candidates:
            if not pending:
                return
            if attrs[0] == "body" and getattr(item, "kind", "") in {
                "letter",
                "legal_id",
                "auth",
                "quote",
            }:
                continue
            text = "\n".join(str(getattr(item, attr, "") or "") for attr in attrs)
            for key in section_material_keys(text):
                slot = pending.pop(key, None)
                if slot is not None:
                    slot.attachToSection = getattr(item, "rawTitle", "") or item.title


def collect_slots(
    extra: list[PlaceholderItem] | None = None,
    *,
    catalog: list[PlaceholderItem] | None = None,
    include_keys: list[str] | None = None,
    outline_items: list | None = None,
) -> list[PlaceholderItem]:
    """资料库清单 + 邀请书多出来的资料项（按 key 去重，后者可改说明）。

    include_keys 为 None 时返回合并后的全部项（资料库列表）；传入列表则只保留本标要写入 Word 的项。
    """
    dismissed = set(getattr(catalog, "dismissed_keys", ()))
    real_keys = set(getattr(catalog, "real_keys", ()))
    by_key = _catalog_items(catalog, extra)
    aliases = material_key_aliases(list(by_key.values()))
    dismissed = {aliases.get(key, key) for key in dismissed}
    real_keys = {aliases.get(key, key) for key in real_keys}
    # 有真实上传的资料仍然有效，隐藏规则也要覆盖调用方显式指定的旧别名。
    hidden = dismissed - real_keys
    by_key = _merge_aliases(by_key, aliases, hidden)
    _route_sections(by_key.values(), outline_items)
    if include_keys is None:
        return list(by_key.values())
    ordered: list[PlaceholderItem] = []
    seen: set[str] = set()
    for key in normalize_slot_keys(include_keys):
        key = aliases.get(key, key)
        if key in hidden:
            continue
        item = by_key.get(key)
        if item is None and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", key):
            item = PlaceholderItem(
                key=key, title=key, hint="本次标书明确要求的资料，名称待核对，请补充后上传"
            )
        if item is None or key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    return ordered
