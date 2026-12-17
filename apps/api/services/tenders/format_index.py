"""识别原件格式章、封面、目录与正文标题。只读 Word 节点，不依赖组卷和附件写入。"""

from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.form_blanks import _el_text

_ITEM_PREFIX = re.compile(
    r"^(?:"
    r"附(?:件)?[（(]?[一二三四五六七八九十0-9]+[)）]?"
    r"|[（(][一二三四五六七八九十0-9]+[)）]"
    r"|[一二三四五六七八九十]{1,2}、"
    r"|[0-9]{1,2}[.．、]"
    r")[、.．:：\s]*"
)


def toc_title_key(text: str) -> str:
    """仅供目录与正文对齐；不改显示标题、分类或层级。"""
    title = _ITEM_PREFIX.sub("", (text or "").strip())
    key = re.sub(r"[\s、，,：:／/|｜]+", "", title)
    if re.fullmatch(r"(?:技术(?:和|与|及)?商务|商务(?:和|与|及)?技术)(?:差异|偏差|偏离)表", key):
        return "商务和技术偏差表"
    return key


def word_format_section(path: Path, *, include_table_text: bool = True) -> tuple[str, str]:
    """Read the real body heading (including Heading 3), excluding directory links."""
    from api.services.tenders.slice_rules import is_format_end, is_format_start

    if not path.is_file():
        return "", ""
    doc = Document(path)
    children = list(doc.element.body)
    starts = []
    for i, el in enumerate(children):
        if el.tag != qn("w:p") or _directory_entry(el):
            continue
        text = _text(el)
        if is_format_start(text):
            starts.append(i)
    if not starts:
        # Outline extraction still needs paragraph provenance when a template
        # has no explicit format-section boundary.
        return "", "" if include_table_text else "\n".join(
            _text(p) for p in children if p.tag == qn("w:p") and not _directory_entry(p)
        )
    start = starts[-1]
    end = next(
        (
            i
            for i in range(start + 1, len(children))
            if children[i].tag == qn("w:p")
            and not _directory_entry(children[i])
            and is_format_end(_text(children[i]))
        ),
        len(children),
    )
    lines = [_text(children[start])]
    lines.extend(
        _text(p)
        for el in children[start + 1 : end]
        for p in el.iter(qn("w:p"))
        if include_table_text or next(p.iterancestors(qn("w:tbl")), None) is None
    )
    return _text(children[start]), "\n".join(lines)


def _text(el) -> str:
    return "".join(n.text or "" for n in el.iter(qn("w:t"))).strip()


def _directory_entry(el) -> bool:
    style = el.find("w:pPr/w:pStyle", el.nsmap)
    return (
        "PAGEREF" in el.xml
        or el.find(".//w:r/w:tab", el.nsmap) is not None
        or next(el.iter(qn("w:hyperlink")), None) is not None
        or (style is not None and re.match(r"TOC\d*$", style.get(qn("w:val"), ""), re.I))
    )


def _key(title: str) -> str:
    value = toc_title_key(title)
    value = value.replace("已标价的工程量清单", "已标价工程量清单")
    value = re.sub(r"^第[一二三四五六七八九十百0-9]+部分[、.．]?", "", value)
    value = re.sub(r"[（(](?:货物|工程|服务)[)）]$", "", value)
    # The directory names the form, while the body names the document. Share
    # their identity for lookup/supplement and retain rawTitle for display.
    return {"施工组织格式": "施工组织设计"}.get(value, value)


_COVER_LINE = (
    re.compile(r"^(?:投标人|供应商)(?:名称)?[：:]?.{0,24}(?:加盖公章|盖单位章|盖章)[)）]?[：:]?$"),
    re.compile(
        r"^(?:法定代表人|法人代表)(?:或(?:其)?(?:委托|授权)代理人)?[：:]?.{0,24}"
        r"(?:签字或盖章|签字|签章|盖章)[)）]?[：:]?(?:年月|年[_＿]*月[_＿]*日)?$"
    ),
    re.compile(r"^(?:日期[：:])?[_＿]*年[_＿]*月[_＿]*日$"),
    re.compile(r"^年月日$"),
    re.compile(r"^日期[：:]?$"),
    re.compile(r"^(?:日期[：:])?\d{4}年\d{1,2}月\d{1,2}日$"),
)


