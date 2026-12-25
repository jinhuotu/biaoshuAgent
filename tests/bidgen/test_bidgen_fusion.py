from io import BytesIO
from pathlib import Path
from shutil import copyfile
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from fastapi import HTTPException
from PIL import Image
import pytest

from api.routers import bid_gen
from api.services.bidgen import task_bridge
from api.services.bidgen.fusion import FusionInput
from test_bidgen_task_bridge import setup_bridge  # noqa: F401 - isolated sqlite fixture


SAMPLE = Path(__file__).parents[1] / "fixtures/fusion/单包原表验收.zip"


@pytest.fixture
def trial(setup_bridge, tmp_path, monkeypatch):
    db, service, _, user = setup_bridge
    monkeypatch.setattr(bid_gen, "_service", lambda u: service)
    monkeypatch.setattr(bid_gen, "user_is_admin", lambda u: True)
    profile = service.profiles.load()
    profile["company"]["name"] = "东港试验投标人"
    profile["certificates"] = [dict(id="license", name="营业执照", category="business_license", perpetual=True)]
    service.profiles.save(profile)
    image = BytesIO()
    Image.new("RGB", (160, 100), "orange").save(image, "PNG")
    service.profiles.attach_file("license", "测试色块.png", image.getvalue())
    task = service.create_task("包1.zip", Path(copyfile(SAMPLE, tmp_path / "upload.zip")), True)
    body = FusionInput(projectName="人工确认项目", packageNo="包1", signDate="2026-12-10",
                       price="12890.56", deadline="2026-12-20T09:30",
                       bindings={"包1/招标文件.docx\n此处粘贴营业执照扫描件": "license"})
    return task["id"], body, user, db, service, image.getvalue()


