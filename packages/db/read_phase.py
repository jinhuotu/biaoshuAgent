"""请求在等待外部服务前，可以主动结束已确认只读的隐式事务。"""

from dataclasses import dataclass
from typing import Any
from weakref import ReferenceType, ref

from sqlalchemy import Select, event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction, SessionTransactionOrigin

_READ_TX = "db.request_read_transaction"


@dataclass
class _ReadPhase:
    # Connection 监听器不能反向持有整个 Session 和它的 ORM 对象。
    transaction: ReferenceType[SessionTransaction]
    queried: bool = False
    blocked: bool = False

    def observe(
        self,
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        # flush 后 ORM 的 new/dirty 可能已经清空。一旦发生写入，后续查询不能重置标记。
        if self.blocked:
            return
        compiled = context.compiled
        query = compiled.statement if compiled is not None else None
        # 无法确认的 SQL、带锁查询、CTE 和写入都留给原业务边界处理。
        if (
            not isinstance(query, Select)
            or getattr(query, "_for_update_arg", None) is not None
            or not statement.startswith("SELECT ")
        ):
            self.blocked = True
        else:
            self.queried = True


def track_request_reads(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    """仅监听本请求借出的 SQLAlchemy Connection，不把状态留在连接池中。"""
    previous = session.info.get(_READ_TX)
    if transaction.origin is not SessionTransactionOrigin.AUTOBEGIN:
        session.info.pop(_READ_TX, None)
        return
    if previous and previous.transaction() is transaction:
        # 同一事务跨多个数据库时，无法仅凭一条连接判断整个事务。
        previous.blocked = True
        return
    phase = _ReadPhase(ref(transaction))
    session.info[_READ_TX] = phase
    event.listen(connection, "before_cursor_execute", phase.observe)


async def release_read_connection(db: AsyncSession) -> bool:
    """只在已知的外部等待点调用。显式事务、外部会话和未提交的写入不受影响。"""
    if not isinstance(db, AsyncSession) or not isinstance(db.bind, AsyncEngine):
        return False
    session = db.sync_session
    phase = session.info.get(_READ_TX)
    transaction = session.get_transaction()
    if (
        not phase
        or transaction is None
        or phase.transaction() is not transaction
        or not phase.queried
        or phase.blocked
        or session.expire_on_commit
        or not session.is_active
        or session.in_nested_transaction()
        or session.new
        or session.dirty
        or session.deleted
    ):
        return False

    # expire_on_commit=False 保留已加载的用户和会话属性。rollback 会使这些属性过期，
    # 在异步流中直接读取时会触发隐式 SQL 和 MissingGreenlet。
    await db.commit()
    return True