def _cover_signoff(text: str) -> bool:
    n = re.sub(r"\s+", "", text or "")
    if not n or len(n) > 40:
        return False
    from api.services.tenders.format_rules import peel_toc_lead

    return any(pat.fullmatch(value) for value in (n, peel_toc_lead(n)) for pat in _COVER_LINE)


def _format_banner(text: str) -> bool:
    n = re.sub(r"\s+", "", text or "")
    if n in {"封面", "封面格式"}:
        return True
    return "投标文件格式" in n or "响应文件格式" in n


def _is_body_chapter(el) -> bool:
    if el.tag != qn("w:p") or _directory_entry(el):
        return False
    style = el.find("w:pPr/w:pStyle", el.nsmap)
    style_id = style.get(qn("w:val"), "") if style is not None else ""
    if re.match(r"(Heading|标题)\s*\d", style_id, re.I):
        return True
    if el.find("w:pPr/w:outlineLvl", el.nsmap) is not None:
        return True
    n = re.sub(r"\s+", "", _text(el))
    return bool(
        re.match(r"^(?:第[一二三四五六七八九十0-9]+[章节部分]|[一二三四五六七八九十]{1,3}、)", n)
    )


def _physical_chapter(p, doc) -> bool:
    """Only standalone chapter paragraphs; never field labels inside a table."""
    from api.services.tenders.format_rules import peel_toc_lead

    text = _text(p)
    from api.services.tenders.word_structure import numbering_info

    numbering = numbering_info(doc, p)
    if re.match(r"^\s*[A-Za-z][.．、）)]", text) or (
        numbering and numbering[2] in {"upperLetter", "lowerLetter"}
    ):
        return False
    if (
        not text
        or len(text) > 70
        or _directory_entry(p)
        or _cover_signoff(text)
        or _format_banner(text)
        or re.search(r"[：:。；;]|【待|尚未响应", text)
    ):
        return False
    bare = _key(peel_toc_lead(text))
    if bare in {"目录", "目次", "投标文件", "响应文件", "商务标", "技术标"}:
        return False
    # These forms are genuine chapters even when Word gave them Normal style.
    if re.fullmatch(
        r"投标函(?:附录|及投标函附录)?|响应函|法定代表人身份证明|授权委托书|"
        r"投标保证金|已标价(?:的)?工程量清单|项目管理机构|资格审查资料",
        bare,
    ):
        return True
    if _is_body_chapter(p) or re.match(r"^[（(][一二三四五六七八九十]+[）)]\S", text):
        return True
    if numbering is not None and numbering[2].startswith("chineseCounting"):
        return True
    style = Paragraph(p, doc).style
    while style is not None:
        outline = style.element.find("w:pPr/w:outlineLvl", style.element.nsmap)
        if outline is not None and int(outline.get(qn("w:val"), "9")) < 9:
            return True
        style = style.base_style
    return False


def _is_toc_heading(text: str) -> bool:
    n = re.sub(r"\s+", "", text or "")
    return n in {"目录", "目次"} or (n.startswith("目录") and len(n) <= 8)


