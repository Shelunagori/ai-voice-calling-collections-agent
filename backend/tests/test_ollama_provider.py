"""Ollama provider contract (local fake via httpx.MockTransport) and the LoRA merge maths."""

from __future__ import annotations

import json

import httpx
import numpy as np
import pytest

from app.domain.commands import interpretation_json_schema
from app.domain.models import DialogPhase
from app.domain.turn_context import context_for
from app.providers.base import ErrorKind, ProviderError
from app.providers.ollama_llm import OllamaLLM
from app.training.format import build_prompt

SCHEMA = interpretation_json_schema(context_for(DialogPhase.IDENTITY_DOB).allowed)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_sends_exact_training_prompt_raw_with_schema():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return httpx.Response(
            200, json={"response": '{"actions":[{"action":"PROVIDE_DOB","dob":"1988-04-12"}]}<end_of_turn>'}
        )

    llm = OllamaLLM("http://o:11434", "vca-nlu", client=client(handler))
    out = await llm.complete_json("SYS", "April 12 1988", SCHEMA, timeout=2)
    assert out == {"actions": [{"action": "PROVIDE_DOB", "dob": "1988-04-12"}]}
    assert seen["prompt"] == build_prompt("SYS", "April 12 1988") and seen["raw"] is True
    assert seen["format"] == SCHEMA and seen["options"]["temperature"] == 0 and seen["stream"] is False


async def test_schema_can_be_turned_off():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"response": '{"actions":[]}'})

    await OllamaLLM("http://o", "m", json_schema=False, client=client(handler)).complete_json(
        "s", "u", SCHEMA, timeout=2
    )
    assert "format" not in seen


@pytest.mark.parametrize(
    ("resp", "kind"),
    [
        (httpx.Response(200, json={"response": "sorry, no json"}), ErrorKind.BAD_RESPONSE),
        (httpx.Response(404, text="model not found"), ErrorKind.BAD_REQUEST),
        (httpx.Response(500, text="boom"), ErrorKind.UNAVAILABLE),
    ],
)
async def test_errors_become_provider_errors(resp, kind):
    llm = OllamaLLM("http://o", "m", max_retries=0, client=client(lambda req: resp))
    with pytest.raises(ProviderError) as e:
        await llm.complete_json("s", "u", SCHEMA, timeout=2)
    assert e.value.kind == kind


def test_merge_delta_is_alpha_over_r_times_b_at_a(tmp_path):
    from safetensors.numpy import save_file

    from training.serving.merge_lora_gguf import load_deltas

    rng = np.random.default_rng(0)
    a, b = rng.standard_normal((8, 16)).astype(np.float32), rng.standard_normal((4, 8)).astype(np.float32)
    save_file(
        {
            "base_model.model.model.layers.3.self_attn.k_proj.lora_A.weight": a,
            "base_model.model.model.layers.3.self_attn.k_proj.lora_B.weight": b,
        },
        str(tmp_path / "adapter_model.safetensors"),
    )
    (tmp_path / "adapter_config.json").write_text(json.dumps({"lora_alpha": 16, "r": 8}))
    d = load_deltas(tmp_path)
    assert list(d) == ["blk.3.attn_k.weight"]
    np.testing.assert_allclose(d["blk.3.attn_k.weight"], 2.0 * (b @ a), rtol=1e-6)
