"""Owns the feed workers, keeps the latest bar per (symbol, timeframe), tracks a bot-side session CVD
and fans closed bars out to listeners (the plan tracker and the snapshot writer)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.config import Settings
from app.engine.sessions import bar_session
from app.feeds.base import TF_SECONDS, FeedBar, FeedWorker
from app.feeds.crypto import BinanceWorker, HyperliquidWorker

log = logging.getLogger("feeds.manager")
Listener = Callable[[FeedBar], Awaitable[None]]


@dataclass
class SessionFlow:
    session: str = "none"
    session_start_ms: int = 0
    cvd: float = 0.0
    source: str | None = None


class FeedManager:
    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg
        self.latest: dict[tuple[str, str], FeedBar] = {}
        self.flow: dict[str, SessionFlow] = {}
        self.atr: dict[tuple[str, str], float] = {}  # Wilder ATR(14), same as Pine's ta.atr(14)
        self._atr_n: dict[tuple[str, str], int] = {}
        self._atr_seed: dict[tuple[str, str], list[float]] = {}
        self.listeners: list[Listener] = []
        self.workers: list[FeedWorker] = []
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    # ---- wiring --------------------------------------------------------------------------------
    def add_listener(self, fn: Listener) -> None:
        self.listeners.append(fn)

    def known_symbols(self) -> set[str]:
        crypto = set(self.cfg.crypto_map) if self.cfg.crypto_provider != "off" else set()
        return crypto | set(self.cfg.push_symbols)

    def build_workers(self, client: httpx.AsyncClient) -> list[FeedWorker]:
        cfg = self.cfg
        if cfg.crypto_provider == "off":
            return []
        out: list[FeedWorker] = []
        for tv_sym, (market, ex_sym) in cfg.crypto_map.items():
            if cfg.crypto_provider == "binance":
                out.append(BinanceWorker(self.ingest, tv_sym, market, ex_sym, cfg.timeframes, cfg.feed_poll_seconds,
                                         client, cfg.binance_futures_base, cfg.binance_spot_base))
            elif market == "perp":
                coin = ex_sym.removesuffix("USDT").removesuffix("USD")
                out.append(HyperliquidWorker(self.ingest, tv_sym, coin, cfg.timeframes, cfg.feed_poll_seconds,
                                             client, cfg.hyperliquid_base))
        return out

    async def start(self) -> None:
        self._client = httpx.AsyncClient(headers={"User-Agent": "imperion-core-bot/2.5"})
        self.workers = self.build_workers(self._client)
        for w in self.workers:
            self._tasks.append(asyncio.create_task(w.run(self._stop), name=f"feed:{w.name}"))
        log.info("feeds started", extra={"workers": len(self.workers), "push_symbols": self.cfg.push_symbols})

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._client:
            await self._client.aclose()

    # ---- data path -----------------------------------------------------------------------------
    async def ingest(self, bar: FeedBar) -> None:
        async with self._lock:
            key = (bar.sym, bar.tf)
            prev = self.latest.get(key)
            if prev and bar.t <= prev.t:
                return  # duplicate or out-of-order bar
            self.latest[key] = bar
            self._update_atr(key, bar, prev)
            if bar.tf == self._flow_tf() and bar.delta is not None:
                self._update_flow(bar)
        for fn in self.listeners:
            try:
                await fn(bar)
            except Exception:  # a failing listener must not kill the feed
                log.exception("bar listener failed", extra={"sym": bar.sym, "tf": bar.tf})

    def _update_atr(self, key: tuple[str, str], bar: FeedBar, prev: FeedBar | None, n: int = 14) -> None:
        tr = bar.h - bar.l if prev is None else max(bar.h - bar.l, abs(bar.h - prev.c), abs(bar.l - prev.c))
        if key in self.atr:
            self.atr[key] = (self.atr[key] * (n - 1) + tr) / n
            return
        seed = self._atr_seed.setdefault(key, [])
        seed.append(tr)
        if len(seed) >= n:
            self.atr[key] = sum(seed[-n:]) / n

    def _flow_tf(self) -> str:
        return min(self.cfg.timeframes, key=lambda tf: TF_SECONDS.get(tf, 10**9))

    def _update_flow(self, bar: FeedBar) -> None:
        sess = bar_session(datetime.fromtimestamp(bar.t / 1000, UTC))
        f = self.flow.setdefault(bar.sym, SessionFlow())
        if sess != f.session:
            f.session, f.session_start_ms, f.cvd = sess, bar.t, 0.0
        f.cvd += bar.delta or 0.0
        f.source = bar.delta_source

    # ---- queries -------------------------------------------------------------------------------
    def last_bar(self, sym: str, tf: str | None = None) -> FeedBar | None:
        if tf:
            return self.latest.get((sym, tf))
        bars = [b for (s, _), b in self.latest.items() if s == sym]
        return max(bars, key=lambda b: b.close_ms) if bars else None

    def is_stale(self, sym: str, tf: str, now_ms: int | None = None) -> bool | None:
        """None when the symbol has no feed at all (nothing to judge), True/False otherwise."""
        if sym not in self.known_symbols():
            return None
        bar = self.latest.get((sym, tf))
        if bar is None:
            return True
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        return now_ms - bar.close_ms > self.cfg.stale_bar_factor * TF_SECONDS[tf] * 1000

    def status(self) -> dict:
        now_ms = int(time.time() * 1000)
        return {
            f"{s}:{tf}": {"bar_open": b.t, "age_s": round((now_ms - b.close_ms) / 1000), "close": b.c,
                          "stale": self.is_stale(s, tf, now_ms), "delta_source": b.delta_source}
            for (s, tf), b in sorted(self.latest.items())
        }
