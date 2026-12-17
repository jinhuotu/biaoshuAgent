"""公共异常、请求编号与日志。使用生产应用工厂，隔离数据库启动和进程级日志。"""

import asyncio
import logging
from runpy import run_module
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from common import logging as app_logging
from common.config import Settings
from common.errors import AppError, ErrorCode

SECRET = "test-private-value"


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(app_logging, "setup_logging", lambda level: None)
    app = run_module("api.app")["app"]

    @app.get("/docs/check/{kind}")
    async def check(kind: str, count: int = 0):
        if kind == "app":
            raise AppError(ErrorCode.CONFLICT, "配置冲突 token=" + SECRET, 409)
        if kind == "http":
            raise HTTPException(413, "上传文件过大", headers={"Retry-After": "10"})
        if kind == "structured":
            raise HTTPException(422, {"reason": "错误", "apiKey": SECRET, "rows": [1, 2]})
        if kind == "unexpected":
            raise RuntimeError("password=" + SECRET)
        await asyncio.sleep(0)
        return {"id": app_logging.current_request_id(), "count": count}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as api:
        yield api


async def test_business_error_redacts_and_keeps_envelope(client):
    r = await client.get("/docs/check/app", headers={"X-Request-ID": "web-123"})
    assert r.status_code == 409
    assert r.json() == {"code": 40900, "msg": "配置冲突 token=***", "data": None}
    assert r.headers["x-request-id"] == "web-123"


async def test_http_error_preserves_original_detail_and_headers(client):
    r = await client.get("/docs/check/http")
    assert r.status_code == 413 and r.headers["retry-after"] == "10"
    assert r.json() == {
        "code": 41300,
        "msg": "上传文件过大",
        "detail": "上传文件过大",
        "data": None,
    }
    structured = await client.get("/docs/check/structured")
    assert structured.json()["code"] == 42200 and SECRET not in structured.text
    assert structured.json()["detail"] == {"reason": "错误", "apiKey": "***", "rows": [1, 2]}


async def test_framework_method_error_keeps_allow(client):
    r = await client.post("/docs/check/ok")
    assert r.status_code == 405 and "GET" in r.headers["allow"]
    assert r.json()["code"] == 40500 and r.json()["detail"] == "Method Not Allowed"


async def test_rate_limit_has_its_own_error_code(monkeypatch):
    from common import redis_tools

    redis = Mock()
    redis.pipeline.return_value.execute = AsyncMock(return_value=[0, 1, 2, True])
    redis.zrem = AsyncMock()
    monkeypatch.setattr(redis_tools, "get_redis", lambda: redis)
    with pytest.raises(AppError) as caught:
        await redis_tools.check_sliding_rate_limit(
            scope="chat", subject="u", max_requests=1, window_seconds=10
        )
    assert (caught.value.status_code, caught.value.code) == (429, 42900)


async def test_validation_and_jwt_have_request_ids_without_raw_values(client):
    bad = await client.get("/docs/check/ok", params={"count": SECRET})
    assert bad.status_code == 422 and bad.json()["code"] == 42200
    assert "count" in bad.json()["msg"] and SECRET not in bad.text
    denied = await client.get("/private")
    assert denied.status_code == 401 and denied.json()["code"] == 40100
    assert bad.headers["x-request-id"] != denied.headers["x-request-id"]


async def test_unexpected_error_correlates_with_log_and_cors(client, caplog):
    r = await client.get("/docs/check/unexpected", headers={"Origin": "https://example.invalid"})
    assert r.status_code == 500 and r.json()["code"] == 50000
    rid = r.headers["x-request-id"]
    assert rid in r.json()["msg"] and rid in caplog.text
    assert "RuntimeError" not in r.text and SECRET not in r.text
    assert r.headers["access-control-allow-origin"]
    assert "x-request-id" in r.headers["access-control-expose-headers"].lower()


async def test_concurrent_request_ids_do_not_bleed(client):
    ids = [f"front-{i}" for i in range(16)]
    responses = await asyncio.gather(
        *(client.get("/docs/check/ok", headers={"X-Request-ID": rid}) for rid in ids)
    )
    assert [r.json()["id"] for r in responses] == ids
    assert [r.headers["x-request-id"] for r in responses] == ids
    assert app_logging.current_request_id() == "-"


