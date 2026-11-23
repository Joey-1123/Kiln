# Kiln low-end simulation — 4 GiB / no-GPU laptop, 3B→7B Q4 ladder

This report answers one question: **what would Kiln's numbers look like on an
Intel i3-7020U laptop with 4 GiB of RAM, no GPU, and Arch Linux, serving larger
Qwen2.5 models?** No such laptop was available. The result is a *hybrid*: real
measurements on the evaluation host, with the laptop's hardware injected into
Kiln's own probe seams and a documented CPU-scaling projection.

Every number is tagged:

| Tag | Meaning |
|---|---|
| **[M]** | measured on the real evaluation host |
| **[I]** | injected into Kiln's probes (a simulated cap) |
| **[P]** | projected from a [M] value using the stated scaling assumption |

Provenance: evaluation branch `evaluation`, git HEAD
`147f7006d126680975a60128199aaab2c8b7746d`, base `master` at the same commit.
No HF tokens were configured, logged, or stored. All raw outputs are in
`raw_materials/evidence/lowend_*.json`; drivers are in `raw_materials/tools/lowend_*.py`.

---

## §0 Environment fingerprint

### Simulated target (the laptop under study) **[I]**

| Field | Value |
|---|---|
| OS | Arch Linux (rolling; kernel version assumed, not measured) |
| CPU | Intel Core i3-7020U, 2 cores / 4 threads, 2.3 GHz, Kaby Lake, AVX2, no AVX-512 |
| RAM | 4 GiB total; ~3 GiB usable after OS/desktop |
| GPU | none usable (Intel HD 620 iGPU; no CUDA, no ROCm) |
| Storage | 32 GiB free assumed for preflight scenarios |
| Python | 3.12.15 (assumed same as host toolchain) |
| Extras | `dev`, `train`, `serve` (llama-cpp CPU wheel), `psutil`, `seaborn` |
| Backend versions | kiln-cli 0.1.0, torch 2.15.0+cpu, llama-cpp-python 0.3.36, transformers 4.57.6, fastapi 0.165.0, uvicorn 0.54.0, pyzmq 27.3.0 **[M from host; Linux wheel assumed equivalent]** |
| Git | `147f7006d126680975a60128199aaab2c8b7746d` **[M]** |

### Measurement host (where [M] values came from) **[M]**

Windows 11 Pro 10.0.26300; AMD Ryzen 5 7600X (6C/12T); 31.1 GiB RAM; AMD RX 7900 GRE
(no usable CUDA/ROCm for Kiln); Python 3.12.15; git HEAD as above. Full fingerprint:
`raw_materials/evidence/env.json`.

### Scaling assumption **[P]**

The laptop's 2-thread decode throughput is estimated at **0.30–0.40×** the measured
2-thread host throughput (midpoint 0.35). Basis: the i3-7020U has half the core count,
roughly half the clock, and an older IPC generation than the Zen 4 host. This is an
assumption, not a measured ratio. Ranges are preserved; single-value projections use
the midpoint. Install and download stages are I/O-bound and are **not** scaled.

---

## E1 — time to first interaction

Real host timings **[M]** from `raw_materials/evidence/e1_timings.json`, plus laptop
projections **[P]** for CPU-bound stages from `lowend_projection.json`. The ladder's
fetch times are new [M] measurements from `lowend_models.json`.

| Stage | Host [M] (135M proxy) | Ladder fetch [M] | Laptop projection [P] |
|---|---|---|---|
| Install (fresh uv cache + venv) | 17.04 s | — | 17.04 s (network bound, unscaled) |
| `doctor` / `plan` (functional path) | 7.02 s | — | 20.06 s (÷0.35) |
| Model fetch, 135M GGUF | 14.95 s | — | 14.95 s (unscaled) |
| Model fetch, 3B Q4_K_M | — | **188.60 s** (1.93 GB) | 188.60 s (unscaled) |
| Model fetch, 7B Q4_K_M | — | **442.69 s** (4.68 GB) | 442.69 s (unscaled) |
| Serve warm-up (`/health` + `/v1/load`) | 1.42 s | — | 4.06 s (÷0.35) |
| First chat turn (32 tokens) | 0.26 s | — | 0.73 s (÷0.35) |

Host cumulative to first interaction with the 135M model: **40.7 s [M]**. With the
3B model on the host: about **222 s [M]** to first interaction, dominated by the
1.93 GB download. On the laptop the CPU-bound portion grows, but download dominates
until the model is cached locally.

![E1 stages](raw_materials/figures/lowend/lowend_e1_stages.png)

---

## E2 — hardware gating

All verdicts in this section are **[I]**: probes were replaced in-process by
`lowend_caps.py` (no 4 GiB machine was used). Raw output: `lowend_caps.json`,
`lowend_gating.json`.

