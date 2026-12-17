"""向原件副本已有章节写入草稿。目录和正文边界以原件结构为准。"""

from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

from api.services.tenders.assembly_plan import DRAFT_KINDS
from api.services.tenders.body_render import _write_body
from api.services.tenders.business_draft_policy import business_draft_body
from api.services.tenders.modules import render_module
from api.services.tenders.schema import BidBrief, DocumentFormat
from api.services.tenders.word_bookmarks import _bookmark_paragraph, _paragraph_has_page_break


def _toc_end_index(doc: Document, paragraphs) -> int:
    """目录块最后一个段落在 paragraphs 中的下标。

    生成前的格式骨架目录还没有 PAGEREF 域，部分模板的目录条目也没有
    w:r/w:tab 内容制表符（只有 pPr 制表位），因此优先按“目录标题→正文”
    整块识别；识别不到时再退回页码域/制表符特征。
    """
    from api.services.tenders.format_index import toc_block_ids

    block = toc_block_ids(doc)
    if block:
        tail = block[-1]
        index = next((n for n, p in enumerate(paragraphs) if p._p is tail), -1)
        if index >= 0:
            return index
    # A legacy skeleton can omit the TOC title and have only tab-stop settings.
    # Require both a front-page boundary and a repeated body title before treating
    # such settings as directory evidence; real body headings also use tab stops.
    from api.services.tenders.format_index import _key

    first_break = next(
        (n for n, p in enumerate(paragraphs) if _paragraph_has_page_break(p._p)), None
    )
    front_rows = []
    if first_break is not None:
        body_titles = {_key(p.text) for p in paragraphs[first_break + 1 :] if p.text.strip()}
        front_rows = [
            n
            for n, p in enumerate(paragraphs[:first_break])
            if p._p.find("w:pPr/w:tabs/w:tab", p._p.nsmap) is not None
            and p.text.strip()
            and _key(p.text) in body_titles
        ]
    return max(
        [
            *front_rows,
            *(
                n
                for n, p in enumerate(paragraphs)
                if "PAGEREF" in p._p.xml or p._p.find(".//w:r/w:tab", p._p.nsmap) is not None
            ),
        ],
        default=-1,
    )


def _section_has_draft(doc, heading, brief: BidBrief, draft: str) -> bool:
    """Do not append the same draft after a fallback module already rendered it."""
    from api.services.tenders.format_index import _key as toc_title_key

    titles = {
        toc_title_key(t) for item in brief.outlineItems for t in (item.title, item.rawTitle) if t
    }
    text = []
    node = heading._p.getnext()
    while node is not None:
        content = "".join(n.text or "" for n in node.iter(qn("w:t")))
        if node.tag == qn("w:p") and toc_title_key(content) in titles:
            break
        text.append(content)
        node = node.getnext()

    def compact(value):
        return re.sub(r"\s+", "", value)

    return bool(draft.strip()) and compact(draft) in compact("".join(text))


def _fill_drafted_format_sections(
    path: Path,
    brief: BidBrief,
    *,
    full_bid: bool = False,
) -> tuple[int, list[str]]:
    """Insert draft body only after a matching heading in a copied technical format."""
    from api.services.tenders.format_index import _key

    doc = Document(str(path))
    paragraphs = doc.paragraphs
    toc_end = _toc_end_index(doc, paragraphs)
    excluded = set()
    full_markers = set()
    if full_bid:
        from api.services.tenders.full_bid_sections import letter_region, missing_technical_body

        excluded = letter_region(doc, brief)
        full_markers = {node.get(qn("w:name")) for node in doc.element.iter(qn("w:bookmarkStart"))}
    changed = False
    inserted = 0
    missing: list[str] = []
    fmt = brief.documentFormat or DocumentFormat()
    targets = []
    for item in brief.outlineItems:
        if item.skipped or item.kind not in DRAFT_KINDS or not (item.draftBody or "").strip():
            continue
        names = {_key(t) for t in (item.title, item.rawTitle) if t}
        heading = next(
            (
                p
                for n, p in enumerate(paragraphs)
                if n > toc_end
                and p._p not in excluded
                and "PAGEREF" not in p._p.xml
                and p._p.find(".//w:r/w:tab", p._p.nsmap) is None
                and _key(p.text.splitlines()[0] if p.text else "") in names
            ),
            None,
        )
        targets.append((item, heading))
    filled_targets = (
        {
            heading._p
            for item, heading in targets
            if heading is not None and not missing_technical_body(item.draftBody)
        }
        if full_bid
        else set()
    )
    suppressed = []
    for item, heading in targets:
        if heading is None:
            missing.append(item.title)
            continue
        if full_bid and heading._p in filled_targets and missing_technical_body(item.draftBody):
            suppressed.append(item.title)
            continue
        marker = ""
        if full_bid:
            from hashlib import sha256

            identity = f"{item.id}\0{_key(heading.text)}\0{item.draftBody}"
            marker = "full_draft_" + sha256(identity.encode()).hexdigest()[:24]
            if marker in full_markers:
                continue
        if _section_has_draft(doc, heading, brief, item.draftBody):
            continue
        # The existing format owns the heading, its style and its section order.
        staging = Document()
        _write_body(staging, item.draftBody, fmt)
        cursor = heading._p
        first_added = None
        for element in list(staging.element.body):
            if element.tag.endswith("}sectPr"):
                continue
            cursor.addnext(element)
            cursor = element
            if first_added is None:
                first_added = next(element.iter(qn("w:p")), None)
            changed = True
        if full_bid and first_added is not None:
            from docx.text.paragraph import Paragraph

            _bookmark_paragraph(Paragraph(first_added, doc), marker)
            full_markers.add(marker)
        inserted += 1
    if changed:
        doc.save(path)
    return inserted, [
        *(f"技术方案未找到格式章正文落位：{title}" for title in missing),
        *(f"综合标：{title}已有对应技术正文，未追加重复的待补充提示" for title in suppressed),
    ]


