"""知识库文件入库：进程内串行 worker + 持久化任务表。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.knowledge.video_contract import ERR_ASR_TIMEOUT, KIND_VIDEO, is_video_ext
from common.config import get_settings
from common.errors import AppError, ErrorCode
from common.times import to_epoch_ms
from db.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeIngestTask
from db.session import AsyncSessionLocal

logger = logging.getLogger("api.kb.queue")

_wakeup: asyncio.Event | None = None
_worker_task: asyncio.Task | None = None
_watchdog_task: asyncio.Task | None = None


def _parse_timeout_seconds() -> int:
    return max(60, int(get_settings().kb_parse_timeout_seconds))


def _timeout_policy(doc: KnowledgeDocument | None) -> tuple[int, str]:
    """执行、巡检和启动恢复使用同一个超时标准，视频转写可单独配置更长时间。"""
    limit = _parse_timeout_seconds()
    if doc and (
        getattr(doc, "kind", None) == KIND_VIDEO or is_video_ext(getattr(doc, "file_type", None))
    ):
        return max(limit, int(get_settings().kb_video_asr_timeout_seconds)), ERR_ASR_TIMEOUT
    return limit, f"解析超时（超过 {limit} 秒），请重试"


def _finish(task: KnowledgeIngestTask, error: str | None = None) -> None:
    task.status = "failed" if error else "succeeded"
    task.progress = 100
    task.error_msg = error
    task.finished_at = datetime.now(UTC)


def _fail(task: KnowledgeIngestTask, doc: KnowledgeDocument | None, message: str) -> None:
    msg = (message or "解析失败")[:500]
    _finish(task, msg)
    if doc is not None and doc.status == "parsing":
        doc.status = "failed"
        doc.error_msg = msg


def _event() -> asyncio.Event:
    global _wakeup
    if _wakeup is None:
        _wakeup = asyncio.Event()
    return _wakeup


def notify_ingest_worker() -> None:
    try:
        _event().set()
    except RuntimeError:
        pass


def short_task_id(n: int = 12) -> str:
    import secrets

    return secrets.token_hex(n)[:n]


def to_task_item(
    row: KnowledgeIngestTask,
    *,
    base_id: str | None = None,
    doc_id: str | None = None,
    doc_name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": row.public_id,
        "baseId": base_id,
        "docId": doc_id,
        "docName": doc_name,
        "status": row.status,
        "progress": int(row.progress or 0),
        "errorMsg": row.error_msg,
        "createdAt": to_epoch_ms(row.created_at),
        "startedAt": to_epoch_ms(row.started_at) if row.started_at else 0,
        "finishedAt": to_epoch_ms(row.finished_at) if row.finished_at else 0,
    }


def stage_ingest_task(
    db: AsyncSession,
    *,
    base: KnowledgeBase,
    doc: KnowledgeDocument,
    force_reextract: bool = False,
) -> KnowledgeIngestTask:
    row = KnowledgeIngestTask(
        public_id=short_task_id(12),
        base_id=base.id,
        document_id=doc.id,
        status="queued",
        progress=0,
        force_reextract=bool(force_reextract),
    )
    db.add(row)
    return row


async def enqueue_ingest_task(
    db: AsyncSession,
    *,
    base: KnowledgeBase,
    doc: KnowledgeDocument,
    force_reextract: bool = False,
) -> KnowledgeIngestTask:
    try:
        row = stage_ingest_task(db, base=base, doc=doc, force_reextract=force_reextract)
        await db.commit()
    except (Exception, asyncio.CancelledError):
        # 调用方可能继续使用当前会话，不能让未成功入队的 parsing 状态被下次提交。
        await db.rollback()
        raise
    notify_ingest_worker()
    return row


async def list_ingest_tasks(
    db: AsyncSession, *, base_public_id: str, limit: int = 40
) -> list[dict[str, Any]]:
    from api.services.knowledge.bases import get_base_by_public_id

    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeIngestTask)
        .where(KnowledgeIngestTask.base_id == base.id)
        .where(KnowledgeIngestTask.status != "cancelled")
        .order_by(KnowledgeIngestTask.created_at.desc())
        .limit(max(1, min(limit, 100)))
    )
    rows = list(result.scalars().all())
    doc_ids = {r.document_id for r in rows}
    names: dict[int, str] = {}
    pids: dict[int, str] = {}
    if doc_ids:
        docs = await db.execute(
            select(KnowledgeDocument.id, KnowledgeDocument.public_id, KnowledgeDocument.name).where(
                KnowledgeDocument.id.in_(doc_ids)
            )
        )
        for did, pid, name in docs.all():
            names[int(did)] = str(name)
            pids[int(did)] = str(pid)
    return [
        to_task_item(
            row,
            base_id=base.public_id,
            doc_id=pids.get(row.document_id),
            doc_name=names.get(row.document_id),
        )
        for row in rows
    ]


async def cancel_ingest_task(
    db: AsyncSession, *, base_public_id: str, task_public_id: str
) -> dict[str, Any]:
    from api.services.knowledge.bases import get_base_by_public_id

    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeIngestTask)
        .where(
            KnowledgeIngestTask.public_id == task_public_id,
            KnowledgeIngestTask.base_id == base.id,
        )
        .with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "ingest task not found", status_code=404)
    if row.status not in {"queued"}:
        raise AppError(ErrorCode.CONFLICT, "只能取消排队中的任务", status_code=409)
    row.status = "cancelled"
    row.finished_at = datetime.now(UTC)
    doc = await db.get(KnowledgeDocument, row.document_id)
    if doc is not None and doc.status == "parsing":
        doc.status = "failed"
        doc.error_msg = "已取消入库"
    await db.delete(row)
    await db.commit()
    return {"id": task_public_id, "cancelled": True}


async def _scan_running(db: AsyncSession, *, restart: bool) -> int:
    now = datetime.now(UTC)
    result = await db.execute(
        select(KnowledgeIngestTask).where(KnowledgeIngestTask.status == "running").with_for_update()
    )
    failed = 0
    for task in result.scalars().all():
        started = task.started_at or task.created_at
        # SQLite 和 MySQL 可能返回不带时区的时间。任务开始时间由服务统一写为 UTC。
        if started and started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        doc = await db.get(KnowledgeDocument, task.document_id)
        limit, message = _timeout_policy(doc)
        if started and started < now - timedelta(seconds=limit):
            _fail(task, doc, message)
            failed += 1
        elif restart:
            task.status = "queued"
            task.progress = 0
            task.started_at = None
            task.updated_at = now
    return failed


async def fail_timed_out_ingest_tasks() -> int:
    """巡检只结束已超时的任务，不打断仍在处理的视频。"""
    async with AsyncSessionLocal() as db:
        failed = await _scan_running(db, restart=False)
        if failed:
            await db.commit()
            logger.warning("ingest timed-out tasks marked failed count=%s", failed)
        return failed


async def reclaim_stale_tasks() -> int:
    """启动时收回未超时的任务，标记没有任务的孤立解析记录。"""
    async with AsyncSessionLocal() as db:
        failed = await _scan_running(db, restart=True)
        # 项目会话关闭了 autoflush。先写入本轮状态，避免把超时原因覆盖成一般中断。
        await db.flush()
        active = select(KnowledgeIngestTask.document_id).where(
            KnowledgeIngestTask.status.in_(("queued", "running"))
        )
        orphans = await db.scalars(
            select(KnowledgeDocument).where(
                KnowledgeDocument.status == "parsing", KnowledgeDocument.id.not_in(active)
            )
        )
        for doc in orphans:
            doc.status = "failed"
            doc.error_msg = "解析中断（服务重启或处理中断），请重试"
            failed += 1
        await db.commit()
        logger.info("ingest reclaim running→queued; stale parsing failed=%s", failed)
        return failed


async def _claim_next(db: AsyncSession) -> KnowledgeIngestTask | None:
    task_id = await db.scalar(
        select(KnowledgeIngestTask.id)
        .where(KnowledgeIngestTask.status == "queued")
        .order_by(KnowledgeIngestTask.id.asc())
        .limit(1)
    )
    if task_id is None:
        return None
    # 多个进程可能读到同一条队首记录。只有成功从 queued 改为 running 的进程可执行。
    result = await db.execute(
        update(KnowledgeIngestTask)
        .where(KnowledgeIngestTask.id == task_id, KnowledgeIngestTask.status == "queued")
        .values(status="running", started_at=datetime.now(UTC), progress=5)
    )
    if not isinstance(result, CursorResult) or result.rowcount != 1:
        await db.rollback()
        return None
    await db.commit()
    return await db.get(KnowledgeIngestTask, task_id, populate_existing=True)


async def _running_task(db: AsyncSession, task_id: int) -> KnowledgeIngestTask | None:
    """提交前加锁复核，避免迟到的回调覆盖巡检或取消产生的终态。"""
    result = await db.execute(
        select(KnowledgeIngestTask)
        .where(KnowledgeIngestTask.id == task_id, KnowledgeIngestTask.status == "running")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _record_failure(task_id: int, message: str) -> None:
    # 解析阶段的事务可能已经失效，使用新事务一起结束任务和文档。
    async with AsyncSessionLocal() as db:
        row = await _running_task(db, task_id)
        if row is None:
            return
        doc = await db.get(KnowledgeDocument, row.document_id)
        _fail(row, doc, message)
        await db.commit()


async def _run_claimed(task: KnowledgeIngestTask) -> None:
    from api.services.knowledge.ingest import process_document

    timeout_message = "解析超时，请重试"
    try:
        async with AsyncSessionLocal() as db:
            row = await _running_task(db, task.id)
            if row is None:
                return
            doc = await db.get(KnowledgeDocument, row.document_id)
            if doc is None:
                _fail(row, None, "文档已删除")
                await db.commit()
                return
            timeout, timeout_message = _timeout_policy(doc)
            force = bool(row.force_reextract)
            row.progress = 20
            await db.commit()
            await db.refresh(doc)
            await asyncio.wait_for(
                process_document(db, doc, force_reextract=force), timeout=timeout
            )
            # 解析成功（含正文可用、向量待补）与任务成功在同一事务提交。
            # 如果巡检已经判为超时，关闭会话时回滚未提交的文档修改。
            row = await _running_task(db, task.id)
            if row is None:
                return
            _finish(row)
            await db.commit()
    except TimeoutError:
        logger.warning("ingest timeout id=%s", task.public_id)
        await _record_failure(task.id, timeout_message)
    except Exception as exc:
        logger.exception("ingest task failed id=%s", task.public_id)
        message = exc.msg if isinstance(exc, AppError) else str(exc)
        await _record_failure(task.id, message)


async def _ingest_timeout_watchdog() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await fail_timed_out_ingest_tasks()
        except asyncio.CancelledError:
            logger.info("kb ingest timeout watchdog cancelled")
            raise
        except Exception:  # noqa: BLE001
            logger.exception("kb ingest timeout watchdog error")


async def run_ingest_worker() -> None:
    logger.info("kb ingest worker started")
    ev = _event()
    idle_delays = (2.0, 5.0, 15.0)
    idle_index = 0
    while True:
        try:
            # Clear before querying: an enqueue notification during the query
            # must survive until wait(), including the empty-query race.
            ev.clear()
            async with AsyncSessionLocal() as db:
                claimed = await _claim_next(db)
            if claimed is None:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=idle_delays[idle_index])
                except TimeoutError:
                    idle_index = min(idle_index + 1, len(idle_delays) - 1)
                    continue
                idle_index = 0
                continue
            idle_index = 0
            await _run_claimed(claimed)
        except asyncio.CancelledError:
            logger.info("kb ingest worker cancelled")
            raise
        except Exception:  # noqa: BLE001
            logger.exception("kb ingest worker loop error")
            await asyncio.sleep(1.0)


def start_ingest_worker() -> None:
    global _worker_task, _watchdog_task
    if _worker_task is not None and not _worker_task.done():
        return
    _worker_task = asyncio.create_task(run_ingest_worker(), name="kb-ingest-worker")
    if _watchdog_task is None or _watchdog_task.done():
        _watchdog_task = asyncio.create_task(
            _ingest_timeout_watchdog(),
            name="kb-ingest-timeout-watchdog",
        )
