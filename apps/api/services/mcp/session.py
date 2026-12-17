"""MCP SDK 会话生命周期。请求借用会话，只有创建它的任务负责退出上下文。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING
from weakref import WeakSet

from common.errors import AppError, ErrorCode
from common.logging import get_logger

if TYPE_CHECKING:
    from mcp import ClientSession

logger = get_logger(__name__)

# 请求仅短暂等待正常清理。后台给 SDK 留出关闭 stdin、等待子进程和终止进程树的时间。
_CLOSE_WAIT = 0.25
_CLOSE_LIMIT = 6.0
# 仅供应用退出时查找本事件循环的会话。弱引用不会延长连接或子进程的寿命。
_sessions: WeakSet[ManagedSession] = WeakSet()


class ManagedSession:
    """同一事件循环内共享连接。关闭后拒绝新请求，最后一个使用者离开才释放。"""

    def __init__(
        self, factory: Callable[[], AbstractAsyncContextManager[ClientSession]], *, label: str
    ) -> None:
        self._label = label
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._session: ClientSession | None = None
        self._failure: Exception | None = None
        self._active = 0
        self._closing = False
        self._owner = asyncio.create_task(self._serve(factory), name=f"mcp:session:{label}")
        _sessions.add(self)

    @property
    def closed(self) -> bool:
        return self._closing or self._owner.done()

    async def _serve(
        self, factory: Callable[[], AbstractAsyncContextManager[ClientSession]]
    ) -> None:
        # SDK 在 __aenter__ 内创建 AnyIO 取消范围，不能把 __aexit__ 移到请求或 GC 任务中。
        try:
            async with factory() as session:
                self._session = session
                self._ready.set()
                await self._stop.wait()
        except Exception as exc:
            if not self._ready.is_set():
                self._failure = exc
            else:
                # 清理异常不能覆盖已成功的工具结果，也不能导致工具被再次执行。
                logger.warning(
                    "mcp session ended server=%s error=%s", self._label, type(exc).__name__
                )
        finally:
            self._session = None
            self._ready.set()
            _sessions.discard(self)

    @asynccontextmanager
    async def borrow(self, timeout: float, *, once: bool = False) -> AsyncIterator[ClientSession]:
        """建连和执行共用本次调用的超时预算。失败时淘汰本连接，保留已开始的并发调用。"""
        if self.closed:
            raise AppError(ErrorCode.INTERNAL, "MCP 会话已关闭", status_code=502)
        self._active += 1
        try:
            async with asyncio.timeout(timeout):
                await self._ready.wait()
                if self._failure is not None:
                    raise self._failure
                if self._session is None:
                    raise AppError(ErrorCode.INTERNAL, "MCP 连接已断开", status_code=502)
                yield self._session
        except BaseException:
            # 包括客户端断线引发的 CancelledError，原异常原样交给上层。
            self._closing = True
            raise
        finally:
            self._active -= 1
            if once or (self._closing and not self._active):
                await close_sessions([self])

    def request_close(self) -> asyncio.Task[None]:
        """同步发出关闭信号，即使调用方已被取消，清理也能继续。"""
        self._closing = True
        if self._active or self._owner.done() or self._stop.is_set():
            return self._owner
        self._stop.set()
        if not self._ready.is_set():
            # 初始化尚未返回时，单靠 stop 事件无法唤醒握手。
            self._owner.cancel()
        # 定时器在清理期间持有任务引用，正常完成立即撤销，无需全局保存上下文。
        timer = asyncio.get_running_loop().call_later(_CLOSE_LIMIT, self._cancel_stalled_close)
        self._owner.add_done_callback(lambda _: timer.cancel())
        return self._owner

    def _cancel_stalled_close(self) -> None:
        if not self._owner.done():
            logger.warning("mcp session shutdown timeout server=%s", self._label)
            self._owner.cancel()


async def close_sessions(entries: Iterable[ManagedSession]) -> None:
    """全部连接并行收尾。wait 超时或请求被取消时不会把取消传播给 SDK。"""
    owners = [entry.request_close() for entry in entries]
    if owners:
        await asyncio.wait(owners, timeout=_CLOSE_WAIT)


async def shutdown_sessions() -> None:
    """API 停机时，给后台收尾和未关闭的会话一次共同的清理窗口。"""
    loop = asyncio.get_running_loop()
    owners = [entry.request_close() for entry in list(_sessions) if entry._owner.get_loop() is loop]
    if not owners:
        return
    _, pending = await asyncio.wait(owners, timeout=_CLOSE_LIMIT)
    if pending:
        logger.warning("mcp shutdown pending sessions=%s", len(pending))
        for owner in pending:
            if not owner.cancelling():
                owner.cancel()
        await asyncio.wait(pending, timeout=_CLOSE_WAIT)
