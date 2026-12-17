"""从公开组卷入口验证路径和落盘结果。预期内容手工指定，不使用组卷规则推算。"""

import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image

from api.services.tenders import (
    assemble,
    business_render,
    document,
    material_intents,
    native_outline,
    pdf_format,
    placeholders,
    requirement_bid,
    slots,
    technical_render,
    technical_toc,
)
from api.services.tenders.schema import BidBrief, OutlineItem, PlaceholderItem
from common.errors import AppError


@pytest.fixture
def brief():
    return BidBrief(
        projectName="设备采购",
        bidderName="甲公司",
        tenderer="采购方",
        bidDate="2026-12-14",
        packageNo="02",
        lotNo="A",
        bidBondYuan=0,
        layoutMode="outline",
    )


@pytest.fixture
def isolated(monkeypatch):
    """只观察组卷器写入的内容，隔离下游再次改写目录和正文的操作。"""
    monkeypatch.setattr(technical_toc, "finalize", Mock(return_value=[]))
    monkeypatch.setattr(placeholders, "place_unmatched_slots", Mock(return_value=[]))


def _write(brief, tmp_path, **kwargs):
    target = tmp_path / "A" / "02" / "标书.docx"
    kwargs.setdefault("catalog_slots", [])
    kwargs.setdefault("catalog_media", {})
    kwargs.setdefault("defer_layout", True)
    path, notes = assemble.assemble_bid_docx(brief, target, **kwargs)
    assert path == target
    assert (brief.lotNo, brief.packageNo) == ("A", "02")
    return Document(path), notes


def test_requirements_keep_group_and_two_quote_tables(brief, tmp_path, isolated):
    brief.layoutMode = "requirements"
    brief.requirementsDriven = True
    brief.outlineItems = [
        OutlineItem(id="req-group-1", title="价格文件", kind="unknown"),
        OutlineItem(id="q1", title="分项报价", kind="quote"),
        OutlineItem(id="q2", title="增值服务报价", kind="quote"),
        OutlineItem(id="promise", title="供货声明", kind="commitment_copy"),
    ]
    doc, notes = _write(brief, tmp_path)
    assert len(doc.tables) == 2
    for table in doc.tables:
        assert [c.text for c in table.rows[0].cells] == ["名称", "规格", "数量", "单价", "金额"]
        # clean_visible_prompts 会清理内部提示，交付件应保留空行供填写。
        assert [c.text for c in table.rows[1].cells] == [""] * 5
    anchors = [n.get(qn("w:name")) for n in doc.element.body.iter(qn("w:bookmarkStart"))]
    assert anchors == ["toc_req_group_1", "toc_q1", "toc_q2", "toc_promise"]
    assert "【待补充】供货声明尚无经确认的声明/响应正文" in notes


def test_empty_requirement_volume_never_reenters_fixed_builder(
    brief, tmp_path, isolated, monkeypatch
):
    brief.layoutMode = "requirements"
    brief.requirementsDriven = True
    monkeypatch.setattr(document, "build_bid_docx", Mock(side_effect=AssertionError("不应回退")))
    doc, notes = _write(brief, tmp_path, volume="business")
    assert "本卷待核对事项" in [p.text for p in doc.paragraphs]
    assert [n.get(qn("w:name")) for n in doc.element.body.iter(qn("w:bookmarkStart"))] == [
        "toc_empty_volume_review"
    ]
    assert "组卷大纲为空或已全部跳过，未按大纲生成" in notes


def test_requirement_redirect_precedes_slot_loading_and_finishes_once(brief, tmp_path, monkeypatch):
    def prepare(copy):
        assert copy is not brief
        copy.requirementsDriven = True
        return ["已补全", "重复"]

    monkeypatch.setattr(requirement_bid, "prepare_requirements_bid", prepare)
    monkeypatch.setattr(slots, "prepare_bid_slots", Mock(side_effect=AssertionError("不应选附件")))
    monkeypatch.setattr(material_intents, "sync_material_outcomes", Mock())
    target = tmp_path / "要求.docx"
    builder = Mock(return_value=(target, ["重复", "已写入"]))
    monkeypatch.setattr(document, "build_bid_docx", builder)
    result = assemble.assemble_bid_docx(brief, target, volume=" business ", defer_layout=True)
    assert result == (target, ["已补全", "重复", "已写入"])
    assert builder.call_args.kwargs["volume"] == "business"
    assert builder.call_args.kwargs["defer_layout"] is True
    material_intents.sync_material_outcomes.assert_called_once_with(
        brief, builder.call_args.args[0]
    )
    assert brief.requirementsDriven is False


