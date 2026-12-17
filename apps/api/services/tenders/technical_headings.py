"""技术章与评分小节的显示标题、样式和最终缩进。"""

from copy import deepcopy

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

from api.services.tenders.outline import subset_toc_titles
from api.services.tenders.schema import OutlineItem
from api.services.tenders.title_cleanup import is_section_heading, strip_title_tail


def _child_heading_style(doc, parent):
    for style in doc.styles:
        name = (style.name or "").lower()
        if name in {"heading 2", "标题 2", "heading2", "标题2"}:
            return style
    return parent.style


def _package_display_titles(package):
    from api.services.tenders.style_roles import clean_generated_text

    rows = []
    refs = []
    for chapter_index, chapter in enumerate(package.get("chapters", [])):
        chapter_title = str(chapter.get("title", "")).strip()
        rows.append(
            OutlineItem(
                id=f"chapter-{chapter_index}", title=clean_generated_text(chapter_title), level=1
            )
        )
        refs.append(("chapter", chapter_title))
        for point in [p for p in package.get("sections", []) if p.get("chapter") == chapter_title]:
            point_id = str(point.get("id", ""))
            rows.append(
                OutlineItem(
                    id=point_id, title=clean_generated_text(str(point.get("title", ""))), level=2
                )
            )
            refs.append(("point", point_id))
    shows = subset_toc_titles(rows)
    chapter_titles = {}
    point_titles = {}
    for (kind, ref), shown in zip(refs, shows, strict=True):
        if kind == "chapter":
            chapter_titles[ref] = shown
        else:
            point_titles[ref] = shown
    return chapter_titles, point_titles


def _replace_paragraph_text(paragraph, value):
    from api.services.tenders.style_roles import clean_generated_text

    value = clean_generated_text(value)
    runs = paragraph.runs
    if not runs:
        paragraph.add_run(value)
        return
    runs[0].text = value
    for run in runs[1:]:
        run.text = ""


def upgrade_section(doc, heading, original_text, ordinal, brief, notes):
    """长段保留正文形态。只给原件未编号的小节补序号。"""
    if len(original_text) > 40:
        notes.append(f"技术小节标题排版跳过：原段落超过40字，需人工核对：{original_text[:40]}")
        return
    props = heading._p.get_or_add_pPr()
    if props.find(qn("w:numPr")) is None and not is_section_heading(heading.text):
        _replace_paragraph_text(heading, f"（{ordinal}）" + heading.text)
    # A distinct semantic style lets final layout retain child alignment.
    section_style = "Technical Section Heading"
    if section_style not in doc.styles:
        from docx.enum.style import WD_STYLE_TYPE

        style = doc.styles.add_style(section_style, WD_STYLE_TYPE.PARAGRAPH)
        style.base_style = (
            doc.styles["List Paragraph"]
            if heading.style.name in {"Heading 1", "Heading 2"}
            else heading.style
        )
    heading.style = section_style
    outline = props.find(qn("w:outlineLvl"))
    if outline is None:
        outline = OxmlElement("w:outlineLvl")
        props.append(outline)
    outline.set(qn("w:val"), "1")
    for run in heading.runs:
        run.bold = True
        run.font.size = Pt(min(14, max(12, brief.documentFormat.bodySizePt + 2)))
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    heading.alignment = WD_ALIGN_PARAGRAPH.LEFT
    heading.paragraph_format.space_before = Pt(6)
    heading.paragraph_format.space_after = Pt(6)
    indent = props.find(qn("w:ind"))
    if indent is None:
        indent = OxmlElement("w:ind")
        props.append(indent)
    for attribute in ("hanging", "hangingChars", "leftChars", "rightChars"):
        indent.attrib.pop(qn("w:" + attribute), None)
    for attribute in ("left", "right", "firstLine", "firstLineChars"):
        indent.set(qn("w:" + attribute), "0")
    for tabs in list(props.findall(qn("w:tabs"))):
        props.remove(tabs)


def prepare_source_heading(doc, heading, display_title, original, ordinal, brief, notes):
    """原件段落属性可恢复，当前文档的自动编号需要保留。"""
    original_text = heading.text
    props = heading._p.pPr
    numbering = props.find(qn("w:numPr")) if props is not None else None
    numbering = deepcopy(numbering) if numbering is not None else None
    _replace_paragraph_text(heading, strip_title_tail(display_title))
    if original is not None:
        current = heading._p.pPr
        source_props = original._p.pPr
        if _signature(current) != _signature(source_props):
            if current is not None:
                heading._p.remove(current)
            if source_props is not None:
                heading._p.insert(0, deepcopy(source_props))
    if numbering is not None:
        props = heading._p.get_or_add_pPr()
        for numbered in list(props.findall(qn("w:numPr"))):
            props.remove(numbered)
        props.append(numbering)
    upgrade_section(doc, heading, original_text, ordinal, brief, notes)


def _signature(props):
    return (
        None
        if props is None
        else [(node.tag, sorted(node.attrib.items())) for node in props.iter()]
    )


def restore_technical_layout(doc):
    """最终排版后仅恢复明确标注过的技术小节和正文对齐方式。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    for paragraph in doc.paragraphs:
        if paragraph.style.name == "Technical Section Heading":
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
            continue
        if paragraph.style.name not in {"Normal", "List Paragraph", "Body Text"}:
            continue
        props = paragraph._p.pPr
        indent = props.find(qn("w:ind")) if props is not None else None
        if indent is None or indent.get(qn("w:firstLineChars")) != "200":
            continue
        if any(
            list(paragraph._p.iter(qn("w:" + tag)))
            for tag in ("drawing", "pict", "fldChar", "instrText", "fldSimple")
        ):
            continue
        paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
