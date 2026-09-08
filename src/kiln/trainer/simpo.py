"""SimPO trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_simpo`` signature, the capability gate and the
``SimPOTrainResult`` shape unchanged.

SimPO is reference-free: the fish wrapper reads ``simpo_gamma`` (margin) and
``cpo_alpha`` (0 for SimPO proper) from its training config. The legacy
``beta`` kwarg is kept for signature back-compat but has no fish counterpart
(SimPO proper has no beta) and is dropped.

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
class SimPOTrainResult:
    """Outcome of a SimPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_simpo(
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
    gamma: float = 0.5,
    alpha: float = 1.0,
    layer_streaming: bool = False,
) -> SimPOTrainResult:
    """Run SimPO training with QLoRA NF4.

    Parameters
    ----------
    dataset_path : str
        Path to SimPO JSONL data: ``{"prompt": ..., "chosen": ...,
        "rejected": ...}`` rows.
    beta : float
        SimPO beta (reward scaling).
    gamma : float
        SimPO target reward margin (``simpo_gamma``).
    alpha : float
        CPO alpha (``cpo_alpha``; 0 for SimPO proper).
    """
    caps = probe_all()
    requirecapabilities(
        simpo_trainer=caps["simpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode="simpo",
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
            task_overrides={"beta": beta, "gamma": gamma, "alpha": alpha},
        )
        return SimPOTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("SimPO training failed")
        return SimPOTrainResult(success=False, error=str(exc))
