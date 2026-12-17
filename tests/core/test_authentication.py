"""通过内存数据库验证真实 JWT、中间件和依赖回退，测试密钥仅在夹具内生效。"""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.deps import AdminUser, CurrentUser, SuperuserUser
from api.diagnostics import install_diagnostics
from api.middleware.auth import JwtAuthMiddleware
from api.routers import auth
from api.services import audit
from common import security
from common.config import Settings
from db.models.role import Role, UserRole
from db.models.user import User
from db.session import get_db


@pytest.fixture
async def client(monkeypatch, request):
    settings = Settings(_env_file=None, jwt_secret_key="isolated-test-key", jwt_algorithm="HS256")
    monkeypatch.setattr(security, "get_settings", lambda: settings)
    monkeypatch.setattr(audit, "record_login", AsyncMock())
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        for table in (User.__table__, Role.__table__, UserRole.__table__):
            await conn.run_sync(table.create)
        await conn.execute(
            User.__table__.insert(),
            [
                dict(
                    id=i,
                    username=name,
                    is_superuser=i == 3,
                    is_active=i != 4,
                    hashed_password=security.hash_password("sample") if i == 2 else "unused",
                )
                for i, name in enumerate(["operator", "manager", "root", "disabled"], start=1)
            ],
        )
        await conn.execute(Role.__table__.insert(), dict(id=1, code="admin", name="管理员"))
        await conn.execute(UserRole.__table__.insert(), dict(id=1, user_id=2, role_id=1))

    async def session():
        async with factory() as db:
            yield db

    app = FastAPI()
    if getattr(request, "param", True):
        app.add_middleware(JwtAuthMiddleware, api_prefix="/v2")
    install_diagnostics(app)
    app.dependency_overrides[get_db] = session
    app.include_router(auth.router, prefix="/v2")

    @app.get("/private")
    @app.get("/v2/knowledge/documents/{doc}/file")
    async def private(user: CurrentUser):
        return user.username

    @app.get("/admin")
    async def admin(user: AdminUser):
        return user.username

    @app.get("/superuser")
    async def superuser(user: SuperuserUser):
        return user.username

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            yield api
    finally:
        await engine.dispose()


def bearer(token):
    return {"Authorization": "Bearer " + token}


@pytest.mark.parametrize("client", [True, False], indirect=True)
async def test_access_contract_with_and_without_middleware(client):
    token = security.create_access_token("operator", extra={"roles": ["admin"]})
    headers = {**bearer(token), "X-Access-Token": security.create_access_token("manager")}
    assert (await client.get("/private", headers=headers)).json() == "operator"
    assert (await client.get("/admin", headers=headers)).status_code == 403
    fallback = {"X-Access-Token": token}
    assert (await client.get("/private", headers=fallback)).json() == "operator"
    file = await client.get("/v2/knowledge/documents/a/file", params={"access_token": token})
    assert file.json() == "operator"
    assert (await client.get("/private", params={"access_token": token})).status_code == 401
    for raw, msg in [
        ("", "missing access token"),
        ("invalid", "invalid access token"),
        (security.create_access_token("operator", extra={"exp": 1}), "invalid access token"),
        (security.create_refresh_token("operator"), "token type must be access"),
        (security.create_access_token(""), "invalid token subject"),
        (security.create_access_token("missing"), "user not found or inactive"),
        (security.create_access_token("disabled"), "user not found or inactive"),
    ]:
        response = await client.get("/private", headers=bearer(raw))
        assert response.status_code == 401
        assert response.json() == {"code": 40100, "msg": msg, "data": None}


async def test_login_refresh_and_current_permissions(client):
    login = await client.post("/v2/auth/login", json={"username": "manager", "password": "sample"})
    assert login.status_code == 200
    data = login.json()["data"]
    assert data["user"]["roles"] == ["admin"] and "/logs" in data["user"]["menus"]
    refresh = await client.post("/v2/auth/refresh", json={"refresh_token": data["refresh_token"]})
    headers = bearer(refresh.json()["data"]["access_token"])
    assert (await client.get("/v2/auth/me", headers=headers)).json()["data"] == data["user"]
    assert (await client.get("/admin", headers=headers)).status_code == 200
    assert (await client.get("/superuser", headers=headers)).status_code == 403
    root = bearer(security.create_access_token("root"))
    assert (await client.get("/superuser", headers=root)).status_code == 200
    for raw, msg in [
        (data["access_token"], "token type must be refresh"),
        ("invalid", "invalid refresh token"),
    ]:
        error = await client.post("/v2/auth/refresh", json={"refresh_token": raw})
        assert error.status_code == 401 and error.json()["msg"] == msg


async def test_jwt_is_decoded_once_per_request(client, monkeypatch):
    decode = Mock(wraps=security.jwt.decode)
    monkeypatch.setattr(security.jwt, "decode", decode)
    headers = bearer(security.create_access_token("operator"))
    assert (await client.get("/private", headers=headers)).status_code == 200
    assert decode.call_count == 1


async def test_blank_subject_rejected_for_both_token_types(client):
    access = security.create_access_token("   ")
    refresh = security.create_refresh_token("   ")
    private = await client.get("/private", headers=bearer(access))
    renewed = await client.post("/v2/auth/refresh", json={"refresh_token": refresh})
    for response in (private, renewed):
        assert response.status_code == 401
        assert response.json()["msg"] == "invalid token subject"
