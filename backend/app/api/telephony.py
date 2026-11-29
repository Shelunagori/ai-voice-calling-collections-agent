"""Twilio Voice webhooks, Media Streams WebSocket and the protected outbound-call endpoint.

Flow for an operator-initiated demo call:
  POST /api/operator/calls  (Bearer OPERATOR_TOKEN, allow-listed number, contact policy)
    -> Twilio dials -> POST /telephony/twilio/voice (signed) -> TwiML <Connect><Stream>
    -> WS /telephony/twilio/media (per-call HMAC token) -> VoiceSession(channel=PHONE)
  POST /telephony/twilio/status (signed, idempotent) -> call lifecycle / disconnect handling
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..domain.audit import AuditType
from ..domain.models import Channel, Language
from ..domain.scenarios import SCENARIOS
from ..observability import metrics
from ..providers.base import ProviderError
from ..state import AppState
from ..voice.audio import downsample_16k_to_8k, pcm16_to_ulaw, ulaw_to_pcm16, upsample_8k_to_16k
from .routes import client_ip, get_state, require_operator
from .session_service import close_session, open_session

log = logging.getLogger(__name__)
router = APIRouter()
E164 = re.compile(r"^\+[1-9]\d{7,14}$")
TERMINAL_STATUSES = {"completed", "busy", "failed", "no-answer", "canceled"}


# Endings after which the same phone call may continue on a new media stream (call resume).
RESUMABLE_REASONS = {"media_stream_disconnected", "server_handoff", "superseded", "server_error"}
OWNER_REFRESH_S = 20.0
HANGUP_TWIML = "<?xml version='1.0' encoding='UTF-8'?><Response><Hangup/></Response>"


def stream_token(auth_token: str, session_id: str) -> str:
    if not auth_token:
        raise ValueError("refusing to derive a media-stream token from an empty key")
    return hmac.new(auth_token.encode(), f"media:{session_id}".encode(), hashlib.sha256).hexdigest()


def require_telephony(state: AppState = Depends(get_state)) -> None:
    """Telephony endpoints do not exist unless telephony is enabled *and* configured."""
    if not state.settings.telephony_active:
        raise HTTPException(404, "not found")


def _public_url(state: AppState, request: Request) -> str:
    base = state.settings.twilio_webhook_base_url.rstrip("/")
    q = f"?{request.url.query}" if request.url.query else ""
    return f"{base}{request.url.path}{q}"


async def _verified_form(request: Request, state: AppState) -> dict[str, str]:
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not state.settings.validate_twilio_signatures:
        return form
    sig = request.headers.get("x-twilio-signature", "")
    if not state.providers.telephony.validate_signature(_public_url(state, request), form, sig):
        metrics.inc("webhook_signature_failures")
        raise HTTPException(403, "invalid Twilio signature")
    return form


class CallRequest(BaseModel):
    to: str = Field(max_length=16)
    scenario: str = Field(default="A", max_length=2)
    language: Language = Language.JA


@router.post("/api/operator/calls", dependencies=[Depends(require_operator)])
async def start_call(body: CallRequest, request: Request, state: AppState = Depends(get_state)) -> dict[str, Any]:
    s = state.settings
    if not s.telephony_active:
        raise HTTPException(409, "telephony disabled: set TELEPHONY_ENABLED=true and Twilio credentials")
    if not await state.shared.allow("call", client_ip(request), s.rate_limit_calls_per_hour, 3600):
        raise HTTPException(429, "call rate limit reached")
    if not E164.match(body.to):
        raise HTTPException(403, "destination is not a valid E.164 number")
    if not s.demo_call_allow_any_number and body.to not in s.allowed_call_numbers:
        raise HTTPException(403, "destination is not on DEMO_CALL_ALLOWED_NUMBERS")
    key = body.scenario.upper()
    if key not in SCENARIOS:
        raise HTTPException(404, "unknown scenario")
    loaded = await state.repo.get_account(key)
    if not loaded:
        raise HTTPException(500, "demo data not seeded")
    debtor, account = loaded
    sid = uuid.uuid4()
    from ..runtime import policy_from_settings

    stops = await state.repo.stop_contact_scopes(account.debtor_id, body.to)
    decisions = policy_from_settings(s).evaluate_contact(
        account,
        state.policy_clock.now(),
        sid,
        debtor_stop_contact=stops["debtor"],
        contact_point_stop_contact=stops["contact_point"],
    )
    if not all(d.allowed for d in decisions):
        return {"status": "blocked_by_policy", "decisions": [d.to_dict() for d in decisions]}
    try:
        handle = await state.providers.telephony.place_call(body.to, str(sid))
    except ProviderError as e:
        raise HTTPException(502, f"telephony provider error: {e.kind.value}") from e
    await state.repo.increment_contact_attempts(account.account_id)
    _prepare_greeting(state, debtor, body.language, str(sid))
    await state.shared.put_pending(
        str(sid),
        {
            "scenario": key,
            "language": body.language.value,
            "call_id": handle.call_id,
            "decisions": [d.to_dict() for d in decisions],
            "contact": body.to,  # in memory only; persisted as a salted hash if the person asks to stop
        },
    )
    return {
        "status": "dialing",
        "session_id": str(sid),
        "call_id": handle.call_id,
        "decisions": [d.to_dict() for d in decisions],
    }


def _prepare_greeting(state: AppState, debtor: Any, language: Language, sid: str) -> None:
    """Synthesise the greeting while the phone rings, so first audio needs no TTS round trip.
    The text contains the person's name, so it is a private, short-lived entry (tts_cache.py)."""
    prepare = getattr(state.providers.tts, "prepare", None)
    if prepare is None:
        return
    from ..domain.controller import ConversationController

    text = ConversationController.greeting_text(debtor, language)
    task = asyncio.create_task(prepare(text, language.value, context_id=sid))
    state.background.add(task)
    task.add_done_callback(state.background.discard)


