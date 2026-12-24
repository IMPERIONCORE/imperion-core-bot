"""Execution layer. Two implementations, picked at startup:

- DryRunExecutor (default): records what would be sent; nothing leaves the process.
- CTraderStubExecutor: only when DRY_RUN=false AND CTRADER_EXECUTION_ENABLED=true AND the cTrader
  credentials are set. It is a stub: it builds the order request the cTrader Open API would need and
  records it with status "stub_not_sent". It does not open a connection or place an order. Wiring the
  real Open API client (protobuf over TLS, OAuth token refresh) is a separate, explicit step.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Protocol

from app.config import Settings
from app.engine.accounting import Plan

log = logging.getLogger("execution")


@dataclass
class ExecutionResult:
    mode: str
    status: str
    request: dict
    response: dict | None = None


class Executor(Protocol):
    async def submit(self, plan_id: int, sym: str, plan: Plan) -> ExecutionResult: ...


def order_request(plan_id: int, sym: str, plan: Plan, cfg: Settings) -> dict:
    return {
        "clientOrderId": f"icb-{plan_id}-{uuid.uuid4().hex[:8]}",
        "symbol": sym,
        "side": "BUY" if plan.side == 1 else "SELL",
        "orderType": "MARKET",
        "stopLoss": plan.sl,
        "takeProfit": plan.tp3,
        "partials": {"tp1": plan.tp1, "tp2": plan.tp2, "exit_model": plan.exit_model},
        "riskPct": cfg.risk_per_trade_pct,
        "riskPriceDistance": plan.risk,
    }


class DryRunExecutor:
    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg

    async def submit(self, plan_id: int, sym: str, plan: Plan) -> ExecutionResult:
        req = order_request(plan_id, sym, plan, self.cfg)
        log.info("dry run: order not sent", extra={"plan_id": plan_id, "order": req})
        return ExecutionResult("dry_run", "not_sent", req)


class CTraderStubExecutor:
    def __init__(self, cfg: Settings) -> None:
        missing = [n for n in ("ctrader_account_id", "ctrader_client_id", "ctrader_client_secret",
                               "ctrader_access_token") if not getattr(cfg, n)]
        if missing:
            raise RuntimeError(f"cTrader execution enabled but missing: {', '.join(m.upper() for m in missing)}")
        self.cfg = cfg

    async def submit(self, plan_id: int, sym: str, plan: Plan) -> ExecutionResult:
        req = order_request(plan_id, sym, plan, self.cfg) | {"accountId": self.cfg.ctrader_account_id}
        log.warning("cTrader stub: order built but NOT sent (stub)", extra={"plan_id": plan_id, "order": req})
        return ExecutionResult("ctrader_stub", "stub_not_sent", req)


def make_executor(cfg: Settings) -> Executor:
    if cfg.live_execution_allowed:
        return CTraderStubExecutor(cfg)
    return DryRunExecutor(cfg)
