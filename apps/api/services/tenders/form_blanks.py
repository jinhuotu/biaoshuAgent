"""Word 空栏与标签识别。保持原有文本、制表位和日期来源约束。"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from math import ceil

from docx.oxml import OxmlElement
from docx.oxml.ns import qn

logger = logging.getLogger("api.tenders.pdf_format")

_LABEL_FIELDS = {
    "lotName": ("分标名称", "分标名", "标段名称"),
    "lotNo": ("分标编号", "分标号", "标段编号", "标段号"),
    "packageName": ("包名称", "包名"),
    "packageNo": ("包号", "包编号"),
    "deliveryDays": ("工期", "投标工期", "交货期", "交货期限", "交货时间", "计划工期"),
    "quality": ("质量", "投标质量", "质量标准", "质量要求"),
    "bidValidityDays": ("投标有效期", "有效期"),
    "bidContent": ("投标范围",),
    "tenderer": ("招标人", "招标人名称", "采购人", "采购人名称", "发包人名称", "致"),
    "bidPriceYuan": ("投标报价", "投标总报价", "投标总价", "报价", "投标价格"),
    "safetyFeeYuan": ("安全生产措施费", "安全文明施工费"),
    "provisionalYuan": ("暂列金额",),
    "primeCostYuan": ("专业工程暂估价",),
    "bidBondYuan": ("投标保证金",),
    "bidderEmail": ("邮箱", "电子邮箱", "电子邮件"),
    "defectPeriod": ("缺陷责任期",),
    "bidderName": (
        "投标人",
        "投标人名称",
        "投标人全称",
        "供应商",
        "供应商名称",
        "供应商全称",
        "单位名称",
        "单位全称",
        "企业名称",
        "响应人",
        "响应人名称",
        "响应人全称",
        "投标人或联合体牵头人",
    ),
    "legalPersonName": ("法定代表人", "法定代表人姓名", "姓名"),
    "agentName": (
        "委托代理人",
        "授权代表",
        "授权委托人",
        "被授权人",
        "代理人",
        "委托代理人姓名",
        "授权代表姓名",
        "授权委托人姓名",
        "被授权人姓名",
        "代理人姓名",
    ),
    "agentIdNo": (
        "委托代理人身份证号",
        "委托代理人身份证号码",
        "代理人身份证号",
        "代理人身份证号码",
        "被授权人身份证号",
        "被授权人身份证号码",
    ),
    "pmName": (
        "项目经理",
        "项目经理姓名",
        "工程总承包项目经理",
        "拟派项目经理",
        "拟派工程总承包项目经理",
    ),
    "projectName": ("项目名称",),
    "tenderNo": ("招标编号", "项目编号"),
    "bidderNature": ("单位性质", "企业类型", "公司类型"),
    "bidderAddress": ("地址", "住所", "注册地址", "通讯地址", "投标人地址"),
    "bidderPhone": ("电话", "联系电话", "项目联系人电话", "固定电话", "联系方式"),
    "bidderFax": ("传真",),
    "bidderWebsite": ("网址", "网站"),
    "bidderPostcode": ("邮政编码", "邮编"),
    "companyEstablished": ("成立时间", "成立日期"),
    "companyBusinessTerm": ("经营期限", "营业期限"),
    "companyRegisteredCapital": ("注册资本",),
    "legalPersonGender": ("性别",),
    "legalPersonAge": ("年龄",),
    "legalPersonTitle": ("职务",),
    "legalPersonIdNo": ("身份证号", "身份证号码", "法定代表人身份证号码"),
    "bidDate": ("日期", "签订日期", "签署日期", "投标日期", "投标时间"),
}
_EMBEDDED_LABEL_FIELDS = {"bidPriceYuan": ("投标总报价", "投标总价")}
_LABEL_ATTRS = {label: field for field, labels in _LABEL_FIELDS.items() for label in labels}
_LABEL_ATTRS["法定代表人或委托代理人"] = "agentName"
# Kept as a compatibility alias for callers that inspected the old table map.
_CELL_LABELS = _LABEL_ATTRS
_CONTACT_LABELS = {"电话", "联系电话", "项目联系人电话", "固定电话", "联系方式"}
_PERSON_GENERIC_FIELDS = {
    "姓名": "name",
    "性别": "gender",
    "年龄": "age",
    "职务": "title",
    "身份证号": "id",
    "身份证号码": "id",
}
_UNASSIGNED_PERSON_LABELS = {"技术负责人", "技术职称", "职称", "技术人员", "项目负责人"}
_PERSON_SCOPED_FIELDS = {
    "legal": {
        "name": "legalPersonName",
        "gender": "legalPersonGender",
        "age": "legalPersonAge",
        "title": "legalPersonTitle",
        "id": "legalPersonIdNo",
    },
    "agent": {"name": "agentName", "id": "agentIdNo"},
    "pm": {"name": "pmName"},
}
_SEAL_WORDS = r"加盖公章|盖单位公章|盖单位章|盖章|电子签章|签字|签名|签章|公章"
_STAMP = (
    r"[（(]\s*(?:" + _SEAL_WORDS + r")(?:\s*(?:或|并|及|和|、)\s*(?:" + _SEAL_WORDS + r"))*\s*[)）]"
)
_LABEL_PATTERN = re.compile(
    r"(?<![^\s_＿;；:：日，,。])(?P<label>"
    + "|".join(
        r"[^\S\r\n]*".join(map(re.escape, label))
        for label in sorted(_LABEL_ATTRS, key=len, reverse=True)
    )
    + r")\s*(?:"
    + _STAMP
    + r")?\s*[:：]"
)


_PROTECTED_DATE_LABEL = re.compile(
    r"成立时间|成立日期|经营期限|营业期限|授权期限|缺陷责任期|有效期届满|有效期|工期|成立|经营|营业|授权|缺陷责任"
)


def protected_date_label(text: str, start: int, end: int) -> str:
    before = text[max(0, start - 12) : start].rsplit("\n", 1)[-1]
    after = text[end : end + 12].split("\n", 1)[0]
    if re.search(
        r"(?:签订日期|签署日期|投标日期|投标时间|(?<![\u4e00-\u9fff])日期)\s*[:：]?\s*$", before
    ):
        return ""
    matches = list(_PROTECTED_DATE_LABEL.finditer(before))
    hit = matches[-1] if matches else _PROTECTED_DATE_LABEL.search(after)
    return hit.group() if hit else ""


def _two_digit_md(part: str) -> str:
    """月、日个位数补 0，如 9 → 09。"""
    digits = "".join(ch for ch in (part or "") if ch.isdigit())
    if not digits:
        return part or ""
    try:
        n = int(digits)
    except ValueError:
        return part
    if 1 <= n <= 31:
        return f"{n:02d}"
    return digits


def _ymd(iso: str) -> tuple[str, str, str]:
    raw = (iso or "").strip()
    parts = raw.replace("/", "-").split("-")
    if len(parts) >= 3:
        month = _two_digit_md(parts[1]) or "01"
        day = _two_digit_md(parts[2]) or "01"
        return parts[0], month, day
    return "　　", "　", "　"


def _el_text(el) -> str:
    parts: list[str] = []
    for node in el.iter(qn("w:t")):
        if node.text:
            parts.append(node.text)
    return "".join(parts)


def _vis_width(text: str) -> int:
    n = 0
    for ch in text or "":
        n += 1 if ord(ch) < 128 else 2
    return n


def _date_value(brief) -> str:
    year, month, day = _ymd(getattr(brief, "bidDate", "") or "")
    if not all(part.strip().isdigit() for part in (year, month, day)):
        return ""
    return f"{year}年{month}月{day}日"


def _fill_date_placeholders(el, brief, *, notes=None) -> None:
    """Resolve a labelled year/month/day group across all runs and tabs."""
    value = _date_value(brief)
    parts = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", value or "")
    if parts is None:
        return
    blob = _blank_text(el)
    year, month, day = map(int, parts.groups())
    date_pattern = rf"{year}年0?{month}月0?{day}日"
    invalid = list(
        re.finditer(r"(?:成立时间|成立日期)\s*[:：]\s*(?P<value>" + date_pattern + r")(?!\d)", blob)
    )
    established = str(getattr(brief, "companyEstablished", "") or "").strip()
    if invalid and not re.fullmatch(date_pattern, established):
        logger.warning("成立时间被误填，已回退")
        if notes is not None and "成立时间 无依据，已留空" not in notes:
            notes.append("成立时间 无依据，已留空")
        for match in reversed(invalid):
            _write_blank_span(el, *match.span("value"), "")
        blob = _blank_text(el)
    pattern = re.compile(
        r"(?<![0-9])(?P<year>[_＿ \t\u3000]*)年(?P<month>[_＿ \t\u3000]*)月"
        r"(?P<day>[_＿ \t\u3000]*)日(?P<tail>[_＿]*)"
    )
    edits = []

    for match in pattern.finditer(blob):
        label = protected_date_label(blob, match.start(), match.end())
        if label:
            warning = f"{label} 无依据，已留空"
            if notes is not None and warning not in notes:
                notes.append(warning)
            continue
        gaps = [match.group(name) for name in ("year", "month", "day")]
        if not any(gaps) and not re.fullmatch(r"(?:日期[:：]?)?年月日", re.sub(r"\s+", "", blob)):
            continue
        for name, number in zip(("year", "month", "day"), parts.groups(), strict=False):
            edits.append((*match.span(name), number))
        if match.group("tail"):
            edits.append((*match.span("tail"), ""))
    for start, end, number in reversed(edits):
        _write_blank_span(el, start, end, number)


_BLANK_CHARS = " _＿\u3000\t"


def _blank_tokens(el):
    """Use one coordinate system for text and tabs; breaks/objects are barriers."""
    walked = 0
    for run in el.iter(qn("w:r")):
        for node in run:
            if node.tag == qn("w:rPr"):
                continue
            text = (
                (node.text or "")
                if node.tag == qn("w:t")
                else ("\t" if node.tag == qn("w:tab") else "\n")
            )
            if text:
                yield run, node, walked, walked + len(text), text
                walked += len(text)


def _blank_text(el) -> str:
    return "".join(token[4] for token in _blank_tokens(el))


def _tab_role(token, blob, tokens):
    """Classify tabs by their position inside a label, slot or field boundary."""
    run, node, start, end, _ = token
    if node.tag != qn("w:tab"):
        return None
    if _run_under(run):
        return "slot"
    previous = next((t for t in reversed(tokens) if t[3] <= start and t[4].strip()), None)
    # A label's literal prefix and suffix may have an alignment tab between
    # them. Unlike a field separator, neither side is an underline slot/value.
    if previous and previous[1].tag == qn("w:t") and not _run_under(previous[0]):
        prefix = previous[4].strip()
        suffix = ""
        for following in tokens:
            if following[2] < end:
                continue
            if following[1].tag != qn("w:t") or _run_under(following[0]):
                break
            suffix += following[4]
            if re.search(r"[:：]", suffix):
                if prefix and not re.search(r"[:：。；;!?！？]", prefix):
                    return "label"
                break
    tail = blob[end:].split("\n", 1)[0].lstrip(" \t\u3000")
    # Tabs embedded in one blank span (or before date-unit glyphs) are slot
    # padding, not a boundary between two labelled columns.
    padding = tail.startswith(("_", "＿")) or bool(
        re.match(r"^[年月日](?:[\d年月日 _＿\t\u3000]|$)", tail)
    )
    return "boundary" if tail and not padding else "slot"


def _layout_tab(token, blob):
    return _tab_role(token, blob, list(_blank_tokens(token[0].getparent()))) in {
        "label",
        "boundary",
    }


def _write_blank_span(el, start: int, end: int, value: str) -> None:
    """Write in the original underline run; retain layout tabs and fixed labels."""
    if value is None:
        return
    tokens = list(_blank_tokens(el))
    blob = "".join(t[4] for t in tokens)

    def blank_at(index):
        if blob[index] not in _BLANK_CHARS:
            return False
        return blob[index] != "\t" or any(
            t[2] <= index < t[3] and not _layout_tab(t, blob) for t in tokens
        )

    while start > 0 and blank_at(start - 1):
        start -= 1
    while end < len(blob) and blank_at(end):
        end += 1
    while start < end and blob[start] == "\t" and not blank_at(start):
        start += 1
    while end > start and blob[end - 1] == "\t" and not blank_at(end - 1):
        end -= 1
    # A plain tab separates fields/columns. An underlined tab is the blank
    # itself, and is replaced with the value rather than retained beside it.
    selected = [t for t in tokens if t[2] < end and t[3] > start and not _layout_tab(t, blob)]
    if start == end:
        selected = [t for t in tokens if t[2] <= start < t[3]][:1]
    if any(t[1].tag not in {qn("w:t"), qn("w:tab")} for t in selected):
        return
    raw_blank = blob[start:end]
    after = blob[end:]
    # An underline tab can also advance the following label to its original
    # column. Retain that existing tab as non-underlined layout, not a new tab
    # or an empty underline beside the value. Hint text is not layout padding.
    # A fixed label may be split across several runs. Inspect its original blob
    # coordinates, before mutation (the next value may already be filled).
    fixed_parts = []
    filled_sizes = getattr(el.getroottree().getroot(), "_original_fill_sizes", {})
    for run, node, a, b, text in tokens:
        if b <= end:
            continue
        if node.tag == qn("w:tab") and _tab_role((run, node, a, b, text), blob, tokens) == "label":
            fixed_parts.append(" ")
            continue
        if node.tag != qn("w:t"):
            break
        part = text[max(0, end - a) :]
        if run in filled_sizes:
            break
        fixed_parts.append(part)
        if re.search(r"[:：]", part):
            break
    fixed_label = "".join(fixed_parts).strip()
    tab_defs = el.findall("w:pPr/w:tabs/w:tab", el.nsmap)
    column_boundary = (
        any(tab.get(qn("w:val"), "left") != "clear" for tab in tab_defs)
        and bool(fixed_label)
        and not fixed_label.startswith(("(", "（", "[", "【", "{"))
        and bool(re.search(r"[:：]", fixed_label))
    )
    alignment = after.startswith("\t") or column_boundary
    saved_tabs = [t[1] for t in selected if t[1].tag == qn("w:tab") and _run_under(t[0])]
    if not raw_blank or re.sub(r"[ _＿\u3000\t]", "", raw_blank) or not alignment:
        saved_tabs = []
    elif column_boundary:
        # One dual-purpose tab restores the next column. Other blank tabs are
        # underline padding, not additional column jumps.
        saved_tabs = saved_tabs[-1:]
    boundary_wrap = False
    if saved_tabs and column_boundary:
        x, advance, line_edge = _fill_line_cursor(el, [t for t in tokens if t[3] <= start])
        label_half = _fill_font_half(saved_tabs[-1].getparent(), el)
        label_width = _vis_width(fixed_label) * label_half * 5
        boundary_wrap = advance(x) + label_width > line_edge
    host = next((t[0] for t in selected if _run_under(t[0])), selected[0][0] if selected else None)
    if host is None:
        last = next(reversed(list(el.iter(qn("w:r")))), None)
        if last is not None and value:
            host = OxmlElement("w:r")
            rpr = last.find(qn("w:rPr"))
            if rpr is not None:
                host.append(deepcopy(rpr))
            _set_run_text(host, value.strip())
            last.addnext(host)
            _fit_filled_run(el, host)
        return
    # Split only substantive prefix/suffix content that shares the host run.
    # The original run remains the value's physical anchor and keeps its rPr.
    owned = [t for t in tokens if t[0] is host]
    for left in (True, False):
        piece = OxmlElement("w:r")
        rpr = host.find(qn("w:rPr"))
        if rpr is not None:
            piece.append(deepcopy(rpr))
        for _, node, a, _b, text in owned:
            part = text[: max(0, start - a)] if left else text[max(0, end - a) :]
            # Full tabs/breaks outside the blank retain their original OOXML.
            if part:
                clone = deepcopy(node)
                if clone.tag == qn("w:t"):
                    clone.text = part
                    clone.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                piece.append(clone)
        if len(piece) > (1 if piece.find(qn("w:rPr")) is not None else 0):
            if left:
                host.addprevious(piece)
            else:
                host.addnext(piece)
    for run, node, a, _, text in selected:
        if run is host:
            continue
        if node.tag == qn("w:tab"):
            run.remove(node)
        else:
            node.text = text[: max(0, start - a)] + text[max(0, end - a) :]
    for child in list(host):
        if child.tag != qn("w:rPr"):
            host.remove(child)
    blank = "".join(c for c in blob[start:end] if c in _BLANK_CHARS)
    if blank:
        rpr = host.find(qn("w:rPr"))
        if rpr is None:
            rpr = OxmlElement("w:rPr")
            host.insert(0, rpr)
        if not _run_under(host):
            underline = rpr.find(qn("w:u"))
            if underline is None:
                underline = OxmlElement("w:u")
                rpr.append(underline)
            underline.set(qn("w:val"), "single")
        for fit in list(rpr.findall(qn("w:fitText"))):
            rpr.remove(fit)
    _set_run_text(host, value.strip())
    for run in {t[0] for t in selected} - {host}:
        if all(
            child.tag == qn("w:rPr") or (child.tag == qn("w:t") and not child.text) for child in run
        ):
            run.getparent().remove(run)
    # Repair the legacy shape: empty underlined run + separately appended value.
    following = host.getnext()
    if blank and value and following is not None and following.tag == qn("w:r"):
        existing = _run_text(following).strip()
        suffix = (
            existing[len(value.strip()) :].strip() if existing.startswith(value.strip()) else ""
        )
        if (
            suffix
            and re.fullmatch(r"[（(](?:盖单位(?:公)?章|盖章|签字(?:或盖章)?|签章)[）)]", suffix)
            and all(child.tag in {qn("w:rPr"), qn("w:t")} for child in following)
        ):
            _set_run_text(following, suffix)
        if _run_text(following).strip() == value.strip() and all(
            child.tag in {qn("w:rPr"), qn("w:t")} for child in following
        ):
            following.getparent().remove(following)
            following = host.getnext()
            while following is not None and following.tag == qn("w:r") and _run_under(following):
                if any(
                    child.tag not in {qn("w:rPr"), qn("w:t"), qn("w:tab")} for child in following
                ):
                    break
                if re.sub(r"[\s_＿]", "", _run_text(following)):
                    break
                extra = following
                following = following.getnext()
                extra.getparent().remove(extra)
    if not value:
        host.getparent().remove(host)
    else:
        if saved_tabs:
            carrier = OxmlElement("w:r")
            rpr = deepcopy(host.find(qn("w:rPr")))
            if rpr is None:
                rpr = OxmlElement("w:rPr")
            underline = rpr.find(qn("w:u"))
            if underline is None:
                underline = OxmlElement("w:u")
                rpr.append(underline)
            underline.set(qn("w:val"), "none")
            carrier.append(rpr)
            carrier._fill_alignment_carrier = True
            carrier._fill_layout_boundary = bool(column_boundary)
            if boundary_wrap:
                # The source tab leaves no room for the complete next label.
                # Restore its natural next-line position, rather than letting
                # Word wrap the tab itself and advance a second time there.
                carrier.append(OxmlElement("w:br"))
            else:
                for tab in saved_tabs:
                    carrier.append(tab)
            host.addnext(carrier)
        _fit_filled_run(el, host)


def _fill_font_half(run, para):
    for source in [run, para.find(qn("w:pPr"))]:
        size = source.find("w:rPr/w:sz", source.nsmap) if source is not None else None
        if size is not None and size.get(qn("w:val"), "").isdigit():
            return int(size.get(qn("w:val")))
    styles = getattr(para.getroottree().getroot(), "_fill_styles", None)
    if styles is not None:
        references = [
            ref
            for ref in (
                run.find("w:rPr/w:rStyle", run.nsmap),
                para.find("w:pPr/w:pStyle", para.nsmap),
            )
            if ref is not None
        ]
        for reference in references + [None]:
            key = reference.get(qn("w:val")) if reference is not None else "Normal"
            visited = set()
            while key and key not in visited:
                visited.add(key)
                style = next(
                    (s for s in styles.findall(qn("w:style")) if s.get(qn("w:styleId")) == key),
                    None,
                )
                if style is None:
                    break
                size = style.find("w:rPr/w:sz", style.nsmap)
                if size is not None and size.get(qn("w:val"), "").isdigit():
                    return int(size.get(qn("w:val")))
                parent = style.find(qn("w:basedOn"))
                key = parent.get(qn("w:val")) if parent is not None else ""
        size = styles.find("w:docDefaults/w:rPrDefault/w:rPr/w:sz", styles.nsmap)
        if size is not None and size.get(qn("w:val"), "").isdigit():
            return int(size.get(qn("w:val")))
    for source in para.findall(qn("w:r")):
        size = source.find("w:rPr/w:sz", source.nsmap)
        if size is not None and size.get(qn("w:val"), "").isdigit():
            return int(size.get(qn("w:val")))
    return 24


def _fill_line_width(el):
    body = next(el.iterancestors(qn("w:body")), None)
    section = body.find(qn("w:sectPr")) if body is not None else None
    block = el
    while block.getparent() is not None and block.getparent() is not body:
        block = block.getparent()
    if body is not None:
        for sibling in list(body)[list(body).index(block) :]:
            boundary = sibling.find("w:pPr/w:sectPr", sibling.nsmap)
            if boundary is not None:
                section = boundary
                break
    width = 9000
    if section is not None:
        size, margin = section.find(qn("w:pgSz")), section.find(qn("w:pgMar"))
        if size is not None and margin is not None:
            width = int(size.get(qn("w:w"), "11906")) - sum(
                int(margin.get(qn("w:" + name), "0")) for name in ("left", "right")
            )
    cell = next(el.iterancestors(qn("w:tc")), None)
    if cell is not None:
        size = cell.find("w:tcPr/w:tcW", cell.nsmap)
        if size is not None and size.get(qn("w:type"), "dxa") == "dxa":
            width = min(width, int(size.get(qn("w:w"), "9000"))) - 216
    indent = el.find("w:pPr/w:ind", el.nsmap)
    if indent is not None:
        width -= sum(int(indent.get(qn("w:" + name), "0")) for name in ("left", "right"))
    return max(20, width)


def _fill_line_cursor(el, tokens, *, wrap=True):
    """Shared tab stops and natural-wrap budget in paragraph coordinates."""
    indent = el.find("w:pPr/w:ind", el.nsmap)
    left = int(indent.get(qn("w:left"), "0")) if indent is not None else 0
    first = (
        (int(indent.get(qn("w:firstLine"), "0")) - int(indent.get(qn("w:hanging"), "0")))
        if indent is not None
        else 0
    )
    tabs = sorted(
        int(tab.get(qn("w:pos"), "0")) - left
        for tab in el.findall("w:pPr/w:tabs/w:tab", el.nsmap)
        if tab.get(qn("w:val"), "left") != "clear"
    )

    def advance(x):
        return next(
            (stop for stop in tabs if stop > x + 1), (int(x + left) // 720 + 1) * 720 - left
        )

    line_edge = _fill_line_width(el)
    x = float(first)
    for run, node, _, _, text in tokens:
        if node.tag == qn("w:tab"):
            x = advance(x)
            if wrap and x > line_edge:
                x = 0.0
        elif node.tag == qn("w:t"):
            width = _vis_width(text) * _fill_font_half(run, el) * 5
            if wrap and x + width > line_edge:
                x = 0.0
            x += width
            if wrap and x > line_edge:
                x = (x - 1) % line_edge + 1
        else:
            x = 0.0
    return x, advance, line_edge


def _protect_following_form_label(el, filled):
    """Keep a fixed field label after a parenthetical suffix on one line."""
    tokens = list(_blank_tokens(el))
    following = []
    passed = False
    for token in tokens:
        run, node, _, _, text = token
        if run is filled:
            passed = True
            continue
        if not passed:
            continue
        if node.tag != qn("w:t") or _run_under(run):
            break
        following.append(token)
    if not following:
        return False
    text = "".join(t[4] for t in following)
    match = re.fullmatch(r"\s*[（(][^（）()\n]*[）)]\s*(?P<label>[^:：\n\t]+[:：])", text)
    if not match:
        return False
    start = following[0][2] + match.start("label")
    prefix = [
        (r, n, a, min(b, start), s[: max(0, start - a)]) for r, n, a, b, s in tokens if a < start
    ]
    x, _, edge = _fill_line_cursor(el, prefix, wrap=False)
    width = sum(
        _vis_width(s[max(0, start - a) :]) * _fill_font_half(r, el) * 5
        for r, _, a, b, s in following
        if b > start
    )
    if x + width <= edge:
        return False
    run, node, a, _, part = next(t for t in following if t[2] <= start < t[3])
    cut = start - a
    # A stamp and the next label may share a single source run. Split only at
    # their structural boundary, keeping every fixed glyph and its rPr.
    if cut or any(c.tag != qn("w:rPr") for c in list(run)[: list(run).index(node)]):
        tail = OxmlElement("w:r")
        if run.find(qn("w:rPr")) is not None:
            tail.append(deepcopy(run.find(qn("w:rPr"))))
        remainder = deepcopy(node)
        remainder.text = part[cut:]
        remainder.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        tail.append(remainder)
        for child in list(run)[list(run).index(node) + 1 :]:
            tail.append(child)
        node.text = part[:cut]
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        run.addnext(tail)
        run = tail
    separator = OxmlElement("w:r")
    if run.find(qn("w:rPr")) is not None:
        separator.append(deepcopy(run.find(qn("w:rPr"))))
    separator.append(OxmlElement("w:br"))
    run.addprevious(separator)
    return True


def _fit_filled_run(el, filled):
    """Use readable type, then remaining line width and natural wrapping."""
    tokens = list(_blank_tokens(el))
    index = next((i for i, t in enumerate(tokens) if t[0] is filled), None)
    if index is None:
        return
    root = el.getroottree().getroot()
    original_sizes = getattr(root, "_original_fill_sizes", None)
    if original_sizes is None:
        original_sizes = {}
        root._original_fill_sizes = original_sizes
    half = max(2, original_sizes.setdefault(filled, _fill_font_half(filled, el)))
    lower = max(18, ceil(half * 0.75))
    x, advance, line_edge = _fill_line_cursor(el, tokens[:index])
    suffix = 0.0
    edge = line_edge
    for run, node, _, _, text in tokens[index + 1 :]:
        if run is filled:
            continue
        if node.tag == qn("w:tab"):
            edge = min(edge, advance(x))
            break
        if node.tag != qn("w:t"):
            break
        suffix += _vis_width(text) * _fill_font_half(run, el) * 5
    needed = _vis_width(_run_text(filled)) * half * 5
    room = max(10, edge - x - suffix - 40)
    if needed <= 0:
        return
    size = max(lower, min(max(half, lower), int(half * room / needed)))
    if needed * size / half > room:
        # Recycled underline tabs are padding, not another labelled column.
        # Remove only this renderer's adjacent carrier; original layout tabs
        # and their tab-stop definitions stay intact.
        following = filled.getnext()
        if (
            following is not None
            and getattr(following, "_fill_alignment_carrier", False)
            and not getattr(following, "_fill_layout_boundary", False)
        ):
            following.getparent().remove(following)
            _fit_filled_run(el, filled)
            return
        wide_room = max(10, line_edge - x - suffix - 40)
        size = max(lower, min(max(half, lower), int(half * wide_room / needed)))
        # OOXML has paragraph-level word wrapping, not a per-run wrap flag.
        # Enable it only for an overflowing value, without inserting text,
        # line breaks, page breaks or changing the labels' font sizes.
        if needed * size / half > room:
            props = el.get_or_add_pPr()
            wrap = props.find(qn("w:wordWrap"))
            if wrap is None:
                wrap = OxmlElement("w:wordWrap")
                props.append(wrap)
            wrap.set(qn("w:val"), "1")
    rpr = filled.get_or_add_rPr()
    for fit in list(rpr.findall(qn("w:fitText"))):
        rpr.remove(fit)
    for name in ("sz", "szCs"):
        node = rpr.find(qn("w:" + name))
        if node is None:
            node = OxmlElement("w:" + name)
            rpr.append(node)
        node.set(qn("w:val"), str(size))
    if _protect_following_form_label(el, filled):
        _fit_filled_run(el, filled)


def _signature_flow_field(el):
    """Recognize signature/contact fields consistently for spacing and flow."""
    if el.tag != qn("w:p"):
        return False
    text = re.sub(r"\s+", "", _el_text(el))
    labelled = re.match(
        r"^(?:投标人(?:名称|或联合体牵头人)?|法定代表人(?:或其?委托代理人)?|委托代理人|地址|网址|电话|传真|邮政编码|邮编|电子邮箱|邮箱|日期|身份证号码)"
        r"(?:[（(](?:盖单位(?:公)?章|盖章|签字(?:或盖章)?)[）)])?[:：]",
        text,
    )
    dated = re.fullmatch(r"(?:日期[:：]?)?\d{4}年\d{1,2}月\d{1,2}日", text)
    return bool(dated or (labelled and "。" not in text))


def _relax_signature_flow(el, doc=None):
    """A signature/contact line may flow naturally; never glue the whole block."""
    if not _signature_flow_field(el):
        return
    props = el.find(qn("w:pPr"))
    direct = props is not None and any(
        props.find(qn("w:" + name)) is not None for name in ("keepLines", "keepNext")
    )
    inherited = False
    if doc is not None:
        from docx.text.paragraph import Paragraph

        style = Paragraph(el, doc._body).style
        while style is not None:
            inherited |= bool(
                style.paragraph_format.keep_together or style.paragraph_format.keep_with_next
            )
            style = style.base_style
    if not direct and not inherited:
        return
    props = el.get_or_add_pPr()
    following = el.getnext()
    suffix = (
        following is not None
        and following.tag == qn("w:p")
        and re.fullmatch(
            r"[（(](?:盖单位(?:公)?章|签字(?:或盖章)?)[）)]",
            re.sub(r"\s+", "", _el_text(following)),
        )
    )
    for name, flag in [("keepLines", False), ("keepNext", bool(suffix))]:
        node = props.find(qn("w:" + name))
        if node is None:
            node = OxmlElement("w:" + name)
            props.append(node)
        node.set(qn("w:val"), "1" if flag else "0")
    if suffix:
        for name in ("keepLines", "keepNext"):
            node = following.get_or_add_pPr().find(qn("w:" + name))
            if node is None:
                node = OxmlElement("w:" + name)
                following.get_or_add_pPr().append(node)
            node.set(qn("w:val"), "0")


def _run_text(run) -> str:
    return "".join(t.text or "" for t in run.findall(qn("w:t")))


def _run_under(run) -> bool:
    rpr = run.find(qn("w:rPr"))
    if rpr is None:
        return False
    underline = rpr.find(qn("w:u"))
    if underline is None:
        return False
    return (underline.get(qn("w:val")) or "single") not in {"none", "0", "false"}


def _set_run_text(run, text: str) -> None:
    nodes = list(run.findall(qn("w:t")))
    if not nodes:
        node = OxmlElement("w:t")
        run.append(node)
        nodes = [node]
    nodes[0].text = text
    if text[:1].isspace() or text[-1:].isspace():
        nodes[0].set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    for extra in nodes[1:]:
        extra.text = ""


def _inline_label_field(label, *, actor=""):
    """Resolve only the local label; aliases are data in the shared field map."""
    label = re.sub(r"\s+", "", label or "").rstrip("：:")
    label = re.sub(_STAMP, "", label)
    if actor and label in _CONTACT_LABELS:
        # BidBrief has no role-specific phone fields. A company phone must not
        # leak into a legal, agent, project-manager, or unknown-person row.
        return ""
    if actor and label in _PERSON_GENERIC_FIELDS:
        return _PERSON_SCOPED_FIELDS.get(actor, {}).get(_PERSON_GENERIC_FIELDS[label], "")
    exact = _LABEL_ATTRS.get(label, "")
    if exact:
        return exact
    # These complete amount labels can follow prose in a letter sentence.
    for field, aliases in _EMBEDDED_LABEL_FIELDS.items():
        if any(label.endswith(alias) for alias in aliases):
            return field
    return ""


def _blank_ranges(el):
    """Separate underline fields at plain layout tabs and paragraph breaks."""
    tokens = list(_blank_tokens(el))
    original = "".join(t[4] for t in tokens)
    blob = "".join("\n" if _layout_tab(token, original) else token[4] for token in tokens)
    return list(re.finditer(r"[ _＿\u3000\t]+", blob))
