"""Self-hosted LLM through Ollama (POST /api/generate, /api/chat).

Serves the post-trained interpreter (Gemma-2B + our LoRA, merged into a GGUF by
training/serving/merge_lora_gguf.py). For interpretation the request carries the *exact*
training prompt (`app.training.format.build_prompt`) with `raw: true`, so no chat template is
applied and train == serve byte for byte, as on the Cloudflare BYO-LoRA path.

`json_schema=True` also passes the action schema as Ollama's `format`, which constrains decoding
to schema-valid JSON (no unparseable completions). The completion is still parsed and
schema-validated by the caller, and any failure falls back to the deterministic parser.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..observability import metrics
from .base import ErrorKind, ProviderError


class OllamaLLM:
    name = "ollama"

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        json_schema: bool = True,
        max_retries: int = 1,
        keep_alive: str = "30m",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base = base_url.rstrip("/")
        self.model = model
        self.json_schema = json_schema
        self.max_retries = max_retries
        self.keep_alive = keep_alive  # keep the model loaded between calls (no cold load per turn)
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=3.0))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                r = await asyncio.wait_for(self._client.post(self.base + path, json=body), timeout=timeout)
            except (TimeoutError, httpx.TimeoutException) as e:
                metrics.inc("provider_errors", {"provider": "ollama", "kind": "timeout"})
                raise ProviderError(self.name, ErrorKind.TIMEOUT, f"no response in {timeout}s", retryable=True) from e
            except httpx.HTTPError as e:
                metrics.inc("provider_errors", {"provider": "ollama", "kind": "unavailable"})
                if attempt < self.max_retries:
                    attempt += 1
                    await asyncio.sleep(0.2 * attempt)
                    continue
                raise ProviderError(self.name, ErrorKind.UNAVAILABLE, type(e).__name__, retryable=True) from e
            metrics.observe(
                "provider_latency_ms", (time.monotonic() - started) * 1000, {"provider": "ollama", "op": path}
            )
            if r.status_code == 200:
                return r.json()
            kind = ErrorKind.BAD_REQUEST if r.status_code in (400, 404) else ErrorKind.UNAVAILABLE
            metrics.inc("provider_errors", {"provider": "ollama", "kind": kind.value})
            if kind == ErrorKind.UNAVAILABLE and attempt < self.max_retries:
                attempt += 1
                await asyncio.sleep(0.2 * attempt)
                continue
            raise ProviderError(self.name, kind, f"HTTP {r.status_code}: {r.text[:120]}")

    async def complete_json(self, system: str, user: str, schema: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        from ..training.format import build_prompt, parse_model_json

        body: dict[str, Any] = {
            "model": self.model,
            "prompt": build_prompt(system, user),
            "raw": True,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": 0, "num_predict": 160, "stop": ["<end_of_turn>"]},
        }
        if self.json_schema:
            body["format"] = schema.get("schema", schema)
        res = await self._post("/api/generate", body, timeout)
        try:
            return parse_model_json(str(res.get("response", "")))
        except (ValueError, json.JSONDecodeError) as e:
            raise ProviderError(self.name, ErrorKind.BAD_RESPONSE, f"no JSON in completion: {e}") from e

    async def stream_text(self, system: str, user: str, *, timeout: float) -> AsyncIterator[str]:
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": f"{system}\n\n{user}"}],
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": {"temperature": 0.3, "num_predict": 200},
        }
        try:
            async with asyncio.timeout(timeout):
                async with self._client.stream("POST", self.base + "/api/chat", json=body) as r:
                    if r.status_code != 200:
                        raise ProviderError(self.name, ErrorKind.UNAVAILABLE, f"HTTP {r.status_code}")
                    async for line in r.aiter_lines():
                        if not line:
                            continue
                        msg = json.loads(line)
                        tok = (msg.get("message") or {}).get("content", "")
                        if tok:
                            yield tok
                        if msg.get("done"):
                            return
        except TimeoutError as e:
            raise ProviderError(self.name, ErrorKind.TIMEOUT, f"no response in {timeout}s", retryable=True) from e
        except httpx.HTTPError as e:
            raise ProviderError(self.name, ErrorKind.UNAVAILABLE, type(e).__name__, retryable=True) from e
