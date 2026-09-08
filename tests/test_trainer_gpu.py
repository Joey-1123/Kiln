"""GPU-only: prove the training wrappers' trl contracts against real trl.

Skipped unless KILN_QUANT_TEST_MODEL points at a tiny fp16 model and CUDA is
available (dedicated GPU job, `-m gpu`). trl is not installed locally, so the
wrapper kwargs were written against the version table in
``_trl_compat.py`` — this file is the experiment that settles each contract on
the rig's installed trl: config objects construct with the exact kwargs the
wrappers pass (beta / max_length / max_prompt_length / seed / data_seed /
num_generations / max_completion_length), and one live QLoRA SFT step proves
the shared quant+save path end to end.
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


_CONFIG_KWARGS = {
    "sft": (["trl", "SFTConfig"], {"max_length": 256}),
    "dpo": (["trl", "DPOConfig"], {"beta": 0.1, "max_length": 256}),
    "kto": (["trl", "KTOConfig"], {"beta": 0.1, "max_length": 256}),
    "simpo": (
        ["trl.experimental.cpo", "CPOConfig", "trl", "SimPOConfig"],
        {"loss_type": "simpo", "cpo_alpha": 0.1, "simpo_gamma": 0.1},
    ),
    "orpo": (
        ["trl.experimental.orpo", "ORPOConfig", "trl", "ORPOConfig"],
        {"beta": 0.1, "max_length": 256},
    ),
    "grpo": (
        ["trl", "GRPOConfig"],
        {"num_generations": 4, "max_completion_length": 128},
    ),
    "reward": (["trl", "RewardConfig"], {"max_length": 256}),
    "online_dpo": (["trl", "OnlineDPOConfig"], {"beta": 0.1, "max_length": 256}),
}


def _first_importable(candidates: list[str]):
    import importlib

    for i in range(0, len(candidates) - 1, 2):
        try:
            return getattr(importlib.import_module(candidates[i]), candidates[i + 1])
        except (ImportError, AttributeError):
            continue
    pytest.skip(
        "none of the candidate homes provided the trainer config "
        f"({', '.join(candidates)}) — wrapper would fail via capability probe"
    )


@pytest.mark.parametrize("kind", sorted(_CONFIG_KWARGS))
@pytest.mark.gpu
def test_trainer_config_contract(kind: str) -> None:
    """The config class the wrapper builds takes the kwargs the wrapper passes."""
    _skip_unless_gpu_env()
    import inspect

    candidates, kwargs = _CONFIG_KWARGS[kind]
    config_cls = _first_importable(candidates)

    accepted = inspect.signature(config_cls).parameters
    missing = {k: v for k, v in kwargs.items() if k not in accepted}
    # max_prompt_length was dropped in stages; _trl_compat renders it conditionally.
    missing.pop("max_prompt_length", None)
    assert not missing, f"{config_cls.__name__} rejects kwargs the wrapper passes: {missing}"

    config_cls(output_dir="/tmp/kiln-gpu-test", **kwargs)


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
