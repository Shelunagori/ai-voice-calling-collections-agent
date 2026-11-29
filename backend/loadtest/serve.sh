#!/usr/bin/env bash
# Starts the backend for a load test: real runtime, mock providers with delays taken from the
# real PSTN measurements in README (STT final ~300 ms, NLU ~900 ms, TTS first audio ~110 ms),
# telephony routes enabled with a test-only Twilio token. Nothing external is called.
#   loadtest/serve.sh [port]            (default 8200)
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${1:-8200}"
DB="${LOADTEST_DB:-/tmp/vca-loadtest.db}"
rm -f "$DB"
exec env \
  APP_ENV=local LOG_LEVEL=WARNING \
  DATABASE_URL="sqlite+aiosqlite:///$DB" \
  LLM_PROVIDER=mock STT_PROVIDER=mock TTS_PROVIDER=mock \
  MOCK_LLM_LATENCY_MS="${MOCK_LLM_LATENCY_MS:-900}" \
  MOCK_STT_FINAL_DELAY_MS="${MOCK_STT_FINAL_DELAY_MS:-300}" \
  MOCK_TTS_FIRST_AUDIO_MS="${MOCK_TTS_FIRST_AUDIO_MS:-110}" \
  MOCK_STT_SCRIPT="${MOCK_STT_SCRIPT:-yes this is me|April 12 1988|30000 yen in two weeks|yes}" \
  TELEPHONY_ENABLED=true TWILIO_ACCOUNT_SID=ACloadtest TWILIO_AUTH_TOKEN=loadtest-token \
  TWILIO_PHONE_NUMBER=+15550001111 TWILIO_WEBHOOK_BASE_URL=https://loadtest.invalid \
  AMD_ENABLED=false POLICY_COUNTRY= \
  MAX_CONCURRENT_SESSIONS="${MAX_CONCURRENT_SESSIONS:-500}" \
  SESSION_IDLE_TIMEOUT_S=60 \
  .venv/bin/uvicorn app.main:create_app --factory --port "$PORT" --log-level warning
