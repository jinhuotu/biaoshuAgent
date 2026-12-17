"""已登记任务的版本操作。审批和登记共用文件校验，调用方决定何时提交。"""

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from api.services.bidgen import task_snapshot
from api.services.tenders.record_policy import source_of
from common.errors import AppError, ErrorCode
from db.models.tender import TenderRecord


def read_snapshot(row: TenderRecord) -> dict:
    return task_snapshot.read_manifest(source_of(row))


def snapshot_file(row: TenderRecord, file_name: str) -> Path:
    for item in read_snapshot(row)["files"]:
        if item["name"] == file_name:
            return task_snapshot.stored_file(item)
    raise AppError(ErrorCode.NOT_FOUND, "任务文件不存在", status_code=404)


def purge_snapshot(row: TenderRecord, *, remove_source: bool = False) -> None:
    source = source_of(row)
    if not source:
        return
    task_snapshot.discard_snapshot(source)
    if remove_source:
        from api.services.bidgen.service import BidGenService, TaskNotFound
        from common.config import get_settings

        try:
            BidGenService(get_settings().storage_root, row.user_id).delete_task(source["taskId"])
        except TaskNotFound:
            pass


def verify_files(row: TenderRecord) -> None:
    """只读取一次清单，逐项核对文件内容，避免跨版本混读。"""
    for item in read_snapshot(row)["files"]:
        path = task_snapshot.stored_file(item)
        if task_snapshot.file_digest(path) != item["sha256"]:
            raise AppError(
                ErrorCode.VALIDATION, "当前文件已变化，请重新生成、检查并确认版本", status_code=422
            )


def confirm_version(row: TenderRecord) -> None:
    verify_files(row)
    brief = deepcopy(row.brief_json or {})
    brief["bidgen"]["confirmedAt"] = datetime.now(UTC).isoformat()
    row.brief_json = brief


def require_confirmation(row: TenderRecord) -> None:
    source = source_of(row)
    if not source:
        return
    if not source.get("confirmedAt"):
        raise AppError(
            ErrorCode.VALIDATION,
            "请先回到新版编制页检查文件并确认当前版本，再提交审批",
            status_code=422,
        )
    verify_files(row)


def check_evidence(row: TenderRecord, *, final: bool = False) -> None:
    source = source_of(row)
    if not source:
        return
    for item in source.get("reviewItems", []):
        if item.get("evidenceLevel") in {"L0", "L1"}:
            continue
        if final or "※" in item.get("name", ""):
            raise AppError(
                ErrorCode.VALIDATION,
                f"参数“{item.get('name', '')}”缺少 L0/L1 证据，请补齐真实报告或产品主数据后再提交",
                status_code=422,
            )


def validate_for_approval(row: TenderRecord, *, final: bool = False) -> None:
    """先验证当前版本和文件，再审查证据。提交时检查关键项，终审和交付时检查全部。"""
    require_confirmation(row)
    check_evidence(row, final=final)


def revoke_confirmation(row: TenderRecord) -> None:
    """驳回只撤销确认时间。替换 JSON 对象，确保 ORM 可以检测到变更。"""
    source = source_of(row)
    if source:
        brief = dict(row.brief_json or {})
        brief["bidgen"] = {k: v for k, v in source.items() if k != "confirmedAt"}
        row.brief_json = brief
