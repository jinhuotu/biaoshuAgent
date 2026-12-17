"""会话与事务边界。使用独立 SQLite 文件及单连接池，验证落盘结果和实际归还时机。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from sqlalchemy import Integer, MetaData, event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.requests import Request

from api.routers import auth
from api.services import audit
from api.services.mcp import runtime
from api.services.mcp.client import McpToolDef
from common.errors import AppError
from db import session as database
from db.models.audit import LoginLog, OperationLog
from db.models.mcp import McpServer, McpTool
from db.models.user import User


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(unique=True)


@pytest.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.4,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # SQLite 要求自增主键为 INTEGER。只改测试库的元数据副本。
        tables = MetaData()
        for model in (LoginLog, OperationLog, User, McpServer, McpTool):
            table = model.__table__.to_metadata(tables)
            table.c.id.type = Integer()
        await conn.run_sync(tables.create_all)
        await conn.execute(Item.__table__.insert(), {"id": 1, "value": "original"})
    counts = SimpleNamespace(closed=0, rolled_back=0, committed=0)

    class Tracked(AsyncSession):
        async def close(self):
            counts.closed += 1
            await super().close()

        async def rollback(self):
            counts.rolled_back += 1
            await super().rollback()

    @event.listens_for(engine.sync_engine, "commit")
    def committed(conn):
        counts.committed += 1

    factory = async_sessionmaker(engine, class_=Tracked, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    monkeypatch.setattr(database, "engine", engine)
    try:
        yield SimpleNamespace(factory=factory, engine=engine, counts=counts)
    finally:
        await engine.dispose()


request_session = asynccontextmanager(database.get_db)


async def read_value(store):
    async with store.engine.connect() as conn:
        return await conn.scalar(select(Item.value).where(Item.id == 1))


async def test_request_closes_once_and_never_auto_commits(store):
    async with request_session() as db:
        await db.execute(update(Item).values(value="pending"))
    assert store.counts.closed == 1 and store.counts.committed == 0
    assert await read_value(store) == "original"


async def test_failed_request_keeps_only_earlier_checkpoint(store):
    with pytest.raises(ValueError, match="later"):
        async with request_session() as db:
            await db.execute(update(Item).values(value="saved"))
            await db.commit()
            await db.execute(update(Item).values(value="discard"))
            raise ValueError("later")
    assert store.counts.closed == store.counts.rolled_back == store.counts.committed == 1
    assert await read_value(store) == "saved"


async def test_cancelled_request_returns_only_connection(store):
    started = asyncio.Event()

    async def request():
        async with request_session() as db:
            await db.execute(update(Item).values(value="pending"))
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(request())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.engine.pool.checkedout() == 0
    assert store.counts.rolled_back == store.counts.closed == 1
    assert await read_value(store) == "original"


async def test_repeated_anyio_cancellation_during_cleanup(store):
    with anyio.CancelScope() as scope:
        async with request_session() as db:
            await db.execute(update(Item).values(value="discard"))
            scope.cancel()
            await anyio.sleep(0)
    assert store.engine.pool.checkedout() == 0
    assert await read_value(store) == "original"
    assert store.counts.rolled_back == store.counts.closed == 1


async def test_cleanup_failure_preserves_business_error(store, monkeypatch):
    with pytest.raises(ValueError, match="original error"):
        async with request_session() as db:
            await db.scalar(select(Item.id))
            monkeypatch.setattr(db, "rollback", AsyncMock(side_effect=RuntimeError("rollback")))
            raise ValueError("original error")
    db.rollback.assert_awaited_once()
    assert store.counts.closed == 1 and store.engine.pool.checkedout() == 0


async def test_owned_transaction_commits_once_and_rolls_back_failed_commit(store):
    async with database.transaction_scope() as db:
        await db.execute(update(Item).values(value="saved"))
    assert await read_value(store) == "saved" and store.counts.committed == 1
    with pytest.raises(IntegrityError):
        async with database.transaction_scope() as db:
            await db.execute(update(Item).values(value="duplicate"))
            db.add(Item(id=2, value="duplicate"))
    assert store.counts.rolled_back == 1 and store.counts.closed == 2
    assert await read_value(store) == "saved"


async def test_read_release_preserves_loaded_attributes_and_allows_new_writes(store):
    async with request_session() as db:
        item = await db.get(Item, 1)
        assert await database.release_read_connection(db)
        assert not db.in_transaction() and item.value == "original"
        assert not await database.release_read_connection(db)
        assert await read_value(store) == "original"
        item.value = "later"
        await db.commit()
    assert await read_value(store) == "later"


@pytest.mark.parametrize(
    "kind", ["dirty", "new", "deleted", "flushed", "core", "raw", "explicit", "savepoint"]
)
async def test_read_release_never_ends_owned_or_modified_transaction(store, kind):
    async with request_session() as db:
        if kind == "explicit":
            await db.begin()
        item = await db.get(Item, 1)
        if kind in ("flushed", "dirty"):
            item.value = "pending"
            if kind == "flushed":
                await db.flush()
                assert not db.dirty
        elif kind == "core":
            await db.execute(update(Item).values(value="pending"))
        elif kind == "raw":
            await db.execute(text("UPDATE items SET value='pending'"))
        elif kind == "new":
            db.add(Item(id=2, value="new"))
        elif kind == "deleted":
            await db.delete(item)
        elif kind == "savepoint":
            await db.begin_nested()
        await db.scalar(select(Item.id))
        assert not await database.release_read_connection(db)
        assert db.in_transaction()
        await db.rollback()
    assert store.counts.committed == 0
    assert await read_value(store) == "original"


async def test_external_session_is_not_ours_to_end(store):
    async with store.factory() as db:
        await db.scalar(select(Item.id))
        assert not await database.release_read_connection(db)
        assert db.in_transaction()


async def test_streaming_model_can_use_pool_while_request_is_idle(store, monkeypatch):
    async def list_tools(db):
        await db.scalar(select(Item.id))
        return []

    async def stream_chat(*args, **kwargs):
        assert store.engine.pool.checkedout() == 0
        yield await read_value(store)

    monkeypatch.setattr(runtime.mcp_svc, "list_enabled_tools_for_chat", list_tools)
    async with request_session() as db:
        events = runtime.run_chat_with_mcp(
            db,
            client=SimpleNamespace(stream_chat=stream_chat),
            llm_messages=[],
            mode="fast",
            session=None,
            user_id=1,
            kb_ids=[],
            chunks=[],
        )
        assert [ev["event"] async for ev in events] == ["delta", "__final__"]


async def test_audit_purge_does_not_commit_callers_work(store):
    async with store.factory() as db:
        db.add(
            LoginLog(
                id=1,
                username="stale",
                success=False,
                created_at=datetime.now(UTC) - timedelta(days=3650),
            )
        )
        await db.commit()
        await db.execute(update(Item).values(value="not-yet"))
        assert await audit.purge_expired_logs(db) == {"operations": 0, "logins": 1}
        await db.rollback()
    assert await read_value(store) == "original"
    async with store.factory() as db:
        assert await db.get(LoginLog, 1) is not None


async def test_connect_probe_no_sleep_after_last_failure(monkeypatch):
    class Broken:
        def connect(self):
            raise ConnectionError("offline")

    sleep = AsyncMock()
    monkeypatch.setattr(database, "engine", Broken())
    monkeypatch.setattr(database.asyncio, "sleep", sleep)
    with pytest.raises(ConnectionError):
        await database.wait_for_db(attempts=2)
    sleep.assert_awaited_once_with(1.2)


async def test_failed_login_can_audit_with_one_connection(store, monkeypatch):
    monkeypatch.setattr(audit, "_next_purge", 0.0)
    request = Request({"type": "http", "headers": []})
    async with request_session() as db:
        with pytest.raises(AppError) as error:
            await auth.login(auth.LoginRequest(username="missing", password="x"), request, db)
        assert error.value.status_code == 401
        assert not db.in_transaction()
    async with store.factory() as db:
        row = (await db.scalars(select(LoginLog))).one()
        assert (row.username, row.success, row.reason) == ("missing", False, "invalid_credentials")


async def test_audit_write_survives_cleanup_failure_and_does_not_repeat_delete(store, monkeypatch):
    monkeypatch.setattr(audit, "_next_purge", 0.0)
    purge = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(audit, "purge_expired_logs", purge)
    for path in ["/one", "/two"]:
        await audit.record_operation(
            module="test",
            action="write",
            method="POST",
            path=path,
            resource_id=None,
            operator_username="tester",
            success=True,
            status_code=200,
            ip="",
            user_agent_str="",
        )
    purge.assert_awaited_once()
    assert store.counts.committed == 2
    async with store.factory() as db:
        paths = await db.scalars(select(OperationLog.path).order_by(OperationLog.id))
        assert paths.all() == ["/one", "/two"]


async def test_tool_invocation_releases_read_connection(store, monkeypatch):
    async def lookup(db, sid):
        await db.scalar(select(Item.id))
        return SimpleNamespace(public_id=sid, enabled=True, tools=[], timeout_seconds=10)

    async def invoke(name, args):
        assert store.engine.pool.checkedout() == 0
        return SimpleNamespace(content=await read_value(store), is_error=False, raw=None)

    monkeypatch.setattr(runtime.mcp_svc, "get_by_public_id", lookup)
    monkeypatch.setattr(
        runtime.mcp_svc, "_build_client", lambda *a, **kw: SimpleNamespace(call_tool=invoke)
    )
    async with request_session() as db:
        result = await runtime.mcp_svc.call_tool_on_server(
            db, server_public_id="s", tool_name="echo"
        )
        assert result == {"content": "original", "isError": False, "raw": None}


async def test_locking_select_and_raw_select_are_not_released(store):
    async with request_session() as db:
        await db.scalar(select(Item.id).with_for_update())
        assert not await database.release_read_connection(db)
        await db.rollback()
        await db.execute(text("SELECT 1"))
        await db.scalar(select(Item.id))
        assert not await database.release_read_connection(db)
        await db.rollback()
        await db.scalar(select(Item.id))
        assert await database.release_read_connection(db)


async def test_cancel_during_close_waits_for_connection_return(store, monkeypatch):
    closing = asyncio.Event()
    resume = asyncio.Event()

    async def request():
        async with request_session() as db:
            original = db.close

            async def delayed_close():
                closing.set()
                await resume.wait()
                await original()

            monkeypatch.setattr(db, "close", delayed_close)
            await db.scalar(select(Item.id))

    task = asyncio.create_task(request())
    await asyncio.wait_for(closing.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.counts.closed == 1 and store.engine.pool.checkedout() == 0


@pytest.fixture
async def mcp_server(store, monkeypatch):
    async with store.factory() as db:
        db.add(McpServer(public_id="s", name="demo", transport="stdio", command="python"))
        await db.commit()

    async def discover():
        assert store.engine.pool.checkedout() == 0
        return [McpToolDef(name="lookup", description="test")]

    client = SimpleNamespace(list_tools=AsyncMock(side_effect=discover))
    monkeypatch.setattr(runtime.mcp_svc, "_build_client", lambda server: client)
    return client


@pytest.mark.parametrize("action", ["refresh_tools", "health_check"])
async def test_mcp_cache_and_status_updated_together(store, mcp_server, action):
    async with request_session() as db:
        response = await getattr(runtime.mcp_svc, action)(db, public_id="s")
    item = response if action == "refresh_tools" else response["server"]
    assert item["toolCount"] == 1 and item["tools"][0]["name"] == "lookup"
    assert item["lastError"] is None and item["lastCheckedAt"] == item["toolsCachedAt"]
    if action == "health_check":
        assert response["probe"]["tools"] == [{"name": "lookup", "description": "test"}]
    mcp_server.list_tools.assert_awaited_once()


@pytest.mark.parametrize("failure", ["partial", "constraint"])
async def test_mcp_refresh_rolls_back_before_saving_error(store, mcp_server, monkeypatch, failure):
    mcp_server.list_tools.side_effect = None
    mcp_server.list_tools.return_value = [McpToolDef(name="lookup")]

    async def broken(db, server, tools):
        db.add(McpTool(server_id=server.id, public_id="a", name="partial"))
        await db.flush()
        if failure == "partial":
            raise AppError(msg="interrupted", status_code=502)
        db.add(McpTool(server_id=server.id, public_id="a", name="duplicate"))
        await db.flush()

    monkeypatch.setattr(runtime.mcp_svc, "_replace_tools", broken)
    async with request_session() as db:
        with pytest.raises(AppError) as caught:
            await runtime.mcp_svc.refresh_tools(db, public_id="s")
        assert caught.value.status_code == 502
        if failure == "partial":
            assert caught.value.msg == "interrupted"
    async with store.factory() as db:
        row = (await db.scalars(select(McpServer))).one()
        assert row.last_checked_at is not None and row.last_error
        assert row.tools_cached_at is None and row.tools == []
    mcp_server.list_tools.assert_awaited_once()


async def test_old_tool_response_cannot_overwrite_changed_connection(store, mcp_server):
    async def discover():
        async with store.factory() as other:
            await other.execute(update(McpServer).values(command="different"))
            await other.commit()
        return [McpToolDef(name="obsolete")]

    mcp_server.list_tools.side_effect = discover
    async with request_session() as db:
        with pytest.raises(AppError) as caught:
            await runtime.mcp_svc.refresh_tools(db, public_id="s")
        assert caught.value.status_code == 409
    async with store.factory() as db:
        server = (await db.scalars(select(McpServer))).one()
        assert server.command == "different" and server.tools == []
        assert server.last_error is None and server.last_checked_at is None
