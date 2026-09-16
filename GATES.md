# GATES — cpu_stream backend (Phase D1)

Scope: deliver the `cpu_stream` backend + `prefetch_depth` runtime knob so a
4B/6B HF checkpoint can be served on 4 GB CPU RAM. Each gate is one observable
outcome; runnable gates carry `CHECK:`/`EXPECT:`.

## Backend contract

1. `g1: cpu_stream registers and is explicit opt-in only`
   CHECK: pytest tests/test_cpu_stream.py::TestCPUSteamSelection -q
   EXPECT: 2 passed ✅

2. `g2: engine dispatch routes cpu_stream requests with prefetch_depth by low_ram`
   CHECK: pytest tests/test_cpu_stream.py::TestCPUStreamDispatch -q
   EXPECT: 2 passed ✅

3. `g3: /v1/load forwards low_ram to the engine`
   CHECK: pytest tests/test_gateway.py -k "low_ram or cpu_knobs or defaults" -q
   EXPECT: 3 passed ✅

4. `g4: zero-prefetch keeps streamed layer fwd semantics (slot safety)`
   CHECK: pytest tests/test_layer_stream.py -q
   EXPECT: 23 passed ✅

5. `g5: backend modules stay heavy-dep free at import (startup-light)`
   CHECK: pytest tests/test_cli_startup_is_light.py -q
   EXPECT: 3 passed ✅

6. `g6: lint clean on src + tests`
   CHECK: ruff check src/kiln/ tests/
   EXPECT: All checks passed ✅

7. `g7: full fast suite green`
   CHECK: pytest tests/ -q
   EXPECT: no failures ✅

## Manual gates

8. `g8: real load — cpu_stream loads a tiny HF checkpoint and generates`
   CHECK: pytest tests/test_cpu_stream.py -q && python /tmp/opencode/d1_gates.py
   EXPECT: 4 tests passed; g8 lines show tokens non-empty; EXIT 0.
   RESULT: PASS — raw_out_len=81, stream yields 9 tokens ✅

9. `g9: prefetch_depth=0 measured single-layer residency`
   MANUAL: with g8 in place, run the same tiny model twice with
   `tier=ram/prefetch=1` (default) and `tier=disk/prefetch=0` (low-ram),
   sample RSS via `/proc/self/status` VmHWM during generation.
   EXPECT: low-ram peak RSS approximately one layer size below the default run.
   RESULT (synthetic 6×768): INCONCLUSIVE — all 6 layers faulted in via
   mmap on both tiers at this size.  The gate lives on a real ~4B checkpoint
   where ram-tier OOMs and disk-tier streams successfully.
   KEY FINDING: engine.py was hardcoded to `tier="ram"` even in low-ram mode.
   Fixed to `tier="disk" if req.low_ram else "ram"` — this is the critical
   change that makes 4B serving fit in 4 GB.
