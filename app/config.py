"""Runtime configuration, read from environment variables (Railway Variables in production).

Safety defaults: DRY_RUN is on, live cTrader execution is off, the Claude gate fails closed.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # --- infrastructure -------------------------------------------------------------------------
    database_url: str = Field(default="postgresql://postgres:postgres@localhost:5432/imperion")
    port: int = 8080
    log_level: str = "INFO"

    # --- webhook auth ---------------------------------------------------------------------------
    # TradingView cannot send custom headers, so the secret travels as ?token=... in the alert URL.
    webhook_token: str = Field(default="", description="Shared secret for /webhook/* endpoints")
    tv_ip_allowlist_enabled: bool = False
    # TradingView's published webhook source addresses.
    tv_ip_allowlist: str = "52.89.214.238,34.212.75.30,54.218.53.128,52.32.178.7"

    # --- safety ---------------------------------------------------------------------------------
    dry_run: bool = True
    kill_switch: bool = False
    kill_switch_symbols: str = ""  # comma-separated TradingView symbols, e.g. "BTCUSDT.P,XAUUSD"
    max_open_plans: int = 3
    max_daily_loss_r: float = 3.0  # stop approving new signals once today's closed R <= -this (0 = off)
    min_score: int = 55
    allowed_data_classes: str = "A,B,C"  # D (CLV estimate only) is rejected by default
    allowed_versions: str = "CORE-X-2.5"
    max_entry_drift_r: float = 0.5  # reject when live price moved more than this many R from entry
    rr_tolerance: float = 0.02  # tolerance for the 1R/2R/3R ladder check, as a fraction of risk

    # --- P1 accounting (mirrors the CORE-X-2.5 inputs) ------------------------------------------
    exit_model: Literal["A", "B", "C", "D"] = "B"
    trail_k: float = 2.0
    plan_bars: int = 100

    # --- Claude gatekeeper ----------------------------------------------------------------------
    claude_gate_enabled: bool = True
    anthropic_model: str = "claude-opus-5-6"
    claude_gate_effort: Literal["low", "medium", "high"] = "low"
    claude_gate_timeout_s: float = 45.0
    claude_gate_fail_mode: Literal["reject", "approve"] = "reject"

    # --- live feeds -----------------------------------------------------------------------------
    # Crypto: "<TV symbol>=<market>:<exchange symbol>" pairs. For hyperliquid the exchange symbol is the coin (BTC).
    crypto_provider: Literal["binance", "hyperliquid", "off"] = "binance"
    crypto_feeds: str = "BTCUSDT.P=perp:BTCUSDT,ETHUSDT.P=perp:ETHUSDT"
    hyperliquid_base: str = "https://api.hyperliquid.xyz"
    # CFD / FX / metals arrive as pushed bars on /webhook/bar (TradingView bar-close alerts).
    push_feeds: str = "XAUUSD,US100,EURUSD,GBPUSD,USDJPY"
    feed_timeframes: str = "15m,1h,4h,12h"
    feed_poll_seconds: float = 20.0
    binance_futures_base: str = "https://fapi.binance.com"
    binance_spot_base: str = "https://api.binance.com"
    stale_bar_factor: float = 2.0  # a feed is stale when its last closed bar is older than factor x timeframe

    # --- cTrader (execution stub) ---------------------------------------------------------------
    ctrader_execution_enabled: bool = False
    ctrader_account_id: str = ""
    ctrader_client_id: str = ""
    ctrader_client_secret: str = ""
    ctrader_access_token: str = ""
    risk_per_trade_pct: float = 1.0

    @field_validator("database_url")
    @classmethod
    def _asyncpg_scheme(cls, v: str) -> str:
        # Railway hands out postgresql://; asyncpg also accepts postgres://. Strip SQLAlchemy-style drivers.
        return v.replace("postgresql+asyncpg://", "postgresql://")

    # --- helpers --------------------------------------------------------------------------------
    @staticmethod
    def _csv(value: str) -> list[str]:
        return [x.strip() for x in value.split(",") if x.strip()]

    @property
    def kill_symbols(self) -> set[str]:
        return {s.upper() for s in self._csv(self.kill_switch_symbols)}

    @property
    def data_classes(self) -> set[str]:
        return {s.upper() for s in self._csv(self.allowed_data_classes)}

    @property
    def versions(self) -> set[str]:
        return set(self._csv(self.allowed_versions))

    @property
    def timeframes(self) -> list[str]:
        return self._csv(self.feed_timeframes)

    @property
    def push_symbols(self) -> list[str]:
        return [s.upper() for s in self._csv(self.push_feeds)]

    @property
    def crypto_map(self) -> dict[str, tuple[str, str]]:
        """TV symbol -> (market, exchange symbol); market is 'perp' or 'spot'."""
        out: dict[str, tuple[str, str]] = {}
        for item in self._csv(self.crypto_feeds):
            tv, _, rest = item.partition("=")
            market, _, ex = rest.partition(":")
            if not (tv and market in ("perp", "spot") and ex):
                raise ValueError(f"CRYPTO_FEEDS entry must look like BTCUSDT.P=perp:BTCUSDT, got {item!r}")
            out[tv.strip().upper()] = (market, ex.strip().upper())
        return out

    @property
    def tv_ips(self) -> set[str]:
        return set(self._csv(self.tv_ip_allowlist))

    @property
    def live_execution_allowed(self) -> bool:
        """Orders may leave the process only when both switches say so and the kill switch is off."""
        return (not self.dry_run) and self.ctrader_execution_enabled and not self.kill_switch


@lru_cache
def get_settings() -> Settings:
    return Settings()
