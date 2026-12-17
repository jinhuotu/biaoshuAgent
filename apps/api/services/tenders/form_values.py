"""依据标签、主体和提示填写原表空栏。块级遍历与附件放置由调用方决定。"""

from __future__ import annotations

import logging
import re

from docx.oxml.ns import qn

from api.services.tenders.form_blanks import (
    _LABEL_ATTRS,
    _LABEL_PATTERN,
    _PERSON_GENERIC_FIELDS,
    _STAMP,
    _UNASSIGNED_PERSON_LABELS,
    _blank_ranges,
    _blank_text,
    _blank_tokens,
    _date_value,
    _inline_label_field,
    _run_under,
    _write_blank_span,
)

logger = logging.getLogger("api.tenders.pdf_format")


def _swap_tokens(el, brief) -> None:
    pairs = []
    for needle, value in (
        ("（项目名称）", (brief.projectName or "").strip()),
        ("(项目名称)", (brief.projectName or "").strip()),
        ("（招标人名称）", (brief.tenderer or "").strip()),
        ("（投标人名称）", (brief.bidderName or "").strip()),
        ("（采购人名称）", (brief.tenderer or "").strip()),
    ):
        if value:
            pairs.append((needle, value))
    if not pairs:
        return
    for node in el.iter(qn("w:t")):
        if not node.text:
            continue
        s = node.text
        for needle, value in pairs:
            if needle in s:
                s = s.replace(needle, value)
        node.text = s


def _cell_plain(tc) -> str:
    return re.sub(r"\s+", "", "".join(t.text or "" for t in tc.iter(qn("w:t"))))


_HINTS = (
    "（项目名称）",
    "(项目名称)",
    "（招标人名称）",
    "（投标人名称）",
    "（采购人名称）",
    "（法定代表人姓名）",
    "(法定代表人姓名)",
    "（委托代理人姓名）",
    "(委托代理人姓名)",
    "（代理人姓名）",
    "(代理人姓名)",
    "（姓名）",
    "(姓名)",
    "（身份证号）",
    "(身份证号)",
    "（证件号码）",
    "(证件号码)",
    "____年____月____日",
    "年　月　日",
)


def _hint_value(hint: str, brief, *, before: str = "", after: str = "") -> str:
    if "项目名称" in hint:
        return (brief.projectName or "").strip()
    if "投标人" in hint:
        return (brief.bidderName or "").strip()
    if "招标人" in hint or "采购人" in hint:
        return (brief.tenderer or "").strip()
    if "年" in hint and "月" in hint and "日" in hint:
        return _date_value(brief)

    tail = f"{before} {after}"
    # 授权委托书里两处「（姓名）」：前者法定代表人，后者代理人。
    # 先看提示语本身，再看「现委托」在前还是「法定代表人」在前。
    if any(mark in hint for mark in ("委托代理人", "代理人")):
        return (getattr(brief, "agentName", "") or "").strip()
    if "法定代表人" in hint:
        return (getattr(brief, "legalPersonName", "") or "").strip()

    head = before[-24:]
    rest = after[:48]
    if "身份证" in hint or "证件号" in hint:
        if "代理" in tail and "法定代表人" not in tail:
            return (getattr(brief, "agentIdNo", "") or "").strip()
        if head.endswith(("身份证号码：", "委托代理人身份证号码：")) or "代理" in head:
            return (getattr(brief, "agentIdNo", "") or "").strip()
        return (getattr(brief, "legalPersonIdNo", "") or "").strip()

    if "姓名" in hint:
        # 「现委托 XXX（姓名）为我方代理人」把第二个（姓名）判给代理人。
        if "现委托" in head or head.endswith(("委托", "委托的")):
            return (getattr(brief, "agentName", "") or "").strip()
        if "现委托" in rest:
            # 第一处（姓名）在「现委托」之前，仍属法定代表人。
            pass
        elif "代理人" in rest[:16] or "为我方" in rest[:16]:
            return (getattr(brief, "agentName", "") or "").strip()
        return (getattr(brief, "legalPersonName", "") or "").strip()
    return (brief.tenderer or "").strip()


