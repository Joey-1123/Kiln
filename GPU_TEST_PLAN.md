# Kiln — GPU Test Plan & Results Ledger

Run every GPU-gated test on the rig, compare the **expected** outcome below
against the **real** output, and record the verdict. All GPU tests are skipped
off-machine (no torch / CUDA here), so a run must happen on the CUDA box.

Run book: `uv run pytest tests/ -m gpu -v` with the fixtures below exported.

---

## 0. Prerequisites (env + fixtures)

| Var | What it points at | Needed by |
|---|---|---|
| `KILN_QUANT_TEST_MODEL` | dir of a tiny fp16 model (e.g. ~200M stub) | all `_gpu` tests except kernels |
| `KILN_QUANT_TEST_CALIB` | calibration JSONL for quantize | `test_quantize_preserves_parity` |
| `KILN_QUANT_TEST_SCHEME` (opt) | quant scheme, default `gptq` | `test_quantize_preserves_parity` |
| `KILN_PARITY_FIXTURE` + `KILN_PARITY_MODEL` | parity fixture (opt) | `test_live_cross_backend_parity` |

Python extras required on the rig: `[train]` (torch/peft/trl/bitsandbytes/accelerate),
`[grammar]` (xgrammar), `auto-gptq` + `awq` for the quantize parity test.

---

## 1. Preflight commands

| # | Command | Expected output (healthy rig) |
|---|---|---|
| P1 | `nvidia-smi` | GPU present; ~0% used; driver/CUDA version listed; no `ERR` |
| P2 | `uv run python -c "import torch; print(torch.__version__); print(torch.cuda.is_available()); print(torch.cuda.get_device_name(0))"` | `2.x.y+cu12x` / `True` / GPU name |
| P3 | `uv run python -c "import auto_gptq, awq, xgrammar; print('quant=OK grammar=OK')"` | `quant=OK grammar=OK` |
| P4 | `ls "$KILN_QUANT_TEST_MODEL" && test -s "$KILN_QUANT_TEST_CALIB" && echo FIXTURES-OK` | model dir listing + `FIXTURES-OK` |

---

## 2. Commands to run (full suite + per group)

| # | Command | Purpose |
|---|---|---|
| C1 | `KILN_QUANT_TEST_MODEL=$KILN_QUANT_TEST_MODEL KILN_QUANT_TEST_CALIB=$KILN_QUANT_TEST_CALIB uv run pytest tests/ -m gpu -v` | all GPU tests, one shot |
| C2 | `uv run pytest tests/test_kernels_gpu.py -v` | CUDA-graph decode kernels |
| C3 | `KILN_QUANT_TEST_MODEL=… uv run pytest tests/test_grammar_gpu.py -v` | xgrammar constrained decoding |
| C4 | `KILN_QUANT_TEST_FIXTURES=… uv run pytest tests/test_quantize_gpu.py -v` | quant parity vs fp16 (needs scheme+calib) |
| C5 | `KILN_QUANT_TEST_MODEL=… uv run pytest tests/test_moe_gpu.py -v` | MoE expert shards land on CUDA |
| C6 | `KILN_QUANT_TEST_MODEL=… uv run pytest tests/test_trainer_gpu.py -v` | trainer dispatch resolves + live QLoRA SFT step |
| C7 | `uv run pytest tests/ -m gpu --collect-only -q` | list exactly what will run (cross-check ①) |

---

## 3. Expected results — table

Expected verdict is **PASSED** for every `@pytest.mark.gpu` test when the rig
has CUDA + fixtures + extras; the two legitimate skips are called out.

