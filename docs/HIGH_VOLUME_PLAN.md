# High-volume calling plan

**Goal:** make the agent cheaper per call and able to run many calls at once, and prove both with
measured numbers. Motivation: appointment-setting and collections teams place a very large number of
outbound calls, and most are short (no answer, voicemail, quick refusal). At that volume, cost per
call and calls per server matter more than any single conversation.

**Status (2026-11-29):** all five steps are built and tested (DECISIONS.md D20–D25). The load test
(step 4) moved one process from ~200 to ~300 concurrent calls with mock providers, see
`backend/loadtest/RESULTS.md`. Nothing is measured on real calls yet.

Order: **1 cost meter → 2 TTS audio cache → 3 voicemail detection → 4 load test → 5 multi-replica
(optional)**. Each step ends with a before/after number.

## What the code does today (findings)

| Area | Current state | File |
|---|---|---|
| TTS | Every utterance is synthesised live by Cartesia, even identical sentences. One shared WebSocket per process for all calls. | `app/providers/cartesia.py` (`CartesiaTTS`) |
| Replies | Template-based by default (`TemplateRealizer`). About half of the English templates have no placeholders (`ASK_DOB`, `DOB_RETRY`, `CLARIFY`, `REPROMPT_SILENCE`, `SILENCE_END`, `CLOSING`, `TRANSFER`, `STOP_CONTACT_ACK`, `IDENTITY_FAILED`, `ASK_PLAN`, …). The greeting depends only on org + name, which are known before dialling. | `app/domain/responses.py`, `app/domain/realizer.py` |
| Playback | `_play()` consumes any async chunk stream, paces it and handles barge-in by generation number. It does not care where chunks come from, so a cache can sit behind the `TTSProvider` interface without touching the session. | `app/voice/session.py` (`_play`) |
| Telephony | `place_call()` sends no `MachineDetection` parameter: every voicemail is treated as a person, and the agent greets a recording. | `app/providers/twilio.py` |
| Capacity | `max_concurrent_sessions = 25` per process. Sessions, `pending_calls` and the rate limiter live in process memory, so the service can only run as one replica. | `app/config.py`, `app/state.py` |
| Measurement | Per-turn latency is measured (`TurnLatency`). There is no cost or usage record per call. | `app/voice/latency.py` |
| Load testing | Mock STT/TTS/LLM providers exist and the runtime is shared by browser, Twilio and eval paths, so a load test can drive the real runtime with mock providers. | `app/providers/mock.py`, `app/runtime.py` |

## Step 1: Cost and usage meter per call

Measure before optimising. Record **usage**, not prices; prices come from config so no number in the
repo pretends to be a vendor quote.

- New `app/voice/usage.py`: a `CallUsage` record per session with
  - `telephony_seconds` (from Twilio `CallDuration` on the `completed` status callback),
  - `stt_audio_seconds` (PCM bytes sent to the STT stream ÷ sample rate),
  - `tts_chars_synthesised` and `tts_chars_from_cache` (the second is filled in by step 2),
  - `llm_requests`, plus input/output tokens if the provider response reports them,
  - `answered_by` (filled in by step 3).
- Price table in settings (`COST_TELEPHONY_PER_MIN`, `COST_STT_PER_MIN`, `COST_TTS_PER_1K_CHARS`,
  `COST_LLM_PER_REQUEST`), default 0 = "unknown"; the estimate is only shown when rates are set.
- Persist with the session; add it to the session export and `/sessions` detail.
- Aggregate endpoint: cost per call, per minute and per outcome (promise, stop-contact, no answer,
  voicemail), with p50/p95.
- Tests: usage counters on the mock providers; a session export contains the usage block.

**Deliverable:** a table of where the money goes on real PSTN calls, by component.

## Step 2: TTS audio cache

Our biggest structural advantage: replies are templates, so many sentences are byte-identical
across calls. An agent whose LLM writes every reply cannot cache like this.

- New `CachingTTS` wrapper in `app/providers/tts_cache.py`, implementing `TTSProvider`:
  - key = hash of (provider, model, voice id, language, sample rate, exact text);
  - **hit:** yield the stored PCM in ~100 ms chunks, so pacing and barge-in in `_play()` work unchanged;
  - **miss:** stream from Cartesia as now and copy chunks into a buffer; store only when synthesis
    finished (`done`), never on cancel or error, so a barge-in never caches half a sentence.
