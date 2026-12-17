"""将普通与融合生成结果登记到统一投标任务，负责版本选择、事务和审批约束。"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.services.bidgen import task_snapshot
from api.services.bidgen.task_snapshot import PreparedSnapshot
from api.services.bidgen.task_version import (
    check_evidence,
    confirm_version,
    purge_snapshot,
    read_snapshot,
    require_confirmation,
    snapshot_file,
    verify_files,
)
from api.services.tenders.record_access import find_record
from api.services.tenders.record_policy import (
    STATUS_PROCESSING,
    assert_editable,
    source_of,
    with_workflow,
)
from api.services.tenders.schema import BidBrief
from common.errors import AppError, ErrorCode
from db.models.tender import TenderRecord
from db.models.user import User

# 保留既有调用入口。记录审批直接使用 task_version，不再经过登记服务。
__all__ = [
    "assert_editable",
    "check_evidence",
    "confirm_version",
    "find_record",
    "lock_owner",
    "purge_snapshot",
    "read_snapshot",
    "register_result",
    "require_confirmation",
    "snapshot_file",
    "source_of",
    "verify_files",
    "with_workflow",
]


async def lock_owner(db, user_id: int) -> None:
    # 首次生成尚无记录时也要串行化，避免多进程重复创建 / 覆盖同一任务。
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())


async def _reuse_record(row: TenderRecord, user_id: int, task: dict) -> bool:
    """先核对归属。冻结版本不可覆盖，编制中的同版本仅在快照缺失时补登记。"""
    source = source_of(row)
    if row.user_id != user_id or source.get("taskId") != task["id"]:
        raise AppError(ErrorCode.FORBIDDEN, "任务来源不匹配", status_code=403)
    if row.status != STATUS_PROCESSING:
        return True
    if not task_snapshot.same_version(source, task["result"]):
        return False
    return await run_in_threadpool(task_snapshot.is_available, source)


def _primary_volume(task: dict, confirmed_brief: BidBrief | None) -> str:
    """融合原表可只有一份正式文件，普通任务必须同时生成商务卷和技术卷。"""
    fusion = confirmed_brief is not None and task.get("mode") == "fusion"
    required = {"full"} if fusion else {"business", "technical"}
    if not required.issubset(item["key"] for item in task["result"]["files"]):
        raise AppError(ErrorCode.VALIDATION, "商务或技术文件缺失，任务登记失败", status_code=422)
    return "full" if fusion else "business"


def _ordinary_brief(task: dict, profile: dict) -> BidBrief:
    tender = task["tender"]
    selection = task["selection"]
    return BidBrief(
        projectName=tender["projectName"],
        tenderer="、".join(tender["purchasers"]),
        tenderNo=tender["tenderNo"],
        bidDate=tender["bidDeadline"][:10],
        bidValidityDays=min(365, max(0, tender["validityDays"])),
        packageNo=selection["packageNo"],
        lotNo="、".join(selection["lotCodes"]),
        bidderName=profile["company"]["name"],
        legalPersonName=profile["legalRep"]["name"],
        generateBoth=True,
    )


def _record_brief(brief: BidBrief, task: dict, snapshot: PreparedSnapshot) -> dict:
    """融合任务沿用人工确认表单。每次新登记都重建版本信息，不能继承旧确认时间。"""
    data = brief.model_dump(mode="json")
    data["invitationId"] = snapshot.invitation_id
    result = task["result"]
    data["bidgen"] = {
        "taskId": task["id"],
        "snapshot": snapshot.name,
        "generatedAt": result["generatedAt"],
        "contentDigest": result.get("contentDigest", ""),
        "reviewItems": result.get("reviewItems", []),
    }
    return data


def _apply_record(
    row: TenderRecord, task: dict, brief: dict, snapshot: PreparedSnapshot, primary_key: str
) -> None:
    by_key = {item["key"]: item for item in snapshot.files}
    primary = by_key[primary_key]
    technical = by_key.get("technical", {})
    deadline = task["fusionInput"]["deadline"] if primary_key == "full" else brief["bidDate"]
    row.project_name = brief["projectName"][:256]
    row.tenderer = brief["tenderer"][:256]
    row.deadline = deadline[:16]
    row.legal_person_name = brief["legalPersonName"][:64]
    row.docx_file = primary["stored"]
    row.download_name = primary["name"][:256]
    row.tech_docx_file = technical.get("stored", "")
    row.tech_download_name = technical.get("name", "")[:256]
    row.brief_json = brief
    row.warnings = list(task["tender"].get("warnings", []))


async def register_result(
    db: AsyncSession,
    service,
    task: dict,
    user: User,
    *,
    row: TenderRecord | None = None,
    staged: Path | None = None,
    confirmed_brief: BidBrief | None = None,
) -> dict:
    """锁定任务，准备新文件，提交记录。提交前只回收新文件，提交后才清理旧版本。"""
    from api.services.tenders.qa import unlink_qa_report

    if not task.get("result"):
        return task
    await lock_owner(db, user.id)
    if row is None:
        row = await find_record(db, task["id"], lock=True)
    if row is not None and await _reuse_record(row, user.id, task):
        return with_workflow(task, row)

    primary_key = _primary_volume(task, confirmed_brief)
    previous = source_of(row) if row is not None else None
    brief = confirmed_brief
    if brief is None:
        brief = _ordinary_brief(task, await run_in_threadpool(service.profiles.load))
    if row is None:
        row = TenderRecord(
            public_id=task["id"],
            user_id=user.id,
            username=user.username or "",
            status=STATUS_PROCESSING,
            current_step="",
            project_type="",
        )

    with ExitStack() as pending:
        try:
            snapshot = await run_in_threadpool(
                task_snapshot.prepare_snapshot, service, task, staged, pending
            )
            data = _record_brief(brief, task, snapshot)
            _apply_record(row, task, data, snapshot, primary_key)
            if previous is None:
                db.add(row)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        # 从这里开始数据库已引用新文件，旧文件即使被占用也不能回滚新版本。
        pending.pop_all()

    unlink_qa_report(task["id"])
    if previous:
        await run_in_threadpool(task_snapshot.discard_snapshot, previous)
    return with_workflow(task, row)
