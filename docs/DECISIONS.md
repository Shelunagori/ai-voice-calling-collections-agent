# Decision log

Decisions taken autonomously while building the POC. Each is reversible.

**D1 — Explicit runtime instead of Pipecat.** The voice loop is ~700 lines of explicit asyncio
(`app/voice/session.py`). Reason: barge-in ordering (invalidate generation → cancel → clear → confirm
stopped), read-back delivery tracking and deterministic virtual-clock testing are the point of the demo and
are easier to show and test without a framework. Pipecat remains a good option for production transports.

**D2 — Rules parser as mock LLM, fallback and safety net.** One deterministic EN/JA parser powers mock mode,
catches LLM failures, and independently detects stop-contact / human requests so they cannot be dropped.

**D3 — Templates by default; LLM phrasing optional and guarded.** `RESPONSE_MODE=template` keeps replies
compliant and fast; `llm` mode rephrases approved text and falls back on any guard violation or any number
not present in the template. Utterances that carry the terms themselves (disclosure, read-back, rejection
reasons, promise confirmation, stop-contact acknowledgement) are never paraphrased.

**D4 — Read-back must be heard.** A promise needs an explicit "yes" *after* ≥ 90 % of the read-back was
played. Otherwise barge-in ("yes" over an unfinished question) could create consent to terms not heard.

**D5 — Energy VAD with minimum-statistics floor.** Dependency-free, deterministic, adequate for a demo.
Production: model VAD (e.g. Silero) plus provider endpointing, tuned on labelled audio.

**D6 — Single replica by default; Redis for more (superseded in part by D20).** A live session is bound to
its WebSocket and process. Without `REDIS_URL` everything else (pending calls, rate limits) is in-process
too, so the default deployment stays one replica. With `REDIS_URL` see D20.

**D7 — SQLite for zero-setup local runs, PostgreSQL in production.** Portable column types; one Alembic
migration verified against both (`alembic check` in tests and CI).

**D8 — No Twilio/Cartesia SDKs.** REST/WebSocket calls with httpx/websockets keep adapters small and
contract-testable; domain code depends only on the provider protocols.

**D9 — Browser demo sessions start from pristine scenario terms.** Reviewer sessions are reproducible;
account-level flags (stop-contact, attempts) gate *outbound* contact, which the operator page shows.

**D10 — Mock TTS is near-silent PCM paced like speech.** Keeps interruption timing realistic without a TTS
key; the browser may voice replies with the Web Speech API, clearly labelled as a local stand-in.

**D11 — Git author.** Commits use the identity of the repository's initial commit (Shailendra Nagori) with a
`Co-Authored-By: Claude` trailer; the machine had no global git identity configured.

**D13 — Browser voice client outside React.** Socket, player and microphone live in
`lib/voice-client.ts` (`VoiceClient` + `SessionManager`), which catches every handler error and reports it
as an inline notice. Found after a production crash: an expression-bodied `useEffect` returned the Promise
that Chrome 14x's `scrollIntoView()` now returns, React called it as a cleanup and the route died. A
test now rejects expression-bodied effects.

**D14 — Operator features via a server-only token proxy, no browser login.** Railway keeps requiring
`OPERATOR_TOKEN` for phone-session detail and outbound calls. The browser calls two same-origin Next.js
route handlers (`GET /api/operator/sessions/[id]`, `POST /api/operator/calls`); the server adds the token.
A console password + signed cookie was built first and then removed at the owner's request: for a hiring
POC the reviewer friction outweighed the benefit. Consequence: the console itself is not access-controlled —
anyone with the URL can read phone-session audit detail and start calls to allowlisted numbers. Mitigations:
allowlist, backend hourly limit and contact policy, same-origin JSON only, per-instance duplicate/rate
guard on Start Call. Production would put SSO or Vercel Deployment Protection in front.

