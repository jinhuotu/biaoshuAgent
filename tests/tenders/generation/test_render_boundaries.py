"""组卷边界与 Word 成品约束。用手工构造的段落、表格和域作为输入。"""

from unittest.mock import Mock

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    assemble,
    body_render,
    chapter_render,
    directory_guard,
    document,
    form_blanks,
    native_outline,
)
from api.services.tenders.schema import BidBrief, DocumentFormat, OutlineItem


def test_renderers_cannot_import_either_entry_point():
    graph = scan()
    prefix = "api.services.tenders."
    entries = {prefix + name for name in ("assemble", "document")}
    independent = entries | {
        prefix + name
        for name in (
            "assembly_plan",
            "assembly_finish",
            "outline_writer",
            "original_content",
            "copied_forms",
            "form_blanks",
            "directory_guard",
            "word_bookmarks",
            "word_fields",
            "word_structure",
            "format_rules",
            "title_cleanup",
        )
    }
    assert independent <= graph.keys()
    for group in cycles(graph):
        assert not independent.intersection(group), group

    # 函数内导入也参与检查，出现间接回调时直接输出依赖路径。
    roots = (independent - entries) | {
        prefix + name
        for name in (
            "body_render",
            "chapter_render",
            "word_sections",
            "word_cleanup",
            "native_format",
            "pdf_format",
            "technical_render",
            "technical_toc",
            "business_render",
            "placeholders",
            "section_materials",
        )
    }
    pending = [[root] for root in sorted(roots)]
    seen = set()
    while pending:
        path = pending.pop()
        current = path[-1]
        if current in seen:
            continue
        assert current not in entries, " -> ".join(path)
        seen.add(current)
        pending.extend([*path, child] for child in graph[current] if child not in seen)


def _field(paragraph, kind):
    node = OxmlElement("w:fldChar")
    node.set(qn("w:fldCharType"), kind)
    paragraph.add_run()._r.append(node)


def _instruction(paragraph, code):
    node = OxmlElement("w:instrText")
    node.text = code
    paragraph.add_run()._r.append(node)


def test_cross_paragraph_toc_keeps_nested_reference_and_excludes_body_and_drawing():
    doc = Document()
    start = doc.add_paragraph()
    _field(start, "begin")
    code = doc.add_paragraph()
    _instruction(code, ' TOC \\o "1-3" ')
    row = doc.add_paragraph("设备清单\t")
    _field(row, "begin")
    _instruction(row, " PAGEREF toc_items ")
    _field(row, "end")
    end = doc.add_paragraph()
    _field(end, "end")
    residual = doc.add_paragraph("报价表\t")
    _instruction(residual, " PAGEREF toc_quote ")
    doc.add_heading("设备清单", 1)
    picture = doc.add_paragraph("见附件\t")
    _instruction(picture, " PAGEREF toc_items ")
    picture.add_run()._r.append(OxmlElement("w:drawing"))

    assert directory_guard.toc_regions(doc) == [[start._p, code._p, row._p, end._p], [residual._p]]


def test_incomplete_toc_cannot_swallow_the_body():
    doc = Document()
    first = doc.add_paragraph()
    _field(first, "begin")
    _instruction(first, " TOC ")
    doc.add_heading("供货计划", 1)
    doc.add_table(rows=1, cols=2)
    assert directory_guard.toc_regions(doc) == [[first._p]]


def test_table_only_chapter_has_one_anchor_before_table(tmp_path):
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "电缆"
    for _ in range(2):
        chapter_render._anchor_section(
            doc, 0, "设备清单", "toc_items", DocumentFormat(), subset=True
        )
    path = tmp_path / "报价.docx"
    doc.save(path)
    saved = Document(path)
    assert [p.text for p in saved.paragraphs] == ["设备清单"]
    heading = saved.paragraphs[0]._p
    assert heading.getnext() is saved.tables[0]._tbl
    assert saved.tables[0].cell(0, 0).text == "电缆"
    assert heading.xpath("./w:bookmarkStart/@w:name") == ["toc_items"]
    assert len(list(saved.element.body.iter(qn("w:bookmarkEnd")))) == 1


