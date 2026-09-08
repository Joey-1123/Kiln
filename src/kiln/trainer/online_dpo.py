"""Online-DPO trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_online_dpo`` signature, the capability gate
and the ``OnlineDPOTrainResult`` shape unchanged. Fish generates completions
on the fly with the rolling policy, which doubles as its own reward model.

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
class OnlineDPOTrainResult:
    """Outcome of an online-DPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_online_dpo(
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
    lr: float = 5e-7,
    seed: int = 1234,
    quantization: str = "4bit",
    beta: float = 0.1,
    layer_streaming: bool = False,
) -> OnlineDPOTrainResult:
    """Run online-DPO training with QLoRA NF4.

    Parameters mirror :func:`kiln.trainer.dpo.train_dpo`; dataset rows need
    ``prompt`` (+ optional ``chosen``/``rejected`` seed pairs).
    """
    caps = probe_all()
    requirecapabilities(
        online_dpo_trainer=caps["online_dpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode="online_dpo",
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
            task_overrides={"beta": beta},
        )
        return OnlineDPOTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("online-DPO training failed")
        return OnlineDPOTrainResult(success=False, error=str(exc))
