"""Slice a chapter with its effective sections, retaining original package parts."""
from copy import deepcopy
from io import BytesIO
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from lxml import etree

from api.services.tenders.slice_rules import format_content_start


def _section(node):
    if node.tag == qn("w:sectPr"):
        return node
    return node.find("w:pPr/w:sectPr", node.nsmap)


def _refs(section):
    return {(ref.tag, ref.get(qn("w:type"))): ref for ref in section
            if ref.tag in (qn("w:headerReference"), qn("w:footerReference"))}


def slice_original(raw, span):
    doc = Document(BytesIO(raw))
    body = doc.element.body
    nodes = list(body)
    if not 0 <= span.start < span.end <= len(nodes):
        raise ValueError("章节边界无效，请核对格式章")
    start = format_content_start(nodes, span.start, span.end)
    inherited = {}
    breaks = []
    terminal = None
    for i, node in enumerate(nodes):
        section = _section(node)
        if section is None:
            continue
        if i < start:
            inherited.update(_refs(section))
        elif i < span.end:
            breaks.append(section)
        else:
            terminal = deepcopy(section)
            break
    # The properties at a section end apply to the preceding content.
    if _section(nodes[span.end-1]) is not None:
        terminal = breaks.pop()
        terminal.getparent().remove(terminal)
    if terminal is None:
        raise ValueError("未找到末节页面设置，请核对原件的分节符")
    first = breaks[0] if breaks else terminal
    active = _refs(first)
    for key, ref in reversed(list(inherited.items())):
        if key not in active:
            first.insert(0, deepcopy(ref))
    for sec in [*breaks, terminal]:
        for ref in _refs(sec).values():
            if ref.get(qn("r:id")) not in doc.part.related_parts:
                raise ValueError("页眉或页脚引用丢失，请核对原件")
    for node in nodes[:start] + nodes[span.end:]:
        body.remove(node)
    body.append(terminal)
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(out, "w") as target:
        for part in original.infolist():
            data = original.read(part)
            if part.filename == "word/document.xml":
                data = etree.tostring(doc.element, encoding="UTF-8", xml_declaration=True, standalone=True)
            target.writestr(part, data)
    return out.getvalue()