@pytest.mark.parametrize("invalid", ["x" * 100, "not an id", "abc/def", ""])
async def test_invalid_request_id_is_replaced(client, invalid):
    r = await client.get("/docs/check/ok", headers={"X-Request-ID": invalid})
    rid = r.headers["x-request-id"]
    assert rid and rid != invalid and rid == r.json()["id"]


async def test_repeated_request_id_is_not_trusted(client):
    response = await client.get(
        "/docs/check/ok", headers=[("X-Request-ID", "first"), ("X-Request-ID", "second")]
    )
    assert response.headers["x-request-id"] not in {"first", "second"}
    assert response.headers["x-request-id"] == response.json()["id"]


async def test_custom_prefix_matches_auth_and_audit_without_opening_private_routes(monkeypatch):
    from api.services import audit
    from common import config

    settings = Settings(_env_file=None, api_prefix="/gateway/v2")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(app_logging, "setup_logging", lambda level: None)
    record = AsyncMock()
    monkeypatch.setattr(audit, "record_operation", record)
    app = run_module("api.app")["app"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        # 空表单应到达请求校验，不能在登录前便要求 JWT。
        login = await api.post("/gateway/v2/auth/login", json={})
        assert login.status_code == 422 and "password: Field required" in login.json()["msg"]
        assert (await api.post("/gateway/v2/auth/refresh", json={})).status_code == 422
        assert (await api.post("/api/v1/auth/login", json={})).status_code == 401
        assert (await api.post("/gateway/v2/users-extra")).status_code == 401
        record.assert_not_awaited()
        assert (await api.post("/gateway/v2/mcp-servers/item/health")).status_code == 401
    record.assert_awaited_once()
    fields = record.await_args.kwargs
    assert (fields["module"], fields["action"], fields["resource_id"]) == ("mcp", "health", "item")
    assert fields["status_code"] == 401 and not fields["success"]


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_sse_failure_after_start_never_sends_second_response(error):
    from api.diagnostics import RequestDiagnosticsMiddleware

    async def stream(scope, receive, send):
        assert scope["state"]["request_id"] == app_logging.current_request_id()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: hello\n\n", "more_body": True})
        raise error()

    send = AsyncMock()
    with pytest.raises(error):
        await RequestDiagnosticsMiddleware(stream)(
            {"type": "http", "headers": []}, AsyncMock(), send
        )
    assert send.await_count == 2
    assert app_logging.current_request_id() == "-"


def test_log_level_uses_process_over_file_and_cache_is_explicit(monkeypatch, tmp_path):
    from common.config import get_settings

    env = tmp_path / "settings.env"
    env.write_text("LOG_LEVEL=warning\n", encoding="utf-8")
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    assert Settings(_env_file=env).effective_log_level == "WARNING"
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    assert Settings(_env_file=env).effective_log_level == "ERROR"
    get_settings.cache_clear()
    try:
        assert get_settings().effective_log_level == "ERROR"
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        assert get_settings().effective_log_level == "ERROR"
        get_settings.cache_clear()
        assert get_settings().effective_log_level == "INFO"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Bearer test-private-value",
        "Authorization: Basic test-private-value",
        "X-Access-Token: test-private-value",
        "Cookie: sid=test-private-value; other=anything",
        "postgresql+asyncpg://user:test-private-value@db:5432/app",
        "redis://:test-private-value@localhost:6379/1",
        "GET /file?access_token=test-private-value&mode=read HTTP/1.1",
        "headers={'apiKey': 'test-private-value', 'user': 'viewer'}",
        '{"refresh_token":"test-private-value"}',
        '{"api_key":"test-private-value truncated',
        "password='test-private-value unfinished",
        "mysql+asyncmy://user:a@test-private-value@host/db",
        "Password=test-private-value;Server=local",
        "JWT_SECRET_KEY=test-private-value",
        "QDRANT_API_KEY=test-private-value",
        "API Key: test-private-value",
        "ocr_access_key_secret=test-private-value",
        "yozo_app_key=test-private-value",
        "Authorization=Bearer test-private-value",
        "path?token=test-private-value",
        "password='secret with spaces test-private-value'",
        'password="quoted \\" value test-private-value"',
        "Authorization: test-private-value",
    ],
)
def test_redaction_handles_gateway_and_storage_formats(value):
    from common.redaction import redact_text

    cleaned = redact_text(value)
    assert SECRET not in cleaned and "***" in cleaned
    assert redact_text(cleaned) == cleaned


