"""正文结构、签章、表格和样式的收尾处理。"""

from __future__ import annotations

import logging
import re
from collections import Counter
from copy import deepcopy
from math import floor

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, Twips
from docx.table import Table
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from api.services.tenders.schema import BidBrief
from api.services.tenders.word_bookmarks import _clear_runs, _p_sectpr, _pageref_bookmark
from api.services.tenders.word_fields import (
    _NOTE_LEAD,
    _SIGNING_LABELS,
    _SIGNOFF_DATE_TEXT,
    _SIGNOFF_SEAL,
    _em_len,
    _paragraph_role,
    normalize_document_colors,
)
from api.services.tenders.word_structure import _title_style_name, is_word_heading, outline_level
from api.services.tenders.word_structure import inline_nodes as _inline_nodes
from api.services.tenders.word_structure import replace_inline_span as _replace_inline_span

logger = logging.getLogger("api.tenders")


_TEXT_HEADING_NUMBER = re.compile(
    r"^\s*(?:[零〇一二三四五六七八九十百千万两]+、|"
    r"第\s*[零〇一二三四五六七八九十百千万两\d]+\s*章|"
    r"\d+(?:[.．]\d+)*[.．](?!\d)|\d+(?:[.．]\d+)+(?=\s|[^\d.．])|"
    r"[（(][零〇一二三四五六七八九十百千万两\d]+[）)])"
)


