"""公共权限的独立样例，验证菜单、审批和报价的权限边界。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import deps
from api.routers import quotes
from api.services import approval_flow, menus, users
from api.services.knowledge import access, bases
from api.services.quotes import records
from api.services.tenders import company_library
from common.errors import AppError, ErrorCode
from db.models.quote import QuoteRecord


def actor(*roles, superuser=False, uid=1):
    return SimpleNamespace(
        id=uid,
        is_superuser=superuser,
        roles=[SimpleNamespace(code=role) for role in roles],
    )


@pytest.mark.parametrize(
    ("user", "admin", "superuser", "reviewer"),
    [
        (actor(), False, False, False),
        (actor("operator"), False, False, False),
        (actor("auditor"), False, False, True),
        (actor("Admin", "admin "), False, False, False),
        (actor("admin"), True, False, False),
        (actor("auditor", "admin"), True, False, True),
        (actor(superuser=True), True, True, True),
    ],
)
async def test_role_matrix(user, admin, superuser, reviewer):
    assert menus.user_is_admin(user) is deps.user_is_admin(user) is admin
    assert deps.user_is_superuser(user) is superuser
    assert records.can_see_cost(user) is admin
    assert menus.can_access_menu(user, "/logs") is admin
    step = {"kind": "review", "roleCode": "auditor"}
    assert approval_flow.user_can_act_on_step(user, step) is reviewer
    for check, allowed in [(deps.require_admin, admin), (deps.require_superuser, superuser)]:
        if allowed:
            assert await check(user) is user
        else:
            with pytest.raises(AppError) as exc:
                await check(user)
            assert (exc.value.code, exc.value.status_code) == (40300, 403)


@pytest.mark.parametrize("href", ["/quotes", "/quotes-budget", "/quotes-cost"])
def test_quote_family_grants_menu_but_not_cost(href):
    user = actor("custom")
    user.roles[0].menus = [href, "/users"]
    quotes._require_menu(user)
    assert menus.can_access_menu(user, "/quotes/records")
    assert not menus.can_access_menu(user, "/quotes-other")
    assert not menus.can_access_menu(user, "/users")
    assert not records.can_see_cost(user)
    with pytest.raises(AppError) as denied:
        quotes._require_menu(actor("auditor"))
    assert denied.value.status_code == 403


@pytest.mark.parametrize(
    ("user", "flags", "company", "visible", "lookups"),
    [
        (actor("admin"), set(), False, True, 0),
        (actor("operator"), {"manage"}, False, True, 0),
        (actor("operator"), {"view", "use"}, False, False, 1),
        (actor("operator"), set(), True, True, 1),
        (actor("operator"), None, True, True, 1),
    ],
)
async def test_menu_combines_library_acl_and_company_access(
    monkeypatch, user, flags, company, visible, lookups
):
    base = AsyncMock(return_value=object())
    if flags is None:
        base.side_effect = AppError(ErrorCode.NOT_FOUND, "missing", 404)
    check_company = AsyncMock(return_value=company)
    monkeypatch.setattr(bases, "get_base_by_public_id", base)
    monkeypatch.setattr(access, "perms_for_base", AsyncMock(return_value=flags))
    monkeypatch.setattr(company_library, "has_company_access", check_company)
    resolved = await menus.resolve_menus_with_acl(object(), user)
    assert ("/tender-library" in resolved) is visible
    assert check_company.await_count == lookups
    if "admin" in [role.code for role in user.roles]:
        base.assert_not_awaited()


@pytest.mark.parametrize("last", [actor("admin"), actor(superuser=True)])
async def test_last_admin_cannot_be_deleted(monkeypatch, last):
    db = AsyncMock()
    db.execute.return_value = Mock()
    db.execute.return_value.scalars.return_value.all.return_value = [actor("operator", uid=2)]
    monkeypatch.setattr(users, "get_user", AsyncMock(return_value=last))
    with pytest.raises(AppError, match="唯一的管理员"):
        await users.delete_user(db, user_id=1, actor_id=2)
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.fixture
async def quote_db():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(QuoteRecord.__table__.create)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            for rid, owner, status in [(1, 1, "locked"), (2, 1, "draft"), (3, 2, "locked")]:
                db.add(
                    QuoteRecord(
                        id=rid,
                        public_id=f"q{rid}",
                        user_id=owner,
                        status=status,
                        purpose="quote",
                        lines_json=[{"costPrice": 40, "costAmount": 80}],
                    )
                )
            await db.commit()
            yield db
    finally:
        await engine.dispose()


async def test_quote_detail_checks_owner_and_hides_cost(quote_db):
    owner = actor("operator")
    own = await quotes.quotes_get_record("q1", quote_db, owner)
    assert own["data"]["lines"] == [{"costPrice": 0}]
    with pytest.raises(AppError) as error:
        await quotes.quotes_get_record("q3", quote_db, owner)
    assert error.value.status_code == 403
    for user in [actor("admin"), actor(superuser=True)]:
        detail = await quotes.quotes_get_record("q3", quote_db, user)
        assert detail["data"]["lines"] == [{"costPrice": 40, "costAmount": 80}]


async def test_quote_lock_and_clear_preserve_other_users(quote_db):
    owner = actor("operator")
    with pytest.raises(AppError) as error:
        await quotes.quotes_unlock_record("q1", quote_db, owner)
    assert error.value.status_code == 403
    assert await records.clear_mine(quote_db, user=owner) == {
        "deleted": 1,
        "ids": ["q2"],
        "skippedLocked": 1,
    }
    assert await records.clear_mine(quote_db, user=actor("admin")) == {
        "deleted": 1,
        "ids": ["q1"],
        "skippedLocked": 0,
    }
    assert (await quote_db.scalars(select(QuoteRecord.public_id))).all() == ["q3"]


async def test_legacy_admin_flag_cannot_grant_access(quote_db):
    owner = actor("operator")
    with pytest.raises(AppError) as other:
        await records.get_record(quote_db, "q3", user=owner, admin=True)
    assert other.value.status_code == 403
    with pytest.raises(AppError) as locked:
        await records.lock_record(quote_db, "q1", user=owner, admin=True, unlock=True)
    assert locked.value.status_code == 403
    with pytest.raises(AppError) as restricted:
        await records.get_record(quote_db, "q3", user=actor("admin"), admin=False)
    assert restricted.value.status_code == 403
    own = await records.get_record(quote_db, "q1", user=owner, admin=True)
    assert own["status"] == "locked" and own["seeCost"] is False


def test_cost_summary_only_returns_permitted_fields():
    from api.services.quotes.access import redact_summary

    totals = {"costExTax": 72, "profit": 5}
    assert redact_summary(totals) == {}
    assert redact_summary({**totals, "quoteExTax": 77}) == {"quoteExTax": 77}
    assert totals == {"costExTax": 72, "profit": 5}


def test_authorization_dependency_direction():
    from scripts.maintenance.backend_dependencies import cycles, scan, upward_imports

    graph = scan()
    assert upward_imports(graph) == []
    shared = {
        "api.services.permissions",
        "api.services.menu_policy",
        "api.services.menus",
        "api.services.quotes.access",
        "api.services.knowledge.access",
        "api.authentication",
    }
    assert shared <= graph.keys()
    assert not [group for group in cycles(graph) if shared.intersection(group)]
    assert not any(dep.startswith("api.") for dep in graph["api.services.permissions"])
    assert {name for name in graph["api.services.menu_policy"] if name.startswith("api.")} == {
        "api.services.permissions"
    }
    assert "api.middleware.auth" not in graph["api.deps"]
    assert upward_imports(
        {
            "api.services.demo": {"api.authentication", "api.middleware.auth", "api.deps"},
            "api.deps": {"api.services.users"},
        }
    ) == [
        ("api.services.demo", "api.authentication"),
        ("api.services.demo", "api.deps"),
        ("api.services.demo", "api.middleware.auth"),
    ]
