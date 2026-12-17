"""隔离 SQLite 与真实 Word 文件，验证任务登记在不同失败点的可恢复性。"""

import json
import shutil
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import test_bidgen_task_bridge
from docx import Document

from api.services.bidgen import task_bridge as bridge
from api.services.tenders.assets import (
    load_invitation_text,
    tender_invitations_dir,
    tenders_output_dir,
)
from common.errors import AppError

pytestmark = pytest.mark.asyncio
setup_bridge = test_bidgen_task_bridge.setup_bridge


def published_files():
    """记录对外可见的实际路径和内容，不使用被测模块计算期望摘要。"""
    return {
        path: path.read_bytes()
        for folder in (tenders_output_dir(), tender_invitations_dir())
        for path in folder.iterdir()
        if path.is_file()
    }


async def test_copy_interrupted_leaves_no_partial_file(setup_bridge, monkeypatch):
    db, service, task, user = setup_bridge
    original = service.output_file(task["id"], "独立样例（商务文件）.docx")
    before = original.read_bytes()

    def interrupt(src, dst, *args, **kwargs):
        if hasattr(dst, "write"):
            dst.write(b"partial")
        else:
            Path(dst).write_bytes(b"partial")
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", interrupt)
        patch.setattr(shutil, "copyfileobj", interrupt)
        with pytest.raises(OSError, match="disk full"):
            await bridge.register_result(db, service, task, user)
    assert published_files() == {}
    assert original.read_bytes() == before
    assert await bridge.find_record(db, task["id"]) is None


@pytest.mark.parametrize("failure", ["add", "commit"])
async def test_registration_failure_discards_only_new_files(setup_bridge, monkeypatch, failure):
    db, service, task, user = setup_bridge
    unrelated = tenders_output_dir() / "unrelated.docx"
    unrelated.write_bytes(b"other task")
    before = published_files()

    def fail(*args):
        raise RuntimeError("db unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(db, failure, fail)
        rollback = AsyncMock(wraps=db.rollback)
        patch.setattr(db, "rollback", rollback)
        with pytest.raises(RuntimeError, match="db unavailable"):
            await bridge.register_result(db, service, task, user)
        assert published_files() == before
        rollback.assert_awaited_once()
    assert await bridge.find_record(db, task["id"]) is None
    assert (await bridge.register_result(db, service, task, user))["recordId"] == "a" * 32


async def test_failed_update_keeps_confirmed_source_and_qa_then_retry(setup_bridge, monkeypatch):
    db, service, task, user = setup_bridge
    await bridge.register_result(db, service, task, user)
    row = await bridge.find_record(db, task["id"])
    bridge.confirm_version(row)
    await db.commit()
    previous = deepcopy(row.brief_json)
    qa = tenders_output_dir() / f"{task['id']}.qa.json"
    qa.write_text('{"result":"old"}', encoding="utf-8")
    before = published_files()
    changed = Document()
    changed.add_paragraph("第二版招标原文，交付期限为三十日。")
    changed.save(service._folder(task["id"]) / "workspace" / "招标正文.docx")
    task["result"]["contentDigest"] = "second"

    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await bridge.register_result(db, service, task, user)
    assert published_files() == before
    assert row.brief_json == previous
    bridge.require_confirmation(row)
    assert "人员方案最高10分" in load_invitation_text(previous["invitationId"])

    result = await bridge.register_result(db, service, task, user)
    assert not result["versionConfirmed"] and not qa.exists()
    assert (
        load_invitation_text(row.brief_json["invitationId"]) == "第二版招标原文，交付期限为三十日。"
    )
    assert (row.brief_json["lotNo"], row.brief_json["packageNo"]) == ("分标1", "包2")
    assert not (tenders_output_dir() / previous["bidgen"]["snapshot"]).exists()


@pytest.mark.parametrize(
    "case", ["empty", "incomplete", "old_version", "duplicate", "invalid_shape"]
)
async def test_broken_manifest_cannot_be_confirmed(setup_bridge, case):
    db, service, task, user = setup_bridge
    await bridge.register_result(db, service, task, user)
    row = await bridge.find_record(db, task["id"])
    manifest = tenders_output_dir() / bridge.source_of(row)["snapshot"]
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if case == "empty":
        data["files"] = []
    elif case == "incomplete":
        data["files"].pop()
    elif case == "old_version":
        data["task"]["result"]["contentDigest"] = "obsolete"
    elif case == "duplicate":
        for key in ("stored", "sha256"):
            data["files"][1][key] = data["files"][0][key]
    else:
        data = []
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AppError) as error:
        bridge.confirm_version(row)
    assert error.value.status_code == 422
    assert "confirmedAt" not in bridge.source_of(row)


