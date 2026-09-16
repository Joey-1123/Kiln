"""CPU serving RAM-fit estimate — torch-free, pure math (plan A).

Estimates how much RAM a CPU-served model needs across two tiers:

* **llama.cpp (mmap)** — weights can become resident under page-cache
  pressure, so the conservative (worst-case) weight term is the full
  quantized footprint. mmap lets the OS evict under pressure, which is
  exactly how a model larger than RAM keeps running (slowly); the verdict
  still assumes residency because that is the honest failure mode.
* **cpu_stream (layer streaming)** — only ONE decoder layer plus extras
  (embeddings / final norm / lm_head) is resident at a time, priced against
  a 500 MiB page-cache reserve so the OS stops evicting the active layer.

KV cache is priced explicitly (``2 * layers * n_ctx * n_kv_heads * head_dim *
bytes``), and halved by ``type_k/type_v="q8_0"``. ``max_safe_ctx`` returns
the largest context that fits the RAM left after the fixed terms, so a tight
box clamps ``n_ctx`` instead of blowing OOM mid-conversation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

GI_B = 1024**3

# Fixed compute/scratch floor beyond weights and KV (mirrors budget.py's
# workspace accounting for the serving side).
RUNTIME_FLOOR_BYTES = 1 * GI_B

# Reserved for the active streamed layer in the cpu_stream tier. Without the
# reserve, a growing KV cache evicts the layer's pages and every forward hit
# re-reads disk (the page-cache death spiral).
STREAM_PAGE_RESERVE_BYTES = 500 * 1024**2

# GGUF bytes per parameter by quantization (approx, llama.cpp block layout).
# The exported ladder is Q4_K_M/Q5_K_M/Q8_0/F16; Q3_K_M/Q6_K are listed for
# the low-RAM guidance text.
QUANT_BYTES_PER_PARAM: dict[str, float] = {
    "Q8_0": 1.060,
    "Q6_K": 0.845,
    "Q5_K_M": 0.790,
    "Q4_K_M": 0.582,
    "Q3_K_M": 0.400,
    "F16": 2.000,
}
DEFAULT_BYTES_PER_PARAM = 0.700  # conservative middle quant, Q4_K_M-ish

_KV_BYTES_PER_ELEM: dict[str, float] = {
    "f16": 2.0,
    "bf16": 2.0,
    "q8_0": 1.0,
}


class _FitPolicy(Protocol):
    """Shape of the configurable plan: thresholds (PlanPolicyConfig)."""

    recommended_fraction: float
    possible_fraction: float
    minimum_vram_bytes: int


def quant_bytes_per_param(quant: str) -> float:
    """Bytes per parameter for a GGUF quant, falling back to a middle value."""
    return QUANT_BYTES_PER_PARAM.get(quant, DEFAULT_BYTES_PER_PARAM)


def estimate_kv_bytes(
    *,
    n_ctx: int,
    layers: int,
    n_kv_heads: int,
    head_dim: int,
    kv_dtype: str = "f16",
) -> int:
    """Bytes for the KV cache at a context length (K+V tensors).

    ``kv_dtype`` is ``"f16"`` (2 B/elem) or ``"q8_0"`` (1 B/elem) — the
    ``type_k/type_v`` llama.cpp knobs.
    """
    bytes_elem = _KV_BYTES_PER_ELEM.get(kv_dtype, 2.0)
    return int(2 * layers * n_ctx * n_kv_heads * head_dim * bytes_elem)


def estimate_vocab_bytes(*, vocab_size: int, hidden_size: int, tied: bool) -> int:
    """Bytes of the embeddings + lm_head footprint.

    When ``tied`` is True the lm_head shares the embedding matrix, so only
    one copy counts; otherwise both are priced (fp16, the resident dtype).
    """
    one = vocab_size * hidden_size * 2
    return one if tied else 2 * one


@dataclass(frozen=True)
class CPUFit:
    """Component RAM estimate for CPU serving on one tier."""

    weights_bytes: int
    kv_bytes: int
    runtime_bytes: int
    page_reserve_bytes: int
    streamed: bool
    max_safe_ctx: int | None

    @property
    def total_bytes(self) -> int:
        return (
            self.weights_bytes
            + self.kv_bytes
            + self.runtime_bytes
            + (self.page_reserve_bytes if self.streamed else 0)
        )

    def to_dict(self) -> dict[str, float | int | None]:
        return {
            "weights_bytes": self.weights_bytes,
            "kv_bytes": self.kv_bytes,
            "runtime_bytes": self.runtime_bytes,
            "page_reserve_bytes": self.page_reserve_bytes,
            "streamed": self.streamed,
            "total_bytes": self.total_bytes,
            "max_safe_ctx": self.max_safe_ctx,
        }


def estimate_cpu_serve_bytes(
    *,
    param_count: int,
    quant: str = "Q4_K_M",
    n_ctx: int = 4096,
    layers: int = 32,
    n_kv_heads: int = 8,
    head_dim: int = 128,
    kv_dtype: str = "f16",
    streamed: bool = False,
    extras_bytes: int = 0,
    available_ram_bytes: int,
    runtime_floor_bytes: int = RUNTIME_FLOOR_BYTES,
    page_reserve_bytes: int = STREAM_PAGE_RESERVE_BYTES,
) -> CPUFit:
    """Estimate component RAM for one serving tier.

    Non-streamed (llama.cpp): weights are priced at full GGUF residency —
    conservative, since page-cache pressure can pin them. Streamed
    (``streamed=True``): only one decoder layer + extras resident, with a
    page-cache reserve so the active layer's pages survive.

    ``available_ram_bytes`` is the machine's physical RAM; it drives
    ``max_safe_ctx`` (the largest context that fits after the fixed terms)
    so a tight box can clamp ``n_ctx`` instead of blowing OOM later.
    """
    total_weight_bytes = int(param_count * quant_bytes_per_param(quant))

    if not streamed:
        weights_bytes = total_weight_bytes
    else:
        decoder_bytes = max(total_weight_bytes - extras_bytes, 0)
        layer_bytes = decoder_bytes // max(layers, 1)
        weights_bytes = layer_bytes + extras_bytes

    kv = estimate_kv_bytes(
        n_ctx=n_ctx,
        layers=layers,
        n_kv_heads=n_kv_heads,
        head_dim=head_dim,
        kv_dtype=kv_dtype,
    )
    reserve = page_reserve_bytes if streamed else 0
    fixed = weights_bytes + runtime_floor_bytes + reserve
    max_ctx = max_safe_ctx(
        fixed_bytes=fixed,
        ram_bytes=available_ram_bytes,
        layers=layers,
        n_kv_heads=n_kv_heads,
        head_dim=head_dim,
        kv_dtype=kv_dtype,
    )
    return CPUFit(
        weights_bytes=weights_bytes,
        kv_bytes=kv,
        runtime_bytes=runtime_floor_bytes,
        page_reserve_bytes=reserve,
        streamed=streamed,
        max_safe_ctx=max_ctx,
    )


def max_safe_ctx(
    *,
    fixed_bytes: int,
    ram_bytes: int,
    layers: int,
    n_kv_heads: int,
    head_dim: int,
    kv_dtype: str = "f16",
) -> int | None:
    """Largest ``n_ctx`` whose KV cache fits ``ram_bytes - fixed_bytes``.

    Returns None when the fixed terms alone exceed RAM (nothing fits);
    otherwise a step size of one context token is assumed. Monotonic — the
    loop answers the clamp ``n_ctx = min(requested, max_safe_ctx)``.
    """
    budget = ram_bytes - fixed_bytes
    if budget <= 0:
        return None
    bytes_elem = _KV_BYTES_PER_ELEM.get(kv_dtype, 2.0)
    per_ctx = int(2 * layers * n_kv_heads * head_dim * bytes_elem)
    if per_ctx <= 0:
        return None
    return budget // per_ctx


def classify_cpu_serve(
    *,
    fit: CPUFit,
    available_bytes: int,
    policy: _FitPolicy,
) -> str:
    """Feasibility verdict for CPU serving, reusing the training taxonomy."""
    from kiln.plan import classify_fit

    verdict = classify_fit(
        estimated_bytes=fit.total_bytes,
        available_bytes=available_bytes,
        policy=policy,
    )
    return verdict.value
