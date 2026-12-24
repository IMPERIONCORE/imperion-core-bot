"""PostgreSQL access (asyncpg): migrations plus the queries the bot needs."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import asyncpg

from app.engine.accounting import Plan
from app.feeds.base import FeedBar
from app.schemas import CoreXSignal

log = logging.getLogger("db")
MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
_LOCK_ID = 727_250_001  # advisory lock: one replica migrates at a time


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=5, init=_init_conn, command_timeout=15)


async def migrate(pool: asyncpg.Pool) -> list[str]:
    applied: list[str] = []
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_ID)
        try:
            await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                               "(version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.stem in done:
                    continue
                async with conn.transaction():
                    await conn.execute(path.read_text())
                    await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.stem)
                applied.append(path.stem)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_ID)
    if applied:
        log.info("migrations applied", extra={"versions": applied})
    return applied


@dataclass
class StoredPlan:
    id: int
    signal_id: int
    sym: str
    tf: str
    last_bar_t: int | None
    plan: Plan


class Repo:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    # ---- signals -------------------------------------------------------------------------------
    async def insert_signal(self, sig: CoreXSignal, session_bot: str) -> int | None:
        """Returns the new id, or None when the idempotency key already exists (duplicate delivery)."""
        return await self.pool.fetchval(
            """INSERT INTO signals (idem_key, payload, version, sym, side, tf, score, entry, sl, tp1, tp2, tp3,
                                    data_class, session_tv, session_bot)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
               ON CONFLICT (idem_key) DO NOTHING RETURNING id""",
            sig.idempotency_key(), sig.model_dump(mode="json"), sig.v, sig.sym, sig.side, sig.tf, sig.score,
            sig.entry, sig.sl, sig.tp1, sig.tp2, sig.tp3, sig.dataClass, sig.session, session_bot,
        )

    async def signal_by_key(self, key: str) -> asyncpg.Record | None:
        return await self.pool.fetchrow("SELECT id, status, reasons FROM signals WHERE idem_key = $1", key)

    async def finish_signal(self, signal_id: int, status: str, reasons: list[str]) -> None:
        await self.pool.execute("UPDATE signals SET status=$2, reasons=$3, processed_at=now() WHERE id=$1",
                                signal_id, status, reasons)

    async def record_gate(self, signal_id: int, model: str, decision: str, reasons: list[str],
                          confidence: float | None, note: str | None, latency_ms: int, stop_reason: str | None,
                          fallback: bool) -> None:
        await self.pool.execute(
            """INSERT INTO gate_decisions (signal_id, model, decision, reasons, confidence, note, latency_ms,
                                           stop_reason, fallback) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
            signal_id, model, decision, reasons, confidence, note, latency_ms, stop_reason, fallback)

    # ---- plans ---------------------------------------------------------------------------------
    async def open_plan(self, signal_id: int, sig: CoreXSignal, plan: Plan, signal_bar_t: int) -> int:
        """signal_bar_t: open time of the bar that produced the signal; exits start on the next bar."""
        return await self.pool.fetchval(
            """INSERT INTO plans (signal_id, sym, tf, side, entry, sl_initial, sl_current, risk, tp1, tp2, tp3,
                                  exit_model, plan_bars, last_bar_t)
               VALUES ($1,$2,$3,$4,$5,$6,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING id""",
            signal_id, sig.sym, sig.tf, plan.side, plan.entry, plan.sl, plan.risk, plan.tp1, plan.tp2, plan.tp3,
            plan.exit_model, plan.plan_bars, signal_bar_t)

    async def open_plans(self, sym: str | None = None) -> list[StoredPlan]:
        rows = await self.pool.fetch(
            "SELECT * FROM plans WHERE status='open' AND ($1::text IS NULL OR sym=$1) ORDER BY id", sym)
        return [self._stored(r) for r in rows]

    async def count_open(self) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM plans WHERE status='open'")

    async def save_plan(self, sp: StoredPlan, bar_t: int) -> None:
        p = sp.plan
        await self.pool.execute(
            """UPDATE plans SET sl_current=$2, bars_seen=$3, tp1_hit=$4, tp2_hit=$5, rem_qty=$6, realized_r=$7,
                   last_bar_t=$8, status=$9, close_reason=$10, exit_price=$11, exit_r=$12,
                   closed_at=CASE WHEN $9='closed' THEN now() ELSE NULL END
               WHERE id=$1 AND status='open'""",
            sp.id, p.sl, p.bars_seen, p.tp1_hit, p.tp2_hit, p.rem_qty, p.realized_r, bar_t,
            "closed" if p.closed else "open", p.close_reason, p.exit_price, p.exit_r)

    async def today_r(self) -> float:
        return float(await self.pool.fetchval(
            "SELECT COALESCE(sum(exit_r),0) FROM plans WHERE status='closed' "
            "AND closed_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"))

    async def stats(self) -> dict:
        r = await self.pool.fetchrow(
            """SELECT count(*) AS trades, count(*) FILTER (WHERE exit_r > 0) AS wins,
                      count(*) FILTER (WHERE exit_r < 0) AS losses, COALESCE(sum(exit_r),0) AS sum_r
               FROM plans WHERE status='closed'""")
        trades = r["trades"]
        return {"trades": trades, "wins": r["wins"], "losses": r["losses"], "sum_r": round(float(r["sum_r"]), 4),
                "win_rate": round(100.0 * r["wins"] / trades, 2) if trades else 0.0,
                "avg_r": round(float(r["sum_r"]) / trades, 4) if trades else 0.0,
                "open": await self.count_open(), "cost_model": "zero"}

    async def record_execution(self, plan_id: int, mode: str, status: str, request: dict,
                               response: dict | None) -> None:
        await self.pool.execute(
            "INSERT INTO executions (plan_id, mode, status, request, response) VALUES ($1,$2,$3,$4,$5)",
            plan_id, mode, status, request, response)

    # ---- feed bars -----------------------------------------------------------------------------
    async def save_bar(self, b: FeedBar) -> None:
        await self.pool.execute(
            """INSERT INTO feed_bars (sym, tf, t, o, h, l, c, v, delta, delta_source, oi, funding)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT (sym, tf, t) DO NOTHING""",
            b.sym, b.tf, b.t, b.o, b.h, b.l, b.c, b.v, b.delta, b.delta_source, b.oi, b.funding)

    @staticmethod
    def _stored(r: asyncpg.Record) -> StoredPlan:
        plan = Plan(side=r["side"], entry=r["entry"], sl=r["sl_current"], tp1=r["tp1"], tp2=r["tp2"], tp3=r["tp3"],
                    exit_model=r["exit_model"], plan_bars=r["plan_bars"], risk=r["risk"], bars_seen=r["bars_seen"],
                    tp1_hit=r["tp1_hit"], tp2_hit=r["tp2_hit"], rem_qty=r["rem_qty"], realized_r=r["realized_r"])
        return StoredPlan(r["id"], r["signal_id"], r["sym"], r["tf"], r["last_bar_t"], plan)