def test_uploaded_invitation_without_original_format_is_blocked(brief, tmp_path, monkeypatch):
    brief.invitationId = "abcdef012345"
    monkeypatch.setattr(requirement_bid, "prepare_requirements_bid", lambda _: [])
    monkeypatch.setattr(pdf_format, "assemble_from_word_format", lambda *a, **kw: None)
    with pytest.raises(AppError, match="未截到投标文件格式章") as error:
        _write(brief, tmp_path)
    assert error.value.status_code == 422
    assert not list(tmp_path.rglob("*.docx"))


@pytest.mark.parametrize("missing_slots", [True, False])
def test_filtered_empty_media_is_not_restored(
    brief, tmp_path, isolated, monkeypatch, missing_slots
):
    item = PlaceholderItem(key="license", title="营业执照")
    monkeypatch.setattr(
        slots, "prepare_bid_slots", lambda _: ([item], {"license": [Path("外部.png")]})
    )
    monkeypatch.setattr(
        assemble, "attachments_for_slots", Mock(side_effect=AssertionError("禁止重载"))
    )
    brief.outlineItems = [OutlineItem(id="scan", title="营业执照", kind="scan")]
    _, notes = _write(brief, tmp_path, catalog_slots=None if missing_slots else [item])
    assert "资料库缺少营业执照，请在资料库对应项上传" in notes
    assert placeholders.place_unmatched_slots.call_args.kwargs["media"] == {}


def test_scan_keeps_media_and_bookmark_order(brief, tmp_path, isolated):
    brief.bidBondYuan = None
    image = tmp_path / "证明.png"
    Image.new("RGB", (100, 50), "orange").save(image)
    source = image.read_bytes()
    brief.outlineItems = [
        OutlineItem(id="first", kind="scan", title="营业执照"),
        OutlineItem(id="omitted", kind="scan", title="跳过材料", skipped=True),
        OutlineItem(id="last", kind="unknown", title="项目说明", body="依照日程分批供货。"),
    ]
    doc, _ = _write(brief, tmp_path, catalog_media={"first": [image]})
    elements = list(doc.element.body)
    anchors = [
        (index, n.get(qn("w:name")))
        for index, el in enumerate(elements)
        for n in el.iter(qn("w:bookmarkStart"))
    ]
    assert [name for _, name in anchors] == ["toc_first", "toc_last"]
    [drawing] = [i for i, el in enumerate(elements) if list(el.iter(qn("w:drawing")))]
    assert anchors[0][0] < drawing < anchors[1][0]
    assert len(doc.inline_shapes) == 1
    assert image.read_bytes() == source
    with ZipFile(tmp_path / "A/02/标书.docx") as archive:
        assert [n for n in archive.namelist() if n.startswith("word/media/")] == [
            "word/media/image1.png"
        ]
        # 写入时可能重新编码 PNG，逐像素对照原图。
        with Image.open(BytesIO(archive.read("word/media/image1.png"))) as embedded:
            assert embedded.size == (100, 50)
            assert embedded.convert("RGB").tobytes() == Image.open(BytesIO(source)).tobytes()


@pytest.mark.parametrize("amount,expected", [(0, "0.00"), (1234.56, "1234.56")])
def test_copy_only_fills_the_bid_bond_amount(brief, tmp_path, isolated, amount, expected):
    brief.bidBondYuan = amount
    brief.outlineItems = [
        OutlineItem(
            id="bond",
            kind="unknown",
            title="资金安排",
            body="其他费用（¥ ）\n投标保证金（¥ ）\n履约保证金（¥ ）",
        )
    ]
    doc, _ = _write(brief, tmp_path)
    text = "".join(p.text for p in doc.paragraphs).replace(" ", "")
    assert f"投标保证金（¥{expected}）" in text
    assert "其他费用（¥）" in text
    assert "履约保证金（¥）" in text


