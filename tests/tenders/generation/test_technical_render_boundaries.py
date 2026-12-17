"""用手工指定的单元格、工期、章节顺序和书签验证技术正文写入。"""

from io import BytesIO
from unittest.mock import Mock

import pytest
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt, Twips
from PIL import Image
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    assets,
    body_render,
    body_tables,
    format_source,
    technical_render,
    technical_schedule,
)
from api.services.tenders.schema import BidBrief, DocumentFormat
from api.services.tenders.scoring_quality import scoring_uniqueness


def test_body_and_technical_writers_do_not_import_generation_or_finalization():
    graph = scan()

    def names(*modules):
        return {"api.services.tenders." + name for name in modules}

    shared = names(
        "body_tables",
        "technical_anonymity",
        "technical_headings",
        "technical_intro",
        "technical_schedule",
        "toc_projection",
        "scoring_quality",
    )
    body = names("body_render")
    technical = names("technical_render")
    finish = names("technical_toc", "word_cleanup")
    upstream = names(
        "assemble",
        "document",
        "generate",
        "native_format",
        "pdf_format",
        "technical_package",
        "scoring_points",
        "gen_tech_plan",
    )
    independent = body | technical | shared | finish
    assert independent | upstream <= graph.keys()
    for group in cycles(graph):
        assert independent.isdisjoint(group), group

    # 对间接依赖也检查完整路径，防止兼容入口把生成流程重新带入底层。
    for roots, forbidden in (
        (shared, body | technical | finish | upstream),
        (body, technical | finish | upstream | names("technical_schedule", "technical_anonymity")),
        (technical, body | finish | upstream),
        (finish | names("pdf_format"), technical),
    ):
        seen = set()
        pending = [[root] for root in roots]
        while pending:
            path = pending.pop()
            node = path[-1]
            if node in seen:
                continue
            assert node not in forbidden, " -> ".join(path)
            seen.add(node)
            pending.extend([*path, child] for child in graph[node] if child not in seen)


def test_pipe_rows_without_separator_stay_text_and_valid_rows_keep_order():
    text = "段首\n|普通|文字|\n|甲|乙|\n说明\n|阶段|说明|\n|:--|--:|\n|准备|甲\\|乙|\n段尾"
    assert list(body_tables.markdown_blocks(text)) == [
        "段首",
        "|普通|文字|",
        "|甲|乙|",
        "说明",
        {"columns": ["阶段", "说明"], "rows": [["准备", "甲\\|乙"]]},
        "段尾",
    ]


def test_body_table_ends_before_signoff_and_pads_short_rows():
    doc = Document()
    lines = ["|项目|说明|", "|--|--|", "|准备|甲\\|乙|", "|交付|", "投标人签字："]
    end = body_render._try_write_pipe_table(doc, lines, 0, fmt=DocumentFormat(bodySizePt=12))
    assert end == 4
    (table,) = doc.tables
    assert [[c.text for c in row.cells] for row in table.rows] == [
        ["项目", "说明"],
        ["准备", "甲乙"],
        ["交付", ""],
    ]
    assert not table.autofit
    for index, row in enumerate(table.rows):
        run = row.cells[0].paragraphs[0].runs[0]
        assert run.font.size == Pt(12)
        assert run.bold == (index == 0)


def test_table_uses_anchor_section_and_returns_continuation_node():
    doc = Document()
    section = doc.sections[0]
    section.page_width = Twips(12000)
    section.left_margin = section.right_margin = Twips(1000)
    anchor = doc.add_paragraph("第一节")
    tail = doc.add_paragraph("原有尾段")
    doc.add_section().page_width = Twips(18000)
    cursor = body_tables.insert_table(
        doc,
        anchor._p,
        {"columns": ["甲", "乙"], "rows": [["1", "2"]]},
        Pt(11),
    )
    (table,) = doc.tables
    assert cursor is table._tbl
    assert anchor._p.getnext() is cursor and cursor.getnext() is tail._p
    assert [c.width.twips for c in table.columns] == [5000, 5000]


