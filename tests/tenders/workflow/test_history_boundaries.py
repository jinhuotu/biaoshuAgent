"""原文目录、反馈与脱敏索引共用章节定位，保留不同的可见范围。"""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from docx import Document
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    assets,
    bid_archive,
    bid_marks,
    history_chapters,
    history_preview,
    history_source,
    record_access,
)
from api.services.tenders.schema import BidBrief
from common.errors import AppError
from db.models.tender import TenderRecord


def test_history_readers_do_not_reach_archive_jobs():
    graph = scan()

    def names(*modules):
        return {"api.services.tenders." + module for module in modules}

    def reachable(start):
        seen = set()
        pending = list(graph[start])
        while pending:
            module = pending.pop()
            if module not in seen:
                seen.add(module)
                pending.extend(graph[module])
        return seen

    shared = names("history_source", "history_chapters", "history_text")
    endpoints = names("bid_archive", "bid_marks", "history_preview")
    for group in cycles(graph):
        assert not set(group) & (shared | endpoints)
    for module in shared:
        assert not reachable(module) & endpoints
    assert not reachable(bid_marks.__name__) & endpoints
    assert not reachable(history_preview.__name__) & (endpoints | names("history_chapters"))
    assert bid_marks.__name__ in graph[bid_archive.__name__]


def test_old_headings_and_sanitized_length_have_separate_boundaries(tmp_path):
    path = tmp_path / "legacy.docx"
    doc = Document()
    doc.add_paragraph("投标文件", "Heading 1")
    doc.add_paragraph("组织安排", "Heading 5")
    doc.add_paragraph("滨江改造项目" + "检" * 39)
    doc.add_paragraph("质量计划", "Heading 5")
    doc.add_paragraph("验收", "Heading 7")
    doc.add_paragraph("复核" * 19)
    doc.save(path)

    assert history_source.chapter_ranges(doc) == [("组织安排", 1, 3), ("质量计划", 3, 7)]
    assert bid_archive.chapter_ranges is history_source.chapter_ranges
    source = history_chapters.chapters_from_docx(path)
    assert source[1] == ("组织安排", "滨江改造项目" + "检" * 39)
    indexed = history_chapters.prepare_chapters(
        source, record_id=42, volume="technical", brief=BidBrief(projectName="滨江改造项目")
    )
    assert indexed == [
        {
            "title": "质量计划",
            "name": "技术标·质量计划",
            "volume": "technical",
            "tags": ["tech_bid", "质量计划", "volume:technical", "record:42"],
            "body": "验收\n" + "复核" * 19,
        }
    ]


@pytest.mark.asyncio
async def test_identical_long_headings_keep_volume_specific_marks_and_preview(
    tmp_path, monkeypatch
):
    short = "项目实施" * 10
    title = short + "说明"
    for name, text in [("business.docx", "商务原文"), ("technical.docx", "技术原文")]:
        doc = Document()
        doc.add_heading(title, level=1)
        doc.add_paragraph(text)
        doc.save(tmp_path / name)
    row = TenderRecord(
        id=8,
        public_id="r",
        user_id=3,
        docx_file="business.docx",
        tech_docx_file="technical.docx",
        brief_json={},
    )
    monkeypatch.setattr(assets, "tenders_output_dir", lambda: tmp_path)
    monkeypatch.setattr(record_access, "get_record_row", AsyncMock(return_value=row))
    chapters = [
        {"volume": "technical", "title": short, "docId": "T8"},
        {"volume": "business", "title": short, "docId": "B8"},
    ]
    mark = SimpleNamespace(
        volume="technical",
        chapter_title=short,
        doc_public_id=None,
        verdict="bad",
        problem_tags=[],
        note="补验收细节",
        source="manual",
    )
    monkeypatch.setattr(bid_marks, "chapters_for_record", AsyncMock(return_value=chapters))
    monkeypatch.setattr(bid_marks, "_marks_of", AsyncMock(return_value=[mark]))
    user = SimpleNamespace(id=3)
    data = await bid_marks.list_history_chapters(None, "r", user=user, admin=False)
    items = data["chapters"]
    assert [(c["volume"], c["docId"], c["note"], c["verdict"]) for c in items] == [
        ("business", "B8", "", "none"),
        ("technical", "T8", "补验收细节", "bad"),
    ]
    for item, text in zip(items, ["商务原文", "技术原文"], strict=True):
        assert item["displayTitle"] == title
        assert item["chapterTitle"] == short
        assert item["previewKey"] == "0"
        raw = await history_preview.preview_chapter(
            None,
            "r",
            short,
            item["volume"],
            "0",
            user=user,
            admin=False,
        )
        assert [p.text for p in Document(BytesIO(raw)).paragraphs] == [title, text]


@pytest.mark.asyncio
async def test_unauthorized_read_stops_before_file_and_index_lookup(monkeypatch):
    row = TenderRecord(id=8, public_id="r", user_id=3)
    monkeypatch.setattr(record_access, "get_record_row", AsyncMock(return_value=row))
    lookup = AsyncMock()
    files = Mock()
    monkeypatch.setattr(bid_marks, "chapters_for_record", lookup)
    monkeypatch.setattr(assets, "tenders_output_dir", files)
    user = SimpleNamespace(id=7)
    with pytest.raises(AppError) as denied:
        await bid_marks.list_history_chapters(None, "r", user=user, admin=False)
    assert denied.value.status_code == 403
    with pytest.raises(AppError) as denied:
        await history_preview.preview_chapter(
            None, "r", "", "business", "0", user=user, admin=False
        )
    assert denied.value.status_code == 403
    lookup.assert_not_awaited()
    files.assert_not_called()


def test_upload_reference_never_falls_back_to_other_files(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "tenders_output_dir", lambda: tmp_path)
    (tmp_path / "existing.docx").touch()
    row = TenderRecord(docx_file="existing.docx", brief_json={"_historySource": "../existing.docx"})
    assert history_preview.source_files(row) == []
    row.brief_json = {"_historySource": "missing.docx"}
    assert history_source.source_files(row) == []
    row.brief_json = {}
    assert history_source.source_files(row) == [("business", tmp_path / "existing.docx")]
