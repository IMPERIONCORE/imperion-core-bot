import pytest
from pydantic import ValidationError

from app.engine.checks import ladder_ok, run_checks
from app.schemas import CoreXSignal, PushedBar

NOW = 1_800_000_000_000


def checks(sig, cfg, **kw):
    args = {"open_plans": 0, "open_on_symbol": False, "today_r": 0.0, "last_price": None,
            "feed_stale": None, "now_ms": NOW}
    args.update(kw)
    return run_checks(sig, cfg, **args)


def test_payload_parses_all_core_x_keys(signal):
    assert signal.direction == 1 and signal.sessCvd == 1520.5 and signal.ts is None


def test_null_sesscvd_is_allowed(payload):
    payload["sessCvd"] = None
    assert CoreXSignal(**payload).sessCvd is None


@pytest.mark.parametrize("key,value", [("side", "BUY"), ("trap", "fake"), ("score", 101), ("entry", 0),
                                       ("session", "tokyo"), ("dataClass", "E")])
def test_payload_rejects_bad_values(payload, key, value):
    payload[key] = value
    with pytest.raises(ValidationError):
        CoreXSignal(**payload)


def test_payload_rejects_unknown_keys(payload):
    payload["qty"] = 5
    with pytest.raises(ValidationError):
        CoreXSignal(**payload)


def test_idempotency_key_is_stable_and_content_based(payload):
    a, b = CoreXSignal(**payload), CoreXSignal(**dict(reversed(list(payload.items()))))
    assert a.idempotency_key() == b.idempotency_key()
    payload["entry"] = 45001.0
    assert CoreXSignal(**payload).idempotency_key() != a.idempotency_key()


def test_pushed_bar_accepts_tradingview_iso_time():
    bar = PushedBar(sym="xauusd", tf="60", t="2026-12-22T14:00:00Z", o=1, h=2, l=0.5, c=1.5, v=10)
    assert bar.t == 1797948000000 and bar.sym == "XAUUSD"


def test_ladder(signal, payload):
    assert ladder_ok(signal, 0.02)
    payload.update(side="SHORT", sl=45500.0, tp1=44500.0, tp2=44000.0, tp3=43500.0)
    assert ladder_ok(CoreXSignal(**payload), 0.02)
    payload.update(tp2=44100.0)
    assert not ladder_ok(CoreXSignal(**payload), 0.02)


def test_clean_signal_passes(signal, cfg):
    assert checks(signal, cfg).ok


def test_kill_switches(signal, cfg):
    cfg.kill_switch = True
    assert "kill_switch" in checks(signal, cfg).reasons
    cfg.kill_switch, cfg.kill_switch_symbols = False, "btcusdt.p"
    assert checks(signal, cfg).reasons == ["kill_switch_symbol"]


def test_low_data_class_and_score(payload, cfg):
    payload.update(dataClass="D", score=40)
    res = checks(CoreXSignal(**payload), cfg)
    assert set(res.reasons) == {"low_data_class", "score_below_min"}


def test_staleness_and_drift(payload, cfg):
    payload["ts"] = NOW - 3 * 3600 * 1000
    res = checks(CoreXSignal(**payload), cfg, feed_stale=True, last_price=45400.0)
    assert set(res.reasons) == {"stale_alert", "stale_feed", "entry_drift"}


def test_risk_limits(signal, cfg):
    res = checks(signal, cfg, open_plans=3, open_on_symbol=True, today_r=-3.0)
    assert set(res.reasons) == {"max_open_plans", "plan_open_on_symbol", "daily_loss_limit"}


def test_nonzero_cost_and_version(payload, cfg):
    payload.update(cost=0.1, v="CORE-X-2.3")
    assert set(checks(CoreXSignal(**payload), cfg).reasons) == {"nonzero_cost", "version_not_allowed"}
