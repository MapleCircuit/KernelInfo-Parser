"""api/app.py - FastAPI Application Factory for the Standalone AI API Service."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from api.config import (
    get_api_server_config,
    get_db_config,
    get_logging_config,
    refresh_default_repo_dir,
)
from api.mcp import router as mcp_router
from api.routers import oauth_router, v1_router
from api.security import ApiAuthMiddleware, ApiRequestLoggingMiddleware
from core.logging_setup import setup_api_logging
from db_engine.errors import QueryTimeoutError
from webapp.backend.security.middleware import (
    RepoContextMiddleware,
    SecurityHeadersMiddleware,
)

logger = logging.getLogger(__name__)


def _db_engine():
    """Engine class of `database.engine`; importing the pool bridge injects the pool configuration."""
    import webapp.backend.database.pool  # noqa: F401  (configure_pool side effect)
    from db_engine import get_db_engine

    return get_db_engine(get_db_config().get("engine"))


def startup_resources() -> None:
    """Validate shared disk caches and warm up DB pool for the HTTP lifespan and `api/mcp_stdio.py`."""
    try:
        from webapp.backend.services.disk_cache import ensure_fresh_disk_cache
        ensure_fresh_disk_cache()
    except Exception as exc:  # noqa: BLE001 - startup must not crash on cache housekeeping
        logger.warning("Startup disk cache validation skipped: %s", exc)
    try:
        _db_engine().warm_up()
    except Exception as exc:  # noqa: BLE001 - best-effort startup pre-warm
        logger.debug("Database pool startup pre-warm deferred: %s", exc)


def shutdown_resources() -> None:
    """Cancel jobs, shut the DB engine down, and stop the database SSH tunnel (HTTP lifespan and stdio)."""
    try:
        from webapp.backend.services.jobs import jobs

        jobs.cancel_all()
    except Exception as exc:  # noqa: BLE001 - shutdown best-effort cleanup
        logger.debug("Shutdown job cancellation skipped: %s", exc)
    try:
        _db_engine().shutdown()
    except Exception as exc:  # noqa: BLE001 - shutdown best-effort cleanup
        logger.debug("Shutdown DB engine skipped: %s", exc)
    try:
        from api.mcp_sessions import mcp_session_store

        mcp_session_store.close()
    except Exception as exc:  # noqa: BLE001 - shutdown best-effort cleanup
        logger.debug("Shutdown MCP session store close skipped: %s", exc)
    try:
        from core.ssh_tunnel import stop_ssh_tunnel

        stop_ssh_tunnel("database")
    except Exception as exc:  # noqa: BLE001 - shutdown best-effort cleanup
        logger.debug("Shutdown SSH tunnel skipped: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI application lifespan manager for DB pool warm-up and graceful shutdown."""
    if get_logging_config("api").get("enabled") and not any(
        getattr(h, "_kip_log_target", None) == "api" for h in logging.getLogger().handlers
    ):
        setup_api_logging()
    startup_resources()
    yield
    shutdown_resources()


def create_app() -> FastAPI:
    """Create and configure the standalone authenticated AI API FastAPI application."""
    refresh_default_repo_dir()
    setup_api_logging()
    app = FastAPI(
        title="KernelInfo-Parser AI & Programmatic API",
        version="1.0.0",
        description=(
            "Authenticated, read-only programmatic and AI agent introspection service "
            "for indexed kernel repositories, ASTs, symbols, history, Kconfig, maintainers, docs, man pages, and CVEs."
        ),
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    # No CORSMiddleware: programmatic/AI clients only, zero wildcard browser CORS.
    # Middleware order (added innermost -> outermost):
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(RepoContextMiddleware)
    app.add_middleware(ApiAuthMiddleware)
    app.add_middleware(ApiRequestLoggingMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(QueryTimeoutError)
    async def _handle_query_timeout(_request: Request, exc: QueryTimeoutError) -> JSONResponse:
        timeout_s = get_api_server_config().get("query_timeout_seconds", 75)
        return JSONResponse(
            status_code=504,
            content={
                "detail": {
                    "code": "query_timeout",
                    "status": 504,
                    "timeout_seconds": timeout_s,
                    "message": (
                        f"Query exceeded the server timeout ({timeout_s}s). "
                        "Narrow the scope (e.g., path, version, range, or limit) and retry."
                    ),
                    "reason": str(exc)[:240],
                }
            },
        )

    app.include_router(oauth_router)
    app.include_router(v1_router)
    # MCP Streamable HTTP (`POST /api/mcp`, `/api/mcp/core`, `/api/mcp/nodemap`) sits behind the same middleware stack as /api/v1/*.
    app.include_router(mcp_router)
    return app
