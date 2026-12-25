"""从原件提取资料章节、表格和可用空白边界，并按实际书签核对输出。"""

from __future__ import annotations

import re

from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.word_structure import numbering_info, outline_level

_ITEM = re.compile(r"^\s*(?:[A-Za-z][.．、）)]|\d+[.．、）)]|[（(][一二三四五六七八九十\d]+[）)])")


_ROOT = re.compile(
    r"^\s*(?:第[一二三四五六七八九十百\d]+[章节部分]|[一二三四五六七八九十]+[、．.])"
)


_FORM = re.compile(r"(?:书|函|声明|承诺|协议|合同)\s*$")


_ATTACHMENT_SITE = re.compile(
    r"此处粘[贴帖]|在此粘[贴帖]|附[：:]|(?:应附|须附|需附|后附|提供)[^。\n]{0,100}(?:复印件|扫描件|凭证|清单)"
)


def attachment_anchors(body):
    """Find original attachment instructions, including paragraphs in cells."""
    anchors = []
    for block in body:
        for para in block.iter(qn("w:p")):
            if _ATTACHMENT_SITE.search(_text(para)) or (
                not _text(para).strip() and para.find("w:pPr/w:pBdr", para.nsmap) is not None
            ):
                anchors.append(para)
    return anchors


def section_type(head, body):
    title = _heading_text(head)
    if re.fullmatch(
        r"(?:第[一二三四五六七八九十\d]+章)?(?:投标|响应)文件(?:格式|组成)?(?:目录)?",
        re.sub(r"\s+", "", title),
    ):
        return "A"
    if re.fullmatch(
        r"(?:投标|响应|商务|技术|综合)(?:文件|标)(?:[（(].*[）)])?|封面", re.sub(r"\s+", "", title)
    ):
        return "A"
    # Document-composition lists describe the submitted package, not a place
    # where scans should be inserted. Pure letters always take precedence.
    if re.search(r"投标函|响应函|承诺[书函]|合同.*响应书|声明[书函]", title):
        return "A"
    anchors = attachment_anchors(body)
    proof_document = bool(re.search(r"身份证明|授权委托|保证金|已标价.*清单", title))
    if proof_document or (anchors and is_form(head, body)):
        return "B"
    if is_form(head, body):
        return "A"
    return "C"


def is_form(head, body):
    title = _heading_text(head).strip()
    return bool(_FORM.search(title))


def _text(el):
    return "".join(t.text or "" for t in el.iter(qn("w:t")))


def _heading_text(el):
    """A floating table inside a paragraph is not part of its heading text."""
    return "".join(
        t.text or "" for t in el.iter(qn("w:t")) if next(t.iterancestors(qn("w:tbl")), None) is None
    ).strip()


def _key(value):
    value = re.sub(r"\s+", "", value or "")
    return re.sub(
        r"^(?:第[一二三四五六七八九十百\d]+[章节部分]|[（(][一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十]+[、．.]|[0-9]+[.．、）)]|[A-Za-z][.．、）)])",
        "",
        value,
    ).strip("、，,:：")


def sections(doc, excluded, *, read_numbering=numbering_info):
    """根据原件编号和样式分组，保留物理节点供本轮资料定位。"""
    from api.services.tenders.directory_guard import directory_blocks

    excluded = set(excluded) | directory_blocks(doc)
    groups = []
    current = None
    style_cache = {}
    structure = {}
    for el in list(doc.element.body):
        if el in excluded:
            current = None
            continue
        if el.tag == qn("w:sectPr"):
            continue
        text = _heading_text(el)
        rank, info = 0, None
        if el.tag == qn("w:p"):
            signature = tuple(
                str(el.find(path, el.nsmap).xml) if el.find(path, el.nsmap) is not None else ""
                for path in ("w:pPr/w:pStyle", "w:pPr/w:numPr", "w:pPr/w:outlineLvl")
            )
            if signature not in style_cache:
                style_cache[signature] = (outline_level(doc, el), read_numbering(doc, el))
            rank, info = style_cache[signature]
            structure[el] = (rank, info)
        # Alphabetic lists remain children even when Word gives them Heading 1
        # or restarts their own numbering definition at ilvl=0.
        if current is not None and (
            re.match(r"^\s*[A-Za-z][.．、）)]", text)
            or (info and info[2] in {"upperLetter", "lowerLetter"})
        ):
            current[1].append(el)
            continue
        # Numbering definitions outrank stale Word outline styles (real source
        # chapters can all have Heading 6). Parenthesized Chinese lists are
        # physical form subsections, unlike decimal clauses inside a letter.
        numbered_heading = bool(
            info
            and info[2].startswith(("chinese", "ideograph"))
            and len(text) < 100
            and not re.search(r"[。；;]", text)
        )
        if numbered_heading:
            rank = info[-1]
        elif el.tag == qn("w:p") and not info and not re.search(r"[。；;]", text):
            # 部分原件仅保留段落层级，缺失列表编号定义。
            level = el.find("w:pPr/w:numPr/w:ilvl", el.nsmap)
            if level is not None and level.getparent().find(qn("w:numId")) is None:
                rank = level.val + 1
        manual_sub = bool(
            re.match(r"^\s*[（(][一二三四五六七八九十]+[）)]", text)
            and len(text) < 100
            and not re.search(r"[。；;]", text)
        )
        heading = el.tag == qn("w:p") and (
            text == "其他资料（待核对归属）"
            or numbered_heading
            or manual_sub
            or rank
            or (_ROOT.match(text) and len(text) < 100)
        )
        if heading and text and len(text) < 100:
            current = [el, [el] if next(el.iter(qn("w:tbl")), None) is not None else [], rank or 1]
            groups.append(current)
        elif current is not None:
            current[1].append(el)
    doc._element._material_structure = structure
    return groups


