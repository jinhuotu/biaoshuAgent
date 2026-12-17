"""投标记录查询。事务结束和记录变更均由上层调用方负责。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.tenders.record_policy import source_of
from common.errors import AppError, ErrorCode
from db.models.tender import TenderRecord


async def find_record(db: AsyncSession, task_id: str, *, lock: bool = False) -> TenderRecord | None:
    """登记前允许记录不存在。加锁后刷新会话缓存，避免沿用等待前的版本。"""
    stmt = select(TenderRecord).where(TenderRecord.public_id == task_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_record_row(db: AsyncSession, public_id: str) -> TenderRecord:
    """普通记录保持单次查询。新版记录与重新登记共用行锁，锁定前也可能被删除。"""
    pid = (public_id or "").strip()
    if not pid:
        raise AppError(ErrorCode.BAD_REQUEST, "missing record id", status_code=400)
    row = await find_record(db, pid)
    if row is not None and source_of(row):
        row = await find_record(db, pid, lock=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "tender record not found", status_code=404)
    return row
