"""MCP 生命周期回归。以可控的 SDK 会话核对任务、次数及并发顺序。"""

import asyncio
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest

from api.services.mcp import runtime
from api.services.mcp.client import McpClient
from api.services.mcp.pool import McpSessionPool
from api.services.mcp.session import shutdown_sessions
from common.errors import AppError

SERVER = SimpleNamespace(public_id="server1")


class Probe(McpClient):
    def __init__(self, transport="stdio", timeout=2):
        super().__init__(
            transport=transport,
            command="python",
            url="http://test.invalid",
            timeout_seconds=timeout,
        )
        self.opens = []
        self.closes = []
        self.calls = []
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.exited = asyncio.Event()
        self.open_gate = asyncio.Event()
        self.open_gate.set()
        self.close_gate = asyncio.Event()
        self.close_gate.set()
        self.fail_close = False

    @asynccontextmanager
    async def _session(self):
        self.opens.append(asyncio.current_task())
        try:
            await self.open_gate.wait()
            yield SimpleNamespace(call_tool=self.invoke, list_tools=self.tools)
        finally:
            self.closes.append(asyncio.current_task())
            await self.close_gate.wait()
            self.exited.set()
            if self.fail_close:
                raise RuntimeError("cleanup error")

    async def invoke(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "wait":
            self.started.set()
            await self.resume.wait()
        if name == "broken":
            raise ConnectionError("offline")
        return SimpleNamespace(content=[SimpleNamespace(text=name)], isError=name == "rejected")

    async def tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name="echo", inputSchema={"type": "object"})])


@pytest.mark.parametrize("transport", ["stdio", "sse", "streamable_http"])
async def test_one_session_per_turn_and_same_task_exit(transport):
    pool = McpSessionPool()
    client = Probe(transport)
    first = await pool.call_tool(SERVER, client, "first", {"x": 1})
    rejected = await pool.call_tool(SERVER, client, "rejected")
    assert first.content == "first" and not first.is_error and rejected.is_error
    assert client.calls == [("first", {"x": 1}), ("rejected", {})]
    assert len(client.opens) == 1 and not client.closes
    await asyncio.gather(pool.aclose(), pool.aclose())
    assert client.closes == client.opens and client.exited.is_set()
    with pytest.raises(AppError):
        await pool.call_tool(SERVER, client, "too_late")
    assert len(client.opens) == 1


async def test_parallel_calls_survive_a_sibling_failure():
    pool = McpSessionPool()
    client = Probe()
    first = asyncio.create_task(pool.call_tool(SERVER, client, "wait"))
    try:
        await asyncio.wait_for(client.started.wait(), 1)
        with pytest.raises(ConnectionError):
            await pool.call_tool(SERVER, client, "broken")
        assert not client.closes
        assert (await pool.call_tool(SERVER, client, "new")).content == "new"
        assert len(client.opens) == 2
    finally:
        client.resume.set()
        assert (await first).content == "wait"
        await pool.aclose()
    assert client.closes == client.opens
    assert [n for n, _ in client.calls] == ["wait", "broken", "new"]


async def test_cancelled_tool_releases_session_and_next_call_reopens():
    pool = McpSessionPool()
    client = Probe()
    call = asyncio.create_task(pool.call_tool(SERVER, client, "wait"))
    await asyncio.wait_for(client.started.wait(), 1)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await pool.call_tool(SERVER, client, "next")
    await pool.aclose()
    assert len(client.opens) == 2 and client.closes == client.opens


async def test_timeout_covers_session_startup_without_tool_execution():
    pool = McpSessionPool()
    client = Probe(timeout=0.04)
    client.open_gate.clear()
    with pytest.raises(AppError) as error:
        await asyncio.wait_for(pool.call_tool(SERVER, client, "never"), 1)
    assert error.value.status_code == 502 and "超时" in error.value.msg
    assert not client.calls and client.closes == client.opens
    await pool.aclose()


async def test_timeout_does_not_replay():
    pool = McpSessionPool()
    client = Probe(timeout=0.04)
    with pytest.raises(AppError) as error:
        await pool.call_tool(SERVER, client, "wait")
    assert error.value.status_code == 502 and "wait" in error.value.msg
    assert client.calls == [("wait", {})]
    await pool.aclose()
    assert client.closes == client.opens


