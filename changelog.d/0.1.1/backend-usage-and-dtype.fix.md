The `cuda`, `roc`, and `cpu_stream` backends now report completion-token usage,
so `kiln benchmark` no longer exits 1 with "benchmark requires
usage.completion_tokens" after a successful generation. All three backends
already hold a tokenizer; the engine's existing `generate_with_usage` hook is
now implemented by each of them.

CUDA streaming no longer crashes on its first decode step. An empty generated
token list became a float32 tensor and promoted the tokenizer's int64 IDs,
which `F.embedding` rejected; the tensor now inherits `input_ids.dtype` in both
`generate_stream` and `generate_parity`. The GPU backends also refuse to load
when torch has no visible GPU instead of silently running a GPU-labelled model
on CPU.

`--backend roc` is accepted by `kiln serve` (the engine already registered it),
and `torch` is now a real alias of the cuda backend instead of a name that only
appeared in help text. Help output and tests were updated to list all five
backend names.
