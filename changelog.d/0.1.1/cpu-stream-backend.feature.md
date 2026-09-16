cpu_stream backend: a new explicit-opt-in backend (`--backend cpu_stream`) that
serves HF safetensors checkpoints on CPU via layer-wise streaming. The backend
uses `build_meta_skeleton` + `materialize_extras` + `install_streaming` to keep
1–2 decoder layers resident at a time; `prefetch_depth=0` (via `--low-ram`)
moves the next-layer load to after the current compute, achieving single-layer
residency. `release_system_memory()` is called every 64 decoded tokens to
counter heap arena creep. The backend is registered with `requires_torch=True`
so it never wins auto-selection; it is surfaced by `kiln plan cpu` when the
4B model's serve verdict is `LIKELY_OOM`.