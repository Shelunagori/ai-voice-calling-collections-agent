"""Load test: N simulated phone calls at once against a running backend (see loadtest/serve.sh).

Each simulated caller behaves like Twilio plus a person:
  1. signed POST /telephony/twilio/voice -> TwiML with session id + stream token;
  2. WebSocket /telephony/twilio/media, `start`, then a μ-law 8 kHz frame every 20 ms, as Twilio sends;
  3. waits until the agent has stopped talking, "speaks" (1.2 s of tone, which the server's VAD and
     the scripted mock STT turn into the next scripted line), then silence again;
  4. repeats for every scripted line; the server ends the call after the promise is confirmed.

Measured per level:
  * turn latency as the caller hears it: end of caller speech -> first agent audio frame. This includes
    end-of-turn detection and the mock provider delays, so compare levels against the 1-call baseline;
  * agent audio underrun: how late agent audio arrives compared with real-time playback inside one
    utterance (> 0 means the caller would hear a gap / stutter);
  * /health response time during the run: a proxy for event-loop lag on the server;
  * server CPU % and RSS (via `ps`, when --server-pid is given);
  * client event-loop lag, to show when the client (not the server) is the bottleneck.

Usage:
  loadtest/serve.sh 8200 &                      # in another terminal
  python -m loadtest.run_loadtest --levels 1,10,25,50,100 --server-pid <uvicorn pid>
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import re
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import websockets

from app.telephony.signature import compute_twilio_signature
from app.voice.audio import pcm16_to_ulaw

FRAME_S = 0.02
SILENCE = base64.b64encode(b"\xff" * 160).decode()  # 20 ms of μ-law silence at 8 kHz


def _tone_frames(seconds: float, hz: float = 220.0, amp: int = 9000) -> list[str]:
    n = int(8000 * seconds)
    pcm = b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * i / 8000))) for i in range(n))
    ulaw = pcm16_to_ulaw(pcm)
    return [base64.b64encode(ulaw[i : i + 160]).decode() for i in range(0, len(ulaw) - 159, 160)]


SPEECH = _tone_frames(1.2)


def pct(v: list[float], p: float) -> float | None:
    if not v:
        return None
    s = sorted(v)
    return s[max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))]


@dataclass
class CallResult:
    ok: bool = False
    error: str = ""
    turns: int = 0
    turn_latency_ms: list[float] = field(default_factory=list)
    max_underrun_ms: float = 0.0
    ended_by_server: bool = False
    duration_s: float = 0.0


async def one_call(i: int, a: argparse.Namespace, lines: int) -> CallResult:
    r = CallResult()
    t0 = time.monotonic()
    call_sid = f"CALOAD{i:06d}{int(t0 * 1000) % 100000:05d}"
    form = {"CallSid": call_sid, "From": "+819000000000"}
    path = "/telephony/twilio/voice"
    sig = compute_twilio_signature(a.auth_token, a.webhook_base + path, form)
    try:
        async with httpx.AsyncClient(timeout=15) as http:
            twiml = (await http.post(a.base + path, data=form, headers={"X-Twilio-Signature": sig})).text
        sid = re.search(r"name='session_id' value=\"([^\"]+)\"", twiml)[1]  # type: ignore[index]
        token = re.search(r"name='token' value=\"([^\"]+)\"", twiml)[1]  # type: ignore[index]
    except Exception as e:
        r.error = f"voice_webhook:{type(e).__name__}"
        return r

    ws_url = a.base.replace("http", "ws", 1) + "/telephony/twilio/media"
    last_agent = 0.0
    agent_since_speech: float | None = None
    speech_end: float | None = None
    agent_started = False
    try:
        async with websockets.connect(ws_url, max_size=2**20, open_timeout=15) as ws:
            start = {
                "streamSid": f"MZ{i}",
                "callSid": call_sid,
                "customParameters": {"session_id": sid, "token": token},
            }
            await ws.send(json.dumps({"event": "start", "start": start}))

            async def reader() -> None:
                nonlocal last_agent, agent_since_speech, agent_started
                utt_start: float | None = None
                utt_audio_s = 0.0
                async for raw in ws:
                    now = time.monotonic()
                    msg = json.loads(raw)
                    if msg.get("event") != "media":
                        continue
                    audio_s = len(base64.b64decode(msg["media"]["payload"])) / 8000  # μ-law, 1 byte/sample
                    if utt_start is None or now > utt_start + utt_audio_s + 0.5:
                        utt_start, utt_audio_s = now, 0.0  # a new utterance
                    else:
                        # Audio already received would have finished playing this long ago.
                        r.max_underrun_ms = max(r.max_underrun_ms, ((now - utt_start) - utt_audio_s) * 1000)
                    utt_audio_s += audio_s
                    last_agent = now
                    agent_started = True
                    if speech_end is not None and agent_since_speech is None:
                        agent_since_speech = now
                r.ended_by_server = True

            rd = asyncio.create_task(reader())
            spoken = 0
            queue: list[str] = []
            next_t = time.monotonic()
            deadline = t0 + a.call_timeout
            while not rd.done() and time.monotonic() < deadline:
                now = time.monotonic()
                if speech_end is not None and agent_since_speech is not None:
                    r.turn_latency_ms.append((agent_since_speech - speech_end) * 1000)
                    r.turns += 1
                    speech_end = agent_since_speech = None
                agent_quiet = agent_started and now - last_agent > a.quiet_s
                if not queue and speech_end is None and agent_quiet and spoken < lines:
                    queue = list(SPEECH)
                    spoken += 1
                if queue:
                    payload = queue.pop(0)
                    if not queue:
                        speech_end = now + FRAME_S
                else:
                    payload = SILENCE
                with contextlib.suppress(websockets.ConnectionClosed):
                    await ws.send(json.dumps({"event": "media", "media": {"payload": payload}}))
                next_t += FRAME_S
                await asyncio.sleep(max(0.0, next_t - time.monotonic()))
            if not rd.done():
                with contextlib.suppress(Exception):
                    await ws.send(json.dumps({"event": "stop"}))
                rd.cancel()
            r.ok = r.ended_by_server and r.turns >= lines
            if not r.ok and not r.error:
                r.error = "timeout" if time.monotonic() >= deadline else f"incomplete:{r.turns}/{lines}"
    except websockets.InvalidStatus as e:
        r.error = f"ws_status:{e.response.status_code}"
    except websockets.ConnectionClosedError as e:
        r.error = f"ws_closed:{e.code}"
    except Exception as e:
        r.error = f"ws:{type(e).__name__}"
    r.duration_s = time.monotonic() - t0
    return r


async def sample_server(a: argparse.Namespace, stop: asyncio.Event, out: dict[str, list[float]]) -> None:
    async with httpx.AsyncClient(timeout=10) as http:
        while not stop.is_set():
            t = time.monotonic()
            try:
                await http.get(a.base + "/health")
                out["health_ms"].append((time.monotonic() - t) * 1000)
            except Exception:
                out["health_errors"].append(1)
            if a.server_pid:
                with contextlib.suppress(Exception):
                    ps = await asyncio.to_thread(
                        subprocess.check_output, ["ps", "-o", "%cpu=,rss=", "-p", str(a.server_pid)], text=True
                    )
                    cpu, rss = ps.split()
                    out["cpu"].append(float(cpu))
                    out["rss_mb"].append(int(rss) / 1024)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 0.5)


async def client_lag(stop: asyncio.Event, out: list[float]) -> None:
    while not stop.is_set():
        t = time.monotonic()
        await asyncio.sleep(0.1)
        out.append(max(0.0, (time.monotonic() - t - 0.1) * 1000))


def cpu_seconds(pid: int) -> float | None:
    """Cumulative CPU time of the server process ([[dd-]hh:]mm:ss.ss), from `ps`."""
    if not pid:
        return None
    try:
        t = subprocess.check_output(["ps", "-o", "time=", "-p", str(pid)], text=True).strip()
    except Exception:
        return None
    days = 0
    if "-" in t:
        d, t = t.split("-", 1)
        days = int(d)
    parts = [float(x) for x in t.split(":")]
    secs = 0.0
    for x in parts:
        secs = secs * 60 + x
    return days * 86400 + secs


async def run_level(n: int, a: argparse.Namespace, lines: int) -> dict[str, Any]:
    stop = asyncio.Event()
    srv: dict[str, list[float]] = {"health_ms": [], "health_errors": [], "cpu": [], "rss_mb": []}
    lag: list[float] = []
    bg = [asyncio.create_task(sample_server(a, stop, srv)), asyncio.create_task(client_lag(stop, lag))]

    async def staggered(i: int) -> CallResult:
        await asyncio.sleep(i * a.ramp_s / max(1, n))
        return await one_call(i, a, lines)

    t0 = time.monotonic()
    cpu0 = await asyncio.to_thread(cpu_seconds, a.server_pid)
    results = await asyncio.gather(*(staggered(i) for i in range(n)))
    wall = time.monotonic() - t0
    cpu1 = await asyncio.to_thread(cpu_seconds, a.server_pid)
    cpu_exact = round((cpu1 - cpu0) / wall * 100, 1) if cpu0 is not None and cpu1 is not None else None
    stop.set()
    await asyncio.gather(*bg)
    lat = [x for r in results for x in r.turn_latency_ms]
    gaps = [r.max_underrun_ms for r in results if r.ok or r.turns]
    errors: dict[str, int] = {}
    for r in results:
        if r.error:
            errors[r.error] = errors.get(r.error, 0) + 1
    return {
        "calls": n,
        "ok": sum(r.ok for r in results),
        "errors": errors,
        "wall_s": round(wall, 1),
        "turns": len(lat),
        "turn_latency_ms": {
            k: (round(v) if v is not None else None)
            for k, v in (("p50", pct(lat, 50)), ("p95", pct(lat, 95)), ("max", max(lat) if lat else None))
        },
        "agent_audio_underrun_ms": {
            "p50": round(pct(gaps, 50) or 0),
            "p95": round(pct(gaps, 95) or 0),
            "max": round(max(gaps) if gaps else 0),
        },
        "health_ms": {
            "p50": round(pct(srv["health_ms"], 50) or 0, 1),
            "p95": round(pct(srv["health_ms"], 95) or 0, 1),
            "errors": len(srv["health_errors"]),
        },
        # avg = CPU time used / wall time over the whole level (exact); max = highest `ps` sample.
        "server_cpu_pct": {"avg": cpu_exact, "max": max(srv["cpu"]) if srv["cpu"] else None},
        "server_rss_mb_max": round(max(srv["rss_mb"]), 1) if srv["rss_mb"] else None,
        "client_loop_lag_ms_p95": round(pct(lag, 95) or 0, 1),
    }


def table(rows: list[dict[str, Any]]) -> str:
    h = "| calls | ok | errors | turn p50 | turn p95 | turn max | audio underrun p95 / max | /health p95 | CPU avg / max | RSS max | client lag p95 |"
    out = [h, "|" + "---|" * 11]
    for r in rows:
        t, g, hl, c = r["turn_latency_ms"], r["agent_audio_underrun_ms"], r["health_ms"], r["server_cpu_pct"]
        err = ", ".join(f"{k}×{v}" for k, v in r["errors"].items()) or "—"
        out.append(
            f"| {r['calls']} | {r['ok']} | {err} | {t['p50']} ms | {t['p95']} ms | {t['max']} ms | {g['p95']} / {g['max']} ms | "
            f"{hl['p95']} ms | {c['avg']}% / {c['max']}% | {r['server_rss_mb_max']} MB | {r['client_loop_lag_ms_p95']} ms |"
        )
    return "\n".join(out)


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", default="http://127.0.0.1:8200")
    p.add_argument("--webhook-base", default="https://loadtest.invalid", help="server's TWILIO_WEBHOOK_BASE_URL")
    p.add_argument("--auth-token", default="loadtest-token", help="server's TWILIO_AUTH_TOKEN")
    p.add_argument("--levels", default="1,10,25,50,100")
    p.add_argument("--lines", type=int, default=4, help="scripted caller lines per call (MOCK_STT_SCRIPT)")
    p.add_argument("--ramp-s", type=float, default=5.0, help="spread call starts over this many seconds")
    p.add_argument("--quiet-s", type=float, default=0.6, help="agent silence before the caller speaks")
    p.add_argument("--call-timeout", type=float, default=120.0)
    p.add_argument("--pause-s", type=float, default=3.0, help="pause between levels")
    p.add_argument("--server-pid", type=int, default=0)
    p.add_argument("--json-out", default="")
    a = p.parse_args()
    a.base = a.base.rstrip("/")
    a.webhook_base = a.webhook_base.rstrip("/")
    rows = []
    for n in (int(x) for x in a.levels.split(",")):
        print(f"level {n} ...", file=sys.stderr, flush=True)
        rows.append(await run_level(n, a, a.lines))
        print(json.dumps(rows[-1]), file=sys.stderr, flush=True)
        await asyncio.sleep(a.pause_s)
    print(table(rows))
    if a.json_out:
        report = {"args": {k: v for k, v in vars(a).items() if k != "auth_token"}, "levels": rows}
        await asyncio.to_thread(Path(a.json_out).write_text, json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
