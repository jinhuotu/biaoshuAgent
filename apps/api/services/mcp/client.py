"""MCP Client：基于官方 mcp SDK（stdio / SSE / streamable HTTP）。

Windows 下修复 node/npx 启动；python 命令映射为当前 API 的 sys.executable。
仓库根优先读 WEITAI_ROOT（兼容旧名 ZHONGJI_ROOT）。
未迁：铸造 MES 的 isolated_stdio。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from api.services.mcp.session import ManagedSession
from common.errors import AppError, ErrorCode
from common.logging import get_logger

if TYPE_CHECKING:
    from mcp import ClientSession

logger = get_logger(__name__)


@dataclass
class McpToolDef:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class McpCallResult:
    content: str
    raw: Any = None
    is_error: bool = False


def _content_to_text(result: Any) -> str:
    if result is None:
        return ""
    content = getattr(result, "content", None)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(str(text))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    if hasattr(result, "model_dump"):
        return json.dumps(result.model_dump(), ensure_ascii=False)
    return str(result)


async def call_session_tool(
    entry: ManagedSession,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    timeout: float,
    once: bool = False,
) -> McpCallResult:
    """管理端与对话共用调用协议。工具返回 isError 是业务结果，连接仍可复用。"""
    try:
        async with entry.borrow(timeout, once=once) as session:
            result = await session.call_tool(name, arguments=arguments or {})
    except TimeoutError as exc:
        raise AppError(
            ErrorCode.INTERNAL,
            f"MCP call_tool 超时（{timeout:.0f}s）：{name}",
            status_code=502,
        ) from exc
    return McpCallResult(
        content=_content_to_text(result),
        raw=result.model_dump() if hasattr(result, "model_dump") else result,
        is_error=bool(getattr(result, "isError", None) or getattr(result, "is_error", False)),
    )


def _ensure_node_path(env: dict[str, str]) -> dict[str, str]:
    if sys.platform != "win32":
        return env
    extras = [
        r"C:\Program Files\nodejs",
        r"C:\Program Files (x86)\nodejs",
        os.path.expandvars(r"%APPDATA%\npm"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\node"),
        os.path.expandvars(r"%APPDATA%\nvm"),
    ]
    # nvm 当前版本目录
    nvm_home = os.environ.get("NVM_HOME") or os.path.expandvars(r"%APPDATA%\nvm")
    nvm_symlink = os.environ.get("NVM_SYMLINK")
    for p in (nvm_home, nvm_symlink):
        if p and os.path.isdir(p):
            extras.append(p)
    path_key = "Path" if "Path" in env and "PATH" not in env else "PATH"
    cur = env.get(path_key) or env.get("PATH") or env.get("Path") or ""
    parts = [p for p in cur.split(";") if p]
    for p in extras:
        if p and os.path.isdir(p) and p not in parts:
            parts.insert(0, p)
    env[path_key] = ";".join(parts)
    env["PATH"] = env[path_key]
    return env


def _find_node() -> str | None:
    return shutil.which("node.exe") or shutil.which("node")


def _project_root() -> Path:
    """仓库根目录：优先环境变量 / Settings，否则从本文件向上探测 scripts/。"""
    for key in ("WEITAI_ROOT", "ZHONGJI_ROOT", "MCP_PROJECT_ROOT", "PROJECT_ROOT"):
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser().resolve()
        if p.is_dir():
            return p
    try:
        from common.config import get_settings

        configured = (get_settings().weitai_root or "").strip()
        if configured:
            p = Path(configured).expanduser().resolve()
            if p.is_dir():
                return p
    except Exception:  # noqa: BLE001
        pass
    here = Path(__file__).resolve()
    # apps/api/services/mcp/client.py → parents[4] = repo root
    for parent in [here.parents[4], *here.parents]:
        if (parent / "scripts" / "mcp_utility_server.py").is_file():
            return parent
    return here.parents[4]


_PYTHON_COMMAND_ALIASES = {
    "python",
    "python3",
    "python.exe",
    "python3.exe",
    "py",
    "py.exe",
    "${python}",
    "${PYTHON}",
    "${sys.executable}",
    "${SYS_EXECUTABLE}",
}


def _expand_placeholders(text: str, *, root: Path) -> str:
    """展开 ${PYTHON} / ${WEITAI_ROOT} 等；其余回退 os.environ。"""
    mapping = {
        "PYTHON": sys.executable,
        "SYS_EXECUTABLE": sys.executable,
        "WEITAI_ROOT": str(root),
        "ZHONGJI_ROOT": str(root),
        "MCP_PROJECT_ROOT": str(root),
        "PROJECT_ROOT": str(root),
    }

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in mapping:
            return mapping[key]
        return os.environ.get(key, match.group(0))

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", _repl, text)


def _is_python_command(command: str) -> bool:
    raw = (command or "").strip()
    if not raw:
        return False
    if raw.lower() in _PYTHON_COMMAND_ALIASES:
        return True
    base = os.path.basename(raw).lower()
    return base in {
        "python",
        "python3",
        "python.exe",
        "python3.exe",
        "py",
        "py.exe",
    }


def _looks_like_filesystem_arg(value: str) -> bool:
    """仅对像路径的参数做仓库相对解析；npx 的 -y / 包名等保持原样。"""
    text = (value or "").strip()
    if not text:
        return False
    if text.startswith("-"):
        return False
    # npm scoped 包名（@scope/name）含 "/"，不能当仓库相对路径
    if text.startswith("@") and "\\" not in text:
        return False
    if text.startswith("${"):
        return True
    lower = text.lower()
    if lower.endswith((".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".exe", ".cmd", ".bat")):
        return True
    if "/" in text or "\\" in text:
        return True
    if text.startswith(".") or text.startswith("~"):
        return True
    return False


def _resolve_stdio_args(args: list[str], *, root: Path) -> list[str]:
    """解析脚本参数：占位符 / 相对仓库路径 / 失效绝对路径按文件名回落到 scripts/。"""
    out: list[str] = []
    for raw in args:
        expanded = _expand_placeholders(str(raw), root=root)
        if not _looks_like_filesystem_arg(expanded):
            out.append(expanded)
            continue

        path = Path(expanded)
        if path.is_file():
            out.append(str(path.resolve()))
            continue

        name = path.name
        # 部署后旧机器绝对路径失效：按内置脚本名回落
        if name == "mcp_utility_server.py":
            builtin = (root / "scripts" / "mcp_utility_server.py").resolve()
            if builtin.is_file():
                if str(path) != str(builtin):
                    logger.warning("mcp stdio remapped utility script: %s -> %s", raw, builtin)
                out.append(str(builtin))
                continue

        if not path.is_absolute():
            candidate = (root / expanded).resolve()
            out.append(str(candidate))
            continue

        out.append(expanded)
    return out


def _mssql_mcp_entry_js() -> Path | None:
    """定位全局 mssql-mcp-server 的 dist/index.js。"""
    node = _find_node()
    candidates: list[Path] = []
    if node:
        node_dir = Path(node).resolve().parent
        candidates.append(node_dir / "node_modules" / "mssql-mcp-server" / "dist" / "index.js")
    for env_key in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if not base:
            continue
        candidates.append(
            Path(base) / "npm" / "node_modules" / "mssql-mcp-server" / "dist" / "index.js"
        )
        candidates.append(
            Path(base)
            / "nvm"
            / "v20.18.0"
            / "node_modules"
            / "mssql-mcp-server"
            / "dist"
            / "index.js"
        )
    # nvm 当前版本：扫描 nvm 目录下常见路径
    nvm_home = os.environ.get("NVM_HOME") or os.path.expandvars(r"%APPDATA%\nvm")
    if nvm_home and os.path.isdir(nvm_home):
        try:
            for child in Path(nvm_home).iterdir():
                if child.is_dir() and child.name.startswith("v"):
                    candidates.append(
                        child / "node_modules" / "mssql-mcp-server" / "dist" / "index.js"
                    )
        except OSError:
            pass
    for p in candidates:
        if p.is_file():
            return p
    return None


def _resolve_stdio_command_args(command: str, args: list[str]) -> tuple[str, list[str]]:
    """解析 stdio 启动命令。

    - Windows：避免 .cmd/.ps1 经管道秒退
    - npx -y mssql-mcp-server：优先改为 node + 全局包入口（快很多）
    - command=mssql-mcp-server：同样直连 dist/index.js
    - python / ${PYTHON}：使用**当前 API 进程**的 sys.executable（同 venv，部署可移植）
    - 相对脚本 / ${WEITAI_ROOT}：相对仓库根解析；失效绝对路径按文件名回落
    """
    root = _project_root()
    raw = _expand_placeholders((command or "").strip(), root=root)
    base = os.path.basename(raw).lower()
    arg_list = _resolve_stdio_args([str(a) for a in args], root=root)
    arg_l = [a.lower() for a in arg_list]

    # 已全局安装时：绕过 npx 冷启动
    wants_mssql = base in {"mssql-mcp-server", "mssql-mcp-server.cmd", "mssql-mcp-server.ps1"} or (
        base in {"npx", "npx.cmd"} and any("mssql-mcp-server" in a for a in arg_l)
    )
    if wants_mssql:
        entry = _mssql_mcp_entry_js()
        node = _find_node()
        if entry and node:
            logger.warning("mcp stdio using global mssql entry: %s %s", node, entry)
            # 去掉 -y / 包名，保留其余参数
            extra = [a for a in arg_list if a.lower() not in {"-y", "--yes", "mssql-mcp-server"}]
            return str(node), [str(entry), *extra]

    if base in {"npx", "npx.cmd"}:
        node = _find_node()
        if node:
            node_dir = Path(node).resolve().parent
            for rel in (
                ("node_modules", "npx", "bin", "npx-cli.js"),
                ("node_modules", "npm", "bin", "npx-cli.js"),
            ):
                cli = node_dir.joinpath(*rel)
                if cli.is_file():
                    logger.warning("mcp stdio using node+npx-cli: %s %s", node, cli)
                    return str(node), [str(cli), *arg_list]
        found = shutil.which("npx.cmd") or shutil.which("npx")
        if found:
            return found, arg_list

    # 可移植 Python：别名 → API 同进程解释器；失效绝对路径亦回落
    cmd_in = (command or "").strip()
    if _is_python_command(cmd_in) or _is_python_command(raw):
        alias = cmd_in.lower() in _PYTHON_COMMAND_ALIASES or raw.lower() in _PYTHON_COMMAND_ALIASES
        if alias:
            logger.info("mcp stdio using API sys.executable: %s", sys.executable)
            return sys.executable, arg_list
        if os.path.isfile(raw):
            return raw, arg_list
        logger.warning(
            "mcp stdio python path missing, fallback sys.executable: %s -> %s",
            raw,
            sys.executable,
        )
        return sys.executable, arg_list

    if os.path.isfile(raw):
        return raw, arg_list
    found = shutil.which(raw)
    if sys.platform == "win32" and not found:
        for suffix in (".cmd", ".exe", ".bat"):
            found = shutil.which(raw + suffix)
            if found:
                break
    return (found or raw), arg_list


class McpClient:
    """官方 MCP SDK 封装，对外 API 与管理端 / 对话运行时保持兼容。"""

    def __init__(
        self,
        *,
        transport: str,
        url: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.transport = (transport or "").strip().lower()
        self.url = (url or "").strip()
        self.command = (command or "").strip()
        self.args = [str(x) for x in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        self.timeout_seconds = float(timeout_seconds or 60.0)

        if self.transport not in ("streamable_http", "sse", "stdio"):
            raise AppError(
                ErrorCode.VALIDATION,
                "transport must be streamable_http, sse or stdio",
                status_code=422,
            )
        if self.transport in ("streamable_http", "sse") and not self.url:
            raise AppError(
                ErrorCode.VALIDATION,
                "url required for http/sse transport",
                status_code=422,
            )
        if self.transport == "stdio" and not self.command:
            raise AppError(
                ErrorCode.VALIDATION,
                "command required for stdio transport",
                status_code=422,
            )

    async def list_tools(self) -> list[McpToolDef]:
        entry = ManagedSession(self._session, label="list_tools")
        try:
            async with entry.borrow(self.timeout_seconds, once=True) as session:
                result = await session.list_tools()
        except TimeoutError as exc:
            raise AppError(
                ErrorCode.INTERNAL,
                f"MCP list_tools 超时（{self.timeout_seconds:.0f}s）。"
                "stdio+npx 首次拉包较慢，可调大超时或改为全局安装 mssql-mcp-server。",
                status_code=502,
            ) from exc
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("mcp list_tools failed")
            raise AppError(
                ErrorCode.INTERNAL,
                f"MCP list_tools 失败：{exc}",
                status_code=502,
            ) from exc

        items: list[McpToolDef] = []
        for t in getattr(result, "tools", None) or []:
            name = str(getattr(t, "name", "") or "").strip()
            if not name:
                continue
            schema = getattr(t, "inputSchema", None) or getattr(t, "input_schema", None) or {}
            if hasattr(schema, "model_dump"):
                schema = schema.model_dump()
            if not isinstance(schema, dict):
                schema = {}
            items.append(
                McpToolDef(
                    name=name,
                    description=str(getattr(t, "description", "") or ""),
                    input_schema=schema,
                )
            )
        return items

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> McpCallResult:
        entry = ManagedSession(self._session, label="call_tool")
        try:
            return await call_session_tool(
                entry, name, arguments, timeout=self.timeout_seconds, once=True
            )
        except AppError:
            raise
        except Exception as exc:
            logger.exception("mcp call_tool failed name=%s", name)
            raise AppError(
                ErrorCode.INTERNAL,
                f"MCP call_tool 失败：{exc}",
                status_code=502,
            ) from exc

    async def health_check(self) -> dict[str, Any]:
        tools = await self.list_tools()
        return {
            "ok": True,
            "transport": self.transport,
            "toolCount": len(tools),
            "tools": [{"name": t.name, "description": t.description} for t in tools],
        }

    def _open_transport(self) -> AbstractAsyncContextManager[tuple[Any, ...]]:
        """只负责接通读写通道。stdio 进程的关闭和超时终止交由 SDK 管理。"""
        if self.transport == "sse":
            from mcp.client.sse import sse_client

            return sse_client(
                self.url,
                headers=self.headers or None,
                timeout=min(30.0, self.timeout_seconds),
                sse_read_timeout=self.timeout_seconds,
            )
        if self.transport == "streamable_http":
            from mcp.client.streamable_http import streamablehttp_client

            return streamablehttp_client(
                self.url,
                headers=self.headers or None,
                timeout=self.timeout_seconds,
                sse_read_timeout=self.timeout_seconds,
            )

        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        cmd, args = _resolve_stdio_command_args(self.command, self.args)
        env = {**os.environ, **self.env}
        env.setdefault("NO_COLOR", "1")
        env.setdefault("FORCE_COLOR", "0")
        logger.info("mcp stdio connect command=%s args_count=%d", Path(cmd).name, len(args))
        params = StdioServerParameters(command=cmd, args=args, env=_ensure_node_path(env))
        return stdio_client(params)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        """三种传输共用握手和退出顺序。超时由 ManagedSession 统一计时。"""
        from mcp import ClientSession

        try:
            async with self._open_transport() as streams:
                # Streamable HTTP 额外返回读取 session ID 的函数，前两项始终是读写通道。
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    yield session
        except AppError:
            raise
        except Exception as exc:
            hint = (
                "请检查启动命令、脚本路径和运行环境"
                if self.transport == "stdio"
                else "请检查服务地址、鉴权和连接状态"
            )
            raise AppError(
                ErrorCode.INTERNAL,
                f"MCP {self.transport} 连接失败（{type(exc).__name__}），{hint}",
                status_code=502,
            ) from exc


def openai_tool_name(server_public_id: str, tool_name: str) -> str:
    raw = f"mcp_{server_public_id}_{tool_name}"
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", raw)
    return cleaned[:64]


def parse_openai_tool_name(fn_name: str) -> tuple[str, str] | None:
    if not fn_name.startswith("mcp_"):
        return None
    rest = fn_name[4:]
    parts = rest.split("_", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


async def iter_chunked_text(text: str, size: int = 24) -> AsyncIterator[str]:
    if not text:
        return
    for i in range(0, len(text), size):
        yield text[i : i + size]
        await asyncio.sleep(0)
