Trainer breadth (KTO/SimPO/ORPO/GRPO/online-DPO/reward): `kiln train` now
dispatches `--mode sft|dpo|kto|simpo|orpo|grpo|reward|online_dpo` through a
single capability-probed table in `cli.py`. Each new wrapper mirrors the proven
SFT/DPO skeleton (QLoRA NF4, NaN save-guard, layer-streaming branch,
version-tolerant trl access via `trainer/_trl_compat.py` — `resolve_trl_symbol`
falls back to `trl.experimental.*`, `prompt_length_kwargs` renders the
dropped-in-stages `max_prompt_length` conditionally, `seed_kwargs` threads the
recipe seed through `TrainingArguments` subclasses). SimPO is built on
`CPOTrainer(loss_type="simpo")`; ORPO resolves `trl.experimental.orpo`; rewards
train a `num_labels=1` SEQ_CLS head with `prepare_model_for_kbit_training`;
online-DPO uses the policy as its implicit reward model. The recipe catalog
gains `kto-pref`, `simpo-pref`, `orpo-pref`, `grpo-rl`, `rm-pref`, `odpo-pref`.
GPU contract tests (`tests/test_trainer_gpu.py`, `-m gpu`) construct each config
with the exact kwargs the wrappers pass, resolve every CLI symbol, and run one
live QLoRA SFT step against `KILN_QUANT_TEST_MODEL`; CPU tests in
`tests/test_trl_compat.py` cover the resolver/kwarg helpers without trl.