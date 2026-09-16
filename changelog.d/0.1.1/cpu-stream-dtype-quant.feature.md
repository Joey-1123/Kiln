cpu-stream: the layer-streaming backend now exposes weight-precision and
quantization knobs that control the read path directly. `LoadModelRequest`
gains `dtype` (bfloat16 default, halving the fp32 footprint on low-RAM hosts;
float32 restores exact parity) and `quant` (none | nf4), both forwardable via
`/v1/load` and the CPU engine dispatch. The NF4 path is wired end to end: the
shared code tables that `rebuild_quant_state` needs are now lifted out of the
shard extras (previously `install_streaming` was called with `codes=None`, so
an nf4 load correctly sharded but then failed at forward time), and the peek
shard cache is keyed on dtype/quant so stale float32 shards are re-sharded
instead of being streamed into the wrong pool. Streaming knobs `tier`,
`prefetch_depth` and `buffers` were previously hardcoded in dispatch; they are
now explicit `LoadModelRequest` fields with sane low_ram defaults. Verified on
a real tiny Llama checkpoint: bf16 loads ~115 MiB lighter than float32, and
bf16 / float32 / nf4 all generate through both `generate` and `generate_stream`.