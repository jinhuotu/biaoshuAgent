"""FastAPI 应用工厂。

中间件顺序（后 add 的在最外层）：
  CORS → 请求诊断 → OperationLog → JWT
在 CORS 内处理异常，保证 401、500 等响应也带跨域头。
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.diagnostics import install_diagnostics
from api.middleware import JwtAuthMiddleware, OperationLogMiddleware
from api.routers import (
    agents,
    ai,
    audit,
    auth,
    bid_gen,
    cablepkg,
    health,
    knowledge,
    layouts,
    mcp_servers,
    models,
    prompts,
    quotes,
    roles,
    tender_package,
    tender_workbench,
    tenders,
    users,
    workflows,
)
from common import __version__
from common.config import get_settings
from common.logging import setup_logging


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """启动时滚动清理过期审计日志，避免库无限膨胀。"""
    from api.main import log_startup_config

    log = logging.getLogger("api.app")
    try:
        from db.session import wait_for_db

        await wait_for_db()
    except Exception:  # noqa: BLE001
        log.exception("mysql unavailable at startup; skip maintenance jobs")
        log_startup_config()
        yield
        return
    try:
        from api.services import audit as audit_svc
        from common.logging import purge_expired_log_files

        deleted = await audit_svc.purge_expired_logs()
        files = purge_expired_log_files()
        log.info(
            "log purge on startup operations=%s logins=%s files=%s retention_days=%s",
            deleted.get("operations", 0),
            deleted.get("logins", 0),
            files,
            audit_svc.retention_days(),
        )
    except Exception:  # noqa: BLE001
        log.exception("audit purge on startup failed")
    try:
        from api.services.knowledge.ingest import fail_stale_parsing_documents
        from api.services.knowledge.queue import start_ingest_worker

        n = await fail_stale_parsing_documents()
        log.info("kb stale parsing marked failed count=%s", n)
        start_ingest_worker()
    except Exception:  # noqa: BLE001
        log.exception("kb stale parsing reclaim failed")
    try:
        from api.services.prompts import configs as prompt_configs
        from db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            await prompt_configs.ensure_seed_prompt(db)
    except Exception:  # noqa: BLE001
        log.exception("prompt seed sync failed")
    log_startup_config()
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging(settings.effective_log_level)

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="伟泰智能体交互系统 - 主业务 API",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=_lifespan,
    )

    app.add_middleware(JwtAuthMiddleware, api_prefix=settings.api_prefix)
    app.add_middleware(OperationLogMiddleware, api_prefix=settings.api_prefix)
    install_diagnostics(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )

    app.include_router(health.router)
    app.include_router(health.router, prefix=settings.api_prefix)
    app.include_router(auth.router, prefix=settings.api_prefix)
    app.include_router(users.router, prefix=settings.api_prefix)
    app.include_router(roles.router, prefix=settings.api_prefix)
    app.include_router(audit.router, prefix=settings.api_prefix)
    app.include_router(models.router, prefix=settings.api_prefix)
    app.include_router(prompts.router, prefix=settings.api_prefix)
    app.include_router(mcp_servers.router, prefix=settings.api_prefix)
    app.include_router(agents.router, prefix=settings.api_prefix)
    app.include_router(knowledge.router, prefix=settings.api_prefix)
    app.include_router(layouts.router, prefix=settings.api_prefix)
    app.include_router(tender_workbench.router, prefix=settings.api_prefix)
    app.include_router(tenders.router, prefix=settings.api_prefix)
    app.include_router(tender_package.router, prefix=settings.api_prefix)
    app.include_router(cablepkg.router, prefix=settings.api_prefix)
    app.include_router(bid_gen.router, prefix=settings.api_prefix)
    app.include_router(quotes.router, prefix=settings.api_prefix)
    app.include_router(workflows.router, prefix=settings.api_prefix)
    app.include_router(ai.router, prefix=settings.api_prefix)

    return app


app = create_app()