async def test_retry_repairs_missing_file_and_invalidates_confirmation(setup_bridge):
    db, service, task, user = setup_bridge
    await bridge.register_result(db, service, task, user)
    row = await bridge.find_record(db, task["id"])
    bridge.confirm_version(row)
    await db.commit()
    original = published_files()
    same = await bridge.register_result(db, service, task, user)
    assert same["versionConfirmed"] and published_files() == original
    (tenders_output_dir() / row.tech_docx_file).unlink()
    restored = await bridge.register_result(db, service, task, user)
    assert not restored["versionConfirmed"]
    assert len(published_files()) == len(original)
    name = "独立样例（技术文件）.docx"
    assert (
        bridge.snapshot_file(row, name).read_bytes()
        == service.output_file(task["id"], name).read_bytes()
    )
    with pytest.raises(AppError, match="确认当前版本"):
        bridge.require_confirmation(row)


async def test_cleanup_error_does_not_report_committed_version_as_failed(setup_bridge, monkeypatch):
    db, service, task, user = setup_bridge
    await bridge.register_result(db, service, task, user)
    row = await bridge.find_record(db, task["id"])
    locked = tenders_output_dir() / row.docx_file
    old_technical = tenders_output_dir() / row.tech_docx_file
    qa = tenders_output_dir() / f"{task['id']}.qa.json"
    qa.write_text("{}", encoding="utf-8")
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("file busy")
        return unlink(path, *args, **kwargs)

    task["result"]["contentDigest"] = "new"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        result = await bridge.register_result(db, service, task, user)
    assert result["workflowStatus"] == "processing"
    assert locked.exists() and not old_technical.exists() and not qa.exists()
    assert bridge.source_of(row)["contentDigest"] == "new"
    bridge.verify_files(row)


async def test_missing_volume_rejected_before_copy(setup_bridge):
    db, service, task, user = setup_bridge
    task["result"]["files"] = [task["result"]["files"][0]]
    with pytest.raises(AppError, match="商务或技术文件缺失"):
        await bridge.register_result(db, service, task, user)
    assert not published_files()
    assert await bridge.find_record(db, task["id"]) is None


async def test_frozen_task_cannot_be_replaced_or_repaired(setup_bridge):
    db, service, task, user = setup_bridge
    await bridge.register_result(db, service, task, user)
    row = await bridge.find_record(db, task["id"])
    bridge.confirm_version(row)
    row.status = "approved"
    await db.commit()
    previous = deepcopy(row.brief_json)
    (tenders_output_dir() / row.tech_docx_file).unlink()
    before = published_files()
    task["result"]["contentDigest"] = "changed"
    result = await bridge.register_result(db, service, task, user)
    assert result["workflowLocked"] and result["workflowStatus"] == "approved"
    assert row.brief_json == previous and published_files() == before
    with pytest.raises(AppError, match="丢失"):
        bridge.require_confirmation(row)


async def test_fusion_uses_only_confirmed_fields_and_staged_file(
    setup_bridge, tmp_path, monkeypatch
):
    from api.services.tenders.schema import BidBrief

    db, service, task, user = setup_bridge
    stage = tmp_path / "confirmed"
    stage.mkdir()
    doc = Document()
    doc.add_paragraph("人工核对的表单正文")
    doc.save(stage / "正式表单.docx")
    task.update(mode="fusion", fusionInput={"deadline": "2026-12-27T14:30:00"})
    task["result"]["files"] = [{"key": "full", "name": "正式表单.docx"}]
    brief = BidBrief(
        projectName="确认项目", bidderName="确认企业", lotNo="标段三", packageNo="包五"
    )
    before = brief.model_dump()

    def unexpected():
        pytest.fail("融合任务不应再加载当前企业资料")

    monkeypatch.setattr(service.profiles, "load", unexpected)
    await bridge.register_result(db, service, task, user, staged=stage, confirmed_brief=brief)
    row = await bridge.find_record(db, task["id"])
    assert brief.model_dump() == before
    assert row.deadline == "2026-12-27T14:30" and row.project_name == "确认项目"
    assert [row.brief_json[k] for k in ("bidderName", "lotNo", "packageNo")] == [
        "确认企业",
        "标段三",
        "包五",
    ]
    assert row.tech_docx_file == ""
    assert (tenders_output_dir() / row.docx_file).read_bytes() == (
        stage / "正式表单.docx"
    ).read_bytes()
