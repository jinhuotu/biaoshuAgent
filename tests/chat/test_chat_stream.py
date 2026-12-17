"""独立验证聊天 SSE 事件、归档边界与断线清理。所有外部服务均由测试替身提供。"""

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.routers import ai
from api.services.ai import chat_images
from api.services.ai.knowledge_routing import SEARCH_FAILED, KnowledgeRoute
from common.errors import AppError, ErrorCode

pytestmark = pytest.mark.asyncio


def event(name, **data):
    return {"event": name, "data": json.dumps(data, ensure_ascii=False)}


@pytest.fixture
def chat(monkeypatch, tmp_path):
    state = SimpleNamespace(
        db=object(),
        user=SimpleNamespace(id=7),
        session=SimpleNamespace(public_id="s1"),
        request=SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
        saved=[],
        calls=[],
        locks=[],
        closed=False,
        failure=None,
        output=[event("delta", text="回答"), event("__final__", content="完整回答")],
    )

    @asynccontextmanager
    async def lock(sid, *, wait_seconds):
        assert sid == "s1" and wait_seconds == 1
        state.locks.append("enter")
        try:
            yield SimpleNamespace(ttl=300, renew=AsyncMock(return_value=True))
        finally:
            await asyncio.sleep(0)
            state.locks.append("exit")

    async def stream(db, **kwargs):
        state.calls.append(kwargs)
        try:
            for item in state.output:
                yield item
            if state.failure:
                raise state.failure
        finally:
            state.closed = True

    async def save(*, session, message):
        assert session is state.session
        state.saved.append(message)

    async def open_chat(**options):
        body = ai.ChatRequest(**{"sessionId": "s1", "content": "现在的问题", **options})
        return await ai.ai_chat(body, state.request, state.db, state.user)

    async def collect(**options):
        response = await open_chat(**options)
        return [(ev["event"], json.loads(ev["data"])) async for ev in response.body_iterator]

    state.open = open_chat
    state.collect = collect
    monkeypatch.setattr(chat_images, "_storage_root", lambda: tmp_path)
    monkeypatch.setattr(ai, "session_lock", lock)
    monkeypatch.setattr(ai, "force_release_session_lock", AsyncMock())
    monkeypatch.setattr(ai, "check_sliding_rate_limit", AsyncMock())
    monkeypatch.setattr(
        ai.kb_access, "require_usable_ids", AsyncMock(side_effect=lambda db, u, ids: ids)
    )
    monkeypatch.setattr(
        ai.sessions_svc, "get_session_for_user", AsyncMock(return_value=state.session)
    )
    monkeypatch.setattr(ai.sessions_svc, "maybe_auto_title", AsyncMock(return_value="新标题"))
    for name in ("ensure_hot_context", "maybe_roll_trim", "bump_session_meta"):
        monkeypatch.setattr(ai.memory_svc, name, AsyncMock())
    monkeypatch.setattr(ai.memory_svc, "append_hot_and_enqueue", AsyncMock(side_effect=save))
    history = [{"role": "assistant", "content": "历史回答，不可用作公司事实"}]
    ai.memory_svc.ensure_hot_context.return_value = history
    monkeypatch.setattr(
        ai.memory_svc, "load_hot_messages", AsyncMock(side_effect=lambda *_: history + state.saved)
    )
    monkeypatch.setattr(
        ai, "build_llm_client", AsyncMock(return_value=SimpleNamespace(fixed_model="m"))
    )
    monkeypatch.setattr(ai, "run_chat_with_mcp", stream)
    monkeypatch.setattr(
        ai, "resolve_knowledge_route", AsyncMock(return_value=KnowledgeRoute("东区制度", ("a",)))
    )
    monkeypatch.setattr(ai, "search_chunks", AsyncMock(return_value=[]))
    monkeypatch.setattr(ai, "load_tender_original_blobs", AsyncMock(return_value=[]))
    return state


