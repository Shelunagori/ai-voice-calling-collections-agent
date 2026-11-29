"""Per-call usage metering and cost estimation.

Usage is counted, never estimated: each session gets thin wrappers around the shared
providers that count what was actually sent (audio seconds to STT, characters to TTS,
requests to the LLM). Telephony seconds come from Twilio's `CallDuration` on the final
status callback. Prices are configuration (all default to 0 = unknown), so no number in
the repository pretends to be a vendor quote; the estimate is only returned when the
rates for every component that was used are configured.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import asdict, dataclass, field
from typing import Any

from ..providers.base import LLMProvider, STTEvent, STTProvider, STTStream, TTSProvider


@dataclass
class CallUsage:
    telephony_seconds: float = 0.0
    stt_audio_seconds: float = 0.0
    stt_streams: int = 0
    tts_requests: int = 0
    tts_chars: int = 0  # characters sent to the TTS provider (billed)
    tts_chars_cached: int = 0  # characters served from a cache instead (not billed)
    llm_requests: int = 0
    llm_errors: int = 0
    answered_by: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["stt_audio_seconds"] = round(self.stt_audio_seconds, 2)
        d["telephony_seconds"] = round(self.telephony_seconds, 2)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> CallUsage:
        u = cls()
        for k, v in (d or {}).items():
            if hasattr(u, k) and k != "extra":
                setattr(u, k, v)
        return u


@dataclass(frozen=True)
class CostRates:
    """Prices per unit, in `currency`. 0 means "not configured"."""

    telephony_per_min: float = 0.0
    stt_per_min: float = 0.0
    tts_per_1k_chars: float = 0.0
    llm_per_request: float = 0.0
    currency: str = "USD"


def estimate_cost(usage: dict[str, Any] | CallUsage, rates: CostRates) -> dict[str, Any]:
    """Cost per component. A component that was used but has no rate is reported as None
    and makes the total None: a partial total would understate the real cost."""
    u = usage if isinstance(usage, CallUsage) else CallUsage.from_dict(usage)
    parts: dict[str, tuple[float, float]] = {  # name -> (quantity used, rate)
        "telephony": (u.telephony_seconds / 60, rates.telephony_per_min),
        "stt": (u.stt_audio_seconds / 60, rates.stt_per_min),
        "tts": (u.tts_chars / 1000, rates.tts_per_1k_chars),
        "llm": (float(u.llm_requests), rates.llm_per_request),
    }
    out: dict[str, float | None] = {}
    for name, (qty, rate) in parts.items():
        if qty <= 0:
            out[name] = 0.0
        else:
            out[name] = round(qty * rate, 6) if rate > 0 else None
    total = None if any(v is None for v in out.values()) else round(sum(v for v in out.values() if v), 6)
    saved = round(u.tts_chars_cached / 1000 * rates.tts_per_1k_chars, 6) if rates.tts_per_1k_chars > 0 else None
    return {"currency": rates.currency, "components": out, "total": total, "tts_saved_by_cache": saved}


# ---------------------------------------------------------------------- metering wrappers
class MeteredLLM:
    def __init__(self, inner: LLMProvider, usage: CallUsage) -> None:
        self.inner = inner
        self.usage = usage
        self.name = inner.name
        self.model = inner.model

    def __getattr__(self, item: str) -> Any:  # provider-specific attributes (e.g. lora flags)
        return getattr(self.inner, item)

    async def complete_json(self, system: str, user: str, schema: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self.usage.llm_requests += 1
        try:
            return await self.inner.complete_json(system, user, schema, timeout=timeout)
        except Exception:
            self.usage.llm_errors += 1
            raise

    async def stream_text(self, system: str, user: str, *, timeout: float) -> AsyncIterator[str]:
        self.usage.llm_requests += 1
        try:
            async for tok in self.inner.stream_text(system, user, timeout=timeout):
                yield tok
        except Exception:
            self.usage.llm_errors += 1
            raise


class MeteredTTS:
    def __init__(self, inner: TTSProvider, usage: CallUsage) -> None:
        self.inner = inner
        self.usage = usage
        self.name = inner.name
        self.model = inner.model
        self.sample_rate = inner.sample_rate

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)

    async def synthesize(self, text: str, language: str, *, context_id: str) -> AsyncGenerator[bytes, None]:
        # Counted at request time: the provider bills the characters it was sent, even
        # if a barge-in cancels playback halfway.
        cached = bool(getattr(self.inner, "is_cached", lambda *_: False)(text, language))
        if cached:
            self.usage.tts_chars_cached += len(text)
        else:
            self.usage.tts_requests += 1
            self.usage.tts_chars += len(text)
        async for chunk in self.inner.synthesize(text, language, context_id=context_id):
            yield chunk


class _MeteredSTTStream:
    def __init__(self, inner: STTStream, usage: CallUsage, sample_rate: int) -> None:
        self.inner = inner
        self.usage = usage
        self._bytes_per_s = sample_rate * 2  # PCM16 mono

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)

    async def send_audio(self, pcm16: bytes) -> None:
        self.usage.stt_audio_seconds += len(pcm16) / self._bytes_per_s
        await self.inner.send_audio(pcm16)

    async def finalize(self) -> None:
        await self.inner.finalize()

    def events(self) -> AsyncIterator[STTEvent]:
        return self.inner.events()

    async def close(self) -> None:
        await self.inner.close()


class MeteredSTT:
    def __init__(self, inner: STTProvider, usage: CallUsage) -> None:
        self.inner = inner
        self.usage = usage
        self.name = inner.name
        self.model = inner.model
        self.provides_endpointing = inner.provides_endpointing

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)

    async def open_stream(self, language: str, sample_rate: int) -> STTStream:
        stream = await self.inner.open_stream(language, sample_rate)
        self.usage.stt_streams += 1
        return _MeteredSTTStream(stream, self.usage, sample_rate)


def rates_from_settings(s: Any) -> CostRates:
    return CostRates(
        telephony_per_min=s.cost_telephony_per_min,
        stt_per_min=s.cost_stt_per_min,
        tts_per_1k_chars=s.cost_tts_per_1k_chars,
        llm_per_request=s.cost_llm_per_request,
        currency=s.cost_currency,
    )


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return v[max(0, min(len(v) - 1, round(p / 100 * len(v) + 0.5) - 1))]


def summarize_usage(rows: list[dict[str, Any]], rates: CostRates) -> dict[str, Any]:
    """Per-call usage and cost aggregates, overall and grouped by call outcome."""

    def outcome(r: dict[str, Any]) -> str:
        if r.get("promise_status") == "CONFIRMED":
            return "promise"
        u = r.get("usage") or {}
        if str(u.get("answered_by") or "").startswith("machine"):
            return "voicemail"
        return str(r.get("ended_reason") or r.get("call_status") or "unknown")

    def agg(group: list[dict[str, Any]]) -> dict[str, Any]:
        usages = [CallUsage.from_dict(r.get("usage")) for r in group]
        costs = [estimate_cost(u, rates)["total"] for u in usages]
        known = [c for c in costs if c is not None]
        cached = sum(u.tts_chars_cached for u in usages)
        billed = sum(u.tts_chars for u in usages)
        return {
            "calls": len(group),
            "avg_stt_audio_seconds": round(sum(u.stt_audio_seconds for u in usages) / len(group), 2),
            "avg_tts_chars": round(billed / len(group), 1),
            "avg_llm_requests": round(sum(u.llm_requests for u in usages) / len(group), 2),
            "tts_cache_char_share": round(cached / (cached + billed), 3) if cached + billed else None,
            "cost_per_call_p50": _pct(known, 50),
            "cost_per_call_p95": _pct(known, 95),
            "cost_known_for_calls": len(known),
        }

    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(f"{r.get('channel')}:{outcome(r)}", []).append(r)
    return {
        "currency": rates.currency,
        "rates_configured": any(
            (rates.telephony_per_min, rates.stt_per_min, rates.tts_per_1k_chars, rates.llm_per_request)
        ),
        "overall": agg(rows) if rows else None,
        "by_outcome": {k: agg(v) for k, v in sorted(groups.items())},
    }
