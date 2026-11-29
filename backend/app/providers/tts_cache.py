"""Text-to-speech audio cache.

Replies come from templates, so many utterances are byte-identical on every call ("Could you
please tell me your date of birth?"). This wrapper serves those from stored audio instead of
asking the TTS provider again: no provider cost and no provider round trip for first audio.

What may be cached (privacy):

* **Shared entries**: only text built entirely from *placeholder-free* templates (no name,
  company, amount or date can be in it). Checked by `is_static()`: the text must split into
  static template renderings joined the way `ResponsePlan.render()` joins them. Anything
  else (LLM rephrasing, slots) is synthesised live and never stored in the shared cache.
* **Per-call entries**: `prepare()` renders a known utterance for one call ahead of time (the
  greeting, while the phone rings). These live in this process only, expire after a short
  TTL and never go to disk.

A miss is only stored when synthesis finished: a barge-in never caches half a sentence.
Audio is replayed in ~100 ms chunks so pacing and barge-in in `VoiceSession._play` behave
exactly as with live audio. Optional disk persistence (`TTS_CACHE_DIR`) keeps the shared
entries across restarts, so pre-warming is paid once, not on every deploy.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import Any

from ..domain.models import Language
from ..domain.responses import T
from ..observability import metrics

log = logging.getLogger(__name__)

PLACEHOLDER = re.compile(r"\{[a-z_]+\}")
CHUNK_S = 0.1


def static_templates() -> dict[str, set[str]]:
    """Rendered text of every template without placeholders, per language code."""
    out: dict[str, set[str]] = {}
    for per_lang in T.values():
        for lang, tmpl in per_lang.items():
            if not PLACEHOLDER.search(tmpl) and tmpl.strip():
                out.setdefault(lang.value, set()).add(tmpl.strip())
    return out


def _sep(lang: str) -> str:
    return "" if lang == Language.JA.value else " "


class CachingTTS:
    def __init__(
        self,
        inner: Any,
        *,
        max_bytes: int = 32 * 1024 * 1024,
        cache_dir: str = "",
        private_ttl_s: float = 300.0,
        now: Any = time.monotonic,
    ) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.sample_rate = inner.sample_rate
        self.max_bytes = max_bytes
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.private_ttl_s = private_ttl_s
        self._now = now
        self._shared: OrderedDict[str, bytes] = OrderedDict()
        self._bytes = 0
        self._private: dict[str, tuple[float, bytes]] = {}
        self._static = static_templates()
        self.hits = 0
        self.misses = 0
        if self.cache_dir is not None:
            with contextlib.suppress(OSError):
                self.cache_dir.mkdir(parents=True, exist_ok=True)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)

    # ------------------------------------------------------------------ keys / policy
    def _voice(self, language: str) -> str:
        if language == Language.JA.value:
            return str(getattr(self.inner, "voice_id_ja", "") or getattr(self.inner, "voice_id", ""))
        return str(getattr(self.inner, "voice_id", ""))

    def key(self, text: str, language: str) -> str:
        """Audio differs by provider, model, voice, language and sample rate, so all are in the key."""
        raw = "\x1f".join((self.name, self.model, self._voice(language), language, str(self.sample_rate), text))
        return hashlib.sha256(raw.encode()).hexdigest()

    def is_static(self, text: str, language: str) -> bool:
        """True if `text` is one or more placeholder-free templates joined as render() joins them."""
        parts = self._static.get(language, set())
        text = text.strip()
        if not text or not parts:
            return False
        sep = _sep(language)
        n = len(text)
        ok = [False] * (n + 1)
        ok[0] = True
        for i in range(n):
            if not ok[i]:
                continue
            start = i
            if i and sep:  # parts after the first are joined with the separator
                if text[i : i + len(sep)] != sep:
                    continue
                start = i + len(sep)
            for p in parts:
                end = start + len(p)
                if end <= n and text.startswith(p, start):
                    ok[end] = True
        return ok[n]

    # ------------------------------------------------------------------ storage
    def _private_get(self, k: str) -> bytes | None:
        hit = self._private.get(k)
        if hit is None:
            return None
        if self._now() - hit[0] > self.private_ttl_s:
            self._private.pop(k, None)
            return None
        return hit[1]

    def _shared_get(self, k: str) -> bytes | None:
        audio = self._shared.get(k)
        if audio is not None:
            self._shared.move_to_end(k)
            return audio
        if self.cache_dir is None:
            return None
        try:
            audio = (self.cache_dir / f"{k}.pcm").read_bytes()
        except OSError:
            return None
        self._shared_put(k, audio, write_disk=False)
        return audio

    def _shared_put(self, k: str, audio: bytes, write_disk: bool = True) -> None:
        if len(audio) > self.max_bytes:
            return
        old = self._shared.pop(k, None)
        if old is not None:
            self._bytes -= len(old)
        self._shared[k] = audio
        self._bytes += len(audio)
        while self._bytes > self.max_bytes and self._shared:
            _, ev = self._shared.popitem(last=False)
            self._bytes -= len(ev)
        if write_disk and self.cache_dir is not None:
            tmp = self.cache_dir / f".{k}.{os.getpid()}.tmp"
            try:
                tmp.write_bytes(audio)
                tmp.replace(self.cache_dir / f"{k}.pcm")  # atomic: a reader never sees half a file
            except OSError:
                log.warning("tts_cache_disk_write_failed")

    def _lookup(self, text: str, language: str) -> bytes | None:
        k = self.key(text, language)
        return self._private_get(k) or (self._shared_get(k) if self.is_static(text, language) else None)

    def is_cached(self, text: str, language: str) -> bool:
        return self._lookup(text, language) is not None

    def stats(self) -> dict[str, Any]:
        return {
            "shared_entries": len(self._shared),
            "shared_bytes": self._bytes,
            "private_entries": len(self._private),
            "hits": self.hits,
            "misses": self.misses,
        }

    # ------------------------------------------------------------------ synthesis
    async def _render(self, text: str, language: str, context_id: str) -> bytes:
        buf = bytearray()
        async with contextlib.aclosing(self.inner.synthesize(text, language, context_id=context_id)) as stream:
            async for chunk in stream:
                buf += chunk
        return bytes(buf)

    async def synthesize(self, text: str, language: str, *, context_id: str) -> AsyncGenerator[bytes, None]:
        audio = self._lookup(text, language)
        if audio is not None:
            self.hits += 1
            metrics.inc("tts_cache", {"result": "hit"})
            step = max(2, int(self.sample_rate * CHUNK_S) * 2)
            for i in range(0, len(audio), step):
                yield audio[i : i + step]
            return
        self.misses += 1
        metrics.inc("tts_cache", {"result": "miss"})
        store = self.is_static(text, language)
        buf = bytearray()
        done = False
        async with contextlib.aclosing(self.inner.synthesize(text, language, context_id=context_id)) as stream:
            async for chunk in stream:
                if store:
                    buf += chunk
                yield chunk
            done = True
        if store and done and buf:
            self._shared_put(self.key(text, language), bytes(buf))

    async def prepare(self, text: str, language: str, *, context_id: str) -> bool:
        """Render one call's utterance ahead of time (e.g. the greeting while the phone rings)."""
        k = self.key(text, language)
        if self._private_get(k) is not None or (self.is_static(text, language) and self._shared_get(k)):
            return True
        try:
            audio = await self._render(text, language, f"prep:{context_id}")
        except Exception as e:
            log.warning("tts_prepare_failed", extra={"error": type(e).__name__})
            return False
        now = self._now()
        for old in [x for x, (t, _) in self._private.items() if now - t > self.private_ttl_s]:
            self._private.pop(old, None)
        self._private[k] = (now, audio)
        metrics.inc("tts_cache", {"result": "prepared"})
        return True

    async def prewarm(self, languages: Iterable[str]) -> int:
        """Synthesise every static template once (skipping ones already cached)."""
        n = 0
        for lang in languages:
            for text in sorted(self._static.get(lang, set())):
                k = self.key(text, lang)
                if self._shared_get(k) is not None:
                    continue
                try:
                    self._shared_put(k, await self._render(text, lang, f"prewarm:{n}"))
                    n += 1
                except Exception as e:
                    log.warning("tts_prewarm_failed", extra={"error": type(e).__name__, "language": lang})
                    return n
                await asyncio.sleep(0)
        if n:
            metrics.inc("tts_cache", {"result": "prewarmed"}, n)
        return n

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if closer:
            await closer()
