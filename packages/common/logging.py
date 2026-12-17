"""进程级日志：stdout + 按天文件，超期文件滚动删掉。"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from datetime import datetime
from pathlib import Path
from typing import Any

from common.redaction import redact_text

_request_id: ContextVar[str] = ContextVar("request_id", default="-")


def current_request_id() -> str:
    return _request_id.get()


@contextmanager
def request_context(request_id: str) -> Iterator[None]:
    """每个异步请求独立绑定，流结束、异常和客户端取消都会恢复原上下文。"""
    token = _request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(token)


class RedactingFormatter(logging.Formatter):
    """包装原格式器。参数插值和异常堆栈格式化之后再脱敏，避免污染共享 LogRecord。"""

    def __init__(self, delegate: logging.Formatter | None = None) -> None:
        super().__init__()
        self.delegate = delegate or logging.Formatter()

    def format(self, record: logging.LogRecord) -> str:
        local = copy(record)
        request_id = local.__dict__.setdefault("request_id", current_request_id())
        rendered = self.delegate.format(local)
        if local.name == "uvicorn.access" and request_id != "-":
            rendered += f" | request_id={request_id}"
        return redact_text(rendered)


_LOG_DATE_RE = re.compile(r"^weitai-agent\.(\d{4}-\d{2}-\d{2})\.log$")


class DailyFileHandler(logging.FileHandler):
    """按本地日期写 weitai-agent.YYYY-MM-DD.log，避免 Windows 上 rename 锁文件。"""

    def __init__(self, directory: Path, prefix: str = "weitai-agent"):
        self.directory = Path(directory)
        self.prefix = prefix
        self._stamp = datetime.now().strftime("%Y-%m-%d")
        self.directory.mkdir(parents=True, exist_ok=True)
        super().__init__(str(self.directory / f"{self.prefix}.{self._stamp}.log"), encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d")
        if stamp != self._stamp:
            self.acquire()
            try:
                if stamp != self._stamp:
                    if self.stream:
                        self.stream.close()
                        self.stream = None
                    self._stamp = stamp
                    self.baseFilename = str(self.directory / f"{self.prefix}.{stamp}.log")
                    self.stream = self._open()
            finally:
                self.release()
        super().emit(record)


def log_retention_days() -> int:
    from common.config import get_settings

    days = int(get_settings().log_retention_days or 7)
    return max(1, days)


def purge_expired_log_files(
    *,
    log_dir: str | Path | None = None,
    days: int | None = None,
) -> int:
    from common.config import get_settings

    settings = get_settings()
    root = Path(log_dir or settings.log_dir)
    keep = max(1, int(days if days is not None else settings.log_retention_days or 7))
    if not root.is_dir():
        return 0
    today = datetime.now().date()
    removed = 0
    for p in root.iterdir():
        if not p.is_file():
            continue
        m = _LOG_DATE_RE.match(p.name)
        if not m:
            continue
        try:
            day = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if (today - day).days >= keep:
            p.unlink(missing_ok=True)
            removed += 1
    return removed


def setup_logging(level: str = "INFO") -> None:
    """仅替换本应用安装的处理器，重复创建应用时保留宿主的日志收集器。"""
    from common.config import get_settings

    settings = get_settings()
    log_dir = Path(settings.log_dir)
    root = logging.getLogger()
    root.setLevel(level.upper())
    for handler in list(root.handlers):
        if handler.name in {"weitai.stdout", "weitai.daily"}:
            root.removeHandler(handler)
            handler.close()

    formatter = RedactingFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | request_id=%(request_id)s | %(message)s"
        )
    )
    stream = logging.StreamHandler(sys.stdout)
    stream.name = "weitai.stdout"
    stream.setLevel(root.level)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    # 保留现有格式，同时覆盖宿主与 Uvicorn 自己持有的控制台和文件处理器。
    for name in (None, "uvicorn", "uvicorn.access", "uvicorn.error"):
        for handler in logging.getLogger(name).handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler.formatter, RedactingFormatter
            ):
                handler.setFormatter(RedactingFormatter(handler.formatter))

    # DEBUG 只开启 SQL 模板，避免 SQLAlchemy DEBUG 逐行打印查询结果。
    logging.getLogger("sqlalchemy.engine").setLevel(
        logging.INFO if root.level == logging.DEBUG else max(root.level, logging.WARNING)
    )
    try:
        file_h = DailyFileHandler(log_dir)
    except OSError:
        root.warning("日志目录不可写，保留控制台日志")
        return
    file_h.name = "weitai.daily"
    file_h.setLevel(root.level)
    file_h.setFormatter(formatter)
    root.addHandler(file_h)
    try:
        purge_expired_log_files(log_dir=log_dir, days=settings.log_retention_days)
    except OSError:
        root.warning("过期日志清理失败，稍后重试")


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def bind_request_id(logger: logging.Logger, request_id: str) -> logging.LoggerAdapter[Any]:
    return logging.LoggerAdapter(logger, {"request_id": request_id})
