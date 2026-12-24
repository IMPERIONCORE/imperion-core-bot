import pytest

from app.engine.accounting import Bar, Ledger, Plan


def long_plan(model="B", **kw):
    return Plan(side=1, entry=100.0, sl=90.0, tp1=110.0, tp2=120.0, tp3=130.0, exit_model=model, **kw)


def bar(h, low, c=None, t=0):
    return Bar(t, (h + low) / 2, h, low, c if c is not None else (h + low) / 2)


def test_stop_first_is_minus_one_r():
    p = long_plan()
    assert p.on_bar(bar(105, 89)) == ["close:sl"]
    assert p.exit_r == -1.0


def test_tp1_then_breakeven_stop_model_b():
    p = long_plan("B")
    assert p.on_bar(bar(111, 101)) == ["tp1"]
    assert p.sl == 100.0
    p.on_bar(bar(105, 99))
    assert p.close_reason == "sl" and p.exit_r == pytest.approx(0.33)


def test_model_a_keeps_original_stop_after_tp1():
    p = long_plan("A")
    p.on_bar(bar(111, 101))
    assert p.sl == 90.0
    p.on_bar(bar(105, 89))
    assert p.exit_r == pytest.approx(0.33 - 0.67)


def test_full_run_to_tp3():
    p = long_plan("B")
    p.on_bar(bar(111, 101))
    p.on_bar(bar(121, 111))
    p.on_bar(bar(131, 121))
    assert p.close_reason == "tp3"
    assert p.exit_r == pytest.approx(0.33 * 1 + 0.33 * 2 + 0.34 * 3)


def test_model_c_and_d_partials():
    c = long_plan("C")
    for b in (bar(111, 101), bar(121, 111), bar(131, 121)):
        c.on_bar(b)
    assert c.exit_r == pytest.approx(0.33 + 0.66 + 0.34 * 3)
    d = long_plan("D")
    for b in (bar(111, 101), bar(121, 111), bar(131, 121)):
        d.on_bar(b)
    assert d.exit_r == pytest.approx(0.25 + 0.5 + 0.5 * 3)


def test_model_d_trails_after_tp1():
    p = long_plan("D", trail_k=2.0)
    p.on_bar(bar(111, 101, c=110), atr=2.0)
    assert p.sl == pytest.approx(106.0)  # max(entry, 110 - 2*2)


def test_same_bar_stop_and_target_is_stop_without_sub_bars():
    p = long_plan()
    p.on_bar(bar(112, 88))
    assert p.close_reason == "sl" and p.exit_r == -1.0


def test_sub_bars_resolve_target_first():
    p = long_plan()
    subs = [Bar(0, 100, 111, 99, 110), Bar(1, 110, 110, 88, 89)]
    p.on_bar(bar(112, 88), sub_bars=subs)
    # TP1 first, stop ignored on this bar (as in Pine); stop moved to entry for the next bar.
    assert p.tp1_hit and not p.closed and p.sl == 100.0


def test_expiry_closes_at_bar_close():
    p = long_plan(plan_bars=2)
    p.on_bar(bar(104, 96, c=103))
    p.on_bar(bar(106, 101, c=105))
    assert p.close_reason == "expired" and p.exit_r == pytest.approx(0.5)


def test_short_side():
    p = Plan(side=-1, entry=100.0, sl=110.0, tp1=90.0, tp2=80.0, tp3=70.0)
    p.on_bar(bar(99, 89))
    assert p.tp1_hit and p.sl == 100.0
    p.on_bar(bar(101, 95))
    assert p.exit_r == pytest.approx(0.33)


def test_closed_plan_ignores_bars_and_ledger():
    p = long_plan()
    p.on_bar(bar(105, 89))
    assert p.on_bar(bar(200, 150)) == []
    led = Ledger()
    for r in (-1.0, 0.33, 2.01, 0.0):
        led.book(r)
    assert (led.trades, led.wins, led.losses) == (4, 2, 1)
    assert led.win_rate == 50.0 and led.avg_r == pytest.approx(1.34 / 4)
