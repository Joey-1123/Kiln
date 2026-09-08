"""DPO trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_dpo`` signature, the capability gate and the
``DPOTrainResult`` shape unchanged.

Landmine checklist:
  1. Capability probes via _compat, never version tables
  2. NaN guard inherited from the fish loss watchdog
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._fish import result_metrics, run_fish_trainer

log = logging.getLogger(__name__)


@dataclass
class DPOTrainResult:
    """Outcome of a DPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_dpo(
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
) -> DPOTrainResult:
    """Run DPO training with QLoRA NF4.

    Parameters
    ----------
    model_path : str
        HF repo id or local path to the base model (must have SFT adapter
        merged or applied).
    dataset_path : str
        Path to DPO JSONL data (chosen/rejected pairs).
    output_dir : str
        Where to write adapters/checkpoints.
    config : dict
        Full kiln recipe config dict (for logging/stamping).
    beta : float
        DPO beta parameter (controls deviation from reference policy).
    """
    caps = probe_all()
    requirecapabilities(
        dpo_trainer=caps["dpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode="dpo",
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
        return DPOTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("DPO training failed")
        return DPOTrainResult(success=False, error=str(exc))
