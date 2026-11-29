# Load test results (2026-11-29)

**Question:** how many phone calls can one backend process run at the same time, and what breaks first?

**Answer (mock providers, one process, Apple M4):**
- **Before:** 200 calls worked cleanly. At 300, one CPU core was saturated, 10% of calls never started, and 289 database writes were lost.
- **After two fixes:** 300 calls run cleanly. At 400 all calls still complete, but CPU is close to one full core (89% average), so about **300 per process** is the practical limit.

## How the test works

`loadtest/serve.sh` starts the real backend: the real voice runtime, policy engine and database
writer, with mock speech providers. The mocks are given the delays we measured on real PSTN calls
(README, "Latency"): speech-to-text final transcript 300 ms, language model 900 ms, first TTS
audio 110 ms. Nothing external is called.

`loadtest/run_loadtest.py` simulates Twilio plus a caller for each call:
1. A signed `/telephony/twilio/voice` request.
2. A media-stream WebSocket that sends a μ-law frame every 20 ms, as Twilio does.
3. The caller "speaks" the four lines of scenario A (identity, date of birth, payment proposal, "yes")
   whenever the agent stops talking.

Call starts are spread over 15 s. Each call lasts about 100 s, so all calls at a level overlap.

**What is measured**

| Metric | Meaning |
|---|---|
| Turn latency | End of the caller's speech → first agent audio, as the caller hears it. Includes end-of-turn detection plus the mock delays, so the 1-call number is the baseline. |
| Audio underrun | How late agent audio arrives compared with real-time playback (> 0 = audible gap). |
| `/health` p95 | Response time of a trivial endpoint during the run: a proxy for event-loop lag. |
| CPU | Server CPU time ÷ wall time over the level (exact); max = highest `ps` sample. One process can use at most ~100%. |
| Client lag | The test client's own event-loop lag. It stayed ≤ 2 ms, so the client was never the bottleneck. |

## Before

| Calls | Completed | Turn p50 / p95 | Audio underrun p95 / max | `/health` p95 | CPU avg / max | Memory (RSS) | Database writes lost |
|---|---|---|---|---|---|---|---|
| 50 | 50 | 1830 / 1937 ms | 0 / 0 ms | 7 ms | 38% / 50% | 144 MB | 0 |
| 100 | 100 | 1828 / 1926 ms | 0 / 0 ms | 5 ms | 45% / 53% | 157 MB | 0 |
| 200 | 200 | 1835 / 1939 ms | 0 / 0 ms | 7 ms | 75% / 102% | 187 MB | 0 |
| **300** | **270** | 2194 / **2935 ms** | **218 / 234 ms** | **1069 ms** | 84% / 106% | 211 MB | **289** |

At 300 calls:
- 30 calls never got a turn in.
- Agent audio arrived up to 234 ms late, which a caller hears as stutter.
- 289 audit, state and latency writes failed with `QueuePool limit … reached, connection timed out`.

That last one is the serious failure for a collections product: an audit trail with holes.

## What was slow and what changed

**1. Audio conversion in pure Python (CPU)**

Every 20 ms of every call, μ-law ↔ PCM16 and 8 kHz ↔ 16 kHz conversion ran as per-sample Python
loops: about 0.3% of a core per call.

*Fix:* the same conversions with numpy (`app/voice/audio.py`), with the same tables, floor division and
truncation. `tests/test_audio_vectorised.py` proves the output is byte-identical to the old loops,
so speech recognition receives exactly the same audio.

| Per 20 ms frame | Before | After |
|---|---|---|
| Incoming: μ-law → PCM16 → 16 kHz | 28.6 µs | 2.7 µs |
| Voice activity detection | 8.2 µs | 1.6 µs |
| Outgoing: 16 kHz → 8 kHz → μ-law | 17.4 µs | 2.6 µs |

**2. One database transaction per event (lost writes)**

Every audit event, turn, latency row and state update took its own pooled connection.

*Fix:* `DbRecorder` drains its queue and writes up to 200 events in one transaction.
- Status updates that a later event in the same batch overwrites are skipped.
- The promise insert runs in a savepoint, so a duplicate never aborts a batch.
- If a batch fails, its events are retried one by one, so one bad event cannot lose the others.

`tests/test_recorder_batching.py` covers this. The pool size is now configurable (`DB_POOL_SIZE`,
`DB_MAX_OVERFLOW`).

## After

| Calls | Completed | Turn p50 / p95 | Audio underrun p95 / max | `/health` p95 | CPU avg / max | Memory (RSS) | Database writes lost |
|---|---|---|---|---|---|---|---|
| 1 | 1 | 1919 / 1953 ms | 0 / 0 ms | 7 ms | 3% / 6% | 122 MB | 0 |
| 100 | 100 | 1809 / 1934 ms | 0 / 0 ms | 5 ms | 33% / 46% | 142 MB | 0 |
| 200 | 200 | 1817 / 1935 ms | 0 / 0 ms | 4 ms | 45% / 60% | 173 MB | 0 |
| **300** | **300** | 1836 / 1933 ms | 0 / 0 ms | 7 ms | 65% / 95% | 191 MB | **0** |
| 400 | 400 | 1852 / 1997 ms | 0 / 0 ms | **127 ms** | **89%** / 110% | 237 MB | 5 (see below) |

- At 200 calls, CPU dropped from 75% to 45%.
- 300 calls now behave like 1 call: same latency, no audio gaps, nothing lost.
- 400 calls still complete with good latency. However, CPU is near one full core and `/health` slows to
  127 ms, so there is no headroom left. Plan on about **300 calls per process**, and use more
  processes or replicas (Redis shared state, DECISIONS D20) beyond that.
- Memory is about 0.4 MB per call.

**The 5 lost writes at 400 calls**

All five happened during the 400-call level, when the process was already at its CPU limit. They are
SQLite lock and pool timeouts (61 batches fell back to one-by-one writes; 5 of those single writes
failed). SQLite allows one writer at a time and is only the local test database. Production uses
PostgreSQL, which this test did not exercise.

## Limits of this test (be careful quoting the numbers)

- **Mock providers.** Real calls also keep a WebSocket to Cartesia speech-to-text and text-to-speech and
  make HTTP calls to the language model. That network work costs CPU this test does not include, so
  expect a lower per-process limit with real providers. The next measurement should repeat a small
  level (for example 20 calls) with real providers and compare CPU per call.
- **SQLite** for the database. PostgreSQL behaviour under 300+ writers is not measured here.
- **One machine** (Apple M4) runs both the server and the client. A cloud instance has different cores.
- **Synthetic speech.** The caller "speaks" a tone, and the mock speech-to-text returns scripted lines.

## Reproduce

```bash
cd backend
loadtest/serve.sh 8200 &
python -m loadtest.run_loadtest --levels 1,100,200,300,400 --ramp-s 15 --call-timeout 300 \
  --server-pid "$(pgrep -f 'port 8200')" --json-out results.json
```

Raw numbers: `results-before-1-100.json` (its CPU column came from `ps`, which under-reports on
macOS: use the 50–300 run instead), `results-before-50-300.json`, `results-after-1-400.json`.
