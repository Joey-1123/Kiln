"""SFT trainer wrapper — QLoRA NF4 via peft/trl.

Landmine checklist:
  1. Seed applied BEFORE get_peft_model
  2. Construct SFTConfig directly (passing TrainingArguments silently drops max_length)
  3. Capability probes via _compat, never version tables
  4. remove_unused_columns=False (required for peft)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities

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
        return _run_sft(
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
        log.exception("SFT training failed")
        return TrainResult(success=False, error=str(exc))


def _run_sft(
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
) -> TrainResult:
    """Inner SFT logic — heavy imports happen here, never at module level."""
    import json

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import SFTConfig, SFTTrainer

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

    # --- 6. Apply LoRA BEFORE training (seed must come first) ---
    model = get_peft_model(model, lora_config)
    model.print_trainable_parameters()

    # --- 7. Load dataset ---
    records = []
    with open(dataset_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    dataset = Dataset.from_list(records)

    # --- 8. SFTConfig (NOT TrainingArguments) ---
    training_args = SFTConfig(
        output_dir=output_dir,
        num_train_epochs=epochs,
        per_device_train_batch_size=batch_size,
        learning_rate=lr,
        seed=seed,
        max_seq_length=max_seq_len,
        remove_unused_columns=False,
        logging_steps=10,
        save_strategy="epoch",
        fp16=torch_gpu_available(),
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
        log.info("layer_streaming enabled: canonical keys, checkpointing, 2-layer window")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = SFTTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        tokenizer=tokenizer,
    )
    trainer.train()

    # --- 10. Save adapter with canonical keys ---
    adapter_dir = str(Path(output_dir) / "adapter")
    if layer_streaming:
        state = {k: v for k, v in model.named_parameters() if "lora_" in k}
        canonical = canonical_state_dict({k: v.cpu() for k, v in state.items()})
        assert_canonical_intersection(list(model.named_parameters()), canonical)
    model.save_pretrained(adapter_dir)
    tokenizer.save_pretrained(adapter_dir)

    return TrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": trainer.state.log_history[-1].get("train_loss")},
    )
