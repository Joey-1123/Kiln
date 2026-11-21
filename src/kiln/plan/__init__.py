"""Plan — recommend backend and config based on hardware.

Detects GPU, RAM, and disk; recommends backend (nvidia ``cuda`` / AMD ``roc`` /
cpu), quantization level, VRAM/RAM budget. Optionally writes a kiln.yaml config file.

Also classifies whether a QLoRA training run *fits* on the detected hardware,
mapping an estimated VRAM peak against configurable policy thresholds into a
verdict (Recommended / Possible with constrained settings / Likely OOM /
Unsupported).  The thresholds live in the top-level ``plan:`` config block so
policy can be tuned without touching the estimator or the recipe.
"""

from __future__ import annotations

import enum
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


class Verdict(enum.Enum):
    """Feasibility verdict for a QLoRA training run on detected hardware."""

    RECOMMENDED = "Recommended"
    POSSIBLE_CONSTRAINED = "Possible (constrained settings)"
    LIKELY_OOM = "Likely OOM"
    UNSUPPORTED = "Unsupported"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


@dataclass
class PlanResult:
    """Hardware recommendation result (backend, quant, specs)."""
    backend: str
    quant_recommendation: str
    vram_gb: float | None
    ram_gb: float | None
    disk_free_gb: float | None
    reasoning: str
    suggested_config: dict[str, Any] = field(default_factory=dict)
    training_verdict: Verdict | None = field(default=None)
    serving_verdict: Verdict | None = field(default=None)
    serving_est_gb: float | None = field(default=None)
    serving_max_ctx: int | None = field(default=None)

    def to_dict(self) -> dict:
        """Serialize this plan result to a plain dict."""
        d = asdict(self)
        for key in ("training_verdict", "serving_verdict"):
            if d.get(key) is not None:
                d[key] = d[key].value
        return d


def _get_gpu_info() -> dict | None:
    """Return the first discovered GPU as {family, name, vram_mib, uuid}, or None.

    Supports NVIDIA (nvidia-smi) and AMD (rocm-smi) via the centralized probe.
    """
    from kiln.utils.platform import gpu_devices

    devices = gpu_devices()
    return devices[0] if devices else None


def _get_ram_gb() -> float | None:
    try:
        import psutil
        return psutil.virtual_memory().total / (1024 ** 3)
    except ImportError:
        return None


def _get_disk_free_gb() -> float | None:
    from kiln.utils.platform import disk_free_bytes

    free = disk_free_bytes()
    return free / (1024**3) if free is not None else None


class _FitPolicy(Protocol):
    """Shape of the configurable plan: thresholds (from PlanPolicyConfig)."""

    recommended_fraction: float
    possible_fraction: float
    minimum_vram_bytes: int


def classify_fit(
    *,
    estimated_bytes: int,
    available_bytes: int,
    policy: _FitPolicy,
) -> Verdict:
    """Classify whether a training run fits, from an estimate + policy.

    Uses ``available_bytes`` as the hardware ceiling and the configurable
    policy thresholds as the classification boundaries:

    - ``Unsupported`` when available is below the minimum hardware floor.
    - ``Recommended`` when estimated <= available × recommended_fraction
      (>0.10 headroom given the estimator's own margin).
    - ``Possible (constrained settings)`` when estimated <= available ×
      possible_fraction — viable only with reduced batch/seq or streaming.
    - ``Likely OOM`` otherwise.
    """
    if available_bytes <= 0:
        return Verdict.UNSUPPORTED
    if available_bytes < policy.minimum_vram_bytes:
        return Verdict.UNSUPPORTED

    if estimated_bytes <= available_bytes * policy.recommended_fraction:
        return Verdict.RECOMMENDED
    if estimated_bytes <= available_bytes * policy.possible_fraction:
        return Verdict.POSSIBLE_CONSTRAINED
    return Verdict.LIKELY_OOM


