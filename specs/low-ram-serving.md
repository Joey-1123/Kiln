# Low-RAM CPU Serving + AirLLM-style Streaming

Run 4B–6B models on CPU-only 4 GB RAM. 4B works comfortably (Q4_K_M, mmap,
small ctx); 6B runs via Q4_K_M + mmap/swap (slow but functional).

## Architecture decisions

- **CPU inference stays llama.cpp** (D7). `cpu_stream` is an *opt-in*
  backend, surfaced by `kiln plan` when RAM verdict is `LIKELY_OOM`.
- **No silent auto-architecture.** Plan recommends; user chooses
  `kiln serve --backend cpu_stream --low-ram`.
- **6B quant: Q4_K_M + swap** (user choice). export ladder already covers it
  (`Q4_K_M/Q5_K_M/Q8_0/F16`), no export changes.

## Reality check (GGUF sizes)

| Model | Quant | GGUF | On 4 GB RAM |
|---|---|---|---|
| 4B | Q4_K_M | ~2.4 GB | works (mmap, small ctx) |
| 6B | Q3_K_M | ~2.8 GB | works via disk-streaming, slow |
| 6B | Q4_K_M | ~3.6 GB | swap / mmap re-reads, very slow |

KV cache ≈ `2 · layers · n_ctx · n_kv_heads · head_dim · 2B` (f16), halved by
`type_k/v="q8_0"`. Runtime floor 1 GiB. 500 MiB page-cache reserve for the
streamed layer.

## Phase A — `plan/cpu_fit.py` (torch-free)

- Component budget: weights by quant (Q8_0 1.06, Q5_K_M 0.79, Q4_K_M 0.58
  B/param) + vocab math (embed_tokens + lm_head, tie-aware) + KV (`type_k/v`
  aware) + runtime floor (1 GiB) + 500 MiB page-cache reserve for streamed
  layer.
- `max_safe_ctx()`: largest `n_ctx` where KV(n_ctx) ≤ RAM − floor; clamp +
  warn when requested > safe.
- Verdict per component (weights / KV / floor) → `serving_verdict`.
- Real extras numbers via `extras_resident_bytes` when a shard cache exists.
- `PlanResult` gains optional `serving_verdict` + `est_serve_gb`.
- Wire into `build_plan()` CPU branch (replace blind Q8_0 when constrained).

## Phase B — llama.cpp backend knobs

- `CPUBackend.load_model(..., n_ctx, n_threads, use_mmap, use_mlock, n_batch,
  type_k, type_v)`.
- `--low-ram` default: mmap on, mlock off, n_batch 128/256, type_k/v q8_0.
- Thread default: `psutil.cpu_count(logical=False)` (physical cores) with sane
  floor.
- Pass-through: `ServeConfig` → `LoadModelRequest` → gateway `/v1/load`.
- Prerequisite: pin `llama-cpp-python` (with `type_k/type_v`) in `serve`
  extras — currently a bare lazy import that fails in clean installs.

## Phase C — serve preflight

- `kiln serve --low-ram`: n_ctx clamp print, swap warning
  (`psutil.swap_memory` < 4 GB warn), disk-kind warning (rotary → mmap
  thrash).
- `utils/platform.py` gains `is_rotational_disk(path)` (fast `/sys/block`
  sysfs probe, cached, no Windows CIM cost; fall back to
  `detect_disk_kind` when unavailable) and `release_system_memory()`
  (`malloc_trim`, Linux-gated).
- `specs/project-plan.md`: Tier 0 (streamed, 4 GB) row.

## Phase D — `cpu_stream` backend (AirLLM port)

1. **D0 spike**: confirm `build_meta_skeleton(use_cache=True)` +
   `install_streaming(device="cpu", tier="disk", pin=False, require_pin=False)`
   yields a KV-cache-correct forward with 1–2 layers resident. Result decides
   D1 vs D2.
2. **D1** `src/kiln/engine/backends/cpu_stream.py`:
   - Reuse `resolve_model_weights`, `layer_shard.shard_checkpoint`,
     `build_meta_skeleton`, `materialize_extras`, `install_streaming` — no
     peft/LoRA.
   - Extras rework: lm_head as its own streamable shard (chunked or
     DiskSource), avoid whole-file `load_file` spike; tied-embedding
     pin-vs-stream decision.
   - New `prefetch_depth` param on `install_streaming`; `--low-ram` →
     prefetch disabled (prime-only), single-layer residency. NOT `buffers=1`
     (that clobbers slots via `slot_for = idx % n`).
   - `release_system_memory()` every N decoded tokens.
   - Register `cpu_stream` (`supports_cpu=True, requires_torch=True,
     supports_gguf=False`), dispatch in `_load_backend`.
   - MoE: stream one expert at a time (existing offload machinery).
3. **D2 fallback** if spike fails: hand-rolled layer loop, arch-allowlisted
   via `stream_arch_of`.

## All identified risks (locked in)

| Risk | Guard |
|---|---|
| Prefill spike | `n_batch` 128/256 on low-ram
| KV footprint | `type_k/v="q8_0"` halves it |
| Thread thrash | physical-core default via psutil |
| Page-cache death spiral | 500 MiB reserve; `max_safe_ctx` clamps |
| Heap arena creep | `platform.release_system_memory()` malloc_trim |
| Giant-vocab lm_head | vocab math in cpu_fit; lm_head streamable shard |
| Tied embeddings | detect `tie_word_embeddings`; pin-vs-stream decision |
| Zero-prefetch | `prefetch_depth` param, prime-only on low-ram |
| Rotary disk | `is_rotational_disk` warning (reuse `detect_disk_kind` fallback) |

## Change control

- Fragments under `changelog.d/0.1.1/`:
  `plan-cpu-ram-fit.feature.md`, `cpu-backend-mmap-params.feature.md`,
  `serve-low-ram-preflight.feature.md`, `cpu-stream-backend.feature.md`.
- Gates: `ruff`, full suite, `test_cli_startup_is_light.py`, changelog
  version-sync.

## Optional backends (out of scope here)

- `auto` deployment, `transformers` gating, `vllm`/`sglang` workers — deferred.

## Blocks (status)

- llama.cpp GGUF runtime: **resolved** — `llama-cpp-python==0.3.35` built
  (CPU, 4 GB box) and the full suite passes with it installed.
- `cpu_stream` real-hardware validation: **g8 PASS** (tiny ckpt generates +
  streams). g9 needs a real ~4B checkpoint (ram-tier OOM vs disk-tier stream);
  the tier routing bug that would have OOM'd low-ram loads was found and fixed.
- F5/F6 CI self-hosted-gpu runners.
- AMD ROCm real-hardware spot checks.