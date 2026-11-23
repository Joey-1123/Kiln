Make the per-request generation deadline configurable via KILN_GENERATION_TIMEOUT
(default 60s, unchanged). The hardcoded 60s limit made slow CPU/GGUF runs on
low-RAM boxes fail with HTTP 504 before producing any result; benchmarks on a
4 GiB no-GPU host can now raise it to measure honest tokens/s.
