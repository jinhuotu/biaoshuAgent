"""从记录入口检验准备阶段的边界，模型、资料库和写文件用可控替身。"""

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from api.services import bid_table_import
from api.services.models import runtime
from api.services.tenders import (
    assets,
    categories,
    company_materials,
    expiry_check,
    gen_tech_plan,
    library_kb,
    material_intents,
    material_store,
    placeholders,
    records,
    scoring_basis,
    scoring_points,
    technical_sources,
    technical_package,
    tender_facts,
)
from api.services.tenders.schema import BidBrief, MaterialUse, OutlineItem, PlaceholderItem
from common.errors import AppError
from db import session

pytestmark = pytest.mark.asyncio


@pytest.fixture
def brief():
    return BidBrief(
        projectName="设备采购",
        tenderer="采购方",
        bidderName="甲公司",
        generateVolume="technical",
        packageNo="02",
        lotNo="A",
    )


@pytest.fixture
def pipeline(monkeypatch):
    """只替换外部输入和输出，实际执行校验、资料合并、分卷选择和告警整理。"""
    slots = [PlaceholderItem(key="license", title="营业执照")]
    for name, result in (
        ("catalog_placeholders", slots),
        ("performance_from_library", []),
        ("count_uncached_performance_files", 0),
        ("resolve_attachments", {}),
        ("legal_persons_from_library", []),
        ("library_facts", []),
    ):
        monkeypatch.setattr(library_kb, name, AsyncMock(return_value=result))
    monkeypatch.setattr(records, "_word_library_inputs", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(material_intents, "recognize_material_demands", AsyncMock(return_value=[]))
    monkeypatch.setattr(placeholders, "this_bid_keys", lambda **kw: (["license"], ["license"]))
    monkeypatch.setattr(categories, "technical_soft_issues", lambda *a, **kw: [])
    monkeypatch.setattr(expiry_check, "generation_expiry_warnings", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        company_materials, "scoped_library_media", AsyncMock(return_value=({}, set(), set(), []))
    )
    monkeypatch.setattr(technical_package, "draft_package", AsyncMock(return_value=(None, [])))
    monkeypatch.setattr(
        gen_tech_plan, "draft_technical_plan", AsyncMock(side_effect=AssertionError("不应重写章节"))
    )
    monkeypatch.setattr(scoring_basis, "read_scoring_points", Mock(return_value=[]))
    monkeypatch.setattr(
        runtime,
        "build_llm_client",
        AsyncMock(return_value=SimpleNamespace(complete=AsyncMock(return_value="承诺一"))),
    )
    monkeypatch.setattr(
        records, "generate_bid", Mock(return_value={"techDocxFile": "02/技术.docx"})
    )
    monkeypatch.setattr(
        records,
        "generate_pair",
        Mock(return_value={"docxFile": "02/商务.docx", "techDocxFile": "02/技术.docx"}),
    )


async def test_library_errors_other_than_missing_base_stop_generation(brief, monkeypatch):
    error = AppError(msg="资料库无权访问", status_code=403)
    monkeypatch.setattr(library_kb, "read_library_base", AsyncMock(side_effect=error))
    with pytest.raises(AppError) as blocked:
        await records._word_library_inputs(None, brief)
    assert blocked.value is error


async def test_confirmed_batch_checks_format_then_uses_only_confirmed_inputs(brief, pipeline):
    brief.layoutMode = "outline"
    batch = SimpleNamespace(assemble=Mock(return_value=({"files": ["02/原表.docx"]}, {})))
    with pytest.raises(AppError, match="请先预览"):
        await records._prepare_and_generate(None, brief, confirmed_batch=batch)
    batch.assemble.assert_not_called()
    brief.formatConfirmed = True
    result = await records._prepare_and_generate(
        None, brief, confirmed_batch=batch, material_owner_id=7
    )
    assert result == ({"files": ["02/原表.docx"]}, {})
    batch.assemble.assert_called_once_with(brief, 7)
    library_kb.catalog_placeholders.assert_not_awaited()
    records.generate_bid.assert_not_called()


@pytest.mark.parametrize(
    "override", [{"owner": 8}, {"confirmed": False}, {"invitationId": "other"}]
)
async def test_import_must_belong_to_this_request(brief, pipeline, monkeypatch, override):
    brief.bidTableImportId = "sheet"
    data = {"owner": 7, "confirmed": True, "invitationId": "", "rows": [], **override}
    monkeypatch.setattr(bid_table_import, "load_import", lambda _: data)
    with pytest.raises(AppError) as error:
        await records._prepare_and_generate(None, brief, material_owner_id=7)
    assert error.value.status_code == 422
    library_kb.catalog_placeholders.assert_not_awaited()


@pytest.mark.parametrize("price,allowed", [(100.01, True), (100.02, False)])
async def test_confirmed_total_accepts_one_cent_difference(
    brief, pipeline, monkeypatch, price, allowed
):
    brief.bidTableImportId = "sheet"
    brief.bidPriceYuan = price
    rows = [{"kind": "quote", "values": [""] * 9 + [amount]} for amount in ("60.21", "39.79")]
    data = {"owner": 7, "confirmed": True, "invitationId": "", "rows": [*rows, {"kind": "other"}]}
    monkeypatch.setattr(bid_table_import, "load_import", lambda _: data)
    if not allowed:
        with pytest.raises(AppError, match="投标总价"):
            await records._prepare_and_generate(None, brief, material_owner_id=7)
        records.generate_bid.assert_not_called()
        return
    await records._prepare_and_generate(None, brief, material_owner_id=7)
    assert brief.bidPriceYuan == 100


async def test_workbench_uses_saved_body_scoped_facts_and_final_attachments(brief, pipeline):
    brief.autoDraftTechPlan = True
    brief.outlineItems = [OutlineItem(id="t", title="技术方案", kind="tech_plan", draftBody="原文")]
    brief.legalPersonKey = "old"
    brief.legalPersonName = "同名"
    brief.legalPersonIdNo = "10x"
    library_kb.legal_persons_from_library.return_value = [
        {"key": "a", "name": "同名", "idNo": "20X"},
        {"key": "b", "name": "同名", "idNo": "10X", "gender": "女", "age": "40"},
    ]
    library_kb.library_facts.return_value = [
        {"fileId": key} for key in ("foreign", "bound", "allowed")
    ]
    records._word_library_inputs.return_value = ([{"id": "binding"}], {"bound": Path("原件.docx")})
    library_media = {"license": [Path("旧.png")], "product": [Path("原件.DOCX"), Path("图.png")]}
    company_materials.scoped_library_media.return_value = (
        library_media,
        {"allowed", "bound"},
        {"a"},
        ["范围提示"],
    )
    material_intents.recognize_material_demands.return_value = ["需求提示", "范围提示"]
    expiry_check.generation_expiry_warnings.return_value = ["过期提示"]
    override = {"license": [Path("02/当前.png")]}
    result, match = await records._prepare_and_generate(
        None,
        brief,
        saved_chapters_only=True,
        workbench_attachments=override,
        peer_ready=True,
    )
    assert (brief.packageNo, brief.lotNo, brief.outlineItems[0].draftBody) == ("02", "A", "原文")
    assert (
        brief.legalPersonKey,
        brief.legalPersonIdNo,
        brief.legalPersonGender,
        brief.legalPersonAge,
    ) == ("b", "10X", "女", "40")
    technical_package.draft_package.assert_not_awaited()
    gen_tech_plan.draft_technical_plan.assert_not_awaited()
    kw = records.generate_bid.call_args.kwargs
    assert kw["catalog_facts"] == [{"fileId": "allowed"}]
    assert kw["word_sources"] == {"bound": Path("原件.docx")}
    assert kw["catalog_media"] == {**override, "product": [Path("图.png")]}
    assert expiry_check.generation_expiry_warnings.await_args.args[2] == kw["catalog_media"]
    assert [row["key"] for row in match["matched"]] == ["license"]
    assert (result["techDocxFile"], result["otherVolumeReady"]) == ("02/技术.docx", True)
    assert result["warnings"][:2] == ["范围提示", "需求提示"]
    assert result["warnings"][-1] == "过期提示"


async def test_ambiguous_person_does_not_rebind_or_render(brief, pipeline):
    brief.legalPersonName = "同名"
    library_kb.legal_persons_from_library.return_value = [
        {"key": key, "name": "同名"} for key in ("a", "b")
    ]
    with pytest.raises(AppError, match="多位法定代表人"):
        await records._prepare_and_generate(None, brief)
    records.generate_bid.assert_not_called()


async def test_reference_ids_only_reach_the_two_draft_attempts(brief, pipeline, monkeypatch):
    brief.autoDraftTechPlan = True
    brief.techPlanSourceIds = ["user"]
    brief.materialSelections = {"manual": MaterialUse(enabled=True)}
    adapt = Mock(side_effect=lambda owner, b, slots, media: (slots, media, [], ["ref"]))
    monkeypatch.setattr(material_store, "generation_inputs", adapt)
    with pytest.raises(AppError, match="缺少所属用户"):
        await records._prepare_and_generate(None, brief)
    adapt.assert_not_called()
    prepared = brief.model_copy(deep=True)
    prepared.outlineItems = [OutlineItem(title="技术方案", draftBody="方案正文")]
    gen_tech_plan.draft_technical_plan.side_effect = None
    gen_tech_plan.draft_technical_plan.return_value = (prepared, ["已补写"])
    await records._prepare_and_generate(None, brief, material_owner_id=7)
    assert adapt.call_args.args[0] == 7
    for draft in (technical_package.draft_package, gen_tech_plan.draft_technical_plan):
        assert draft.await_args.args[1].techPlanSourceIds == ["user", "ref"]
    assert brief.techPlanSourceIds == ["user"]
    assert brief.outlineItems[0].draftBody == "方案正文"


@pytest.mark.parametrize("fatal", [False, True])
async def test_parallel_scoring_can_degrade_but_package_failure_stops_render(
    brief, pipeline, monkeypatch, fatal
):
    brief.generateBoth = True
    monkeypatch.setattr(session, "AsyncSessionLocal", lambda: nullcontext(object()))
    scoring_basis.read_scoring_points.side_effect = RuntimeError("评分不可用")
    if fatal:
        technical_package.draft_package.side_effect = ValueError("技术包错误")
        with pytest.raises(ValueError, match="技术包错误"):
            await records._prepare_and_generate(object(), brief)
        records.generate_pair.assert_not_called()
        return
    technical_package.draft_package.return_value = ({"id": "02"}, ["技术包完成"])
    result, _ = await records._prepare_and_generate(object(), brief)
    assert brief.technicalPackage == {"id": "02"}
    assert result["warnings"][:2] == ["评分叙述预生成失败，已走降级：评分不可用", "技术包完成"]
    assert (result["generateVolume"], result["otherVolumeReady"]) == ("business", True)
    assert (result["docxFile"], result["techDocxFile"]) == ("02/商务.docx", "02/技术.docx")
    assert records.generate_pair.call_args.kwargs["catalog_facts"] == [
        {"_other_pledges": ["承诺一"]}
    ]
    records.generate_bid.assert_not_called()


async def test_pending_approval_cannot_enter_generation(brief, pipeline, monkeypatch):
    row = SimpleNamespace(user_id=7, status="pending")
    monkeypatch.setattr(records, "_get_row", AsyncMock(return_value=row))
    with pytest.raises(AppError, match="不可重新生成"):
        await records.regenerate_from_record(
            None, "record", user=SimpleNamespace(id=7), admin=False, brief=brief
        )
    assert row.status == "pending"
    library_kb.catalog_placeholders.assert_not_awaited()


async def test_demo_without_company_bypasses_library_and_assembly(brief, pipeline, monkeypatch):
    from api.services.tenders import demo

    monkeypatch.setattr(demo, "demo_enabled", lambda: True)
    output = {"techDocxFile": "demo.docx"}
    monkeypatch.setattr(demo, "build_demo_output", AsyncMock(return_value=output))
    generated, match = await records._generate_for_record(None, brief)
    assert generated == output
    assert match == {"matched": [], "missingFiles": [], "createdItems": []}
    library_kb.catalog_placeholders.assert_not_awaited()
    brief.bidderCompanyId = "bound"
    with pytest.raises(AppError) as error:
        await records._generate_for_record(None, brief)
    assert error.value.status_code == 403
    demo.build_demo_output.assert_awaited_once()


@pytest.mark.parametrize("status,missing", [("filled", False), ("failed", True)])
async def test_only_placed_word_removes_missing_warning(brief, pipeline, status, missing):
    brief.generateVolume = "business"
    outcome = {"bindingId": "b", "targetTitle": "营业执照", "status": status}
    records.generate_bid.return_value = {
        "docxFile": "02/商务.docx",
        "wordMaterialOutcomes": [outcome],
        "warnings": ["资料库缺少营业执照，请在资料库对应项上传", "资料库缺少其他，请补充"],
    }
    result, match = await records._prepare_and_generate(None, brief)
    assert match["wordMaterials"] == [outcome]
    assert bool(match["missingFiles"]) == missing
    assert ("资料库缺少营业执照，请在资料库对应项上传" in result["warnings"]) == missing
    assert "资料库缺少其他，请补充" in result["warnings"]
    assert (result["otherVolume"], result["otherVolumeReady"]) == ("technical", False)
    technical_package.draft_package.assert_not_awaited()


@pytest.mark.parametrize("status", ["manual", "edited"])
async def test_explicit_technical_edits_survive_empty_package(brief, pipeline, status):
    brief.outlineItems = [
        OutlineItem(id="manual", title="技术方案", kind="tech_plan", draftStatus=status),
    ]
    await records._prepare_and_generate(None, brief)
    technical_package.draft_package.assert_awaited_once()
    gen_tech_plan.draft_technical_plan.assert_not_awaited()


async def test_combined_volume_passes_scoring_facts_and_writes_one_document(
    brief, pipeline, monkeypatch
):
    brief.generateVolume = "full"
    brief.quality = "验收合格"
    brief.deliveryDays = 30
    monkeypatch.setattr(assets, "load_invitation_text", lambda _: "项目名称：设备采购\n")
    monkeypatch.setattr(
        tender_facts,
        "extract_tender_facts",
        lambda _: {"facts": {"质量标准": "原要求", "建设地点": "东区"}},
    )
    scoring_basis.read_scoring_points.return_value = [
        SimpleNamespace(
            item="交货进度",
            criterion="计划完整",
            target_section="进度",
            item_score_min=0,
            item_score_max=5,
        )
    ]
    narrative = AsyncMock(return_value="到货前完成检验。")
    monkeypatch.setattr(scoring_points, "generate_scoring_narrative", narrative)
    records.generate_bid.return_value = {"docxFile": "02/合卷.docx"}
    result, _ = await records._prepare_and_generate(None, brief)
    facts = json.loads(narrative.await_args.kwargs["facts"])
    assert facts["项目名称"] == "设备采购"
    assert facts["质量标准"] == "验收合格"
    assert facts["计划工期"] == 30
    assert facts["建设地点"] == "东区"
    assert records.generate_bid.call_args.kwargs["catalog_facts"] == [
        {"_scoring_drafts": {"交货进度": "到货前完成检验。"}},
        {"_other_pledges": ["承诺一"]},
    ]
    technical_package.draft_package.assert_awaited_once()
    records.generate_pair.assert_not_called()
    assert (result["docxFile"], result["generateVolume"], result["otherVolume"]) == (
        "02/合卷.docx",
        "full",
        "",
    )


@pytest.mark.parametrize("auto", [False, True])
async def test_business_volume_cannot_redraft_technical_chapters(
    brief, pipeline, monkeypatch, auto
):
    brief.generateVolume = "business"
    brief.autoDraftTechPlan = auto
    brief.techPlanSourceIds = ["user-02"]
    brief.outlineItems = [OutlineItem(id="t", title="技术方案", kind="tech_plan")]
    validate = Mock(return_value="")
    monkeypatch.setattr(technical_sources, "user_sources", validate)
    records.generate_bid.return_value = {"docxFile": "02/商务.docx"}
    result, _ = await records._prepare_and_generate(None, brief)
    assert result["docxFile"] == "02/商务.docx"
    assert (brief.lotNo, brief.packageNo, brief.outlineItems[0].draftBody) == ("A", "02", "")
    technical_package.draft_package.assert_not_awaited()
    gen_tech_plan.draft_technical_plan.assert_not_awaited()
    assert validate.call_args.args[0] == ["user-02"]
    assert "本次未启用技术方案自动起草，上传技术资料未送入模型" in result["warnings"]


@pytest.mark.parametrize("parallel", [False, True])
async def test_chapter_fallback_preserves_earlier_scoring_warning(
    brief, pipeline, monkeypatch, parallel
):
    brief.generateVolume = "full"
    brief.outlineItems = [OutlineItem(id="t", title="供货安排", kind="tech_chapter")]
    scoring_basis.read_scoring_points.side_effect = RuntimeError("评分服务不可用")
    monkeypatch.setattr(session, "AsyncSessionLocal", lambda: nullcontext(object()))
    prepared = brief.model_copy(deep=True)
    prepared.outlineItems[0].draftBody = "验收合格后分批交付。"
    prepared.techScorecard = "检查供货安排"
    gen_tech_plan.draft_technical_plan.side_effect = None
    gen_tech_plan.draft_technical_plan.return_value = (prepared, ["技术章节完成"])
    records.generate_bid.return_value = {"docxFile": "02/合卷.docx"}
    result, _ = await records._prepare_and_generate(object() if parallel else None, brief)
    assert result["warnings"][:2] == [
        "评分叙述预生成失败，已走降级：评分服务不可用",
        "技术章节完成",
    ]
    assert brief.outlineItems[0].draftBody == "验收合格后分批交付。"
    assert brief.techScorecard == "检查供货安排"
    assert result["generateVolume"] == "full"


async def test_cancelled_scoring_is_not_a_successful_fallback(brief, pipeline, monkeypatch):
    brief.generateBoth = True
    monkeypatch.setattr(session, "AsyncSessionLocal", lambda: nullcontext(object()))
    scoring_basis.read_scoring_points.side_effect = asyncio.CancelledError()
    technical_package.draft_package.return_value = ({"id": "02"}, [])
    with pytest.raises(asyncio.CancelledError):
        await records._prepare_and_generate(object(), brief)
    runtime.build_llm_client.assert_not_awaited()
    records.generate_pair.assert_not_called()
    assert brief.technicalPackage == {}


async def test_technical_fallback_keeps_package_and_source_notes(brief, pipeline, monkeypatch):
    brief.techPlanSourceIds = ["A-02"]
    brief.outlineItems = [OutlineItem(id="t", title="供货安排", kind="tech_chapter")]
    technical_package.draft_package.return_value = ({}, ["技术包未匹配"])
    check = Mock(return_value="")
    monkeypatch.setattr(technical_sources, "user_sources", check)

    async def draft(db, source):
        # 模拟起草器在消费附件时执行自己的来源校验，准备阶段不应再重复读取。
        technical_sources.user_sources(source.techPlanSourceIds, brief=source, notes=[])
        return source, ["已校验资料 A-02"]

    gen_tech_plan.draft_technical_plan.side_effect = draft
    result, _ = await records._prepare_and_generate(None, brief)
    check.assert_called_once()
    assert check.call_args.args[0] == ["A-02"]
    assert result["warnings"][:2] == ["技术包未匹配", "已校验资料 A-02"]
    assert not any("未送入模型" in note for note in result["warnings"])


async def test_scoring_without_valid_invitation_never_reads_original(brief, monkeypatch):
    from api.services.tenders import generation_drafts, pdf_format

    brief.invitationId = "旧记录无有效编号"
    monkeypatch.setattr(pdf_format, "_word_format_file", lambda _: None)
    directory = Mock(side_effect=AssertionError("无有效编号时不能查找原件"))
    monkeypatch.setattr(assets, "tender_invitations_dir", directory)
    assert await generation_drafts._prepare_scoring_drafts(None, brief) == {}
    directory.assert_not_called()


async def test_failed_parallel_package_does_not_start_new_model_calls(brief, pipeline, monkeypatch):
    brief.generateBoth = True
    monkeypatch.setattr(session, "AsyncSessionLocal", lambda: nullcontext(object()))
    technical_package.draft_package.side_effect = ValueError("技术资料错误")
    with pytest.raises(ValueError, match="技术资料错误"):
        await records._prepare_and_generate(object(), brief)
    runtime.build_llm_client.assert_not_awaited()
    records.generate_pair.assert_not_called()


async def test_parallel_workers_isolate_sessions_and_reference_files(brief, pipeline, monkeypatch):
    from api.services.tenders import generation_drafts

    parent_db, scoring_db, package_db = object(), object(), object()
    brief.generateBoth = True
    brief.techPlanSourceIds = ["original"]
    brief.materialSelections = {"manual": MaterialUse(enabled=True)}
    monkeypatch.setattr(
        material_store,
        "generation_inputs",
        lambda owner, b, slots, media: (slots, media, [], ["ref-02"]),
    )
    monkeypatch.setattr(
        session,
        "AsyncSessionLocal",
        Mock(side_effect=[nullcontext(scoring_db), nullcontext(package_db)]),
    )

    async def score(db, copy):
        copy.techPlanSourceIds.append("score-only")
        return {"工期": "按期完成"}

    scoring = AsyncMock(side_effect=score)
    monkeypatch.setattr(generation_drafts, "_prepare_scoring_drafts", scoring)
    technical_package.draft_package.return_value = ({"id": "02"}, ["技术包完成"])
    await records._prepare_and_generate(parent_db, brief, material_owner_id=7)
    assert scoring.await_args.args[0] is scoring_db
    assert scoring.await_args.args[1].techPlanSourceIds == ["original", "score-only"]
    assert technical_package.draft_package.await_args.args[0] is package_db
    assert technical_package.draft_package.await_args.args[1].techPlanSourceIds == [
        "original",
        "ref-02",
    ]
    assert brief.techPlanSourceIds == ["original"]
    assert records.generate_pair.call_args.kwargs["catalog_facts"][0] == {
        "_scoring_drafts": {"工期": "按期完成"}
    }


@pytest.mark.parametrize("has_format_scores", [True, False])
async def test_scoring_uses_format_before_original_word(
    brief, monkeypatch, tmp_path, has_format_scores
):
    from docx import Document

    from api.services.tenders import generation_drafts, pdf_format

    def save(path, title):
        doc = Document()
        if title:
            doc.add_paragraph("第三章 评标办法")
            table = doc.add_table(rows=1, cols=4)
            for cell, value in zip(
                table.rows[0].cells,
                ["2.1", "商务评分标准（5分）", title, "方案完整0-5分"],
                strict=True,
            ):
                cell.text = value
        else:
            doc.add_paragraph("投标文件格式")
        doc.save(path)
        return path.read_bytes()

    brief.invitationId = "abcdef123456"
    original = tmp_path / "abcdef123456.docx"
    template = tmp_path / "abcdef123456.format.docx"
    before = save(original, "原表交付计划")
    before_format = save(template, "格式章供货安排" if has_format_scores else "")
    monkeypatch.setattr(assets, "tender_invitations_dir", lambda: tmp_path)
    monkeypatch.setattr(pdf_format, "_word_format_file", lambda _: template)
    monkeypatch.setattr(runtime, "build_llm_client", AsyncMock(return_value=object()))
    narrative = AsyncMock(return_value="按期交付")
    monkeypatch.setattr(scoring_points, "generate_scoring_narrative", narrative)
    output = await generation_drafts._prepare_scoring_drafts(None, brief)
    expected = "格式章供货安排" if has_format_scores else "原表交付计划"
    assert output == {expected: "按期交付"}
    narrative.assert_awaited_once()
    assert narrative.await_args.kwargs["criterion"] == "方案完整0-5分"
    assert narrative.await_args.kwargs["score"] == "0 / 5"
    assert original.read_bytes() == before and template.read_bytes() == before_format
