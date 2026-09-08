"""Reward model trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_reward`` signature, the capability gate and
the ``RewardTrainResult`` shape unchanged.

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
class RewardTrainResult:
    """Outcome of a reward-model training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_reward(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, Any],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 2,
    epochs: int = 1,
    lr: float = 1e-5,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
) -> RewardTrainResult:
    """Run reward-model training with QLoRA NF4.

    Parameters
    ----------
    dataset_path : str
        Path to reward-model JSONL data: ``{"prompt": ..., "chosen": ...,
        "rejected": ...}`` rows.
    """
    caps = probe_all()
    requirecapabilities(
        reward_trainer=caps["reward_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode="reward",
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
        return RewardTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("reward-model training failed")
        return RewardTrainResult(success=False, error=str(exc))
