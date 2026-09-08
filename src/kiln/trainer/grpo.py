"""GRPO trainer wrapper — QLoRA NF4 via peft/trl.

GRPO (Group Relative Policy Optimization) trains on prompts with a reward
function over sampled completions. This wrapper ships a small built-in
rule-based reward (format + completeness heuristics) so a GRPO run is
self-contained; a caller can pass a richer ``reward_funcs`` list via the
``reward_funcs`` parameter.

Landmine checklist:
  1. Seed applied BEFORE get_peft_model
  2. GRPOConfig needs ``num_generations`` + ``max_completion_length``
  3. ``reward_funcs`` passed to GRPOTrainer (list of callables)
  4. CPU support: ``use_cpu`` + ``min_new_tokens`` guard (capability-probed)
"""

from __future__ import annotations

import inspect
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._trl_compat import seed_kwargs

log = logging.getLogger(__name__)

_DIGIT_RE = re.compile(r"\d+")


@dataclass
class GRPOTrainResult:
    """Outcome of a GRPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def _default_reward(completions: list[str], **kwargs: Any) -> list[float]:
    """A tiny built-in rule reward: +1 if the completion is non-empty and
    contains a digit (plausible answer); fractional credit for length."""
    scores: list[float] = []
    for completion in completions:
        text = str(completion or "")
        score = 0.0
        if text.strip():
            score += 1.0
        if _DIGIT_RE.search(text):
            score += 0.5
        scores.append(float(score))
    return scores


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
        Optional custom reward callables. Defaults to the built-in rule reward.
    """
    caps = probe_all()
    requirecapabilities(
        grpo_trainer=caps["grpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        return _run_grpo(
            model_path=model_path,
            dataset_path=dataset_path,
            output_dir=output_dir,
            lora_rank=lora_rank,
            lora_alpha=lora_alpha,
            lora_dropout=lora_dropout,
            max_seq_len=max_seq_len,
            batch_size=batch_size,
            epochs=epochs,
            lr=lr,
            seed=seed,
            quantization=quantization,
            beta=beta,
            num_generations=num_generations,
            reward_funcs=reward_funcs,
            layer_streaming=layer_streaming,
        )
    except Exception as exc:
        log.exception("GRPO training failed")
        return GRPOTrainResult(success=False, error=str(exc))


def _run_grpo(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    lora_rank: int,
    lora_alpha: int,
    lora_dropout: float,
    max_seq_len: int,
    batch_size: int,
    epochs: int,
    lr: float,
    seed: int,
    quantization: str,
    beta: float,
    num_generations: int,
    reward_funcs: list[Callable] | None,
    layer_streaming: bool = False,
) -> GRPOTrainResult:
    """Inner GRPO logic — heavy imports happen here."""
    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import GRPOConfig, GRPOTrainer

    from kiln.utils.platform import torch_gpu_available

    # --- 1. Seed BEFORE anything model-related ---
    torch.manual_seed(seed)

    # --- 2. Load tokenizer ---
    tokenizer = AutoTokenizer.from_pretrained(model_path)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    # --- 3. Quantization config (QLoRA) ---
    from kiln.quant.apply import build_quant_spec, resolve_training_quant_config

    spec = build_quant_spec(quantization)
    quant_config = resolve_training_quant_config(spec)

    # --- 4. Load model ---
    model_kwargs: dict[str, Any] = {"device_map": "auto"}
    if quant_config is not None:
        model_kwargs["quantization_config"] = quant_config
    model = AutoModelForCausalLM.from_pretrained(model_path, **model_kwargs)

    # --- 5. LoRA config ---
    lora_config = LoraConfig(
        r=lora_rank,
        lora_alpha=lora_alpha,
        lora_dropout=lora_dropout,
        target_modules="all-linear",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora_config)
    model.print_trainable_parameters()

    # --- 6. Load GRPO dataset (prompts) ---
    records = []
    with open(dataset_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    dataset = Dataset.from_list(records)

    # --- 7. Guard: needs a prompt per row ---
    for i, row in enumerate(records):
        if not row.get("prompt"):
            return GRPOTrainResult(
                success=False,
                error=f"GRPO row {i+1} missing prompt text",
            )

    # --- 8. Reward funcs (default to built-in rule reward) ---
    funcs = reward_funcs if reward_funcs else [_default_reward]

    # --- 9. GRPOConfig ---
    grpo_kwargs: dict[str, Any] = {
        "output_dir": output_dir,
        "num_train_epochs": epochs,
        "per_device_train_batch_size": batch_size,
        "learning_rate": lr,
        "remove_unused_columns": False,
        "logging_steps": 10,
        "save_strategy": "epoch",
        "beta": beta,
        "num_generations": num_generations,
        "max_completion_length": max_seq_len,
        "report_to": "none",
        **seed_kwargs(seed),
    }
    # CPU support: capability-probed
    grpo_params = inspect.signature(GRPOConfig).parameters
    if "use_cpu" in grpo_params and not torch_gpu_available():
        grpo_kwargs["use_cpu"] = True
    if "generation_kwargs" in grpo_params and not torch_gpu_available():
        grpo_kwargs["generation_kwargs"] = {"min_new_tokens": 1}
    training_args = GRPOConfig(**grpo_kwargs)

    # --- 10. Train ---
    if layer_streaming:
        from kiln.trainer.layer_stream import (
            assert_canonical_intersection,
            canonical_state_dict,
            configure_streaming,
        )

        configure_streaming(
            num_layers=model.config.num_hidden_layers,
            pool_capacity=2,
            lookahead=1,
        )
        log.info("layer_streaming enabled for GRPO: canonical keys, checkpointing")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = GRPOTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        reward_funcs=funcs,
        processing_class=tokenizer,
    )
    trainer.train()

    # --- 11. NaN guard on final loss ---
    final_loss = trainer.state.log_history[-1].get("loss")
    if final_loss is not None and (final_loss != final_loss):  # NaN check
        log.error("GRPO training ended with NaN loss — refusing to save")
        return GRPOTrainResult(
            success=False,
            error="Training ended with NaN loss — adapter not saved",
        )

    # --- 12. Save adapter with canonical validation when streaming ---
    adapter_dir = str(Path(output_dir) / "adapter")
    if layer_streaming:
        state = {k: v for k, v in model.named_parameters() if "lora_" in k}
        canonical = canonical_state_dict({k: v.cpu() for k, v in state.items()})
        assert_canonical_intersection(list(model.named_parameters()), canonical)
    model.save_pretrained(adapter_dir)
    tokenizer.save_pretrained(adapter_dir)

    return GRPOTrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": final_loss},
    )
