# Training — SUCCESS records (SFT + DPO, layer streaming)

Research log for the low-end training study. Companion failure ledger:
`TRAINING_FAILURES.md`. Companion serving benchmarks: `BENCHMARK_RESEARCH_LOG.md`.

## Rules (same as the serving benchmark study)
- Record only **successful** runs here; every failure goes to `TRAINING_FAILURES.md`.
- Commands, configs, outputs, exit codes and artifact sizes are captured verbatim.
- Hardware/environment facts are shared with `BENCHMARK_RESEARCH_LOG.md` §0.

## Configuration under test

| Field | Value |
|---|---|
| Model | `Qwen/Qwen2.5-3B-Instruct` (3B dense, safetensors) |
| Local path | `raw_materials/models/lowend/Qwen2.5-3B-Instruct` |
| Data | `evidence-lowend/data/sft_alpaca.jsonl` (8 Alpaca rows) · `evidence-lowend/data/dpo_pref.jsonl` (8 rows `{prompt,chosen,rejected}`) |
| Configs | `evidence-lowend/train_sft.yaml`, `evidence-lowend/train_dpo.yaml` |
| Training | `epochs: 1`, `batch_size: 1`, `lr: 2e-5`, LoRA r16/alpha16/dropout0.05, `seed: 1234` |
| **Memory path** | **`layer_streaming: true`** → `trainer/_fish.py:153` maps to fish `stream_layers`; CPU stream dtype = float32 (`fish/utils/layer_stream.py:201-217`); one decoder layer resident |
| Quantization | `none` — bnb 4-bit requires CUDA; `torch.cuda.is_available() == False` |
| CLI | `kiln train -c <config> -m <sft|dpo>` |

## Runs

## Run 1 — SFT (SUCCESS)

- Command:
  `KILN_STREAM_SOURCE=auto KILN_STREAM_DISK_KIND=nvme .venv/bin/kiln train -c evidence-lowend/train_sft.yaml -m sft`
- Exit: **0** — `Training complete. Adapter: evidence-lowend/train_out/sft/adapter`
- Tracker: run **#2**, `config_sha=a03197e1f172ab0e`, status `completed`
  (run #1 is the policy-gate failure recorded in `TRAINING_FAILURES.md`).
- Raw log: `evidence-lowend/run_sft_retry.log`

| Metric | Value |
|---|---|
| Wall time (tracker) | 1,156.6 s (~19.3 min) |
| `train_runtime` | **1,122.12 s** |
| Steps / epoch | 2 / 1 |
| `train_samples_per_second` | 0.007 |
| `train_loss` | 5.4018 |
| `mean_token_accuracy` | 0.3638 |
| Tokens seen | 506 |
| Trainable params | 3,686,400 / 3,085,938,688 (**0.12%**, LoRA r16) |

**Layer streaming actually used** (from the log): `arch qwen2`, `tier disk`,
36 layers streamed from **11.10 GB of disk shards**, nothing held resident,
2 × 308 MB buffers, 1,245 MB embeddings + adapters. The loud override notice is
present: `disk kind overridden: ...='nvme' (detected 'ssd')`, and fish itself
states "the slowdown versus the RAM tier is unmeasured on this hardware".

**Artifacts**: `adapter_model.safetensors` 14,764,792 B (14.1 MiB);
full `adapter/` dir 87 MB (includes tokenizer, `checkpoint-2/optimizer.pt`
29.6 MB, `training_args.bin`).

## Run 2 — DPO (SUCCESS)

- Command:
  `KILN_STREAM_SOURCE=auto KILN_STREAM_DISK_KIND=nvme .venv/bin/kiln train -c evidence-lowend/train_dpo.yaml -m dpo`
- Exit: **0** — `Training complete. Adapter: evidence-lowend/train_out/dpo/adapter`
- Tracker: run **#1**, `config_sha=a7893bf97ed5a84e`, status `completed`
- Raw log: `evidence-lowend/run_dpo.log`

| Metric | Value |
|---|---|
| Wall time (tracker) | 1,685.4 s (~28.1 min) |
| `train_runtime` | **1,645.54 s** |
| Steps / epoch | 2 / 1 |
| `train_samples_per_second` | 0.005 |
| `train_loss` | 0.6930 |
| `rewards/accuracies` | 0.50 (**no preference signal learned** — tiny 8-pair toy set) |
| `rewards/margins` | 0.00039 |
| Tokens seen | 393 |
| Trainable params | 3,686,400 / 3,085,938,688 (0.12%, LoRA r16) |

**Layer streaming actually used**: same `qwen2` / `tier disk` / 36 layers /
11.10 GB shards / nothing resident, with the same loud `'nvme'`-over-`'ssd'`
override notice. Fish notes DPO is the paired-loss case (chosen+rejected in one
concatenated tensor, 2 rows per step) — hence the longer runtime vs SFT.

**Artifacts**: `adapter_model.safetensors` 14,764,792 B (14.1 MiB);
`ref/adapter_model.safetensors` 14,764,792 B (DPO reference adapter);
full `adapter/` dir 115 MB.

## Eval gate evidence (light, post-run)

| Run | Command | Exit | Output |
|---|---|---|---|
| SFT | `kiln ship -c train_sft.yaml --metric accuracy --value 0.3638` | 0 | `accuracy=0.3638 >= 0.0000` / SHIP |
| DPO | `kiln ship -c train_dpo.yaml --metric accuracy --value 0.5` | 0 | `accuracy=0.5000 >= 0.0000` / SHIP |

## Paper-facing caveats

- Both runs **required** the NVMe policy override on a SATA SSD; throughput is
  therefore **not NVMe-class** and is reported as disk-tier streaming with a
  documented classification override (see `TRAINING_FAILURES.md`).
- DPO reward accuracy 0.50 means the toy dataset gave no learnable preference
  signal; treat it as a **pipeline validation**, not a quality result.
- Fish's streamed training is marked BETA; CPU-at-3B is not a validated tier.
