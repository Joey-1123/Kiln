"""Unlearn trainer shim (fish-backed).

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


def train_unlearn(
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
    unlearn_method: str = "npo",
) -> FishTrainResult:
    """Run NPO/SimNPO/RMU unlearning with QLoRA.

    # ponytail: forget/retain sets are fish DataConfig fields, not surfaced
    # here; fish's default data shape (forget rows with a prompt/response
    # field) covers NPO. Add explicit forget_set/retain_set kwargs when a
    # real unlearn workload needs them.
    """
    caps = probe_all()
    requirecapabilities(peft_lora=caps["peft_lora"])
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])
    if unlearn_method not in ("npo", "simnpo", "rmu"):
        log.warning(
            "unlearn_method=%r is not one of npo/simnpo/rmu; the fish config "
            "validator will raise a clear error",
            unlearn_method,
        )

    try:
        result = run_fish_trainer(
            mode="unlearn",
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
            task_overrides={"unlearn_method": unlearn_method},
        )
        return FishTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("unlearn failed")
        return FishTrainResult(success=False, error=str(exc))
