from __future__ import annotations

import os

import pytest

from app.config import Settings
from app.schemas import CoreXSignal

BASE = {
    "v": "CORE-X-2.5", "sym": "BTCUSDT.P", "side": "LONG", "score": 72,
    "entry": 45000.0, "sl": 44500.0, "tp1": 45500.0, "tp2": 46000.0, "tp3": 46500.0,
    "dataClass": "B", "cost": 0, "session": "london", "sessCvd": 1520.5,
    "sweep": "lo", "trap": "bear", "eqHunt": "none", "tf": "60",
}


@pytest.fixture
def payload() -> dict:
    return dict(BASE)


@pytest.fixture
def signal(payload) -> CoreXSignal:
    return CoreXSignal(**payload)


@pytest.fixture
def cfg() -> Settings:
    return Settings(_env_file=None, webhook_token="test-token", crypto_provider="off",
                    database_url=os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/none"))
