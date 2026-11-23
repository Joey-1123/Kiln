"""Bridge from the Kiln trainer shims to the fish trainer wrappers.

Each ``train_<mode>`` keeps its public signature, its capability gate and its
``*TrainResult`` dataclass, but the actual run now delegates here: we build a
:class:`FishConfig` from the Kiln recipe knobs, load the dataset with the fish
loader, then drive ``<Wrapper>.setup(dataset).train()``.

The wrapper contract (identical across every fish trainer module) is::

    wrapper = Wrapper(config, device="cuda", report_to="none", ...)
    dataset = load_dataset(config.data)          # {"train": [...], "val": [...]}
    wrapper.setup(dataset)
    result = wrapper.train(display=None, tracker=None, run_id="")
    # result == {"initial_loss", "final_loss", "duration", "duration_secs",
    #            "output_dir", "total_steps"}

The adapter dir is always ``<output_dir>/adapter`` so existing callers (and
the GPU test which asserts ``out/adapter`` exists) keep working unchanged.
"""

from __future__ import annotations

import importlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln.fish.config.schema import DataConfig, FishConfig, LoraConfig, TrainingConfig
from kiln.fish.data.loader import load_dataset

log = logging.getLogger(__name__)

# Kiln trainer mode -> (fish trainer submodule, wrapper class, fish task literal)
_WRAPPERS: dict[str, tuple[str, str, str]] = {
    "sft": ("sft", "SFTTrainerWrapper", "sft"),
    "dpo": ("dpo", "DPOTrainerWrapper", "dpo"),
    "kto": ("kto", "KTOTrainerWrapper", "kto"),
    "simpo": ("simpo", "SimPOTrainerWrapper", "simpo"),
    "orpo": ("orpo", "ORPOTrainerWrapper", "orpo"),
    "grpo": ("grpo", "GRPOTrainerWrapper", "grpo"),
    "reward": ("reward_model", "RewardModelTrainerWrapper", "reward_model"),
    "online_dpo": ("online_dpo", "OnlineDPOTrainerWrapper", "online_dpo"),
    "ipo": ("ipo", "IPOTrainerWrapper", "ipo"),
    "bco": ("bco", "BCOTrainerWrapper", "bco"),
    "preference": ("preference", "PreferenceTrainerWrapper", "preference"),
    "ppo": ("ppo", "PPOTrainerWrapper", "ppo"),
    "pretrain": ("pretrain", "PretrainTrainerWrapper", "pretrain"),
    "distill": ("distill", "DistillTrainerWrapper", "distill"),
    "embedding": ("embedding", "EmbeddingTrainerWrapper", "embedding"),
    "prm": ("prm", "PRMTrainerWrapper", "prm"),
    "classifier": ("classifier", "ClassifierTrainerWrapper", "classifier"),
    "reranker": ("classifier", "ClassifierTrainerWrapper", "reranker"),
    "cross_encoder": ("classifier", "ClassifierTrainerWrapper", "cross_encoder"),
    "unlearn": ("unlearn", "UnlearnTrainerWrapper", "unlearn"),
    "mole_routing": ("mole_routing", "MoleRoutingTrainerWrapper", "moe_lora_routing"),
}

# Kiln recipe data.format -> fish data.format (the one mapping that differs)
_FORMAT_MAP = {"plain": "plaintext"}

# Legacy shim-kwarg name -> fish training field, per mode. The new-mode shims
# use fish field names directly, so they need no entry.
_MODE_OVERRIDES: dict[str, dict[str, str]] = {
    "dpo": {"beta": "dpo_beta"},
    "kto": {"beta": "kto_beta"},
    "orpo": {"beta": "orpo_beta"},
    "grpo": {"beta": "grpo_beta", "num_generations": "num_generations"},
    "online_dpo": {"beta": "dpo_beta"},
    "simpo": {"gamma": "simpo_gamma", "alpha": "cpo_alpha"},
    "ipo": {"tau": "ipo_tau"},
    "bco": {"beta": "bco_beta"},
}


@dataclass
class FishTrainResult:
    """Shared outcome type for the fish-backed trainer shims.

    The eight original modes keep their own ``*TrainResult`` dataclasses
    (public API); every newer mode is homogeneous and reuses this one.
    """

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def _mapped_overrides(
    mode: str, source: dict[str, Any], allowed: set[str] | None = None
) -> dict[str, Any]:
    """Translate legacy shim kwargs onto fish training field names.

    Unknown or stale kwargs (kept for signature back-compat) are dropped with
    a debug log rather than silently fed to Pydantic. ``allowed`` bounds the
    result to real ``TrainingConfig`` fields.
    """
    renames = _MODE_OVERRIDES.get(mode, {})
    out: dict[str, Any] = {}
    for key, value in source.items():
        if value is None:
            continue
        target = renames.get(key, key)
        if allowed is not None and target not in allowed:
            log.debug("mode=%s: dropping trainer kwarg %r (no fish training field)", mode, key)
            continue
        out[target] = value
    return out


