"""原件、章节归属和实际输出的边界。预期标题、位置和文件内容均由样例独立指定。"""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    format_index,
    format_source,
    material_ownership,
    pdf_format,
    placeholders,
    scan_placement,
    section_index,
    section_materials,
    slot_files,
)
from api.services.tenders.schema import PlaceholderItem


def test_original_readers_and_attachment_writers_do_not_import_builders():
    graph = scan()
    prefix = "api.services.tenders."

    def names(*modules):
        return {prefix + name for name in modules}

    readers = names("format_index", "format_source", "form_values", "section_index")
    writers = names("material_placement", "section_materials", "placeholders", "scan_placement")
    ownership = names("material_ownership")
    builders = names("pdf_format", "native_format", "assemble", "document")
    assert readers | writers | ownership | builders <= graph.keys()
    for group in cycles(graph):
        assert not (readers | writers | ownership).intersection(group), group
    assert prefix + "pdf_format" not in graph[prefix + "native_format"]

    # 也检查通过第三方模块间接回到上层的路径，局部 import 不能绕过约束。
    for roots, forbidden in (
        (readers, builders | writers | ownership),
        (ownership, builders | writers),
        (writers, builders),
    ):
        pending = [[node] for node in roots]
        seen = set()
        while pending:
            path = pending.pop()
            node = path[-1]
            if node in seen:
                continue
            assert node not in forbidden, " -> ".join(path)
            seen.add(node)
            pending.extend([*path, child] for child in graph[node] if child not in seen)


@pytest.mark.parametrize("tables", [True, False])
def test_format_section_ignores_directory_and_stops_at_next_chapter(tmp_path, tables):
    doc = Document()
    doc.add_paragraph("第六章 投标文件格式\t12")
    doc.add_heading("第五章 采购要求", 1)
    doc.add_paragraph("采购人内部说明。")
    doc.add_heading("第六章 投标文件格式", 3)
    doc.add_paragraph("一、报价表")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "含税金额"
    doc.add_heading("第七章 合同条款", 1)
    doc.add_paragraph("合同正文。")
    path = tmp_path / "原件.docx"
    doc.save(path)
    original = path.read_bytes()

    title, content = format_index.word_format_section(path, include_table_text=tables)
    assert title == "第六章 投标文件格式"
    expected = ["第六章 投标文件格式", "一、报价表"]
    if tables:
        expected.append("含税金额")
    assert content.splitlines() == expected
    assert path.read_bytes() == original


def test_paste_instructions_use_the_selected_original_and_preserve_input(tmp_path, monkeypatch):
    doc = Document()
    doc.add_paragraph("附件目录")
    doc.add_paragraph("此处粘贴资质证书")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "在此粘贴业绩证明"
    source = tmp_path / "原表.docx"
    doc.save(source)
    before = source.read_bytes()
    resolve = Mock(return_value=source)
    monkeypatch.setattr(pdf_format, "_word_format_file", resolve)
    assert pdf_format.format_paste_source("custom") == "此处粘贴资质证书\n在此粘贴业绩证明"
    resolve.assert_called_once_with("custom")
    assert source.read_bytes() == before
    assert (
        format_source.format_docx_path("../无效路径", directory=Mock(side_effect=AssertionError))
        is None
    )


def test_cached_directory_stops_before_repeated_body_and_table():
    doc = Document()
    title = doc.add_paragraph("目录")
    row = doc.add_paragraph("一、核验资料\t3")
    doc.add_heading("一、核验资料", 1)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "此处粘贴材料"
    before = doc.element.xml
    assert format_index.toc_block_ids(doc) == [title._p, row._p]
    assert doc.element.xml == before


def test_filtered_media_never_reloads_local_files(monkeypatch):
    slot = PlaceholderItem(key="proof", title="专项核验凭证")
    local = Mock(return_value=["本地资料.png"])
    monkeypatch.setattr(slot_files, "list_slot_files", local)
    assert material_ownership.material_files(slot, {}) == []
    assert material_ownership.material_files(slot, {"proof": []}) == []
    local.assert_not_called()
    assert material_ownership.material_files(slot, None) == ["本地资料.png"]
    local.assert_called_once_with("proof")


def test_cross_volume_requests_and_format_fields_are_excluded(monkeypatch):
    def request(key, volume, kind):
        return SimpleNamespace(
            slotKey=key,
            targetTitle="专项核验凭证",
            attachToSection="核验资料",
            volume=volume,
            targetKind=kind,
        )

    write = Mock(return_value=(["完成"], {"tech"}))
    monkeypatch.setattr(placeholders, "place_materials", write)
    done = {"other"}
    notes = placeholders.place_unmatched_slots(
        Document(),
        slots=[],
        media={},
        required_keys=[],
        global_pasted=done,
        volume="technical",
        requirements=[
            request("biz", "business", "scan"),
            request("tech", "technical", "scan"),
            request("blank", "technical", "format"),
        ],
    )
    assert notes == ["完成"]
    assert done == {"other", "tech"}
    assert [(s.key, s.title, s.attachToSection) for s in write.call_args.args[1]] == [
        ("tech", "专项核验凭证", "核验资料")
    ]


def test_three_entry_points_upgrade_one_box_without_touching_original_table(tmp_path):
    doc = Document()
    doc.add_heading("核验资料", 1)
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "保留原表"
    tail = doc.add_heading("下一章", 1)
    table_xml = table._tbl.xml
    slot = PlaceholderItem(key="proof", title="专项核验凭证", attachToSection="核验资料")
    _, handled = section_materials.append_section_materials(doc, [slot], {}, ["proof"])
    assert handled == {"proof"}
    marks = doc.element.body.xpath(".//w:bookmarkStart/@w:name")
    assert marks == ["result_c1cda26362828b692665_box"]

    path = tmp_path / "凭证.png"
    Image.new("RGB", (60, 40), "blue").save(path)
    source = path.read_bytes()
    media = {"proof": [path]}
    scan_placement.place_library_scans(doc, media=media, slots=[slot], global_pasted=handled)
    placeholders.place_unmatched_slots(
        doc, slots=[slot], media=media, required_keys=["proof"], global_pasted=handled
    )
    assert table._tbl.xml == table_xml
    assert doc.element.body.xpath(".//w:bookmarkStart/@w:name") == [
        "result_c1cda26362828b692665_img"
    ]
    children = list(doc.element.body)
    [host] = [b for b in children if list(b.iter(qn("w:drawing")))]
    assert children.index(table._tbl) < children.index(host) < children.index(tail._p)
    [ref] = host.xpath(".//a:blip/@r:embed")
    with Image.open(BytesIO(doc.part.related_parts[ref].blob)) as image:
        red, green, blue = image.convert("RGB").getpixel((0, 0))
        assert blue > 240 and red < 15 and green < 15
    assert path.read_bytes() == source


def test_coverage_counts_physical_duplicates_and_wrong_owner():
    doc = Document()
    for title in ("核验资料", "其他证明"):
        doc.add_heading(title, 1)
        mark = OxmlElement("w:bookmarkStart")
        mark.set(qn("w:name"), "result_c1cda26362828b692665_box")
        doc.add_paragraph("缺少资料")._p.append(mark)
    report = section_index.material_output_coverage(doc, {"proof": "核验资料"})
    assert report["rows"] == [
        {
            "key": "proof",
            "chapter": "核验资料",
            "count": 1,
            "occurrences": 2,
            "img": 0,
            "box": 2,
            "wrong_chapter": 1,
        }
    ]
    assert (report["outputs"], report["duplicates"], report["wrong_chapter"]) == (1, 1, 1)