def _toc_row_label(el) -> str | None:
    """Explicit TOC rows include plain cached page numbers, not just Word fields."""
    if el.tag != qn("w:p"):
        return None
    raw = _el_text(el).strip()

    lines = [line.strip() for line in Paragraph(el, None).text.splitlines() if line.strip()]
    if len(lines) > 1 and any(re.search(r"[。；;：:]", line) for line in lines):
        # A converted first chapter can contain heading tabs followed by its
        # salutation/body in the same paragraph. It is not a cached TOC row.
        return None
    if len(lines) > 1 and all(
        len(line) <= 70
        and re.match(r"^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十0-9]+[）)])", line)
        and not re.search(r"[。；;：:]", line)
        for line in lines
    ):
        return raw
    style = el.find("w:pPr/w:pStyle", el.nsmap)
    style_id = style.get(qn("w:val"), "") if style is not None else ""
    marked = (
        "PAGEREF" in el.xml
        or el.find(".//w:r/w:tab", el.nsmap) is not None
        or el.find(".//w:hyperlink", el.nsmap) is not None
        or re.match(r"(?:TOC|目录)\s*\d+$", style_id, re.I)
    )
    # A title and terminal page cache can be separate runs or a single text run.
    page = re.search(r"(?:[\s.．·…]+|(?<=[\u4e00-\u9fff）)]))([0-9]{1,4})\s*$", raw)
    if page and not re.search(r"[。；;：:]", raw):
        title = raw[: page.start()].rstrip(" .．·…\t")
        if title and len(title) <= 70:
            return title
    if marked:
        return re.sub(r"[\t\s.．·…]+(?:\d+|待更新)?$", "", raw).strip()
    return None


def toc_block_ids(doc: Document) -> list:
    """Return the entire old directory across page/section breaks, up to body.

    Elements, rather than lxml proxy ids, are returned. Pagination alone is never
    a boundary: field, tab and plain page-cache rows all belong to the same TOC.
    """
    from api.services.tenders.word_structure import outline_level

    children = [el for el in doc.element.body if el.tag != qn("w:sectPr")]
    start = next(
        (
            n
            for n, el in enumerate(children)
            if el.tag == qn("w:p") and _is_toc_heading(_el_text(el))
        ),
        None,
    )
    if start is None:
        return []
    result = [children[start]]
    keys = set()
    for index in range(start + 1, len(children)):
        el = children[index]
        if el.tag == qn("w:tbl"):
            break
        if el.tag != qn("w:p"):
            continue
        raw = _el_text(el).strip()
        if not raw or _is_toc_heading(raw):
            result.append(el)
            if raw:
                # A second old directory heading starts another set of plain
                # rows; repeated titles here are not yet body chapters.
                keys.clear()
            continue
        if _cover_signoff(raw):
            continue
        row = _toc_row_label(el)
        key = toc_title_key(raw)
        # The first body heading may be unstyled and absent from a partial TOC.
        # Its following salutation, prose or table is positive body evidence.
        following = next(
            (
                node
                for node in children[index + 1 :]
                if node.tag == qn("w:tbl") or _el_text(node).strip()
            ),
            None,
        )
        body_follows = following is not None and (
            following.tag == qn("w:tbl")
            or (
                _toc_row_label(following) is None
                and bool(re.search(r"[。；;：:]", _el_text(following)))
                and not _cover_signoff(_el_text(following))
            )
        )
        if row is not None:
            # A real chapter name can itself end in a number (e.g. ISO9001).
            # Heading/body evidence wins over an ambiguous plain page-cache suffix.
            if body_follows and (outline_level(doc, el) or key in keys) and "PAGEREF" not in el.xml:
                break
            result.append(el)
            keys.add(toc_title_key(row))
            continue
        if len(raw) > 70 or re.search(r"[。；;：:]", raw):
            break
        if key in keys or body_follows:
            break
        if outline_level(doc, el):
            # A plain styled directory entry is still a TOC row if the actual
            # identically titled body chapter appears later.
            repeated_later = any(
                toc_title_key(_el_text(paragraph)) == key
                for node in children[index + 1 :]
                for paragraph in node.iter(qn("w:p"))
            )
            if not repeated_later:
                break
        result.append(el)
        keys.add(key)
    return result


