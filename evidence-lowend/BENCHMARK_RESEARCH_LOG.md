# Low-end CPU/GGUF benchmark log — 4B dense vs 7B MoE

Purpose: reproducible evidence for the paper's E3 ("serving snapshots") section.
All numbers were produced with **Kiln's own tooling** (`kiln benchmark`, `kiln serve`
+ SSE `/v1/chat/completions`), not an external harness.

## 0. Setup / fingerprint

| Item | Value |
|---|---|
| Date (UTC) | 2026-11-23 |
| Host | i3-7020U @ 2.30 GHz, 4 logical CPUs, x86_64, AVX2/FMA |
| RAM | 3.68 GiB total (3,862,444 kB); ~1.1–1.7 GiB available during runs |
| Swap | 4 GiB file swap (mostly unused) |
| Storage | /dev/sda2, `rotational=0` (SSD), 162 GB free |
| GPU | none usable (no nvidia-smi / rocm-smi; /dev/dri present, iGPU only) |
| OS | Arch Linux, kernel 7.3.4-arch1-2 |
| Python | CPython 3.12.14 (uv-managed) |
| Kiln | 0.1.0, git HEAD `02638c2351629a545eb598be2838de9cdea5ba27` |
| Backends | llama-cpp-python 0.3.35 (CPU wheel), fastapi 0.141.1, uvicorn 0.53.0, psutil 7.2.2, torch 2.14.0+cu130 |
| `kiln plan --json` | backend=cpu, quant=Q4_K_M, serving_est_gb=3.67, serving_max_ctx=4222, serving_verdict=**Possible (constrained settings)** |
| `kiln doctor --json` | status=warn (expected: no GPU, optional deps) |

E1 timings (bash `time` builtin): `kiln --version` 0.945 s, `kiln doctor --json` 59.2 s,
`kiln plan --json` 1.85 s.

## 1. Models

| ID | Model | File | Size | Type |
|---|---|---|---|---|
| A | Qwen3-4B-Instruct | `.models/Qwen3-4B-Q4_K_M.gguf` | 2.5 GB | dense, 4B, Q4_K_M |
| B | OLMoE-1B-7B-0924-Instruct | `raw_materials/models/lowend/OLMoE-1B-7B-0924-Instruct-Q4_K_M.gguf` | 4.0 GB | **MoE, 7B total / ~1B active**, Q4_K_M |

Model B source: `bartowski/OLMoE-1B-7B-0924-Instruct-GGUF`, file
`OLMoE-1B-7B-0924-Instruct-Q4_K_M.gguf`.

## 2. Reproduce

```bash
export KILN_GENERATION_TIMEOUT=600     # see Failure #1
bash evidence-lowend/run_one.sh qwen3_4b_dense .models/Qwen3-4B-Q4_K_M.gguf
bash evidence-lowend/run_one.sh olmoe_7b_moe raw_materials/models/lowend/OLMoE-1B-7B-0924-Instruct-Q4_K_M.gguf
# streaming-only re-run after the ping fix:
bash evidence-lowend/run_stream.sh qwen3_4b_dense .models/Qwen3-4B-Q4_K_M.gguf
bash evidence-lowend/run_stream.sh olmoe_7b_moe raw_materials/models/lowend/OLMoE-1B-7B-0924-Instruct-Q4_K_M.gguf
```

Shared knobs: `--backend cpu --requests 2 --max-tokens 16 --ctx 512 --n-threads 2
--n-batch 128 --kv-quant q8_0 --low-ram`; `use_mmap=true`, `use_mlock=false`.
Streaming prompt: "Explain what a mixture of experts is in one sentence.", 24 tokens,
temperature 0.0, via SSE.

## 3. Results — SUCCESS

### 3.1 Kiln non-streamed benchmark (`bench_*.json`)

| Model | End-to-end tok/s | Avg TTFT (s) | Wall (s) | Peak RSS | Load knobs |
|---|---|---|---|---|---|
| A: 4B dense | **0.681** | 23.20 | 46.99 | 2,760 MiB (2.70 GiB) | ctx512, 2 threads, batch128, q8_0 KV, mmap, low-ram |
| B: 7B MoE | **0.419** | 37.66 | 76.39 | 3,033 MiB (2.96 GiB) | same |

### 3.2 Kiln streaming probe (`stream_*.json`)

