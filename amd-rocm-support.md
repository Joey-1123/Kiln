# Kiln — AMD ROCm Support

Local planning note (gitignored/untracked). Covers the locked Track 2 (J) xgrammar
plan first, then the AMD ROCm support track.

---

## Track 2 (J) — xgrammar-backed constrained decoding

### Gap (confirmed)
`grammar` is passthrough-only: defined on `OpenAIChatRequest`/`AnthropicRequest`
(`gateway.py:79,134`) → `GenerateRequest` (`messages.py:57`), but **dropped** at both
engine call sites — `_handle_generate_sync` (`engine.py:206`) and
`_handle_generate_stream` (`engine.py:236`) never pass `grammar` to
`self._backend.generate(...)`. No backend masks logits.
`changelog.d/0.1.0/engine-grammar.feature.md` over-claims the feature.

### Dependency (locked) — dedicated `[grammar]` extra
```toml
[project.optional-dependencies]
grammar = ["xgrammar>=0.2.5"]
```
Serving stays broadly usable without it; ordinary serving never implicitly requires
it. Fail-closed at runtime covers the gap.

### Decided scope
- Support all three grammar formats: `json_schema`, `regex`, `ebnf`, via `detect_kind()`.
- Fail closed for ambiguous/unknown non-empty grammar strings (no guessing).
- **Do NOT** wire `tools` → JSON-schema grammar in J (that stays for I10 tool-call anchors).
- J owns: `explicit request.grammar → GrammarConstraint → xgrammar matcher → token masking`.

### Completion criterion (honest split)
> **CPU tests prove wiring and safety; GPU tests prove actual constrained decoding.**

### Commit sequence (each = impl + tests + ruff + startup-light gate + changelog fragment where feature-landing)

**C1 — Hermetic constraint layer** · `src/kiln/engine/grammar_constraint.py` (NEW)
- `detect_kind(grammar: str) -> str | None` — pure-python, torch/xgrammar-free:
  - starts with `{` or `[` → `json_schema`
  - starts with `^` → `regex`
  - contains a `::=` rule (`<name> ::= ...`) → `ebnf`
  - else `None`
  - Ambiguous/unknown non-empty → fail closed (documented rules + hermetic tests).
- `GrammarConstraint` class:
  - `compile(tokenizer, vocab_size)` — lazy-imports `xgrammar` (function-local),
    builds `TokenizerInfo.from_huggingface` + `GrammarCompiler` + `GrammarMatcher`;
    raises `GrammarUnavailableError` if import fails (fail-closed guarantee).
  - `accept(token_id)` / `is_terminated()` / `reset()` thin passthroughs.
- `GrammarUnavailableError(Exception)`.

**C2 — Capability + engine wiring + fail-closed**
- `BackendInfo.supports_grammar: bool = False`; CUDA `_INFO.supports_grammar = True`.
- Engine forwards `grammar=req.grammar` in both `_handle_generate_sync` and
  `_handle_generate_stream`.
- Engine guard: non-empty `grammar` + `supports_grammar is False` →
  `GenerateError(error_code="grammar_unsupported")` BEFORE touching the backend.
- Extend `tests/test_backends.py` defaults test.

**C3 — CUDA decoded constraint** (`cuda_native.py`)
- `generate`/`generate_stream` accept `grammar: str = ""`.
- Compile against `self._tokenizer` + vocab_size.
- Loop: fill bitmask → `xgr.apply_token_bitmask_inplace(logits[0,-1,:], bitmask.to(device))`
  → temp/top_p/softmax → sample → `accept_token(id)` → until `is_terminated()`.
  Grammar path = existing loop with masking inserted pre-softmax.

**C4 — GPU integration** · `tests/test_grammar_gpu.py` (NEW)
- `@pytest.mark.gpu`, self-skips unless CUDA + `KILN_QUANT_TEST_MODEL` (mirrors
  `test_moe_gpu.py`). Loads real xgrammar: **TokenizerInfo → GrammarCompiler →
  GrammarMatcher → bitmask → logits masking → sampling → accept_token →
  termination**, asserts valid constrained output. Runs on CUDA box.

**C5 — Changelog fragment**
- `changelog.d/<version>/grammar-constrained-decoding.feature.md`.

### Local suite (dev box: no torch/CUDA/xgrammar)
- `tests/test_grammar_constraint.py` (NEW): `detect_kind` per mode + `None`, ambiguity
  fail-closed; `compile` raises `GrammarUnavailableError` on import fail (monkeypatched)
  — fail-closed proven everywhere; **explicitly-labeled orchestration test** with a stub
  matcher driving mask→sample→accept→terminate ordering (docstring states
  orchestration-only, NOT real masking; real masking = `@pytest.mark.gpu` C4).
