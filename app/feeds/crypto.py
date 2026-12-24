"""Crypto live feeds (spot / perp) polled from public REST endpoints with httpx.

Two providers, chosen with CRYPTO_PROVIDER:
  - binance:     klines (with taker-buy volume -> exchange-reported delta), open interest and the last
                 funding rate for perps. Binance answers HTTP 451 from restricted locations; the worker
                 logs it and the feed goes stale, which makes the deterministic checks reject signals.
  - hyperliquid: candles (no taker split -> CLV delta estimate), open interest and funding from
                 metaAndAssetCtxs. Perps only.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from app.feeds.base import TF_SECONDS, BarCallback, FeedBar, FeedWorker, clv_delta

log = logging.getLogger("feeds.crypto")


class _PollingWorker(FeedWorker):
    def __init__(self, on_bar: BarCallback, tv_sym: str, tfs: list[str], poll_s: float,
                 client: httpx.AsyncClient) -> None:
        super().__init__(on_bar)
        self.tv_sym = tv_sym
        self.tfs = tfs
        self.poll_s = poll_s
        self.client = client
        self.last_t: dict[str, int] = {}

    async def poll_once(self) -> int:
        raise NotImplementedError  # pragma: no cover - implemented by subclasses

    async def run(self, stop: asyncio.Event) -> None:
        backoff = self.poll_s
        while not stop.is_set():
            try:
                await self.poll_once()
                backoff = self.poll_s
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                log.error("feed http error", extra={"feed": self.name, "sym": self.tv_sym, "status": code,
                                                    "body": exc.response.text[:200]})
                backoff = min(300.0, backoff * 2) if code in (418, 429, 451) else self.poll_s
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                log.warning("feed poll failed", extra={"feed": self.name, "sym": self.tv_sym, "err": repr(exc)})
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except TimeoutError:
                pass

    def _fresh(self, tf: str, t: int, now_ms: int) -> bool:
        """Closed and not yet emitted."""
        closed = t + TF_SECONDS[tf] * 1000 <= now_ms
        return closed and t > self.last_t.get(tf, -1)


class BinanceWorker(_PollingWorker):
    name = "binance"

    def __init__(self, on_bar: BarCallback, tv_sym: str, market: str, ex_sym: str, tfs: list[str], poll_s: float,
                 client: httpx.AsyncClient, futures_base: str, spot_base: str) -> None:
        super().__init__(on_bar, tv_sym, tfs, poll_s, client)
        self.market = market
        self.ex_sym = ex_sym
        self.futures_base = futures_base.rstrip("/")
        self.spot_base = spot_base.rstrip("/")

    async def _get(self, url: str, params: dict) -> object:
        r = await self.client.get(url, params=params, timeout=10.0)
        r.raise_for_status()
        return r.json()

    async def _perp_context(self) -> tuple[float | None, float | None]:
        if self.market != "perp":
            return None, None
        oi = await self._get(f"{self.futures_base}/fapi/v1/openInterest", {"symbol": self.ex_sym})
        prem = await self._get(f"{self.futures_base}/fapi/v1/premiumIndex", {"symbol": self.ex_sym})
        return float(oi["openInterest"]), float(prem["lastFundingRate"])

    async def poll_once(self) -> int:
        now_ms = int(time.time() * 1000)
        url = (f"{self.futures_base}/fapi/v1/klines" if self.market == "perp"
               else f"{self.spot_base}/api/v3/klines")
        emitted = 0
        oi = funding = None
        context_done = False
        for tf in self.tfs:
            rows = await self._get(url, {"symbol": self.ex_sym, "interval": tf, "limit": 3})
            for row in rows:  # [openTime, o, h, l, c, vol, closeTime, quoteVol, trades, takerBuyBase, ...]
                t = int(row[0])
                if not self._fresh(tf, t, now_ms):
                    continue
                if not context_done:
                    oi, funding = await self._perp_context()
                    context_done = True
                vol, taker_buy = float(row[5]), float(row[9])
                bar = FeedBar(self.tv_sym, tf, t, float(row[1]), float(row[2]), float(row[3]), float(row[4]), vol,
                              delta=2.0 * taker_buy - vol, delta_source="taker", oi=oi, funding=funding)
                self.last_t[tf] = t
                await self.on_bar(bar)
                emitted += 1
        return emitted


HL_INTERVALS = {"15m": "15m", "1h": "1h", "4h": "4h", "12h": "12h"}


class HyperliquidWorker(_PollingWorker):
    name = "hyperliquid"

    def __init__(self, on_bar: BarCallback, tv_sym: str, coin: str, tfs: list[str], poll_s: float,
                 client: httpx.AsyncClient, base: str = "https://api.hyperliquid.xyz") -> None:
        super().__init__(on_bar, tv_sym, tfs, poll_s, client)
        self.coin = coin
        self.url = base.rstrip("/") + "/info"

    async def _post(self, body: dict) -> object:
        r = await self.client.post(self.url, json=body, timeout=10.0)
        r.raise_for_status()
        return r.json()

    async def _context(self) -> tuple[float | None, float | None]:
        meta, ctxs = await self._post({"type": "metaAndAssetCtxs"})
        for asset, ctx in zip(meta["universe"], ctxs, strict=False):
            if asset["name"] == self.coin:
                return float(ctx["openInterest"]), float(ctx["funding"])
        return None, None

    async def poll_once(self) -> int:
        now_ms = int(time.time() * 1000)
        emitted = 0
        oi = funding = None
        context_done = False
        for tf in self.tfs:
            span = TF_SECONDS[tf] * 1000 * 3
            rows = await self._post({"type": "candleSnapshot",
                                     "req": {"coin": self.coin, "interval": HL_INTERVALS[tf],
                                             "startTime": now_ms - span, "endTime": now_ms}})
            for row in rows:
                t = int(row["t"])
                if not self._fresh(tf, t, now_ms):
                    continue
                if not context_done:
                    oi, funding = await self._context()
                    context_done = True
                o, h, low, c, v = (float(row[k]) for k in ("o", "h", "l", "c", "v"))
                bar = FeedBar(self.tv_sym, tf, t, o, h, low, c, v, delta=clv_delta(o, h, low, c, v),
                              delta_source="clv", oi=oi, funding=funding)
                self.last_t[tf] = t
                await self.on_bar(bar)
                emitted += 1
        return emitted
