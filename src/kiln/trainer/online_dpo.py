"""Online-DPO trainer wrapper — QLoRA NF4 via peft/trl.

OnlineDPO generates completions on the fly with the rolling policy and uses
the policy model as its own reward model (trl default), so no separate reward
model is required. Landmine checklist mirrors dpo.py: NaN guard, seed before
PEFT, capability probe for OnlineDPOConfig/Trainer.

ponytail: online-dpo takes the policy as implicit reward model when
``reward_model=`` is omitted; a separate reward model can be passed once trl
re-stabilises the kwarg (it was removed from trainer kwargs at >=0.25).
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
        return _run_online_dpo(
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
            layer_streaming=layer_streaming,
        )
    except Exception as exc:
        log.exception("online-DPO training failed")
        return OnlineDPOTrainResult(success=False, error=str(exc))


def _run_online_dpo(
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
    layer_streaming: bool = False,
) -> OnlineDPOTrainResult:
    """Inner online-DPO logic — heavy imports happen here."""
    import json

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import OnlineDPOConfig, OnlineDPOTrainer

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

    # --- 6. Load online-DPO dataset (prompt rows; chosen/rejected optional) ---
    records = []
    with open(dataset_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    dataset = Dataset.from_list(records)

    # --- 7. NaN guard: scan for degenerate rows ---
    for i, row in enumerate(records):
        if not row.get("prompt") or not row.get("chosen"):
            return OnlineDPOTrainResult(
                success=False,
                error=f"online-DPO row {i+1} missing prompt/chosen text",
            )

    # --- 8. OnlineDPOConfig ---
    training_args = OnlineDPOConfig(
        output_dir=output_dir,
        num_train_epochs=epochs,
        per_device_train_batch_size=batch_size,
        learning_rate=lr,
        **seed_kwargs(seed),
        max_length=max_seq_len,
        remove_unused_columns=False,
        logging_steps=10,
        save_strategy="epoch",
        beta=beta,
        fp16=torch_gpu_available(),
        report_to="none",
    )

    # --- 9. Train (policy doubles as reward model when reward_model= omitted) ---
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
        log.info("layer_streaming enabled for online-DPO: canonical keys, 2-layer window")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = OnlineDPOTrainer(
        model=model,
        ref_model=None,
        reward_model=None,
        args=training_args,
        train_dataset=dataset,
        processing_class=tokenizer,
    )
    trainer.train()

    # --- 10. NaN guard on final loss ---
    final_loss = trainer.state.log_history[-1].get("loss")
    if final_loss is not None and (final_loss != final_loss):  # NaN check
        log.error("online-DPO training ended with NaN loss — refusing to save")
        return OnlineDPOTrainResult(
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

    return OnlineDPOTrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": final_loss},
    )