- `tests/test_engine.py`: fake backend `supports_grammar=False` + grammar →
  `GenerateError(grammar_unsupported)`; and `supports_grammar=True` forwards grammar.
- `tests/test_gateway.py`: keep passthrough; add engine-rejection path.
- `tests/test_backends.py`: defaults test for `supports_grammar`.

### Verify-by (each commit)
```
ruff check src/kiln/ tests/
pytest tests/test_grammar_constraint.py tests/test_engine.py \
    tests/test_gateway.py tests/test_backends.py \
    tests/test_cli_startup_is_light.py tests/test_supervisor_import_safety.py
```

### STATUS: ✅ COMPLETE (C1–C5 committed, branch master)
- C1 `6a3fc9a` hermetic constraint layer · C2 `7941f73` capability+guard+wiring ·
  C3 `77ffd98` CUDA masking · C4 `e41e3e7` GPU test · C5 `fba8445` `[grammar]` extra+fragment.
- Full fast suite green (`-m not gpu`); GPU tests self-skip locally (run `-m gpu` on CUDA box).
- Note: the pyproject `[grammar]` extra landed here in C5 (the earlier `a0d7cc2` commit was stale).

---

## AMD ROCm support — Track A (order #11)

### Current state (surveyed)
Accelerator-touching code is broader than just the backend and has NVIDIA/CUDA
assumptions across the tool.

**1. Backend layer — mostly clean but single-name:**
- `cuda_native.py` is the only GPU backend, `name="cuda"`. It uses
  `self._model.device` throughout (`cuda_native.py:219,251,259,265,324`) — no hardcoded
  `"cuda"` in the hot loop, so the *inference path is device-agnostic* and would work on
  ROCm as-is if the model landed on HIP.
- `engine._load_backend` hardcodes name→class dispatch: `name=="cuda"` → `CUDABackend`
  (`engine.py:309`), `name=="cpu"` → `CPUBackend`.
- `BackendInfo.name: str` — comment `"cuda" | "cpu"` (`backends/__init__.py:21`).

**2. Real CUDA-only assumptions (the actual work):**
- `kernels/decode.py:24` — `from torch.cuda import CUDAGraph`; `:78` `torch.cuda.is_available()`;
  `:80-82` CUDAGraph capture.
- `kernels/triton.py:84` — `torch.cuda.is_available()`.
- `expert_mover.py:67-68` — `if torch.cuda.is_available(): return "cuda"`.
- `doctor/__init__.py:104,196` — shells out to `nvidia-smi`; `torch.cuda.is_available()`;
  hardcoded `"CUDA {torch.version.cuda}"`.
- `plan/__init__.py:58,133` — `nvidia-smi` → `backend = "cuda"`.
- `tune/cache.py:33` — `nvidia-smi --query-gpu=uuid`.
- `tune/measure.py:23,28,32-41` — `torch.cuda.*` device + synchronize.
- `trainer/sft.py:167`, `trainer/dpo.py:183` — `fp16=torch.cuda.is_available()`.
- `quant/__init__.py:21-24`, `apply.py:27` — `"cuda"` tagged quant schemes.

### Confirmed fact driving the design (from locked audit)
> ROCm is **not a new API** — HIP exposes the same `torch.cuda.*` namespace. So
> ROCm = generalize **naming/probing/messaging** + one shared accelerator path;
> `device` string **stays `"cuda"`**. No second accelerator stack.

### Locked ROCm architecture (from AGENTS.md — Track A, order #11)
- `utils/platform.py` gains: `accelerator() -> nvidia|amd|none`, `torch_gpu_available()`,
  `torch_accel_version()` (detect `torch.version.cuda` vs `torch.version.hip`).
- `BackendInfo.device_family: str` (`nvidia`/`amd`/`any`) so `select_backend` + engine
  dispatch on family, not string equality.
- `cuda` = NVIDIA, `roc` = AMD, `auto` via the centralized probe only.
- AMD backend registers as `roc` explicitly.
- AMD CI job stays `workflow_dispatch`-gated (runner `amd/rocm`, `pytest tests/ -m gpu`)
  until real AMD hardware exists, then promoted into the GPU matrix.

### Recommended execution — engine+probe slice first, then peripheral slice

**Slice A — engine + probe (foundational, unlocks downstream stack):** ✅ DONE (A1–A3a)
1. `utils/platform.py` — add `accelerator()`, `torch_gpu_available()`,
   `torch_accel_version()` (all torch-free, importable by the light control plane). → `2f0a3ea`
2. `BackendInfo.device_family` — add field; `select_backend` filters on family;
   engine dispatch on capability not `name == "cuda"`. → `658adbb`
