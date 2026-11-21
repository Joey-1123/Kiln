`kiln serve --model <path>` now loads the model during startup, so the first
chat request works without a separate POST /v1/load. The load reuses the
existing response loop and `load_defaults` (low-RAM knobs and backend flags
carry over). Pass `--no-auto-load` to keep the old behaviour.

`/v1/metrics` no longer reports a fabricated `avg_ttft: 0.0` when nothing was
measured — it reports `null`. Non-streaming chat/completions and messages now
record their completion tokens at response arrival, so TTFT and tokens/s have
a real value for those requests; streaming TTFT semantics are unchanged. The
benchmark now reads TTFT from `/v1/metrics` instead of hardcoding `None`, and
the web dashboard shows `N/A` rather than `0.00 s` when no TTFT has been
recorded.
