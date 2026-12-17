"""全局 JWT 校验：白名单外请求必须带有效 access token。

纯 ASGI 中间件（不用 BaseHTTPMiddleware），避免 SSE 流式响应触发
anyio cancel scope 错乱。
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.authentication import _query_token_allowed as _query_token_allowed
from api.authentication import access_subject
from api.authentication import access_token_from_headers as access_token_from_headers
from api.authentication import access_token_from_request as access_token_from_request
from common.errors import AppError
from common.logging import get_logger
from common.response import fail

logger = get_logger(__name__)

_EXACT_WHITELIST = frozenset(
    {
        "/health",
        "/openapi.json",
        "/docs",
        "/redoc",
    }
)

_PREFIX_WHITELIST = (
    "/docs/",
    "/redoc/",
)


def _is_onlyoffice_public(path: str) -> bool:
    """文档服务回调与拉取 docx，不能带用户 JWT。"""
    return (
        path.endswith("/onlyoffice-callback")
        or path.endswith("/yozo-callback")
        or "/onlyoffice-download" in path
        or "/yozo-download" in path
    )


def _is_whitelisted(path: str, public_routes: frozenset[str]) -> bool:
    if path in _EXACT_WHITELIST or path in public_routes:
        return True
    if _is_onlyoffice_public(path):
        return True
    return any(path.startswith(p) for p in _PREFIX_WHITELIST)


class JwtAuthMiddleware:
    def __init__(self, app: ASGIApp, *, api_prefix: str = "/api/v1") -> None:
        self.app = app
        self.public_routes = frozenset(
            api_prefix + path for path in ("/health", "/auth/login", "/auth/refresh")
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        if request.method == "OPTIONS" or _is_whitelisted(request.url.path, self.public_routes):
            await self.app(scope, receive, send)
            return

        try:
            # 始终在入口验证请求。下游依赖和审计只复用本次验证得到的用户名。
            request.state.jwt_sub = access_subject(request)
        except AppError as exc:
            # 中间件位于框架异常处理器外，直接返回与依赖校验一致的错误结构。
            logger.warning(
                "jwt rejected method=%s path=%s reason=%s",
                request.method,
                request.url.path,
                exc.msg,
            )
            response = JSONResponse(status_code=exc.status_code, content=fail(exc.code, exc.msg))
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
