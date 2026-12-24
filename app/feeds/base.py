"""Live-feed interface shared by every market data source.

A worker produces closed bars plus order-flow context for one symbol and hands them to the
FeedManager through `on_bar`. Order flow is labelled by origin so that nobody mistakes a proxy for
exchange-reported data:
  - delta_source "taker": Binance kline taker-buy volume (exchange-reported aggressor split);
  - delta_source "clv":   close-location estimate (no tape available, e.g. CFD bars);
  - oi / funding come from the exchange's REST endpoints where they exist, otherwise None.
"""

from __future__ import annotations

import abc
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

TF_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "12h": 43200}


@dataclass(frozen=True)
class FeedBar:
    sym: str  # TradingView symbol, e.g. BTCUSDT.P or XAUUSD
    tf: str  # 15m | 1h | 4h | 12h
    t: int  # open time, ms
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float
    delta: float | None = None
    delta_source: str | None = None
    oi: float | None = None
    funding: float | None = None

    @property
    def close_ms(self) -> int:
        return self.t + TF_SECONDS[self.tf] * 1000


def clv_delta(o: float, h: float, low: float, c: float, v: float) -> float:
    """Close-location value x volume: the same estimate the indicator uses when no tape exists."""
    if h <= low:
        return 0.0
    clv = max(-1.0, min(1.0, (2.0 * c - h - low) / (h - low)))
    return v * clv


BarCallback = Callable[[FeedBar], Awaitable[None]]


class FeedWorker(abc.ABC):
    """One asyncio task per worker. `run` must return promptly once `stop` is set."""

    name: str = "feed"

    def __init__(self, on_bar: BarCallback) -> None:
        self.on_bar = on_bar

    @abc.abstractmethod
    async def run(self, stop: asyncio.Event) -> None: ...