async def test_cleanup_failure_isolated_from_other_servers_and_tool_result():
    pool = McpSessionPool()
    bad, good = Probe(), Probe()
    bad.fail_close = True
    assert (await pool.call_tool(SERVER, bad, "ok")).content == "ok"
    await pool.call_tool(SimpleNamespace(public_id="second"), good, "also_ok")
    await pool.aclose()
    assert good.exited.is_set() and bad.exited.is_set()


@pytest.mark.parametrize("mode", ["pool", "single", "list"])
async def test_slow_shutdown_does_not_hold_response_or_abandon_cleanup(mode):
    client = Probe()
    client.close_gate.clear()
    try:
        async with asyncio.timeout(1):
            if mode == "pool":
                pool = McpSessionPool()
                await pool.call_tool(SERVER, client, "ok")
                await pool.aclose()
            elif mode == "single":
                assert (await client.call_tool("ok")).content == "ok"
            else:
                assert (await client.list_tools())[0].name == "echo"
        assert client.opens == client.closes and not client.exited.is_set()
    finally:
        client.close_gate.set()
    await asyncio.wait_for(client.exited.wait(), 1)


async def test_cancelled_anyio_scope_still_closes_pool():
    client = Probe()
    pool = McpSessionPool()
    with anyio.CancelScope() as scope:
        await pool.call_tool(SERVER, client, "ok")
        scope.cancel()
        await pool.aclose()
    await asyncio.wait_for(client.exited.wait(), 1)
    assert client.closes == client.opens


async def test_cancel_during_shared_handshake_does_not_abort_other_waiter():
    pool = McpSessionPool()
    client = Probe()
    client.open_gate.clear()
    first = asyncio.create_task(pool.call_tool(SERVER, client, "first"))
    second = asyncio.create_task(pool.call_tool(SERVER, client, "second"))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    client.open_gate.set()
    assert (await second).content == "second"
    await pool.aclose()
    assert len(client.opens) == 1 and client.opens == client.closes
    assert client.calls == [("second", {})]


async def test_api_shutdown_drains_unclosed_session():
    from fastapi import FastAPI

    from api.routers.mcp_servers import router

    app = FastAPI()
    app.include_router(router)
    client = Probe()
    pool = McpSessionPool()
    async with app.router.lifespan_context(app):
        await pool.call_tool(SERVER, client, "ok")
        assert not client.closes
    assert client.closes == client.opens and client.exited.is_set()
    await pool.aclose()
    assert len(client.closes) == 1


async def test_stalled_close_is_cancelled_in_owner_task(monkeypatch):
    from api.services.mcp import session

    monkeypatch.setattr(session, "_CLOSE_LIMIT", 0.04)
    client = Probe()
    client.close_gate.clear()
    pool = McpSessionPool()
    await pool.call_tool(SERVER, client, "ok")
    await pool.aclose()
    assert client.opens == client.closes and client.opens[0].cancelled()


@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
async def test_transport_handshake_and_cleanup_share_task(transport, monkeypatch):
    import mcp
    from mcp.client import sse, streamable_http

    events = []
    owners = set()

    @asynccontextmanager
    async def connect(url, **kwargs):
        assert url == "https://test.invalid"
        assert kwargs["headers"] == {"key": "value"}
        assert kwargs["sse_read_timeout"] == 40
        assert kwargs["timeout"] == (30 if transport == "sse" else 40)
        owners.add(asyncio.current_task())
        events.append("connect")
        yield ("r", "w") if transport == "sse" else ("r", "w", lambda: "id")
        owners.add(asyncio.current_task())
        events.append("disconnect")

    @asynccontextmanager
    async def sdk(read, write):
        assert (read, write) == ("r", "w")

        async def initialize():
            owners.add(asyncio.current_task())
            events.append("initialize")

        yield SimpleNamespace(
            initialize=initialize, list_tools=AsyncMock(return_value=SimpleNamespace(tools=[]))
        )
        events.append("release")

    monkeypatch.setattr(mcp, "ClientSession", sdk)
    monkeypatch.setattr(sse, "sse_client", connect)
    monkeypatch.setattr(streamable_http, "streamablehttp_client", connect)
    client = McpClient(
        transport=transport,
        url="https://test.invalid",
        headers={"key": "value"},
        timeout_seconds=40,
    )
    assert await client.list_tools() == []
    assert events == ["connect", "initialize", "release", "disconnect"]
    assert len(owners) == 1


