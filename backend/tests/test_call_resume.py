"""Call resume and multi-replica shared state (shared.py, telephony resume path)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import UTC, datetime

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.config import settings_for_tests
from app.domain.clock import FakeClock
from app.domain.models import CollectionState, IdentityStatus, PromiseStatus
from app.main import create_app
from app.providers.mock import FakeTelephony
from app.shared import MemoryStore, RedisStore
from tests.conftest import make_controller, say, verify
from tests.test_api import TW_BASE, db_url, fast_providers, signed_post

H = {"Authorization": "Bearer op-secret"}


# ---------------------------------------------------------------- domain
def test_collection_state_round_trip_through_snapshot():
    c, _ = make_controller("A")
    verify(c)
    say(c, "30,000 yen in two weeks")  # proposal -> pending confirmation
    snap = json.loads(json.dumps(c.state.snapshot()))
    back = CollectionState.from_snapshot(snap)
    assert back == c.state


def test_restore_keeps_identity_but_requires_read_back_again():
    c, clk = make_controller("A")
    verify(c)
    say(c, "30,000 yen in two weeks")
    assert c.state.promise_status == PromiseStatus.PENDING_CONFIRMATION and c.state.readback_delivered
    cp = json.loads(json.dumps(c.checkpoint()))

    c2, _ = make_controller("A", clock=clk)
    c2.state.session_id = c.state.session_id
    c2.restore(cp)
    assert c2.state.identity_status == IdentityStatus.VERIFIED and c2.turn_index == c.turn_index
    assert not c2.state.readback_delivered  # a "yes" now must not confirm unheard terms
    out = c2.resume(1)
    assert [a.value for a in out.plan.acts] == ["RESUMED", "CONFIRM_PROPOSAL"]
    assert c2.audit.events[-1].type.value == "call.resumed"
    c2.mark_delivered(out.plan, 0.5)  # caller heard half of the replayed read-back
    say(c2, "yes")
    assert c2.state.promise_status != PromiseStatus.CONFIRMED
    out = c2.resume(1)
    c2.mark_delivered(out.plan, 1.0)  # read-back played in full after the resume
    say(c2, "yes")
    assert c2.state.promise_status == PromiseStatus.CONFIRMED


def test_restore_rejects_checkpoint_of_another_session():
    c, _ = make_controller("A")
    c2, _ = make_controller("A")
    with pytest.raises(ValueError):
        c2.restore(json.loads(json.dumps(c.checkpoint())))


# ---------------------------------------------------------------- store contract
def _stores():
    server = fakeredis.FakeServer()
    return [
        MemoryStore(),
        RedisStore(fakeredis.FakeAsyncRedis(server=server, decode_responses=True), prefix="t"),
    ]


@pytest.mark.parametrize("store", _stores(), ids=["memory", "redis"])
async def test_store_contract(store):
    await store.put_pending("s1", {"scenario": "A"})
    assert await store.has_pending("s1")
    assert (await store.pop_pending("s1"))["scenario"] == "A"
    assert await store.pop_pending("s1") is None  # consumed exactly once

    assert [await store.allow("b", "ip", 2, 60) for _ in range(3)] == [True, True, False]

    await store.save_checkpoint("s1", {"x": 1})
    assert await store.load_checkpoint("s1") == {"x": 1}
    await store.delete_checkpoint("s1")
    assert await store.load_checkpoint("s1") is None

    assert await store.claim_owner("s1", "i1") is None
    assert await store.claim_owner("s1", "i2") == "i1"  # previous owner returned for hand-over
    await store.release_owner("s1", "i1")  # not the owner any more: no effect
    assert await store.owner_of("s1") == "i2"

    got: list[dict] = []

    async def handler(msg):
        got.append(msg)

    await store.start_control("i2", handler)
    await asyncio.sleep(0.05)
    await store.send_control("i2", {"type": "ping"})
    for _ in range(50):
        if got:
            break
        await asyncio.sleep(0.02)
    assert got == [{"type": "ping"}]
    assert await store.ping()
    await store.close()


# ---------------------------------------------------------------- telephony resume
def _app(tmp_path, store=None, name="t"):
    tel = FakeTelephony(auth_token="tw-test-token")
    tel.live = True
    s = settings_for_tests(
        operator_token="op-secret",
        telephony_enabled=True,
        twilio_account_sid="ACtest",
        twilio_auth_token="tw-test-token",
        twilio_phone_number="+15550001111",
        twilio_webhook_base_url=TW_BASE,
        demo_call_allowed_numbers="+819012345678",
        database_url=db_url(tmp_path) if name == "t" else f"sqlite+aiosqlite:///{tmp_path}/shared.db",
    )
    clock = FakeClock(datetime(2026, 10, 1, 1, 0, tzinfo=UTC))
    return create_app(s, providers=fast_providers(tel), policy_clock=clock, shared_store=store), tel


def _ids(twiml):
    sid = re.search(r"name='session_id' value=\"([^\"]+)\"", twiml)[1]
    token = re.search(r"name='token' value=\"([^\"]+)\"", twiml)[1]
    return sid, token


def _start(ws, sid, token, call_sid, stream="MZ1"):
    start = {"streamSid": stream, "callSid": call_sid, "customParameters": {"session_id": sid, "token": token}}
    ws.send_text(json.dumps({"event": "start", "start": start}))


def _wait(c, sid, pred, limit=100):
    for _ in range(limit):
        d = c.get(f"/api/sessions/{sid}", headers=H).json()
        if "session" in d and pred(d):
            return d
        time.sleep(0.05)
    raise AssertionError(f"condition not reached: {d.get('session', {}).get('call_status')}")


def _event_types(d):
    return [e["type"] for e in d["audit"]]


def test_twiml_redirects_back_for_resume(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app) as c:
        twiml = signed_post(c, "/telephony/twilio/voice", {"CallSid": "CAr0"}).text
        assert "<Redirect method='POST'>" in twiml and "resume=1" in twiml and "&amp;resume=1" in twiml


def test_dropped_stream_resumes_same_call(tmp_path):
    app, tel = _app(tmp_path)
    with TestClient(app) as c:
        sid, token = _ids(signed_post(c, "/telephony/twilio/voice", {"CallSid": "CAr1"}).text)
        with c.websocket_connect("/telephony/twilio/media") as ws:
            _start(ws, sid, token, "CAr1")
            assert json.loads(ws.receive_text())["event"] == "media"
        # left without a Twilio "stop": the connection dropped, the caller did not hang up
        _wait(c, sid, lambda d: d["session"].get("ended_at"))
        assert not tel.hangups  # the phone call is kept for the resume

        # Twilio follows <Redirect>: same CallSid -> a new stream for the same session.
        path = f"/telephony/twilio/voice?session_id={sid}&resume=1"
        twiml = signed_post(c, path, {"CallSid": "CAr1"}).text
        assert "<Connect><Stream" in twiml and _ids(twiml)[0] == sid
        with c.websocket_connect("/telephony/twilio/media") as ws2:
            _start(ws2, sid, token, "CAr1", stream="MZ2")
            assert json.loads(ws2.receive_text())["event"] == "media"
            d = _wait(
                c,
                sid,
                lambda d: "call.resumed" in _event_types(d) and d["session"]["call_status"] == "IN_PROGRESS",
            )
            assert d["session"]["ended_at"] is None
            ws2.send_text(json.dumps({"event": "stop"}))
        d = _wait(c, sid, lambda d: d["session"].get("ended_at"))
        agent = [t for t in d["turns"] if t["speaker"] == "agent"]
        assert agent[-1]["acts"].startswith("RESUMED")
        assert len({t["seq"] for t in d["turns"] if t["speaker"] == "agent"}) == len(agent)  # numbering continued

        # After a real hang-up the checkpoint is gone: a late redirect gets <Hangup/>.
        assert "<Hangup/>" in signed_post(c, path, {"CallSid": "CAr1"}).text


def test_resume_refused_for_other_call_or_after_limit(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app) as c:
        sid, token = _ids(signed_post(c, "/telephony/twilio/voice", {"CallSid": "CAr2"}).text)
        path = f"/telephony/twilio/voice?session_id={sid}&resume=1"
        for i in range(3):
            with c.websocket_connect("/telephony/twilio/media") as ws:
                _start(ws, sid, token, "CAr2", stream=f"MZ{i}")
                assert json.loads(ws.receive_text())["event"] == "media"
                if i == 0:
                    # another phone call can never pick up this conversation
                    assert "<Hangup/>" in signed_post(c, path, {"CallSid": "CAother"}).text
            time.sleep(0.3)
            twiml = signed_post(c, path, {"CallSid": "CAr2"}).text
            if i < 2:
                assert "<Connect>" in twiml  # resumes 1 and 2 allowed (max_call_resumes=2)
            else:
                assert "<Hangup/>" in twiml


# ---------------------------------------------------------------- two replicas, one Redis
def test_two_replicas_share_pending_calls_status_and_handoff(tmp_path):
    server = fakeredis.FakeServer()
    a_store = RedisStore(fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    b_store = RedisStore(fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    app_a, _ = _app(tmp_path, a_store, name="shared")
    app_b, tel_b = _app(tmp_path, b_store, name="shared")
    with TestClient(app_a) as a, TestClient(app_b) as b:
        # /voice handled by replica A, media stream lands on replica B.
        sid, token = _ids(signed_post(a, "/telephony/twilio/voice", {"CallSid": "CAm1"}).text)
        with b.websocket_connect("/telephony/twilio/media") as ws:
            _start(ws, sid, token, "CAm1")
            assert json.loads(ws.receive_text())["event"] == "media"
            assert b.app.state.app_state.sessions
            # Twilio's status callback reaches replica A: forwarded to the owner (B).
            form = {"CallSid": "CAm1", "CallStatus": "completed", "SequenceNumber": "1", "CallDuration": "7"}
            assert signed_post(a, "/telephony/twilio/status", form).status_code == 200
            sess_b = next(iter(b.app.state.app_state.sessions.values()))
            for _ in range(100):
                if sess_b.lifecycle.terminal:
                    break
                time.sleep(0.05)
            assert sess_b.lifecycle.terminal  # ended on B by the status forwarded from A
            ws.send_text(json.dumps({"event": "stop"}))
        d = _wait(a, sid, lambda d: d["session"].get("ended_at"))
        assert d["session"]["ended_reason"] == "call_completed"

        # Rate limits are shared too: the budget is per client, not per replica.
        ok = 0
        for c in (a, b, a, b, a, b, a):
            r = c.post("/api/operator/calls", json={"to": "+819012345678", "scenario": "A"}, headers=H)
            ok += r.status_code != 429
        assert ok == 5  # rate_limit_calls_per_hour=5 across both replicas


def test_redeploy_hands_call_to_other_replica(tmp_path):
    server = fakeredis.FakeServer()
    app_a, tel_a = _app(tmp_path, RedisStore(fakeredis.FakeAsyncRedis(server=server, decode_responses=True)), "shared")
    app_b, _ = _app(tmp_path, RedisStore(fakeredis.FakeAsyncRedis(server=server, decode_responses=True)), "shared")
    with TestClient(app_b) as b:
        a = TestClient(app_a).__enter__()
        sid, token = _ids(signed_post(a, "/telephony/twilio/voice", {"CallSid": "CAh1"}).text)
        wsc = a.websocket_connect("/telephony/twilio/media")
        ws = wsc.__enter__()
        _start(ws, sid, token, "CAh1")
        assert json.loads(ws.receive_text())["event"] == "media"
        # Replica A shuts down (redeploy) with the call live.
        sess = next(iter(a.app.state.app_state.sessions.values()))
        a.portal.call(lambda: asyncio.wait_for(_handoff(a.app.state.app_state, sess), 5))
        assert sess.c.state.ended_reason == "server_handoff" and not tel_a.hangups
        from starlette.websockets import WebSocketDisconnect

        ws.send_text(json.dumps({"event": "media", "media": {"payload": ""}}))
        with pytest.raises(WebSocketDisconnect):  # replica A closes the stream itself
            for _ in range(500):
                ws.receive_text()
        with contextlib.suppress(Exception):
            wsc.__exit__(None, None, None)
        a.__exit__(None, None, None)
        # Twilio's <Redirect> reaches replica B, which continues the same call.
        twiml = signed_post(b, f"/telephony/twilio/voice?session_id={sid}&resume=1", {"CallSid": "CAh1"}).text
        assert "<Connect>" in twiml
        with b.websocket_connect("/telephony/twilio/media") as ws2:
            _start(ws2, sid, token, "CAh1", stream="MZb")
            assert json.loads(ws2.receive_text())["event"] == "media"
            d = _wait(b, sid, lambda d: "call.resumed" in _event_types(d))
            reasons = [e["data"].get("reason") for e in d["audit"] if e["type"] == "call.disconnected"]
            assert reasons == ["server_handoff"]
            ws2.send_text(json.dumps({"event": "stop"}))


async def _handoff(state, sess):
    from app.main import _shutdown_session

    await _shutdown_session(state, sess)


def test_ready_reports_shared_store(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app) as c:
        assert c.get("/ready").json()["dependencies"]["shared_store"] == {"status": "ok", "kind": "memory"}