| Case | Scenario | Verdict | Observed outcome / key lines |
|---|---|---|---|
| L-C1 | `kiln plan` with 4 GiB RAM, no GPU | **admit with constraint** (`Possible (constrained settings)`) | `backend=cpu`, `quant=Q4_K_M`, `serving_est_gb=3.67`, `max_ctx=6814`; reasoning: `No GPU detected. CPU serving available via llama.cpp backend. 4.0 GB RAM. Quant Q4_K_M. RAM-fit limits context to 6814 tokens…` |
| L-C2 | `kiln doctor` with same caps | **warn** | `gpu: warn — No GPU detected (CPU-only serving available)`; `dep:bitsandbytes: skip — not installed (>= 0.41.0)`; RAM/disk pass |
| L-C3 | 7B Q4_K_M, non-streamed, `n_ctx=4096`, q8_0 KV | **refuse — prevented bad run** | `total=5.471 GiB` vs 4 GiB; `max_safe_ctx=None`, verdict `Likely OOM`. No load is attempted. Streamed tier instead fits at `1.753 GiB` with `max_ctx=88228` |
| L-C4 | Disk preflight: 50 GB model, 1 GiB free | **refuse (KilnError before download)** | `model 50.00 GB + margin 2.50 GB = 52.50 GB needed; 1.00 GB free`; hint: `Free up space or choose another --dest on a larger volume.` |
| L-C5 | 3B Q4_K_M, `n_ctx=4096`, q8_0 KV | **admit** (`Recommended`) | `total=2.868 GiB`, `max_safe_ctx=70058` |

**What was prevented:** L-C3 is the important case. The cap estimator refuses the 7B
non-streamed load before any model bytes are read, and points to the streamed tier as
the only way that model could be attempted on 4 GiB. L-C4 refuses a download before a
single byte is transferred.

![E2 gating](raw_materials/figures/lowend/lowend_e2_gating.png)

---

## E3 — serving snapshots (3B → 7B Q4_K_M)

Both ladder models were really loaded and served on the host with laptop-like knobs:
**2 CPU threads, `n_ctx=512`, q8_0 KV, low-RAM profile, mmap on, mlock off**. Raw data:
`lowend_serving.json` (streaming), `lowend_bench_3B.json`, `lowend_bench_7B.json`,
`lowend_projection.json`, `lowend_caps.json`.

Prompt **[M]**: `Explain what a mixture of experts is in one sentence.` (10 words).

| Model + quant | Tokens in/out | Host TTFT [M] | Host decode [M] | Host peak RAM [M] | Laptop TTFT [P] | Laptop tok/s [P] | VRAM |
|---|---|---|---|---|---|---|---|
| Qwen2.5-3B-Instruct Q4_K_M (1.93 GB) | 10 / 24 | 311.2 ms | **15.08 tok/s** | 3.188 GiB | 778–1037 ms | **4.52–6.03 tok/s** | 0 (no GPU) |
| Qwen2.5-7B-Instruct Q4_K_M (4.68 GB) | 10 / 24 | 656.7 ms | **6.54 tok/s** | 7.147 GiB | 1642–2189 ms | **1.96–2.62 tok/s** | 0 (no GPU) |

Non-streaming `kiln benchmark` end-to-end throughput **[M]** (2 requests, 16 tokens):
3B **12.26 tok/s**, 7B **5.72 tok/s**. Both exits were 0; the `avg_ttft` field was
`null` because that harness uses non-streaming requests, so TTFT comes from the
streaming runs above.

**Fit verdict:** 3B peak RSS (3.188 GiB) is below the 4 GiB cap, so it fits with
mmap and q8_0 KV. 7B peak RSS (7.147 GiB) exceeds the cap; on the laptop it would
rely on page-cache thrash, which the cap estimator already refuses for the
non-streamed tier. Tensor shape inputs came from the real HF configs: 3B = 36 layers,
2 KV heads, head_dim 128; 7B = 28 layers, 4 KV heads, head_dim 128 **[M]**.

![Ladder throughput](raw_materials/figures/lowend/lowend_e3_ladder_tok_s.png)

![RAM fit](raw_materials/figures/lowend/lowend_e3_ram_fit.png)

---

## E4 — robustness

These are **[M]** results from the evaluation host, carried into the simulation
because the CLI, lint rules, and exit-code contract do not depend on the CPU or RAM
cap. Raw data: `e4_robustness.json`, `e4_light_startup.json` (summarised in
`lowend_gating.json`).

### Dataset lint

| File | Rows | Issues caught | Exit |
|---|---|---|---|
| `bad_alpaca.jsonl` | 5 | 4 (empty instruction, two missing loss targets, one duplicate) | 1 |
| `bad_chatml.jsonl` | 4 | 4 (invalid role, two missing assistant turns, empty messages) | 1 |
| `bad_unknown.jsonl` | 2 | 1 (unrecognized format) | 1 |
| `bad_malformed.jsonl` | 2 | 1 (invalid JSON at line 2) | 3 |

### Ship exit-code gate

Threshold **0.75**, metric `accuracy`: score 0.50 → `DON'T-SHIP`, exit **2**;
score 0.75 → `SHIP`, exit **0** (equality passes); score 0.90 → `SHIP`, exit **0**.
Each run printed `config_sha=<16 hex>`; eval policy is excluded from that hash.