**D15 — Allowed-action contract instead of prompt wording.** Found on a real PSTN call: an invalid LLM DOB
fell back to an unconstrained parser that read a birth year as money. The phase now constrains every layer
(schema, parser, validation, controller) and partial DOBs are a typed action. Trade-off: in identity phases
payment talk ("I'll pay 20,000") is answered with a clarification instead of the pre-verification line.

**D16 — Stop-contact scope: debtor + contact point.** Found on a real PSTN call: stop-contact on
Scenario E did not block Scenario A to the same number, because the flag lived on E's account and each
scenario is a different synthetic debtor. A request now applies to the debtor (every account) and to the
number where it was heard (the person on the line), stored as a salted hash plus a masked label. Blocking by
raw number alone was rejected because unrelated debtors can share a number; blocking the debtor alone would
not have covered the observed case. Limitation: existing contact points cannot be backfilled (numbers were
never stored), so flags recorded before migration 0002 apply at debtor level only.

**D17 — Production refuses a non-durable database.** Found on Railway: `DATABASE_URL` was empty, so the
backend silently ran on the container's SQLite file and lost every session on redeploy. With
`APP_ENV=production/staging` (Railway environment variables as a safety net) startup now fails unless the
database is PostgreSQL. Failing was chosen over a warning because a failed health check keeps the previous
deployment serving, whereas a warning would still lose data. `ALLOW_EPHEMERAL_DATABASE=true` remains an
emergency/dev escape hatch (off by default, logged CRITICAL).

**D12 — Evaluation on a virtual clock.** Makes the suite deterministic and fast; wall-clock behaviour is
covered separately (`tests/test_wallclock_barge_in.py`). Latency numbers from the suite are labelled as
virtual/pipeline-only.

**D18 — Ground model numbers against the transcript, not against the parser.** The merge rule "the
deterministic parser is the evidence" discarded correct model readings whenever the parser misread the same
span ("April 12 19 88" → parser day=19; "60 thousand" → parser 1000): the 70B model scored 100% on split
years raw and 12.5% through the runtime. `nlu_rules.number_evidence` now lists every number the caller said
in any surface form; a model number is kept if it is in that set, replaced by the parser's value or dropped
otherwise, and never invented. A parser "day" that is the first half of a split year is discarded. Caller-
rights safety net, out-of-phase dropping and DOB non-padding are unchanged.

**D19 — Post-train the interpreter, keep the authority layer deterministic.** Gemma-2B + LoRA on synthetic
rows, trained and served on the exact production prompt (`app/training/format.py`), benchmarked on a frozen
held-out set with caller-rights recall as a hard gate. Served through Cloudflare BYO-LoRA behind
`CLOUDFLARE_AI_LORA`; the 70B JSON-mode path stays the default because the LoRA beta path measured 4.1 s p50.

**D20 — Shared state in Redis, routing at the application level.** Pending call contexts, rate-limit
windows, call checkpoints and a session-owner registry live behind one `SharedStore` interface
(`app/shared.py`): `MemoryStore` without `REDIS_URL`, `RedisStore` with it. No load-balancer stickiness is
needed: a media stream is one long-lived WebSocket, so it is pinned to the replica that accepted it. The
only cross-replica traffic is control messages: a Twilio status callback that reaches a replica without the
session is forwarded to the owner over Redis pub/sub. Pending contexts are consumed with `GETDEL`, so a
stream is accepted by exactly one replica. Rate limits are a sorted-set sliding window shared by all
replicas.

**D21 — Call resume on the same CallSid.** After each turn the session writes a checkpoint (collection
state, turn number, who spoke each turn, usage; no transcript text) to the shared store. The TwiML ends
with `<Redirect>` back to `/voice?resume=1`, which Twilio follows when the stream closes without a hang-up:
dropped WebSocket, crashed replica, or a redeploy that hands the call off (`server_handoff`). Any replica
can then continue the call. Rules: only the same CallSid can resume a checkpoint; at most
`MAX_CALL_RESUMES` per call; identity stays verified (same live call), but a read-back must be played again
before a "yes" can confirm a promise (D4); turn numbers continue from the database so rows never collide;
the replica that loses the call is told over pub/sub and stops writing the session row. Without Redis a
resume works only within the same process (dropped stream); a restart still ends the call.