def test_technical_draft_wins_over_invitation_excerpt(brief, tmp_path, isolated):
    brief.autoDraftTechPlan = True
    brief.outlineItems = [
        OutlineItem(
            id="t",
            title="供货安排",
            kind="tech_chapter",
            body="这是招标方的要求。",
            draftBody="分批到货，逐批验收。",
        ),
    ]
    doc, notes = _write(brief, tmp_path)
    lines = [p.text for p in doc.paragraphs]
    assert "分批到货，逐批验收。" in lines
    assert "这是招标方的要求。" not in lines
    assert "已按组卷大纲用模块填写 1 节" in notes


@pytest.mark.parametrize("in_outline", [False, True])
def test_qualification_attached_once_at_first_match_or_at_end(
    brief, tmp_path, isolated, monkeypatch, in_outline
):
    brief.attachQualifications = True
    brief.outlineItems = [OutlineItem(id="text", title="供货说明", kind="unknown")]
    if in_outline:
        brief.outlineItems[:0] = [
            OutlineItem(id="a", kind="scan", title="企业资质"),
            OutlineItem(id="b", kind="scan", title="资格审查资料"),
        ]
    attach = Mock(return_value=["已插入资质文件", "已插入资质文件"])
    monkeypatch.setattr(document, "qualification_attach_notes", attach)
    pdf = tmp_path / "资质.pdf"
    _, notes = _write(brief, tmp_path, qualification_pdf=pdf)
    attach.assert_called_once()
    assert attach.call_args.args[1] == pdf
    assert attach.call_args.kwargs == (
        {"title": False, "leading_break": False} if in_outline else {}
    )
    assert notes.count("已插入资质文件") == 1


def test_original_full_format_reopens_each_saved_version(brief, tmp_path, monkeypatch):
    brief.autoDraftBizResp = True
    brief.technicalPackage = {"sections": []}
    stages = []

    def original(_brief, path, **kw):
        doc = Document()
        doc.add_paragraph("原格式")
        doc.save(path)
        return path, ["原件"]

    def stage(label):
        def append(doc, *a, **kw):
            assert [p.text for p in doc.paragraphs] == ["原格式", *stages]
            stages.append(label)
            doc.add_paragraph(label)
            return [label]

        return append

    def unify(path, scoped, **kw):
        assert kw == {"link_toc": True, "preserve_headings": True}
        doc = Document(path)
        stage("合卷")(doc)
        doc.save(path)

    monkeypatch.setattr(pdf_format, "assemble_from_word_format", original)
    monkeypatch.setattr(assemble, "_fill_business_format_sections", lambda *a, **kw: (0, []))
    monkeypatch.setattr(technical_render, "render", stage("技术包"))
    monkeypatch.setattr(business_render, "finalize_business_responses", stage("商务响应"))
    monkeypatch.setattr(pdf_format, "unify_full_docx", unify)
    monkeypatch.setattr(technical_toc, "finalize", stage("目录"))
    monkeypatch.setattr(
        document, "finalize_body_layout", Mock(side_effect=AssertionError("应延后排版"))
    )
    path, notes = assemble.assemble_bid_docx(
        brief,
        tmp_path / "合卷.docx",
        catalog_slots=[],
        catalog_media={},
        volume="full",
        defer_layout=True,
    )
    assert [p.text for p in Document(path).paragraphs] == [
        "原格式",
        "技术包",
        "商务响应",
        "合卷",
        "目录",
    ]
    assert notes == ["原件", "技术包", "商务响应", "目录"]
    assert brief._heading_style_report == {"source": "original", "changes": 0, "violations": 0}