async def test_chat_generator_closes_after_partial_tool_stream(monkeypatch):
    client = Probe()
    enabled = [{"serverId": "server1", "name": "echo", "toolId": "t1"}]
    monkeypatch.setattr(
        runtime.mcp_svc, "list_enabled_tools_for_chat", AsyncMock(return_value=enabled)
    )
    monkeypatch.setattr(runtime, "check_sliding_rate_limit", AsyncMock())

    async def invoke(db, *, pool, tool_name, arguments, **kw):
        result = await pool.call_tool(SERVER, client, tool_name, arguments)
        return {"content": result.content, "isError": result.is_error}

    monkeypatch.setattr(runtime.mcp_svc, "call_tool_on_server", invoke)
    tool = {"id": "x", "name": "mcp_server1_echo", "arguments": '{"v":2}'}
    model = SimpleNamespace(complete_message=AsyncMock(return_value={"tool_calls": [tool]}))
    stream = runtime.run_chat_with_mcp(
        None,
        client=model,
        llm_messages=[],
        mode="fast",
        session=None,
        user_id=1,
        kb_ids=[],
        chunks=[],
        persist_hot=False,
    )
    try:
        assert (await anext(stream))["event"] == "tool"
        assert (await anext(stream))["event"] == "tool"
        assert client.calls == [("echo", {"v": 2})]
    finally:
        await asyncio.create_task(stream.aclose())
    assert client.opens == client.closes and client.exited.is_set()


# 独立的最小 JSON-RPC 服务。用进程 ID 和操作系统退出码验证真实管道，避免依赖外部工具。
STDIO_SERVER = r"""
import json, os, sys, time

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "local", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": [{"name": "pid", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        if request["params"]["name"] == "hang":
            with open(sys.argv[2], "w") as marker:
                marker.write("running")
            time.sleep(10)
        result = {"content": [{"type": "text", "text": str(os.getpid())}]}
    else:
        raise RuntimeError(method)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
if "slow" in sys.argv:
    time.sleep(10)
"""


@pytest.mark.parametrize("shutdown", ["normal", "slow", "cancel"])
async def test_stdio_process_reused_and_reaped(tmp_path, monkeypatch, shutdown):
    script = tmp_path / "local_server.py"
    script.write_text(STDIO_SERVER, encoding="utf-8")
    children = []
    open_process = anyio.open_process

    async def record_child(*args, **kwargs):
        child = await open_process(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(anyio, "open_process", record_child)
    marker = tmp_path / "running"
    client = McpClient(
        transport="stdio",
        command="python",
        args=[str(script), shutdown, str(marker)],
        timeout_seconds=8,
    )
    pool = McpSessionPool()
    worker = None
    try:
        a = await pool.call_tool(SERVER, client, "pid")
        b = await pool.call_tool(SERVER, client, "pid")
        assert len(children) == 1
        child = children[0]
        assert a.content == b.content
        if sys.platform == "win32":
            # Windows venv 的启动器与真正执行脚本的 python.exe 可能有不同的 PID。
            import win32api
            import win32con
            import win32event

            worker = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(a.content))
        else:
            assert int(a.content) == child.pid
        if shutdown == "cancel":
            call = asyncio.create_task(pool.call_tool(SERVER, client, "hang"))
            async with asyncio.timeout(3):
                while not marker.exists():
                    await asyncio.sleep(0.02)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
    finally:
        async with asyncio.timeout(1.5):
            await pool.aclose()
    try:
        async with asyncio.timeout(7):
            await shutdown_sessions()
            while child.returncode is None or (
                worker is not None and win32event.WaitForSingleObject(worker, 0) != 0
            ):
                await asyncio.sleep(0.02)
    finally:
        if worker is not None:
            worker.Close()
    if shutdown == "normal":
        assert child.returncode == 0
    else:
        assert child.returncode != 0
