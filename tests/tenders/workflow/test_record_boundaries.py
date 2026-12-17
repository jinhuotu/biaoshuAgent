"""投标记录边界。用独立的状态表、查询顺序和依赖约束检查两个入口。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from scripts.maintenance.backend_dependencies import cycles, scan, upward_imports
from sqlalchemy.dialects import mysql

from api.services.bidgen import task_bridge, task_version
from api.services.tenders import record_access, record_policy, records
from common.errors import AppError
from db.models.tender import TenderRecord


def test_backend_dependency_scanner_handles_nested_imports(tmp_path):
    folder = tmp_path / "apps/api/services/sample"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text("", encoding="utf-8")
    (folder / "a.py").write_text("def run():\n    from . import b as local\n", encoding="utf-8")
    (folder / "b.py").write_text("from api.services.sample.a import run", encoding="utf-8")
    (folder / "c.py").write_text("import api.services.sample.a as a", encoding="utf-8")
    (folder / "test_extra.py").write_text("invalid python", encoding="utf-8")
    graph = scan(tmp_path)
    assert graph["api.services.sample.c"] == {"api.services.sample.a"}
    assert cycles(graph) == [["api.services.sample.a", "api.services.sample.b"]]


def test_record_services_do_not_depend_on_each_other_or_http():
    graph = scan()
    entrypoints = {"api.services.bidgen.task_bridge", "api.services.tenders.records"}
    shared = {
        "api.services.tenders.record_policy",
        "api.services.tenders.record_access",
        "api.services.bidgen.task_version",
        "api.services.bidgen.task_snapshot",
    }
    scope = shared | entrypoints
    assert scope <= graph.keys()
    assert not [group for group in cycles(graph) if scope.intersection(group)]
    assert not [edge for edge in upward_imports(graph) if edge[0] in scope]
    # 即使没有形成环，也不允许共用规则、登记和审批再穿过另一个业务入口。
    for name in scope | {"api.services.tenders.bid_marks", "api.services.tenders.history_preview"}:
        assert not graph[name] & entrypoints, name
    assert not any(dep.startswith("api.") for dep in graph["api.services.tenders.record_policy"])


@pytest.mark.parametrize(
    ("status", "locked", "editable"),
    [
        ("processing", False, True),
        ("draft", False, False),
        ("pending", True, False),
        ("approved", True, False),
        ("submitted", True, False),
        ("won", True, False),
        ("lost", True, False),
    ],
)
def test_workflow_state_is_shared_but_editing_requires_processing(status, locked, editable):
    row = TenderRecord(public_id="project", status=status, brief_json={"bidgen": {"taskId": "t"}})
    assert records.workflow_locked(status) is locked
    assert task_bridge.with_workflow({"id": "t"}, row) == {
        "id": "t",
        "recordId": "project",
        "workflowStatus": status,
        "workflowLocked": locked,
        "versionConfirmed": False,
    }
    if editable:
        task_bridge.assert_editable(row)
    else:
        with pytest.raises(AppError) as error:
            task_bridge.assert_editable(row)
        assert error.value.status_code == 422


def test_owner_and_admin_access_do_not_depend_on_task_source():
    row = TenderRecord(user_id=31, brief_json=None)
    record_policy.assert_owner_or_admin(row, SimpleNamespace(id=31), admin=False)
    record_policy.assert_owner_or_admin(row, SimpleNamespace(id=42), admin=True)
    with pytest.raises(AppError) as error:
        record_policy.assert_owner_or_admin(row, SimpleNamespace(id=42), admin=False)
    assert error.value.status_code == 403


def test_rejection_preserves_evidence_and_original_json():
    source = {"taskId": "t1", "confirmedAt": "2026-01-01", "reviewItems": [{"name": "※电阻"}]}
    original = {"lotNo": "L3", "bidgen": source}
    row = TenderRecord(brief_json=original)
    task_version.revoke_confirmation(row)
    assert row.brief_json == {
        "lotNo": "L3",
        "bidgen": {"taskId": "t1", "reviewItems": [{"name": "※电阻"}]},
    }
    assert original["bidgen"]["confirmedAt"] == "2026-01-01"
    with pytest.raises(AppError, match="确认当前版本"):
        task_version.validate_for_approval(row, final=True)


@pytest.mark.parametrize("brief", [None, {}, {"bidgen": "old"}])
async def test_ordinary_record_reads_once_and_skips_snapshot(brief, monkeypatch):
    row = TenderRecord(brief_json=brief)
    lookup = AsyncMock(return_value=row)
    monkeypatch.setattr(record_access, "find_record", lookup)
    db = object()
    assert await record_access.get_record_row(db, " t1 ") is row
    lookup.assert_awaited_once_with(db, "t1")
    task_version.validate_for_approval(row, final=True)
    task_version.revoke_confirmation(row)
    assert row.brief_json is brief


@pytest.mark.parametrize("removed", [False, True])
async def test_registered_record_uses_fresh_locked_result(removed, monkeypatch):
    stale = TenderRecord(brief_json={"bidgen": {"taskId": "t1"}})
    fresh = None if removed else TenderRecord(status="pending")
    lookup = AsyncMock(side_effect=[stale, fresh])
    monkeypatch.setattr(record_access, "find_record", lookup)
    db = object()
    if removed:
        with pytest.raises(AppError) as error:
            await record_access.get_record_row(db, "t1")
        assert error.value.status_code == 404
    else:
        assert await record_access.get_record_row(db, "t1") is fresh
    assert lookup.await_args_list == [call(db, "t1"), call(db, "t1", lock=True)]


async def test_lock_query_refreshes_cached_row_without_committing():
    db = AsyncMock()
    db.execute.return_value = Mock()
    await record_access.find_record(db, "t2", lock=True)
    statement = db.execute.await_args.args[0]
    assert "FOR UPDATE" in str(statement.compile(dialect=mysql.dialect()))
    assert statement.get_execution_options()["populate_existing"] is True
    db.commit.assert_not_awaited()
    db.rollback.assert_not_awaited()