def _fill_hints(el, brief) -> None:
    for hint in _HINTS:
        if all(mark in hint for mark in ("年", "月", "日")):
            continue  # Dates require a real blank, not bare year/month/day labels.
        blob = _blank_text(el)
        positions: list[int] = []
        start = 0
        while True:
            pos = blob.find(hint, start)
            if pos < 0:
                break
            positions.append(pos)
            start = pos + len(hint)
        if not positions:
            continue
        for pos in reversed(positions):
            blob = _blank_text(el)
            # 重新定位该提示语在当前文本中的位置（前序替换可能改变长度）。
            # 从后往前处理，位置保持稳定。
            value = _hint_value(
                hint,
                brief,
                before=blob[max(0, pos - 40) : pos],
                after=blob[pos + len(hint) : pos + len(hint) + 40],
            )
            if not value:
                continue
            _write_blank_span(el, pos, pos + len(hint), value)


_MIXED_HINTS = (
    "法定代表人姓名",
    "委托代理人姓名",
    "代理人姓名",
    "身份证号",
    "证件号码",
    "姓名",
)


def _mixed_hint_re():
    hints = "|".join(
        re.escape(f"（{name}）") + "|" + re.escape(f"({name})") for name in _MIXED_HINTS
    )
    return re.compile(r"(?:[_＿]{2,}\s*)?(" + hints + r")(?:\s*[_＿]{2,})?")


def _fill_mixed_hints(el, brief) -> None:
    """下划线+括号混排占位（____（姓名）____）整体替换成实际值。"""
    pattern = _mixed_hint_re()
    blob = _blank_text(el)
    matches = list(pattern.finditer(blob))
    if not matches:
        return
    for match in reversed(matches):
        raw = match.group(0)
        if not (raw.startswith(("_", "＿")) or raw.rstrip().endswith(("_", "＿"))):
            # 两头都没有下划线的裸括号提示留给 _fill_hints 处理。
            continue
        hint = match.group(1)
        pos = match.start(1)
        value = _hint_value(
            hint,
            brief,
            before=blob[max(0, pos - 40) : pos],
            after=blob[pos + len(hint) : pos + len(hint) + 40],
        )
        if not value:
            if any(mark in hint for mark in ("委托代理人", "代理人", "身份证号", "证件号")):
                _write_blank_span(el, match.start(), match.end(), "________")
            continue
        _write_blank_span(el, match.start(), match.end(), value)


def _replace_span(el, hint: str, value: str) -> None:
    """提示语可能拆在相邻的几个 w:t 里，按整段位置删或替换。"""
    nodes = [t for t in el.iter(qn("w:t")) if t.text]
    blob = "".join(t.text or "" for t in nodes)
    at = blob.find(hint)
    if at < 0:
        return
    end = at + len(hint)
    walked = 0
    first = True
    for node in nodes:
        n = len(node.text or "")
        a, b = walked, walked + n
        walked = b
        if b <= at or a >= end:
            continue
        left = (node.text or "")[: max(0, at - a)]
        right = (node.text or "")[max(0, end - a) :]
        if first:
            node.text = left + value + right
            first = False
        else:
            node.text = left + right


def _valid_days_text(brief) -> str:
    days = getattr(brief, "bidValidityDays", None)
    try:
        n = int(days)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    return f"自投标截止之日起{n}日历天"


def _fill_para_blanks(el, brief) -> None:
    _inline_blank_records(el, brief)


def _declared_person_actor(label):
    label = re.sub(_STAMP, "", re.sub(r"\s+", "", label or "")).rstrip("：:")
    if label in _PERSON_GENERIC_FIELDS:
        return ""
    if label in _UNASSIGNED_PERSON_LABELS or any(
        marker in label for marker in _UNASSIGNED_PERSON_LABELS
    ):
        return "unknown"
    if (
        "或" in label
        and "法定代表人" in label
        and any(word in label for word in ("代理人", "授权代表"))
    ):
        return "unknown"
    field = _LABEL_ATTRS.get(label, "")
    if field.startswith("legalPerson"):
        return "legal"
    if field.startswith("agent"):
        return "agent"
    if field.startswith("pm"):
        return "pm"
    if label.endswith(("负责人", "联系人")):
        return "unknown"
    return ""


