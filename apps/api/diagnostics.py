"""统一 HTTP 异常响应和请求编号。SSE 已开始后不再尝试发送第二个响应。"""

from __future__ import annotations

import logging
import re
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.utils import is_body_allowed_for_status_code
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from common.errors import AppError, ErrorCode, http_error_code
from common.logging import request_context
from common.redaction import redact_detail, redact_text
from common.response import fail

logger = logging.getLogger("api.app")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def request_id_for(headers: Headers) -> str:
    """不信任任意传入的日志字段。缺失、重复或非法编号均由本服务重新生成。"""
    values = headers.getlist("x-request-id")
    if len(values) == 1 and _REQUEST_ID.fullmatch(values[0]):
        return values[0]
    return uuid4().hex[:12]


class RequestDiagnosticsMiddleware:
    """纯 ASGI 中间件，覆盖 JWT 拒绝、路由异常和流式响应的完整生命周期。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = request_id_for(Headers(scope=scope))
        scope.setdefault("state", {})["request_id"] = request_id
        started = False

        async def send_with_id(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        with request_context(request_id):
            try:
                await self.app(scope, receive, send_with_id)
            except Exception:
                if started:
                    # 交给流和服务器收尾，不能再发 JSON 或覆盖原状态码。
                    raise
                logger.exception(
                    "Unhandled request error id=%s method=%s path=%s",
                    request_id,
                    scope["method"],
                    scope["path"],
                )
                response = JSONResponse(
                    status_code=500,
                    content=fail(
                        ErrorCode.INTERNAL,
                        f"服务处理失败，错误编号：{request_id}，请联系管理员核查日志",
                    ),
                )
                await response(scope, receive, send_with_id)


async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    message = redact_text(exc.msg)
    level = logging.ERROR if exc.status_code >= 500 else logging.WARNING
    logger.log(level, "AppError status=%s code=%s msg=%s", exc.status_code, exc.code, message)
    return JSONResponse(status_code=exc.status_code, content=fail(exc.code, message))


async def http_error_handler(_: Request, exc: HTTPException) -> Response:
    """框架的 404/405 和业务路由抛出的 HTTPException 保留 detail 及协议头。"""
    if not is_body_allowed_for_status_code(exc.status_code):
        return Response(status_code=exc.status_code, headers=exc.headers)
    detail = redact_detail(exc.detail)
    message = detail if isinstance(detail, str) else "请求处理失败"
    content = fail(http_error_code(exc.status_code), message)
    content["detail"] = detail
    return JSONResponse(content, status_code=exc.status_code, headers=exc.headers)


async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    # 验证错误可能携带整个请求体。只取字段位置与说明，不返回 input 和 ctx。
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()) if x != "body")
        msg = str(err.get("msg") or "").strip()
        if msg:
            # 字段名本身不是赋值，保留 password 等字段的校验提示。
            parts.append(f"{redact_text(loc)}: {redact_text(msg)}" if loc else redact_text(msg))
    text = "；".join(parts) or "请求参数无效"
    lowered = text.lower()
    if "apikey" in lowered.replace("_", "") and any(
        key in lowered for key in ("at least", "min_length", "required")
    ):
        text = "当前 API 仍要求填写 API Key。局域网模型可填 sk-local；改完代码后请重启后端再留空。"
    return JSONResponse(status_code=422, content=fail(ErrorCode.VALIDATION, text))


def install_diagnostics(app: FastAPI) -> None:
    app.add_middleware(RequestDiagnosticsMiddleware)
    app.exception_handler(AppError)(app_error_handler)
    app.exception_handler(RequestValidationError)(validation_error_handler)
    app.exception_handler(HTTPException)(http_error_handler)
