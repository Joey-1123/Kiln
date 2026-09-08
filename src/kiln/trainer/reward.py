"""Reward model trainer wrapper — QLoRA NF4 via peft/trl.

Trains an ``AutoModelForSequenceClassification`` (num_labels=1) on preference
data with ``trl.RewardTrainer``. The reward model can then feed GRPO/PPO or be
served as a preference scorer.

Landmine checklist:
  1. Seed applied BEFORE get_peft_model
  2. Sequence-classification head: num_labels=1, TaskType.SEQ_CLS
  3. ``prepare_model_for_kbit_training`` for 4bit/8bit quant
  4. Capability probes via _compat, never version tables
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._trl_compat import seed_kwargs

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
        return _run_reward(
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
            layer_streaming=layer_streaming,
        )
    except Exception as exc:
        log.exception("reward-model training failed")
        return RewardTrainResult(success=False, error=str(exc))


def _run_reward(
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
    layer_streaming: bool = False,
) -> RewardTrainResult:
    """Inner reward-model logic — heavy imports happen here."""
    import json

    import torch
    from datasets import Dataset
    from peft import LoraConfig, TaskType, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    from trl import RewardConfig, RewardTrainer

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

    # --- 4. Load sequence-classification model ---
    model_kwargs: dict[str, Any] = {
        "device_map": "auto",
        "num_labels": 1,
    }
    if quant_config is not None:
        model_kwargs["quantization_config"] = quant_config
    model = AutoModelForSequenceClassification.from_pretrained(model_path, **model_kwargs)
    if quantization in ("4bit", "8bit"):
        model = prepare_model_for_kbit_training(model)

    # --- 5. LoRA config (SEQ_CLS task type) ---
    lora_config = LoraConfig(
        r=lora_rank,
        lora_alpha=lora_alpha,
        lora_dropout=lora_dropout,
        target_modules="all-linear",
        task_type=TaskType.SEQ_CLS,
    )
    model = get_peft_model(model, lora_config)
    model.print_trainable_parameters()

    # --- 6. Load reward dataset (chosen/rejected pairs) ---
    records = []
    with open(dataset_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    dataset = Dataset.from_list(records)

    # --- 7. Guard: require chosen/rejected ---
    for i, row in enumerate(records):
        if not row.get("chosen") or not row.get("rejected"):
            return RewardTrainResult(
                success=False,
                error=f"reward row {i+1} missing chosen/rejected text",
            )

    # --- 8. RewardConfig ---
    training_args = RewardConfig(
        output_dir=output_dir,
        num_train_epochs=epochs,
        per_device_train_batch_size=batch_size,
        learning_rate=lr,
        remove_unused_columns=False,
        logging_steps=10,
        save_strategy="epoch",
        max_length=max_seq_len,
        fp16=torch_gpu_available(),
        report_to="none",
        **seed_kwargs(seed),
    )

    # --- 9. Train ---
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
        log.info("layer_streaming enabled for reward: canonical keys, checkpointing")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = RewardTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        processing_class=tokenizer,
    )
    trainer.train()

    # --- 10. NaN guard on final loss ---
    final_loss = trainer.state.log_history[-1].get("loss")
    if final_loss is not None and (final_loss != final_loss):  # NaN check
        log.error("reward training ended with NaN loss — refusing to save")
        return RewardTrainResult(
            success=False,
            error="Training ended with NaN loss — adapter not saved",
        )

    # --- 11. Save adapter with canonical validation when streaming ---
    adapter_dir = str(Path(output_dir) / "adapter")
    if layer_streaming:
        state = {k: v for k, v in model.named_parameters() if "lora_" in k}
        canonical = canonical_state_dict({k: v.cpu() for k, v in state.items()})
        assert_canonical_intersection(list(model.named_parameters()), canonical)
    model.save_pretrained(adapter_dir)
    tokenizer.save_pretrained(adapter_dir)

    return RewardTrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": final_loss},
    )
