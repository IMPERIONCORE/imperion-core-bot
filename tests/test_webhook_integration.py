"""End-to-end against a real PostgreSQL. Runs when TEST_DATABASE_URL is set (CI sets it)."""

import os
import time

import asyncpg
import httpx
import pytest

from app.ai.claude_gate import GateVerdict
from app.main import build_app

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")]


class StubGate:
    def __init__(self, approve=True):
        self.approve, self.calls = approve, 0

    async def review(self, sig, ctx):
        self.calls += 1
        return GateVerdict(approved=self.approve, reasons=["ok"] if self.approve else ["trap_conflict"],
                           confidence=0.9, note="stub", model="stub")


@pytest.fixture
async def clean_db():
    conn = await asyncpg.connect(DSN)
    await conn.execute("DROP TABLE IF EXISTS executions, plans, gate_decisions, signals, feed_bars, "
                       "schema_migrations CASCADE")
    await conn.close()
    yield


@pytest.fixture
async def client(cfg, clean_db):
    gate = StubGate()
    app = build_app(cfg, gate=gate, start_feeds=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bot") as c:
            c.app, c.gate = app, gate
            yield c


async def test_auth_required(client, payload):
    r = await client.post("/webhook/tradingview?token=wrong", json=payload)
    assert r.status_code == 401


async def test_signal_flow_idempotency_and_plan_tracking(client, payload):
    r = await client.post("/webhook/tradingview?token=test-token", json=payload)
    assert r.status_code == 202 and r.json()["status"] == "queued" and r.json()["dry_run"] is True
    dup = await client.post("/webhook/tradingview?token=test-token", json=payload)
    assert dup.status_code == 200 and dup.json()["status"] == "duplicate"

    pipeline = client.app.state.pipeline
    await pipeline.drain()
    assert client.gate.calls == 1
    repo = client.app.state.repo
    row = await repo.pool.fetchrow("SELECT status, reasons FROM signals")
    assert row["status"] == "approved"
    ex = await repo.pool.fetchrow("SELECT mode, status FROM executions")
    assert (ex["mode"], ex["status"]) == ("dry_run", "not_sent")

    # Drive the plan with pushed bars on the plan's symbol/timeframe through the feed manager.
    from app.feeds.base import FeedBar
    feeds = client.app.state.feeds
    t0 = (int(time.time() * 1000) // 3_600_000 + 1) * 3_600_000
    await feeds.ingest(FeedBar("BTCUSDT.P", "1h", t0, 45000, 45600, 44900, 45550, 10))  # TP1
    await feeds.ingest(FeedBar("BTCUSDT.P", "1h", t0 + 3_600_000, 45550, 45560, 44990, 45000, 10))  # BE stop
    plan = await repo.pool.fetchrow("SELECT status, close_reason, exit_r, tp1_hit FROM plans")
    assert plan["status"] == "closed" and plan["close_reason"] == "sl" and plan["tp1_hit"]
    assert plan["exit_r"] == pytest.approx(0.33)

    stats = (await client.get("/stats?token=test-token")).json()
    assert stats["trades"] == 1 and stats["wins"] == 1 and stats["cost_model"] == "zero"


async def test_deterministic_rejection_skips_gate(client, payload):
    payload.update(dataClass="D")
    await client.post("/webhook/tradingview?token=test-token", json=payload)
    await client.app.state.pipeline.drain()
    row = await client.app.state.repo.pool.fetchrow("SELECT status, reasons FROM signals")
    assert row["status"] == "rejected" and row["reasons"] == ["low_data_class"]
    assert client.gate.calls == 0


@pytest.mark.parametrize("bars_back,expected", [(2, "approved"), (1, "rejected")])
async def test_drift_ignores_bar_before_the_signal_bar(client, payload, bars_back, expected):
    """45400 is 0.8R from entry: fine as the previous bar's close, a mismatch as the signal bar's close."""
    from app.feeds.base import FeedBar
    hour = 3_600_000
    t = (int(time.time() * 1000) // hour - bars_back) * hour
    await client.app.state.feeds.ingest(FeedBar("BTCUSDT.P", "1h", t, 45300, 45450, 45200, 45400, 10))
    await client.post("/webhook/tradingview?token=test-token", json=payload)
    await client.app.state.pipeline.drain()
    row = await client.app.state.repo.pool.fetchrow("SELECT status, reasons FROM signals")
    assert row["status"] == expected
    assert ("entry_drift" in row["reasons"]) == (expected == "rejected")


async def test_pushed_bar_endpoint(client):
    bar = {"sym": "XAUUSD", "tf": "60", "t": "2026-12-22T14:00:00Z", "o": 2600, "h": 2610, "l": 2595, "c": 2608,
           "v": 1200}
    assert (await client.post("/webhook/bar?token=test-token", json=bar)).status_code == 200
    bad = dict(bar, sym="DOGEUSD")
    assert (await client.post("/webhook/bar?token=test-token", json=bad)).status_code == 422
    n = await client.app.state.repo.pool.fetchval("SELECT count(*) FROM feed_bars WHERE sym='XAUUSD'")
    assert n == 1


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.json() == {"ok": True, "dry_run": True, "kill_switch": False, "live_execution": False}
