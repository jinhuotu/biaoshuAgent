"""技术卷写入入口。评分章节和原版要点分别落位，共用正文写入与质量检查。"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.text.paragraph import Paragraph

from api.services.tenders import format_source
from api.services.tenders.body_tables import insert_table
from api.services.tenders.body_tables import markdown_blocks as _markdown_blocks
from api.services.tenders.chapter_render import _run
from api.services.tenders.form_blanks import _el_text as text
from api.services.tenders.format_rules import peel_toc_lead
from api.services.tenders.format_rules import technical_chapter_key as chapter_key
from api.services.tenders.format_rules import technical_title_key as key
from api.services.tenders.scoring_quality import scoring_uniqueness
from api.services.tenders.technical_anonymity import anonymous_text, prune_unreferenced_images
from api.services.tenders.technical_headings import (
    _child_heading_style,
    _package_display_titles,
    _replace_paragraph_text,
    prepare_source_heading,
    upgrade_section,
)
from api.services.tenders.technical_headings import (
    restore_technical_layout as restore_technical_layout,
)
from api.services.tenders.technical_intro import chapter_intro
from api.services.tenders.technical_schedule import (
    _schedule_cells,
    _within_duration,
    chapter_schedules,
    choose_schedule,
    contract_duration,
    schedule_date_note,
)
from api.services.tenders.title_cleanup import strip_title_tail, typeset_body
from api.services.tenders.word_bookmarks import _bookmark_paragraph

logger = logging.getLogger("api.tenders.technical_render")


def _clean(value, brief):
    return anonymous_text(value, brief) if brief.techAnonymous else str(value)


def _schedule_date_note(brief):
    from api.services.tenders.assets import load_invitation_text

    return schedule_date_note(load_invitation_text(brief.invitationId), brief.deliveryDays)


def _insert_progress_table(doc, cursor, table_data, size, brief=None):
    """暗标逐格清理身份。普通正文可直接使用共用写入器。"""
    if brief is None:
        return insert_table(doc, cursor, table_data, size)
    return insert_table(
        doc,
        cursor,
        table_data,
        size or Pt(brief.documentFormat.bodySizePt),
        clean=lambda value: _clean(value, brief),
    )


def _after(
    doc, node, body, brief, *, size=None, schedule=None, replace_schedule=False, duration=None
):
    """逐块追加到移动的锚点后。替换计划表时只写一次，原有后续段落留在末尾。"""
    from api.services.tenders.style_roles import clean_generated_text, most_common_body_style

    cursor = node
    body_style = most_common_body_style(doc)

    for block in _markdown_blocks(body):
        if isinstance(block, dict):
            cells = _schedule_cells(block) if duration is not None else None
            if cells and replace_schedule:
                if schedule:
                    cursor = _insert_progress_table(doc, cursor, schedule, size, brief)
                    schedule = None
                continue
            if cells and not _within_duration(cells, duration):
                continue
            cursor = _insert_progress_table(doc, cursor, block, size, brief)
            continue
        line = clean_generated_text(block)
        if not line.strip():
            continue
        el = OxmlElement("w:p")
        cursor.addnext(el)
        para = Paragraph(el, doc)
        # 正文沿用源文档的正文样式，不能继承上一标题的编号或分页属性。
        props = node.find(qn("w:pPr"))
        if props is not None:
            copy = deepcopy(props)
            for tag in ["pStyle", "numPr", "outlineLvl", "pageBreakBefore", "keepNext", "sectPr"]:
                for child in list(copy.findall(qn("w:" + tag))):
                    copy.remove(child)
            if body_style:
                p_style = OxmlElement("w:pStyle")
                p_style.set(qn("w:val"), doc.styles[body_style].style_id)
                copy.insert(0, p_style)
            el.append(copy)
        run = para.add_run(_clean(line, brief))
        if size is not None:
            run.font.size = size
            run.bold = False
        cursor = el
        if schedule and not replace_schedule:
            cursor = _insert_progress_table(doc, cursor, schedule, size, brief)
            schedule = None
    if schedule:
        cursor = _insert_progress_table(doc, cursor, schedule, size, brief)
    return cursor


def _clean_machine_paragraphs(doc):
    from api.services.tenders.style_roles import clean_generated_text, machine_trace_hits

    removed = 0
    for paragraph in list(doc.paragraphs):
        if not machine_trace_hits(paragraph.text):
            continue
        cleaned = clean_generated_text(paragraph.text)
        if cleaned:
            _replace_paragraph_text(paragraph, cleaned)
        else:
            parent = paragraph._p.getparent()
            if parent is not None:
                parent.remove(paragraph._p)
                removed += 1
    return removed


def _font(size):
    from pathlib import Path

    from PIL import ImageFont

    for path in [
        Path("C:/Windows/Fonts/simsun.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]:
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def _diagram(package, kind, brief):
    from PIL import Image, ImageDraw

    if kind == "schedule":
        stages = package["stages"]
        positions = {}
        # Dependency levels produce a true network, not an illustration prompt.
        levels = {}
        for s in stages:
            levels[str(s["id"])] = 1 + max([levels[str(d)] for d in s.get("dependsOn", [])] + [-1])
        width = 490
        for index, s in enumerate(stages):
            positions[str(s["id"])] = (60 + (index % 3) * width, 50 + (index // 3) * 280)
        height = 150 + ((len(stages) + 2) // 3) * 280
        image = Image.new("RGB", (1600, height), "white")
        draw = ImageDraw.Draw(image)
        font = _font(36)
        for s in stages:
            x, y = positions[str(s["id"])]
            for dep in s.get("dependsOn", []):
                a, b = positions[str(dep)]
                if b == y:
                    draw.line((a + 440, b + 100, x, y + 100), fill="black", width=3)
                    draw.polygon([(x, y + 100), (x - 14, y + 92), (x - 14, y + 108)], fill="black")
                else:
                    draw.line(
                        [(a + 220, b + 215), (a + 220, b + 240), (x + 220, b + 240), (x + 220, y)],
                        fill="black",
                        width=3,
                    )
                    draw.polygon([(x + 220, y), (x + 212, y - 14), (x + 228, y - 14)], fill="black")
        for s in stages:
            x, y = positions[str(s["id"])]
            draw.rectangle((x, y, x + 440, y + 215), outline="black", width=3)
            label = _clean(s["name"], brief)
            draw.text(
                (x + 10, y + 12),
                "\n".join(label[i : i + 11] for i in range(0, len(label), 11)),
                fill="black",
                font=font,
            )
            draw.text(
                (x + 10, y + 165), f"D{s['startDay']} - D{s['endDay']}", fill="black", font=font
            )
        draw.text(
            (70, height - 55),
            "D：相对开工日；箭头表示前置依赖，开工日期按确认指令执行。",
            fill="black",
            font=font,
        )
    else:
        image = Image.new("RGB", (1600, 1000), "white")
        draw = ImageDraw.Draw(image)
        font = _font(36)
        draw.rectangle((50, 50, 1550, 900), outline="black", width=4)
        for z in package["zones"]:
            x, y = 50 + int(float(z["x"]) * 1500), 50 + int(float(z["y"]) * 850)
            w, h = int(float(z["w"]) * 1500), int(float(z["h"]) * 850)
            draw.rectangle((x, y, min(1550, x + w), min(900, y + h)), outline="black", width=3)
            label = _clean(z["name"], brief)
            step = max(3, w // 38)
            draw.text(
                (x + 10, y + 15),
                "\n".join(label[i : i + step] for i in range(0, len(label), step)),
                fill="black",
                font=font,
            )
        draw.text(
            (60, 940),
            "示意布置；尺寸、位置及安全距离须按确认图纸与现场复核。",
            fill="black",
            font=font,
        )
    stream = BytesIO()
    image.save(stream, format="PNG")
    stream.seek(0)
    return stream


def _render_chapters(doc, brief, chapter_titles, point_titles, preserve_headings, notes):
    """沿正文中的章标题插入导语和评分项。重复度只统计实际写入的正文段落。"""
    from api.services.tenders.assets import load_invitation_text
    from api.services.tenders.directory_guard import toc_regions as _regions

    package = brief.technicalPackage
    toc_nodes = {node for region in _regions(doc) for node in region}
    chapter_nodes = {
        chapter_key(p.text): p for p in doc.paragraphs if p._p not in toc_nodes and p.text.strip()
    }
    size = Pt(brief.documentFormat.bodySizePt)
    rendered = {}
    chapters = list(package.get("chapters", []) or [])
    invitation = load_invitation_text(brief.invitationId) or ""
    duration = contract_duration(invitation)
    points_by_chapter = {
        c["title"]: [p for p in package["sections"] if p["chapter"] == c["title"]] for c in chapters
    }
    plans = chapter_schedules(chapters, points_by_chapter, package.get("tables", []), duration)
    numbered_refs = {
        variant: peel_toc_lead(title)
        for title, display in chapter_titles.items()
        for variant in (title, display)
        if variant != peel_toc_lead(variant)
    }
    for chapter_index, chapter in enumerate(chapters):
        head = chapter_nodes.get(chapter_key(chapter["title"]))
        if head is None:
            raise ValueError("技术评分章未找到落位：" + chapter["title"])
        if not preserve_headings:
            head.style = "Heading 1"
            _replace_paragraph_text(
                head, strip_title_tail(_clean(chapter_titles[chapter["title"]], brief))
            )
        _bookmark_paragraph(head, f"toc_technical_chapter_{chapter_index}")
        cursor = head._p
        display_title = chapter_titles.get(chapter["title"], chapter["title"])
        cursor = _after(
            doc,
            cursor,
            chapter_intro(
                chapter["title"],
                brief,
                display_title=display_title,
                first=chapter is chapters[0],
                source=invitation,
                duration=duration,
            ),
            brief,
            size=size,
        )
        chapter_points = points_by_chapter[chapter["title"]]
        schedule = choose_schedule(chapter["title"], chapter_points, plans, duration)
        if schedule.missing:
            notes.append(f"技术卷进度表缺项：{head.text}缺少可对应的阶段、工作、时间安排和核验证据")
        for point_index, point in enumerate(chapter_points, 1):
            el = OxmlElement("w:p")
            cursor.addnext(el)
            sub = Paragraph(el, doc)
            sub.style = _child_heading_style(doc, head)
            _run(
                sub,
                strip_title_tail(_clean(point_titles[point["id"]], brief)),
                size=None,
                bold=False,
                font=brief.documentFormat.fontName,
            )
            upgrade_section(doc, sub, point["title"], point_index, brief, notes)
            cursor = el
            body = point["body"]
            for ref, bare in numbered_refs.items():
                body = body.replace("“" + ref + "”", "“" + bare + "”").replace(
                    '"' + ref + '"', '"' + bare + '"'
                )
            selected = point["id"] == schedule.point_id
            cursor = _after(
                doc,
                cursor,
                body,
                brief,
                size=size,
                schedule=schedule.table if selected else None,
                replace_schedule=selected and schedule.replace,
                duration=duration,
            )
            body_lines = []
            node = el
            while node is not cursor:
                node = node.getnext()
                if node.tag == qn("w:p"):
                    body_lines.append(Paragraph(node, doc).text)
            rendered[point["id"]] = "\n".join(body_lines)
            _bookmark_paragraph(sub, "toc_technical_" + point["id"])
    return [rendered[point["id"]] for point in package["sections"]]


def _render_source_points(
    doc, brief, point_titles, original_headings, markers, preserve_headings, notes
):
    """原版要点按标题匹配，已有正文书签的要点不再重复插入。"""
    paragraphs = list(doc.paragraphs)
    package = brief.technicalPackage
    for point_index, point in enumerate(package["sections"], 1):
        marker = "technical_" + point["id"]
        head_marker = "toc_technical_" + point["id"]
        heading = next(
            (
                p
                for p in paragraphs
                if chapter_key(p.text) == chapter_key(point["title"]) and "PAGEREF" not in p._p.xml
            ),
            None,
        )
        if heading is None:
            raise ValueError("技术要点未找到原版落位：" + point["title"])
        if not preserve_headings:
            prepare_source_heading(
                doc,
                heading,
                point_titles.get(point.get("id"), point["title"]),
                original_headings.get(key(point["title"])),
                point_index,
                brief,
                notes,
            )
        if head_marker not in markers:
            _bookmark_paragraph(heading, head_marker)
        if marker in markers:
            continue
        _after(doc, heading._p, point["body"], brief)
        first = heading._p.getnext()
        if first.tag != qn("w:p"):
            first = heading._p
        _bookmark_paragraph(Paragraph(first, doc), marker)


def _fill_source_tables(doc, brief, markers):
    """只填原表空白数据格，保留表头、列顺序和已填值。"""
    package = brief.technicalPackage
    for spec in package.get("tables", []):
        heading = next(
            (
                p
                for p in doc.paragraphs
                if p.text.strip() == spec["title"] and "PAGEREF" not in p._p.xml
            ),
            None,
        )
        node = heading._p.getnext() if heading else None
        while (
            node is not None
            and node.tag == qn("w:p")
            and not re.match(r"^附[表件]", text(node).strip())
        ):
            node = node.getnext()
        if node is None or node.tag != qn("w:tbl"):
            raise ValueError("技术附表未找到原版表格：" + spec["title"])
        from docx.table import Table

        table = Table(node, doc)
        for index, values in enumerate(spec["rows"][: spec["capacity"]], spec["firstDataRow"]):
            for cell, value in zip(table.rows[index].cells, values, strict=False):
                if cell.text.strip():
                    continue
                paragraph = cell.paragraphs[0]
                run = paragraph.runs[0] if paragraph.runs else paragraph.add_run()
                run.text = _clean(value, brief)
        if spec.get("note") and "technical_" + spec["id"] not in markers:
            end = _after(doc, node, "拟投入计划说明：" + spec["note"], brief)
            _bookmark_paragraph(Paragraph(end, doc), "technical_" + spec["id"])


def _render_figures(doc, brief, markers):
    """暗标先移除来源不明的扫描图，再按技术包中的计划数据绘图。"""
    package = brief.technicalPackage
    if brief.techAnonymous:
        # Unknown source/library scans may expose identity in pixels. Generated
        # diagrams are added only after this pass and carry no identity fields.
        for tag in ["drawing", "pict"]:
            for el in list(doc.element.body.iter(qn("w:" + tag))):
                p = next(el.iterancestors(qn("w:p")), None)
                if p is not None and any(
                    m.get(qn("w:name"), "").startswith("technical_figure_")
                    for m in p.iter(qn("w:bookmarkStart"))
                ):
                    continue
                el.getparent().remove(el)
    for figure in package.get("figures", []):
        marker = "technical_figure_" + figure["kind"]
        if marker in markers:
            continue
        heading = next(
            (
                p
                for p in doc.paragraphs
                if p.text.strip() == figure["title"] and "PAGEREF" not in p._p.xml
            ),
            None,
        )
        if heading is None:
            continue
        node = heading._p
        cursor = node.getnext()
        while (
            cursor is not None
            and cursor.tag == qn("w:p")
            and not re.match(r"^附[表件]", text(cursor).strip())
        ):
            node = cursor
            cursor = cursor.getnext()
        el = OxmlElement("w:p")
        node.addnext(el)
        p = Paragraph(el, doc)
        p.add_run().add_picture(_diagram(package, figure["kind"], brief), width=Cm(15))
        _bookmark_paragraph(p, marker)
        if figure["kind"] == "schedule":
            explanation = _schedule_date_note(brief) + "；".join(
                f"{s['name']}：第{s['startDay']}—{s['endDay']}日" for s in package["stages"]
            )
            explanation += (
                "。以上为相对开工日的拟定节点，实际日期按经确认的开工指令与实施条件换算。"
            )
        else:
            explanation = package.get("note", "")
        _after(doc, el, explanation, brief)


def render(doc, brief, *, preserve_headings=False):
    """根据已有技术包选择写入方式，不在渲染阶段重新起草或生成评分点。"""
    package = brief.technicalPackage
    machine_removed = _clean_machine_paragraphs(doc)
    chapter_titles, point_titles = _package_display_titles(package)
    notes = []
    if machine_removed:
        notes.append(f"技术卷已清理评分提示语 {machine_removed} 段")
    if not brief.techAnonymous:
        from api.services.tenders.company_identity import foreign_bidder
        from common.errors import AppError, ErrorCode

        if any(foreign_bidder(p["body"], brief.bidderName) for p in package["sections"]):
            raise AppError(
                ErrorCode.VALIDATION,
                "技术明标正文出现其他投标人身份，请核对后重新起草",
                status_code=422,
            )
    # 保留原题时跳过格式章读取，否则从同一份原件恢复段落属性。
    source_path = None if preserve_headings else format_source.word_format_file(brief.invitationId)
    source = Document(source_path) if source_path else None
    if package.get("template_kind") == "chapter_heading":
        texts = _render_chapters(doc, brief, chapter_titles, point_titles, preserve_headings, notes)
        uniqueness = scoring_uniqueness(texts)
        package["qa"] = {
            "scoringUniqueness": uniqueness,
            "scoringItems": [
                {
                    "id": point["id"],
                    "title": point["title"],
                    "degraded": bool(point.get("degraded")),
                }
                for point in package["sections"]
            ],
        }
        summary = f"技术卷：已写入 {len(package['sections'])} 个评分项"
    else:
        markers = {m.get(qn("w:name")) for m in doc.element.iter(qn("w:bookmarkStart"))}
        originals = {key(p.text): p for p in source.paragraphs} if source is not None else {}
        _render_source_points(
            doc, brief, point_titles, originals, markers, preserve_headings, notes
        )
        _fill_source_tables(doc, brief, markers)
        _render_figures(doc, brief, markers)
        # 原版的去重检查使用原始要点，保留技术包已有的其他质量记录。
        uniqueness = scoring_uniqueness(
            [str(point.get("body", "")) for point in package.get("sections", [])]
        )
        package.setdefault("qa", {})["scoringUniqueness"] = uniqueness
        summary = (
            f"技术卷：已写入 {len(package['sections'])} 个原版要点、"
            f"{len(package['tables'])} 个附表及 {len(package['figures'])} 张计划图"
        )

    logger.warning(
        "技术评分项正文重复度：max=%.3f dup=%d severe=%d",
        uniqueness["max_jaccard"],
        uniqueness["dup_count"],
        uniqueness["severe_count"],
    )
    notes.append(
        f"{summary}；重复度 max={uniqueness['max_jaccard']:.3f} "
        f"dup={uniqueness['dup_count']} severe={uniqueness['severe_count']}"
    )
    if uniqueness["severe_count"] > 0:
        notes.append("内容重复度超标")
    prune_unreferenced_images(doc)
    logger.info("technical body typeset: %s", typeset_body(doc, brief.documentFormat))
    return notes


def sync_toc(doc, brief):
    """兼容旧调用，只同步目录，不触发交付清理。"""
    from api.services.tenders.toc_projection import sync

    return sync(doc, brief)
