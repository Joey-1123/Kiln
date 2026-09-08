"""KTO trainer wrapper — QLoRA NF4 via peft/trl.

KTO (Kahneman–Tversky Optimization) trains on unpaired preference data: each
row carries ``prompt`` + ``completion`` + ``label`` (True = desirable,
False = undesirable). Wraps ``trl.KTOTrainer``.

Landmine checklist:
  1. Seed applied BEFORE get_peft_model
  2. Construct KTOConfig directly (never TrainingArguments)
  3. Capability probes via _compat, never version tables
  4. ``max_prompt_length`` dropped from KTOConfig at trl 0.27 — use
     ``prompt_length_kwargs`` so the wrapper stays correct across trl versions
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._trl_compat import prompt_length_kwargs, seed_kwargs

log = logging.getLogger(__name__)


@dataclass
class KTOTrainResult:
    """Outcome of a KTO training run."""

    success: bool
    adapter_path: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None


def train_kto(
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
) -> KTOTrainResult:
    """Run KTO training with QLoRA NF4.

    Parameters
    ----------
    dataset_path : str
        Path to KTO JSONL data: ``{"prompt": ..., "completion": ...,
        "label": true|false}`` rows.
    beta : float
        KTO beta parameter (desirability signal scaling).
    """
    caps = probe_all()
    requirecapabilities(
        kto_trainer=caps["kto_trainer"],
        peft_lora=caps["peft_lora"],
    )
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        return _run_kto(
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
        log.exception("KTO training failed")
        return KTOTrainResult(success=False, error=str(exc))


def _run_kto(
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
) -> KTOTrainResult:
    """Inner KTO logic — heavy imports happen here."""
    import json

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import KTOConfig, KTOTrainer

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

    # --- 6. Load KTO dataset (prompt/completion/label rows) ---
    records = []
    with open(dataset_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    dataset = Dataset.from_list(records)

    # --- 7. Guard: KTO rows need prompt + completion + label ---
    for i, row in enumerate(records):
        if not row.get("prompt") or not row.get("completion"):
            return KTOTrainResult(
                success=False,
                error=f"KTO row {i+1} missing prompt/completion text",
            )
        if row.get("label") is None:
            return KTOTrainResult(
                success=False,
                error=f"KTO row {i+1} missing label (true/false)",
            )

    # --- 8. KTOConfig ---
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
        **prompt_length_kwargs(KTOConfig, max_seq_len // 2),
        **seed_kwargs(seed),
    )
    training_args = KTOConfig(**train_kwargs)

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
        log.info("layer_streaming enabled for KTO: canonical keys, checkpointing")
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass

        model.enable_input_require_grads()
    trainer = KTOTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        processing_class=tokenizer,
    )
    trainer.train()

    # --- 10. NaN guard on final loss ---
    final_loss = trainer.state.log_history[-1].get("loss")
    if final_loss is not None and (final_loss != final_loss):  # NaN check
        log.error("KTO training ended with NaN loss — refusing to save")
        return KTOTrainResult(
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

    return KTOTrainResult(
        success=True,
        adapter_path=adapter_dir,
        metrics={"train_loss": final_loss},
    )
