"""工作流运行记录。每个状态先提交，再由 runner 通知客户端。"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import CursorResult, update
from sqlalchemy.ext.asyncio import AsyncSession

from common.logging import get_logger
from db.models.workflow import WorkflowRun, WorkflowRunStep

logger = get_logger(__name__)


def _compact_images(images: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(images, list):
        return out
    for item in images:
        if not isinstance(item, dict):
            continue
        mime = str(item.get("mimeType") or "image/jpeg")
        url = str(item.get("dataUrl") or "")
        row: dict[str, Any] = {"mimeType": mime, "approxBytes": max(0, (len(url) * 3) // 4)}
        key = str(item.get("fileKey") or "").strip()
        if key:
            row["fileKey"] = key
        out.append(row)
    return out


def _snapshot(state: dict[str, Any]) -> dict[str, Any]:
    # 节点共享并原地修改 vars、refs 等容器。失败时只保留上一成功步骤的值。
    return deepcopy(
        {
            "output": state.get("output"),
            "query": state.get("query"),
            "context": state.get("context"),
            "refs": state.get("refs"),
            "lastToolResult": state.get("lastToolResult"),
            "vars": state.get("vars"),
            "visionText": state.get("visionText"),
            "lastSavedPath": state.get("lastSavedPath"),
            "lastCondition": state.get("lastCondition"),
            "layoutKind": (
                (state.get("layout") or {}).get("kind")
                if isinstance(state.get("layout"), dict)
                else None
            ),
            "outputImages": _compact_images(state.get("outputImages")),
            "imageCount": len(state.get("images") or []),
        }
    )


class RunJournal:
    """跟踪同一条串行路径。回滚会使 ORM 属性过期，异常路径仅使用已保存的标识。"""

    def __init__(self, db: AsyncSession, run: WorkflowRun) -> None:
        self.db = db
        self.run = run
        self.public_id = run.public_id
        self._run_id: int | None = None
        self._step: WorkflowRunStep | None = None
        self.step_fields: dict[str, Any] | None = None
        self._snapshot: dict[str, Any] | None = None
        self.finished = False

    async def create(self) -> None:
        self.db.add(self.run)
        await self.db.flush()
        self._run_id = self.run.id
        await self.db.commit()

    async def start(self, state: dict[str, Any]) -> None:
        self._snapshot = _snapshot(state)
        self.run.status = "running"
        self.run.started_at = datetime.now(UTC)
        await self.db.commit()

    async def begin_step(self, node: dict[str, Any]) -> dict[str, Any]:
        step = WorkflowRunStep(
            run_id=self._run_id,
            node_id=node["id"],
            node_type=node["type"],
            status="running",
            started_at=datetime.now(UTC),
        )
        self.db.add(step)
        await self.db.flush()
        fields = {
            "runId": self.public_id,
            "nodeId": node["id"],
            "nodeType": node["type"],
            "stepId": step.id,
        }
        await self.db.commit()
        self._step = step
        self.step_fields = fields
        return fields

    async def finish_step(self, detail: dict[str, Any], state: dict[str, Any]) -> None:
        assert self._step is not None
        snapshot = _snapshot(state)
        self._step.status = "done"
        self._step.detail_json = detail
        self._step.finished_at = datetime.now(UTC)
        await self.db.commit()
        self._snapshot = snapshot
        self._step = None
        self.step_fields = None

    async def finish(self) -> None:
        self.run.status = "done"
        self.run.finished_at = datetime.now(UTC)
        self.run.output_json = self._snapshot
        await self.db.commit()
        self.finished = True

    async def fail(self, message: str) -> bool:
        """回滚节点未提交的写入，再用同一事务结束运行和仍在执行的步骤。"""
        if self.finished:
            return True
        try:
            await self.db.rollback()
            if self._run_id is None:
                return False
            now = datetime.now(UTC)
            # 断线也可能发生在步骤提交后、step_start 发送前。按运行 ID 收尾，
            # 只处理未完成的记录，保留已成功的步骤及其详情。
            await self.db.execute(
                update(WorkflowRunStep)
                .where(WorkflowRunStep.run_id == self._run_id, WorkflowRunStep.status == "running")
                .values(status="failed", detail_json={"error": message}, finished_at=now)
            )
            result = await self.db.execute(
                update(WorkflowRun)
                .where(
                    WorkflowRun.id == self._run_id, WorkflowRun.status.in_(("pending", "running"))
                )
                .values(
                    status="failed",
                    error_msg=message[:512],
                    finished_at=now,
                    output_json=self._snapshot,
                )
            )
            await self.db.commit()
            self.finished = isinstance(result, CursorResult) and result.rowcount == 1
        except Exception:
            logger.exception("workflow failure write failed run=%s", self.public_id)
            try:
                await self.db.rollback()
            except Exception:
                logger.exception("workflow rollback failed run=%s", self.public_id)
        return self.finished
