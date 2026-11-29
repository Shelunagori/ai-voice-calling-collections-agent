"""Answering-machine detection (Twilio async AMD) and voicemail handling."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app.domain.models import CallStatus, Channel, Language, PromiseStatus
from app.domain.responses import Act, ResponsePlan, guard
from app.providers.twilio import TwilioTelephony
from app.voice.lifecycle import VoiceState
from tests.conftest import drain, make_controller, make_session, say, verify
from tests.test_api import signed_post
from tests.test_call_resume import H, _app, _ids, _start, _wait


# ---------------------------------------------------------------- provider
async def test_place_call_requests_async_amd_only_when_enabled():
    bodies: list[dict[str, list[str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(parse_qs(req.content.decode()))
        return httpx.Response(201, json={"sid": "CA1", "status": "queued"})

    for amd in (True, False):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=("ACx", "tok"))
        tw = TwilioTelephony(
            "ACx", "tok", "+15550001111", "https://demo.example.com", client=client, machine_detection=amd
        )
        await tw.place_call("+819012345678", "s1")
    on, off = bodies
    assert on["MachineDetection"] == ["DetectMessageEnd"] and on["AsyncAmd"] == ["true"]
    assert on["AsyncAmdStatusCallback"] == ["https://demo.example.com/telephony/twilio/amd"]
    assert "MachineDetection" not in off


# ---------------------------------------------------------------- domain
@pytest.mark.parametrize("lang", [Language.EN, Language.JA])
def test_voicemail_message_discloses_nothing(lang):
    plan = ResponsePlan(acts=[Act.VOICEMAIL], language=lang, disclosure_allowed=False)
    text = plan.render()
    assert guard(text, plan).ok
    c, _ = make_controller("A", lang=lang)
    for secret in (c.debtor.full_name, c.debtor.display_name_ja, "¥", "円", "balance", "残高"):
        assert secret not in text


@pytest.mark.parametrize(
    ("answered_by", "action", "reason", "speaks"),
    [
        ("machine_end_beep", "leave_message", "voicemail_left", True),
        ("machine_end_silence", "leave_message", "voicemail_left", True),
        ("machine_start", "leave_message", "answering_machine", False),  # greeting still running: no message
        ("machine_end_beep", "hang_up", "answering_machine", False),
        ("fax", "leave_message", "answering_machine", False),
    ],
)
def test_machine_ends_call(answered_by, action, reason, speaks):
    c, _ = make_controller("A")
    c.start()
    out = c.on_answered_by(answered_by, action)
    assert c.state.ended and c.state.ended_reason == reason and c.state.call_status == CallStatus.COMPLETED
    assert (out.plan.acts == [Act.VOICEMAIL]) is speaks
    assert any(e.type.value == "call.answered_by" and e.data["answered_by"] == answered_by for e in c.audit.events)


@pytest.mark.parametrize("answered_by", ["human", "unknown"])
def test_person_or_unknown_continues(answered_by):
    c, _ = make_controller("A")
    c.start()
    out = c.on_answered_by(answered_by, "leave_message")
    assert not c.state.ended and not out.effects
    assert c.audit.events[-1].data == {"answered_by": answered_by, "action": "continue"}


def test_machine_clears_pending_proposal():
    c, _ = make_controller("A")
    verify(c)
    say(c, "30,000 yen in two weeks")
    assert c.state.promise_status == PromiseStatus.PENDING_CONFIRMATION
    c.on_answered_by("machine_end_beep", "leave_message")
    assert c.state.promise_status == PromiseStatus.NONE and c.state.promise is None


# ---------------------------------------------------------------- session
async def test_machine_during_greeting_stops_audio_and_leaves_message():
    sess, tr, clk, _ = make_session("A", channel=Channel.PHONE, tts_cps=15.0)
    await sess.start(run_background=False)
    for _ in range(6):
        await clk.advance_async(0.05)
    assert sess.state == VoiceState.AGENT_SPEAKING  # greeting is playing when the result arrives
    await sess.on_answered_by("machine_end_beep", "leave_message")
    for _ in range(400):
        await clk.advance_async(0.05)
        if sess.lifecycle.terminal:
            break
    assert sess.lifecycle.terminal and sess.c.state.ended_reason == "voicemail_left"
    agent = [t for t in sess.turns if t.speaker == "agent"]
    assert agent[0].interrupted and agent[-1].intent == "VOICEMAIL"
    assert sess.d.usage.answered_by == "machine_end_beep"
    # late "caller" audio from the machine can never reopen the conversation
    await sess.on_text("hi you have reached the voicemail of")
    assert len([t for t in sess.turns if t.speaker == "caller"]) == 0


async def test_hang_up_action_ends_without_speaking():
    sess, _, clk, _ = make_session("A", channel=Channel.PHONE)
    await sess.start(run_background=False)
    await drain(sess, clk)
    n = len(sess.turns)
    await sess.on_answered_by("machine_end_beep", "hang_up")
    assert sess.lifecycle.terminal and sess.c.state.ended_reason == "answering_machine"
    assert len(sess.turns) == n


# ---------------------------------------------------------------- webhook
def test_amd_webhook_leaves_voicemail_and_hangs_up(tmp_path):
    app, tel = _app(tmp_path)
    with TestClient(app) as c:
        sid, token = _ids(signed_post(c, "/telephony/twilio/voice", {"CallSid": "CAv1"}).text)
        with c.websocket_connect("/telephony/twilio/media") as ws:
            _start(ws, sid, token, "CAv1")
            assert json.loads(ws.receive_text())["event"] == "media"
            form = {"CallSid": "CAv1", "AnsweredBy": "machine_end_beep", "MachineDetectionDuration": "4100"}
            assert signed_post(c, "/telephony/twilio/amd", form).json()["status"] == "ok"
            assert signed_post(c, "/telephony/twilio/amd", form).json()["status"] == "duplicate_ignored"
            for _ in range(200):  # keep the stream alive while the message plays
                ws.send_text(json.dumps({"event": "media", "media": {"payload": ""}}))
                time.sleep(0.01)
                if tel.hangups:
                    break
        d = _wait(c, sid, lambda d: d["session"].get("ended_at"))
        assert d["session"]["ended_reason"] == "voicemail_left" and tel.hangups == ["CAv1"]
        assert d["session"]["usage"]["answered_by"] == "machine_end_beep"
        assert [t["acts"] for t in d["turns"] if t["speaker"] == "agent"][-1] == "VOICEMAIL"
        m = c.get("/api/metrics/usage").json()
        assert any(k.endswith(":voicemail") for k in m["by_outcome"])


def test_amd_webhook_requires_signature(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app) as c:
        r = c.post("/telephony/twilio/amd", data={"CallSid": "CA", "AnsweredBy": "human"}, headers=H)
        assert r.status_code == 403