def _title_layout(
    doc: Document, fmt=None, *, preserve_headings: bool = False
) -> tuple[int, list[str]]:
    """Fit body headings and project directory rows from their heading bookmarks."""
    from api.services.tenders.directory_guard import toc_regions as _regions
    from api.services.tenders.schema import DocumentFormat
    from api.services.tenders.word_structure import numbering_labels

    regions = _regions(doc)
    from api.services.tenders.directory_guard import cover_nodes

    cover = cover_nodes(doc)
    excluded = {node for region in regions for host in region for node in host.iter()} | cover
    paragraphs = doc.paragraphs
    indexes = {p._p: i for i, p in enumerate(paragraphs)}
    widths = {}
    sections = iter(reversed(doc.sections))
    section = next(sections)
    for p in reversed(paragraphs):
        if _p_sectpr(p._p) is not None:
            section = next(sections, section)
        widths[p._p] = (
            section.page_width.pt
            - section.left_margin.pt
            - section.right_margin.pt
            - (section.gutter.pt if section.gutter is not None else 0)
        )

    def inherited_size(style):
        seen = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            if style.font.size is not None:
                return style.font.size.pt
            style = style.base_style
        return None

    defaults = doc.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr/w:sz/@w:val")
    settings = fmt if fmt is not None else DocumentFormat()
    default_size = int(defaults[0]) / 2 if defaults else settings.bodySizePt

    def effective_size(p):
        base = inherited_size(p.style) or default_size
        return max(
            (
                r.font.size.pt if r.font.size is not None else inherited_size(r.style) or base
                for r in p.runs
                if r.text.strip()
            ),
            default=base,
        )

    levels = {}
    headings = {}
    body_sizes = Counter()
    for p in paragraphs:
        if p._p in excluded or not p.text.strip():
            continue
        level = outline_level(doc, p._p)
        if level or _title_style_name(p.style.name):
            levels[p._p] = level
            if not preserve_headings:
                headings.setdefault(p.style.style_id, []).append(p)
        else:
            body_sizes[effective_size(p)] += 1
    body_size = (
        body_sizes.most_common(1)[0][0]
        if body_sizes
        else (fmt.bodySizePt if fmt is not None else default_size)
    )
    warnings = []
    changed = 0
    removed_numbering = set()

    # Body headings use direct paragraph alignment so the template's heading
    # hierarchy remains intact while every heading in the same hierarchy is
    # rendered consistently. Cover and table-cell paragraphs are excluded by
    # the structural scope above.
    for group in headings.values():
        for p in group:
            if p.alignment != WD_ALIGN_PARAGRAPH.CENTER:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                changed += 1

    def set_size(obj, points):
        nonlocal changed
        if obj.font.size != Pt(points):
            obj.font.size = Pt(points)
            changed += 1

    def inherited_numbering(style):
        seen = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            number = style.element.xpath("./w:pPr/w:numPr/w:numId/@w:val")
            if number:
                return number[0] != "0"
            style = style.base_style
        return False

    for group in headings.values():
        for p in group:
            if not _TEXT_HEADING_NUMBER.match(p.text):
                continue
            props = p._p.get_or_add_pPr() if p._p.pPr is not None else None
            number = props.find(qn("w:numPr")) if props is not None else None
            inherited = inherited_numbering(p.style)
            if number is None and not inherited:
                continue
            props = p._p.get_or_add_pPr()
            if number is not None:
                props.remove(number)
            removed_numbering.add(p._p)
            indent = props.find(qn("w:ind"))
            if indent is not None:
                props.remove(indent)
            if inherited:
                # Word's zero list value suppresses inheritance. Put it on a
                # derived style so the paragraph keeps no list properties and
                # other paragraphs using the original list are unaffected.
                name = f"{p.style.name} (manual numbering)"
                try:
                    manual = doc.styles[name]
                except KeyError:
                    manual = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
                    manual.base_style = p.style
                    manual.element.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0
                p.style = manual
            changed += 1

    labels = numbering_labels(doc, [p._p for p in paragraphs if p._p not in excluded])
    for p in paragraphs:
        if (
            not preserve_headings
            and p._p in levels
            and p._p in labels
            and not _TEXT_HEADING_NUMBER.match(p.text)
        ):
            warnings.append(f"标题仅有自动编号，待确认（段 {indexes[p._p]}）：{p.text.strip()}")

    def shown_title(p):
        text = p.text.strip()
        label = labels.get(p._p, ("", 0))[0]
        return label + text if label and not _TEXT_HEADING_NUMBER.match(text) else text

    def indent_width(p):
        formats = [p.paragraph_format]
        style = p.style
        seen = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            formats.append(style.paragraph_format)
            style = style.base_style
        total = 0
        for name in ("left_indent", "right_indent", "first_line_indent"):
            value = next((getattr(f, name) for f in formats if getattr(f, name) is not None), None)
            if value is not None:
                total += max(0, value.pt)
        return total

    for style_id, group in headings.items():
        limits = []
        for p in group:
            width = widths[p._p] - indent_width(p)
            # Reserve one full-width glyph for font/renderer metrics.
            limits.append(width / (_em_len(shown_title(p)) + 1))
        size_limit = min(limits)
        style = doc.styles.get_by_id(style_id, WD_STYLE_TYPE.PARAGRAPH)
        family = _title_style_name(style.name)
        style_size = inherited_size(style) if family else None
        maximum = max(style_size or 0, *(effective_size(p) for p in group))
        if maximum > size_limit:
            size = max(body_size, floor(size_limit))
            shared_cover = any(
                node.tag == qn("w:p") and style_id in node.xpath("./w:pPr/w:pStyle/@w:val")
                for node in cover
            )
            if family and not shared_cover and (style_size is None or style_size > size):
                set_size(style, size)
            for p, limit in zip(group, limits, strict=True):
                if limit < body_size:
                    warnings.append(
                        f"标题按正文字号仍可能折行（段 {indexes[p._p]}）：{p.text.strip()}"
                    )
                for run in p.runs:
                    if run.text.strip() and (run.font.size is None or run.font.size.pt > size):
                        set_size(run, size)

    anchors = {}
    for p in paragraphs:
        if p._p in excluded:
            continue
        for mark in p._p.findall(qn("w:bookmarkStart")):
            anchors.setdefault(mark.get(qn("w:name")), []).append(p)
    # Capture the outer field's closing run before any nested PAGEREF is removed.
    outer_ends = {}
    for region in regions:
        if not any(
            re.search(r"^\s*TOC\b", n.text or "", re.I)
            for host in region
            for n in host.iter(qn("w:instrText"))
        ):
            continue
        markers = [n for host in region for n in host.iter(qn("w:fldChar"))]
        if markers and markers[-1].get(qn("w:fldCharType")) == "end":
            run = markers[-1].getparent()
            if sum(n.get(qn("w:fldCharType")) == "begin" for n in markers) == sum(
                n.get(qn("w:fldCharType")) == "end" for n in markers
            ):
                outer_ends[run.getparent()] = run

    seen_targets = set()
    rejected_targets = set()
    toc_size = settings.tocItemSizePt
    for p in paragraphs:
        bookmark = _pageref_bookmark(p)
        if not bookmark or p._p not in excluded:
            continue
        candidates = anchors.get(bookmark, ())
        target = candidates[0] if len(candidates) == 1 else None
        level = levels.get(target._p, 0) if target is not None else 0
        title = shown_title(target) if level else ""
        original, _, cache = p.text.partition("\t")
        if (
            title
            and target._p not in removed_numbering
            and _TEXT_HEADING_NUMBER.sub("", original, count=1).strip()
            == _TEXT_HEADING_NUMBER.sub("", title, count=1).strip()
        ):
            # An existing directory numbering scheme may use a different prefix.
            title = original
        indent = Twips(Cm(0.74 * max(0, level - 1)).twips)
        # Reserve the width of the page number and one glyph for the leader.
        room = (widths[p._p] - indent.pt) / toc_size - _em_len(cache) - 1
        title_room = (
            (widths[target._p] - indent_width(target)) / effective_size(target) + 1 if level else 0
        )
        reason = ""
        if not title or not original.strip():
            reason = "缺少有标题样式的正文书签"
        elif bookmark in seen_targets:
            reason = "重复指向同一正文标题"
        elif _em_len(original.strip()) > min(room, title_room) or _em_len(title) > min(
            room, title_room
        ):
            warnings.append(f"目录长标题超出版心允许的单行长度，保留条目并允许折行：{original}")
        if reason:
            warnings.append(
                f"目录待确认（{reason}）：{original[:40] or bookmark}（{len(original)} 字）"
            )
            rejected_targets.add(bookmark)
            node = p._p
            closing_run = outer_ends.get(node)
            if (
                closing_run is not None
                and node.getprevious() is not None
                and node.getprevious().tag == qn("w:p")
            ):
                node.getprevious().append(closing_run)
                outer_ends[node.getprevious()] = closing_run
            if _p_sectpr(node) is not None:
                _clear_runs(p)
            else:
                node.getparent().remove(node)
            changed += 1
            continue
        seen_targets.add(bookmark)
        for field in target._p.findall(qn("w:fldSimple")):
            instruction = field.get(qn("w:instr"), "")
            entry = re.fullmatch(r'\s*TC\s+"(?:\\.|[^"\\])*"(\s+\\f\s+(?:N|T)\b.*)', instruction)
            if entry:
                escaped = title.replace("\\", "\\\\").replace('"', '\\"')
                expected = f' TC "{escaped}"{entry[1]}'
                if instruction != expected:
                    field.set(qn("w:instr"), expected)
                    changed += 1
        if original != title:
            _replace_inline_span(p, 0, len(original), title)
            changed += 1
        style_name = f"TOC {level}"
        try:
            toc_style = doc.styles[style_name]
        except KeyError:
            toc_style = doc.styles.add_style(style_name, WD_STYLE_TYPE.PARAGRAPH)
            changed += 1
        set_size(toc_style, toc_size)
        if p.style != toc_style:
            p.style = toc_style
            changed += 1
        for run in p._p.iter(qn("w:r")):
            set_size(Run(run, p), toc_size)
        props = p.paragraph_format
        for field, value in (
            ("left_indent", indent),
            ("first_line_indent", Twips(0)),
            ("right_indent", Twips(0)),
            ("space_before", Pt(0)),
            ("space_after", Pt(0)),
            ("line_spacing", 1.0),
        ):
            if getattr(props, field) != value:
                setattr(props, field, value)
                changed += 1
        tabs = list(props.tab_stops)
        tab_position = Pt(widths[p._p]) - Pt(toc_size)
        tab_position = Twips(tab_position // 635)
        if (
            len(tabs) != 1
            or tabs[0].position != tab_position
            or tabs[0].alignment != WD_TAB_ALIGNMENT.RIGHT
            or tabs[0].leader != WD_TAB_LEADER.DOTS
        ):
            props.tab_stops.clear_all()
            props.tab_stops.add_tab_stop(tab_position, WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
            changed += 1
    for bookmark in rejected_targets - seen_targets:
        for target in anchors.get(bookmark, ()):
            for field in target._p.findall(qn("w:fldSimple")):
                if re.match(r"\s*TC\b.*\\f\s+(?:N|T)\b", field.get(qn("w:instr"), "")):
                    target._p.remove(field)
                    changed += 1
    return changed, warnings


def _iter_inline_label_paragraphs(doc: Document):
    """遍历正文和表格段落，供行内标签填空器使用。"""
    # XML traversal visits merged cells once and includes every nested table.
    for node in doc.element.body.iter(qn("w:p")):
        yield Paragraph(node, doc._body)


def fill_inline_labeled_blanks(
    doc: Document, brief: BidBrief, *, dry_run: bool = False, facts=None
) -> list[dict[str, str | int]]:
    """Use the shared semantic filler for each labelled slot, including bare spaces."""
    from api.services.tenders.form_values import _inline_blank_records

    brief, _ = _fact_backed_brief(brief, facts)
    if not dry_run:
        doc.element._fill_styles = doc.styles.element
    records: list[dict[str, str | int]] = []
    for para in _iter_inline_label_paragraphs(doc):
        records.extend(_inline_blank_records(para._p, brief, dry_run=dry_run))
    return records


def _fact_backed_brief(brief, facts):
    """Only unambiguous, identity-scoped evidence may supply absent form fields."""
    from api.services.tenders.form_blanks import _LABEL_FIELDS

    fields = {
        "companyEstablished": ("company",),
        "companyBusinessTerm": ("company",),
        "bidderNature": ("company",),
        "companyRegisteredCapital": ("company",),
        "legalPersonTitle": ("person/legal", "company"),
        "legalPersonIdNo": ("person/legal",),
        "legalPersonGender": ("person/legal",),
        "legalPersonAge": ("person/legal",),
        "agentIdNo": ("person/legal", "person/agent"),
    }
    resolved = brief.model_copy(deep=True)
    records = []
    for field, roles in fields.items():
        if getattr(brief, field, None):
            continue
        got = {}
        for bundle in facts or []:
            if bundle.get("role") not in roles:
                continue
            values = {
                item.get("name"): str(item.get("value") or "").strip()
                for item in bundle.get("fields", [])
                if item.get("conf", 1) >= 0.6
            }
            if field.startswith(("legalPerson", "agent")):
                identities = {
                    values.get(name, "")
                    for name in ("姓名", "法定代表人", "法定代表人姓名", "身份证号", "身份证号码")
                } - {""}
                selected = (
                    {brief.agentName, brief.agentIdNo}
                    if field.startswith("agent")
                    else {brief.legalPersonName, brief.legalPersonIdNo}
                ) - {""}
                if not identities & selected:
                    continue
            aliases = (
                _LABEL_FIELDS["legalPersonIdNo"]
                if field == "agentIdNo"
                else (*_LABEL_FIELDS[field], "担任职务", "任职职务")
                if field == "legalPersonTitle"
                else _LABEL_FIELDS[field]
            )
            for name in aliases:
                value = values.get(name)
                if value:
                    got.setdefault(value, []).append(bundle.get("fileId", ""))
        if len(got) == 1:
            value = next(iter(got))
            setattr(resolved, field, value)
            records.append({"field": field, "source": got[value], "status": "sourced"})
        elif got:
            records.append({"field": field, "status": "conflicting_sources"})
    return resolved, records


def _left_role(paragraph):
    """Make an information or note row left aligned without rebuilding its layout."""
    original = paragraph._p.xml
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    text = "".join(value for _, value in _inline_nodes(paragraph))
    leading = re.match(r"^[ \t\u3000]+", text)
    if leading:
        _replace_inline_span(paragraph, 0, leading.end(), "")
    return int(paragraph._p.xml != original)


def normalize_signoff_block(paragraphs) -> None:
    """Compatibility hook: paragraph layout is deferred to the final document pass."""
    return None


_BUSINESS_LITERAL = re.compile(
    r"[（(][ \u3000]*(姓名|签字|盖章)[ \u3000]*[）)]|[（(]?在此粘贴扫描件[）)]?"
)


def _split_role_paragraphs(doc: Document, *, preserve_headings: bool = False) -> int:
    """Split mixed roles before filling, preserving the original final section edge."""
    from api.services.tenders.directory_guard import cover_nodes, directory_blocks
    from api.services.tenders.form_blanks import _STAMP

    excluded = directory_blocks(doc) | cover_nodes(doc)
    changed = 0
    signing_labels = "|".join(map(re.escape, sorted(_SIGNING_LABELS, key=len, reverse=True)))
    row_pattern = re.compile(r"(?:" + signing_labels + r")\s*(?:[（(][^（）()]*[）)])?\s*[:：]")
    for node in list(doc.element.body.iter(qn("w:p"))):
        if (
            node.getparent() is None
            or node in excluded
            or next(node.iter(qn("w:drawing")), None) is not None
            or node.xpath("./w:pPr/w:pBdr")
            or any(a.tag in {qn("w:tc"), qn("w:txbxContent")} for a in node.iterancestors())
        ):
            continue
        p = Paragraph(node, doc._body)
        if preserve_headings and is_word_heading(doc, p):
            continue
        text = "".join(value for _, value in _inline_nodes(p))
        if re.fullmatch(_STAMP, text.strip()):
            previous = node.getprevious()
            while (
                previous is not None
                and previous.tag == qn("w:p")
                and not "".join(t.text or "" for t in previous.iter(qn("w:t"))).strip()
            ):
                if previous.xpath('.//w:sectPr | .//w:drawing | .//w:br[@w:type="page"]'):
                    break
                previous = previous.getprevious()
            if previous is not None and previous.tag == qn("w:p") and previous not in excluded:
                prior = Paragraph(previous, doc._body)
                if (
                    (not preserve_headings or not is_word_heading(doc, prior))
                    and _paragraph_role(prior)[0] == "signing"
                    and not previous.xpath('.//w:sectPr | .//w:drawing | .//w:br[@w:type="page"]')
                    and not node.xpath('.//w:sectPr | .//w:br[@w:type="page"]')
                ):
                    for child in list(node):
                        if child.tag != qn("w:pPr"):
                            previous.append(child)
                    node.getparent().remove(node)
                    changed += 1
                    continue
        rows = list(row_pattern.finditer(text))
        dated = re.match(
            rf"^(?P<date>\s*(?:[^:：\n]+[:：]\s*)?{_SIGNOFF_DATE_TEXT})\s*(?P<note>(?:附注|说明|备注|注|附)[:：].*)$",
            text,
            re.S,
        )
        slices = []
        if dated:
            slices = [dated["date"].rstrip(), dated["note"]]
        elif rows and _SIGNOFF_SEAL.search(text):
            prefix = text[: rows[0].start()]
            note_tail = (
                _NOTE_LEAD.match(prefix)
                and text.rstrip().endswith(("）", ")"))
                and prefix.count("（") == prefix.count("）")
                and prefix.count("(") == prefix.count(")")
            )
            if prefix.strip() and not note_tail:
                continue
            if len(rows) > 1 or note_tail:
                slices = ([prefix.rstrip()] if note_tail else []) + [
                    text[
                        row.start() : rows[i + 1].start() if i + 1 < len(rows) else len(text)
                    ].strip()
                    for i, row in enumerate(rows)
                ]
        if not slices:
            continue
        section = node.find("w:pPr/w:sectPr", node.nsmap)
        if section is not None:
            section.getparent().remove(section)
        cursor = node
        for value in slices[1:]:
            clone = deepcopy(node)
            for mark in list(
                clone.iter(qn("w:bookmarkStart"), qn("w:bookmarkEnd"), qn("w:fldSimple"))
            ):
                mark.getparent().remove(mark)
            para = Paragraph(clone, doc._body)
            _replace_inline_span(para, 0, len(text), value)
            cursor.addnext(clone)
            cursor = clone
        _replace_inline_span(p, 0, len(text), slices[0])
        if section is not None:
            cursor.get_or_add_pPr().append(section)
        changed += 1
    return changed


def _signoff_blocks(doc, *, preserve_headings: bool = False):
    """Return contiguous body rows that can form one signoff block.

    Tables, text boxes, bordered paste frames and protected cover/directory
    regions are deliberately boundaries. Their fields retain the source
    layout and never enter signoff handling.
    """
    from api.services.tenders.directory_guard import cover_nodes, directory_blocks
    from api.services.tenders.directory_guard import toc_regions as _regions

    excluded = (
        cover_nodes(doc)
        | directory_blocks(doc)
        | {n for region in _regions(doc) for host in region for n in host.iter()}
    )
    blocks, current = [], []

    def finish():
        nonlocal current
        if current:
            blocks.append(current)
        current = []

    for node in doc.element.body:
        if node in excluded or node.tag != qn("w:p"):
            finish()
            continue
        p = Paragraph(node, doc._body)
        if preserve_headings and is_word_heading(doc, p):
            finish()
            continue
        text = "".join(value for _, value in _inline_nodes(p))
        if node.xpath('./w:pPr/w:pageBreakBefore[not(@w:val) or @w:val="1" or @w:val="true"]'):
            finish()
        role, match = _paragraph_role(p)
        frame = bool(node.xpath("./w:pPr/w:pBdr | .//w:txbxContent"))
        if frame:
            finish()
            continue
        if not text.strip() and not node.xpath(".//w:drawing | .//w:pict"):
            pass
        elif role in {"signing", "information", "date", "note"}:
            current.append((p, role, match))
        elif match and not outline_level(doc, node):
            current.append((p, "uncertain", match))
        else:
            finish()
        if role == "date" or node.xpath('.//w:sectPr | .//w:br[@w:type="page"]'):
            finish()
    finish()
    return blocks


def _node_has_nonzero_indent(paragraph: Paragraph) -> bool:
    ind = paragraph._p.find("w:pPr/w:ind", paragraph._p.nsmap)
    if ind is None:
        return False
    return any(
        value not in {None, "", "0", "0pt", "0char"}
        for key, value in ind.attrib.items()
        if key
        in {
            qn("w:left"),
            qn("w:right"),
            qn("w:firstLine"),
            qn("w:hanging"),
            qn("w:leftChars"),
            qn("w:rightChars"),
            qn("w:firstLineChars"),
            qn("w:hangingChars"),
        }
    )


def _copy_paragraph_indent(source: Paragraph, target: Paragraph) -> bool:
    source_ind = source._p.find("w:pPr/w:ind", source._p.nsmap)
    if source_ind is None or _node_has_nonzero_indent(target):
        return False
    target_ppr = target._p.get_or_add_pPr()
    target_ind = target_ppr.find(qn("w:ind"))
    if target_ind is not None:
        target_ppr.remove(target_ind)
    target_ppr.append(deepcopy(source_ind))
    return True


def _paragraph_tab_snapshot(paragraph: Paragraph) -> list[dict[str, str | None]]:
    return [
        {
            "pos": tab.get(qn("w:pos")),
            "val": tab.get(qn("w:val")),
            "leader": tab.get(qn("w:leader")),
        }
        for tab in paragraph._p.xpath("./w:pPr/w:tabs/w:tab")
    ]


def _clear_signoff_tabs(paragraph: Paragraph) -> bool:
    """Remove tabs introduced by post-processing from a signoff/date row."""
    before = paragraph._p.xml
    for tab in list(paragraph._p.xpath("./w:pPr/w:tabs/w:tab")):
        tab.getparent().remove(tab)
    tabs = paragraph._p.find("w:pPr/w:tabs", paragraph._p.nsmap)
    if tabs is not None and len(tabs) == 0:
        tabs.getparent().remove(tabs)
    text = "".join(value for _, value in _inline_nodes(paragraph))
    compact = text.replace("\t", "")
    leading = re.match(r"^[ \t\u3000]+", compact)
    if leading:
        compact = compact[leading.end() :]
    if compact != text:
        _replace_inline_span(paragraph, 0, len(text), compact)
    return before != paragraph._p.xml


def _normalize_signoff_text(paragraph: Paragraph, match) -> bool:
    """Keep labels attached to their colon and retain only the source value gap."""
    text = "".join(value for _, value in _inline_nodes(paragraph))
    if match is None:
        return _clear_signoff_tabs(paragraph)
    label = re.sub(r"\s+", "", match["label"])
    value_raw = match["value"]
    value = value_raw.strip()
    gap = " " if value_raw and value_raw[0].isspace() and value else ""
    expected = f"{label}{match['colon']}{gap}{value}"
    if text != expected:
        _replace_inline_span(paragraph, 0, len(text), expected)
    return _clear_signoff_tabs(paragraph) or text != expected


def _information_context(block, index: int) -> bool:
    """Use following information rows as evidence for a repeated label."""
    after = any(role == "information" for _, role, _ in block[index + 1 :])
    return after


def _align_business_signoffs(
    doc: Document, seal_paragraphs=None, *, preserve_headings: bool = False
) -> int:
    """Separate information rows from signed tails while retaining source layout."""
    changed = _split_role_paragraphs(doc, preserve_headings=preserve_headings)
    reports = []
    for block in _signoff_blocks(doc, preserve_headings=preserve_headings):
        actions = [
            i
            for i, (p, role, _) in enumerate(block)
            if role == "signing" and _SIGNOFF_SEAL.search(p.text)
        ]
        dates = [(p, match) for p, role, match in block if role == "date"]
        info_indexes = [i for i, (_, role, _) in enumerate(block) if role == "information"]
        first_action = min(actions) if actions else None
        last_info = max(info_indexes, default=-1)
        confirmed = bool(actions or dates)
        fields = []
        information_rows = []
        for index, (p, role, match) in enumerate(block):
            if role in {"information", "note"}:
                protected = bool(p._p.xpath("ancestor::w:tc | ancestor::w:txbxContent"))
                if not protected:
                    changed += _left_role(p)
                if role == "information":
                    information_rows.append(index)
            if role != "signing" or not match:
                continue
            has_seal = bool(_SIGNOFF_SEAL.search(p.text))
            repeated_in_info = _information_context(block, index)
            before_signed_tail = first_action is not None and index < first_action
            if not has_seal and (repeated_in_info or before_signed_tail):
                changed += _left_role(p)
                information_rows.append(index)
            elif has_seal or (confirmed and index > last_info):
                fields.append((p, match))
        sign_rows = [p for p, _ in fields] + [p for p, _ in dates]
        source_indent = next((p for p in sign_rows if _node_has_nonzero_indent(p)), None)
        before = {
            p._p.getroottree().getpath(p._p): {
                "indent": dict(p._p.xpath("./w:pPr/w:ind")[0].attrib)
                if p._p.xpath("./w:pPr/w:ind")
                else {},
                "tabs": _paragraph_tab_snapshot(p),
            }
            for p in sign_rows
        }
        if source_indent is not None:
            for target in sign_rows:
                if target is not source_indent and _copy_paragraph_indent(source_indent, target):
                    changed += 1
        for p, match in fields:
            changed += int(_normalize_signoff_text(p, match))
        for p, match in dates:
            changed += int(_normalize_signoff_text(p, match))
        record = {
            "block": block[0][0]._p.getroottree().getpath(block[0][0]._p),
            "fields": [p._p.getroottree().getpath(p._p) for p, _ in fields],
            "dates": [p._p.getroottree().getpath(p._p) for p, _ in dates],
            "information": [
                block[i][0]._p.getroottree().getpath(block[i][0]._p) for i in information_rows
            ],
            "pending": [
                p._p.getroottree().getpath(p._p)
                for i, (p, role, _) in enumerate(block)
                if role == "uncertain"
                or (
                    role == "signing"
                    and i not in information_rows
                    and all(p is not candidate for candidate, _ in fields)
                )
            ],
            "before": before,
            "after": {
                p._p.getroottree().getpath(p._p): {
                    "indent": dict(p._p.xpath("./w:pPr/w:ind")[0].attrib)
                    if p._p.xpath("./w:pPr/w:ind")
                    else {},
                    "tabs": _paragraph_tab_snapshot(p),
                }
                for p in sign_rows
            },
        }
        if not fields and not dates:
            record["status"] = "information_only" if information_rows else "needs_review"
            reports.append(record)
            continue
        record.update(status="aligned" if not record["pending"] else "needs_review")
        reports.append(record)
    import json

    for record in reports:
        logger.info("SIGNOFF_BLOCK %s", json.dumps(record, ensure_ascii=True, sort_keys=True))
    doc.element._signoff_audit = reports
    return changed


def postprocess_business_document(doc: Document, brief: BidBrief, *, layout=True) -> int:
    """Align signature fields and reconcile source-backed wording in the finished bid."""
    from api.services.tenders.assets import load_invitation_text
    from api.services.tenders.directory_guard import cover_nodes
    from api.services.tenders.technical_intro import _invitation_validity_phrase

    cover = cover_nodes(doc)

    changed = 0
    seal_paragraphs = set()
    agent = "" if brief.agentNameSource.strip().lower() == "history" else brief.agentName.strip()
    validity = None
    validity_statement = re.compile(
        r"投标有效期\s*为\s*\d+(?:\s*(?:日历天|工作日|天|日))?(?=\s*(?:[。，、；,;）)]|$))"
    )
    for element in doc.element.body.iter(qn("w:p")):
        if element in cover:
            continue
        para = Paragraph(element, doc._body)
        original = "".join(value for _, value in _inline_nodes(para))
        if _SIGNOFF_SEAL.search(original):
            seal_paragraphs.add(element)
        for match in reversed(list(_BUSINESS_LITERAL.finditer(original))):
            if match[1] in {"签字", "盖章"}:
                continue
            replacement = ""
            if match[1] == "姓名":
                is_agent = re.search(r"现委托[ \t\u3000]*$", original[: match.start()])
                replacement = agent if agent and is_agent else ""
            _replace_inline_span(para, match.start(), match.end(), replacement)
            changed += 1
        visible = "".join(value for _, value in _inline_nodes(para))
        for match in reversed(list(validity_statement.finditer(visible))):
            if validity is None:
                validity = (
                    f"投标有效期为{brief.bidValidityDays}日历天"
                    if brief.bidValidityDays
                    else _invitation_validity_phrase(load_invitation_text(brief.invitationId))
                )
                if not re.search(r"\d+\s*(?:日历天|工作日|天|日)", validity):
                    validity = ""
            if not validity:
                continue
            if match[0] != validity:
                _replace_inline_span(para, match.start(), match.end(), validity)
                changed += 1
    changed += sum(clean_visible_prompts(doc))
    return changed + (_align_business_signoffs(doc, seal_paragraphs) if layout else 0)


def _normalize_structure_roles(doc, *, layout=True, outline=True, preserve_headings=False):
    from api.services.tenders.directory_guard import cover_nodes
    from api.services.tenders.directory_guard import toc_regions as _regions
    from api.services.tenders.word_structure import numbering_labels

    cover = cover_nodes(doc)
    regions = _regions(doc)
    excluded = {node for region in regions for host in region for node in host.iter()} | cover
    body = doc.element.body
    front_end = min((body.index(region[0]) for region in regions), default=-1)
    cached = {
        _pageref_bookmark(p): p.text.split("\t", 1)[0]
        for p in doc.paragraphs
        if _pageref_bookmark(p)
    }
    body_paragraphs = [
        p for p in doc.paragraphs if p._p not in excluded and body.index(p._p) > front_end
    ]
    declared = sorted(
        {
            outline_level(doc, p._p)
            for p in body_paragraphs
            if outline_level(doc, p._p) and _paragraph_role(p)[0] == "body"
        }
    )
    canonical = {level: index + 1 for index, level in enumerate(declared)}
    labels = numbering_labels(doc, [p._p for p in body_paragraphs])
    current_root = 0
    changed = 0
    for node in list(body.iter(qn("w:p"))):
        if node in cover:
            continue
        p = Paragraph(node, doc._body)
        if preserve_headings and is_word_heading(doc, p):
            continue
        role, _ = _paragraph_role(p)
        protected_container = bool(
            node.xpath("ancestor::w:tc | ancestor::w:txbxContent | ./w:pPr/w:pBdr")
        )
        host = node
        while host.getparent() is not body:
            host = host.getparent()
        front = body.index(host) < front_end
        level = outline_level(doc, node)
        if (
            outline
            and not protected_container
            and level
            and (front or role in {"note", "information"})
        ):
            name = "Body (" + p.style.style_id + ")"
            try:
                style = doc.styles[name]
            except KeyError:
                style = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
                style.base_style = p.style
                style.element.get_or_add_pPr().get_or_add_outlineLvl().val = 9
            p.style = style
            node.get_or_add_pPr().get_or_add_outlineLvl().val = 9
            changed += 1
        elif node not in excluded and not protected_container and not front and role == "body":
            names = [mark.get(qn("w:name")) for mark in node.iter(qn("w:bookmarkStart"))]
            old_title = next((cached[name] for name in names if name in cached), "")
            shown = p.text.strip()
            if not _TEXT_HEADING_NUMBER.match(shown):
                prefix = labels.get(node, ("", 0))[0]
                shown = prefix + shown if prefix else old_title or shown
            if level or old_title:
                normalized_level = canonical.get(level, level or 1)
                if re.match(r"^\s*[（(][零〇一二三四五六七八九十百千万\d]+[）)]", shown):
                    normalized_level = (current_root or 1) + 1
                if normalized_level == 1:
                    current_root = normalized_level
                if outline and level != normalized_level:
                    node.get_or_add_pPr().get_or_add_outlineLvl().val = normalized_level - 1
                    changed += 1
                if (
                    layout
                    and p.alignment != WD_ALIGN_PARAGRAPH.LEFT
                    and not (level or old_title or _title_style_name(p.style.name))
                ):
                    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                    changed += 1
            elif (
                node.getparent() is body
                and re.search(r"[。；;！？!?]", p.text)
                and not node.xpath("./w:pPr/w:pBdr | .//w:drawing | .//w:pict")
            ):
                # Complete body sentences include post-table requirements and
                # copied explanatory prose; they never inherit signing alignment.
                if layout and p.alignment != WD_ALIGN_PARAGRAPH.LEFT:
                    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                    changed += 1
        if layout and role in {"information", "note"}:
            # Table cells and pasted frames are source-backed form regions.
            # Their alignment, indentation, line breaks and tabs are data.
            if not protected_container:
                changed += _left_role(p)
    return changed + normalize_document_colors(doc, preserve_headings=preserve_headings)


def _clean_template_residue(doc, brief):
    """Use field aliases and the generating module's own introduction templates."""
    from api.services.tenders.directory_guard import cover_nodes, directory_blocks
    from api.services.tenders.form_blanks import _LABEL_FIELDS, _inline_label_field
    from api.services.tenders.technical_intro import _INTRO_ENDINGS, _INTRO_STARTS

    excluded = directory_blocks(doc) | cover_nodes(doc)

    def template_pattern(template):
        return "".join(
            re.escape(part) if not part.startswith("{") else ".+?"
            for part in re.split(r"(\{[^}]+\})", template)
        )

    starts = [re.compile("^" + template_pattern(t) + r"[^。]*。") for t in _INTRO_STARTS]
    endings = [re.compile(template_pattern(t) + "$") for t in _INTRO_ENDINGS]
    changed = 0
    for node in list(doc.element.body.iter(qn("w:p"))):
        if node in excluded:
            continue
        p = Paragraph(node, doc._body)
        original = "".join(value for _, value in _inline_nodes(p))
        text = original
        for field in ("projectName", "tenderer"):
            value = getattr(brief, field, "")
            if not value:
                continue
            aliases = "|".join(map(re.escape, _LABEL_FIELDS[field]))
            pattern = re.compile(r"[（(【\[]\s*(?:" + aliases + r")\s*[）)】\]]")
            for match in reversed(list(pattern.finditer(text))):
                present = text[: match.start()].rstrip().endswith(value) or text[
                    match.end() :
                ].lstrip().startswith(value)
                text = text[: match.start()] + ("" if present else value) + text[match.end() :]
        double = re.fullmatch(r"\s*(?P<label>[^:：\n]+)[:：]\s*[:：]\s*(?P<value>.*)", text, re.S)
        if double:
            field = _inline_label_field(double["label"])
            value = getattr(brief, field, "") if field else ""
            text = double["label"].strip() + "：" + (str(value) if value else double["value"])
        # These are unused role-name hints, never actual supplied member names.
        text = re.sub(
            r"[（(](?:所有|某)?(?:联合体(?:牵头人|成员)?|成员)(?:单位)?名称[）)]", "", text
        )
        intro = any(pattern.match(text.strip()) for pattern in starts)
        if intro:
            text = text.strip()
            for pattern in starts:
                text = pattern.sub("", text)
            for pattern in endings:
                text = pattern.sub("", text)
        if text != original:
            _replace_inline_span(p, 0, len(original), text)
            changed += 1
    return changed


def postprocess_document(
    doc, brief, *, facts=None, slots=None, media=None, layout=True, preserve_headings=False
):
    """Shared final body pass; decisions use paragraph roles, never volume names."""
    from api.services.tenders.form_blanks import _LABEL_FIELDS
    from api.services.tenders.form_values import _fill_label_gap, _following_inline_unit
    from api.services.tenders.pdf_format import _fill_empty_label_cells, reconcile_person_field_values
    from api.services.tenders.section_materials import reconcile_generated_slots

    backed, sources = _fact_backed_brief(brief, facts)
    changed = _clean_template_residue(doc, backed)
    changed += _split_role_paragraphs(doc, preserve_headings=preserve_headings)
    person_repairs = reconcile_person_field_values(doc, backed)
    changed += len(person_repairs)
    fields = fill_inline_labeled_blanks(doc, backed)
    duration_labels = "|".join(map(re.escape, _LABEL_FIELDS["deliveryDays"]))
    duration = re.compile(
        r"(?P<label>" + duration_labels + r")\s*[:：]\s*(?P<value>\d+)(?=[，,。；;）)]|$)"
    )
    for node in list(doc.element.body.iter(qn("w:p"))):
        p = Paragraph(node, doc._body)
        text = "".join(value for _, value in _inline_nodes(p))
        for match in reversed(list(duration.finditer(text))):
            if (
                backed.deliveryDays
                and int(match["value"]) == backed.deliveryDays
                and not _following_inline_unit(node, text[match.end() :])
            ):
                _replace_inline_span(
                    p, match.start("value"), match.end("value"), match["value"] + "日历天"
                )
                changed += 1
        _fill_label_gap(node, backed, records=fields)
    for table in doc.element.body.iter(qn("w:tbl")):
        _fill_empty_label_cells(table, backed, facts)
    materials = reconcile_generated_slots(doc, backed, slots=slots, media=media)
    changed += materials["changed"]
    changed += postprocess_business_document(doc, backed, layout=False)
    changed += _normalize_structure_roles(doc, layout=False, preserve_headings=preserve_headings)
    if layout:
        changed += finalize_body_layout(
            doc, brief.documentFormat, preserve_headings=preserve_headings
        )
    result = {
        "changed": changed,
        "fields": fields,
        "sources": sources,
        "materials": materials,
        "person_repairs": person_repairs,
    }
    doc.element._postprocess_audit = result
    return result


def finalize_body_layout(doc, fmt=None, *, preserve_headings=False):
    """Run after all content writers and directory recovery on the final object."""
    changed, notes = _title_layout(doc, fmt, preserve_headings=preserve_headings)
    doc.element._layout_notes = notes
    changed += _normalize_structure_roles(doc, outline=False, preserve_headings=preserve_headings)
    changed += _align_business_signoffs(doc, preserve_headings=preserve_headings)
    notes.extend(
        "SIGNOFF_NEEDS_REVIEW paragraph=" + path
        for block in getattr(doc.element, "_signoff_audit", [])
        for path in block["pending"]
    )
    if "Technical Section Heading" in doc.styles:
        from api.services.tenders.technical_headings import restore_technical_layout

        restore_technical_layout(doc)
    return changed


def clean_visible_prompts(doc: Document) -> tuple[int, int]:
    """Remove user-facing placeholder prompts from generated body paragraphs."""
    from docx.text.paragraph import Paragraph

    from api.services.tenders.directory_guard import cover_nodes

    cover = cover_nodes(doc)

    removed = 0
    blanked = 0
    patterns = (
        re.compile(r"状态：待投标人确认"),
        re.compile(r"其他资料（待核对归属）"),
        re.compile(r"其他资料\(待核对归属\)"),
        re.compile(r"\(?（?在此粘贴扫描件）?\)?"),
        re.compile(r"\u3010\u5f85\u8865\u5145\u3011[^\n]*"),
        re.compile(r"\u5f85\u6838\u5b9e[^\n。]{0,40}"),
    )
    for element in list(doc.element.body.iter(qn("w:p"))):
        if element in cover:
            continue
        para = Paragraph(element, doc)
        original = para.text or ""
        text = original
        material_pattern = re.compile(r"对应\s*([^；\n]{1,120})；所需材料：\s*([^\n]+)")

        def material_replacement(match):
            name = match.group(2).strip()
            suffix = "" if any(word in name for word in ("扫描件", "证明", "证书")) else "扫描件"
            return f"本表后附：{name}{suffix}。"

        if (
            element.find("w:pPr/w:pBdr", element.nsmap) is None
            or not material_pattern.fullmatch(text)
        ):
            text = material_pattern.sub(material_replacement, text)
        for pattern in patterns:
            text = pattern.sub("", text)
        text = text.replace("\u3010\u5f85\u8865\u5145\u3011", "").replace("需补充材料", "")
        if text == original:
            continue
        if not text.strip():
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                removed += 1
        else:
            _clear_runs(para)
            para.add_run(text)
            blanked += 1
    return removed, blanked


def apply_uniform_border(table: Table, sz: int = 4) -> None:
    """Make table borders explicit and consistent across Word renderers."""
    tbl_pr = table._tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        table._tbl.insert(0, tbl_pr)
    for old in list(tbl_pr.findall(qn("w:tblBorders"))):
        tbl_pr.remove(old)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), str(sz))
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), "000000")
        borders.append(node)
    tbl_pr.append(borders)


