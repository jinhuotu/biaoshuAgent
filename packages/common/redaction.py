"""日志与 HTTP 错误共用的脱敏规则。只处理输出副本，保留原始配置和异常。"""

from __future__ import annotations

import re
from typing import Any

_MASK = "***"
# 兼容环境变量、HTTP 头、URL 参数、JSON 与 Python 字典的字段名。
_FIELD = (
    r"(?:[a-z0-9]+[-_])*(?:password|passwd|pwd|api[-_ ]?key|app[-_]?key|"
    r"access[-_]?key[-_]?(?:id|secret)|secret(?:[-_]?key)?|"
    r"(?:access|refresh|id|auth|download)?[-_]?token|authorization|cookie|signature)"
)
_SECRET_KEY = re.compile(_FIELD, re.I | re.ASCII)
_ASSIGNMENT = re.compile(
    rf"""(?P<prefix>(?<![\w-])["']?{_FIELD}["']?[ \t]*[:=][ \t]*)"""
    # 上游错误正文常被截断。字符串没有闭合时也要遮住这一行的剩余内容。
    r"""(?:"(?:[^"\\\r\n]|\\.)*"?|'(?:[^'\\\r\n]|\\.)*'?|"""
    r"""(?:Bearer[ \t]+|Basic[ \t]+)?[^\s,;&'"<>{}\]]+)""",
    re.I | re.ASCII,
)
_COOKIE = re.compile(r"(?im)(\b(?:set-)?cookie:[ \t]*)[^\r\n]+")
_CREDENTIALS = re.compile(r"(://)[^/\s?#]+@")
_BEARER = re.compile(r"""(?i)(\bBearer[ \t]+)[^\s,;&'"<>{}\]]+""")
_TOKEN = re.compile(r"\b(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|sk-[a-zA-Z0-9_-]{12,})", re.ASCII)


def redact_text(text: str) -> str:
    """先处理完整字段，再处理嵌入自由文本的凭据。普通 key、tokens 等业务字段保留。"""
    text = _COOKIE.sub(r"\1***", text)
    text = _CREDENTIALS.sub(r"\1***@", text)
    text = _ASSIGNMENT.sub(r"\g<prefix>***", text)
    text = _BEARER.sub(r"\1***", text)
    return _TOKEN.sub(_MASK, text)


def redact_detail(value: Any) -> Any:
    """兼容 HTTPException.detail 的对象和数组结构，敏感字段整个替换。"""
    if isinstance(value, dict):
        return {
            key: _MASK if _SECRET_KEY.fullmatch(str(key)) else redact_detail(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact_detail(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value
