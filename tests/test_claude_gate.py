import json
from types import SimpleNamespace

import httpx
import pytest
from anthropic import APIConnectionError

from app.ai.claude_gate import GATE_SCHEMA, ClaudeGate, GateContext, assert_prices_untouched

CTX = GateContext(session_bot="london", last_price=45010.0, feed_age_s=30.0, feed_stale=False,
                  bot_session_cvd=820.0, bot_cvd_source="taker", open_interest=81000.0, funding_rate=0.0001)


def response(text, stop_reason="end_turn", fallback=False):
    iterations = [SimpleNamespace(type="fallback_message")] if fallback else []
    return SimpleNamespace(stop_reason=stop_reason, model="claude-opus-5-6",
                           content=[SimpleNamespace(type="thinking", thinking=""),
                                    SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(iterations=iterations))


class FakeClient:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def test_approve_and_request_shape(signal, cfg):
    client = FakeClient(response(json.dumps({"decision": "approve", "reasons": ["ok"], "confidence": 0.8,
                                             "note": "context agrees"})))
    v = await ClaudeGate(cfg, client).review(signal, CTX)
    assert v.approved and v.reasons == ["ok"] and v.confidence == 0.8
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-6"
    assert call["fallbacks"] == "default" and call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["output_config"]["format"]["schema"] is GATE_SCHEMA
    assert call["output_config"]["effort"] == "low"
    assert "thinking" not in call  # cannot be disabled on this model; effort is the control
    body = call["messages"][0]["content"]
    assert '"sessCvd": 1520.5' in body and '"bot_cvd_source": "taker"' in body


async def test_reject_with_conflict_codes(signal, cfg):
    client = FakeClient(response(json.dumps({"decision": "reject", "reasons": ["trap_conflict", "bogus"],
                                             "confidence": 1.7, "note": "bull trap against long"})))
    v = await ClaudeGate(cfg, client).review(signal, CTX)
    assert not v.approved and v.reasons == ["trap_conflict"] and v.confidence == 1.0


@pytest.mark.parametrize("stop", ["refusal", "schema_enforcement_failed", "max_tokens"])
async def test_unusable_stop_fails_closed(signal, cfg, stop):
    v = await ClaudeGate(cfg, FakeClient(response("{}", stop_reason=stop, fallback=True))).review(signal, CTX)
    assert not v.approved and v.reasons == [f"gate_{stop}"] and v.fallback


async def test_api_error_fails_closed_or_open(signal, cfg):
    err = APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    assert not (await ClaudeGate(cfg, FakeClient(err)).review(signal, CTX)).approved
    cfg.claude_gate_fail_mode = "approve"
    assert (await ClaudeGate(cfg, FakeClient(err)).review(signal, CTX)).approved


async def test_invalid_json_fails_closed(signal, cfg):
    v = await ClaudeGate(cfg, FakeClient(response("not json"))).review(signal, CTX)
    assert not v.approved and v.reasons == ["gate_invalid_output"]


def test_schema_has_no_price_fields_and_prices_guard(signal):
    assert set(GATE_SCHEMA["properties"]) == {"decision", "reasons", "confidence", "note"}
    assert GATE_SCHEMA["additionalProperties"] is False
    assert_prices_untouched(signal, signal.entry, signal.sl, (signal.tp1, signal.tp2, signal.tp3))
    with pytest.raises(AssertionError):
        assert_prices_untouched(signal, signal.entry + 1, signal.sl, (signal.tp1, signal.tp2, signal.tp3))
