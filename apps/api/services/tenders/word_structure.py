"""Resolve Word structure from actual style/numbering definitions, not style IDs."""

from __future__ import annotations

import re

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

_INLINE_TEXT = {qn("w:tab"): "\t", qn("w:br"): "\n", qn("w:cr"): "\n"}


def inline_nodes(paragraph: Paragraph) -> list[tuple]:
    """按可见顺序返回文字、换行与制表符，替换时使用同一套字符偏移。"""
    nodes = paragraph._p.xpath(
        "./w:r/* | ./w:hyperlink/w:r/* | ./w:sdt/w:sdtContent/w:r/*"
        " | ./w:ins/w:r/* | ./w:smartTag/w:r/*"
    )
    return [
        (node, (node.text or "") if node.tag == qn("w:t") else _INLINE_TEXT[node.tag])
        for node in nodes if node.tag == qn("w:t") or node.tag in _INLINE_TEXT
    ]


def replace_inline_span(paragraph: Paragraph, start: int, end: int, replacement: str) -> None:
    """仅替换命中范围内的文字和制表符，保留两侧的格式与超链接。"""
    offset = 0
    for node, original in inline_nodes(paragraph):
        limit = offset + len(original)
        if start < limit and end > offset:
            value = original[:max(start - offset, 0)]
            if offset <= start:
                value += replacement
            value += original[max(end - offset, 0):]
            for index, part in enumerate(value.split("\t")):
                if index:
                    node.addprevious(OxmlElement("w:tab"))
                if part:
                    text_node = OxmlElement("w:t")
                    text_node.text = part
                    if part != part.strip():
                        text_node.set(qn("xml:space"), "preserve")
                    node.addprevious(text_node)
            node.getparent().remove(node)
        if limit >= end:
            break
        offset = limit


def outline_level(doc, el):
    direct = el.find("w:pPr/w:outlineLvl", el.nsmap)
    if direct is not None:
        value = int(direct.get(qn("w:val"), "9"))
        return value + 1 if value < 9 else 0
    style = Paragraph(el, doc).style
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        value = style.element.find("w:pPr/w:outlineLvl", style.element.nsmap)
        if value is not None:
            rank = int(value.get(qn("w:val"), "9"))
            return rank + 1 if rank < 9 else 0
        match = re.fullmatch(r"(?:Heading|标题)\s*(\d+)", style.name, re.I)
        if match:
            return int(match.group(1))
        style = style.base_style
    return 0


def numbering_info(doc, el):
    properties = el.find("w:pPr/w:numPr", el.nsmap)
    if properties is None:
        style = Paragraph(el, doc).style
        seen = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            properties = style.element.find("w:pPr/w:numPr", style.element.nsmap)
            if properties is not None:
                break
            style = style.base_style
    if properties is None:
        return None
    ident = properties.find(qn("w:numId"))
    if ident is None or ident.get(qn("w:val")) == "0":
        return None
    num_id = ident.get(qn("w:val"))
    level = properties.find(qn("w:ilvl"))
    level = int(level.get(qn("w:val"), "0")) if level is not None else 0
    root = doc.part.numbering_part.element
    number = root.find(f'w:num[@w:numId="{num_id}"]', root.nsmap)
    if number is None:
        return None
    abstract = number.find(qn("w:abstractNumId"))
    if abstract is None:
        return None
    abstract = root.find(
        f'w:abstractNum[@w:abstractNumId="{abstract.get(qn("w:val"))}"]', root.nsmap
    )
    if abstract is None:
        return None
    definition = abstract.find(f'w:lvl[@w:ilvl="{level}"]', root.nsmap)
    override = number.find(f'w:lvlOverride[@w:ilvl="{level}"]', root.nsmap)
    if override is not None and override.find(qn("w:lvl")) is not None:
        definition = override.find(qn("w:lvl"))
    if definition is None:
        return None

    def value(name, default):
        node = definition.find(qn("w:" + name))
        return node.get(qn("w:val"), default) if node is not None else default

    start = int(value("start", "1"))
    if override is not None:
        start_override = override.find(qn("w:startOverride"))
        if start_override is not None:
            start = int(start_override.get(qn("w:val"), str(start)))
    fmt = value("numFmt", "decimal")
    text = value("lvlText", f"%{level + 1}.")
    # Independent child lists often have ilvl=0 too; '(一)' is not a level-1 root.
    rank = level + 1
    if level == 0 and re.match(r"^[（(]", text):
        rank = 2
    return num_id, level, fmt, text, start, min(4, rank)


