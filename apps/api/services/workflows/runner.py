"""工作流编排。按执行后的状态选边，先提交步骤再推送 SSE。"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, nullcontext
from typing import Any

import anyio
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.ai import sessions as sessions_svc
from api.services.ai.chat_stream import _session_scope
from api.services.workflows import crud as crud_svc
from api.services.workflows import nodes as nodes_svc
from api.services.workflows import run_context
from api.services.workflows.run_state import RunJournal
from common.errors import AppError, ErrorCode
from common.logging import get_logger
from common.redis_tools import session_lock
from db.models.chat import ChatSession
from db.models.workflow import WorkflowRun

logger = get_logger(__name__)

MAX_STEPS = 48
_YES_HANDLES = frozenset({"yes", "true", "1"})
_NO_HANDLES = frozenset({"no", "false", "0"})


Stream = AsyncGenerator[dict[str, str], None]


def _sse(event: str, payload: dict[str, Any]) -> dict[str, str]:
    return {
        "event": event,
        "data": json.dumps(payload, ensure_ascii=False, default=str),
    }


def pick_next_node_id(
    node: dict[str, Any],
    edges: list[dict[str, Any]],
    state: dict[str, Any],
) -> str:
    """条件节点按 yes/no handle 选边，其余取第一条出边。"""
    nid = str(node.get("id") or "").strip()
    return _choose_target(
        node, [e for e in edges if str(e.get("source") or "").strip() == nid], state
    )


def _choose_target(node: dict[str, Any], outs: list[dict[str, Any]], state: dict[str, Any]) -> str:
    nid = str(node.get("id") or "").strip()
    ntype = str(node.get("type") or "").strip()
    if ntype == "end":
        return ""
    if ntype == "condition":
        matched = bool(state.get("lastCondition"))
        want = _YES_HANDLES if matched else _NO_HANDLES
        for e in outs:
            handle = str(e.get("sourceHandle") or "").strip().lower()
            if handle in want:
                return str(e.get("target") or "").strip()
        branch = "yes" if matched else "no"
        raise AppError(
            ErrorCode.VALIDATION,
            f"condition node {nid}: missing {branch} branch",
            status_code=422,
        )
    if not outs:
        raise AppError(
            ErrorCode.VALIDATION,
            f"node {nid} has no outgoing edge",
            status_code=422,
        )
    return str(outs[0].get("target") or "").strip()


def _path(graph: dict[str, Any], state: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """图已由 validate_graph 校验。只遍历实际命中的分支，按原顺序索引出边。"""
    nodes = {node["id"]: node for node in graph["nodes"]}
    outgoing = defaultdict(list)
    for edge in graph["edges"]:
        outgoing[edge["source"]].append(edge)
    node_id = next(n["id"] for n in nodes.values() if n["type"] == "start")
    visited: set[str] = set()
    while True:
        if len(visited) >= MAX_STEPS:
            raise AppError(
                ErrorCode.VALIDATION, f"workflow exceeded {MAX_STEPS} steps", status_code=422
            )
        if node_id in visited:
            raise AppError(
                ErrorCode.VALIDATION, f"cycle detected at node {node_id}", status_code=422
            )
        visited.add(node_id)
        node = nodes[node_id]
        yield node
        # 调用方完成当前步骤后才会请求下一项，此时 lastCondition 已更新。
        if node["type"] == "end":
            return
        node_id = _choose_target(node, outgoing[node_id], state)


class _AgentError(Exception):
    """保留上游错误码等字段，由统一失败出口发送一次 error。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(payload.get("msg") or "智能体执行失败")
        self.payload = payload


async def _execute_step(
    db: AsyncSession, journal: RunJournal, node: dict[str, Any], state: dict[str, Any]
) -> Stream:
    fields = await journal.begin_step(node)
    yield _sse("step_start", fields)
    if node["type"] == "agent":
        detail = None
        async with aclosing(nodes_svc.iter_agent_node(db, data=node["data"], state=state)) as items:
            async for item in items:
                if item.get("kind") == "detail":
                    detail = item.get("detail")
                elif item.get("kind") == "sse":
                    event = str(item["event"])
                    payload = dict(item.get("payload") or {})
                    # tool 结果中的 isError 交给后续条件节点，顶层 error 才终止整次运行。
                    if event == "error":
                        raise _AgentError(payload)
                    yield _sse(event, {**payload, "runId": journal.public_id})
        if not isinstance(detail, dict):
            raise RuntimeError("智能体响应中断，未收到节点执行结果")
    else:
        detail = await nodes_svc.execute_node(db, node=node, state=state)
    await journal.finish_step(detail, state)
    yield _sse("step_end", {**fields, "status": "done", "detail": detail})


async def _failed_events(journal: RunJournal, exc: Exception) -> Stream:
    # 数据库异常可能带有 SQL 和原始参数，不把它们保存到详情或返回客户端。
    message = "工作流数据库操作失败" if isinstance(exc, SQLAlchemyError) else str(exc)
    with anyio.CancelScope(shield=True):
        saved = await journal.fail(message)
    payload = dict(exc.payload) if isinstance(exc, _AgentError) else {}
    fields = journal.step_fields
    if fields:
        payload["nodeId"] = fields["nodeId"]
        if saved:
            yield _sse("step_end", {**fields, "status": "failed", "detail": {"error": message}})
    if not saved:
        message = "工作流运行记录保存失败，请核对执行结果后再重试"
    yield _sse("error", {**payload, "msg": message, "runId": journal.public_id})