3. AMD registration — `roc` backend (`BackendInfo(name="roc", device_family="amd", …)`)
   reusing the shared `CUDABackend`-style inference path (`self._model.device`), as an
   ALIAS of the same class registered under `roc`. `auto` resolves via the centralized
   probe only. → `658adbb`
4. Generalize `kernel`/`expert_mover`/`decode` device detection to the centralized probe
   (single source of truth; `torch.cuda.is_available()` → `torch_gpu_available()`). → `20bb88f`

**Slice B — peripheral surfaces (doctor/plan/tune/train/quant):** ✅ DONE (A3b–A3d)
5. `doctor` — probe AMD (`rocm-smi` / `torch.version.hip`), report `AMD (ROCm …)`. → `646d213`
6. `plan` — accept AMD GPU in the gating/`backend = "cuda"/"roc"` logic. → `646d213`
7. `tune/cache.py`, `tune/measure.py` — generalize UUID + device+sync to the probe. → `404db74`
8. `trainer` — `fp16 = torch_gpu_available()` (HIP bf16/fp16). → `09ead25`
9. `quant` — keep `"cuda"` scheme tags but resolve target via family/probe. → `09ead25`

### STATUS: 🚧 PARTIAL — A1–A4 committed (probe + dispatch + peripheral slice), AMD real-hardware validation pending
Public commits (each = impl + tests + ruff + startup-light gate):
- **A1** `2f0a3ea` `utils/platform.py` — torch-free control-plane probes: `_import_torch()` (patchable),
  `torch_gpu_available()`, `torch_accel_version()` (`"cuda X"`/`"hip Y"`), `accelerator()`
  (nvidia|amd|none; total — catches `is_available()` exceptions). Tests patch `platform._import_torch`
  with fake torch (sys.modules stubbing hit `TORCH_LIBRARY` conflicts — abandoned). 14 tests.
- **A2** `658adbb` — `BackendInfo.device_family: str = "any"`; `select_backend(require_accel="")` +
  `_family_ok()`; CUDA `_INFO.device_family="nvidia"`; `_INFO_ROC` alias (name=`roc`,
  device_family=`amd`, same capability flags, "AMD ROCm alias (HIP)"); `register()` registers both;
  engine `_load_backend` dispatches on `supports_gpu`/`supports_cpu` (not `name == "cuda"`).
  Added `TestRequireAccel` (6) + `TestRocRegistration` (3). Backends suite 23 green.
- **A3a** `20bb88f` — engine-layer detection → `torch_gpu_available()` (lazy): `expert_mover.py`
  `device` property, `kernels/decode.py` `capture()` gate, `kernels/triton.py` `is_triton_available()`.
- **A3b** `646d213` — GPU discovery centralization: `gpu_devices()` runs `nvidia-smi` csv else
  `rocm-smi --json`, with pure `parse_nvidia_smi`/`parse_rocm_smi_json` (+ plain-text fallback) —
  hermetic unit tests (7). `doctor` reports "AMD: ..."/"NVIDIA: ..." and "AMD (ROCm)" on hip banner,
  distinguishes torch-absent vs no-device. `plan` `_get_gpu_info()` → dict `{family,name,vram_mib,uuid}`;
  `roc` backend on amd family; GPU reasoning branch now covers `roc` (no more "No CUDA GPU detected"
  for AMD). `test_backend_matches_hardware` trivialized since `vram_gb` is None on CPU box; added
  `test_amd_gpu_selects_roc_backend` (monkeypatched).
- **A3c** `404db74` — `tune/cache.py` `_gpu_uuid()` reads first UUID from `gpu_devices()` (drops
  hand-rolled nvidia-smi + `subprocess`); `tune/measure.py` gates on `torch_gpu_available()`.
- **A3d** `09ead25` — `trainer/sft.py` + `dpo.py` `fp16=torch_gpu_available()` (HIP fp16 via same
  namespace); `quant.available()` treats `roc` as GPU (offsets the cuda-tagged schemes);
  docstrings acknowledge the nvidia-cuda/amd-roc/cpu tri-state.
- **A4** `bfdbf7a` — `changelog.d/0.1.1/amd-rocm-support.feature.md`.

### Remaining in Track A (post-A4, not yet executed)
- AMD CI job (`workflow_dispatch`-gated, runner `amd/rocm`, `pytest tests/ -m gpu`) — needs real
  AMD hardware + a targeted ROCm integration test (mirror `test_grammar_gpu.py` pattern).
- Real-hardware validation of the `roc` path (doctor/plan/tune/quant behavior on HIP).

### Validation (as of A4)
- Local CPU fast suite green: `pytest tests/ -m "not gpu"` → 493 selected (492 passed, 1 skipped),
  startup-light + supervisor-import gates green. GPU tests self-skip locally (run `-m gpu` on hardware).
