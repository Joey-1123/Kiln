"""Kiln configuration — Pydantic v2 single source of truth.

Layout rule (locked): recipe fields and eval/gate policy fields are separated
at the TOP LEVEL of the document:

    recipe:
      model: ...
      data: ...
      training: ...
      serve: ...
      output: ...
    eval:
      ship: ...

so semantic config fingerprints (config_sha) can hash the recipe only,
excluding policy that does not affect model weights.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

# Bounds are imported from the runtime modules that enforce them where they
# exist; pure-schema bounds are declared here once and referenced by tests.


class ModelConfig(BaseModel):
    """Which base model this config targets."""

    base: str = Field(..., min_length=1, description="HF repo id or local path of the base model")
    arch: str | None = Field(None, description="Architecture override; auto-detected when omitted")


class DataConfig(BaseModel):
    """Training data location and format."""

    train: Path
    format: str = Field("auto", description="auto|alpaca|chatml|sharegpt|plain")
    val_split: float = Field(0.1, ge=0.0, lt=1.0)

    @field_validator("format")
    @classmethod
    def _known_format(cls, v: str) -> str:
        allowed = {"auto", "alpaca", "chatml", "sharegpt", "plain"}
        if v not in allowed:
            raise ValueError(f"data.format must be one of {sorted(allowed)}, got {v!r}")
        return v


class LoraConfig(BaseModel):
    """LoRA adapter hyperparameters (rank, alpha, dropout).

    Rank bounds are the superset of what the fish trainer schema allows:
    ``r: 0`` is fish's first-class full-fine-tuning switch (#340) and ranks
    above 256 are legal there, so the Kiln recipe schema must never reject a
    rank the trainer accepts. Drift-proof contract: valid fish config ⇒ valid
    recipe here.
    """
    r: int = Field(16, ge=0)
    alpha: int = Field(16, ge=1, le=512)
    dropout: float = Field(0.05, ge=0.0, lt=1.0)

    # Cross-field legality gate: alpha conventionally >= r.
    # Pydantic v2 model_validator would be used with more fields; kept simple here.


class TrainingConfig(BaseModel):
    """Training hyperparameters (batch, epochs, lr, seed, quant)."""
    epochs: int = Field(3, ge=1, le=100)
    lr: float = Field(2e-5, gt=0.0, le=1.0)
    batch_size: int | str = Field(4, description="int or 'auto'")
    lora: LoraConfig = Field(default_factory=LoraConfig)
    quantization: str = Field("4bit", description="none|8bit|4bit|gptq|awq")
    seed: int = Field(1234)
    layer_streaming: bool = Field(
        False,
        description="Stream model layers one at a time (load/unload per layer) to "
        "bound peak VRAM during training. Opt-in; correctness-preserving.",
    )

    @field_validator("batch_size")
    @classmethod
    def _batch_size_shape(cls, v: int | str) -> int | str:
        if isinstance(v, str) and v != "auto":
            raise ValueError('training.batch_size must be an integer or "auto"')
        if isinstance(v, int) and v < 1:
            raise ValueError("training.batch_size must be >= 1")
        return v

    @field_validator("quantization")
    @classmethod
    def _known_quant(cls, v: str) -> str:
        from kiln.quant import VALID_NAMES

        if v not in VALID_NAMES:
            raise ValueError(
                f"training.quantization must be one of {sorted(VALID_NAMES)}, got {v!r}"
            )
        return v


class ServeConfig(BaseModel):
    """Serving host/port configuration and CPU backend memory knobs."""
    host: str = Field("127.0.0.1", description="localhost bind by default (security default)")
    port: int = Field(8000, ge=1, le=65535)
    context_length: int = Field(4096, ge=256)
    n_threads: int | None = Field(
        None,
        description="llama.cpp CPU threads (default: physical core count).",
    )
    n_batch: int | None = Field(
        None,
        description="llama.cpp prefill batch size (default: library default 512). "
        "Lower values (128/256) cut the prefill scratch spike on low-RAM boxes.",
    )
    n_ubatch: int | None = Field(
        None,
        description="llama.cpp physical micro-batch size. 640 was measured "
        "faster than the 512 default on an RX 7900 GRE with Inkling-2-Mini.",
    )
    n_gpu_layers: int | None = Field(
        None,
        description="llama.cpp layers to offload to GPU (Vulkan/HIP wheel required). "
        "99 offloads all layers; 0 is CPU-only.",
    )
    flash_attn: bool | None = Field(
        None,
        description="Enable llama.cpp flash attention (large prefill speedup).",
    )
    use_mmap: bool = Field(
        True,
        description="Memory-map the GGUF so the OS demand-pages weights (default). "
        "Keeps a model larger than RAM running via page eviction.",
    )
    use_mlock: bool = Field(
        False,
        description="Pin all weights in RAM (opposite of low-RAM mode: never "
        "false on a small box).",
    )
    kv_cache_quant: str = Field(
        "f16",
        description="KV cache dtype: 'f16' or 'q8_0' (halves KV RAM; "
        "llama.cpp type_k/type_v).",
    )
    low_ram: bool = Field(
        False,
        description="Low-RAM serving profile: mmap on, mlock off, n_batch "
        "128, q8_0 KV cache, and context_length clamped to the RAM fit.",
    )
    token: str | None = Field(
        None,
        description=(
            "API token required via X-API-Token on every request except "
            "/health, /docs, /openapi.json. Mandatory when binding a "
            "non-loopback address."
        ),
    )


class OutputConfig(BaseModel):
    """Output directory for training artifacts."""
    dir: Path = Field(Path("./output"))


class RecipeConfig(BaseModel):
    """Everything that affects what weights come out / how they are served."""

    model_config = ConfigDict(extra="forbid")

    model: ModelConfig
    data: DataConfig | None = None
    training: TrainingConfig = Field(default_factory=TrainingConfig)
    serve: ServeConfig = Field(default_factory=ServeConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)


class ShipGatePolicy(BaseModel):
    """Eval-gate policy. Deliberately separate from recipe: loosening a
    threshold must never invalidate evidence about unchanged weights."""

    metric_threshold: float = Field(0.0, description="min task-metric win vs base")


class EvalPolicyConfig(BaseModel):
    """Eval/gate policy block (top-level `eval:`). Excluded from config_sha."""

    model_config = ConfigDict(extra="forbid")

    ship: ShipGatePolicy = Field(default_factory=ShipGatePolicy)


class PlanPolicyConfig(BaseModel):
    """Training-fit feasibility policy (top-level `plan:`). Excluded from
    config_sha, like ``eval:`` — tuning verdict thresholds never touches
    model weights, so it must not invalidate prior evidence.

    Thresholds are fractions of available VRAM used to classify whether a
    QLoRA training run is recommended.  The defaults are conservative: the
    estimator already folds in a 10% safety margin, so ``Recommended``
    (≤ 90% of capacity) means genuine headroom, not
    ``estimated == physical_capacity``.  Keep these configurable so future
    empirical measurements can tune policy without rewriting the estimator.
    """

    model_config = ConfigDict(extra="forbid")

    recommended_fraction: float = Field(
        0.90,
        gt=0.0,
        le=1.0,
        description="estimated/available ratio at or below which the run is "
        "Recommended (genuine headroom, given the estimator's own margin)",
    )
    possible_fraction: float = Field(
        1.0,
        gt=0.0,
        description="ratio above which the run is Likely OOM; between "
        "recommended_fraction and possible_fraction it is Possible with "
        "constrained settings (reduced batch/seq and/or layer streaming)",
    )
    minimum_vram_bytes: int = Field(
        0,
        ge=0,
        description="hardware floor below which no GPU is Unsupported "
        "regardless of the ratio",
    )


class KilnConfig(BaseModel):
    """Root config schema. Single source of truth for every kiln.yaml field."""

    model_config = ConfigDict(extra="forbid")

    recipe: RecipeConfig
    eval: EvalPolicyConfig = Field(default_factory=EvalPolicyConfig)
    plan: PlanPolicyConfig = Field(default_factory=PlanPolicyConfig)


def load_config(path: str | Path) -> KilnConfig:
    """Load and validate a kiln.yaml file."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"config file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"config root must be a YAML mapping, got {type(raw).__name__}")
    return KilnConfig.model_validate(raw)


def config_to_yaml(config: KilnConfig) -> str:
    """Serialize a config back to canonical YAML (round-trip guarantee)."""
    return yaml.safe_dump(
        config.model_dump(mode="json"),
        sort_keys=False,
        allow_unicode=True,
    )
