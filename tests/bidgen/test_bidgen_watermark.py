from docx import Document
from docx.shared import Pt

from api.services.bidgen import fusion_drafts

NOTICE = "内部预览草稿 · 未经确认 · 禁止投标"


def _draft(tmp_path, doc):
    stage = tmp_path / "stage"
    stage.mkdir()
    source = stage / "source.docx"
    doc.save(source)
    before = source.read_bytes()
    files = [{"name": source.name, "label": "测试原表"}]
    result = fusion_drafts.publish(tmp_path, stage, files, {"issues": []})
    assert source.read_bytes() == before
    path = fusion_drafts.read_file(tmp_path, result["version"], result["files"][0]["name"])
    return Document(path)


def _assert_mark(header):
    assert header._element.xpath(".//w:txbxContent//w:t/text()") == [NOTICE]
    (rect,) = header._element.xpath(".//w:pict/*[local-name()='rect']")
    assert "position:absolute" in rect.get("style")
    (wrap,) = rect.findall("{urn:schemas-microsoft-com:office:word}wrap")
    assert (wrap.get("type"), wrap.get("anchorx"), wrap.get("anchory")) == ("none", "page", "page")


def test_draft_marks_distinct_active_headers_once_and_preserves_sections(tmp_path):
    doc = Document()
    doc.settings.odd_and_even_pages_header_footer = True
    section = doc.sections[0]
    section.different_first_page_header_footer = True
    section.header.paragraphs[0].text = "原奇数页"
    section.first_page_header.paragraphs[0].text = "原首页"
    section.even_page_header.paragraphs[0].text = "原偶数页"
    section.footer.paragraphs[0].text = "原页脚"
    doc.add_paragraph("首页正文")
    second = doc.add_section()
    second.header.is_linked_to_previous = False
    second.header.paragraphs[0].text = "第二节奇数页"
    doc.add_paragraph("第二节正文")
    before = doc.element.body.xml
    out = _draft(tmp_path, doc)
    assert out.element.body.xml == before
    assert out.settings.odd_and_even_pages_header_footer
    first, second = out.sections
    assert second.first_page_header.is_linked_to_previous
    assert second.even_page_header.is_linked_to_previous
    assert not second.header.is_linked_to_previous
    for section, odd in [(first, "原奇数页"), (second, "第二节奇数页")]:
        assert section.different_first_page_header_footer
        assert section.footer.paragraphs[0].text == "原页脚"
        for header, text in [
            (section.header, odd),
            (section.first_page_header, "原首页"),
            (section.even_page_header, "原偶数页"),
        ]:
            _assert_mark(header)
            assert [p.text for p in header.paragraphs] == [text]


def test_draft_handles_table_only_header_and_missing_default(tmp_path):
    doc = Document()
    doc.add_paragraph("正文")
    first = doc.sections[0]
    first.different_first_page_header_footer = True
    header = first.first_page_header
    header.add_table(rows=1, cols=1, width=Pt(120)).cell(0, 0).text = "页眉表格"
    header._element.remove(header.paragraphs[0]._p)
    out = _draft(tmp_path, doc)
    assert [p.text for p in out.paragraphs] == ["正文"]
    section = out.sections[0]
    assert section.first_page_header.tables[0].cell(0, 0).text == "页眉表格"
    assert section.even_page_header.is_linked_to_previous
    _assert_mark(section.header)
    _assert_mark(section.first_page_header)
    assert section.first_page_header.paragraphs[0].paragraph_format.line_spacing == Pt(1)