**D22 — Usage is metered, cost is configured.** Each session wraps the shared providers with counters
(`app/voice/usage.py`): STT audio seconds, TTS characters, LLM requests; Twilio's `CallDuration` is merged
in from the final status callback. Prices come from `COST_*` settings. A component that was used but has
no rate makes the total "unknown" instead of a too-low number.

**D23 — Voicemail detection: async AMD, speak first, stop on a machine.** Outbound calls request Twilio
`MachineDetection=DetectMessageEnd` with `AsyncAmd=true`; the result arrives on the signed, idempotent
`/telephony/twilio/amd` callback (forwarded to the owning replica like status callbacks). The agent starts
talking as soon as the call connects, so a person never waits for detection. On `machine_end_*` the agent
stops whatever it is saying or processing and, with `VOICEMAIL_ACTION=leave_message`, plays one fixed
message that names no person, creditor or debt, then hangs up; `machine_start`, `fax` and
`VOICEMAIL_ACTION=hang_up` end the call without speaking. `human` and `unknown` continue normally. The
result is stored as `usage.answered_by` and in the audit trail (`call.answered_by`); outcomes
`voicemail_left` / `answering_machine` show up as "voicemail" on `/usage`.
Known limits: the greeting (which says the person's name) plays before detection finishes, as it does
today for anyone who answers; a result that arrives before the media stream opened is recorded in usage but
not applied to the session. Not yet run on a live call.

**D24 — TTS audio cache only for text that cannot contain personal data.** Replies are templates, so many
utterances repeat byte-for-byte across calls. `CachingTTS` (`app/providers/tts_cache.py`) wraps the TTS
provider. A text is shared-cacheable only if it splits exactly into placeholder-free templates joined
the way `ResponsePlan.render()` joins them, so no name, company, amount or date can end up in the shared
cache; LLM-rephrased text is never cached. The greeting (name + company) is rendered while the phone rings
into a private, in-memory entry with a short TTL, never written to disk. A miss is stored only after
synthesis finished, so a barge-in never caches half a sentence; hits are replayed in 100 ms chunks so
pacing and barge-in are unchanged. The key covers provider, model, voice, language and sample rate.
Startup pre-warms every fixed sentence (skipped for mock TTS); `TTS_CACHE_DIR` keeps them across restarts.
Usage records cached characters separately (`tts_chars_cached`), so the saving shows on `/usage`.

**D25 — Capacity work driven by a load test, not guesses.** `backend/loadtest/` simulates Twilio callers
against the real runtime with mock providers given our measured delays. It found two limits. First, per-sample
Python audio conversion saturated one core between 200 and 300 calls; it is now vectorised with numpy
(byte-identical output, proven by test), which adds numpy as a dependency. Second, one database
transaction per event exhausted the connection pool and lost 289 audit writes; `DbRecorder` now
writes batches in one transaction, skips status updates a later event overwrites, uses a savepoint for
the promise insert, and retries a failed batch one event at a time. Result: about 300 calls per process
with no change in latency and no lost writes. Not yet repeated with real providers or PostgreSQL.

**D26 — Self-hosted interpreter: Q8_0 GGUF on Ollama; 70B stays the default for now.** The LoRA adapter is
merged into Ollama's public F16 Gemma GGUF by our own script (Ollama dropped runtime adapters; the HF
weights are gated) and quantised to Q8_0. `LLM_PROVIDER=ollama` sends the exact training prompt in raw
mode, optionally schema-constrained. Measured on the held-out set it is 5.5× faster than BYO-LoRA on
Cloudflare and faster than the live 70B model (734 vs 940 ms p50, M4 GPU). However, it is 4.3 points
less accurate on the production path (88.0% vs 92.3%), so it is opt-in until v3 data closes that gap.
Q5/Q4 were rejected: they lost raw caller-rights recall.