def missing_format_parts(doc: Document, project_name: str) -> list[str]:
    """检查目录前的封面要素和目录内的页码线索。正文中的制表符不算目录。"""
    block = toc_block_ids(doc)
    children = list(doc.element.body)
    toc_host = block[0] if block else None
    if not block:
        # Word 可能把整个目录包在内容控件里，封面范围截止到控件之前。
        for el in children:
            if el.tag != qn("w:sdt"):
                continue
            paragraphs = list(el.iter(qn("w:p")))
            if any(
                _is_toc_heading("".join(n.text or "" for n in p.iter(qn("w:t"))))
                for p in paragraphs
            ):
                toc_host, block = el, paragraphs
                break
    front = children[: children.index(toc_host)] if toc_host is not None else children[:35]
    text = re.sub(r"\s+", "", "".join(n.text or "" for el in front for n in el.iter(qn("w:t"))))
    cover = (
        ("投标文件" in text or "响应文件" in text)
        and "投标人" in text
        and any(word in text for word in ("项目名称", "项目编号", "招标编号", project_name or "\0"))
    )
    toc = any(
        "PAGEREF" in el.xml or next(el.iter(qn("w:tab")), None) is not None for el in block[1:]
    )
    return ([] if cover else ["封面要素"]) + ([] if toc else ["目录骨架"])


def _outline_level(el) -> int:
    ppr = el.find(qn("w:pPr"))
    if ppr is None:
        return 0
    outline = ppr.find(qn("w:outlineLvl"))
    if outline is not None:
        raw = outline.get(qn("w:val")) or ""
        if raw.isdigit():
            return min(3, int(raw) + 1) if int(raw) < 9 else 0
    style = ppr.find(qn("w:pStyle"))
    if style is None:
        return 0
    val = style.get(qn("w:val")) or ""
    hit = re.search(r"(\d)", val)
    if hit and ("heading" in val.lower() or "标题" in val):
        return min(3, int(hit.group(1)) or 1)
    return 0


_TOC_PIECE = re.compile(
    r"[一二三四五六七八九十]{1,3}、(?:(?![一二三四五六七八九十]{1,3}、|[（(]).)*"
    r"|[（(][一二三四五六七八九十0-9]+[)）](?:(?![一二三四五六七八九十]{1,3}、|[（(]).)*"
)


def _title_keys(title: str) -> list[str]:
    key = re.sub(r"\s+", "", title or "")
    key = re.sub(r"^[一二三四五六七八九十百零〇0-9]+、", "", key)
    key = re.sub(r"^[（(][一二三四五六七八九十0-9]+[)）]", "", key)
    key = re.sub(r"^\d+(?:\.\d+)+", "", key).lstrip(".、")
    keys = [key]
    # 目录写「施工组织格式」，正文标题是「施工组织设计」
    if key.endswith("格式") and len(key) > 4:
        keys.append(key[:-2] + "设计")
        keys.append(key[:-2])
    return [k for k in keys if len(k) >= 2]


def _norm_toc(text: str) -> str:
    return text.replace("（", "(").replace("）", ")").replace("“", '"').replace("”", '"')


def _strip_toc_no(text: str) -> str:
    text = re.sub(r"^[一二三四五六七八九十0-9]+、", "", text)
    text = re.sub(r"^[（(][一二三四五六七八九十0-9]+[)）]", "", text)
    return re.sub(r"^\d+(?:\.\d+)+", "", text).lstrip(".、")


def _toc_heading_hit(text: str, keys: list[str]) -> bool:
    if not text or len(text) > 36 or "。" in text or text.endswith(("；", ";")):
        return False
    bare = _norm_toc(_strip_toc_no(text))
    text = _norm_toc(text)
    # 「中小企业声明函（货物）」与目录「中小企业声明函」是同一条。
    bare = re.sub(r"[（(](?:货物|工程|服务)[)）]$", "", bare)
    text = re.sub(r"[（(](?:货物|工程|服务)[)）]$", "", text)

    if any(toc_title_key(bare) == toc_title_key(key) for key in keys if len(key) >= 2):
        return True
    for key in sorted((_norm_toc(k) for k in keys), key=len, reverse=True):
        if len(key) < 4 and key not in {text, bare}:
            continue
        if text == key or bare == key:
            return True
        if (
            len(key) >= 4
            and (text.endswith(key) or bare.endswith(key))
            and len(text) <= len(key) + 8
        ):
            return True
    return False