- Storage: in-memory LRU with a byte limit first; optional disk/Postgres layer so the cache survives
  Render restarts and is shared between replicas later.
- **Pre-warm** at startup: render every placeholder-free template in EN and JA. Before dialling,
  pre-render the greeting for that call's debtor (org + name known), so first audio at pick-up costs
  no TTS round trip.
- Wire in `runtime.py` / provider factory behind `TTS_CACHE_ENABLED` (default on).
- Privacy: the greeting contains the debtor's name, so it goes in a short-TTL per-call entry, not the
  shared cache. Only text without personal data goes into the shared cache.
- Metrics: hit rate, chars saved, first-audio latency on hits vs misses (expected near zero on hits;
  measure it).
- Tests: hit/miss, no store on cancel, chunk alignment (whole PCM16 samples), barge-in on a cached
  utterance, cache key changes when voice or model changes.

**Deliverable:** TTS characters per call before/after, cache hit rate, first-audio latency on cached
turns.

## Step 3: Voicemail (answering machine) detection

At high volume many calls reach voicemail. Today the agent talks to the recording with STT, LLM and
TTS running.

- `place_call()`: add Twilio `MachineDetection=DetectMessageEnd` with `AsyncAmd=true` and
  `AsyncAmdStatusCallback` → new signed route `/telephony/twilio/amd`. Async AMD lets the call start
  normally while detection runs, so a human who answers is not kept waiting.
- On `AnsweredBy=human`: nothing changes.
- On `machine_end_beep` / `machine_end_other`: stop the session (no STT/LLM), play one fixed,
  pre-cached voicemail message that **does not disclose the debt or the reason for the call** (the
  identity-before-disclosure rule still applies), hang up.
- On `fax` / `unknown`: hang up, or treat as human — configurable.
- Record `answered_by` in usage and in the audit trail (`call.answered_by_machine`); the outcome
  becomes `voicemail_left` and counts as a contact attempt in the existing attempt limit.
- Retry scheduling is out of scope here; the outcome is recorded so a scheduler can use it later.
- Twilio charges extra per call for AMD; the cost meter from step 1 should include it.
- Tests: signed AMD callback, machine → no disclosure text ever sent, human → unchanged flow.
- Evidence: one real PSTN call that reaches a voicemail box, exported.

**Deliverable:** seconds and cost spent on a voicemail call, before vs after.

## Step 4: Load test

Find how many calls one server holds, and what breaks first.

- `backend/loadtest/`: a script that opens N simulated Twilio media-stream WebSocket clients against
  a running backend configured with mock providers that have realistic delays (STT ~300 ms, NLU
  ~900 ms, TTS first audio ~110 ms, values taken from our PSTN measurements). Each client plays a
  scripted caller (Scenario A flow) as μ-law audio frames at real-time pace.
- Ramp: 10 → 25 → 50 → 100 concurrent calls (raising `max_concurrent_sessions` for the test).
- Measure: turn latency p50/p95, event-loop lag, CPU, memory per call, dropped or late audio frames,
  failed sessions.
- Likely bottlenecks to check: Python-side audio work per frame (μ-law ↔ PCM, resampling, VAD) on one
  event loop; the single shared Cartesia TTS WebSocket; provider rate limits (we already hit
  Cloudflare's daily quota with HTTP 429 in the benchmark).
- Fix what breaks first (for example move per-frame audio work off the event loop, or a TTS
  connection pool), re-run, report before/after.
- Small real-provider run (around 5 calls at once) to see provider concurrency limits.

**Deliverable:** "one instance of size X holds N calls at p95 turn latency Y", with the breaking point
and the fix.

## Step 5 (optional): more than one replica

Only if step 4 shows one process is the limit.

- Move `pending_calls` and the rate limiter to Postgres or Redis.
- Make sure the Twilio voice webhook and the media-stream WebSocket for a call reach the replica that
  owns the session (sticky routing, or a session lookup on connect).
- Shared TTS cache store (from step 2) between replicas.

## Story when done

"At high call volume, cost per call and calls per server are what matter. I measured cost per call
on real PSTN calls, cut TTS spend by caching template audio (possible because the language model
only interprets and never writes the reply), stopped spending STT/LLM/TTS on voicemail, and
load-tested the runtime to N calls per instance at p95 latency Y."

All numbers in that sentence come from steps 1–4; none are filled in until measured.