| Model | Decode tok/s | TTFT (ms) | Chunks | Peak RAM | Total (s) | Errors |
|---|---|---|---|---|---|---|
| A: 4B dense | **2.02** | 21,441.7 | 24 | 2.484 GiB | 33.35 | none |
| B: 7B MoE | **0.58** | 28,740.9 | 24 | 2.717 GiB | 70.17 | none |

Raw llama.cpp perf line from the MoE run: eval 5,629 ms / 16 runs = **2.84 tok/s**
with 1B active params — the difference vs Kiln's 0.42–0.58 tok/s is dominated by
mmap page-faults and prompt eval under RAM pressure, not by MoE compute.

### 3.3 Interpretation

- Dense 4B is ~1.6× faster end-to-end and ~3.5× faster at decode than the 7B MoE
  despite 4× more active params in the latter's case (1B active). Cause: the MoE's
  **full 7B weights (4.0 GB GGUF)** must be mmap'd/page-faulted from SSD, and only
  ~1.1–1.7 GiB RAM was free, so page-cache eviction dominates.
- TTFT is 21–38 s because prompt eval (22 tokens) plus first-token page faults
  dominate; this is a RAM-bound, not compute-bound, regime.
- Peak RSS (2.7–3.0 GiB) stays below physical RAM (3.68 GiB) but leaves no headroom.
- Verdict `Possible (constrained settings)` from `kiln plan` is accurate for this box.

## 4. Failures, root causes, and fixes

### Failure #1 — 4B non-streamed benchmark aborted with HTTP 504

- Symptom: `benchmark request failed: HTTP 504 {"error":{"code":"timeout","message":"Generation timed out"}}`,
  `BENCH_EXIT=1`, no JSON produced.
- Cause: gateway `src/kiln/engine/gateway.py:487` (and `:560` for Anthropic) had a
  **hardcoded 60 s generation deadline**. llama.cpp logged `eval time = 48,288 ms /
  15 runs = 0.31 tok/s`; one 16-token request needed ~80 s including prefill.
- Why it matters: a 60 s per-request deadline is reasonable for GPU serving but
  invalid for no-GPU/DRAM-constrained measurements — it silently censors slow runs.
- Fix applied: added `_generation_timeout()` reading env var
  `KILN_GENERATION_TIMEOUT` (default 60, so production behavior unchanged) and
  used it in both `asyncio.wait_for` calls. Re-ran with `KILN_GENERATION_TIMEOUT=600`:
  `BENCH_EXIT=0`, JSON produced.
- Paper note: report this as a **methodology caveat** — the low-end numbers require
  raising the gateway deadline; without the patch those runs are unmeasurable.

### Failure #2 — streaming probe crashed with `KeyError: 'choices'`

- Symptom: `stream_eval.py` line 42 `KeyError: 'choices'`, `STREAM_EXIT=1`.
- Cause: an SSE chunk with `event: ping` and `data: {}` (Kiln's 15 s keepalive,
  `gateway.py:194,653`) arrived. The probe parsed every `data:` line as an OpenAI
  delta, so the keepalive's empty JSON object had no `choices` key.
- Fix applied to `evidence-lowend/stream_eval.py`: track `event:` lines, skip
  `event: ping`, and record unexpected payloads in an `errors` array instead of
  raising. Re-ran both streaming probes: `STREAM_EXIT=0`, `errors: []`.
- Paper note: this is a **harness bug**, not a Kiln serving bug; keepalives are
  expected on slow links (TTFT > 15 s here).

### Failure #3 — first clean streaming runs reported `errors: [{}]`

- Cause: same keepalive ping, before the filter was added. Data values were still
  valid; superseded by the clean re-run above.

## 5. Code changes made for this study

1. `src/kiln/engine/gateway.py` — configurable generation timeout (default 60 s).
2. `evidence-lowend/stream_eval.py` — SSE keepalive handling + error capture.
3. `evidence-lowend/run_one.sh`, `run_stream.sh` — reproducible drivers.

No model weights, verdict logic, or estimator math was changed.

## 6. Scope note

Only GGUF / llama.cpp (`--backend cpu`) was benchmarked, because `cpu_stream`
(layer streaming) explicitly rejects GGUF (`supports_gguf=False`,
`engine/backends/cpu_stream.py:35`) and its real-hardware gate g9 is still
INCONCLUSIVE (`GATES.md:44-51`). A 13B+ MoE GGUF would need ~18 GiB and cannot
run non-streamed on 4 GiB; it was not attempted.
