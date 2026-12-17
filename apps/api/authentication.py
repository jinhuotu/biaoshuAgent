"""HTTP 凭据读取与身份校验。中间件、独立路由和刷新入口共用同一套规则。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from starlette.requests import Request

from common.errors import AppError, ErrorCode
from common.security import decode_token


def _query_token_allowed(path: str) -> bool:
    """<img>/<video src> 无法带头，仅允许这些路径用 ?access_token=。"""
    p = path or ""
    if "/tenders/library/files/" in p:
        return True
    # 知识库原件流式播放：.../documents/{id}/file
    if "/knowledge/documents/" in p and p.rstrip("/").endswith("/file"):
        return True
    return False


def access_token_from_request(request: Request) -> str:
    token = access_token_from_headers(request.headers)
    if token:
        return token
    if not _query_token_allowed(request.url.path):
        return ""
    return (request.query_params.get("access_token") or "").strip()


def _first_header(headers: Mapping[str, object], name: str) -> str:
    """兼容 Starlette Headers 与使用小写键或多值的普通映射。"""
    value = headers.get(name) or headers.get(name.lower())
    if isinstance(value, list | tuple):
        value = value[0] if value else ""
    return str(value or "")


def access_token_from_headers(headers: Mapping[str, object]) -> str:
    """优先使用 Bearer。代理未传递 Authorization 时使用 X-Access-Token。"""
    auth = _first_header(headers, "Authorization")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return _first_header(headers, "X-Access-Token").strip()


def token_subject(token: str, *, expected: Literal["access", "refresh"]) -> str:
    """只接受当前入口对应的令牌类型，角色和启用状态留给用户查询。"""
    if not token and expected == "access":
        raise AppError(ErrorCode.UNAUTHORIZED, "missing access token", status_code=401)
    try:
        payload = decode_token(token)
    except ValueError as exc:
        raise AppError(
            ErrorCode.UNAUTHORIZED, f"invalid {expected} token", status_code=401
        ) from exc
    if payload.get("type") != expected:
        raise AppError(ErrorCode.UNAUTHORIZED, f"token type must be {expected}", status_code=401)
    username = str(payload.get("sub") or "").strip()
    if not username:
        raise AppError(ErrorCode.UNAUTHORIZED, "invalid token subject", status_code=401)
    return username


def access_subject(request: Request) -> str:
    return token_subject(access_token_from_request(request), expected="access")