def _stream_twiml(state: AppState, sid: str) -> str:
    s = state.settings
    base = s.twilio_webhook_base_url.rstrip("/")
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    token = stream_token(s.twilio_auth_token, sid)
    # When the stream ends without a hang-up (dropped WebSocket, crashed or redeploying
    # replica), Twilio moves on to <Redirect> and asks us how to continue the same call.
    redirect = (
        f"<Redirect method='POST'>{escape(f'{base}/telephony/twilio/voice?session_id={sid}&resume=1')}</Redirect>"
        if s.call_resume_enabled
        else ""
    )
    return (
        "<?xml version='1.0' encoding='UTF-8'?><Response><Connect>"
        f"<Stream url={quoteattr(ws_base + '/telephony/twilio/media')}>"
        f"<Parameter name='session_id' value={quoteattr(sid)}/>"
        f"<Parameter name='token' value={quoteattr(token)}/>"
        f"</Stream></Connect>{redirect}</Response>"
    )


async def _resumable_checkpoint(state: AppState, sid: str, call_sid: str) -> dict[str, Any] | None:
    """A checkpoint may only continue the phone call it was taken on, a bounded number of times."""
    if not state.settings.call_resume_enabled or not sid:
        return None
    cp = await state.shared.load_checkpoint(sid)
    if not cp or not call_sid or (cp.get("call") or {}).get("call_id") != call_sid:
        return None
    if int(cp.get("resume_count") or 0) >= state.settings.max_call_resumes:
        await state.shared.delete_checkpoint(sid)
        metrics.inc("call_resume_refused", {"reason": "max_resumes"})
        return None
    return cp


