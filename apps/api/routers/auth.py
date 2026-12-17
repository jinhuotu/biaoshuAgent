"""认证路由：登录 / 刷新 / 当前用户。"""

from fastapi import APIRouter, Request

from api.authentication import token_subject
from api.deps import CurrentUser, DbSession
from api.schemas.auth import LoginRequest, RefreshRequest, TokenPair, UserInfo
from api.services import audit as audit_svc
from api.services import menus as menus_svc
from api.services import users as users_svc
from common.errors import AppError, ErrorCode
from common.response import ok
from common.security import (
    create_access_token,
    create_refresh_token,
    verify_password,
)
from db.models.user import User
from db.session import release_read_connection

router = APIRouter(prefix="/auth", tags=["auth"])


async def _user_info(db, user: User) -> UserInfo:
    return UserInfo(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        email=user.email,
        phone=user.phone,
        is_superuser=user.is_superuser,
        roles=[r.code for r in user.roles],
        menus=await menus_svc.resolve_menus_with_acl(db, user),
    )


@router.post("/login")
async def login(body: LoginRequest, request: Request, db: DbSession) -> dict:
    ip = audit_svc.client_ip(request)
    ua = audit_svc.user_agent(request)
    user = await users_svc.find_user_by_username(db, body.username)
    if user is None or not verify_password(body.password, user.hashed_password):
        # 登录审计需要独立提交。先释放查询连接，避免并发失败登录各自占用两条连接。
        await release_read_connection(db)
        await audit_svc.record_login(
            username=body.username,
            success=False,
            reason="invalid_credentials",
            ip=ip,
            user_agent_str=ua,
            user_id=user.id if user is not None else None,
        )
        raise AppError(ErrorCode.UNAUTHORIZED, "invalid username or password", status_code=401)
    if not user.is_active:
        await release_read_connection(db)
        await audit_svc.record_login(
            username=user.username,
            success=False,
            reason="inactive",
            ip=ip,
            user_agent_str=ua,
            user_id=user.id,
        )
        raise AppError(ErrorCode.FORBIDDEN, "user is inactive", status_code=403)

    await users_svc.touch_last_login(db, user)
    await audit_svc.record_login(
        username=user.username,
        success=True,
        reason="ok",
        ip=ip,
        user_agent_str=ua,
        user_id=user.id,
    )

    tokens = TokenPair(
        access_token=create_access_token(user.username),
        refresh_token=create_refresh_token(user.username),
    )
    return ok({**tokens.model_dump(), "user": (await _user_info(db, user)).model_dump()})


@router.post("/refresh")
async def refresh(body: RefreshRequest) -> dict:
    subject = token_subject(body.refresh_token, expected="refresh")
    tokens = TokenPair(
        access_token=create_access_token(subject),
        refresh_token=create_refresh_token(subject),
    )
    return ok(tokens.model_dump())


@router.get("/me")
async def me(user: CurrentUser, db: DbSession) -> dict:
    return ok((await _user_info(db, user)).model_dump())
