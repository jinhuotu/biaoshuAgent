"""单卷编排契约。使用真实 DOCX 读写，隔离外部资料库、Office 和项目存储。"""

from datetime import date
from pathlib import Path

import pytest
from docx import Document

from api.services.tender_shared import form_reconcile, word_materials
from api.services.tenders import (
    assemble,
    assets,
    company_identity,
    document,
    generate,
    invitation_attachment,
    material_intents,
    native_format,
    native_outline,
    qa,
    technical_toc,
)
from api.services.tenders.schema import BidBrief


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """伪造资料来源和组卷器，保留真实的文件保存、重读、分卷和结果合并。"""

    def build(brief, dest, *, volume, defer_layout, **kwargs):
        assert defer_layout is True
        doc = Document()
        doc.add_paragraph(f"正文 {volume}")
        doc.save(dest)
        return dest, ["组卷提示"]

    monkeypatch.setattr(generate, "tenders_output_dir", lambda: tmp_path)
    monkeypatch.setattr(qa, "tenders_output_dir", lambda: tmp_path)
    monkeypatch.setattr(assemble, "assemble_bid_docx", build)
    monkeypatch.setattr(native_outline, "prefer_native_format", lambda brief: False)
    monkeypatch.setattr(material_intents, "prepare_structural_demands", lambda *args: None)
    monkeypatch.setattr(material_intents, "coverage", lambda brief, vol: {"volume": vol})
    monkeypatch.setattr(company_identity, "guard_draft_subjects", lambda brief: ["主体提示"])
    monkeypatch.setattr(
        company_identity, "missing_company_notes", lambda brief: ["主体提示", "缺件"]
    )
    monkeypatch.setattr(invitation_attachment, "insert_required_invitation", lambda *args: [])
    monkeypatch.setattr(technical_toc, "finalize", lambda *args, **kwargs: [])
    monkeypatch.setattr(technical_toc, "audit", lambda *args, **kwargs: {"missing": []})
    monkeypatch.setattr(document, "finalize_body_layout", lambda *args, **kwargs: None)
    return BidBrief(
        projectName="示例项目",
        bidderName="示例投标人",
        bidDate="2020-01-01",
        materialIntentNotes=["组卷提示", "缺件"],
        attachQualifications=False,
    )


@pytest.mark.parametrize(
    "requested, expected, suffix",
    [
        ("business", "business", "商务标.docx"),
        ("technical", "technical", "技术标.docx"),
        ("full", "full", "投标文件.docx"),
        ("unknown", "business", "商务标.docx"),
    ],
)
def test_delivery_keys_date_and_warning_order(volume, tmp_path, requested, expected, suffix):
    volume.generateVolume = requested
    result = generate.generate_bid(volume)
    assert volume.bidDate == date.today().isoformat()
    assert result["generateVolume"] == expected
    assert result["materialCoverage"] == {expected: {"volume": expected}}
    assert result["tocAudit"] == {expected: {"missing": []}}
    assert result["formPlaceholderCleanup"] == {expected: []}
    assert result["warnings"] == [
        "主体提示",
        "组卷提示",
        "缺件",
        "目录：文档内未找到目录域及可收录标题，保留原状",
    ]
    assert result["pdfFile"] is result["pdfDownloadName"] is None
    if expected == "technical":
        assert result["docxFile"] is None and result["downloadName"] == ""
        assert result["techDownloadName"] == f"示例项目-{suffix}"
        output = result["techDocxFile"]
    else:
        assert result["techDocxFile"] is result["techDownloadName"] is None
        assert result["downloadName"] == f"示例项目-{suffix}"
        output = result["docxFile"]
    assert Document(tmp_path / output).paragraphs[0].text == f"正文 {expected}"