@pytest.mark.parametrize("anonymous", [True, False])
def test_scoring_chapter_replaces_only_the_plan_and_keeps_tail(monkeypatch, anonymous):
    monkeypatch.setattr(assets, "load_invitation_text", lambda _: "计划工期：10日历天。")
    lookup = Mock(side_effect=AssertionError("保留原件标题时不应读取格式章"))
    monkeypatch.setattr(format_source, "word_format_file", lookup)
    title = "施工进度计划"
    doc = Document()
    doc.add_heading(title, 1)
    doc.add_paragraph("原有尾段")
    brief = BidBrief(
        bidderName="甲方测试有限公司",
        techAnonymous=anonymous,
        technicalPackage={
            "template_kind": "chapter_heading",
            "chapters": [{"title": title}],
            "sections": [
                {
                    "id": "s1",
                    "chapter": title,
                    "title": "施工安排",
                    "body": "甲方测试有限公司负责核查。\n|阶段|工作|时间|记录|\n|---|---|---|---|\n"
                    "|旧阶段|核对|D4|凭据|\n后续正文。\n|材料|单位|\n|--|--|\n|零件|个|",
                }
            ],
            "tables": [
                {
                    "columns": ["阶段", "任务", "时间", "核验"],
                    "rows": [["进场", "甲方测试有限公司复核", "D2", "进场清单"]],
                }
            ],
        },
    )
    notes = technical_render.render(doc, brief, preserve_headings=True)
    lookup.assert_not_called()
    assert not any("进度表缺项" in n for n in notes)
    schedule, other = doc.tables
    assert [c.text for c in schedule.rows[0].cells] == [
        "阶段",
        "工作内容",
        "时间安排",
        "执行与核验方式",
    ]
    assert [c.text for c in schedule.rows[1].cells] == [
        "进场",
        "复核" if anonymous else "甲方测试有限公司复核",
        "D2",
        "进场清单",
    ]
    assert [c.text for c in other.rows[1].cells] == ["零件", "个"]
    assert "旧阶段" not in doc.element.xml
    assert ("甲方测试有限公司" in doc.element.xml) == (not anonymous)
    assert doc.paragraphs[-1].text == "原有尾段"
    assert doc.paragraphs[-2].text == "后续正文。"
    assert doc.paragraphs[-2]._p.getprevious() is schedule._tbl
    assert doc.paragraphs[-2]._p.getnext() is other._tbl
    assert [m.get(qn("w:name")) for m in doc.element.iter(qn("w:bookmarkStart"))] == [
        "toc_technical_chapter_0",
        "toc_technical_s1",
    ]
    assert brief.technicalPackage["qa"]["scoringItems"] == [
        {"id": "s1", "title": "施工安排", "degraded": False},
    ]


@pytest.mark.parametrize(
    "when,missing",
    [
        ("D10", False),
        ("D11", True),
        ("D0", True),
        ("3工作日", True),
        ("2026年12月", True),
    ],
)
def test_markdown_schedule_must_fit_contract_duration(when, missing):
    points = [
        {"id": "p", "title": "进度", "body": f"|阶段|时间|记录|\n|--|--|--|\n|进场|{when}|签收单|"}
    ]
    result = technical_schedule.choose_schedule("施工计划", points, {}, "10日历天")
    assert result.missing is missing
    assert result.table is None
    assert not result.replace


def test_prose_requires_timing_work_and_evidence_in_the_source():
    points = [
        {"id": "one", "title": "进度", "body": "进场前，核对设备，留存设备清单。"},
        {"id": "two", "title": "交付", "body": "交付后，复核数量，保存交付记录。"},
    ]
    plan = technical_schedule.choose_schedule("实施计划", points, {}, "10日历天")
    assert plan.point_id == "one"
    assert plan.table["rows"] == [
        ["进场", "核对设备", "进场前", "设备清单"],
        ["交付", "复核数量", "交付后", "交付记录"],
    ]
    assert technical_schedule.choose_schedule("实施计划", points[:1], {}, "10日历天").missing


def test_orphan_image_cleanup_does_not_remove_a_referenced_scan():
    doc = Document()
    # DOCX 模板自带的文档缩略图属于包元数据，不属于正文图片。
    metadata = {
        p.partname: p.blob for p in doc.part.package.parts if p.partname.startswith("/docProps/")
    }
    for color in ("red", "blue"):
        data = BytesIO()
        Image.new("RGB", (10, 10), color).save(data, format="PNG")
        doc.add_picture(data)
    last = doc.paragraphs[-1]._p
    last.getparent().remove(last)
    technical_render.prune_unreferenced_images(doc)
    parts = doc.part.package.parts
    assert {p.partname: p.blob for p in parts if p.partname.startswith("/docProps/")} == metadata
    images = [part for part in parts if part.partname.startswith("/word/media/")]
    assert len(images) == 1
    assert Image.open(BytesIO(images[0].blob)).getpixel((0, 0)) == (255, 0, 0)


def test_scoring_overlap_uses_the_rendered_text_and_strict_thresholds():
    # 第一对有四个共同二元组、五个不同二元组。0.8 恰好不触发严重告警。
    report = scoring_uniqueness(["甲乙丙丁戊己", "甲乙，丙丁戊。", "甲乙丙丁戊己"])
    assert report == {
        "pairwise": [
            {"i": 0, "j": 1, "jaccard": 0.8},
            {"i": 0, "j": 2, "jaccard": 1.0},
            {"i": 1, "j": 2, "jaccard": 0.8},
        ],
        "max_jaccard": 1.0,
        "max_pair": [0, 2],
        "common_prefix_len": 5,
        "dup_count": 3,
        "severe_count": 1,
    }
