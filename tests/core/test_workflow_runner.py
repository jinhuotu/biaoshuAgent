"""工作流回归。用独立数据库会话核对客户端收到的事件和实际提交的状态。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Integer, MetaData, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sse_starlette.sse import AppStatus

from api.routers import workflows
from api.services.ai import chat_stream, memory, sessions
from api.services.layouts import session_store
from api.services.workflows import nodes, runner
from common.redis_tools import SessionLock
from db.models.workflow import Workflow, WorkflowRun, WorkflowRunStep, WorkflowVersion


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    metadata = MetaData()
    for model in (Workflow, WorkflowVersion, WorkflowRun, WorkflowRunStep):
        # 只在测试库里把 BIGINT 主键映射成 SQLite 可自增的 INTEGER。
        model.__table__.to_metadata(metadata).c.id.type = Integer()
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False, autoflush=False)() as session:
            session.add(Workflow(id=1, public_id="wf", name="测试工作流"))
            await session.commit()
            yield session
    finally:
        await engine.dispose()


async def publish(db, *, middle=None, edges=None):
    graph = {
        "nodes": [{"id": "s", "type": "start"}, *(middle or []), {"id": "e", "type": "end"}],
        "edges": [
            {"source": src, "target": dst, "sourceHandle": handle}
            for src, dst, handle in (edges if edges is not None else [("s", "e", None)])
        ],
    }
    db.add(
        WorkflowVersion(
            workflow_id=1, public_id="v", version=1, status="published", graph_json=graph
        )
    )
    await db.commit()


async def records(db):
    async with async_sessionmaker(db.bind)() as reader:
        return list(await reader.scalars(select(WorkflowRun).order_by(WorkflowRun.id)))


def events(db, input_data="原问题", **kwargs):
    return runner.run_workflow(db, workflow_public_id="wf", input_data=input_data, **kwargs)


async def collect(stream):
    return [(item["event"], json.loads(item["data"])) async for item in stream]


@pytest.mark.parametrize(("when", "target"), [("alwaysTrue", "yes"), ("alwaysFalse", "e")])
async def test_dynamic_path_and_committed_result(db, when, target):
    await publish(
        db,
        middle=[
            {"id": "c", "type": "condition", "data": {"when": when}},
            {"id": "yes", "type": "end"},
        ],
        edges=[("s", "c", None), ("s", "e", None), ("c", "yes", "TRUE"), ("c", "e", "0")],
    )
    result = await collect(
        events(db, {"text": "问题", "contextText": "资料", "instruction": "简答"})
    )
    assert [kind for kind, _ in result] == ["step_start", "step_end"] * 3 + ["done"]
    (run,) = await records(db)
    assert run.status == "done" and run.finished_at
    assert [s.node_id for s in sorted(run.steps, key=lambda row: row.id)] == ["s", "c", target]
    assert all(s.status == "done" and s.finished_at for s in run.steps)
    assert result[3][1]["detail"]["matched"] is (target == "yes")
    assert run.output_json["vars"] == {"instruction": "简答"}
    assert run.output_json["context"] == "资料"
    assert result[-1][1] == {
        "ok": True,
        "runId": run.public_id,
        "status": "done",
        "output": "问题",
        "outputImages": [],
        "layoutFiles": [],
    }


@pytest.mark.parametrize(
    ("target", "reason"), [("s", "cycle"), (None, "missing no branch"), ("e", "exceeded 2 steps")]
)
async def test_route_failure_keeps_completed_steps(db, monkeypatch, target, reason):
    edges = [("s", "c", None)]
    if target:
        edges.append(("c", target, "no"))
    if target == "e":
        monkeypatch.setattr(runner, "MAX_STEPS", 2)
    await publish(db, middle=[{"id": "c", "type": "condition"}], edges=edges)
    result = await collect(events(db))
    (run,) = await records(db)
    assert [kind for kind, _ in result] == ["step_start", "step_end"] * 2 + ["error"]
    assert reason in result[-1][1]["msg"] and reason in run.error_msg
    assert run.status == "failed" and len(run.steps) == 2
    assert all(s.status == "done" for s in run.steps)


async def test_invalid_input_finishes_pending_run(db):
    await publish(db)
    result = await collect(events(db, {"images": [{"data": "!"}]}))
    (run,) = await records(db)
    assert run.status == "failed" and run.finished_at and not run.steps
    assert result == [("error", {"runId": run.public_id, "msg": run.error_msg})]


async def publish_agent(db):
    await publish(
        db,
        middle=[{"id": "a", "type": "agent", "data": {"mcpToolIds": ["tool"]}}],
        edges=[("s", "a", None), ("a", "e", None)],
    )


async def test_agent_error_is_terminal_and_retry_uses_new_run(db, monkeypatch):
    await publish_agent(db)
    calls = []

    async def model(*args, **kwargs):
        calls.append("model")
        yield {"event": "delta", "data": '{"text":"片段"}'}
        if len(calls) == 1:
            yield {"event": "error", "data": '{"msg":"模型失败","code":502}'}
            pytest.fail("错误事件后仍继续调用模型")
        yield {"event": "tool", "data": '{"phase":"result","isError":true,"content":"失败"}'}
        yield {"event": "__final__", "data": '{"content":"已处理"}'}

    monkeypatch.setattr(nodes, "build_llm_client", AsyncMock())
    monkeypatch.setattr(nodes, "run_chat_with_mcp", model)
    first = await collect(events(db))
    assert [kind for kind, _ in first] == [
        "step_start",
        "step_end",
        "step_start",
        "delta",
        "step_end",
        "error",
    ]
    assert first[-2][1]["status"] == "failed"
    assert calls == ["model"]
    second = await collect(events(db))
    failed, done = await records(db)
    assert first[-1][1] == {
        "runId": failed.public_id,
        "nodeId": "a",
        "msg": "模型失败",
        "code": 502,
    }
    assert failed.status == "failed" and failed.output_json["output"] is None
    assert {s.node_id: s.status for s in failed.steps} == {"s": "done", "a": "failed"}
    assert done.public_id != failed.public_id and done.status == "done"
    assert done.output_json["lastToolResult"]["isError"] is True
    assert second[-1][1]["output"] == "已处理" and calls == ["model", "model"]


async def test_incomplete_agent_does_not_publish_partial_state(db, monkeypatch):
    await publish_agent(db)

    async def truncated(db, *, state, data):
        state["vars"]["partial"] = True
        yield {"kind": "sse", "event": "delta", "payload": {"text": "半句"}}

    monkeypatch.setattr(nodes, "iter_agent_node", truncated)
    result = await collect(events(db))
    (run,) = await records(db)
    assert result[-1][0] == "error"
    assert run.status == "failed" and run.output_json["vars"] == {}


@pytest.mark.parametrize("cancel", [False, True])
async def test_disconnect_closes_agent_and_unfinished_step(db, monkeypatch, cancel):
    await publish_agent(db)
    closed = asyncio.Event()
    waiting = asyncio.Event()

    async def blocked(*args, **kwargs):
        try:
            yield {"event": "delta", "data": '{"text":"片段"}'}
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(nodes, "build_llm_client", AsyncMock())
    monkeypatch.setattr(nodes, "run_chat_with_mcp", blocked)
    stream = events(db)
    for expected in ("step_start", "step_end", "step_start", "delta"):
        assert (await anext(stream))["event"] == expected
    if cancel:
        task = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await stream.aclose()
    assert closed.is_set()
    (run,) = await records(db)
    assert run.status == "failed" and run.finished_at
    assert {s.node_id: s.status for s in run.steps} == {"s": "done", "a": "failed"}


@pytest.mark.parametrize("stage", ["step", "run"])
async def test_commit_failure_rolls_back_before_failure_write(db, monkeypatch, stage):
    await publish(db)
    original = db.commit
    failed = False

    async def commit():
        nonlocal failed
        model = WorkflowRunStep if stage == "step" else WorkflowRun
        if not failed and any(isinstance(obj, model) and obj.status == "done" for obj in db.dirty):
            failed = True
            await db.flush()
            raise RuntimeError("提交失败")
        await original()

    monkeypatch.setattr(db, "commit", commit)
    rollback = AsyncMock(wraps=db.rollback)
    monkeypatch.setattr(db, "rollback", rollback)
    result = await collect(events(db))
    assert failed and rollback.await_count > 0
    (run,) = await records(db)
    assert run.status == "failed" and run.error_msg == "提交失败"
    assert result[-1][0] == "error" and all(kind != "done" for kind, _ in result)
    if stage == "step":
        assert result[-2][1]["status"] == "failed"
        assert [(s.node_id, s.status) for s in run.steps] == [("s", "failed")]
    else:
        assert len(run.steps) == 2 and all(s.status == "done" for s in run.steps)


@pytest.mark.parametrize("send_error", [False, True])
async def test_route_uses_published_version_and_closes_on_send_disconnect(
    db, monkeypatch, send_error
):
    monkeypatch.setattr(AppStatus, "should_exit_event", None)
    sent = asyncio.Event()

    async def receive():
        await sent.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            assert b"step_start" in message["body"]
            if send_error:
                raise OSError("连接已中断")
            sent.set()
            await asyncio.Event().wait()

    await publish(db)
    response = await workflows.workflows_run(
        "wf", workflows.RunWorkflowRequest(trigger="chat", useDraft=True), db, SimpleNamespace(id=7)
    )
    sending = asyncio.wait_for(response({"type": "http"}, receive, send), timeout=3)
    if send_error:
        with pytest.raises(ExceptionGroup) as error:
            await sending
        assert error.value.subgroup(OSError) is not None
    else:
        await sending
    (run,) = await records(db)
    assert run.trigger == "chat" and run.status == "failed" and run.steps[0].status == "failed"


async def test_agent_stream_without_final_does_not_become_output(db, monkeypatch):
    await publish_agent(db)

    async def incomplete(*args, **kwargs):
        yield {"event": "delta", "data": '{"text":"半句话"}'}

    monkeypatch.setattr(nodes, "build_llm_client", AsyncMock())
    monkeypatch.setattr(nodes, "run_chat_with_mcp", incomplete)
    result = await collect(events(db))
    (run,) = await records(db)
    assert run.status == "failed" and run.output_json["output"] is None
    assert result[-1][0] == "error" and "完整结果" in result[-1][1]["msg"]


@pytest.fixture
def chat(monkeypatch):
    session = SimpleNamespace(public_id="chat-1")
    lookup = AsyncMock(return_value=session)
    save = AsyncMock()
    acquire = AsyncMock(return_value=True)
    release = AsyncMock()
    monkeypatch.setattr(SessionLock, "acquire", acquire)
    monkeypatch.setattr(SessionLock, "release", release)
    monkeypatch.setattr(sessions, "get_session_for_user", lookup)
    monkeypatch.setattr(sessions, "maybe_auto_title", AsyncMock(return_value="标题"))
    monkeypatch.setattr(session_store, "load_prior_layout", AsyncMock(return_value=None))
    monkeypatch.setattr(memory, "load_hot_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(memory, "ensure_hot_context", AsyncMock())
    monkeypatch.setattr(memory, "append_hot_and_enqueue", save)
    monkeypatch.setattr(memory, "bump_session_meta", AsyncMock())
    monkeypatch.setattr(memory, "maybe_roll_trim", AsyncMock())
    return SimpleNamespace(lookup=lookup, save=save, acquire=acquire, release=release)


async def test_lock_conflict_has_no_run_or_messages(db, chat):
    await publish(db)
    chat.acquire.return_value = False
    result = await collect(events(db, session_id="chat-1", created_by=7))
    assert len(result) == 1 and result[0][0] == "error"
    assert "正在生成" in result[0][1]["msg"]
    assert await records(db) == []
    chat.save.assert_not_awaited()
    chat.release.assert_not_awaited()


@pytest.mark.parametrize("interrupt", [False, True])
async def test_chat_session_writes_only_complete_replies(db, chat, interrupt):
    await publish(db)
    stream = events(db, session_id="chat-1", created_by=7, use_draft=True)
    assert (await anext(stream))["event"] == "step_start"
    if interrupt:
        await stream.aclose()
    else:
        result = await collect(stream)
        assert result[-1][0] == "done" and result[-1][1]["sessionId"] == "chat-1"
        assert result[-1][1]["title"] == "标题"
    (run,) = await records(db)
    assert run.trigger == "chat" and run.created_by == 7
    assert run.status == ("failed" if interrupt else "done")
    chat.lookup.assert_awaited_once_with(db, public_id="chat-1", user_id=7, with_messages=False)
    chat.release.assert_awaited_once()
    roles = [call.kwargs["message"]["role"] for call in chat.save.await_args_list]
    assert roles == (["user"] if interrupt else ["user", "assistant"])


async def test_lock_loss_while_sending_prevents_next_node_action(db, chat, monkeypatch):
    await publish(db)
    lost = asyncio.Event()
    renewed = asyncio.Event()

    async def lose_lease(lock, session_id):
        await lost.wait()
        renewed.set()

    monkeypatch.setattr(chat_stream, "_renew", lose_lease)
    execute = AsyncMock()
    monkeypatch.setattr(nodes, "execute_node", execute)
    stream = events(db, session_id="chat-1", created_by=7)
    assert (await anext(stream))["event"] == "step_start"
    lost.set()
    await asyncio.wait_for(renewed.wait(), timeout=2)
    result = await collect(stream)
    assert [kind for kind, _ in result] == ["step_end", "error"]
    assert "锁已失效" in result[-1][1]["msg"]
    execute.assert_not_awaited()
    chat.release.assert_awaited_once()
    (run,) = await records(db)
    assert run.status == "failed" and run.steps[0].status == "failed"


async def test_close_after_done_preserves_completion(db):
    await publish(db)
    stream = events(db)
    for kind in ["step_start", "step_end", "step_start", "step_end", "done"]:
        assert (await anext(stream))["event"] == kind
    await stream.aclose()
    (run,) = await records(db)
    assert run.status == "done" and run.error_msg is None


async def test_failure_write_error_does_not_report_uncommitted_status(db, monkeypatch):
    await publish(db)
    stream = events(db)
    assert (await anext(stream))["event"] == "step_start"
    monkeypatch.setattr(nodes, "execute_node", AsyncMock(side_effect=RuntimeError("节点执行失败")))
    monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("数据库连接失败")))
    result = await collect(stream)
    assert [kind for kind, _ in result] == ["error"]
    assert "记录保存失败" in result[0][1]["msg"]
    assert not db.in_transaction()
