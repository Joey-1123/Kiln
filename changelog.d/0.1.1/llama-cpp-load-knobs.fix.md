llama.cpp CPU backend now loads GGUF models with the current
`llama-cpp-python` (≥0.3.35) API: `n_batch` defaults to 256 instead of being
passed as `None` (which crashes the constructor), and the `type_k`/`type_v`
KV-cache quantization strings map to their `GGML_TYPE_F16`/`GGML_TYPE_Q8_0`
enum constants instead of being passed as raw strings. Verified with real
serving benchmarks on a 4 GB CPU-only box across six Q4_K_M 1.5–1.7B GGUFs
(≈4.2–6.7 tok/s, TTFT ~3–11 s depending on variant).