"""Signal pipeline and plan tracker.

Webhook -> insert (idempotent) -> queue -> deterministic checks -> Claude gate -> plan + executor.
The webhook answers as soon as the row is stored (TradingView gives a webhook about 3 seconds);
the gate runs in a background worker.

Every closed feed bar advances the open plans of that symbol and timeframe through the P1 port.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from app.ai.claude_gate import GateContext, assert_prices_untouched
from app.config import Settings
from app.db import Repo
from app.engine.accounting import Bar, Plan
from app.engine.checks import TV_TF_SECONDS, TV_TO_FEED, run_checks
from app.engine.sessions import primary_session
from app.execution.executor import Executor
from app.feeds.base import FeedBar
from app.feeds.manager import FeedManager
from app.schemas import CoreXSignal

log = logging.getLogger("pipeline")


@dataclass
class Job:
    signal_id: int
    sig: CoreXSignal
    received_ms: int


class Pipeline:
    def __init__(self, cfg: Settings, repo: Repo, feeds: FeedManager, gate, executor: Executor) -> None:
        self.cfg = cfg
        self.repo = repo
        self.feeds = feeds
        self.gate = gate
        self.executor = executor
        self.queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=200)
        self._task: asyncio.Task | None = None
        self._plan_lock = asyncio.Lock()

    # ---- lifecycle -----------------------------------------------------------------------------
    def start(self) -> None:
        self._task = asyncio.create_task(self._worker(), name="signal-worker")
        self.feeds.add_listener(self.on_bar)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def drain(self) -> None:
        """Wait until every queued signal is processed (used by tests)."""
        await self.queue.join()

    # ---- ingestion -----------------------------------------------------------------------------
    async def accept(self, sig: CoreXSignal) -> tuple[str, int | None]:
        now = datetime.now(UTC)
        signal_id = await self.repo.insert_signal(sig, primary_session(now))
        if signal_id is None:
            log.info("duplicate signal ignored", extra={"sym": sig.sym, "key": sig.idempotency_key()[:16]})
            return "duplicate", None
        await self.queue.put(Job(signal_id, sig, int(now.timestamp() * 1000)))
        log.info("signal queued", extra={"signal_id": signal_id, "sym": sig.sym, "side": sig.side, "score": sig.score})
        return "queued", signal_id

    async def _worker(self) -> None:
        while True:
            job = await self.queue.get()
            try:
                await self.process(job)
            except Exception:
                log.exception("signal processing failed", extra={"signal_id": job.signal_id})
                await self.repo.finish_signal(job.signal_id, "error", ["internal_error"])
            finally:
                self.queue.task_done()

    # ---- decision ------------------------------------------------------------------------------
    async def process(self, job: Job) -> str:
        sig, cfg = job.sig, self.cfg
        feed_tf = TV_TO_FEED.get(sig.tf, "1h")
        bar = self.feeds.last_bar(sig.sym, feed_tf) or self.feeds.last_bar(sig.sym)
        stale = self.feeds.is_stale(sig.sym, feed_tf)
        now_ms = int(time.time() * 1000)
        # Entry is the signal bar's close. The feed usually still holds the bar before it when the alert
        # lands, and that close is legitimately far from entry, so drift is judged only on newer bars.
        tf_ms = TV_TF_SECONDS.get(sig.tf, 3600) * 1000
        signal_close_ms = sig.ts or (job.received_ms // tf_ms) * tf_ms
        drift_price = bar.c if bar and bar.close_ms >= signal_close_ms else None
        async with self._plan_lock:
            open_plans = await self.repo.open_plans()
        res = run_checks(sig, cfg, open_plans=len(open_plans),
                         open_on_symbol=any(p.sym == sig.sym for p in open_plans),
                         today_r=await self.repo.today_r(), last_price=drift_price,
                         feed_stale=stale, now_ms=now_ms)
        if not res.ok:
            await self.repo.finish_signal(job.signal_id, "rejected", res.reasons)
            log.info("signal rejected (deterministic)", extra={"signal_id": job.signal_id, "reasons": res.reasons})
            return "rejected"

        flow = self.feeds.flow.get(sig.sym)
        ctx = GateContext(
            session_bot=primary_session(datetime.fromtimestamp(job.received_ms / 1000, UTC)),
            last_price=bar.c if bar else None,
            feed_age_s=round((now_ms - bar.close_ms) / 1000, 1) if bar else None,
            feed_stale=stale,
            bot_session_cvd=flow.cvd if flow else None,
            bot_cvd_source=flow.source if flow else None,
            open_interest=bar.oi if bar else None,
            funding_rate=bar.funding if bar else None,
        )
        verdict = await self.gate.review(sig, ctx)
        await self.repo.record_gate(job.signal_id, verdict.model, "approve" if verdict.approved else "reject",
                                    verdict.reasons, verdict.confidence, verdict.note, verdict.latency_ms,
                                    verdict.stop_reason, verdict.fallback)
        if not verdict.approved:
            await self.repo.finish_signal(job.signal_id, "rejected", [f"gate:{r}" for r in verdict.reasons])
            return "rejected"

        # Deterministic plan, built from the payload only.
        plan = Plan(side=sig.direction, entry=sig.entry, sl=sig.sl, tp1=sig.tp1, tp2=sig.tp2, tp3=sig.tp3,
                    exit_model=cfg.exit_model, plan_bars=cfg.plan_bars, trail_k=cfg.trail_k)
        assert_prices_untouched(sig, plan.entry, plan.sl, (plan.tp1, plan.tp2, plan.tp3))
        # The alert fires at the close of the signal bar, so that bar opened one timeframe before the
        # boundary at or below the receive time. Bars up to and including it are skipped by the tracker.
        signal_bar_t = signal_close_ms - tf_ms
        async with self._plan_lock:
            plan_id = await self.repo.open_plan(job.signal_id, sig, plan, signal_bar_t)
        result = await self.executor.submit(plan_id, sig.sym, plan)
        await self.repo.record_execution(plan_id, result.mode, result.status, result.request, result.response)
        await self.repo.finish_signal(job.signal_id, "approved", verdict.reasons)
        log.info("signal approved", extra={"signal_id": job.signal_id, "plan_id": plan_id, "exec": result.status})
        return "approved"

    # ---- plan tracking -------------------------------------------------------------------------
    async def on_bar(self, fb: FeedBar) -> None:
        await self.repo.save_bar(fb)
        async with self._plan_lock:
            for sp in await self.repo.open_plans(fb.sym):
                if TV_TO_FEED.get(sp.tf, "1h") != fb.tf:
                    continue
                if sp.last_bar_t is not None and fb.t <= sp.last_bar_t:
                    continue
                sp.plan.trail_k = self.cfg.trail_k
                atr = self.feeds.atr.get((fb.sym, fb.tf))
                events = sp.plan.on_bar(Bar(fb.t, fb.o, fb.h, fb.l, fb.c), atr=atr)
                await self.repo.save_plan(sp, fb.t)
                if events:
                    log.info("plan update", extra={"plan_id": sp.id, "sym": sp.sym, "events": events,
                                                   "exit_r": sp.plan.exit_r})
