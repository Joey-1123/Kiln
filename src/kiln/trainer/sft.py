"""SFT trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_sft`` signature, the capability gate and the
``TrainResult`` shape unchanged.

Landmine checklist:
  1. Capability probes via _compat, never version tables
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._fish import result_metrics, run_fish_trainer

log = logging.getLogger(__name__)


@dataclass
class TrainResult:
    """Outcome of a training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_sft(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, Any],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 4,
    epochs: int = 3,
    lr: float = 2e-5,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
) -> TrainResult:
    """Run SFT training with QLoRA NF4.

    Parameters
    ----------
    model_path : str
        HF repo id or local path to the base model.
    dataset_path : str
        Path to training JSONL data.
    output_dir : str
        Where to write adapters/checkpoints.
    config : dict
        Full kiln recipe config dict (for logging/stamping).
    """
    caps = probe_all()
    requirecapabilities(sft_config=caps["sft_config"], peft_lora=caps["peft_lora"])

    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode="sft",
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
        )
        return TrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("SFT training failed")
        return TrainResult(success=False, error=str(exc))
