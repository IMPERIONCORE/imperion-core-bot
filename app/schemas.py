"""CORE-X-2.5 webhook payloads.

The signal JSON is built by the indicator's alert() call (alertFmt = "JSON"); keys and types
here follow that message exactly. Unknown keys are refused so that a changed indicator is noticed
instead of being half-read. `ts` is optional: the signal bar's close time in ms (Pine `time_close`).
CORE-X-2.5 does not send it; when a later version adds it, the bot uses it for the staleness check
and to find the signal bar, instead of the receive time.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Side = Literal["LONG", "SHORT"]


class CoreXSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    v: str = Field(min_length=1, max_length=32)
    sym: str = Field(min_length=1, max_length=40)
    side: Side
    score: int = Field(ge=0, le=100)
    entry: float = Field(gt=0)
    sl: float = Field(gt=0)
    tp1: float = Field(gt=0)
    tp2: float = Field(gt=0)
    tp3: float = Field(gt=0)
    dataClass: Literal["A", "B", "C", "D", "Yok"]
    cost: float = Field(ge=0)
    session: Literal["asia", "london", "ny", "none"]
    sessCvd: float | None
    sweep: Literal["hi", "lo", "none"]
    trap: Literal["bull", "bear", "abs_up", "abs_dn", "none"]
    eqHunt: Literal["hi", "lo", "none"]
    tf: str = Field(min_length=1, max_length=8)
    ts: int | None = Field(default=None, ge=0)

    @field_validator("sym")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()

    @property
    def direction(self) -> int:
        return 1 if self.side == "LONG" else -1

    def idempotency_key(self) -> str:
        """Same alert delivered twice -> same key. Built from the canonical payload, ts included when present."""
        canon = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canon.encode()).hexdigest()


class PushedBar(BaseModel):
    """Bar-close message for CFD / FX / metals, sent by a TradingView alert on each closed bar."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sym: str = Field(min_length=1, max_length=40)
    tf: str = Field(min_length=1, max_length=8)
    t: int = Field(ge=0, description="bar open time: ms since epoch, or the ISO string TradingView's {{time}} gives")
    o: float = Field(gt=0)
    h: float = Field(gt=0)
    l: float = Field(gt=0)  # noqa: E741 - matches the alert template key
    c: float = Field(gt=0)
    v: float = Field(default=0.0, ge=0)

    @field_validator("t", mode="before")
    @classmethod
    def _time(cls, v: object) -> object:
        if isinstance(v, str) and not v.isdigit():
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        return v

    @field_validator("sym")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()