def clamp_table_width(table: Table, avail_width: int) -> None:
    """Clamp tblGrid, tblW and every tcW together, leaving 2% page margin."""
    tbl = table._tbl
    grid = tbl.find(qn("w:tblGrid"))
    if grid is None:
        return
    cols = grid.findall(qn("w:gridCol"))
    widths = [int(col.get(qn("w:w"), "0") or 0) for col in cols]
    total = sum(widths)
    if total <= 0 or total <= avail_width:
        return
    target = max(1, int(avail_width * 0.98))
    ratio = target / total
    scaled = [max(1, int(width * ratio)) for width in widths]
    scaled[-1] += target - sum(scaled)
    for col, width in zip(cols, scaled, strict=True):
        col.set(qn("w:w"), str(width))
    tbl_pr = tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        tbl.insert(0, tbl_pr)
    for old in list(tbl_pr.findall(qn("w:tblW"))):
        tbl_pr.remove(old)
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:type"), "dxa")
    tbl_w.set(qn("w:w"), str(target))
    tbl_pr.append(tbl_w)
    for row in table.rows:
        for index, cell in enumerate(row.cells):
            if index >= len(scaled):
                continue
            tc_pr = cell._tc.get_or_add_tcPr()
            tc_w = tc_pr.find(qn("w:tcW"))
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                tc_pr.append(tc_w)
            tc_w.set(qn("w:type"), "dxa")
            tc_w.set(qn("w:w"), str(scaled[index]))


def normalize_table_layout(doc: Document, avail_width: int | None = None) -> None:
    """Apply width clamps and explicit single borders to generated tables."""
    if avail_width is None:
        avail_width = max(
            1,
            int(doc.sections[0].page_width.twips)
            - int(doc.sections[0].left_margin.twips)
            - int(doc.sections[0].right_margin.twips),
        )
    for table in doc.tables:
        clamp_table_width(table, avail_width)
        borders = (
            table._tbl.tblPr.find(qn("w:tblBorders")) if table._tbl.tblPr is not None else None
        )
        values = {node.get(qn("w:val"), "") for node in borders} if borders is not None else set()
        if borders is None or values & {"none", "nil", "0", ""}:
            apply_uniform_border(table)
