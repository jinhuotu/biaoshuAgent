"""菜单权限：按角色白名单返回可访问的导航 href。日志等管理页只给管理员。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from api.services.permissions import ADMIN_ROLE_CODE, user_is_admin

if TYPE_CHECKING:
    from db.models.user import User

ADMIN_ONLY_MENUS = frozenset(
    {
        "/model-manage",
        "/prompt-manage",
        "/mcp-manage",
        "/scene-agents",
        "/workflows",
        "/users",
        "/logs",
    }
)

ALL_MENUS: tuple[str, ...] = (
    "/",
    "/ai-chat",
    "/work-tasks",
    "/tender-tasks",
    "/approval",
    "/knowledge",
    "/tenders",
    "/tender-qa",
    "/tender-library",
    "/history-bids",
    "/quotes-cost",
    "/quotes",
    "/quotes-budget",
    "/prompt-manage",
    "/mcp-manage",
    "/scene-agents",
    "/model-manage",
    "/workflows",
    "/users",
    "/logs",
    "/settings",
)

BUSINESS_MENUS: tuple[str, ...] = tuple(h for h in ALL_MENUS if h not in ADMIN_ONLY_MENUS)

DEFAULT_NEW_ROLE_MENUS: tuple[str, ...] = ("/", "/ai-chat")

SEED_ROLE_MENUS: dict[str, tuple[str, ...]] = {
    "operator": (
        "/",
        "/ai-chat",
        "/work-tasks",
        "/tenders",
        "/tender-qa",
        "/quotes",
    ),
    "auditor": ("/", "/ai-chat", "/tender-tasks", "/tender-qa", "/approval"),
}

_QUOTE_FAMILY = ("/quotes", "/quotes-cost", "/quotes-budget")


def expand_quote_family(menus: list[str]) -> list[str]:
    if not any(h in menus for h in _QUOTE_FAMILY):
        return menus
    merged = set(menus)
    merged.update(_QUOTE_FAMILY)
    return _sort_menus(merged)


def _sort_menus(hrefs: Iterable[str]) -> list[str]:
    uniq = {h for h in hrefs if h}
    return sorted(uniq, key=lambda h: ALL_MENUS.index(h) if h in ALL_MENUS else 999)


def sanitize_role_menus(raw: Any) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    if isinstance(raw, list | tuple):
        for item in raw:
            href = str(item or "").strip()
            if not href or href in seen:
                continue
            if href not in ALL_MENUS or href in ADMIN_ONLY_MENUS:
                continue
            seen.add(href)
            out.append(href)
    if "/" not in seen:
        out.insert(0, "/")
    return _sort_menus(out)


def menus_of_role(role: Any) -> list[str]:
    code = getattr(role, "code", None)
    if code == ADMIN_ROLE_CODE:
        return list(ALL_MENUS)
    raw = getattr(role, "menus", None)
    if isinstance(raw, list) and raw:
        return sanitize_role_menus(raw)
    if code in SEED_ROLE_MENUS:
        return list(SEED_ROLE_MENUS[code])
    return ["/"]


def resolve_menus(user: User) -> list[str]:
    """返回用户可访问的菜单 href 列表。"""
    if user_is_admin(user):
        return list(ALL_MENUS)

    allowed: set[str] = set()
    for role in user.roles or []:
        allowed.update(menus_of_role(role))
    allowed -= ADMIN_ONLY_MENUS
    if not allowed:
        return ["/"]
    return apply_history_menu(expand_quote_family(_sort_menus(allowed)))


def can_access_menu(user: User, href: str) -> bool:
    menus = set(resolve_menus(user))
    if href in menus:
        return True
    for m in menus:
        if m != "/" and href.startswith(m + "/"):
            return True
    return False


TENDER_LIBRARY_HREF = "/tender-library"
HISTORY_HREF = "/history-bids"


def apply_history_menu(menus: list[str]) -> list[str]:
    if "/tenders" not in menus or HISTORY_HREF in menus:
        return menus
    return _sort_menus([*menus, HISTORY_HREF])


def apply_tender_library_menu(menus: list[str], *, can_manage: bool) -> list[str]:
    kept = [h for h in menus if h != TENDER_LIBRARY_HREF]
    if not can_manage:
        return kept
    allowed = set(kept)
    allowed.add(TENDER_LIBRARY_HREF)
    return [h for h in ALL_MENUS if h in allowed]
