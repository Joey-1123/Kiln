"""Distill trainer shim (fish-backed).

Kept as a thin shim so the CLI's uniform ``train_*`` call and the fish
wrapper stay decoupled; the run delegates to ``kiln.trainer._fish``.

Landmine checklist:
  1. Capability probes via _compat, never version tables
"""

from __future__ import annotations

import logging

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._fish import FishTrainResult, result_metrics, run_fish_trainer

log = logging.getLogger(__name__)


def train_distill(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, object],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 2,
    epochs: int = 1,
    lr: float = 5e-7,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
    teacher_model: str | None = None,
    distill_temperature: float | None = None,
    distill_divergence: str | None = None,
) -> FishTrainResult:
    """Run knowledge distillation (required teacher passed as an override)."""
    caps = probe_all()
    requirecapabilities(peft_lora=caps["peft_lora"])
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])
    if not teacher_model:
        log.warning(
            "distill requires a teacher_model kwarg; the fish config "
            "validator will raise a clear error if none is provided"
        )

    try:
        result = run_fish_trainer(
            mode="distill",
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
            task_overrides={
                "teacher_model": teacher_model,
                "distill_temperature": distill_temperature,
                "distill_divergence": distill_divergence,
            },
        )
        return FishTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("distillation failed")
        return FishTrainResult(success=False, error=str(exc))