def _person_actor_before(el, prefix):
    """Follow explicit labels inside the row or contiguous information/signing block."""

    def declared(text):
        found = {
            match.end(): actor
            for match in _LABEL_PATTERN.finditer(text)
            if (actor := _declared_person_actor(match["label"]))
        }
        for match in re.finditer(r"(?P<label>[^:：\n，,。；;]+)[:：]", text):
            if match.end() not in found and (actor := _declared_person_actor(match["label"])):
                found[match.end()] = actor
        return found[max(found)] if found else _declared_person_actor(text)

    if actor := declared(prefix):
        return actor
    cell = next(el.iterancestors(qn("w:tc")), None)
    if cell is not None:
        for prior in cell.itersiblings(preceding=True):
            if prior.tag == qn("w:tc") and (actor := declared(_cell_plain(prior))):
                return actor
    from docx.text.paragraph import Paragraph

    from api.services.tenders.word_fields import _paragraph_role

    for prior in el.itersiblings(preceding=True):
        if prior.tag != qn("w:p") or next(prior.iter(qn("w:sectPr")), None) is not None:
            break
        text = _blank_text(prior).strip()
        if actor := declared(text):
            return actor
        if not text or re.fullmatch(_STAMP, text):
            continue
        if _paragraph_role(Paragraph(prior, None))[0] not in {"information", "signing"}:
            break
    return ""


def _inline_field_value(field, brief, *, unit=""):
    value = getattr(brief, field, None)
    if (
        value is None
        or value == ""
        or (
            value == 0
            and field not in {"safetyFeeYuan", "provisionalYuan", "primeCostYuan", "bidBondYuan"}
        )
    ):
        return ""
    if field == "bidDate":
        return _date_value(brief)
    if field == "bidValidityDays" and not unit:
        return _valid_days_text(brief)
    if field == "deliveryDays" and not unit:
        return f"{value}日历天"
    if field.endswith("Yuan"):
        from decimal import Decimal

        number = Decimal(str(value)) / (Decimal("10000") if unit == "万元" else 1)
        return (
            format(number, "f").rstrip("0").rstrip(".")
            if "." in format(number, "f")
            else format(number, "f")
        )
    return str(value).strip()


def _following_inline_unit(el, tail):
    """A copied line may carry its fixed unit across a run or paragraph break."""
    pattern = r"(?:万元|元整|日历天|天|日|年|元|[%％])"
    if _LABEL_PATTERN.match(tail.lstrip()):
        return ""
    if unit := re.match(pattern, tail.lstrip()):
        return unit[0]
    if tail.strip() or next(el.iter(qn("w:sectPr")), None) is not None:
        return ""
    for node in el.itersiblings():
        if node.tag != qn("w:p") or node.xpath(
            './/w:sectPr | .//w:drawing | .//w:br[@w:type="page"]'
        ):
            break
        text = _blank_text(node).lstrip()
        if text:
            if _LABEL_PATTERN.match(text):
                return ""
            unit = re.match(pattern, text)
            return unit[0] if unit else ""
    return ""


