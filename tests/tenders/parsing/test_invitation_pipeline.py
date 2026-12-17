"""邀请书入口回归。使用手写的 Word 正文、分包和公司资料，隔离外部模型和数据库。"""

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from docx import Document
from fastapi import UploadFile

from api.services.tenders import assets, extract, extract_chunks_optimized, library_kb
from api.services.tenders.schema import BidBrief, MaterialDemand, PlaceholderItem
from common.errors import AppError

pytestmark = pytest.mark.asyncio
LETTER = "投标邀请书，招标编号：NEW-2026-01，交货期为45天。"
APPENDIX = "分标甲，标段编号 L-7，分包名称为东区，分包编号 P-2，请按时交货。"


def word(name="邀请书.docx", text=LETTER):
    data = BytesIO()
    doc = Document()
    doc.add_paragraph(text)
    doc.save(data)
    data.seek(0)
    return UploadFile(filename=name, file=data)


@pytest.fixture
def model(monkeypatch, tmp_path):
    monkeypatch.setattr(assets, "get_settings", lambda: SimpleNamespace(storage_root=tmp_path))
    monkeypatch.setattr(extract_chunks_optimized, "_CACHE", {})
    monkeypatch.setattr(extract, "load_history_playbooks", AsyncMock(return_value=[]))
    monkeypatch.setattr(extract, "latest_company_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(extract, "latest_agent_profile", AsyncMock(return_value=None))
    for name in (
        "catalog_placeholders",
        "list_library_items",
        "performance_from_library",
        "legal_persons_from_library",
        "persist_parsed_materials",
    ):
        monkeypatch.setattr(library_kb, name, AsyncMock(return_value=[]))
    client = SimpleNamespace(complete=AsyncMock(return_value="{}"))
    monkeypatch.setattr(extract, "build_llm_client", AsyncMock(return_value=client))
    return client.complete


@pytest.mark.parametrize("case", ["pdf", "short", "conflict", "empty", "too_many"])
async def test_invalid_input_stops_before_model(case, model):
    uploads = [word()]
    options = {}
    if case == "pdf":
        uploads.append(UploadFile(filename="附录/邀请函.pdf", file=BytesIO(b"%PDF")))
        message = r"附录/邀请函.pdf.*\.docx"
    elif case == "short":
        uploads.append(word("补充.docx", "正文不足"))
        message = "补充.docx.*正文过短"
    elif case == "conflict":
        options = dict(quote_upload=word(), quote_record_ids=["record-1"])
        message = "不能同时选择"
    else:
        uploads = [] if case == "empty" else uploads * 6
        message = "1–5"
    with pytest.raises(AppError, match=message) as error:
        await extract.parse_invitation(None, uploads, **options)
    assert error.value.status_code == 422
    extract.build_llm_client.assert_not_awaited()
    assert not list(assets.tender_invitations_dir().glob("*.sources.json"))


async def test_timeout_keeps_source_and_does_not_publish_materials(monkeypatch, model):
    monkeypatch.setattr(extract_chunks_optimized, "_RETRY_BACKOFF_SECONDS", 0)
    model.side_effect = TimeoutError()
    with pytest.raises(AppError, match="AI 抽取超时.*第 1 / 1 块.*重试") as error:
        await extract.parse_invitation(None, word())
    assert error.value.status_code == 504
    assert model.await_count == 2
    library_kb.persist_parsed_materials.assert_not_awaited()
    [source] = assets.tender_invitations_dir().glob("*.txt")
    assert source.read_text(encoding="utf-8") == LETTER


@pytest.mark.parametrize("same_company", [True, False])
async def test_originals_and_fields_follow_their_own_sources(model, same_company):
    bidder = "东区设备有限公司"
    current = BidBrief(
        bidderName=bidder,
        tenderNo="USER-777",
        generateVolume="business",
        bidTableImportId="old",
        quoteAutoPrice=True,
        bidPriceYuan=600,
        quoteSourceIncTax=600,
    )
    extract.latest_company_profile.return_value = {
        "bidderName": bidder if same_company else "西区工程有限公司",
        "bidderAddress": "北路一号",
        "companyFieldSources": {"bidderAddress": "登记资料"},
    }
    model.return_value = json.dumps(
        {
            "bidderName": "第三方公司",
            "bidderAddress": "模型猜测",
            "deliveryDays": 3,
            "tenderNo": "MODEL-888",
            "lotName": "分标甲",
            "lotNo": "L-7",
            "packageName": "东区",
            "packageNo": "P-2",
        },
        ensure_ascii=False,
    )
    uploads = [word(), word("分包说明.docx", APPENDIX)]
    original_bytes = [item.file.getvalue() for item in uploads]
    result = await extract.parse_invitation(
        None,
        uploads,
        current=current,
        persist_library=False,
        volume_locked=True,
        quote_upload=UploadFile(filename="空报价.xlsx", file=BytesIO()),
    )
    brief = result["brief"]
    assert [brief[k] for k in ("lotName", "lotNo", "packageName", "packageNo")] == [
        "分标甲",
        "L-7",
        "东区",
        "P-2",
    ]
    assert brief["tenderNo"] == "USER-777"
    assert brief["deliveryDays"] == 45
    assert brief["generateVolume"] == "business"
    assert brief["bidderName"] == bidder
    assert brief["bidderAddress"] == ("北路一号" if same_company else "")
    assert brief["companyFieldSources"] == ({"bidderAddress": "登记资料"} if same_company else {})
    assert brief["bidTableImportId"] == "" and brief["bidPriceYuan"] == 0
    assert current.bidPriceYuan == 600 and current.bidTableImportId == "old"
    assert result["fileNames"] == ["邀请书.docx", "分包说明.docx"]
    assert result["fileName"] == "邀请书.docx" and result["quoteFileNames"] == ["空报价.xlsx"]
    assert "空报价.xlsx" in result["notes"][-2] and "已跳过" in result["notes"][-2]
    assert result["notes"][-1] == "已合并 2 份文件（主文件：邀请书.docx）"
    text = LETTER + "\n\n" + APPENDIX
    assert result["preview"] == text and result["charCount"] == len(text)
    root = assets.tender_invitations_dir()
    key = brief["invitationId"]
    assert (root / f"{key}.txt").read_text(encoding="utf-8") == text
    rows = json.loads((root / f"{key}.sources.json").read_text(encoding="utf-8"))
    assert [(r["name"], r["letter"]) for r in rows] == [
        ("邀请书.docx", True),
        ("分包说明.docx", False),
    ]
    assert rows[0]["file"] == f"{key}.docx"
    assert [p.read_bytes() for p in (root / r["file"] for r in rows)] == original_bytes
    assert len(list(root.glob("*.docx"))) == 2
    library_kb.persist_parsed_materials.assert_not_awaited()
    extract.latest_agent_profile.assert_awaited_once_with(None, bidder_name=bidder)


async def test_final_matches_include_material_added_by_review(model, monkeypatch):
    from api.services.tenders import material_intents

    source = LETTER + "须提供营业执照。"
    library_kb.catalog_placeholders.return_value = [
        PlaceholderItem(key="license", title="营业执照")
    ]

    async def review(brief, **kwargs):
        assert kwargs["text"] == source
        brief.materialDemands = [
            MaterialDemand(id="d1", title="营业执照", slotKey="license", text="须提供营业执照。")
        ]
        assert kwargs["source_path"].stem == brief.invitationId
        brief.extraPlaceholders = [PlaceholderItem(key="license", title="营业执照")]
        brief.requiredSlotKeys = ["license"]
        brief.includeSlotKeys = ["license"]
        return ["本次要求提供营业执照"]

    monkeypatch.setattr(material_intents, "recognize_material_demands", review)
    result = await extract.parse_invitation(None, word(text=source), created_by=27)
    library_kb.persist_parsed_materials.assert_awaited_once_with(None, [], created_by=27)
    assert result["requiredSlotKeys"] == result["brief"]["requiredSlotKeys"] == ["license"]
    assert result["includeSlotKeys"] == result["brief"]["includeSlotKeys"] == ["license"]
    assert [slot["key"] for slot in result["placeholders"]] == ["license"]
    assert result["attachmentMatch"]["missingFiles"] == [
        dict(key="license", title="营业执照", fileCount=0, required=True, created=False)
    ]
    assert "本次要求提供营业执照" in result["notes"]


def quotation(name, count):
    from openpyxl import Workbook

    data = BytesIO()
    book = Workbook()
    book.active.append(["项目名称：", "东区充电桩采购项目"])
    book.active.append(["序号", "名称", "规格", "单位", "数量", "单价", "合价"])
    book.active.append([1, "直流充电桩", "30kW", "台", count, 1000, count * 1000])
    book.active.append([None, "含税合计", None, None, None, None, count * 1130])
    book.save(data)
    book.close()
    data.seek(0)
    return UploadFile(filename=name, file=data)


@pytest.mark.parametrize("multiple", [False, True])
async def test_quote_prices_use_only_accepted_sheets(model, multiple):
    files = [quotation("第一批.xlsx", 2)]
    if multiple:
        files += [UploadFile(filename="空表.xlsx", file=BytesIO()), quotation("第二批.xlsx", 3)]
    result = await extract.parse_invitation(
        None,
        word(text="东区充电桩采购项目投标邀请书，采购范围为直流充电桩，交货期为45天。"),
        current=BidBrief(projectName="东区充电桩采购项目", bidContent="直流充电桩"),
        quote_upload=files if multiple else files[0],
    )
    brief = result["brief"]
    assert brief["quoteMatchStatus"] == "matched"
    assert brief["quoteSource"] == "file"
    assert result["quoteFileName"] == brief["quoteSourceName"] == "第一批.xlsx"
    assert brief["bidPriceYuan"] == brief["quoteSourceIncTax"] == (5650 if multiple else 2260)
    assert [(line["seq"], line["qty"]) for line in brief["quoteLines"]] == (
        [("1", 2), ("2", 3)] if multiple else [("1", 2)]
    )
    if multiple:
        assert "空表.xlsx" in result["notes"][-2]
        assert result["notes"][-1] == "已合并 2 份报价清单（主文件：第一批.xlsx）"


async def test_preview_uses_format_attachment_but_keeps_primary_id(model, monkeypatch):
    from api.services.tenders import format_index, format_source, outline

    chapter = "第五章 投标文件格式"
    attachment = chapter + "，请按以下格式编制本次项目的投标文件。"
    files = [word(), word("格式附件.docx", attachment)]
    root = assets.tender_invitations_dir()

    def section(path, **kwargs):
        text = Document(path).paragraphs[0].text
        return (chapter, text) if text == attachment else ("", "")

    def prepare(path, identifier):
        assert Document(path).paragraphs[0].text == attachment
        assert path.stem != identifier
        (root / f"{identifier}.format.docx").write_bytes(path.read_bytes())
        return "已截取格式章"

    monkeypatch.setattr(format_index, "word_format_section", section)
    monkeypatch.setattr(outline, "choose_layout_mode", lambda *_: "outline")
    monkeypatch.setattr(format_source, "prepare_word_format_docx", prepare)
    result = await extract.parse_invitation(None, files)
    key = result["brief"]["invitationId"]
    assert Document(root / f"{key}.docx").paragraphs[0].text == LETTER
    preview = assets.tenders_output_dir() / f"{key}.format.docx"
    assert preview.read_bytes() == files[1].file.getvalue()
    assert f"格式章空白稿已保存，可预览：{preview.name}" in result["notes"]
