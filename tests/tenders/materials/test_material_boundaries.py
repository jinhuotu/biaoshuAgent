"""附件匹配与资料读取不应反向加载组卷、章节生成或排版流程。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import fitz
import pytest
from docx import Document
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    categories,
    company_identity,
    history,
    library_kb,
    match,
    material_intents,
    placeholders,
    slot_files,
    slots,
)
from api.services.tenders.library_catalog import SlotCatalog
from api.services.tenders.library_scope import use_company_base
from api.services.tenders.material_catalog import collect_slots
from api.services.tenders.material_identity import material_key_aliases
from api.services.tenders.schema import BidBrief, OutlineItem, PlaceholderItem
from common.errors import AppError


def test_material_readers_are_independent_of_document_generation():
    graph = scan()
    prefix = "api.services.tenders."
    readers = {
        prefix + name
        for name in (
            "assets",
            "material_slots",
            "material_catalog",
            "material_identity",
            "material_content",
            "match",
            "slot_files",
            "library_kb",
            "company_materials",
            "company_identity",
            "history",
            "word_structure",
            "tech_text",
        )
    }
    assert readers <= graph.keys()
    for group in cycles(graph):
        assert not readers.intersection(group), group

    # 即使通过第三个模块间接回调，或把 import 放进函数，也要报告完整依赖路径。
    forbidden = {
        prefix + name
        for name in (
            "document",
            "assemble",
            "placeholders",
            "slots",
            "material_intents",
            "pdf_format",
            "native_format",
            "gen_biz_resp",
            "gen_tech_plan",
            "section_materials",
        )
    }
    pending = [[root] for root in sorted(readers)]
    seen = set()
    while pending:
        path = pending.pop()
        current = path[-1]
        if current in seen:
            continue
        seen.add(current)
        assert current not in forbidden, " -> ".join(path)
        pending.extend([*path, dep] for dep in graph[current] if dep not in seen)


def test_invitation_keeps_unknown_key_and_matches_existing_license():
    mapped, missing = match.split_invitation_materials(
        {
            "requiredMaterials": [
                {"key": "license", "title": "营业执照副本"},
                {"title": "《现场踏勘确认函》", "reason": "提供原件"},
            ]
        },
        [PlaceholderItem(key="license", title="营业执照")],
    )
    assert [(item.key, item.title) for item in mapped] == [("license", "营业执照")]
    (item,) = missing
    assert item.title == "《现场踏勘确认函》"
    assert item.hint == "提供原件"
    assert item.key == "material_e48ef917ddb38c6f99c2"
    assert material_intents.material_key("（一）现场踏勘确认函") == "material_e48ef917ddb38c6f99c2"


def test_catalog_preserves_dismissal_uploads_and_section_priority():
    old = PlaceholderItem(key="legacy", title="营业执照副本", demandIds=["d1"])
    hidden = SlotCatalog([old], dismissed_keys=["legacy"])
    assert not collect_slots(catalog=hidden, include_keys=["license", "legacy"])

    available = SlotCatalog([old], dismissed_keys=["legacy"], real_keys=["license"])
    merged = placeholders.collect_slots(
        [PlaceholderItem(key="license", title="营业执照", demandIds=["d2"])],
        catalog=available,
        include_keys=["legacy", "license", "finance", "custom", "../other"],
        outline_items=[
            OutlineItem(title="投标函", kind="letter", body="营业执照、完税证明"),
            OutlineItem(title="营业执照", skipped=True),
            OutlineItem(title="营业执照", rawTitle="三、营业执照"),
        ],
    )
    assert [(item.key, item.attachToSection) for item in merged] == [
        ("license", "三、营业执照"),
        ("finance", ""),
        ("custom", ""),
    ]
    assert merged[0].demandIds == ["d1", "d2"]
    assert old.demandIds == ["d1"] and not old.attachToSection


def test_credit_sources_are_distinct_even_for_the_same_title():
    items = [
        PlaceholderItem(key="a", title="信用查询截图", hint="信用中国"),
        PlaceholderItem(key="b", title="信用查询截图", hint="国家企业信用信息公示系统"),
        PlaceholderItem(key="c", title="信用查询截图", hint="信用中国"),
    ]
    assert material_key_aliases(items, preferred_keys=["c"]) == {"a": "c", "b": "b", "c": "c"}


def _write_pdf(path: Path, title: str) -> None:
    with fitz.open() as doc:
        page = doc.new_page()
        if title:
            page.insert_text((48, 56), title, fontname="china-s")
        doc.save(path)


def test_replaced_pdf_rechecks_source_and_category(tmp_path):
    slot = PlaceholderItem(title="国家企业信用信息公示系统查询截图")
    path = tmp_path / "信用.pdf"
    _write_pdf(path, "信用中国查询截图")
    assert match.material_content_check(slot, path) == {
        "file": str(path),
        "request": "国家企业信用信息公示系统查询截图",
        "normalized": "国家企业信用信息公示系统查询截图",
        "expected_categories": ["credit"],
        "content_title": "信用中国查询截图",
        "content_categories": ["credit"],
        "content_sources": ["credit_china"],
        "content_status": "read",
        "reason": "content_source_mismatch",
    }
    _write_pdf(path, "营业执照")
    assert match.material_content_check(slot, path)["reason"] == "content_category_mismatch"
    _write_pdf(path, "国家企业信用信息公示系统")
    assert match.material_content_check(slot, path)["reason"] == ""


def test_unreadable_attachment_is_diagnostic(tmp_path):
    path = tmp_path / "空白.pdf"
    _write_pdf(path, "")
    for source, status in [
        (path, "no_text"),
        (tmp_path / "缺失.pdf", "unreadable"),
        (tmp_path / "扫描件.png", "no_text_reader"),
    ]:
        if source.suffix == ".png":
            source.write_bytes(b"image")
        record = match.material_content_check(PlaceholderItem(title="营业执照"), source)
        assert (record["content_status"], record["reason"]) == (status, "")


def test_public_files_are_never_consulted_in_company_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(slots, "tender_assets_dir", lambda: tmp_path)
    folder = slots.slot_dir("license")
    for name in ("b.pdf", "A.png", ".hidden.pdf", "跳过.txt"):
        (folder / name).write_bytes(b"sample")
    (folder / "empty.pdf").touch()
    assert [p.name for p in slots.list_slot_files("license")] == ["A.png", "b.pdf"]
    with use_company_base(SimpleNamespace(public_id="company1")):
        assert not slots.list_slot_files("license")
        assert not slot_files.list_slot_files(
            "credit", directory=lambda _: pytest.fail("回退到公共附件")
        )
    assert not (tmp_path / "slots" / "credit").exists()
    with pytest.raises(AppError):
        slots.slot_dir("../other")


@pytest.mark.asyncio
async def test_injected_local_reader_obeys_company_scope(tmp_path, monkeypatch):
    base = SimpleNamespace(id=7)
    monkeypatch.setattr(library_kb, "read_library_base", AsyncMock(return_value=base))
    monkeypatch.setattr(library_kb, "_list_docs", AsyncMock(return_value=[]))
    upload = tmp_path / "本地营业执照.png"
    upload.write_bytes(b"local")
    reader = Mock(return_value=[upload])
    requested = [PlaceholderItem(key="license", title="营业执照")]
    with use_company_base(base):
        assert await library_kb.resolve_attachments(None, requested, local_files=reader) == {}
        reader.assert_not_called()
    result = await library_kb.resolve_attachments(None, requested, local_files=reader)
    assert result == {"license": [upload]}
    reader.assert_called_once_with("license")


def test_history_only_keeps_presence_and_respects_draft_priority():
    brief = BidBrief(
        bidderName="青山有限公司",
        projectName="园区项目",
        techPlanNote="统一说明",
        constructionPlan="旧方案",
        layoutPlan="旧布局",
        outlineItems=[
            OutlineItem(title="忽略", kind="tech_chapter", draftBody="已取消草稿", skipped=True),
            OutlineItem(title="实施", kind="tech_plan", draftBody="新草稿"),
        ],
    )
    assert categories.tech_plan_text(brief) == "新草稿"
    assert history.sanitize_history_brief(brief, bidder_name="蓝海有限公司") is None
    assert history.sanitize_history_brief(
        brief, bidder_name="青山有限公司"
    ) == history.HistoryPlaybook(tech_written=("技术方案说明",))
    brief.outlineItems = []
    assert categories.tech_plan_text(brief) == "统一说明"
    brief.techPlanNote = ""
    assert categories.tech_plan_text(brief) == "旧方案\n\n旧布局"


def test_company_guard_preserves_surrounding_word_runs():
    doc = Document()
    paragraph = doc.add_paragraph()
    paragraph.add_run("投标人：").bold = True
    paragraph.add_run("蓝海")
    paragraph.add_run("有限公司")
    paragraph.add_run("\t（盖章）").italic = True
    brief = BidBrief(bidderName="青山有限公司")
    with pytest.raises(AppError):
        company_identity.guard_document_subjects(doc, brief)
    assert paragraph.text == "投标人：蓝海有限公司\t（盖章）"
    assert company_identity.guard_document_subjects(doc, brief, repair=True) == [
        "正文第1段主体替换：蓝海有限公司 → 青山有限公司"
    ]
    assert paragraph.text == "投标人：青山有限公司\t（盖章）"
    assert paragraph.runs[0].bold and paragraph.runs[-1].italic
