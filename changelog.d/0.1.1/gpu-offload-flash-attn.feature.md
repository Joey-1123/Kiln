llama.cpp GGUF serving can now offload layers to a GPU and enable flash
attention. New load knobs `n_gpu_layers`, `n_ubatch` and `flash_attn` flow from
`POST /v1/load`, `kiln serve` and `kiln benchmark` through the engine to the
backend (configurable under `serve:`). CPU-only behaviour is unchanged by
default. Verified on an RX 7900 GRE with a 26B MoE GGUF: flash attention raised
512-token prefill from 131 to 3563 tok/s, and full GPU offload raised decode
from 5 to 15 tok/s (up to 30 tok/s at 2k context with ubatch 640).
