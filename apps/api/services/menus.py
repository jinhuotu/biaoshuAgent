"""用户菜单入口。保留原有导出，资料库权限只在组装登录菜单时查询。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from api.services.menu_policy import (
    ADMIN_ONLY_MENUS,
    ALL_MENUS,
    BUSINESS_MENUS,
    DEFAULT_NEW_ROLE_MENUS,
    HISTORY_HREF,
    SEED_ROLE_MENUS,
    TENDER_LIBRARY_HREF,
    apply_history_menu,
    apply_tender_library_menu,
    can_access_menu,
    expand_quote_family,
    menus_of_role,
    resolve_menus,
    sanitize_role_menus,
)
from api.services.permissions import user_is_admin
from common.errors import AppError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.user import User

__all__ = [
    "ADMIN_ONLY_MENUS",
    "ALL_MENUS",
    "BUSINESS_MENUS",
    "DEFAULT_NEW_ROLE_MENUS",
    "HISTORY_HREF",
    "SEED_ROLE_MENUS",
    "TENDER_LIBRARY_HREF",
    "apply_history_menu",
    "apply_tender_library_menu",
    "can_access_menu",
    "expand_quote_family",
    "menus_of_role",
    "resolve_menus",
    "resolve_menus_with_acl",
    "sanitize_role_menus",
    "user_is_admin",
]


async def _show_tender_library(db: AsyncSession, user: User) -> bool:
    """资料库入口来自旧库管理权或公司资料范围，具体读写仍由资源接口检查。"""
    if user_is_admin(user):
        return True

    from api.services.knowledge.access import PERM_MANAGE, TENDER_LIB_PUBLIC_ID, perms_for_base
    from api.services.knowledge.bases import get_base_by_public_id

    try:
        base = await get_base_by_public_id(db, TENDER_LIB_PUBLIC_ID)
        if PERM_MANAGE in await perms_for_base(db, user, base):
            return True
    except AppError:
        # 兼容没有旧资料库的部署，仍需核对当前用户的公司资料范围。
        pass

    from api.services.tenders.company_library import has_company_access

    return await has_company_access(db, user)


async def resolve_menus_with_acl(db: AsyncSession, user: User) -> list[str]:
    menus = resolve_menus(user)
    return apply_tender_library_menu(menus, can_manage=await _show_tender_library(db, user))
