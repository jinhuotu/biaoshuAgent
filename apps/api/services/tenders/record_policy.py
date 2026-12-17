"""投标记录的状态、来源和权限规则。只读取传入的对象，不访问数据库或磁盘。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from common.errors import AppError, ErrorCode

if TYPE_CHECKING:
    from db.models.tender import TenderRecord
    from db.models.user import User

STATUS_DRAFT = "draft"
STATUS_PROCESSING = "processing"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_SUBMITTED = "submitted"
STATUS_WON = "won"
STATUS_LOST = "lost"
TASK_STATUSES = frozenset(
    {
        STATUS_PROCESSING,
        STATUS_PENDING,
        STATUS_APPROVED,
        STATUS_SUBMITTED,
        STATUS_WON,
        STATUS_LOST,
    }
)
LOCKED_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_APPROVED, STATUS_SUBMITTED, STATUS_WON, STATUS_LOST}
)


def workflow_locked(status: str | None) -> bool:
    return (status or STATUS_PROCESSING) in LOCKED_STATUSES


def source_of(row: TenderRecord) -> dict:
    """普通记录没有新版任务来源，不能据此触发快照检查或清理。"""
    brief = row.brief_json if isinstance(row.brief_json, dict) else {}
    value = brief.get("bidgen")
    return value if isinstance(value, dict) else {}


def assert_owner_or_admin(row: TenderRecord, user: User, *, admin: bool) -> None:
    if admin:
        return
    if int(row.user_id) != int(user.id):
        raise AppError(ErrorCode.FORBIDDEN, "只能操作本人的投标任务", status_code=403)


def assert_editable(row: TenderRecord | None) -> None:
    """新版任务只允许新建或覆盖编制中记录。未锁定的旧草稿也不能覆盖。"""
    if row is not None and row.status != STATUS_PROCESSING:
        raise AppError(
            ErrorCode.VALIDATION, "审批中或已定稿的任务不可重新生成，请先驳回", status_code=422
        )


def with_workflow(task: dict, row: TenderRecord | None) -> dict:
    return {
        **task,
        "recordId": row.public_id if row is not None else None,
        "workflowStatus": row.status if row is not None else None,
        "workflowLocked": workflow_locked(row.status) if row is not None else False,
        "versionConfirmed": bool(source_of(row).get("confirmedAt")) if row is not None else False,
    }
