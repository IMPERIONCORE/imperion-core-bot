"""Claude gatekeeper: a second opinion on a candidate signal that has already passed the deterministic checks.

Contract:
- The model sees the signal, the bot's own context (session, live price, feed age, session CVD, OI,
  funding) and returns only {decision, reasons, confidence, note} under a strict JSON schema.
- It has no way to change prices: the schema has no price fields and the caller builds the plan from
  the payload alone. `assert_prices_untouched` is a belt-and-braces check on that.
- Fail closed by default: refusal, schema failure, timeout or API error -> reject (CLAUDE_GATE_FAIL_MODE).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

import anthropic
from anthropic import AsyncAnthropic

from app.config import Settings
from app.schemas import CoreXSignal

log = logging.getLogger("ai.claude_gate")

REASON_CODES = [
    "ok",
    "stale_data",
    "feed_missing",
    "session_mismatch",
    "sesscvd_conflict",
    "trap_conflict",
    "sweep_conflict",
    "eqhunt_conflict",
    "low_data_class",
    "funding_crowded",
    "oi_divergence",
    "other",
]

GATE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "reasons": {"type": "array", "items": {"type": "string", "enum": REASON_CODES}},
        "confidence": {"type": "number"},
        "note": {"type": "string"},
    },
    "required": ["decision", "reasons", "confidence", "note"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You review trade signals from the CORE-X-2.5 TradingView indicator before a bot records them.
You never change prices or sizes; the entry, stop and targets are fixed by a deterministic engine.
Your only job is to approve or reject, with reason codes from the schema and a one-sentence note.

How to read the context:
- side LONG wants buyers in control; SHORT wants sellers.
- trap "bull" is a failed upside breakout (bearish evidence); "bear" is a failed downside breakout (bullish);
  "abs_up" is an upside break absorbed by sellers (bearish); "abs_dn" a downside break absorbed by buyers (bullish).
- sweep "hi" means a session high was swept and price closed back below (bearish); "lo" the reverse (bullish).
- eqHunt "hi"/"lo" means equal highs/lows were just taken: liquidity is spent on that side.
- sessCvd is the indicator's session delta (footprint, intrabar or CLV estimate depending on dataClass);
  bot_session_cvd is the bot's own session delta from the live feed, labelled by its source. Compare signs only:
  the two are measured differently, so magnitudes are not comparable.
- dataClass A/B come from real footprint or intrabar data, C is partial, D is a CLV estimate only.
- Funding and open interest are context, not proof. Extreme funding in the trade's direction means crowding.

Reject when the evidence in the context clearly conflicts with the trade direction, when the data is stale or
missing for a decision that depends on it, or when the session the bot computed disagrees with the payload.
Approve otherwise; do not reject a signal just because some context fields are empty.
Keep the note under 25 words. Confidence is your confidence in the decision, from 0 to 1."""


@dataclass
class GateContext:
    session_bot: str
    last_price: float | None
    feed_age_s: float | None
    feed_stale: bool | None
    bot_session_cvd: float | None
    bot_cvd_source: str | None
    open_interest: float | None
    funding_rate: float | None


@dataclass
class GateVerdict:
    approved: bool
    reasons: list[str]
    confidence: float | None = None
    note: str | None = None
    model: str = ""
    latency_ms: int = 0
    stop_reason: str | None = None
    fallback: bool = False
    raw: dict = field(default_factory=dict)


def build_user_message(sig: CoreXSignal, ctx: GateContext) -> str:
    body = {
        "signal": sig.model_dump(mode="json", exclude={"cost"}),
        "bot_context": {
            "session_bot": ctx.session_bot,
            "last_price": ctx.last_price,
            "feed_age_seconds": ctx.feed_age_s,
            "feed_stale": ctx.feed_stale,
            "bot_session_cvd": ctx.bot_session_cvd,
            "bot_cvd_source": ctx.bot_cvd_source,
            "open_interest": ctx.open_interest,
            "funding_rate": ctx.funding_rate,
        },
    }
    return "Review this candidate signal.\n\n" + json.dumps(body, indent=2, sort_keys=True)