@router.post("/telephony/twilio/voice", dependencies=[Depends(require_telephony)])
async def twilio_voice(request: Request, state: AppState = Depends(get_state)) -> Response:
    form = await _verified_form(request, state)
    sid = request.query_params.get("session_id") or ""
    if request.query_params.get("resume") == "1":
        cp = await _resumable_checkpoint(state, sid, form.get("CallSid", ""))
        if cp is None:
            return Response(HANGUP_TWIML, media_type="application/xml")
        metrics.inc("call_resume_requested")
        return Response(_stream_twiml(state, sid), media_type="application/xml")
    if not await state.shared.has_pending(sid):
        # Inbound (or unknown) call: start a fresh verification-first session.
        sid = str(uuid.uuid4())
        await state.shared.put_pending(
            sid,
            {
                "scenario": "A",
                "language": "ja",
                "call_id": form.get("CallSid", ""),
                "decisions": [],
                "inbound": True,
                "contact": form.get("From") or None,
            },
        )
    return Response(_stream_twiml(state, sid), media_type="application/xml")


@router.post("/telephony/twilio/status", dependencies=[Depends(require_telephony)])
async def twilio_status(request: Request, state: AppState = Depends(get_state)) -> dict[str, str]:
    form = await _verified_form(request, state)
    call_sid = form.get("CallSid", "")
    status = form.get("CallStatus", "")
    key = f"{call_sid}:{status}:{form.get('SequenceNumber', '')}"
    first = await state.repo.record_webhook_once(key, call_sid, "status", form)
    if not first:
        return {"status": "duplicate_ignored"}
    metrics.inc("call_status", {"status": status})
    if status in TERMINAL_STATUSES and call_sid:
        # Billed call length, reported once by Twilio when the call ends.
        with contextlib.suppress(ValueError):
            secs = float(form.get("CallDuration") or 0)
            await state.repo.merge_usage(values={"telephony_seconds": secs}, call_id=call_sid)
    msg = {"type": "call_status", "call_id": call_sid, "status": status, "duration": form.get("CallDuration")}
    if not await apply_call_status(state, msg):
        # The live session runs on another replica: forward to its owner.
        owner = await state.shared.owner_of(f"call:{call_sid}")
        if owner and owner != state.instance_id:
            await state.shared.send_control(owner, msg)
    return {"status": "ok"}


@router.post("/telephony/twilio/amd", dependencies=[Depends(require_telephony)])
async def twilio_amd(request: Request, state: AppState = Depends(get_state)) -> dict[str, str]:
    """Async answering-machine detection result (signed, idempotent)."""
    form = await _verified_form(request, state)
    call_sid = form.get("CallSid", "")
    answered_by = form.get("AnsweredBy", "unknown") or "unknown"
    if not await state.repo.record_webhook_once(f"{call_sid}:amd", call_sid, "amd", form):
        return {"status": "duplicate_ignored"}
    metrics.inc("answered_by", {"answered_by": answered_by})
    await state.repo.merge_usage(values={"answered_by": answered_by}, call_id=call_sid)
    msg = {"type": "answered_by", "call_id": call_sid, "answered_by": answered_by}
    if not await apply_answered_by(state, msg):
        owner = await state.shared.owner_of(f"call:{call_sid}")
        if owner and owner != state.instance_id:
            await state.shared.send_control(owner, msg)
    return {"status": "ok"}


async def apply_answered_by(state: AppState, msg: dict[str, Any]) -> bool:
    found = False
    for sess in list(state.sessions.values()):
        if sess.call_id == msg.get("call_id"):
            found = True
            await sess.on_answered_by(str(msg.get("answered_by")), state.settings.voicemail_action)
    return found


async def apply_call_status(state: AppState, msg: dict[str, Any]) -> bool:
    found = False
    for sess in list(state.sessions.values()):
        if sess.call_id == msg.get("call_id"):
            found = True
            status = str(msg.get("status"))
            sess.c.audit.record(AuditType.CALL_STATUS, sess.c.turn_index, status=status, duration=msg.get("duration"))
            if status in TERMINAL_STATUSES:
                await sess.end(f"call_{status}")
    return found