def _fill_business_format_sections(
    path: Path,
    brief: BidBrief,
    *,
    full_bid: bool = False,
) -> tuple[int, list[str]]:
    """Append generated responses inside matching copied-format sections."""
    from api.services.tenders.business_draft_policy import (
        business_contexts,
        chapter_role,
        protected_business_titles,
    )
    from api.services.tenders.format_index import _key

    def heading_key(text):
        return _key(text) if full_bid else re.sub(r"\s+", "", text)

    doc = Document(str(path))
    protected = protected_business_titles(brief, business_contexts(brief, doc=doc))
    paragraphs = doc.paragraphs
    toc_end = _toc_end_index(doc, paragraphs)
    excluded = set()
    if full_bid:
        from api.services.tenders.full_bid_sections import letter_region

        excluded = letter_region(doc, brief)
    names = {
        heading_key(name)
        for item in brief.outlineItems
        for name in (item.title, item.rawTitle)
        if name
    }
    headings = [
        p
        for n, p in enumerate(paragraphs)
        if n > toc_end
        and p._p not in excluded
        and "PAGEREF" not in p._p.xml
        and p._p.find(".//w:r/w:tab", p._p.nsmap) is None
        and heading_key(p.text.splitlines()[0] if p.text else "") in names
    ]
    inserted = 0
    missing = []
    for item in brief.outlineItems:
        if item.skipped or item.title in protected:
            continue
        role = chapter_role(item)
        if role == "deviation" and not brief.bizDeviationLines:
            continue
        if role not in {"deviation", "offer", "commitment"} or (
            role != "deviation" and not (item.draftBody or "").strip()
        ):
            continue
        title_set = {heading_key(name) for name in (item.title, item.rawTitle) if name}
        heading = next(
            (
                p
                for p in headings
                if heading_key(p.text.splitlines()[0] if p.text else "") in title_set
            ),
            None,
        )
        if heading is None:
            missing.append(item.title)
            continue
        draft = business_draft_body(item) if role != "deviation" else ""
        if role != "deviation" and not draft:
            continue
        if role != "deviation" and _section_has_draft(doc, heading, brief, draft):
            continue
        following = next(
            (
                p
                for p in headings
                if p._p.getparent() is heading._p.getparent()
                and heading._p.getparent().index(p._p) > heading._p.getparent().index(heading._p)
            ),
            None,
        )
        parent = heading._p.getparent()
        stop = parent.index(following._p) if following else len(parent) - 1
        if role == "deviation":
            from docx.table import Table

            from api.services.tenders.tables import dev_role

            original = next(
                (
                    node
                    for node in list(parent)[parent.index(heading._p) + 1 : stop]
                    if node.tag == qn("w:tbl")
                ),
                None,
            )
            if original is not None:
                table = Table(original, doc._body)
                roles = [dev_role(cell.text) for cell in table.rows[0].cells]
                if "requirement" in roles and ("response" in roles or "deviation" in roles):
                    if any(cell.text.strip() for row in table.rows[1:] for cell in row.cells):
                        missing.append(f"{item.title}原表已有内容，未覆盖")
                        continue
                    from api.services.tenders.business_render import commercial_rows

                    display_rows = commercial_rows(brief)
                    while len(table.rows) <= len(display_rows):
                        table.add_row()
                    for n, values in enumerate(display_rows, 1):
                        mapped = dict(
                            zip(
                                ("seq", "requirement", "response", "deviation", "explanation"),
                                values,
                                strict=False,
                            )
                        )
                        for cell, field in zip(table.rows[n].cells, roles, strict=False):
                            if field in mapped:
                                cell.text = mapped[field]
                    inserted += 1
                    continue
        cursor = parent[stop - 1] if stop > parent.index(heading._p) else heading._p
        staging = Document()
        if role == "deviation":
            render_module(staging, brief, item)
        else:
            _write_body(staging, draft, brief.documentFormat or DocumentFormat())
        for element in list(staging.element.body):
            if element.tag.endswith("}sectPr"):
                continue
            cursor.addnext(element)
            cursor = element
        inserted += 1
    if inserted:
        doc.save(path)
    return inserted, [f"商务响应未找到格式章正文落位：{title}" for title in missing]