def assert_prices_untouched(sig: CoreXSignal, entry: float, sl: float, tps: tuple[float, float, float]) -> None:
    if (entry, sl, tps) != (sig.entry, sig.sl, (sig.tp1, sig.tp2, sig.tp3)):
        raise AssertionError("plan prices differ from the payload; the gate must never alter them")


class ClaudeGate:
    def __init__(self, cfg: Settings, client: AsyncAnthropic | None = None) -> None:
        self.cfg = cfg
        # max_retries=2 is the SDK default and covers 429/5xx/connection errors.
        self.client = client or AsyncAnthropic(timeout=cfg.claude_gate_timeout_s)

    def _fail(self, why: str, started: float, stop_reason: str | None = None) -> GateVerdict:
        approved = self.cfg.claude_gate_fail_mode == "approve"
        return GateVerdict(approved=approved, reasons=[why], model=self.cfg.anthropic_model,
                           latency_ms=int((time.monotonic() - started) * 1000), stop_reason=stop_reason,
                           note=f"gate unavailable ({why}); fail mode {self.cfg.claude_gate_fail_mode}")

    async def review(self, sig: CoreXSignal, ctx: GateContext) -> GateVerdict:
        started = time.monotonic()
        try:
            resp = await self.client.beta.messages.create(
                model=self.cfg.anthropic_model,
                max_tokens=4000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": build_user_message(sig, ctx)}],
                output_config={"effort": self.cfg.claude_gate_effort,
                               "format": {"type": "json_schema", "schema": GATE_SCHEMA}},
                # On a policy refusal the API re-runs the request on a fallback model chosen by category.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.APITimeoutError:
            log.error("claude gate timeout", extra={"sym": sig.sym})
            return self._fail("gate_timeout", started)
        except anthropic.RateLimitError:
            log.error("claude gate rate limited", extra={"sym": sig.sym})
            return self._fail("gate_rate_limited", started)
        except anthropic.AuthenticationError:
            log.error("claude gate authentication failed - check ANTHROPIC_API_KEY")
            return self._fail("gate_auth_error", started)
        except anthropic.APIStatusError as exc:
            log.error("claude gate api error", extra={"status": exc.status_code, "sym": sig.sym})
            return self._fail("gate_api_error", started)
        except anthropic.APIConnectionError:
            log.error("claude gate connection error", extra={"sym": sig.sym})
            return self._fail("gate_connection_error", started)

        latency = int((time.monotonic() - started) * 1000)
        fallback = any(getattr(it, "type", None) == "fallback_message" for it in (resp.usage.iterations or []))
        if resp.stop_reason != "end_turn":
            # refusal, schema_enforcement_failed, max_tokens: discard the output entirely.
            log.warning("claude gate unusable stop", extra={"stop_reason": resp.stop_reason, "sym": sig.sym})
            v = self._fail(f"gate_{resp.stop_reason}", started, resp.stop_reason)
            v.fallback = fallback
            return v

        text = next((b.text for b in reversed(resp.content) if b.type == "text"), "")
        try:
            data = json.loads(text)
            decision = data["decision"]
            reasons = [r for r in data["reasons"] if r in REASON_CODES] or ["other"]
            confidence = max(0.0, min(1.0, float(data["confidence"])))
            note = str(data["note"])[:500]
            if decision not in ("approve", "reject"):
                raise ValueError(decision)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            log.error("claude gate returned invalid json", extra={"sym": sig.sym})
            return self._fail("gate_invalid_output", started, resp.stop_reason)

        verdict = GateVerdict(approved=decision == "approve", reasons=reasons, confidence=confidence, note=note,
                              model=resp.model, latency_ms=latency, stop_reason=resp.stop_reason,
                              fallback=fallback, raw=data)
        log.info("claude gate verdict", extra={"sym": sig.sym, "side": sig.side, "decision": decision,
                                               "reasons": reasons, "latency_ms": latency, "model": resp.model})
        return verdict


class DisabledGate:
    """Used when CLAUDE_GATE_ENABLED=false: every signal that passed the deterministic checks is approved."""

    async def review(self, sig: CoreXSignal, ctx: GateContext) -> GateVerdict:
        return GateVerdict(approved=True, reasons=["ok"], note="claude gate disabled", model="none")
