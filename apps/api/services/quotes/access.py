"""报价权限。菜单控制入口，记录归属和成本字段可见性分别判断。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from api.services.permissions import user_is_admin
from common.errors import AppError, ErrorCode

if TYPE_CHECKING:
    from db.models.quote import QuoteRecord
    from db.models.user import User


def authorize_record(row: QuoteRecord, user: User, *, admin: bool | None = None) -> bool:
    """核对归属并返回本次可用的管理员权限。旧调用传入的标记只能收窄权限。"""
    privileged = user_is_admin(user) and (admin is None or admin)
    if not privileged and int(row.user_id) != int(user.id):
        raise AppError(ErrorCode.FORBIDDEN, "只能操作本人的报价记录", status_code=403)
    return privileged


def can_see_cost(user: User | None) -> bool:
    return user is not None and user_is_admin(user)


def redact_lines(lines: list) -> list:
    out = []
    for row in lines:
        if not isinstance(row, dict):
            out.append(row)
            continue
        item = dict(row)
        item["costPrice"] = 0
        item.pop("costAmount", None)
        out.append(item)
    return out


def redact_summary(summary: dict) -> dict:
    """只复制可展示的字段。过滤结果为空也不能回退到原始成本数据。"""
    hidden = {
        "materialCost",
        "laborCost",
        "measureFee",
        "manageFee",
        "costExTax",
        "costIncTax",
        "profit",
    }
    return {key: value for key, value in summary.items() if key not in hidden}
