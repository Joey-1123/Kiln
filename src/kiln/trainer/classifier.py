"""Classifier / reranker / cross-encoder trainer shims (fish-backed).

Kept as thin shims so the CLI's uniform ``train_*`` call and the fish
wrapper stay decoupled; the runs delegate to ``kiln.trainer._fish``.

Landmine checklist:
  1. Capability probes via _compat, never version tables
"""

from __future__ import annotations

import logging

from kiln.trainer._compat import probe_all, requirecapabilities
from kiln.trainer._fish import FishTrainResult, result_metrics, run_fish_trainer

log = logging.getLogger(__name__)


def _train_classification_head(
    *,
    mode: str,
    label: str,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, object],
    lora_rank: int,
    lora_alpha: int,
    lora_dropout: float,
    max_seq_len: int,
    batch_size: int,
    epochs: int,
    lr: float,
    seed: int,
    quantization: str,
    layer_streaming: bool,
    num_labels: int,
    classifier_kind: str | None,
) -> FishTrainResult:
    caps = probe_all()
    requirecapabilities(peft_lora=caps["peft_lora"])
    if quantization == "4bit":
        requirecapabilities(bnb_4bit=caps["bnb_4bit"])

    try:
        result = run_fish_trainer(
            mode=mode,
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
            task_overrides={
                "num_labels": num_labels,
                "classifier_kind": classifier_kind,
            },
        )
        return FishTrainResult(
            success=True,
            adapter_path=result["output_dir"],
            metrics=result_metrics(result),
        )
    except Exception as exc:
        log.exception("%s training failed", label)
        return FishTrainResult(success=False, error=str(exc))


def train_classifier(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, object],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 2,
    epochs: int = 1,
    lr: float = 5e-7,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
    num_labels: int = 2,
    classifier_kind: str | None = None,
) -> FishTrainResult:
    """Run single/multi-label text classification training with QLoRA."""
    return _train_classification_head(
        mode="classifier",
        label="classifier",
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
        num_labels=num_labels,
        classifier_kind=classifier_kind,
    )


def train_reranker(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, object],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 2,
    epochs: int = 1,
    lr: float = 5e-7,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
    num_labels: int = 1,
) -> FishTrainResult:
    """Run cross-encoder reranker training with QLoRA."""
    return _train_classification_head(
        mode="reranker",
        label="reranker",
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
        num_labels=num_labels,
        classifier_kind=None,
    )


def train_cross_encoder(
    *,
    model_path: str,
    dataset_path: str,
    output_dir: str,
    config: dict[str, object],
    lora_rank: int = 16,
    lora_alpha: int = 16,
    lora_dropout: float = 0.05,
    max_seq_len: int = 2048,
    batch_size: int = 2,
    epochs: int = 1,
    lr: float = 5e-7,
    seed: int = 1234,
    quantization: str = "4bit",
    layer_streaming: bool = False,
    num_labels: int = 1,
) -> FishTrainResult:
    """Run cross-encoder training with QLoRA (same wrapper as reranker)."""
    return _train_classification_head(
        mode="cross_encoder",
        label="cross-encoder",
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
        num_labels=num_labels,
        classifier_kind=None,
    )
