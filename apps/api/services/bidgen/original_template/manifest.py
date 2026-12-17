"""One source of truth for ranges. Indices address direct w:body children, end exclusive."""
from dataclasses import dataclass
import re

from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.native_format import _directory_entry
from api.services.tenders.slice_rules import is_format_start

_PREFIX = re.compile(r"^(?:第[一二三四五六七八九十百\d]+(部分|章节|章|卷|节)|"
                     r"(附件|附录)[一二三四五六七八九十百\dA-Z]*|[一二三四五六七八九十\d]+[、.．])[:：、.．-]?")
_FORMAT = re.compile(r"(商务|技术|报价|价格)?(?:标|标书|投标文件|响应文件|投标书|文件)?"
                     r"(?:组成及格式|编制格式|参考格式|格式及要求|格式|编制示范文本|格式及附件|格式要求)")
_EVIDENCE = re.compile(r"投标函|授权委托书|报价表|签字|盖章|签章|投标人|自拟|施工组织|_{2,}|表单")


@dataclass(frozen=True)
class Chapter:
    title: str
    group: str
    start: int
    end: int

    def source(self, path, count):
        return path if count == 1 else f"{path} · {self.title}（第{self.start+1}块）"


def group_for(title):
    compact = re.sub(r"\s+", "", title)
    name = _PREFIX.sub("", compact)
    match = _FORMAT.fullmatch(name)
    if match and match[1]:
        return ("报价" if match[1] == "价格" else match[1]) + "标格式"
    if is_format_start(name) or (match and name.startswith(("投标", "响应"))):
        return "投标文件格式章"
    return ""


def _level(node):
    outline = node.find("w:pPr/w:outlineLvl", node.nsmap)
    if outline is not None:
        return int(outline.get(qn("w:val"), "9")) + 1
    style = node.find("w:pPr/w:pStyle", node.nsmap)
    if style is not None and (m := re.fullmatch(r"(?:heading|标题)\s*(\d)", style.get(qn("w:val"), ""), re.I)):
        return int(m[1])
    return 0


def discover(doc):
    nodes = list(doc.element.body)
    headings = []
    for i, node in enumerate(nodes):
        if node.tag != qn("w:p"):
            continue
        title = Paragraph(node, doc).text.strip()
        compact = re.sub(r"\s+", "", title)
        if not compact or len(compact) > 65 or re.search("[。；;]", compact):
            continue
        prefix = _PREFIX.match(compact)
        level = _level(node)
        group = group_for(title)
        if not (group or level or prefix) or _directory_entry(node):
            continue
        unit = (prefix[1] or prefix[2]) if prefix else ""
        headings.append((i, title, group, unit, level))
    ranges = []
    for k, (i, title, group, unit, level) in enumerate(headings):
        if not group or (ranges and i < ranges[-1].end):
            continue
        end = len(nodes) - int(nodes[-1].tag == qn("w:sectPr"))
        for pos, _, other, kind, depth in headings[k+1:]:
            if level and depth and depth > level:
                continue
            if other or (level and depth and depth <= level) or (
                    kind and (kind == unit or kind in ("章", "卷", "部分", "章节"))):
                end = pos
                break
        # A lone TOC entry or prose reference must never become an assembly source.
        content = nodes[i+1:end]
        if any(next(n.iter(qn("w:tbl")), None) is not None or
               _EVIDENCE.search("".join(t.text or "" for t in n.iter(qn("w:t")))) for n in content):
            ranges.append(Chapter(title, group, i, end))
    return ranges