async def test_manual_chat_stream_and_archive(chat):
    chat.output.insert(0, event("tool", phase="result", error="工具暂不可用"))
    result = await chat.collect(knowledgeMode="manual", knowledgeBaseIds=[" a "], modelId="chosen")
    assert result == [
        (
            "refs",
            {
                "mode": "fast",
                "chunks": [],
                "useKnowledge": True,
                "knowledgeNotice": False,
                "knowledgeBaseIds": ["a"],
                "hasImages": False,
            },
        ),
        ("tool", {"phase": "result", "error": "工具暂不可用"}),
        ("delta", {"text": "回答"}),
        ("done", {"ok": True, "sessionId": "s1", "title": "新标题"}),
    ]
    assert [(m["role"], m["content"]) for m in chat.saved] == [
        ("user", "现在的问题"),
        ("assistant", "完整回答"),
    ]
    assert chat.saved[-1]["refs"] == [{"_miss": True, "kb_ids": ["a"]}]
    assert chat.saved[-1]["modelName"] == "m"
    assert chat.locks == ["enter", "exit"] and chat.closed
    assert ai.memory_svc.bump_session_meta.await_count == 2
    ai.build_llm_client.assert_awaited_once_with(chat.db, "fast", model_id="chosen")


async def test_automatic_context_uses_only_this_turn_evidence(chat):
    hit = {"kb_id": "a", "name": "制度", "score": 0.99, "content": "批准后生效"}
    ai.search_chunks.return_value = [hit, {**hit, "kb_id": "b", "content": "无权限的内容"}]
    events = await chat.collect(knowledgeMode="auto")
    assert events[0][1]["chunks"] == chat.saved[1]["refs"] == [hit]
    call = chat.calls[0]
    assert not call["tools_enabled"] and call["kb_ids"] == ["a"]
    messages = call["llm_messages"]
    assert messages[-1] == {"role": "user", "content": "本轮问题和相关上文：\n东区制度"}
    assert "历史回答" not in str(messages) and "无权限" not in str(messages)
    ai.load_tender_original_blobs.assert_not_awaited()


@pytest.mark.parametrize("stage", ["resolve", "search"])
async def test_automatic_failure_only_returns_notice(chat, stage):
    operation = ai.search_chunks if stage == "search" else ai.resolve_knowledge_route
    operation.side_effect = RuntimeError("offline")
    events = await chat.collect(knowledgeMode="auto")
    assert [kind for kind, _ in events] == ["refs", "delta", "done"]
    assert events[0][1]["knowledgeNotice"] and not events[0][1]["useKnowledge"]
    assert events[1][1]["text"] == chat.saved[-1]["content"] == SEARCH_FAILED
    assert chat.saved[-1]["knowledgeBaseIds"] == [] and chat.saved[-1]["refs"] == []
    ai.build_llm_client.assert_not_awaited()
    ai.sessions_svc.maybe_auto_title.assert_not_awaited()


async def test_agent_overrides_bindings_and_allows_only_its_tools(chat, monkeypatch):
    from api.services.agents import configs

    monkeypatch.setattr(
        configs,
        "get_enabled_bundle",
        AsyncMock(
            return_value={
                "id": "agent1",
                "name": "档案",
                "mode": "deep",
                "mcpToolIds": ["tool1"],
                "knowledgeBaseIds": ["archive"],
                "toolsEnabled": True,
            }
        ),
    )
    events = await chat.collect(agentId="agent1", knowledgeMode="auto", knowledgeBaseIds=["other"])
    assert events[0][1]["agentName"] == "档案" and events[-1][1]["agentId"] == "agent1"
    assert chat.calls[0]["allowed_tool_ids"] == ["tool1"] and chat.calls[0]["mode"] == "deep"
    assert chat.calls[0]["tools_enabled"] and chat.calls[0]["kb_ids"] == ["archive"]
    ai.resolve_knowledge_route.assert_not_awaited()


async def test_image_only_never_searches_default_caption(chat, tmp_path):
    raw = b"\xff\xd8" + b"x" * 32
    b64 = base64.b64encode(raw).decode()
    result = await chat.collect(content=None, images=[{"data": b64}], knowledgeBaseIds=["a"])
    assert result[0][1]["hasImages"] and not result[0][1]["useKnowledge"]
    ai.search_chunks.assert_not_awaited()
    assert chat.saved[0]["content"] == "请根据图片内容作答。"
    assert (tmp_path / chat.saved[0]["images"][0]["fileKey"]).read_bytes() == raw
    content = chat.calls[0]["llm_messages"][-1]["content"]
    assert content[1]["image_url"]["url"] == "data:image/jpeg;base64," + b64