def _number(value, fmt):
    if fmt.startswith("chineseCounting") or fmt in {
        "ideographTraditional",
        "ideographLegalTraditional",
    }:
        digits = "零一二三四五六七八九"
        if value < 10:
            return digits[value]
        if value < 100:
            tens, units = divmod(value, 10)
            return (digits[tens] if tens > 1 else "") + "十" + (digits[units] if units else "")
    if fmt in {"upperLetter", "lowerLetter"} and 1 <= value <= 26:
        return chr((65 if fmt == "upperLetter" else 97) + value - 1)
    return str(value)


def numbering_labels(doc, paragraphs, *, toc=False):
    counters = {}
    toc_counters = {}
    result = {}
    for el in paragraphs:
        if el.tag != qn("w:p"):
            continue
        info = numbering_info(doc, el)
        if info is None:
            continue
        ident, level, fmt, pattern, start, rank = info
        if toc:
            toc_counters[rank] = toc_counters.get(rank, start-1) + 1
            for deeper in [key for key in toc_counters if key > rank]:
                del toc_counters[deeper]
            offset = rank - level - 1
            label = re.sub(r'%(\d+)', lambda m: _number(
                toc_counters.get(int(m.group(1)) + offset, 1), fmt), pattern)
            result[el] = (label, rank)
            continue
        own = counters.setdefault(ident, {})
        own[level] = own.get(level, start - 1) + 1
        for deeper in [key for key in own if key > level]:
            del own[deeper]
        label = re.sub(
            r"%(\d+)",
            lambda m, counts=own, kind=fmt: _number(counts.get(int(m.group(1)) - 1, 1), kind),
            pattern,
        )
        result[el] = (label, rank)
    return result


def _title_style_name(name: str | None) -> bool:
    compact = re.sub(r"\s+", "", (name or "")).casefold()
    return compact in {
        *(f"heading{i}" for i in range(1, 10)),
        *(f"标题{i}" for i in range(1, 10)),
        "title", "subtitle", "标题", "副标题",
    }


def is_word_heading(doc: Document, paragraph: Paragraph) -> bool:
    """Recognize named title styles and heading levels defined in the source Word."""
    return _title_style_name(paragraph.style.name) or bool(outline_level(doc, paragraph._p))


def _styled_p(text: str, *, size_pt: float, bold: bool = False, center: bool = False) -> object:
    p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    p.append(ppr)
    if center:
        jc = OxmlElement("w:jc")
        jc.set(qn("w:val"), "center")
        ppr.append(jc)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    if bold:
        rpr.append(OxmlElement("w:b"))
        rpr.append(OxmlElement("w:bCs"))
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(int(size_pt * 2)))
    rpr.append(sz)
    sz_cs = OxmlElement("w:szCs")
    sz_cs.set(qn("w:val"), str(int(size_pt * 2)))
    rpr.append(sz_cs)
    fonts = OxmlElement("w:rFonts")
    fonts.set(qn("w:ascii"), "宋体")
    fonts.set(qn("w:hAnsi"), "宋体")
    fonts.set(qn("w:eastAsia"), "宋体")
    rpr.append(fonts)
    run.append(rpr)
    node = OxmlElement("w:t")
    node.text = text
    run.append(node)
    p.append(run)
    return p
