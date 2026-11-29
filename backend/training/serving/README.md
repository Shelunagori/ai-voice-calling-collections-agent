# Self-hosted serving of the post-trained interpreter

The LoRA adapter (`training/adapter`, Gemma-2B-it base) is merged into a GGUF and served with
Ollama. Results: [docs/POST_TRAINING_RESULTS.md](../../../docs/POST_TRAINING_RESULTS.md#self-hosted-serving-2026-11-29).

## Build (from `backend/`)

```bash
ollama pull gemma:2b-instruct-fp16              # public F16 base, no Hugging Face token needed
BASE=$(ollama show gemma:2b-instruct-fp16 --modelfile | grep -m1 '^FROM ' | cut -d' ' -f2)
python training/serving/merge_lora_gguf.py --base "$BASE" --quant q8_0 --out training/serving/vca-nlu-q8_0.gguf
ollama create vca-nlu-q8 -f training/serving/Modelfile
rm training/serving/vca-nlu-q8_0.gguf           # Ollama keeps its own copy (2.7 GB)
```

`merge_lora_gguf.py` adds `(alpha/r)·B·A` to the 72 attention matrices (q/k/v/o in 18 layers) of the
F16 base and optionally quantises float weights (`--quant f16|q8_0|q5_0|q4_0`). Ollama ≥ 0.34 no
longer loads LoRA adapters at runtime, and `ollama create --quantize` does not accept GGUF imports,
which is why both steps happen in this script.

## Run the backend against it

```bash
LLM_PROVIDER=ollama OLLAMA_MODEL=vca-nlu-q8 uvicorn app.main:create_app --factory
python -m app.evaluation.nlu_bench --provider ollama --model vca-nlu-q8 --path runtime --concurrency 1
```

`OLLAMA_JSON_SCHEMA=true` (default) constrains decoding to the phase's action schema. Every
completion is still schema-validated, and any failure falls back to the deterministic parser.