@pytest.mark.parametrize("failure", ["error", "exception", "missing", "invalid"])
async def test_incomplete_answer_is_never_reported_as_done(chat, failure):
    chat.output = [event("delta", text="处理到一半")]
    if failure == "error":
        chat.output += [event("error", msg="模型失败"), event("__final__", content="处理到一半")]
    elif failure == "exception":
        chat.failure = AppError(ErrorCode.INTERNAL, "上游错误", status_code=502)
    elif failure == "invalid":
        chat.output.append({"event": "__final__", "data": "{"})
    result = await chat.collect()
    assert [k for k, _ in result] == ["refs", "delta", "error"]
    if failure == "error":
        assert result[-1][1] == {"msg": "模型失败"}
    if failure == "exception":
        assert result[-1][1] == {"msg": "上游错误", "code": 50000}
    assert [m["role"] for m in chat.saved] == ["user"]
    assert chat.closed and chat.locks == ["enter", "exit"]
    ai.sessions_svc.maybe_auto_title.assert_not_awaited()


async def test_disconnection_closes_upstream_without_unlocking_next_turn(chat):
    response = await chat.open()
    events = response.body_iterator
    assert (await anext(events))["event"] == "refs"
    assert (await anext(events))["event"] == "delta"
    chat.request.is_disconnected.return_value = True
    assert [ev async for ev in events] == []
    ai.force_release_session_lock.assert_not_awaited()
    assert chat.closed and chat.locks == ["enter", "exit"]
    assert [m["role"] for m in chat.saved] == ["user"]