def build_plan() -> PlanResult:
    """Detect hardware and recommend a serving configuration."""
    gpu = _get_gpu_info()
    gpu_name = gpu["name"] if gpu else None
    vram_gb = (gpu["vram_mib"] / 1024) if (gpu and gpu["vram_mib"]) else None
    ram_gb = _get_ram_gb()
    disk_gb = _get_disk_free_gb()
    ram_bytes = int(ram_gb * (1024**3)) if ram_gb else None

    if gpu and gpu["family"] == "amd":
        backend = "roc" if vram_gb and vram_gb >= 4.0 else "cpu"
    else:
        backend = "cuda" if gpu_name and vram_gb and vram_gb >= 4.0 else "cpu"

    serving_verdict: Verdict | None = None
    serving_est_gb: float | None = None
    serving_max_ctx: int | None = None

    if backend in ("cuda", "roc"):
        if vram_gb and vram_gb >= 12.0:
            quant = "Q5_K_M"
            reasoning = (
                f"GPU {gpu_name} with {vram_gb:.1f} GB VRAM — "
                "can run quantized 7-14B models comfortably."
            )
        elif vram_gb and vram_gb >= 8.0:
            quant = "Q4_K_M"
            reasoning = (
                f"GPU {gpu_name} with {vram_gb:.1f} GB VRAM — "
                "Q4_K_M recommended for 7B models."
            )
        else:
            quant = "Q4_K_M"
            reasoning = (
                f"GPU {gpu_name} with {vram_gb:.1f} GB VRAM — "
                "limited; small models only, Q4_K_M required."
            )
    else:
        # CPU tier: ask the RAM-fit estimator before recommending a quant.
        # The blind Q8_0 recommendation was wrong on small-RAM boxes, where a
        # 4B model at Q8_0 (~4.2 GiB) exceeds a 4 GiB machine outright.
        from kiln.config.schema import PlanPolicyConfig
        from kiln.plan.cpu_fit import estimate_cpu_serve_bytes

        policy = PlanPolicyConfig()
        ref_params = 4_000_000_000  # representative 4B reference model
        fit_q4 = estimate_cpu_serve_bytes(
            param_count=ref_params,
            quant="Q4_K_M",
            n_ctx=4096,
            available_ram_bytes=ram_bytes or 0,
            streamed=False,
        )
        fit_q8 = estimate_cpu_serve_bytes(
            param_count=ref_params,
            quant="Q8_0",
            n_ctx=4096,
            available_ram_bytes=ram_bytes or 0,
            streamed=False,
        )
        # Prefer Q8_0 (quality) only when it genuinely fits with headroom.
        if ram_bytes and fit_q8.total_bytes <= ram_bytes * policy.recommended_fraction:
            quant = "Q8_0"
            serving_verdict = Verdict.RECOMMENDED
            serving_est_gb = fit_q8.total_bytes / (1024**3)
        else:
            quant = "Q4_K_M"
            serving_verdict = classify_fit(
                estimated_bytes=fit_q4.total_bytes,
                available_bytes=ram_bytes or 0,
                policy=policy,
            )
            serving_est_gb = fit_q4.total_bytes / (1024**3)
            serving_max_ctx = fit_q4.max_safe_ctx

        parts = ["No GPU detected. CPU serving available via llama.cpp backend."]
        if ram_gb:
            parts.append(f"{ram_gb:.1f} GB RAM.")
        parts.append(f"Quant {quant}.")
        if serving_max_ctx is not None:
            parts.append(
                f"RAM-fit limits context to {serving_max_ctx} tokens "
                "(raise by shrinking context, batch, or model)."
            )
        reasoning = " ".join(parts)

    if gpu and gpu.get("vram_source") == "cim":
        reasoning += " CIM VRAM is a lower bound; verify with a vendor CLI for exact sizing."

    suggested: dict[str, Any] = {
        "serving": {
            "backend": backend,
            "quantization": quant,
        },
    }
    if backend == "cpu" and serving_max_ctx is not None:
        suggested["serving"]["context_length"] = serving_max_ctx
        suggested["serving"]["use_mmap"] = True
        suggested["serving"]["use_mlock"] = False

    # Representative QLoRA training-fit verdict for a ~7B model against the
    # detected VRAM, using default policy thresholds.  Pure torch-free math.
    training_verdict: Verdict | None = None
    if vram_gb:
        from kiln.config.schema import PlanPolicyConfig
        from kiln.utils.budget import estimate_vram_bytes

        estimated = estimate_vram_bytes(
            param_count=7_000_000_000,
            lora_rank=16,
            lora_target_modules=6,
            batch_size=4,
            seq_len=2048,
            hidden_size=4096,
        )
        policy = PlanPolicyConfig()
        training_verdict = classify_fit(
            estimated_bytes=estimated,
            available_bytes=int(vram_gb * 1024**3),
            policy=policy,
        )

    return PlanResult(
        backend=backend,
        quant_recommendation=quant,
        vram_gb=vram_gb,
        ram_gb=ram_gb,
        disk_free_gb=disk_gb,
        reasoning=reasoning,
        suggested_config=suggested,
        training_verdict=training_verdict,
        serving_verdict=serving_verdict,
        serving_est_gb=serving_est_gb,
        serving_max_ctx=serving_max_ctx,
    )


def format_plan(plan: PlanResult) -> str:
    """Render a PlanResult as a human-readable string."""
    lines = [
        f"Backend:     {plan.backend}",
        f"Quant:       {plan.quant_recommendation}",
    ]
    if plan.training_verdict is not None:
        lines.append(f"Train fit:   {plan.training_verdict.value}")
    if plan.serving_verdict is not None:
        lines.append(f"Serve fit:   {plan.serving_verdict.value}")
    if plan.serving_est_gb is not None:
        lines.append(f"Serve est:   {plan.serving_est_gb:.1f} GiB")
    if plan.serving_max_ctx is not None:
        lines.append(f"Max ctx:     {plan.serving_max_ctx}")
    if plan.vram_gb is not None:
        lines.append(f"VRAM:        {plan.vram_gb:.1f} GB")
    else:
        lines.append("VRAM:        N/A")
    if plan.ram_gb is not None:
        lines.append(f"RAM:         {plan.ram_gb:.1f} GB")
    else:
        lines.append("RAM:         N/A")
    if plan.disk_free_gb is not None:
        lines.append(f"Disk free:   {plan.disk_free_gb:.1f} GB")
    lines.append(f"\nReasoning:   {plan.reasoning}")
    return "\n".join(lines)
