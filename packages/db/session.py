"""数据库入口。请求显式提交，独立的短写入使用 transaction_scope。"""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

import anyio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from common.config import get_settings
from db.asyncmy_compat import install_asyncmy_buffer_workaround
from db.read_phase import release_read_connection as release_read_connection
from db.read_phase import track_request_reads

_settings = get_settings()
_url = _settings.database_url
_is_sqlite = _url.startswith("sqlite")
if not _is_sqlite and "charset=" not in _url:
    _url = f"{_url}{'&' if '?' in _url else '?'}charset=utf8mb4"

if _url.startswith("mysql+asyncmy:"):
    install_asyncmy_buffer_workaround()

if _is_sqlite:
    # 本机轻量运行（未装 MySQL 时）：SQLite 只有 INTEGER 主键才会自增
    from sqlalchemy import BigInteger
    from sqlalchemy.ext.compiler import compiles

    @compiles(BigInteger, "sqlite")
    def _compile_big_integer_for_sqlite(_type, _compiler, **_kwargs) -> str:
        return "INTEGER"

    engine = create_async_engine(
        _url, echo=False, hide_parameters=True, connect_args={"timeout": 30}
    )
else:
    engine = create_async_engine(
        _url,
        # 交给公共日志处理器输出 SQL 模板，禁止 echo 直接向 stdout 打印参数。
        echo=False,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=10,  # 默认连接池大小
        max_overflow=20,  # 最多额外创建的连接数
        pool_timeout=30,  # 获取连接的超时时间（秒）
        pool_recycle=3600,  # 连接回收时间（秒），避免 MySQL 的 wait_timeout
    )
AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)

logger = logging.getLogger("db.session")


async def wait_for_db(*, attempts: int = 10) -> None:
    """宿主机 Docker 端口转发偶发未就绪：握手包为空会报 2013。"""
    if attempts < 1:
        raise ValueError("attempts must be positive")
    for i in range(1, attempts + 1):
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return
        except Exception as exc:
            logger.warning(
                "database not ready attempt=%s/%s error=%s", i, attempts, type(exc).__name__
            )
            if i == attempts:
                raise
            await asyncio.sleep(min(1.2 * i, 6))


async def _finish_session(session: AsyncSession, *, failed: bool) -> None:
    """清理失败时保留业务异常。正常路径的关闭异常仍需交给调用方。"""
    try:
        if failed and session.in_transaction():
            await session.rollback()
    except Exception:
        logger.exception("database rollback failed")
    finally:
        try:
            await session.close()
        except Exception:
            if not failed:
                raise
            logger.exception("database close failed during error handling")


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """只管理会话寿命。正常关闭会丢弃未提交的写入，保留已提交的业务检查点。"""
    session = AsyncSessionLocal()
    failed = True
    try:
        yield session
        failed = False
    finally:
        # SSE 断线会触发 AnyIO 持续取消，Worker 也可能直接调用 Task.cancel()。
        # 把回滚和关闭放在同一个受保护的任务中，避免两者并发使用连接。
        with anyio.CancelScope(shield=True):
            cleanup = asyncio.create_task(_finish_session(session, failed=failed))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.shield(cleanup)
                raise


@asynccontextmanager
async def transaction_scope() -> AsyncIterator[AsyncSession]:
    """自建会话的一次写入。调用方只执行 SQL 或 flush，退出前统一提交。"""
    async with session_scope() as session:
        yield session
        if session.in_transaction():
            await session.commit()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 请求依赖。共享同一会话，不能在返回响应时自动提交。"""
    async with session_scope() as session:
        event.listen(session.sync_session, "after_begin", track_request_reads)
        yield session
