# Postman collection

Import all three files into Postman (**Import → files**):

- `ai-voice-collections-agent.postman_collection.json`: every API, grouped into folders
- `local.postman_environment.json`: backend `http://localhost:8000`, console `http://localhost:3000`
- `render.postman_environment.json`: the deployed Render backend and Vercel console

| Folder | What is in it | Auth |
|---|---|---|
| 01 Health & capabilities | `/health`, `/ready`, `/api/capabilities`, `/metrics` | none |
| 02 Scenarios & accounts | scenarios, account eligibility, contact points | none |
| 03 Sessions & audit | session list, session detail (usage, audit, cost estimate) | operator token for phone sessions |
| 04 Metrics | usage & cost by outcome, latency | none |
| 05 Operator | start outbound call, reset demo data | operator token |
| 06 Evaluation | run suite, LLM judge, runs, run detail | operator token for the LLM judge |
| 07 Telephony webhooks (Twilio) | voice, resume, status, AMD callbacks | Twilio signature (added automatically) |
| 08 WebSockets (reference) | `/ws/session` and `/telephony/twilio/media` message formats | — |
| 09 Frontend proxy (Next.js) | console's same-origin Start Call and session-detail routes | server adds the token |

## Variables to set in the environment

- `operatorToken`: the backend's `OPERATOR_TOKEN`.
- `twilioAuthToken` and `twilioWebhookBase`: the backend's `TWILIO_AUTH_TOKEN` and
  `TWILIO_WEBHOOK_BASE_URL`. Only needed for folder 07. A pre-request script signs each webhook
  (`X-Twilio-Signature`, HMAC-SHA1), so the backend accepts it like a real Twilio request.
- `toNumber`: a number on `DEMO_CALL_ALLOWED_NUMBERS`.

`sessionId`, `callSid` and `runId` are collection variables filled in by test scripts:
"List sessions" and "Start outbound call" set `sessionId`, and "Run evaluation" sets `runId`.

Postman's collection format cannot store WebSocket requests. Folder 08 describes both sockets; open
them with **New → WebSocket**.

Telephony webhooks return 404 unless the backend has `TELEPHONY_ENABLED=true` and Twilio credentials.
Calling the Start Call endpoint on a configured backend places a **real phone call**.