### Light startup

| Probe | Result |
|---|---|
| `import kiln.cli` with all heavy deps installed | 0.294 s; **zero** heavy modules imported |
| `kiln version` | 0.451 s, exit 0 |
| `kiln mcp serve` tool list via MCP client | 1.497 s; tools: `kiln_plan`, `kiln_doctor`, `kiln_fetch`, `kiln_export_gguf`, `kiln_data_lint`, `kiln_data_stats` |

On the laptop these numbers would be slower, but the structural claim — the control
plane starts without importing torch/transformers — is unchanged.

![E4 robustness](raw_materials/figures/lowend/lowend_e4_robustness.png)

---

## Training (optional)

**Not evaluated for the simulated laptop.** 4 GiB RAM and no GPU make transformer
training impractical; no DPO preference set was prepared. For completeness, the
sanitized config is `raw_materials/data/train_config.yaml` (recipe/eval separated;
local base model; `quantization: none`).

Host-only reference run **[M]**, preserved from the main evaluation:

| Run | Model | Result | Exit |
|---|---|---|---|
| SFT #1 | SmolLM2-135M-Instruct | 921,600 / 135,436,608 trainable (0.68%); `train_runtime=1.3056 s`, `train_loss=1.1002`, 78 tokens | 0 |
| DPO | — | not evaluated | — |

| Artifact | Bytes **[M]** |
|---|---|
| LoRA adapter | 24,502,115 |
| Merged safetensors | 542,885,780 |
| Exported Q4_K_M GGUF | 105,453,568 |

These artifacts are host outputs, not laptop results.

---

## What is simulated, exactly

1. **Hardware** — `plan._get_gpu_info`, `_get_ram_gb`, `_get_disk_free_gb` were
   replaced in-process with `None`, `4.0`, and `32.0`. Doctor's GPU/memory/disk checks
   were replaced with equivalent fixed results. No fake hardware was reported as real.
2. **Fit math** — `cpu_fit.estimate_cpu_serve_bytes` used the *real downloaded GGUF
   byte sizes* (by converting bytes back to an effective parameter count at Q4_K_M,
   0.582 B/param) and the *real HF config* layer/head dimensions. The 4 GiB RAM cap
   is injected.
3. **Serving** — real llama.cpp runs used 2 threads and small contexts on the host;
   the laptop tok/s and TTFT are projections using the 0.30–0.40 factor, shown as
   ranges, never as a single measured value.
4. **E4 and training** — carried over from the host evaluation and labelled [M].

No cgroup, container, or actual 4 GiB machine was used. The report does not claim
otherwise.

---

## Figures

All files are in `raw_materials/figures/lowend/` (PNG, 160 dpi).

| Figure | Purpose |
|---|---|
| [`unified-loop.png`](raw_materials/figures/lowend/unified-loop.png) | data → train → serve → chat with four gates |
| [`architecture.png`](raw_materials/figures/lowend/architecture.png) | UX / gateway+engine / engine / backends layers |
| [`backend-matrix.png`](raw_materials/figures/lowend/backend-matrix.png) | backend capability and outcome matrix |
| [`preflight-flow.png`](raw_materials/figures/lowend/preflight-flow.png) | admit / warn / refuse flow |
| [`ship-exit-code-gate.png`](raw_materials/figures/lowend/ship-exit-code-gate.png) | threshold to exit 0 / 2 |
| [`lowend_e1_stages.png`](raw_materials/figures/lowend/lowend_e1_stages.png) | measured stage durations plus laptop CPU projections |
| [`lowend_e2_gating.png`](raw_materials/figures/lowend/lowend_e2_gating.png) | five gating verdicts |
| [`lowend_e3_ladder_tok_s.png`](raw_materials/figures/lowend/lowend_e3_ladder_tok_s.png) | measured vs projected 3B→7B throughput |
| [`lowend_e3_ram_fit.png`](raw_materials/figures/lowend/lowend_e3_ram_fit.png) | 4 GiB cap vs streamed/non-streamed fit |
| [`lowend_e4_robustness.png`](raw_materials/figures/lowend/lowend_e4_robustness.png) | lint issues, ship codes, light startup |

---

## Reproduction

```bash
# from D:\projects\xd\Kiln, on the evaluation branch with .venv active
.venv/Scripts/python.exe raw_materials/tools/lowend_find_models.py
.venv/Scripts/python.exe raw_materials/tools/lowend_fetch_models.py
.venv/Scripts/python.exe raw_materials/tools/lowend_caps.py
.venv/Scripts/python.exe raw_materials/tools/lowend_serving.py
.venv/Scripts/python.exe raw_materials/tools/lowend_project.py
.venv/Scripts/python.exe raw_materials/tools/lowend_gating.py
.venv/Scripts/python.exe raw_materials/tools/make_lowend_figures.py
```

Re-running `lowend_serving.py` restarts both model servers on ports 8128/8129 and
overwrites the JSON outputs; it takes several minutes for the 7B run.
