from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import test_bidgen_fusion
from docx import Document
from fastapi import HTTPException, UploadFile
from test_bidgen_task_bridge import setup_bridge  # noqa: F401

from api.routers import bid_gen
from api.services.bidgen import fusion, task_bridge
from api.services.bidgen.service import BidGenService
from common.errors import AppError

trial = test_bidgen_fusion.trial


@pytest.mark.asyncio
async def test_creation_only_allows_fusion(tmp_path, monkeypatch):
    service = BidGenService(tmp_path, 7)
    monkeypatch.setattr(bid_gen, "_service", lambda _: service)
    doc = Document()
    doc.add_paragraph("设备采购项目投标邀请书")
    data = BytesIO()
    doc.save(data)

    def upload():
        return UploadFile(BytesIO(data.getvalue()), filename="包1招标文件.docx")

    with pytest.raises(AppError) as exc:
        await bid_gen.create_task(None, upload(), False)
    assert exc.value.status_code == 422
    assert not service.list_tasks(False) and not service.list_tasks(True)
    assert (await bid_gen.create_task(None, upload()))["data"]["mode"] == "fusion"
    assert (await bid_gen.create_task(None, upload(), True))["data"]["mode"] == "fusion"
    inner, outer = BytesIO(), BytesIO()
    with ZipFile(inner, "w") as archive:
        archive.writestr("投标邀请书.docx", data.getvalue())
    with ZipFile(outer, "w") as archive:
        archive.writestr("包1/资料.zip", inner.getvalue())
    nested = UploadFile(BytesIO(outer.getvalue()), filename="总包.zip")
    task = (await bid_gen.create_task(None, nested))["data"]
    assert task["mode"] == "fusion"
    assert task["tree"][0]["children"][0]["name"] == "投标邀请书.docx"
    assert not service.list_tasks(False)


def test_private_corpus_suggestions_are_optional_and_scoped(tmp_path):
    service = BidGenService(tmp_path, 7)
    title = "施工现场安全管理保障措施"
    service.corpus._save({
        "sources": [{"id": "old", "name": "旧标书.docx", "facts": {
            "project": "东区项目", "owner": "东区业主", "company": "东区施工单位",
        }}],
        "sections": [{"source": "old", "title": title, "path": [title],
                      "text": "东区施工单位根据东区业主要求为东区项目设置临边围挡并定期巡查。"}],
    })
    brief = SimpleNamespace(projectName="西区工程", tenderer="西区业主", bidderName="西区施工单位")
    target = dict(id="s1", factor=title, rule="临边围挡", anchor="现场安全")
    section = dict(mode="draft", applicability="required", bodyBlock=3, targets=[target])
    form = SimpleNamespace(
        sections=[section], layout={}, inactive=set(), responses={}, blind_title="",
    )
    batch = SimpleNamespace(forms=[form])
    suggest = fusion.corpus_suggestions
    assert suggest(BidGenService(tmp_path, 8), batch, brief) == {}
    assert suggest(service, batch, brief) == {"s1": {
        "text": "西区施工单位根据西区业主要求为西区工程设置临边围挡并定期巡查。",
        "source": "旧标书.docx", "section": title,
    }}
    assert form.responses == {}
    form.layout["blindRequired"] = True
    assert not suggest(service, batch, brief)
    form.layout.clear()
    form.inactive.add(3)
    assert not suggest(service, batch, brief)
    form.inactive.clear()
    section["applicability"] = "excluded"
    assert not suggest(service, batch, brief)
    section["applicability"] = "required"
    target["anchor"] = ""
    assert not suggest(service, batch, brief)
    target["anchor"] = "现场安全"
    form.responses["s1"] = "人工编制"
    assert not suggest(service, batch, brief)
    assert form.responses == {"s1": "人工编制"}


@pytest.mark.asyncio
async def test_explicit_adoption_is_required_for_technical_chapter(trial, tmp_path):
    _, body, user, db, service, _ = trial
    doc = Document()
    doc.add_heading("第三章、评标办法", 1)
    doc.add_paragraph("评标办法前附表")
    table = doc.add_table(rows=0, cols=4)
    title = "施工现场安全管理保障措施"
    for values in [
        ["条款号", "评分因素", "评分标准", ""],
        ["2.2.4(1)", "施工组织设计（总分20分）", "评分因素", "参考评分标准"],
        ["", "", title, "检查方案。"],
        ["", "", "工期管理", "明确关键线路。"],
        ["", "", "可行得满分，不可行不再参与详细评审。", ""],
    ]:
        for cell, value in zip(table.add_row().cells, values, strict=True):
            cell.text = value
    doc.add_heading("第八章、投标文件格式", 1)
    for text in ["目 录", "一、施工组织设计", "二、投标函"]:
        doc.add_paragraph(text)
    doc.add_heading("一、施工组织设计", 2)
    doc.add_paragraph("参考以下要点编制本工程施工组织设计：")
    doc.add_paragraph(title + "；")
    doc.add_paragraph("工期管理；")
    doc.add_heading("二、投标函", 2)
    doc.add_paragraph("投标人：________")
    path = tmp_path / "project.docx"
    doc.save(path)
    ident = service.create_task("包1招标文件.docx", path, True)["id"]
    body.responses = {"C-002": "按关键线路组织施工。"}
    before = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    text = "各班组在进场前组织现场围挡交底，检查全部作业面并逐项记录。"
    service.corpus._save({
        "sources": [{"id": "old", "name": "历史工程.docx"}],
        "sections": [{"source": "old", "title": title, "path": [title], "text": text}],
    })
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert plan["token"] == before["token"] and plan["issues"] == before["issues"]
    assert plan["corpusSuggestions"]["C-001"]["text"] == text
    preview = (await bid_gen.fusion_draft(ident, body, user, db))["data"]
    assert preview["manifest"]["corpusSuggestions"] == plan["corpusSuggestions"]
    draft = preview["draft"]
    response = await bid_gen.fusion_draft_file(
        ident, draft["version"], draft["files"][0]["name"], user, db,
    )
    assert all(text not in p.text for p in Document(response.path).paragraphs)
    body.confirmation = plan["token"]
    with pytest.raises(HTTPException) as exc:
        await bid_gen.fusion_generate(ident, body, user, db)
    assert exc.value.status_code == 422
    body.responses["C-001"] = plan["corpusSuggestions"]["C-001"]["text"]
    accepted = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert not accepted["issues"] and accepted["token"] != plan["token"]
    body.confirmation = accepted["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    assert "corpusSuggestions" not in task["fusionManifest"]
    row = await task_bridge.find_record(db, ident)
    output = Document(task_bridge.snapshot_file(row, task["result"]["files"][0]["name"]))
    assert [p.text for p in output.paragraphs].count(text) == 1
