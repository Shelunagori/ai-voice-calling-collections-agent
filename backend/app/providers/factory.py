"""Build providers from settings. Missing credentials -> mock provider, never a crash."""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from ..config import Settings
from ..runtime import Providers
from .mock import FakeTelephony, MockLLM, MockNotifier, MockSTT, MockTTS

log = logging.getLogger(__name__)


def build_providers(s: Settings) -> Providers:
    labels: dict[str, str] = {}
    llm: Any
    if s.effective_llm_provider() == "cloudflare":
        from .cloudflare_llm import CloudflareLLM

        if s.cloudflare_ai_lora:
            llm = CloudflareLLM(
                s.cloudflare_account_id,
                s.cloudflare_api_token,
                s.cloudflare_ai_lora_model,
                s.llm_max_retries,
                lora=s.cloudflare_ai_lora,
            )
            labels["llm"] = f"cloudflare:{s.cloudflare_ai_lora_model}+lora:{s.cloudflare_ai_lora}"
        else:
            llm = CloudflareLLM(
                s.cloudflare_account_id, s.cloudflare_api_token, s.cloudflare_ai_model, s.llm_max_retries
            )
            labels["llm"] = f"cloudflare:{s.cloudflare_ai_model}"
    elif s.effective_llm_provider() == "ollama":
        from .ollama_llm import OllamaLLM

        llm = OllamaLLM(
            s.ollama_base_url, s.ollama_model, json_schema=s.ollama_json_schema, max_retries=s.llm_max_retries
        )
        labels["llm"] = f"ollama:{s.ollama_model}"
    elif s.mock_llm_latency_ms > 0:
        # Load testing: keep the LLM code path (and its latency) with a rule-backed mock.
        llm = MockLLM(latency_s=s.mock_llm_latency_ms / 1000)
        labels["llm"] = f"mock-llm:{s.mock_llm_latency_ms}ms"
    else:
        # In mock mode the rules parser is the language layer; no LLM object is used.
        llm = None
        labels["llm"] = "mock-rules"

    stt: Any
    if s.effective_stt_provider() == "cartesia":
        from .cartesia import CartesiaSTT

        stt = CartesiaSTT(s.cartesia_api_key, s.cartesia_stt_model, s.cartesia_version, time.monotonic)
        labels["stt"] = f"cartesia:{s.cartesia_stt_model}"
    else:
        script = [x.strip() for x in s.mock_stt_script.split("|") if x.strip()]
        stt = MockSTT(time.monotonic, script, final_delay_s=s.mock_stt_final_delay_ms / 1000, per_stream=bool(script))
        labels["stt"] = "mock"

    tts: Any
    if s.effective_tts_provider() == "cartesia":
        from .cartesia import CartesiaTTS

        tts = CartesiaTTS(
            s.cartesia_api_key,
            s.cartesia_tts_model,
            s.cartesia_version,
            s.cartesia_voice_id,
            s.cartesia_voice_id_ja,
            s.audio_sample_rate,
        )
        labels["tts"] = f"cartesia:{s.cartesia_tts_model}"
    else:
        tts = MockTTS(s.audio_sample_rate, first_chunk_delay_s=s.mock_tts_first_audio_ms / 1000)
        labels["tts"] = "mock"
    if s.tts_cache_enabled:
        from .tts_cache import CachingTTS

        tts = CachingTTS(tts, max_bytes=s.tts_cache_max_mb * 1024 * 1024, cache_dir=s.tts_cache_dir)

    telephony: Any
    if s.telephony_active:
        from .twilio import TwilioTelephony

        telephony = TwilioTelephony(
            s.twilio_account_sid,
            s.twilio_auth_token,
            s.twilio_phone_number,
            s.twilio_webhook_base_url,
            machine_detection=s.amd_enabled,
        )
        labels["telephony"] = "twilio"
    else:
        # Random per-process secret: with telephony off nothing can produce a valid signature.
        telephony = FakeTelephony(auth_token=s.twilio_auth_token or secrets.token_hex(32))
        labels["telephony"] = "fake"
    return Providers(llm=llm, stt=stt, tts=tts, telephony=telephony, notifier=MockNotifier(), labels=labels)


def build_judge_llm(s: Settings) -> Any:
    if s.effective_judge_provider() == "cloudflare":
        from .cloudflare_llm import CloudflareLLM

        return CloudflareLLM(
            s.cloudflare_account_id, s.cloudflare_api_token, s.cloudflare_judge_model or s.cloudflare_ai_model
        )
    return None


def voice_capable(p: Providers) -> bool:
    """Real speech in the browser needs a real STT; TTS may still be mock (text shown)."""
    return p.labels.get("stt", "mock") != "mock"


def mock_llm_for_tests() -> MockLLM:
    return MockLLM()