def test_redaction_preserves_useful_diagnostics():
    from common.redaction import redact_text

    for text in [
        "OnlyOffice JWT 校验失败：请核对 ONLYOFFICE_JWT_SECRET 与 JWT_SECRET",
        "tokens=500 key=lock:chat:session:1 status=401",
        "模型接口鉴权失败，请检查「模型管理」中的 API Key",
        "input_schema field password required",
    ]:
        assert redact_text(text) == text


async def test_archive_failure_redacts_only_diagnostic_field(monkeypatch):
    from workers import chat_stream_consumer

    redis = AsyncMock()
    monkeypatch.setattr(chat_stream_consumer, "get_redis", lambda: redis)
    consumer = chat_stream_consumer.ChatStreamConsumer()
    fields = {"message": "token=keep-for-replay", "sessionId": "s-19"}
    await consumer._to_dlq("9-0", fields, "archive failed redis://user:" + SECRET + "@local/1")
    redis.xadd.assert_awaited_once_with(
        consumer.settings.chat_stream_dlq_key,
        {
            "message": "token=keep-for-replay",
            "sessionId": "s-19",
            "originId": "9-0",
            "error": "archive failed redis://***@local/1",
        },
    )


def test_log_config_defaults_and_validation():
    assert Settings(_env_file=None, debug=False, log_level="").effective_log_level == "INFO"
    assert Settings(_env_file=None, debug=True, log_level="").effective_log_level == "DEBUG"
    assert (
        Settings(_env_file=None, debug=True, log_level=" warning ").effective_log_level == "WARNING"
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, log_level="not-a-level")


def test_secrets_not_printed_by_settings():
    settings = Settings(
        _env_file=None,
        jwt_secret_key=SECRET,
        database_url="mysql://user:" + SECRET + "@local",
        redis_url="redis://:" + SECRET + "@local",
        qdrant_api_key=SECRET,
        onlyoffice_jwt_secret=SECRET,
        asr_api_key=SECRET,
        ocr_access_key_secret=SECRET,
        docmind_access_key_secret=SECRET,
        yozo_app_key=SECRET,
    )
    assert SECRET not in repr(settings) and SECRET not in str(settings)
    assert settings.jwt_secret_key == SECRET


def test_uvicorn_access_formatter_preserves_status_and_request_id():
    from uvicorn.logging import AccessFormatter

    formatter = app_logging.RedactingFormatter(
        AccessFormatter(fmt="%(request_line)s %(status_code)s", use_colors=False)
    )
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "GET", "/file?access_token=" + SECRET, "1.1", 200),
        None,
    )
    with app_logging.request_context("request-21"):
        output = formatter.format(record)
    assert SECRET not in output and "GET /file?access_token=***" in output
    assert "200 OK" in output and "request_id=request-21" in output


def test_logging_redacts_console_file_traceback_and_access_log(tmp_path, monkeypatch, capsys):
    import io

    from common import config

    root = logging.RootLogger(logging.INFO)
    host = logging.NullHandler()
    root.addHandler(host)
    access = logging.Logger("uvicorn.access")
    access_buffer = io.StringIO()
    access.addHandler(logging.StreamHandler(access_buffer))
    old = logging.getLogger

    def get_logger(name=None):
        if not name:
            return root
        if name == "uvicorn.access":
            return access
        return logging.Logger(name)

    monkeypatch.setattr(logging, "getLogger", get_logger)
    monkeypatch.setattr(logging, "root", root)
    monkeypatch.setattr(
        config, "get_settings", lambda: Settings(_env_file=None, log_dir=str(tmp_path))
    )
    try:
        app_logging.setup_logging("INFO")
        app_logging.setup_logging("INFO")
        assert host in root.handlers
        adapter = app_logging.bind_request_id(root, "local-42")
        try:
            raise ValueError("api_key=" + SECRET)
        except ValueError:
            adapter.exception("single marker token=%s", SECRET)
        access.info("GET /files?access_token=%s HTTP/1.1", SECRET)
        console = capsys.readouterr().out
        disk = next(tmp_path.glob("*.log")).read_text(encoding="utf-8")
        for output in (console, disk):
            assert SECRET not in output and output.count("single marker") == 1
            assert "local-42" in output and "ValueError" in output
        assert "***" in access_buffer.getvalue() and SECRET not in access_buffer.getvalue()
    finally:
        for handler in root.handlers:
            handler.close()
        monkeypatch.setattr(logging, "getLogger", old)
