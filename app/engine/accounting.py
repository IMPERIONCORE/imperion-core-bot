"""Zero-cost R-multiple P1 accounting, a line-by-line port of CORE-X-2.5 ("ÖNCE ÇIKIŞ (P1 sırası)").

Per closed bar, in this order:
  1. stop / TP1 / TP2 / TP3 / expiry are tested against the bar's high and low;
  2. if the stop and a target are both inside one bar, sub-bars (when given) decide which came first,
     otherwise the stop wins (the indicator's conservative default);
  3. TP1 books a partial at +1R and, for models B/C/D, moves the stop to entry;
  4. TP2 books a partial at +2R;
  5. model D trails the stop by trail_k x ATR after TP1;
  6. stop, TP3 or expiry closes the rest: exit R = realized + remaining x tail R.
Costs are zero (feePct = spreadBp = slipTicks = carryPct = 0 in the indicator).

Quirk kept on purpose: model A ("Tam 1R/2R/3R") also takes the 0.33 partials at TP1/TP2 and only
differs from B by not moving the stop to entry — that is what the Pine code does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ExitModel = Literal["A", "B", "C", "D"]


@dataclass(frozen=True)
class Bar:
    t: int  # open time, ms
    o: float
    h: float
    l: float  # noqa: E741
    c: float


@dataclass
class Plan:
    side: int  # +1 long, -1 short
    entry: float
    sl: float
    tp1: float
    tp2: float
    tp3: float
    exit_model: ExitModel = "B"
    plan_bars: int = 100
    trail_k: float = 2.0
    risk: float = 0.0
    bars_seen: int = 0
    tp1_hit: bool = False
    tp2_hit: bool = False
    rem_qty: float = 1.0
    realized_r: float = 0.0
    closed: bool = False
    close_reason: str | None = None
    exit_r: float | None = None
    exit_price: float | None = None
    events: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.side not in (1, -1):
            raise ValueError("side must be +1 or -1")
        if self.risk <= 0:
            self.risk = abs(self.entry - self.sl)
        if self.risk <= 0:
            raise ValueError("entry and stop must differ")

    def _part(self) -> float:
        return 0.25 if self.exit_model == "D" else 0.33

    def on_bar(self, bar: Bar, atr: float | None = None, sub_bars: list[Bar] | None = None) -> list[str]:
        """Apply one closed bar (bars after the signal bar). Returns the events it produced."""
        if self.closed:
            return []
        self.bars_seen += 1
        d = self.side
        out: list[str] = []

        hit_sl = bar.l <= self.sl if d == 1 else bar.h >= self.sl
        hit_t1 = (not self.tp1_hit) and (bar.h >= self.tp1 if d == 1 else bar.l <= self.tp1)
        hit_t2 = (not self.tp2_hit) and (bar.h >= self.tp2 if d == 1 else bar.l <= self.tp2)
        hit_t3 = bar.h >= self.tp3 if d == 1 else bar.l <= self.tp3
        expired = self.bars_seen >= self.plan_bars

        if sub_bars and hit_sl and (hit_t1 or hit_t2 or hit_t3):
            for sb in sub_bars:
                s_stop = sb.l <= self.sl if d == 1 else sb.h >= self.sl
                s_tp1 = (not self.tp1_hit) and (sb.h >= self.tp1 if d == 1 else sb.l <= self.tp1)
                if s_stop:
                    hit_t1 = hit_t2 = hit_t3 = False
                    break
                if s_tp1:
                    hit_sl = False
                    break

        if hit_t1 and not hit_sl:
            self.tp1_hit = True
            part = self._part()
            self.realized_r += part * 1.0
            self.rem_qty -= part
            if self.exit_model in ("B", "C", "D"):
                self.sl = self.entry
            out.append("tp1")

        if hit_t2 and not hit_sl:
            self.tp2_hit = True
            part = self._part()
            self.realized_r += part * 2.0
            self.rem_qty -= part
            out.append("tp2")

        if self.exit_model == "D" and self.tp1_hit and atr is not None and atr > 0:
            trail = bar.c - self.trail_k * atr if d == 1 else bar.c + self.trail_k * atr
            self.sl = max(self.sl, trail) if d == 1 else min(self.sl, trail)

        if hit_t3 and not hit_sl:
            out.append("tp3")

        if hit_sl or hit_t3 or expired:
            close_px = self.sl if hit_sl else self.tp3 if hit_t3 else bar.c
            tail_r = d * (close_px - self.entry) / self.risk
            self.exit_r = round(self.realized_r + self.rem_qty * tail_r, 6)
            self.exit_price = close_px
            self.close_reason = "sl" if hit_sl else "tp3" if hit_t3 else "expired"
            self.closed = True
            self.rem_qty = 0.0
            out.append(f"close:{self.close_reason}")

        self.events.extend(out)
        return out


@dataclass
class Ledger:
    """Running P1 statistics, as in the indicator's statTrades / statWins / statSumR."""

    trades: int = 0
    wins: int = 0
    losses: int = 0
    sum_r: float = 0.0

    def book(self, exit_r: float) -> None:
        self.trades += 1
        self.sum_r += exit_r
        if exit_r > 0:
            self.wins += 1
        elif exit_r < 0:
            self.losses += 1

    @property
    def win_rate(self) -> float:
        return 100.0 * self.wins / self.trades if self.trades else 0.0

    @property
    def avg_r(self) -> float:
        return self.sum_r / self.trades if self.trades else 0.0
