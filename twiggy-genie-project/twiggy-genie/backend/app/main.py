import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.types import ASGIApp, Receive, Scope, Send

from app.accounts import AccountError, AccountService
from app.api import accounts, chat, commerce
from app.api.deps import RateLimiter, Services
from app.clock import Clock, clock_from_settings
from app.commerce.service import CommerceService
from app.config import Settings, get_settings
from app.db import make_engine, make_session_factory
from app.genie.agent import Genie
from app.genie.llm import LLM
from app.genie.store import GenieStore
from app.mcp_server import create_mcp_app, create_mcp_server

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
# Request lines at INFO would log a line per model and MCP call.
for noisy in ("alembic", "httpx", "httpx2", "mcp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


class McpTrailingSlash:
    """Serve /mcp/ as /mcp. A redirect would make some MCP clients drop the POST body or token."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/mcp/":
            scope = scope | {"path": "/mcp", "raw_path": b"/mcp"}
        await self.app(scope, receive, send)


def create_app(
    settings: Settings | None = None, *, clock: Clock | None = None, llm: LLM | None = None
) -> FastAPI:
    settings = settings or get_settings()
    clock = clock or clock_from_settings(settings)
    engine = make_engine(settings.database_url)
    sessions = make_session_factory(engine)
    commerce_service = CommerceService(sessions, settings, clock)
    account_service = AccountService(sessions, settings, clock)
    mcp = create_mcp_server(settings, commerce_service, account_service)
    mcp_app = create_mcp_app(mcp, settings)
    genie = Genie(
        settings,
        commerce_service,
        account_service,
        GenieStore(sessions, clock),
        llm or LLM(settings),
        mcp_app,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # A mounted app's own lifespan never runs, so the host starts the MCP session manager.
        async with mcp.session_manager.run():
            yield
        await genie.close()
        engine.dispose()

    app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)
    app.state.services = Services(
        settings=settings,
        clock=clock,
        engine=engine,
        commerce=commerce_service,
        accounts=account_service,
        genie=genie,
        auth_limiter=RateLimiter(settings.auth_attempts_per_minute),
        chat_limiter=RateLimiter(settings.chat_turns_per_minute),
    )
    app.add_middleware(McpTrailingSlash)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_origin_regex=settings.cors_origin_regex or None,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Last-Event-ID",
            "Mcp-Method",
            "Mcp-Name",
            "Mcp-Protocol-Version",
            "Mcp-Session-Id",
        ],
        expose_headers=["Mcp-Session-Id"],
    )

    @app.exception_handler(AccountError)
    async def _account_error(_: Request, exc: AccountError) -> JSONResponse:
        return JSONResponse({"detail": exc.message}, exc.status)

    @app.get("/health", tags=["ops"])
    async def health() -> JSONResponse:
        def ping() -> None:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))

        try:
            await run_in_threadpool(ping)
        except Exception:
            logging.getLogger(__name__).exception("Health check could not reach the database")
            return JSONResponse({"status": "database_unavailable"}, 503)
        return JSONResponse({"status": "ok"})

    app.include_router(accounts.router)
    app.include_router(commerce.router)
    app.include_router(chat.router)
    # Mounted at "/" because the MCP app already serves /mcp; mounting at "/mcp" would double it.
    app.mount("/", mcp_app)
    return app