| Test id @ file | Proves | Prereq | Expected | Real |
|---|---|---|---|---|
| `test_captured_graph_matches_eager` @ test_kernels_gpu | captured CUDA-graph decode ≈ eager (`allclose atol=1e-5`) | CUDA | **PASSED** | |
| `test_run_captured_requires_capture` @ test_kernels_gpu | `run_captured` before `capture()` raises `RuntimeError` | CUDA | **PASSED** | |
| `test_cuda_decoded_constraint_yields_valid_json` @ test_grammar_gpu | greedy constrained decode emits parseable `{"ok": bool}` | CUDA + `$KILN_QUANT_TEST_MODEL` + xgrammar | **PASSED** | |
| `test_cuda_streaming_grammar_terminates_and_is_valid_json` @ test_grammar_gpu | streaming constrained decode terminates, parses `{"n": int}` | same | **PASSED** | |
| `test_quantize_preserves_parity` @ test_quantize_gpu | quantized (gptq/awq) artifact matches fp16 greedy token stream | + `$KILN_QUANT_TEST_CALIB` + auto_gptq/awq | **PASSED** | |
| `test_moe_experts_land_on_cuda_device` @ test_moe_gpu | loaded expert shards resident on `cuda` tier, every tensor `device.type=="cuda"` | + MoE-shaped fixture | **PASSED** *(SKIP ok if fixture has no expert tensors)* | |
| `test_wrapper_symbols_resolve` @ test_trainer_gpu | all 21 `_TRAINERS` dispatch entries import & are callable | + `$KILN_QUANT_TEST_MODEL` | **PASSED** | |
| `test_sft_qlora_trains_one_step` @ test_trainer_gpu | live 4-bit QLoRA SFT step: `success`, `out/adapter/` dir, `train_loss` in metrics | same | **PASSED** | |
| `test_live_cross_backend_parity` @ test_parity_oracle *(opt)* | CPU↔GPU engines agree on a generated fixture | + `$KILN_PARITY_FIXTURE`/`$KILN_PARITY_MODEL` | **PASSED** *(skip if parity not set up)* | |

---

## 4. Expected vs Real — JSON ledger

Paste each test's real pytest line (`69 passed, 3 skipped …` etc.) into the
`real` fields and mark the verdict. JSON; trailing comma after last element
is intentional to keep the file paste-ready.

```json
{
  "meta": {
    "command": "KILN_QUANT_TEST_MODEL=… KILN_QUANT_TEST_CALIB=… uv run pytest tests/ -m gpu -v",
    "run_at": "",
    "device": "",
    "torch_version": "",
    "host": ""
  },
  "preflight": [
    {"id": "P1", "expected": "nvidia-smi lists GPU, 0% use", "real": ""},
    {"id": "P2", "expected": "torch version + True + device name", "real": ""},
    {"id": "P3", "expected": "quant=OK grammar=OK", "real": ""},
    {"id": "P4", "expected": "model dir listing + FIXTURES-OK", "real": ""}
  ],
  "tests": [
    {
      "nodeid": "tests/test_kernels_gpu.py::test_captured_graph_matches_eager",
      "command": "C2",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_kernels_gpu.py::test_run_captured_requires_capture",
      "command": "C2",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_grammar_gpu.py::test_cuda_decoded_constraint_yields_valid_json",
      "command": "C3",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_grammar_gpu.py::test_cuda_streaming_grammar_terminates_and_is_valid_json",
      "command": "C3",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_quantize_gpu.py::test_quantize_preserves_parity",
      "command": "C4",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_moe_gpu.py::test_moe_experts_land_on_cuda_device",
      "command": "C5",
      "expected": "PASSED (SKIP ok if fixture lacks MoE experts)",
      "real": ""
    },
    {
      "nodeid": "tests/test_trainer_gpu.py::test_wrapper_symbols_resolve",
      "command": "C6",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_trainer_gpu.py::test_sft_qlora_trains_one_step",
      "command": "C6",
      "expected": "PASSED",
      "real": ""
    },
    {
      "nodeid": "tests/test_parity_oracle.py::test_live_cross_backend_parity",
      "command": "C7-opt",
      "expected": "PASSED (SKIP ok if parity fixture not configured)",
      "real": ""
    }
  ],
  "verdict": {
    "suite_summary_expected": "9 passed (2 legitimate skips allowed)",
    "suite_summary_real": "",
    "gpu_suite_green": ""
  },
  "notes": ""
}
```

---

## 5. Expected-to-real comparison checklist

- **C1 collect count** (①) must equal the **9 test ids above** (8 `gpu` + 1 `parity`*).
  *Parity only appears if `KILN_PARITY_FIXTURE` is set.
- Each **PASSED** matches at least one `PASSED` line / `pytest … in N.NNs` in
  C1's tail.
- **SKIP reasons** are whitelisted: `KILN_QUANT_TEST_MODEL not set`,
  `CUDA unavailable`, `xgrammar not installed`, `torch not installed`,
  `model has no expert tensors`, `quantizer libs unavailable`,
  `KILN_PARITY_FIXTURE not set`. Any other skip = investigation.
- **FAILED** lines are never acceptable — expected suite is green end-to-end.
- Rule of thumb on tracable regressions: a parity mismatch under greedy decode
  (`test_quantize_preserves_parity`) or a `train_loss`-less adapter dir
  (`test_sft_qlora_trains_one_step`) = real bug, file it before the GPU job is
  called green.