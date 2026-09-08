"""ORPO trainer wrapper — QLoRA NF4 via peft/trl.

ORPO (Odds Ratio Preference Optimization) is a reference-free preference loss
that blends the SFT and preference objectives. TRL moved ``ORPOConfig`` /
``ORPOTrainer`` to ``trl.experimental.orpo`` at 0.29, so they are resolved by
capability probe. ``max_prompt_length`` was dropped at 0.28; the wrapper passes
it only when the installed config still accepts it (and otherwise logs a
warning, mirroring the reference's manual prompt-cap restoration).

Landmine checklist:
  1. Seed applied BEFORE get_peft_model
  2. ORPO symbols resolved by probe, never version table
  3. ``max_prompt_length`` guard via config_accepts
  4. ``beta`` is the ORPO odds-ratio coefficient
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._trl_compat import (
    prompt_length_kwargs,
    resolve_trl_symbol,
    seed_kwargs,
)

log = logging.getLogger(__name__)


@dataclass
class ORPOTrainResult:
    """Outcome of an ORPO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_orpo(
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
) -> ORPOTrainResult:
    """Run ORPO training with QLoRA NF4.

    Parameters
    ----------
    dataset_path : str
        Path to ORPO JSONL data: ``{"prompt": ..., "chosen": ...,
        "rejected": ...}`` rows.
    beta : float
        ORPO beta (odds-ratio preference coefficient).
    """
    caps = probe_all()
    requirecapabilities(
        orpo_trainer=caps["orpo_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        return _run_orpo(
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
        log.exception("ORPO training failed")
        return ORPOTrainResult(success=False, error=str(exc))


def _run_orpo(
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
) -> ORPOTrainResult:
    """Inner ORPO logic — heavy imports happen here."""
    import json

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer

    from kiln.utils.platform import torch_gpu_available

    # --- TRL symbols resolved by capability probe (ORPO moved to experimental) ---
    ORPOConfig = resolve_trl_symbol("ORPOConfig", "trl.experimental.orpo")  # noqa: N806
    ORPOTrainer = resolve_trl_symbol("ORPOTrainer", "trl.experimental.orpo")  # noqa: N806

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

    # --- 6. Load ORPO dataset (chosen/rejected pairs) ---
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
            return ORPOTrainResult(
                success=False,
                error=f"ORPO row {i+1} missing chosen/rejected text",
            )

    # --- 8. ORPOConfig ---
    train_kwargs = dict(
        output_dir=output_dir,
        num_train_epochs=epochs,
        per_device_train_batch_size=batch_size,
        learning_rate=lr,
        remove_unused_columns=False,
        logging_steps=10,
        save_strategy="epoch",
        beta=beta,
        max_length=max_seq_len,
        fp16=torch_gpu_available(),
        report_to="none",
        **prompt_length_kwargs(ORPOConfig, max_seq_len // 2),
        **seed_kwargs(seed),
    )
    training_args = ORPOConfig(**train_kwargs)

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
        log.info("layer_streaming enabled for ORPO: canonical keys, checkpointing")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = ORPOTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        processing_class=tokenizer,
    )
    trainer.train()

    # --- 10. NaN guard on final loss ---
    final_loss = trainer.state.log_history[-1].get("loss")
    if final_loss is not None and (final_loss != final_loss):  # NaN check
        log.error("ORPO training ended with NaN loss — refusing to save")
        return ORPOTrainResult(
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

    return ORPOTrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": final_loss},
    )
