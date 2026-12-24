"""FastAPI application: webhooks, health, stats. Start with `uvicorn app.main:app`."""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.ai.claude_gate import ClaudeGate, DisabledGate
from app.config import Settings, get_settings
from app.db import Repo, create_pool, migrate
from app.execution.executor import make_executor
from app.feeds.base import TF_SECONDS, FeedBar, clv_delta
from app.feeds.manager import FeedManager
from app.logging_setup import setup_logging
from app.pipeline import Pipeline
from app.schemas import CoreXSignal, PushedBar

log = logging.getLogger("app")
TV_TF_TO_FEED = {"15": "15m", "60": "1h", "240": "4h", "720": "12h", "15m": "15m", "1h": "1h", "4h": "4h",
                 "12h": "12h"}


def build_app(cfg: Settings | None = None, *, gate=None, start_feeds: bool = True) -> FastAPI:
    cfg = cfg or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(cfg.log_level)
        if not cfg.webhook_token:
            raise RuntimeError("WEBHOOK_TOKEN is not set; refusing to start with open webhooks")
        pool = await create_pool(cfg.database_url)
        await migrate(pool)
        repo = Repo(pool)
        feeds = FeedManager(cfg)
        the_gate = gate or (ClaudeGate(cfg) if cfg.claude_gate_enabled else DisabledGate())
        pipeline = Pipeline(cfg, repo, feeds, the_gate, make_executor(cfg))
        pipeline.start()
        if start_feeds:
            await feeds.start()
        app.state.cfg, app.state.repo, app.state.feeds, app.state.pipeline = cfg, repo, feeds, pipeline
        log.info("started", extra={"dry_run": cfg.dry_run, "kill_switch": cfg.kill_switch,
                                   "live_execution": cfg.live_execution_allowed,
                                   "claude_gate": cfg.claude_gate_enabled, "model": cfg.anthropic_model,
                                   "crypto_provider": cfg.crypto_provider})
        try:
            yield
        finally:
            await pipeline.stop()
            await feeds.stop()
            await pool.close()

    app = FastAPI(title="imperion-core-bot", version="2.5.0", lifespan=lifespan)

    def auth(request: Request, token: str = Query(default="")) -> None:
        if not hmac.compare_digest(token.encode(), cfg.webhook_token.encode()):
            raise HTTPException(status_code=401, detail="bad token")
        if cfg.tv_ip_allowlist_enabled:
            fwd = request.headers.get("x-forwarded-for", "")
            ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")
            if ip not in cfg.tv_ips:
                raise HTTPException(status_code=403, detail="source not allowed")

    @app.post("/webhook/tradingview", dependencies=[Depends(auth)])
    async def tradingview(sig: CoreXSignal, request: Request) -> JSONResponse:
        status, signal_id = await request.app.state.pipeline.accept(sig)
        code = 202 if status == "queued" else 200
        return JSONResponse({"status": status, "signal_id": signal_id, "dry_run": cfg.dry_run}, status_code=code)

    @app.post("/webhook/bar", dependencies=[Depends(auth)])
    async def pushed_bar(bar: PushedBar, request: Request) -> dict:
        tf = TV_TF_TO_FEED.get(bar.tf)
        if tf is None or tf not in TF_SECONDS:
            raise HTTPException(status_code=422, detail=f"unsupported timeframe {bar.tf!r}")
        if bar.sym not in cfg.push_symbols:
            raise HTTPException(status_code=422, detail=f"{bar.sym} is not in PUSH_FEEDS")
        fb = FeedBar(bar.sym, tf, bar.t, bar.o, bar.h, bar.l, bar.c, bar.v,
                     delta=clv_delta(bar.o, bar.h, bar.l, bar.c, bar.v), delta_source="clv")
        await request.app.state.feeds.ingest(fb)
        return {"status": "ok"}

    @app.get("/healthz")
    async def healthz(request: Request) -> dict:
        await request.app.state.repo.pool.fetchval("SELECT 1")
        return {"ok": True, "dry_run": cfg.dry_run, "kill_switch": cfg.kill_switch,
                "live_execution": cfg.live_execution_allowed}

    @app.get("/stats", dependencies=[Depends(auth)])
    async def stats(request: Request) -> dict:
        return await request.app.state.repo.stats()

    @app.get("/feeds", dependencies=[Depends(auth)])
    async def feeds_status(request: Request) -> dict:
        return request.app.state.feeds.status()

    return app


app = build_app()  # uvicorn entry point; nothing connects until startup