@pytest.mark.asyncio
async def test_confirmed_originals_and_failed_retry(trial, monkeypatch):
    ident, body, user, db, service, image = trial
    async def check():
        return (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    preflight = await check()
    assert preflight["issues"] == []
    assert len(preflight["choices"]) == 2
    body.confirmation = preflight["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    row = await task_bridge.find_record(db, ident)
    assert row.deadline == "2026-12-20T09:30"
    assert row.brief_json["bidDate"] == "2026-12-10"
    assert row.brief_json["bidPriceYuan"] == 12890.56
    assert (await bid_gen.get_task(ident, user, db))["data"]["result"] == task["result"]
    by_source = {f["label"]: task_bridge.snapshot_file(row, f["name"]) for f in task["result"]["files"]}
    assert set(by_source) == {"包1/招标文件.docx", "包1/报价表.docx"}
    path = by_source["包1/招标文件.docx"]
    original = path.read_bytes()
    doc = Document(path)
    assert [[c.text for c in r.cells] for r in doc.tables[0].rows] == [
        ["项目名称", "人工确认项目"], ["投标人名称", "东港试验投标人"], ["包号", "包1"],
        ["签署日期", "2026-12-10"], ["投标截止时间", "2026-12-20T09:30"]]
    assert doc.sections[0].header.paragraphs[0].text == "采购人专用格式 WT-27"
    assert doc.sections[0].footer.paragraphs[0].text == "原表页脚 F-17"
    assert round(doc.sections[0].left_margin.cm, 1) == 2.8
    stamp = next(p for p in doc.paragraphs if p.text == "二、签章栏（盖章）")
    assert stamp.paragraph_format.page_break_before
    blocks = list(doc.element.body)
    table_pos = blocks.index(doc.tables[0]._tbl)
    images = [(i, b) for i,b in enumerate(blocks) if list(b.iter(qn("w:drawing")))]
    assert len(images) == 1 and table_pos < images[0][0] < blocks.index(stamp._p)
    relation = next(images[0][1].iter(qn("a:blip"))).get(qn("r:embed"))
    assert doc.part.related_parts[relation].blob == image
    assert not any("合同条款" in p.text or "投标邀请书" in p.text for p in doc.paragraphs)
    quote = Document(by_source["包1/报价表.docx"])
    assert [p.text for p in quote.paragraphs] == ["报价原表 Q-19", "投标总价（元）：12890.56", "签名：________"]
    for item in task["result"]["files"]:
        response = await bid_gen.record_review_file(ident, item["name"], user, db)
        assert Path(response.path).read_bytes() == by_source[item["label"]].read_bytes()
    confirmation = bid_gen.ConfirmVersionRequest(generatedAt=task["result"]["generatedAt"],
                                                 contentDigest=task["result"]["contentDigest"])
    await bid_gen.confirm_task(ident, confirmation, user, db)
    assert task_bridge.source_of(row)["confirmedAt"]
    body.price = "230.20"
    with pytest.raises(HTTPException, match="重新核对"):
        await bid_gen.fusion_generate(ident, body, user, db)
    body.confirmation = (await check())["token"]
    async def fail():
        raise RuntimeError("database unavailable")
    monkeypatch.setattr(db, "commit", fail)
    with pytest.raises(RuntimeError, match="database unavailable"):
        await bid_gen.fusion_generate(ident, body, user, db)
    assert path.read_bytes() == original
    assert (await bid_gen.get_task(ident, user, db))["data"]["versionConfirmed"]


@pytest.mark.asyncio
async def test_blocked_sources_and_missing_fields(trial, tmp_path):
    _, body, user, db, service, _ = trial
    path = Path(copyfile(SAMPLE, tmp_path / "conflict.zip"))
    with ZipFile(path, "a") as z:
        z.writestr("包1/报价表（修订版）.docx", z.read("包1/报价表.docx"))
        z.writestr("包1/必填响应表.xlsx", b"unsupported")
    ident = service.create_task("冲突.zip", path, True)["id"]
    body.price = ""
    body.bindings.clear()
    result = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert result["status"] == "blocked"
    assert not result["canDraft"]
    with pytest.raises(HTTPException, match="多个模板版本"):
        await bid_gen.fusion_draft(ident, body, user, db)
    for problem in ["必填响应表.xlsx", "多个模板版本", "报价（元）", "营业执照扫描件"]:
        assert any(problem in msg for msg in result["issues"])
    body.versions["报价表"] = "包1/报价表（修订版）.docx"
    after = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert not any("多个模板版本" in msg for msg in after["issues"])
    with pytest.raises(HTTPException, match="必填响应表.xlsx"):
        await bid_gen.fusion_generate(ident, body, user, db)
    assert await task_bridge.find_record(db, ident) is None


@pytest.mark.asyncio
async def test_clarification_selects_effective_source(trial, tmp_path):
    _, body, user, db, service, _ = trial
    path = Path(copyfile(SAMPLE, tmp_path / "clarified.zip"))
    letter = Document()
    letter.add_paragraph("包1报价表以《报价表（修订版）.docx》为准。")
    stream = BytesIO()
    letter.save(stream)
    with ZipFile(path, "a") as z:
        z.writestr("包1/澄清.docx", stream.getvalue())
        z.writestr("包1/报价表（修订版）.docx", z.read("包1/报价表.docx"))
    ident = service.create_task("澄清.zip", path, True)["id"]
    result = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert result["issues"] == []
    choice = next(item for item in result["choices"] if item["group"] == "报价表")
    assert choice["fixed"] and choice["selected"] == "包1/报价表（修订版）.docx"
    assert "包1/澄清.docx" in choice["citedBy"]
    body.confirmation = result["token"]
    profile = service.profiles.load()
    profile["company"]["name"] = "已更换的投标人"
    service.profiles.save(profile)
    with pytest.raises(HTTPException, match="重新核对"):
        await bid_gen.fusion_generate(ident, body, user, db)


@pytest.mark.asyncio
async def test_unassigned_form_and_unverified_parameter_block(trial, tmp_path):
    _, body, user, db, service, _ = trial
    doc = Document()
    doc.add_paragraph("技术响应表")
    doc.add_paragraph("※截面积：________")
    path = tmp_path / "unassigned.docx"
    doc.save(path)
    ident = service.create_task("技术响应表.docx", path, True)["id"]
    result = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert any("技术响应表.docx" in s and "归属" in s for s in result["issues"])
    assert any("技术响应表.docx" in s and "L0/L1" in s for s in result["issues"])
    with pytest.raises(HTTPException, match="融合入口"):
        await bid_gen.generate(ident, bid_gen.GenerateRequest(), user, db)


@pytest.mark.asyncio
async def test_independent_nonprice_form_needs_no_quote(trial, tmp_path):
    _, body, user, db, service, _ = trial
    doc = Document()
    doc.add_heading("包1投标登记表", 1)
    doc.add_paragraph("投标人名称：________")
    doc.add_paragraph("签章：________")
    path = tmp_path / "registration.docx"
    doc.save(path)
    ident = service.create_task("包1投标登记表单.docx", path, True)["id"]
    body.price = ""
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert plan["issues"] == []
    body.confirmation = plan["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    row = await task_bridge.find_record(db, ident)
    output = Document(task_bridge.snapshot_file(row, task["result"]["files"][0]["name"]))
    assert [p.text for p in output.paragraphs] == [
        "包1投标登记表", "投标人名称：东港试验投标人", "签章：________"]


@pytest.mark.asyncio
async def test_missing_original_preserves_previous_parse_and_blocks(trial):
    ident, body, user, db, service, _ = trial
    state = service._load(ident)
    state["parserVersion"] = 10
    service._save(state)
    path = next((service._folder(ident) / "workspace").rglob("*.docx"))
    path.rename(path.with_suffix(".missing"))
    task = (await bid_gen.get_task(ident, user, db))["data"]
    assert "缺失" in task["tender"]["warnings"][-1]
    assert service._load(ident)["parserVersion"] == 10
    assert service._load(ident)["tender"] == state["tender"]
    with pytest.raises(HTTPException) as err:
        await bid_gen.fusion_preflight(ident, body, user, db)
    assert err.value.status_code == 422


@pytest.mark.asyncio
async def test_engineering_refresh_and_anchored_responses(trial, tmp_path):
    _, body, user, db, service, _ = trial
    doc = Document()
    doc.add_heading("第三章、评标办法", 1)
    doc.add_paragraph("评标办法前附表")
    table = doc.add_table(rows=0, cols=4)
    for values in [
        ["条款号", "评分因素", "评分标准", ""],
        ["2.2.4(1)", "施工组织设计（总分20分）", "评分因素", "参考评分标准"],
        ["", "", "现场安全", "检查方案。"],
        ["", "", "工期管理", "明确关键线路。"],
        ["", "", "可行得满分，不可行不再参与详细评审。", ""],
    ]:
        for cell, value in zip(table.add_row().cells, values):
            cell.text = value
    doc.add_heading("第八章、投标文件格式", 1)
    doc.add_paragraph("目 录")
    doc.add_paragraph("一、施工组织设计")
    doc.add_paragraph("二、投标函")
    doc.add_heading("一、施工组织设计", 2)
    doc.add_paragraph("参考以下要点编制本工程施工组织设计：")
    doc.add_paragraph("现场安全；")
    doc.add_paragraph("工期管理；")
    doc.add_heading("二、投标函", 2)
    doc.add_paragraph("投标人：________")
    path = tmp_path / "engineering.docx"
    doc.save(path)
    ident = service.create_task("包1招标文件.docx", path, True)["id"]
    state = service._load(ident)
    state["parserVersion"] = 10
    state["tender"].update(criteria=[], format_items=[])
    service._save(state)
    task = (await bid_gen.get_task(ident, user, db))["data"]
    assert task["tender"]["scoreGroups"][0]["total"] == 20
    assert task["tender"]["formatItems"][0]["details"]["mode"] == "draft"
    assert [c["factor"] for c in task["tender"]["criteria"]] == ["现场安全", "工期管理"]
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert any("现场安全" in issue for issue in plan["issues"])
    body.responses = {"C-002": "在进场前核对关键线路。", "C-001": "临边作业前检查围挡。"}
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert not plan["issues"]
    body.confirmation = plan["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    row = await task_bridge.find_record(db, ident)
    output = Document(task_bridge.snapshot_file(row, task["result"]["files"][0]["name"]))
    assert [p.text for p in output.paragraphs][-6:] == [
        "现场安全；", "临边作业前检查围挡。", "工期管理；", "在进场前核对关键线路。",
        "二、投标函", "投标人：东港试验投标人"]
    assert sum("临边作业" in p.text for p in output.paragraphs) == 1



@pytest.mark.asyncio
async def test_blind_technical_first_registers_with_commercial_and_rejects_names(trial, tmp_path):
    _, body, user, db, service, _ = trial
    doc = Document()
    doc.add_paragraph("投标人须知")
    doc.add_paragraph("技术标采用暗标评审。")
    doc.add_heading("第五章 技术标格式", 1)
    doc.add_paragraph("项目名称：________")
    doc.add_heading("第六章 商务标格式", 1)
    doc.add_paragraph("投标人：________")
    path = tmp_path / "two.docx"
    doc.save(path)
    ident = service.create_task("包1招标文件.docx", path, True)["id"]
    async def check():
        return (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert any("人工核对" in x for x in (await check())["issues"])
    body.blindReviewed = True
    plan = await check()
    assert not plan["issues"]
    body.confirmation = plan["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    row = await task_bridge.find_record(db, ident)
    business, technical = task["result"]["files"]
    assert [business["key"], technical["key"]] == ["full", "technical"]
    assert row.docx_file == task_bridge.snapshot_file(row, business["name"]).name
    assert row.tech_docx_file == task_bridge.snapshot_file(row, technical["name"]).name
    assert Document(task_bridge.snapshot_file(row, technical["name"])).paragraphs[-1].text == "项目名称：人工确认项目"
    before = task_bridge.snapshot_file(row, technical["name"]).read_bytes()
    body.projectName = "东港试验投标人"
    body.confirmation = (await check())["token"]
    with pytest.raises(HTTPException, match="身份信息"):
        await bid_gen.fusion_generate(ident, body, user, db)
    assert task_bridge.snapshot_file(row, technical["name"]).read_bytes() == before


@pytest.mark.asyncio
async def test_private_preview_does_not_replace_official_version(trial):
    ident, body, user, db, service, image = trial
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    body.confirmation = plan["token"]
    task = (await bid_gen.fusion_generate(ident, body, user, db))["data"]
    row = await task_bridge.find_record(db, ident)
    old = task_bridge.snapshot_file(row, task["result"]["files"][0]["name"])
    before = old.read_bytes()
    body.price = body.signDate = body.deadline = ""
    body.bindings.clear()
    body.projectName = "待核对项目"
    result = (await bid_gen.fusion_draft(ident, body, user, db))["data"]
    plan, draft = result["manifest"], result["draft"]
    assert plan["status"] == "blocked" and plan["canDraft"] and not plan["token"]
    assert any(c["target"] == "price" and c["severity"] == "required" for c in plan["checks"])
    assert plan["anchors"][0]["suggested"] == "license"
    restored = (await bid_gen.get_task(ident, user, db))["data"]
    assert restored["result"] == task["result"] and restored["internalDraft"] == draft
    assert draft["unresolved"] >= 3
    for f in draft["files"]:
        response = await bid_gen.fusion_draft_file(ident, draft["version"], f["name"], user, db)
        out = Document(response.path)
        header = out.sections[0].header
        assert header._element.xpath(".//w:txbxContent//w:t/text()") == [
            "内部预览草稿 · 未经确认 · 禁止投标"
        ]
        assert "禁止投标" not in out.paragraphs[0].text
        if "报价表" in f["label"]:
            assert out.paragraphs[0].text == "报价原表 Q-19"
            assert out.paragraphs[1].text == "投标总价（元）：________"
        else:
            assert header.paragraphs[0].text == "采购人专用格式 WT-27"
            assert out.sections[0].footer.paragraphs[0].text == "原表页脚 F-17"
            assert out.tables[0].cell(0, 1).text == "待核对项目"
            assert not list(out.element.body.iter(qn("a:blip")))
        with pytest.raises(HTTPException):
            await bid_gen.fusion_draft_file(ident, "0"*32, f["name"], user, db)
    with pytest.raises(HTTPException, match="报价"):
        await bid_gen.fusion_generate(ident, body, user, db)
    assert old.read_bytes() == before


@pytest.mark.asyncio
async def test_drawing_slots_are_separate_from_generic_certificates(trial, tmp_path):
    from fastapi import UploadFile
    _, body, user, db, service, image = trial
    doc = Document()
    doc.add_heading("第五章 投标文件格式", 1)
    doc.add_paragraph("投标人：________")
    doc.add_paragraph("投标人应递交施工进度表和网络计划图。")
    doc.add_paragraph("投标人应递交一份施工总平面图。")
    path = tmp_path / "drawing.docx"
    doc.save(path)
    ident = service.create_task("包1招标文件.docx", path, True)["id"]
    plan = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert [a["drawing"] for a in plan["anchors"]] == ["网络计划图", "施工总平面图"]
    assert plan["canDraft"] and len(plan["issues"]) == 2
    upload = UploadFile(filename="计划.png", file=BytesIO(image))
    data = (await bid_gen.fusion_drawing(ident, "网络计划图", user, db, upload))["data"]
    a, b = plan["anchors"]
    body.bindings = {a["key"]: data["id"], b["key"]: data["id"]}
    check = (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    assert len(check["issues"]) == 1 and "施工总平面图" in check["issues"][0]
    preview = (await bid_gen.fusion_draft(ident, body, user, db))["data"]["draft"]
    response = await bid_gen.fusion_draft_file(ident, preview["version"], preview["files"][0]["name"], user, db)
    assert len(Document(response.path).inline_shapes) == 1
    assert await task_bridge.find_record(db, ident) is None
    with pytest.raises(HTTPException):
        await bid_gen.fusion_drawing(ident, "网络计划图", user, db, UploadFile(file=BytesIO(b"invalid")))


@pytest.mark.asyncio
async def test_same_instruction_keeps_distinct_drawing_slots_and_official_anchors(trial, tmp_path):
    from fastapi import UploadFile
    _, body, user, db, service, image = trial
    doc = Document()
    doc.add_heading("第六章 投标文件格式", 1)
    doc.add_paragraph("投标人：________")
    doc.add_paragraph("投标人应递交网络计划图及施工总平面图。")
    doc.add_paragraph("签字盖章处")
    path = tmp_path / "slots.docx"
    doc.save(path)
    ident = service.create_task("包1招标文件.docx", path, True)["id"]
    async def check():
        return (await bid_gen.fusion_preflight(ident, body, user, db))["data"]
    plan = await check()
    assert [a["drawing"] for a in plan["anchors"]] == ["网络计划图", "施工总平面图"]
    second = BytesIO()
    Image.new("RGB", (160, 100), "blue").save(second, "PNG")
    for anchor, data in zip(plan["anchors"], [image, second.getvalue()]):
        upload = UploadFile(filename="图.png", file=BytesIO(data))
        bound = await bid_gen.fusion_drawing(ident, anchor["drawing"], user, db, upload)
        body.bindings[anchor["key"]] = bound["data"]["id"]
    ready = await check()
    assert not ready["issues"]
    body.confirmation = ready["token"]
    result = (await bid_gen.fusion_generate(ident, body, user, db))["data"]["result"]
    row = await task_bridge.find_record(db, ident)
    output = Document(task_bridge.snapshot_file(row, result["files"][0]["name"]))
    assert "禁止投标" not in output.paragraphs[0].text
    assert all(
        "禁止投标" not in part.blob.decode("utf8")
        for part in output.part.package.parts if str(part.partname).startswith("/word/header")
    )
    start = next(i for i, p in enumerate(output.paragraphs) if "递交网络计划图" in p.text)
    end = next(i for i, p in enumerate(output.paragraphs) if "签字盖章处" in p.text)
    photos = [output.part.related_parts[el.get(qn("r:embed"))].blob
              for p in output.paragraphs[start + 1:end] for el in p._p.iter(qn("a:blip"))]
    assert photos == [image, second.getvalue()]