@pytest.mark.parametrize(
    "volume_name, matched, copy_pdf",
    [
        ("business", True, True),
        ("business", False, False),
        ("technical", True, False),
        ("full", True, False),
    ],
)
def test_only_verified_business_attachment_is_copied(
    volume, monkeypatch, tmp_path, volume_name, matched, copy_pdf
):
    volume.generateVolume = volume_name
    volume.attachQualifications = True
    source = tmp_path / "qualification.pdf"
    source.write_bytes(b"fixture content")
    monkeypatch.setattr(generate, "find_qualification_pdf", lambda: source)
    monkeypatch.setattr(assets, "qualification_matches_company", lambda path, name: matched)
    result = generate.generate_bid(volume)
    if copy_pdf:
        assert result["pdfFile"] == Path(result["docxFile"]).with_suffix(".pdf").name
        assert result["pdfDownloadName"] == "示例项目-资质文件.pdf"
        assert (tmp_path / result["pdfFile"]).read_bytes() == b"fixture content"
    else:
        assert result["pdfFile"] is result["pdfDownloadName"] is None
        assert list(tmp_path.glob("*.pdf")) == [source]
    assert any("资质附件所属公司" in note for note in result["warnings"]) is (not matched)


def test_word_table_invitation_and_cleanup_read_latest_version(volume, monkeypatch, tmp_path):
    from api.services import bid_table_import

    volume.generateVolume = "technical"
    volume.bidTableImportId = "a" * 12
    volume.invitationId = "b" * 12
    bindings = [{"volume": v} for v in ("business", "technical", "full", "")]
    sources = {"technical": "原件"}

    def fill_word(doc, selected, source, **kwargs):
        assert selected == [{"volume": "technical"}, {"volume": "full"}, {"volume": ""}]
        assert source is sources
        doc.add_paragraph("资料")
        return [{"status": "copied", "targetTitle": "技术资料"}]

    def fill_table(dest, import_id, invitation_id, vol, *, outcomes):
        assert (import_id, invitation_id, vol) == ("a" * 12, "b" * 12, "technical")
        doc = Document(dest)
        assert doc.paragraphs[-1].text == "资料"
        doc.add_paragraph("表格")
        doc.save(dest)
        outcomes.append({"kind": "tech"})
        return ["填表"]

    def insert(dest, invitation_id):
        doc = Document(dest)
        assert doc.paragraphs[-1].text == "表格"
        doc.add_paragraph("邀请书")
        doc.save(dest)
        return ["插入"]

    def reconcile(doc, outcomes, *, excluded):
        assert outcomes == [{"kind": "tech"}]
        assert doc.paragraphs[-1].text == "邀请书"
        doc.add_paragraph("清理后")
        return [{"kind": "tech", "source": "table-import"}]

    monkeypatch.setattr(word_materials, "apply", fill_word)
    monkeypatch.setattr(word_materials, "prune_placeholder_boxes", lambda *args: [])
    monkeypatch.setattr(bid_table_import, "fill_document", fill_table)
    monkeypatch.setattr(invitation_attachment, "insert_required_invitation", insert)
    monkeypatch.setattr(form_reconcile, "reconcile_form_placeholders", reconcile)
    result = generate.generate_bid(volume, word_bindings=bindings, word_sources=sources)
    assert result["wordMaterialOutcomes"] == [{"status": "copied", "targetTitle": "技术资料"}]
    assert result["formPlaceholderCleanup"] == {
        "technical": [{"kind": "tech", "source": "table-import"}]
    }
    assert [p.text for p in Document(tmp_path / result["techDocxFile"]).paragraphs] == [
        "正文 technical",
        "资料",
        "表格",
        "邀请书",
        "清理后",
    ]