def build_fish_config(
    *,
    mode: str,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, Any],
    lora_rank: int,
    lora_alpha: int,
    lora_dropout: float,
    max_seq_len: int,
    batch_size: int | str,
    epochs: int,
    lr: float,
    seed: int,
    quantization: str,
    layer_streaming: bool,
    task_overrides: dict[str, Any] | None = None,
) -> FishConfig:
    """Build the fish config from the shared Kiln trainer kwargs."""
    _, _, task = _WRAPPERS[mode]

    recipe = config.get("recipe", {}) if isinstance(config, dict) else {}
    recipe_data = recipe.get("data", {}) if isinstance(recipe.get("data"), dict) else {}
    fmt = _FORMAT_MAP.get(
        str(recipe_data.get("format", "auto")), str(recipe_data.get("format", "auto"))
    )
    val_split = float(recipe_data.get("val_split", 0.0))

    fish_training_fields = set(TrainingConfig.model_fields)
    overrides = _mapped_overrides(mode, task_overrides or {}, fish_training_fields)

    # The explicit CLI knobs are authoritative for the fields they cover; fish
    # raises its own clear error for anything it deems incompatible.
    overrides.update(
        {
            "epochs": epochs,
            "lr": lr,
            "batch_size": batch_size,
            "seed": seed,
            "quantization": quantization,
            "stream_layers": layer_streaming,
            "lora": LoraConfig(r=lora_rank, alpha=lora_alpha, dropout=lora_dropout),
        }
    )
    # Low-end research override: fish guards the disk tier behind an NVMe policy
    # check, but lets operators override it explicitly. Kiln's recipe schema does
    # not carry these fish-only knobs, so forward them from the environment.
    # fish validates both values and prints a loud notice when disk kind is
    # overridden — the caller must report the *measured* performance honestly.
    if stream_source := os.environ.get("KILN_STREAM_SOURCE"):
        overrides["stream_source"] = stream_source
    if stream_disk_kind := os.environ.get("KILN_STREAM_DISK_KIND"):
        overrides["stream_disk_kind"] = stream_disk_kind

    data_kwargs: dict[str, Any] = {
        "train": dataset_path,
        "format": fmt,
        "val_split": val_split,
        "max_length": max_seq_len,
    }
    if mode == "unlearn":
        # fish's unlearn loader reads data.forget_set (the required field);
        # the shim's dataset_path IS the forget set.
        data_kwargs["forget_set"] = dataset_path
    data = DataConfig(**data_kwargs)
    training = TrainingConfig(**overrides)

    return FishConfig(
        base=model_path,
        task=task,
        data=data,
        training=training,
        output=str(Path(output_dir) / "adapter"),
    )


def run_fish_trainer(
    *,
    mode: str,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, Any],
    lora_rank: int,
    lora_alpha: int,
    lora_dropout: float,
    max_seq_len: int,
    batch_size: int | str,
    epochs: int,
    lr: float,
    seed: int,
    quantization: str,
    layer_streaming: bool,
    task_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one fish training mode end to end; return the wrapper result dict."""
    from kiln.utils.platform import torch_gpu_available

    fish_cfg = build_fish_config(
        mode=mode,
        model_path=model_path,
        dataset_path=dataset_path,
        output_dir=output_dir,
        config=config,
        lora_rank=lora_rank,
        lora_alpha=lora_alpha,
        lora_dropout=lora_dropout,
        max_seq_len=max_seq_len,
        batch_size=batch_size,
        epochs=epochs,
        lr=lr,
        seed=seed,
        quantization=quantization,
        layer_streaming=layer_streaming,
        task_overrides=task_overrides,
    )

    dataset = load_dataset(fish_cfg.data)

    submodule, wrapper_name, _ = _WRAPPERS[mode]
    wrapper_cls = getattr(importlib.import_module(f"kiln.fish.trainer.{submodule}"), wrapper_name)
    device = "cuda" if torch_gpu_available() else "cpu"
    wrapper = wrapper_cls(fish_cfg, device=device, report_to="none", trust_remote_code=False)
    wrapper.setup(dataset)
    return wrapper.train(display=None, tracker=None, run_id="")


def result_metrics(result: dict[str, Any]) -> dict[str, Any]:
    """Map a fish wrapper result dict onto the Kiln ``train_loss`` metric shape.

    The original thin shims reported ``metrics={"train_loss": ...}``; fish
    reports ``initial_loss``/``final_loss``/``total_steps``. ``train_loss`` is
    kept as the final loss so existing consumers (GPU tests, recipes.md)
    don't change, with the richer keys alongside.
    """
    metrics: dict[str, Any] = {"train_loss": result.get("final_loss", 0)}
    if result.get("initial_loss") is not None:
        metrics["initial_loss"] = result["initial_loss"]
    if result.get("total_steps") is not None:
        metrics["total_steps"] = result["total_steps"]
    if result.get("duration_secs") is not None:
        metrics["duration_secs"] = result["duration_secs"]
    return metrics
