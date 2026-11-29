"""Per-call usage metering and cost estimation (voice/usage.py)."""

from __future__ import annotations

import json
import re
import time

from app.providers.mock import MockLLM
from app.voice.usage import CallUsage, CostRates, estimate_cost, summarize_usage
from tests.conftest import drain, make_session
from tests.test_api import signed_post, tclient  # noqa: F401  (fixture)


def test_cost_unknown_when_a_used_component_has_no_rate():
    u = CallUsage(telephony_seconds=60, tts_chars=2000, llm_requests=3)
    r = estimate_cost(u, CostRates(telephony_per_min=0.01, tts_per_1k_chars=0.05))
    assert r["components"]["telephony"] == 0.01 and r["components"]["tts"] == 0.1
    assert r["components"]["llm"] is None and r["total"] is None  # never a silent partial total
    r = estimate_cost(u, CostRates(telephony_per_min=0.01, tts_per_1k_chars=0.05, llm_per_request=0.001))
    assert r["total"] == round(0.01 + 0.1 + 0.003, 6)


def test_unused_component_costs_zero_even_without_rate():
    r = estimate_cost(CallUsage(tts_chars=1000), CostRates(tts_per_1k_chars=0.05))
    assert r["total"] == 0.05 and r["components"]["stt"] == 0.0


async def test_session_meters_tts_llm_and_stt():
    sess, _, clk, _ = make_session("A", llm=MockLLM(), input_mode="voice", stt_script=["yes this is me"])
    await sess.start(run_background=False)
    await drain(sess, clk)
    await sess.on_audio(b"\x00\x00" * 16000)  # one second of audio
    await sess.on_text("yes this is me")
    await drain(sess, clk)
    u = sess.d.usage
    assert u.tts_requests >= 2 and u.tts_chars == sum(len(t.text) for t in sess.turns if t.speaker == "agent")
    assert u.llm_requests >= 1
    assert u.stt_streams == 1 and abs(u.stt_audio_seconds - 1.0) < 1e-6
    await sess.end("test")
    assert sess.summary()["usage"]["tts_chars"] == u.tts_chars


def test_summarize_groups_by_outcome():
    rows = [
        {"channel": "phone", "promise_status": "CONFIRMED", "usage": {"tts_chars": 1000, "telephony_seconds": 60}},
        {"channel": "phone", "ended_reason": "silence_timeout", "usage": {"tts_chars": 500}},
    ]
    s = summarize_usage(rows, CostRates(telephony_per_min=0.02, tts_per_1k_chars=0.1))
    assert s["overall"]["calls"] == 2 and set(s["by_outcome"]) == {"phone:promise", "phone:silence_timeout"}
    assert s["by_outcome"]["phone:promise"]["cost_per_call_p50"] == round(0.02 + 0.1, 6)


def test_phone_usage_persisted_and_twilio_duration_merged(tclient):  # noqa: F811
    twiml = signed_post(tclient, "/telephony/twilio/voice", {"CallSid": "CAu1", "From": "+819012345678"}).text
    sid = re.search(r"name='session_id' value=\"([^\"]+)\"", twiml)[1]
    token = re.search(r"name='token' value=\"([^\"]+)\"", twiml)[1]
    # Twilio's final status can arrive before or after the stream closes: both orders must merge.
    with tclient.websocket_connect("/telephony/twilio/media") as ws:
        start = {"streamSid": "MZu", "callSid": "CAu1", "customParameters": {"session_id": sid, "token": token}}
        ws.send_text(json.dumps({"event": "start", "start": start}))
        assert json.loads(ws.receive_text())["event"] == "media"
        ws.send_text(json.dumps({"event": "stop"}))
    h = {"Authorization": "Bearer op-secret"}
    for _ in range(60):
        d = tclient.get(f"/api/sessions/{sid}", headers=h).json()
        if d["session"].get("ended_at"):
            break
        time.sleep(0.05)
    assert d["session"]["usage"]["tts_chars"] > 0
    form = {"CallSid": "CAu1", "CallStatus": "completed", "CallDuration": "42", "SequenceNumber": "9"}
    assert signed_post(tclient, "/telephony/twilio/status", form).status_code == 200
    d = tclient.get(f"/api/sessions/{sid}", headers=h).json()
    assert d["session"]["usage"]["telephony_seconds"] == 42.0 and d["session"]["usage"]["tts_chars"] > 0
    assert d["cost_estimate"]["total"] is None  # no rates configured in tests: unknown, not zero
    m = tclient.get("/api/metrics/usage").json()
    assert m["overall"]["calls"] >= 1 and m["rates_configured"] is False
