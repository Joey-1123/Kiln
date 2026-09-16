CPU backend mmap/mlock knobs: `LoadModelRequest` now carries `n_threads`,
`n_batch`, `use_mmap`, `use_mlock` and `kv_cache_quant`; the gateway `/v1/load`
endpoint forwards them into the engine, and the llama.cpp backend applies them
to the `Llama(...)` constructor. `n_threads` defaults to the physical core count
via `psutil.cpu_count(logical=False)` so a 6-core box no longer spawns 12
llama.cpp workers. The serve config's `n_threads` / `n_batch` / `use_mmap` /
`use_mlock` / `kv_cache_quant` fields are plumbed through `create_gateway`'s
`load_defaults` merge so server-wide settings apply without per-request JSON.