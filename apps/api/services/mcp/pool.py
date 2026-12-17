"""一次对话一套 MCP 会话池，按服务复用 SDK 连接和 stdio 子进程。"""

from __future__ import annotations

from typing import Any

from api.services.mcp.client import McpCallResult, McpClient, call_session_tool
from api.services.mcp.session import ManagedSession, close_sessions
from common.errors import AppError, ErrorCode
from db.models.mcp import McpServer


class McpSessionPool:
    def __init__(self) -> None:
        self._entries: dict[str, ManagedSession] = {}
        self._closed = False

    def _get_or_create(self, server_id: str, client: McpClient) -> ManagedSession:
        # 同一事件循环内，查找和登记之间没有 await。并发首调只启动一个会话。
        if self._closed:
            raise AppError(ErrorCode.INTERNAL, "MCP 会话池已关闭", status_code=502)
        entry = self._entries.get(server_id)
        if entry is None or entry.closed:
            entry = ManagedSession(client._session, label=server_id)
            self._entries[server_id] = entry
        return entry

    async def call_tool(
        self,
        server: McpServer,
        client: McpClient,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> McpCallResult:
        sid = server.public_id
        entry = self._get_or_create(sid, client)
        try:
            return await call_session_tool(
                entry, tool_name, arguments, timeout=client.timeout_seconds
            )
        finally:
            # 旧连接的并发调用结束时，新请求可能已经建立了替代连接。
            if entry.closed and self._entries.get(sid) is entry:
                del self._entries[sid]

    async def aclose(self) -> None:
        self._closed = True
        entries, self._entries = self._entries, {}
        await close_sessions(entries.values())
