from datetime import UTC, datetime

import pytest

from app.engine.sessions import ASIA, LONDON, NEW_YORK, active_sessions, primary_session


def utc(*a):
    return datetime(*a, tzinfo=UTC)


def test_london_open_moves_with_bst():
    assert LONDON.contains(utc(2026, 7, 15, 7, 0))  # 08:00 BST
    assert not LONDON.contains(utc(2026, 1, 15, 7, 0))  # 07:00 GMT
    assert LONDON.contains(utc(2026, 1, 15, 8, 0))


def test_new_york_dst():
    assert NEW_YORK.contains(utc(2026, 7, 15, 12, 0))  # 08:00 EDT
    assert not NEW_YORK.contains(utc(2026, 1, 15, 12, 0))  # 07:00 EST
    assert NEW_YORK.window_for(utc(2026, 1, 15, 15, 0)) == (utc(2026, 1, 15, 13, 0), utc(2026, 1, 15, 22, 0))


def test_us_uk_dst_gap_week():
    # 2026-03-09..27: New York is on EDT, London still on GMT -> overlap starts an hour earlier.
    t = utc(2026, 3, 16, 12, 30)
    assert active_sessions(t) == ["ny", "london"]
    assert primary_session(t) == "ny"


def test_asia_has_no_dst_and_end_is_exclusive():
    assert ASIA.contains(utc(2026, 7, 15, 0, 0)) and ASIA.contains(utc(2026, 1, 15, 0, 0))
    assert not ASIA.contains(utc(2026, 1, 15, 6, 0))  # 15:00 JST


@pytest.mark.parametrize("t,expected", [
    (utc(2026, 12, 22, 3, 0), "asia"),
    (utc(2026, 12, 22, 10, 0), "london"),
    (utc(2026, 12, 22, 14, 0), "ny"),   # overlap: NY wins, as in the indicator
    (utc(2026, 12, 22, 23, 0), "none"),
])
def test_primary_priority(t, expected):
    assert primary_session(t) == expected


def test_naive_time_rejected():
    with pytest.raises(ValueError):
        active_sessions(datetime(2026, 1, 1))