def test_anonymous_technical_package_keeps_named_input_for_scrub_and_qa(
    brief, tmp_path, isolated, monkeypatch
):
    brief.techAnonymous = True
    brief.technicalPackage = {
        "qa": {"scoringUniqueness": {"duplicate": 0}, "scoringItems": ["验收"]}
    }
    brief.agentName = "历史人员"
    brief.agentNameSource = "history"
    brief.agentIdNo = "旧值"

    def original(scoped, path, **kw):
        assert (scoped.bidderName, scoped.legalPersonName, scoped.agentName) == ("", "", "")
        assert kw["catalog_media"] == {}
        Document().save(path)
        return path, []

    monkeypatch.setattr(pdf_format, "assemble_from_word_format", original)
    monkeypatch.setattr(technical_render, "render", Mock(return_value=[]))
    monkeypatch.setattr(pdf_format, "scrub_anonymous_docx", Mock())
    monkeypatch.setattr(native_outline, "prefer_native_format", lambda _: False)
    path, _ = assemble.assemble_bid_docx(
        brief,
        tmp_path / "技术.docx",
        catalog_slots=[],
        catalog_media={"license": [Path("甲.png")]},
        volume="technical",
        defer_layout=True,
    )
    pdf_format.scrub_anonymous_docx.assert_called_once_with(path, brief)
    assert (brief.bidderName, brief.agentName, brief.agentIdNo) == ("甲公司", "", "")
    assert sorted(f.name for f in tmp_path.iterdir()) == ["技术.docx", "技术.qa.json"]
    assert json.loads(path.with_suffix(".qa.json").read_text(encoding="utf-8")) == {
        "technical": {
            "volume": "technical",
            "source": "generated",
            "scoringUniqueness": {"duplicate": 0},
            "scoringGeneration": {"sections": [{"items": ["验收"]}]},
        },
    }


def _chapters(brief, items):
    from api.services.tenders.assembly_plan import AssemblyInputs, iter_chapters

    inputs = AssemblyInputs(
        named=brief,
        brief=brief,
        volume="business",
        native=False,
        anonymous=False,
        render_package=False,
        defer_layout=True,
        qualification_pdf=None,
        slots=[],
        media={},
        facts=[],
    )
    return [
        (section.index, section.item.id, section.action.name)
        for section in iter_chapters(inputs, items)
    ]


def test_body_skips_duplicates_without_reassigning_directory_positions(brief):
    brief.layoutMode = "chapter5"
    items = [
        OutlineItem(id="letter", title="投标函", kind="letter"),
        OutlineItem(id="extra", title="投标函", kind="letter"),
        OutlineItem(id="appendix", title="投标函附录", kind="letter"),
        OutlineItem(id="q", title="分项报价", kind="quote"),
        OutlineItem(id="q2", title="报价清单", kind="quote"),
        OutlineItem(id="last", title="设备供货计划", kind="tech_chapter"),
    ]
    assert _chapters(brief, items) == [
        (0, "letter", "MODULE"),
        (2, "appendix", "MODULE"),
        (3, "q", "MODULE"),
        (5, "last", "MODULE"),
    ]


@pytest.mark.parametrize(
    "layout, body, action",
    [
        ("outline", "项目|偏离说明\n1|", "MODULE"),
        ("outline", "项目|偏离说明\n1|按原表逐项填写", "COPY"),
        ("chapter5", "项目|偏离说明\n1|按原表逐项填写", "MODULE"),
    ],
)
def test_original_form_and_empty_headers_have_distinct_actions(brief, layout, body, action):
    brief.layoutMode = layout
    item = OutlineItem(id="dev", title="技术偏离表", kind="tech_dev", body=body)
    assert _chapters(brief, [item]) == [(0, "dev", action)]
    assert item.body == body


def test_assembly_plan_reserves_only_one_qualification_slot(brief):
    brief.attachQualifications = True
    items = [
        OutlineItem(id="q1", title="企业资质", kind="scan"),
        OutlineItem(id="q2", title="资质证明", kind="scan"),
    ]
    assert _chapters(brief, items) == [(0, "q1", "QUALIFICATION"), (1, "q2", "SCAN")]
