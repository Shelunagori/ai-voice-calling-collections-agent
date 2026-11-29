"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .api import routes, telephony, ws_browser
from .config import Settings, get_settings
from .domain.clock import Clock, SystemClock
from .observability import configure_logging, correlation_id, metrics
from .persistence.db import check_persistence, init_schema, make_engine, verify_schema
from .persistence.repository import Repository
from .providers.factory import build_providers
from .runtime import Providers
from .shared import SharedStore, build_store
from .state import AppState

log = logging.getLogger(__name__)
MAX_BODY_BYTES = 64 * 1024


async def _shutdown_session(state: AppState, sess: Any) -> None:
    """A phone call on a shared store is handed off instead of hung up: its checkpoint is
    written, the media stream closes, and Twilio's <Redirect> continues the same call on a
    replica that is still running. Without a shared store the call ends as before."""
    from .domain.models import Channel

    handoff = (
        state.shared.shared
        and state.settings.call_resume_enabled
        and sess.c.state.channel == Channel.PHONE
        and not sess.c.state.ended
        and sess.checkpoint_sink is not None
    )
    if handoff:
        await sess.flush_checkpoint()
        await sess.end("server_handoff")
    else:
        await sess.end("server_shutdown")


def create_app(
    settings: Settings | None = None,
    providers: Providers | None = None,
    policy_clock: Clock | None = None,
    shared_store: SharedStore | None = None,
) -> FastAPI:
    """`providers` / `policy_clock` / `shared_store` are injection points for tests."""
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if s.app_env != "test":
            configure_logging(s.log_level)
        check_persistence(s)  # production/staging must not run on an ephemeral database
        engine = make_engine(s.database_url, s.db_pool_size, s.db_max_overflow)
        db_mode = await init_schema(engine, s.database_url, s.auto_migrate)
        db_revision = await verify_schema(engine, s, db_mode)
        repo = Repository(engine)
        if s.seed_demo_data:
            await repo.seed_demo_data()
        provs = providers or build_providers(s)
        shared = shared_store or build_store(s.redis_url)
        state = AppState(
            shared=shared,
            settings=s,
            repo=repo,
            providers=provs,
            db_mode=db_mode,
            db_revision=db_revision,
            policy_clock=policy_clock or SystemClock(),
        )
        app.state.app_state = state
        await shared.start_control(state.instance_id, lambda msg: telephony.handle_control(state, msg))
        prewarm = getattr(provs.tts, "prewarm", None)
        if prewarm is not None and s.tts_cache_prewarm and provs.labels.get("tts", "mock") != "mock":
            # Background: startup never waits on the TTS provider.
            t = asyncio.create_task(prewarm(["en", "ja"]))
            state.background.add(t)
            t.add_done_callback(state.background.discard)
        purge = asyncio.create_task(_retention_loop(repo))
        log.info(
            "startup",
            extra={
                "providers": provs.labels,
                "db_mode": db_mode,
                "db_backend": s.database_backend,
                "db_durable": s.database_durable,
                "db_revision": db_revision,
                "env": s.app_env,
                "shared_store": shared.kind,
                "instance_id": state.instance_id,
            },
        )
        try:
            yield
        finally:
            # Graceful shutdown: stop accepting sessions, end live ones cleanly.
            state.draining = True
            purge.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await purge
            for sess in list(state.sessions.values()):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(_shutdown_session(state, sess), 5)
            # Let transport handlers flush their recorders before the engine goes away.
            for _ in range(100):
                if not state.sessions and not state.closing:
                    break
                await asyncio.sleep(0.05)
            for p in (provs.llm, provs.tts, provs.telephony):
                closer = getattr(p, "aclose", None)
                if closer:
                    with contextlib.suppress(Exception):
                        await closer()
            for t in list(state.background):
                t.cancel()
            await shared.close()
            await engine.dispose()

    app = FastAPI(title="AI Voice Collections Agent (portfolio POC)", version=__version__, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        correlation_id.set(rid[:64])
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "payload too large"}, status_code=413)
        try:
            response = await call_next(request)
        except Exception:
            metrics.inc("http_errors", {"path": request.url.path[:40]})
            log.exception("unhandled_error")
            return JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        metrics.inc("http_requests", {"status": str(response.status_code)[0] + "xx"})
        return response

    app.include_router(routes.router)
    app.include_router(ws_browser.router)
    app.include_router(telephony.router)
    from .api import evaluation as eval_routes

    app.include_router(eval_routes.router)
    return app


async def _retention_loop(repo: Repository) -> None:
    while True:
        try:
            n = await repo.purge_expired_transcripts()
            if n:
                log.info("transcripts_purged", extra={"rows": n})
        except Exception:
            log.exception("retention_purge_failed")
        await asyncio.sleep(6 * 3600)


def _app_factory() -> FastAPI:
    return create_app()
