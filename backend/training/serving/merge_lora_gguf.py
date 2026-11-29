"""Merge our LoRA adapter into a Gemma GGUF, so it can be served by Ollama / llama.cpp.

Why: Ollama no longer loads LoRA adapters, and the original google/gemma-2b-it weights are
gated on Hugging Face. Ollama's own copy of the base model is a GGUF file, and the adapter
only touches the attention projections, so the merge is a few matrix additions:

    W' = W + (alpha / r) * B @ A        for q_proj, k_proj, v_proj, o_proj in every layer

Use an F16 base (`gemma:2b-instruct-fp16`) so the merge adds no quantisation error; quantise
the merged model afterwards (`ollama create --quantize q4_K_M`).

    python training/serving/merge_lora_gguf.py --base <base.gguf> --adapter training/adapter --out vca-nlu-f16.gguf
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import gguf
import numpy as np
from safetensors.numpy import load_file

GGUF_NAME = {"q_proj": "attn_q", "k_proj": "attn_k", "v_proj": "attn_v", "o_proj": "attn_output"}
PEFT_KEY = re.compile(r"base_model\.model\.model\.layers\.(\d+)\.self_attn\.(\w+)\.lora_([AB])\.weight$")


def load_deltas(adapter_dir: Path) -> dict[str, np.ndarray]:
    cfg = json.loads((adapter_dir / "adapter_config.json").read_text())
    scale = cfg["lora_alpha"] / cfg["r"]
    weights = load_file(str(adapter_dir / "adapter_model.safetensors"))
    parts: dict[tuple[int, str], dict[str, np.ndarray]] = {}
    for k, v in weights.items():
        m = PEFT_KEY.match(k)
        if not m:
            raise SystemExit(f"unexpected adapter tensor {k}")
        parts.setdefault((int(m[1]), m[2]), {})[m[3]] = v.astype(np.float32)
    deltas = {}
    for (layer, proj), ab in parts.items():
        deltas[f"blk.{layer}.{GGUF_NAME[proj]}.weight"] = scale * (ab["B"] @ ab["A"])  # (out, in)
    return deltas


QUANTS = {
    "f16": (None, None),
    "q8_0": (gguf.GGMLQuantizationType.Q8_0, gguf.LlamaFileType.MOSTLY_Q8_0),
    "q5_0": (gguf.GGMLQuantizationType.Q5_0, gguf.LlamaFileType.MOSTLY_Q5_0),
    "q4_0": (gguf.GGMLQuantizationType.Q4_0, gguf.LlamaFileType.MOSTLY_Q4_0),
}


def _quantize(
    name: str, w: np.ndarray, qtype: gguf.GGMLQuantizationType | None
) -> tuple[np.ndarray, gguf.GGMLQuantizationType] | None:
    """Quantise 2-D weight matrices (not norms / small vectors), as llama.cpp does."""
    if qtype is None or w.ndim != 2 or not name.endswith(".weight") or w.shape[-1] % 32:
        return None
    return gguf.quants.quantize(np.asarray(w, dtype=np.float32), qtype), qtype


def merge(base: Path, adapter: Path, out: Path, quant: str = "f16") -> int:
    reader = gguf.GGUFReader(str(base))
    arch = bytes(reader.fields["general.architecture"].parts[-1]).decode()
    if arch != "gemma":
        raise SystemExit(f"expected a gemma GGUF, got {arch}")
    deltas = load_deltas(adapter)
    writer = gguf.GGUFWriter(str(out), arch=arch, endianess=reader.endianess)
    for field in reader.fields.values():
        if field.name == gguf.Keys.General.ARCHITECTURE or field.name.startswith("GGUF."):
            continue
        if quant != "f16" and field.name == "general.file_type":
            continue  # replaced below
        val_type = field.types[0]
        sub_type = field.types[-1] if val_type == gguf.GGUFValueType.ARRAY else None
        writer.add_key_value(field.name, field.contents(), val_type, sub_type=sub_type)

    qtype, ftype = QUANTS[quant]
    if qtype is not None:
        writer.add_key_value("general.file_type", int(ftype), gguf.GGUFValueType.UINT32)
    data: dict[str, np.ndarray] = {}
    types: dict[str, gguf.GGMLQuantizationType] = {}
    for t in reader.tensors:
        if t.name in deltas:
            if t.tensor_type not in (gguf.GGMLQuantizationType.F16, gguf.GGMLQuantizationType.F32):
                raise SystemExit(f"{t.name} is {t.tensor_type.name}: use an F16/F32 base for an exact merge")
            w = np.asarray(t.data, dtype=np.float32)
            d = deltas.pop(t.name)
            if w.shape != d.shape:
                raise SystemExit(f"{t.name}: base {w.shape} vs adapter delta {d.shape}")
            data[t.name] = (w + d).astype(t.data.dtype)
        else:
            data[t.name] = t.data
        types[t.name] = t.tensor_type
        # Only float tensors are quantised: some bases ship tensors that are already quantised
        # (Ollama's "fp16" Gemma keeps token_embd in Q8_0), and their data is raw bytes.
        is_float = t.tensor_type in (gguf.GGMLQuantizationType.F16, gguf.GGMLQuantizationType.F32)
        q = _quantize(t.name, data[t.name], qtype) if is_float else None
        if q is not None:
            data[t.name], types[t.name] = q
        # Byte shape + quant type: the writer derives the logical shape itself.
        writer.add_tensor_info(t.name, data[t.name].shape, data[t.name].dtype, data[t.name].nbytes, types[t.name])
    if deltas:
        raise SystemExit(f"adapter tensors without a base tensor: {sorted(deltas)[:4]}")

    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_ti_data_to_file()
    for t in reader.tensors:
        writer.write_tensor_data(data[t.name], tensor_endianess=reader.endianess)
    writer.close()
    return len(data)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--base", required=True, type=Path, help="F16 Gemma GGUF (e.g. Ollama's gemma:2b-instruct-fp16 blob)"
    )
    ap.add_argument("--adapter", default=Path(__file__).resolve().parents[1] / "adapter", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument(
        "--quant", default="f16", choices=list(QUANTS), help="smaller = faster decode (memory-bound); see RESULTS.md"
    )
    a = ap.parse_args()
    n = merge(a.base, a.adapter, a.out, a.quant)
    print(f"wrote {a.out} ({n} tensors, 72 attention matrices merged)")


if __name__ == "__main__":
    main()