def test_toc_rebuild_can_warn_but_native_validation_must_stop(volume, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("目录重建异常")

    monkeypatch.setattr(technical_toc, "finalize", fail)
    assert "目录重建跳过：目录重建异常" in generate.generate_bid(volume)["warnings"]
    monkeypatch.setattr(native_outline, "prefer_native_format", lambda brief: True)
    monkeypatch.setattr(native_format, "validate_native_toc", fail)
    with pytest.raises(ValueError, match="目录重建异常"):
        generate.generate_bid(volume)


def test_scoring_prefers_section_body_then_falls_back_to_drafts(tmp_path):
    dest = tmp_path / "source.docx"
    doc = Document()
    for text in [
        "一、方案",
        "我方针对目录之前的无关文本",
        "一、方案",
        "我方针对进度",
        "我方针对质量",
        "二、附录",
        "我方针对其他事项",
    ]:
        doc.add_paragraph(text)
    doc.save(dest)
    metadata = {"sections": [{"section": "一、方案", "items": [{}, {}]}]}
    facts = [{"_scoring_drafts": {"a": {"text": " 核对原文 "}, "b": "原文二"}}]
    assert generate._scoring_texts_for_quality(dest, facts, metadata) == [
        "我方针对进度",
        "我方针对质量",
    ]
    assert generate._scoring_texts_for_quality(tmp_path / "missing.docx", facts) == [
        "核对原文",
        "原文二",
    ]


def test_production_layout_rechecks_saved_file_and_deduplicates_notes(
    volume, monkeypatch, tmp_path
):
    """用可观察的文件改写模拟 Word，不启动 Office 或访问正式交付目录。"""
    from api.services.tenders import volume_document

    folder = tmp_path / "storage/tenders"
    folder.mkdir(parents=True)
    monkeypatch.setattr(generate, "tenders_output_dir", lambda: folder)
    for module in (generate, volume_document):
        monkeypatch.setattr(module, "__file__", str(tmp_path / "apps/api/services/tenders/test.py"))

    events = []

    def audit(doc, **kwargs):
        text = doc.paragraphs[-1].text
        events.append(text)
        return {"last": text, "missing": [{"title": "进度", "level": 1}]}

    def layout(path, vol, fmt, *, preserve_headings):
        events.append("分页")
        doc = Document(path)
        doc.add_paragraph("已分页")
        doc.save(path)
        return ["完成分页"]

    monkeypatch.setattr(technical_toc, "audit", audit)
    monkeypatch.setattr(
        company_identity, "guard_document_subjects", lambda *args: events.append("主体")
    )
    monkeypatch.setattr(assemble, "finalize_word_layout", layout)
    result = generate.generate_bid(volume)
    assert events == ["正文 business", "主体", "分页", "已分页"]
    assert result["tocAudit"]["business"]["last"] == "已分页"
    assert result["warnings"].count("TOC_MISSING level=1 title=进度") == 1


def test_technical_scoring_preserves_prior_diagnostics_on_write_failure(volume, monkeypatch):
    volume.generateVolume = "technical"
    quality = {"max_jaccard": 1.0, "max_pair": [0, 1], "dup_count": 1, "severe_count": 1}
    details = {"sections": [{"items": [{"degraded": True}]}]}
    qa_data = {"technical": {"scoringUniqueness": quality, "scoringGeneration": details}}
    monkeypatch.setattr(qa, "load_qa_bundle", lambda stem: qa_data)

    def unavailable(*args, **kwargs):
        raise OSError("诊断文件不可写")

    monkeypatch.setattr(qa, "save_scoring_generation_quality", unavailable)
    result = generate.generate_bid(volume)
    assert result["scoringUniqueness"] == quality
    assert result["scoringGeneration"] == details
    assert result["warnings"][-2:] == [
        "内容重复度超标",
        "评分项正文生成不足，已按兜底模式输出，请核对",
    ]


def test_pair_merges_in_business_order_even_if_technical_finishes_first(volume, monkeypatch):
    from threading import Event

    ready = Event()

    def build(brief, **kwargs):
        if brief.generateVolume == "technical":
            ready.set()
            return {"techDocxFile": "t.docx", "warnings": ["共用", "技术"]}
        assert ready.wait(timeout=5)
        return {"docxFile": "b.docx", "warnings": ["商务", "共用"]}

    monkeypatch.setattr(generate, "generate_bid", build)
    result = generate.generate_pair(volume)
    assert result["docxFile"] == "b.docx"
    assert result["techDocxFile"] == "t.docx"
    assert result["warnings"] == ["商务", "共用", "技术"]
    assert result["generateBoth"] is True


def test_pair_preserves_business_error_when_both_fail(volume, monkeypatch):
    def fail(brief, **kwargs):
        raise ValueError(brief.generateVolume)

    monkeypatch.setattr(generate, "generate_bid", fail)
    with pytest.raises(ValueError, match="^business$"):
        generate.generate_pair(volume)
