"""业务错误码与可抛异常。

路由层抛 ``AppError``，由 ``api.diagnostics`` 全局处理器转成统一 JSON。
"""

from enum import IntEnum


class ErrorCode(IntEnum):
    """业务码（与 HTTP status 分离：HTTP 表示传输，code 表示业务原因）。"""

    OK = 0
    BAD_REQUEST = 40000
    UNAUTHORIZED = 40100
    FORBIDDEN = 40300
    NOT_FOUND = 40400
    METHOD_NOT_ALLOWED = 40500
    CONFLICT = 40900
    PAYLOAD_TOO_LARGE = 41300
    VALIDATION = 42200
    TOO_MANY_REQUESTS = 42900
    INTERNAL = 50000


def http_error_code(status_code: int) -> ErrorCode:
    """为没有业务码的 HTTP 异常补码，保留 AppError 显式指定的业务码。"""
    if 400 <= status_code < 500:
        try:
            return ErrorCode(status_code * 100)
        except ValueError:
            return ErrorCode.BAD_REQUEST
    return ErrorCode.INTERNAL


class AppError(Exception):
    """可预期的业务错误。``status_code`` 写入 HTTP 状态。"""

    def __init__(
        self,
        code: int = ErrorCode.INTERNAL,
        msg: str = "internal error",
        status_code: int = 400,
    ) -> None:
        self.code = code
        self.msg = msg
        self.status_code = status_code
        super().__init__(msg)