async def handle_control(state: AppState, msg: dict[str, Any]) -> None:
    """Control messages from other replicas (shared.py pub/sub)."""
    if msg.get("type") == "call_status":
        await apply_call_status(state, msg)
    elif msg.get("type") == "answered_by":
        await apply_answered_by(state, msg)
    elif msg.get("type") == "superseded":
        # The call's media stream reconnected to another replica, which now owns the call.
        with contextlib.suppress(ValueError):
            sess = state.sessions.get(uuid.UUID(str(msg.get("session_id"))))
            if sess is not None and not sess.lifecycle.terminal:
                sess.checkpoint_sink = None  # never overwrite the new owner's checkpoint
                sess.detached = True
                inner = getattr(sess.d.recorder, "inner", None)  # MetricsRecorder -> DbRecorder
                if inner is not None:
                    inner.detached = True  # the new owner writes the session row now
                await sess.end("superseded")


class TwilioTransport:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.stream_sid = ""
        self._lock = asyncio.Lock()
        self.closed = False

    async def _send(self, obj: dict[str, Any]) -> None:
        if self.closed or not self.stream_sid:
            return
        async with self._lock:
            try:
                await self.ws.send_text(json.dumps(obj))
            except (WebSocketDisconnect, RuntimeError):
                self.closed = True

    async def send_audio(self, pcm16: bytes, generation: int) -> None:
        payload = base64.b64encode(pcm16_to_ulaw(downsample_16k_to_8k(pcm16))).decode()
        await self._send({"event": "media", "streamSid": self.stream_sid, "media": {"payload": payload}})

    async def clear_audio(self, generation: int) -> None:
        await self._send({"event": "clear", "streamSid": self.stream_sid})

    async def send_event(self, event: dict[str, Any]) -> None:
        return None  # phone callers only get audio; operators watch via the audit trail


