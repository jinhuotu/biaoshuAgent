"""依赖注入：数据库 Session、当前登录用户、管理员校验。"""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.authentication import access_subject
from api.services.permissions import user_is_admin, user_is_superuser
from api.services.users import find_user_by_username
from common.errors import AppError, ErrorCode
from db.models.user import User
from db.session import get_db

DbSession = Annotated[AsyncSession, Depends(get_db)]


async def get_current_user(
    request: Request,
    db: DbSession,
) -> User:
    """优先复用中间件已验证的用户名。单独挂载路由时仍执行完整的令牌检查。"""
    username = str(getattr(request.state, "jwt_sub", "") or "").strip()
    if not username:
        username = access_subject(request)
    user = await find_user_by_username(db, username)
    if user is None or not user.is_active:
        raise AppError(ErrorCode.UNAUTHORIZED, "user not found or inactive", status_code=401)
    return user


async def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if not user_is_admin(user):
        raise AppError(ErrorCode.FORBIDDEN, "admin only", status_code=403)
    return user


async def require_superuser(user: Annotated[User, Depends(get_current_user)]) -> User:
    if not user_is_superuser(user):
        raise AppError(ErrorCode.FORBIDDEN, "仅超级管理员可修改审批流程", status_code=403)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
SuperuserUser = Annotated[User, Depends(require_superuser)]


async def get_request_id(request: Request) -> str:
    """与响应头和日志共用已校验的编号。"""
    return str(getattr(request.state, "request_id", ""))