def _sentence_boundary(anchor, body):
    """Advance over continued prose, never over another independent list item."""
    if anchor not in body:
        return anchor
    index = body.index(anchor)
    while index + 1 < len(body) and anchor.tag == qn("w:p"):
        current = _text(anchor).rstrip()
        following = body[index + 1]
        value = _text(following).lstrip()
        if not value and following.tag == qn("w:p"):
            page_before = following.find("w:pPr/w:pageBreakBefore", following.nsmap)
            if (
                next(following.iter(qn("w:sectPr")), None) is not None
                or any(br.get(qn("w:type")) == "page" for br in following.iter(qn("w:br")))
                or (
                    page_before is not None
                    and page_before.get(qn("w:val"), "1") not in {"0", "false", "off"}
                )
            ):
                break
            index += 1
            anchor = following
            continue
        if re.search(r'[。；！？;!?][”"）)]?$', current) or following.tag != qn("w:p"):
            break
        if _ITEM.match(value) or _ROOT.match(value):
            break
        continuation = bool(
            re.match(r"^(?:的|和|或|及|与|并|且|而|以及|同时|因此|其中|，|,|[a-z])", value)
        )
        if not continuation:
            break
        index += 1
        anchor = following
    return anchor


_SLOT_GAP_STYLE = "TenderAttachmentGap"


def _para_text(el) -> str:
    return "".join(node.text or "" for node in el.iter(qn("w:t")))


def _body_block(anchor):
    """单元格、表格行或文本框内的锚点必须提升到正文直属块。"""
    while anchor.getparent() is not None and anchor.getparent().tag != qn("w:body"):
        anchor = anchor.getparent()
    return anchor


def _is_slot_gap(el) -> bool:
    if el is None or el.tag != qn("w:p"):
        return False
    style = el.find("w:pPr/w:pStyle", el.nsmap)
    return style is not None and style.get(qn("w:val")) == _SLOT_GAP_STYLE


def _slot_blank(doc, node):
    """Only reuse genuine body whitespace, never source anchors or boundaries."""
    if node.tag != qn("w:p") or _para_text(node).strip() or _is_slot_gap(node):
        return False
    protected = (
        "drawing",
        "pict",
        "object",
        "tbl",
        "sectPr",
        "br",
        "lastRenderedPageBreak",
        "bookmarkStart",
        "bookmarkEnd",
        "fldChar",
        "instrText",
        "sdt",
        "pBdr",
        "numPr",
        "framePr",
    )
    if any(next(node.iter(qn("w:" + name)), None) is not None for name in protected):
        return False
    # Textless is not necessarily empty: symbols, footnote references and
    # review/permission anchors are source content too.
    if any(child.tag not in {qn("w:pPr"), qn("w:r")} for child in node):
        return False
    if any(
        child.tag not in {qn("w:rPr"), qn("w:t"), qn("w:tab")}
        for run in node.findall(qn("w:r"))
        for child in run
    ):
        return False

    if outline_level(doc, node):
        return False
    para = Paragraph(node, doc._body)
    style = para.style
    while style is not None:
        if style.paragraph_format.page_break_before:
            return False
        style = style.base_style
    return not para.paragraph_format.page_break_before


def material_output_coverage(doc, demand_owners):
    """Count actual rendered outcomes, never catalog availability as output."""
    import hashlib
    from collections import Counter

    names = Counter(
        mark.get(qn("w:name"), "") for mark in doc.element.body.iter(qn("w:bookmarkStart"))
    )
    from api.services.tenders.format_index import toc_block_ids

    physical = Counter()
    planned = next((p for p in demand_owners.values() if isinstance(p, dict)), None)
    if planned is not None:
        heads = planned["section_heads"]
        chapter = ""
        for block in doc.element.body:
            if block in heads:
                chapter = _key(heads[block])
            for mark in block.iter(qn("w:bookmarkStart")):
                physical[(mark.get(qn("w:name"), ""), chapter)] += 1
    else:
        for head, body, _ in sections(doc, set(toc_block_ids(doc))):
            for block in body:
                for mark in block.iter(qn("w:bookmarkStart")):
                    physical[(mark.get(qn("w:name"), ""), _key(_heading_text(head)))] += 1
    rows = []
    for key, chapter in demand_owners.items():
        chapter = chapter["chapter"] if isinstance(chapter, dict) else chapter
        prefix = "result_" + hashlib.sha256(key.encode()).hexdigest()[:20]
        output_names = [prefix + "_img", prefix + "_box"]
        count = sum(physical[(name, _key(chapter))] for name in output_names)
        occurrences = sum(names[name] for name in output_names)
        rows.append(
            {
                "key": key,
                "chapter": chapter,
                "count": count,
                "occurrences": occurrences,
                "img": names[prefix + "_img"],
                "box": names[prefix + "_box"],
                "wrong_chapter": occurrences - count,
            }
        )
    chapters = {}
    for row in rows:
        chapter = chapters.setdefault(row["chapter"], {"expected": 0, "outputs": 0})
        chapter["expected"] += 1
        chapter["outputs"] += row["count"]
    return {
        "expected": len(rows),
        "outputs": sum(row["count"] for row in rows),
        "unmet": sum(row["count"] == 0 for row in rows),
        "duplicates": sum(row["occurrences"] > 1 for row in rows),
        "wrong_chapter": sum(row["wrong_chapter"] for row in rows),
        "chapters": chapters,
        "rows": rows,
    }