def _inline_blank_records(el, brief, *, dry_run=False):
    """Label/colon/slot/boundary recognition, independent of volume and slot order."""
    blob = _blank_text(el)
    tokens = list(_blank_tokens(el))
    records = []
    for match in reversed(_blank_ranges(el)):
        # A previous value or an unknown label is a barrier, never a fallback.
        prefix = re.split(r"[\n，,。；;！？!?]", blob[: match.start()])[-1].rstrip(" \t\u3000")
        labels = list(_LABEL_PATTERN.finditer(prefix))
        labelled = labels[-1] if labels and labels[-1].end() == len(prefix) else None
        if labelled is None:
            labelled = re.search(r"(?P<label>[^:：\n，,。；;]+)[:：]$", prefix)
        label = labelled["label"] if labelled else prefix
        field = _inline_label_field(label, actor=_person_actor_before(el, blob[: match.start()]))
        if not field:
            continue
        tail = blob[match.end() :]
        unit = re.match(r"(?:万元|元整|日历天|天|日|年|元|[%％])", tail)
        boundary = (
            not tail
            or unit is not None
            or re.match(r"[，,。；;：:（(）)！？!?]", tail)
            or re.match(r"[^:：\s\n，,。；;]+[:：]", tail)
        )
        under = any(
            _run_under(r) for r, _, a, b, _ in tokens if a < match.end() and b > match.start()
        )
        if not under and not re.search(r"[_＿]", match.group()) and not boundary:
            continue
        if not (under or re.search(r"[_＿\t]", match.group()) or (labelled and boundary)):
            continue
        value = _inline_field_value(field, brief, unit=_following_inline_unit(el, tail))
        if field == "companyEstablished" and value and unit and unit[0] == "年":
            date = re.fullmatch(r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?", value)
            rest = re.match(r"年(?P<month>[ _＿\u3000\t]+)月(?P<day>[ _＿\u3000\t]+)日", tail)
            if not date or not rest:
                continue
            positions = [
                (match.start(), match.end(), date[1]),
                (match.end() + rest.start("month"), match.end() + rest.end("month"), date[2]),
                (match.end() + rest.start("day"), match.end() + rest.end("day"), date[3]),
            ]
            if not dry_run:
                for start, end, component in reversed(positions):
                    _write_blank_span(el, start, end, component)
            records.append(
                {
                    "field": field,
                    "label": label.strip(),
                    "value": value,
                    "filled": len(positions),
                    "start": match.start(),
                    "end": match.end() + rest.end(),
                }
            )
            continue
        record = {
            "field": field,
            "label": label.strip(),
            "value": value,
            "filled": int(bool(value)),
            "start": match.start(),
            "end": match.end(),
        }
        if not value:
            record["missing"] = 1
        if value and not dry_run:
            _write_blank_span(el, match.start(), match.end(), value)
        records.append(record)
    return list(reversed(records))


def _fill_label_gap(el, brief, *, notes=None, line=None, records=None) -> None:
    text = _blank_text(el)
    slots = list(_LABEL_PATTERN.finditer(text))
    for index in range(len(slots) - 1, -1, -1):
        slot = slots[index]
        end = slots[index + 1].start() if index + 1 < len(slots) else len(text)
        tail = text[slot.end() : end]
        blank = re.fullmatch(r"(?P<gap>[\s_＿]*)(?:" + _STAMP + r")?[\s_＿]*", tail)
        label = re.sub(r"\s+", "", slot["label"])
        field = _inline_label_field(label, actor=_person_actor_before(el, text[: slot.start()]))
        if not field:
            continue
        if not blank:
            continue
        value = _inline_field_value(
            field, brief, unit=_following_inline_unit(el, text[slot.end() :])
        )
        source = field
        if label == "法定代表人或委托代理人" and not value:
            source = "legalPersonName"
            value = str(getattr(brief, source, "") or "").strip()
        if not value:
            if records is not None:
                records.append(
                    {
                        "field": field,
                        "label": label,
                        "value": "",
                        "filled": 0,
                        "missing": 1,
                        "location": "label_gap",
                        "paragraph": el.getroottree().getpath(el),
                    }
                )
            if notes is not None and (
                field.startswith("company")
                or label
                in {"单位性质", "地址", "传真", "网址", "邮编", "经营期限", "职务", "身份证号"}
            ):
                warning = f"{label} 无依据，已留空"
                if warning not in notes:
                    notes.append(warning)
            continue
        sources = getattr(brief, "companyFieldSources", {})
        if label in {"住所", "注册地址"} and sources.get(source, "").startswith("id:"):
            continue
        gap = blank["gap"]
        if not re.search(r"[_＿]", gap):
            # Insert at the colon in its existing run, retaining whitespace,
            # layout tabs and the stamp instruction exactly as stored.
            token = next(
                (token for token in _blank_tokens(el) if token[2] <= slot.end() - 1 < token[3]),
                None,
            )
            if token is None or token[1].tag != qn("w:t"):
                continue
            _, node, start, _, current = token
            offset = slot.end() - start
            node.text = current[:offset] + value + current[offset:]
        else:
            _write_blank_span(el, slot.end(), slot.end() + blank.end("gap"), value)
        if records is not None:
            records.append(
                {
                    "field": field,
                    "label": label,
                    "value": value,
                    "filled": 1,
                    "location": "label_gap",
                    "paragraph": el.getroottree().getpath(el),
                }
            )
        logger.info(
            "标签填充 行=%s 标签=%s 值=%s 来源=%s",
            line,
            label,
            value,
            sources.get(source, f"brief.{source}"),
        )
