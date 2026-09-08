"""GRPO trainer shim.

The run now delegates to the fish wrapper (``kiln.trainer._fish``); this
module keeps the public ``train_grpo`` signature, the capability gate and the
``GRPOTrainResult`` shape unchanged.

Fish resolves rewards from its own rollout machinery: ``reward_fn`` (a string
naming a built-in) or the ``reward_hack`` detectors. The legacy
``reward_funcs`` callable list has no fish counterpart — if passed it is
logged and ignored (configure rewards via the recipe's
``task_config.reward_fn``).

Landmine checklist:
  1. Capability probes via _compat, never version tables
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._fish import result_metrics, run_fish_trainer

log = logging.getLogger(__name__)


@dataclass
class GRPOTrainResult:
    """Outcome of a GRPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_grpo(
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
    lr: float = 1e-6,
    seed: int = 1234,
    quantization: str = "4bit",
    beta: float = 0.04,
    num_generations: int = 4,
    reward_funcs: list[Callable] | None = None,
    layer_streaming: bool = False,
) -> GRPOTrainResult:
    """Run GRPO training with QLoRA NF4.

    Parameters
    ----------
    dataset_path : str
        Path to GRPO JSONL data: ``{"prompt": ...}`` rows (optionally with
        a ``reward`` field used as an inline reward value).
    beta : float
        GRPO beta (KL regularization coefficient).
    num_generations : int
        Completions sampled per prompt per group.
    reward_funcs : list[Callable] | None
        Legacy custom reward callables. Not forwarded to the fish wrapper;
        configure a named reward via the recipe ``task_config.reward_fn``.
    """
    caps = probe_all()
    requirecapabilities(
        grpo_trainer=caps["grpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    if reward_funcs is not None:
        log.warning(
            "reward_funcs are not forwarded to the fish wrapper; "
            "configure a named reward via recipe task_config.reward_fn"
        )

    try:
        result = run_fish_trainer(
            mode="grpo",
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
            task_overrides={"beta": beta, "num_generations": num_generations},
        )
        return GRPOTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("GRPO training failed")
        return GRPOTrainResult(success=False, error=str(exc))