def _check_lock(renewal: asyncio.Task[None] | None) -> None:
    if renewal is not None and renewal.done():
        raise AppError(ErrorCode.CONFLICT, "会话生成锁已失效，请重新提问", status_code=409)


async def _stream_run(
    db: AsyncSession,
    run: WorkflowRun,
    graph: dict[str, Any],
    input_data: Any,
    session: ChatSession | None,
) -> Stream:
    # 聊天共用会话锁和续租机制。试运行不持有会话锁。
    sid = session.public_id if session else None
    scope = _session_scope(session_lock(sid, wait_seconds=1.0), sid) if sid else nullcontext()
    journal = None
    try:
        async with scope as renewal:
            journal = RunJournal(db, run)
            created_by = run.created_by
            await journal.create()
            state = await run_context.initial_state(
                input_data, session=session, created_by=created_by, run_id=journal.public_id
            )
            await journal.start(state)
            if session:
                _check_lock(renewal)
                await run_context.persist_user_turn(db, session=session, state=state, mode="fast")

            for node in _path(graph, state):
                _check_lock(renewal)
                async with aclosing(_execute_step(db, journal, node, state)) as events:
                    async for event in events:
                        _check_lock(renewal)
                        yield event
                        # 客户端消费较慢时，恢复执行前重新确认锁仍有效。
                        _check_lock(renewal)

            done = {
                "ok": True,
                "runId": journal.public_id,
                "status": "done",
                "output": state.get("output"),
                "outputImages": state.get("outputImages") or [],
                "layoutFiles": state.get("layoutFiles") or [],
            }
            if session:
                _check_lock(renewal)
                title = await run_context.persist_assistant_turn(
                    db, session=session, state=state, mode="fast"
                )
                done["sessionId"] = sid
                if title:
                    done["title"] = title
            await journal.finish()
        yield _sse("done", done)
    except (asyncio.CancelledError, GeneratorExit):
        # SSE 断开后不能再发送事件。AnyIO 会重复取消 await，保护数据库收尾。
        if journal is not None:
            with anyio.CancelScope(shield=True):
                await journal.fail("工作流已取消或连接已断开")
        raise
    except Exception as exc:
        if journal is None:
            # 获取会话锁失败时尚未创建运行记录，不能误报为提交失败。
            yield _sse("error", {"msg": exc.msg if isinstance(exc, AppError) else "获取会话锁失败"})
            return
        logger.exception("workflow failed run=%s", journal.public_id)
        async for event in _failed_events(journal, exc):
            yield event


async def prepare_run(
    db: AsyncSession,
    *,
    workflow_public_id: str,
    input_data: Any,
    use_draft: bool = False,
    created_by: int | None = None,
    trigger: str = "trial",
    session_id: str | None = None,
) -> Stream:
    """建立 SSE 响应前解析版本。预检和实际执行使用同一张图。"""
    workflow = await crud_svc.get_by_public_id(db, workflow_public_id)
    if not workflow.enabled:
        raise AppError(ErrorCode.VALIDATION, "workflow is disabled", status_code=422)

    chat_trigger = bool(session_id) or trigger == "chat"
    if chat_trigger:
        use_draft = False

    version = await crud_svc.resolve_run_version(db, workflow, use_draft=use_draft)
    graph = (
        version.graph_json
        if isinstance(version.graph_json, dict)
        else crud_svc.default_empty_graph()
    )
    graph = crud_svc.validate_graph(graph)
    session: ChatSession | None = None
    if session_id:
        if created_by is None:
            raise AppError(ErrorCode.UNAUTHORIZED, "login required", status_code=401)
        session = await sessions_svc.get_session_for_user(
            db,
            public_id=str(session_id).strip(),
            user_id=int(created_by),
            with_messages=False,
        )

    run = WorkflowRun(
        public_id=crud_svc.short_id(12),
        workflow_id=workflow.id,
        version_id=version.id,
        status="pending",
        trigger="chat" if session else trigger,
        input_json=input_data if isinstance(input_data, dict) else {"text": input_data},
        created_by=created_by,
    )
    return _stream_run(db, run, graph, input_data, session)


async def run_workflow(
    db: AsyncSession,
    *,
    workflow_public_id: str,
    input_data: Any,
    use_draft: bool = False,
    created_by: int | None = None,
    trigger: str = "trial",
    session_id: str | None = None,
) -> Stream:
    """兼容直接迭代的服务调用。HTTP 路由可提前 await prepare_run 完成校验。"""
    stream = await prepare_run(
        db,
        workflow_public_id=workflow_public_id,
        input_data=input_data,
        use_draft=use_draft,
        created_by=created_by,
        trigger=trigger,
        session_id=session_id,
    )
    async with aclosing(stream):
        async for event in stream:
            yield event