@pytest.mark.parametrize("start,expected", [("body", [1, 4]), ("cover", [4, 7]), ("toc", [3, 6])])
def test_page_cache_uses_requested_numbering_origin(monkeypatch, start, expected):
    doc = Document()
    write = Mock()
    monkeypatch.setattr(chapter_render, "_apply_toc_page_numbers", write)
    chapter_render.fill_toc_pages(
        doc, DocumentFormat(pageNumberStart=start), estimate=lambda _: {"a": 4, "b": 7}
    )
    write.assert_called_once_with(doc, {"a": expected[0], "b": expected[1]}, pending="待更新")


def test_date_fill_does_not_use_bid_date_for_establishment():
    doc = Document()
    established = doc.add_paragraph("成立日期：____年__月__日")
    signed = doc.add_paragraph("投标日期：")
    for text in ("____", "年", "__月", "__日"):
        signed.add_run(text)
    original = established._p.xml
    notes = []
    brief = BidBrief(projectName="设备采购", bidderName="甲公司", bidDate="2026-03-09")
    for paragraph in (established, signed):
        form_blanks._fill_date_placeholders(paragraph._p, brief, notes=notes)
    assert established._p.xml == original
    assert notes == ["成立日期 无依据，已留空"]
    assert signed.text == "投标日期：2026年03月09日"


def test_body_keeps_paragraph_table_order():
    doc = Document()
    body_render._write_body(
        doc,
        "按计划交付。\n| 产品 | 数量 |\n| --- | --- |\n| 电缆 | 2 |\n交付后验收。",
        DocumentFormat(),
    )
    assert [p.text for p in doc.paragraphs] == ["按计划交付。", "交付后验收。"]
    assert len(doc.tables) == 1
    assert doc.paragraphs[0]._p.getnext() is doc.tables[0]._tbl
    assert doc.tables[0]._tbl.getnext() is doc.paragraphs[1]._p
    assert [[c.text for c in r.cells] for r in doc.tables[0].rows] == [
        ["产品", "数量"],
        ["电缆", "2"],
    ]


@pytest.mark.parametrize("native", [True, False])
def test_build_redirect_keeps_immediate_layout_without_calling_assemble(
    monkeypatch, tmp_path, native
):
    brief = BidBrief(
        projectName="设备采购",
        bidderName="甲公司",
        layoutMode="requirements",
        requirementsDriven=not native,
        outlineItems=[OutlineItem(id="p", title="供货方案", kind="unknown")],
    )
    target = tmp_path / "标书.docx"
    monkeypatch.setattr(native_outline, "prefer_native_format", lambda _: native)
    monkeypatch.setattr(assemble, "assemble_bid_docx", Mock(side_effect=AssertionError("重复分流")))
    render = Mock(return_value=(target, ["已写入"]))
    monkeypatch.setattr(document, "render_volume", render)
    media = {}
    result = document.build_bid_docx(
        brief, target, volume="technical", catalog_media=media, defer_layout=True
    )
    assert result == (target, ["已写入"])
    render.assert_called_once()
    assert render.call_args.kwargs["volume"] == "technical"
    assert render.call_args.kwargs["catalog_media"] is media
    assert render.call_args.kwargs["defer_layout"] is False
    assert (render.call_args.args[0] is brief) is native


def test_empty_ordinary_outline_uses_fixed_template_once(monkeypatch, tmp_path):
    brief = BidBrief(
        projectName="设备采购", bidderName="甲公司", layoutMode="chapter5", bidBondYuan=0
    )
    target = tmp_path / "商务卷.docx"
    fixed = Mock(return_value=(target, ["已填模板"]))
    finish = Mock(return_value=(target, ["已填模板"]))
    monkeypatch.setattr(document, "_build_fixed_template", fixed)
    monkeypatch.setattr(document, "finish_assembly", finish)
    monkeypatch.setattr(document, "build_bid_docx", Mock(side_effect=AssertionError("重复分流")))
    media = {}
    result = assemble.assemble_bid_docx(
        brief, target, catalog_slots=[], catalog_media=media, defer_layout=True
    )
    assert result == (target, ["已填模板"])
    fixed.assert_called_once()
    assert fixed.call_args.args == (brief, target)
    assert fixed.call_args.kwargs["catalog_media"] is media
    finish.assert_called_once()
    assert finish.call_args.args[1].defer_layout is True
    assert finish.call_args.args[2] == ["已填模板"]
