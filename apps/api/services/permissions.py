"""公共角色判断。使用数据库已加载的用户和角色，不读取请求或令牌声明。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from db.models.user import User

ADMIN_ROLE_CODE = "admin"


def user_is_superuser(user: User) -> bool:
    """超级管理员标识独立于角色，修改审批流程等操作只检查此标识。"""
    return bool(getattr(user, "is_superuser", False))


def user_is_admin(user: User) -> bool:
    """管理员包含超级管理员和持有精确 admin 角色编码的用户。"""
    return user_is_superuser(user) or any(
        getattr(role, "code", None) == ADMIN_ROLE_CODE for role in (user.roles or [])
    )


def user_role_codes(user: User) -> set[str]:
    codes: set[str] = set()
    for role in user.roles or []:
        code = str(getattr(role, "code", "") or "")
        if code:
            codes.add(code)
    return codes
