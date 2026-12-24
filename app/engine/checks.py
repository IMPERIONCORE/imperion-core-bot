"""Deterministic checks that run before the Claude gate. They never change prices; they only accept or
reject with machine-readable reason codes."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.config import Settings
from app.schemas import CoreXSignal

# Chart timeframe as TradingView sends it in `tf` (timeframe.period) -> seconds.
TV_TF_SECONDS = {
    "1": 60, "3": 180, "5": 300, "15": 900, "30": 1800, "45": 2700,
    "60": 3600, "120": 7200, "180": 10800, "240": 14400, "720": 43200,
    "D": 86400, "1D": 86400, "W": 604800, "1W": 604800,
}
# Feed timeframe names -> TradingView `tf`.
FEED_TO_TV = {"15m": "15", "1h": "60", "4h": "240", "12h": "720"}
TV_TO_FEED = {v: k for k, v in FEED_TO_TV.items()}


@dataclass
class CheckResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)

    def fail(self, code: str) -> None:
        self.ok = False
        self.reasons.append(code)


def ladder_ok(sig: CoreXSignal, tol: float) -> bool:
    """CORE-X builds SL at -1R and TP1/TP2/TP3 at +1R/+2R/+3R from the entry."""
    d = sig.direction
    risk = d * (sig.entry - sig.sl)
    if risk <= 0:
        return False
    for k, tp in ((1, sig.tp1), (2, sig.tp2), (3, sig.tp3)):
        if abs(d * (tp - sig.entry) - k * risk) > tol * risk + 1e-12:
            return False
    return True


def run_checks(
    sig: CoreXSignal,
    cfg: Settings,
    *,
    open_plans: int,
    open_on_symbol: bool,
    today_r: float,
    last_price: float | None,
    feed_stale: bool | None,
    now_ms: int,
) -> CheckResult:
    res = CheckResult(ok=True)
    if cfg.kill_switch:
        res.fail("kill_switch")
    if sig.sym in cfg.kill_symbols:
        res.fail("kill_switch_symbol")
    if sig.v not in cfg.versions:
        res.fail("version_not_allowed")
    if sig.cost != 0:
        res.fail("nonzero_cost")  # the indicator's accounting is zero-cost; anything else is a changed script
    if sig.score < cfg.min_score:
        res.fail("score_below_min")
    if sig.dataClass not in cfg.data_classes:
        res.fail("low_data_class")
    if not ladder_ok(sig, cfg.rr_tolerance):
        res.fail("plan_geometry")
    if open_plans >= cfg.max_open_plans:
        res.fail("max_open_plans")
    if open_on_symbol:
        res.fail("plan_open_on_symbol")
    if cfg.max_daily_loss_r > 0 and today_r <= -cfg.max_daily_loss_r:
        res.fail("daily_loss_limit")
    if sig.ts is not None:
        tf_s = TV_TF_SECONDS.get(sig.tf, 3600)
        if now_ms - sig.ts > 2 * tf_s * 1000:
            res.fail("stale_alert")
    if feed_stale:
        res.fail("stale_feed")
    if last_price is not None:
        risk = abs(sig.entry - sig.sl)
        if risk > 0 and abs(last_price - sig.entry) / risk > cfg.max_entry_drift_r:
            res.fail("entry_drift")
    return res