@router.websocket("/telephony/twilio/media")
async def twilio_media(ws: WebSocket) -> None:
    state: AppState = ws.app.state.app_state
    if not state.settings.telephony_active:
        await ws.close(code=1008)
        return
    await ws.accept()
    transport = TwilioTransport(ws)
    sess = rec = None
    reason = "media_stream_closed"
    try:
        while True:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=state.settings.session_idle_timeout_s)
            if len(raw) > state.settings.max_ws_message_bytes:
                continue
            msg = json.loads(raw)
            ev = msg.get("event")
            if ev == "start" and sess is None:
                start = msg.get("start", {})
                params = start.get("customParameters", {}) or {}
                sid = str(params.get("session_id", ""))
                expected = stream_token(state.settings.twilio_auth_token, sid)
                # Verify before consuming the pending entry, so a forged attempt cannot burn it.
                if not sid or not hmac.compare_digest(expected, str(params.get("token", ""))):
                    metrics.inc("media_stream_auth_failures")
                    await ws.close(code=1008)
                    return
                if state.draining or len(state.sessions) + state.opening >= state.settings.max_concurrent_sessions:
                    await ws.close(code=1013)  # entry kept: Twilio may retry the stream
                    return
                transport.stream_sid = start.get("streamSid", "")
                call_sid = str(start.get("callSid") or "")
                cp = None
                ctx = await state.shared.pop_pending(sid)
                if ctx is None:
                    # No fresh call waiting: this may be the same call reconnecting (resume).
                    cp = await _resumable_checkpoint(state, sid, call_sid)
                    if cp is None:
                        metrics.inc("media_stream_auth_failures")
                        await ws.close(code=1008)
                        return
                    ctx = cp["call"]
                call_sid = call_sid or ctx.get("call_id") or ""
                call_ctx = {
                    "scenario": ctx["scenario"],
                    "language": ctx["language"],
                    "call_id": call_sid,
                    "contact": ctx.get("contact"),
                }
                sess, rec = await open_session(
                    state,
                    scenario_key=ctx["scenario"],
                    language=Language(ctx["language"]),
                    channel=Channel.PHONE,
                    input_mode="voice",
                    transport=transport,
                    call_id=call_sid,
                    session_id=uuid.UUID(sid),
                    contact=ctx.get("contact"),
                    restore=cp,
                )
                for key in (sid, f"call:{call_sid}"):
                    prev = await state.shared.claim_owner(key, state.instance_id)
                    if prev and key == sid:
                        await state.shared.send_control(prev, {"type": "superseded", "session_id": sid})
                owner_refreshed = time.monotonic()
                if state.settings.call_resume_enabled:

                    async def sink(data: dict[str, Any], _sid: str = sid, _call: dict[str, Any] = call_ctx) -> None:
                        await state.shared.save_checkpoint(_sid, {**data, "call": _call})

                    sess.checkpoint_sink = sink
                if cp is not None:
                    await state.repo.update_session_status(uuid.UUID(sid), ended_at=None)
                    log.info("call_resumed", extra={"session_id": sid, "resume_count": sess.resume_count})
                else:
                    for d in ctx.get("decisions", []):
                        sess.c.audit.record(AuditType.POLICY_DECISION, 0, **d)
                await sess.start(resumed=cp is not None)
            elif ev == "media" and sess is not None:
                payload = msg.get("media", {}).get("payload", "")
                with contextlib.suppress(ValueError):
                    await sess.on_audio(upsample_8k_to_16k(ulaw_to_pcm16(base64.b64decode(payload))))
                if sess.lifecycle.terminal:
                    break
                if time.monotonic() - owner_refreshed > OWNER_REFRESH_S:
                    owner_refreshed = time.monotonic()
                    await state.shared.refresh_owner(str(sess.c.state.session_id), state.instance_id)
                    await state.shared.refresh_owner(f"call:{sess.call_id}", state.instance_id)
            elif ev == "stop":
                reason = "caller_hangup"
                break
    except (WebSocketDisconnect, TimeoutError):
        reason = "media_stream_disconnected"
    except Exception:
        log.exception("twilio_media_failed")
        reason = "server_error"
    finally:
        if sess is not None and rec is not None:
            if sess.lifecycle.terminal:
                reason = sess.c.state.ended_reason or reason
            # One shielded task: if this handler is cancelled while closing, the call is still
            # finished (hang-up or resume hand-off) instead of being skipped.
            await asyncio.shield(_close_and_finish(state, sess, rec, reason))
        # Close our side explicitly: Twilio only moves on to <Redirect> (resume) once the
        # stream is closed, and a hand-off must not wait for the caller to notice.
        with contextlib.suppress(Exception):
            await ws.close()


async def _close_and_finish(state: AppState, sess: Any, rec: Any, reason: str) -> None:
    try:
        await close_session(state, sess, rec, reason)
    finally:
        await _finish_call(state, sess, reason)


async def _finish_call(state: AppState, sess: Any, reason: str) -> None:
    sid = str(sess.c.state.session_id)
    resumable = state.settings.call_resume_enabled and reason in RESUMABLE_REASONS
    with contextlib.suppress(Exception):
        await state.shared.release_owner(sid, state.instance_id)
        await state.shared.release_owner(f"call:{sess.call_id}", state.instance_id)
    if resumable:
        # Keep the checkpoint and the phone call: Twilio follows <Redirect> and the call
        # continues on whichever replica answers (see twilio_voice, resume=1).
        metrics.inc("call_resumable_end", {"reason": reason})
        return
    with contextlib.suppress(Exception):
        await state.shared.delete_checkpoint(sid)
    tel = state.providers.telephony
    if sess.call_id and tel.live and reason not in ("caller_hangup", "transferred_to_human"):
        with contextlib.suppress(Exception):
            await tel.hangup(sess.call_id)
