Low-RAM CPU serving plan: `kiln plan cpu` now reports a serve-fit verdict per
quantization. `estimate_cpu_serve_bytes()` sums weights, per-token KV cache and
a 1 GiB runtime floor (tier-aware constants; Q8_0/Q6_K/Q5_K_M/Q4_K_M/Q3_K_M/F16),
and `max_safe_ctx()` clamps context to a fixed page-cache reserve (500 MiB). The
plan table shows `Serve fit`, estimated gigs and the max context every
quantization supports before it leaves the RAM budget, so a 4B Q4_K_M on a 4 GB
box is surfaced as a tight fit instead of a silent OOM.