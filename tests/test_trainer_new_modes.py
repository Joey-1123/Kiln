"""CPU-level contract for the fish trainer bridge and the new-mode shims.

The heavy fish wrappers are only exercised on GPU (``-m gpu``); here we pin
the parts of the surface that are checkable without torch: dispatch entries,
wrapper/task mappings, and config translation.
"""

import importlib
from pathlib import Path

import kiln.cli as cli
from kiln.recipes import VALID_KINDS, load_catalog
from kiln.trainer._fish import _WRAPPERS, build_fish_config

ALL_MODES = {
    "sft",
    "dpo",
    "kto",
    "simpo",
    "orpo",
    "grpo",
    "reward",
    "online_dpo",
    "ipo",
    "bco",
    "preference",
    "ppo",
    "pretrain",
    "distill",
    "embedding",
    "prm",
    "classifier",
    "reranker",
    "cross_encoder",
    "unlearn",
    "mole_routing",
}


def _base_kwargs(**extra):
    kwargs = dict(
        model_path="m",
        dataset_path="d.jsonl",
        output_dir="out",
        config={"recipe": {"data": {"format": "auto", "val_split": 0.1}}},
        lora_rank=16,
        lora_alpha=16,
        lora_dropout=0.05,
        max_seq_len=2048,
        batch_size=2,
        epochs=1,
        lr=5e-7,
        seed=1234,
        quantization="4bit",
        layer_streaming=False,
    )
    kwargs.update(extra)
    return kwargs


def test_dispatch_matches_mode_set():
    assert set(cli._TRAINERS) == ALL_MODES
    assert VALID_KINDS == ALL_MODES
    assert {r.kind for r in load_catalog()} == ALL_MODES


def test_every_dispatch_target_resolves():
    for mode, entry in cli._TRAINERS.items():
        module_name, func_name = entry.split(":")
        fn = getattr(importlib.import_module(module_name), func_name)
        assert callable(fn), (mode, entry)


def test_every_wrapper_mapping_resolves():
    from kiln.fish.config.schema import FishConfig

    for mode, (submodule, cls_name, task) in _WRAPPERS.items():
        mod = importlib.import_module(f"kiln.fish.trainer.{submodule}")
        assert hasattr(mod, cls_name), (mode, cls_name)
        assert task in FishConfig.model_fields["task"].annotation.__args__, (mode, task)


_PREREQS = {
    "online_dpo": {"online_dpo_judge": "http://127.0.0.1:8000/v1"},
    "distill": {"teacher_model": "t"},
    "mole_routing": {"mole_task_adapters": ["a", "b"]},
    "classifier": {"num_labels": 2},
    "reranker": {"num_labels": 1},
    "cross_encoder": {"num_labels": 1},
    "preference": {"preference_loss": "dpo"},
    "unlearn": {"unlearn_method": "npo"},
    "ipo": {"ipo_tau": 0.3},
}


def test_mode_specific_overrides_map():
    for mode, (_, _, task) in _WRAPPERS.items():
        cfg = build_fish_config(
            mode=mode,
            **_base_kwargs(task_overrides=_PREREQS.get(mode, {})),
        )
        assert cfg.task == task
        assert cfg.output == Path("out/adapter")
        assert cfg.training.stream_layers is False

    cfg = build_fish_config(mode="ipo", **_base_kwargs(task_overrides={"ipo_tau": 0.3}))
    assert cfg.training.ipo_tau == 0.3

    cfg = build_fish_config(
        mode="distill",
        **_base_kwargs(task_overrides={"teacher_model": "t", "distill_temperature": 2.0}),
    )
    assert cfg.training.teacher_model == "t"
    assert cfg.training.distill_temperature == 2.0


def test_stale_kwargs_dropped_silently():
    # legacy simpo "beta" has no fish home; must not blow validation
    cfg = build_fish_config(
        mode="simpo",
        **_base_kwargs(task_overrides={"beta": 0.1, "gamma": 0.5}),
    )
    assert not hasattr(cfg.training, "beta")
    assert cfg.training.simpo_gamma == 0.5