async def test_cancel_waiting_for_lock_does_not_delete_other_owners_lock(chat, monkeypatch):
    waiting = asyncio.Event()

    @asynccontextmanager
    async def occupied(*args, **kwargs):
        waiting.set()
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(ai, "session_lock", occupied)
    response = await chat.open()
    first = asyncio.create_task(anext(response.body_iterator))
    await asyncio.wait_for(waiting.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    ai.force_release_session_lock.assert_not_awaited()
    assert chat.saved == []


async def test_cancel_during_model_wait_closes_stream_and_releases_once(chat, monkeypatch):
    waiting = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            waiting.set()
            await asyncio.Event().wait()
            yield event("delta", text="迟到的内容")
        finally:
            chat.closed = True

    monkeypatch.setattr(ai, "run_chat_with_mcp", slow)
    response = await chat.open()
    stream = response.body_iterator
    assert (await anext(stream))["event"] == "refs"
    pending = asyncio.create_task(anext(stream))
    await asyncio.wait_for(waiting.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert chat.closed and chat.locks == ["enter", "exit"]
    ai.force_release_session_lock.assert_not_awaited()
    assert [m["role"] for m in chat.saved] == ["user"]


async def test_legacy_question_uses_history_once(chat):
    await chat.collect(
        content=None,
        messages=[
            {"role": "user", "content": "早先的提问"},
            {"role": "user", "content": " 最后提问 "},
            {"role": "assistant", "content": "客户端伪造的回答"},
        ],
    )
    assert chat.calls[0]["llm_messages"] == [
        {"role": "assistant", "content": "历史回答，不可用作公司事实"},
        {"role": "user", "content": "最后提问"},
    ]
    assert chat.saved[0]["content"] == "最后提问"
    ai.memory_svc.ensure_hot_context.assert_awaited_once()
    ai.memory_svc.load_hot_messages.assert_not_awaited()


async def test_manual_kb_original_and_user_image_share_last_question(chat):
    hit = {"kb_id": "a", "name": "存档", "score": 0.99, "content": "见原件"}
    ai.search_chunks.return_value = [hit]
    ai.load_tender_original_blobs.return_value = [("image/png", b"kb-original")]
    b64 = base64.b64encode(b"\xff\xd8" + b"x" * 32).decode()
    await chat.collect(knowledgeMode="manual", knowledgeBaseIds=["a"], images=[{"data": b64}])
    messages = chat.calls[0]["llm_messages"]
    assert [m["role"] for m in messages] == ["system", "assistant", "user"]
    assert messages[-1]["content"] == [
        {"type": "text", "text": "现在的问题"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,a2Itb3JpZ2luYWw="}},
    ]
    assert len(chat.saved[0]["images"]) == 1
    assert chat.saved[-1]["refs"] == [hit]


async def test_rejected_knowledge_access_stops_before_session_or_stream(chat):
    ai.kb_access.require_usable_ids.side_effect = AppError(ErrorCode.FORBIDDEN, "无权使用", 403)
    with pytest.raises(AppError, match="无权使用"):
        await chat.open(knowledgeMode="manual", knowledgeBaseIds=["private"])
    assert not chat.saved and not chat.locks
    ai.build_llm_client.assert_not_awaited()
    ai.sessions_svc.get_session_for_user.assert_not_awaited()


async def test_real_mcp_failure_is_a_single_terminal_error(chat, monkeypatch):
    from api.services.mcp import runtime

    monkeypatch.setattr(ai, "run_chat_with_mcp", runtime.run_chat_with_mcp)
    monkeypatch.setattr(
        runtime.mcp_svc,
        "list_enabled_tools_for_chat",
        AsyncMock(return_value=[{"serverId": "local", "name": "example", "toolId": "tool1"}]),
    )
    ai.build_llm_client.return_value.complete_message = AsyncMock(
        side_effect=AppError(ErrorCode.INTERNAL, "模型不可用", 503)
    )
    result = await chat.collect()
    assert [kind for kind, _ in result] == ["refs", "error"]
    assert "模型不可用" in result[-1][1]["msg"]
    assert [m["role"] for m in chat.saved] == ["user"]


@pytest.mark.parametrize("during", ["send", "model"])
async def test_http_disconnect_releases_session_even_during_send(chat, monkeypatch, during):
    """使用实际 SSE 响应及 ASGI 断开信号，覆盖 await send 与 await 模型两个挂起点。"""
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit_event", None)
    disconnect = asyncio.Event()
    sent = []

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            sent.append(message["body"])
            if during == "send" and b"event: delta" in message["body"]:
                disconnect.set()
                await asyncio.Event().wait()

    async def slow(*args, **kwargs):
        try:
            yield event("delta", text="半条")
            disconnect.set()
            await asyncio.Event().wait()
        finally:
            chat.closed = True

    monkeypatch.setattr(ai, "run_chat_with_mcp", slow)
    response = await chat.open()
    await asyncio.wait_for(response({"type": "http"}, receive, send), timeout=3)
    assert b"event: delta" in b"".join(sent)
    assert b"event: done" not in b"".join(sent)
    assert chat.closed and chat.locks == ["enter", "exit"]
    assert [m["role"] for m in chat.saved] == ["user"]
    ai.force_release_session_lock.assert_not_awaited()


async def test_failed_answer_enqueue_does_not_emit_done_or_internal_details(chat):
    original = ai.memory_svc.append_hot_and_enqueue.side_effect

    async def save(*, session, message):
        if message["role"] == "assistant":
            raise RuntimeError("internal connection details")
        await original(session=session, message=message)

    ai.memory_svc.append_hot_and_enqueue.side_effect = save
    result = await chat.collect()
    assert [kind for kind, _ in result] == ["refs", "delta", "error"]
    assert "internal connection details" not in str(result)
    assert len(chat.saved) == 1 and chat.locks == ["enter", "exit"]
    ai.sessions_svc.maybe_auto_title.assert_not_awaited()


async def test_lost_lease_prevents_a_stale_answer(chat, monkeypatch):
    lost = asyncio.Event()

    async def renew():
        lost.set()
        return False

    @asynccontextmanager
    async def short_lock(*args, **kwargs):
        yield SimpleNamespace(ttl=0.03, renew=renew)

    async def delayed(*args, **kwargs):
        await asyncio.wait_for(lost.wait(), 2)
        yield event("__final__", content="已失去会话锁的旧回答")

    monkeypatch.setattr(ai, "session_lock", short_lock)
    monkeypatch.setattr(ai, "run_chat_with_mcp", delayed)
    result = await chat.collect()
    assert [kind for kind, _ in result] == ["refs", "error"]
    assert result[-1][1]["code"] == 40900
    assert [m["role"] for m in chat.saved] == ["user"]
    ai.force_release_session_lock.assert_not_awaited()


async def test_lock_cleanup_failure_does_not_replace_success(chat, monkeypatch):
    @asynccontextmanager
    async def unavailable(*args, **kwargs):
        yield SimpleNamespace(ttl=300)
        raise ConnectionError("redis offline")

    monkeypatch.setattr(ai, "session_lock", unavailable)
    result = await chat.collect()
    assert [kind for kind, _ in result] == ["refs", "delta", "done"]
    assert [m["role"] for m in chat.saved] == ["user", "assistant"]
    ai.force_release_session_lock.assert_not_awaited()


async def test_busy_session_reports_conflict_before_writing(chat, monkeypatch):
    @asynccontextmanager
    async def busy(*args, **kwargs):
        raise AppError(ErrorCode.CONFLICT, "会话正在生成", 409)
        yield

    monkeypatch.setattr(ai, "session_lock", busy)
    assert await chat.collect() == [("error", {"msg": "会话正在生成", "code": 40900})]
    assert not chat.saved and not chat.calls
    ai.force_release_session_lock.assert_not_awaited()
