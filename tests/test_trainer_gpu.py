"""GPU-only: prove the training pipeline against real fish wrappers.

Skipped unless KILN_QUANT_TEST_MODEL points at a tiny fp16 model and CUDA is
available (dedicated GPU job, `-m gpu`). trl is not installed locally, so the
per-mode contract is pinned at the CPU level (``tests/test_trainer_new_modes.py``
verifies every mode builds a valid fish FishConfig with its prerequisites; the
fish project itself proves each wrapper against its installed trl). What
remains here: every ``_TRAINERS`` entry resolves, and one live QLoRA SFT step
proves the shared quant+save path end to end.
"""

from __future__ import annotations

import os

import pytest


def _gpu_available() -> bool:
    try:
        import torch

        return torch.cuda.is_available()
    except Exception:
        return False


def _skip_unless_gpu_env() -> None:
    model_dir = os.environ.get("KILN_QUANT_TEST_MODEL", "")
    if not model_dir:
        pytest.skip("KILN_QUANT_TEST_MODEL not set (GPU CI only)")
    if not _gpu_available():
        pytest.skip("CUDA unavailable")


@pytest.mark.gpu
def test_wrapper_symbols_resolve() -> None:
    """Every trainer module exposes the function the CLI dispatch imports."""
    _skip_unless_gpu_env()
    import importlib

    from kiln.cli import _TRAINERS

    for mode, entry in _TRAINERS.items():
        module_name, func_name = entry.split(":")
        mod = importlib.import_module(module_name)
        assert callable(getattr(mod, func_name)), f"{entry} not callable"


@pytest.mark.gpu
def test_sft_qlora_trains_one_step(tmp_path) -> None:
    """Live QLoRA SFT step on the tiny fixture model — shared quant+save path."""
    model_dir = os.environ.get("KILN_QUANT_TEST_MODEL", "")
    _skip_unless_gpu_env()

    import json

    from kiln.trainer.sft import train_sft

    data = tmp_path / "data.jsonl"
    data.write_text(
        "\n".join(
            json.dumps(
                {"text": "Q: 1+1?\nA: 2", "prompt": "1+1?", "completion": "2"}
            )
            for _ in range(4)
        ),
        encoding="utf-8",
    )

    result = train_sft(
        model_path=model_dir,
        dataset_path=str(data),
        output_dir=str(tmp_path / "out"),
        config={"recipe": {"model": {"base": model_dir}}},
        epochs=1,
        lr=1e-4,
        batch_size=1,
        quantization="4bit",
    )

    assert result.success, result.error
    assert (tmp_path / "out" / "adapter").exists(), "expected saved adapter dir"
    assert result.metrics and result.metrics.get("train_loss") is not None
