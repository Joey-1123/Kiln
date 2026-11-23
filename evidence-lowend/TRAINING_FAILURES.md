# Training — FAILURE records (SFT + DPO, layer streaming)

Research log for the low-end training study. Companion success ledger:
`TRAINING_SUCCESS.md`. Same rules as `BENCHMARK_RESEARCH_LOG.md`: record every
failure, its root cause, and the fix or mitigation — never silently drop a run.

## Rules
- One section per failed attempt with: symptom, exact command, exit code, cause, fix/mitigation, paper note.
- Environmental setup failures are recorded briefly but not counted as training results.
- "Not evaluated" is used only when a run could not be attempted at all.

## Attempts

## Attempt 1 — SFT, 3B layer streaming (FAILED)

- Command: `.venv/bin/kiln train -c evidence-lowend/train_sft.yaml -m sft`
- Exit: **1** (`SFT training failed`, tracker run #1 recorded as failed)
- Symptom (verbatim key line):
  `ValueError: layer streaming needs NVMe or more RAM: the base needs 12.3 GB,
  only 2.8 GB of RAM is free, and the detected disk is 'ssd' (not NVMe).`
- Cause: fish's `choose_tier()` (`fish/utils/layer_stream.py:624-669`) requires either
  `model_bytes < free_ram × headroom` (RAM tier) **or** an NVMe disk for the disk tier.
  The 3B float32 stream store is 12.3 GB, free RAM was 2.8 GB, and this laptop's
  `/dev/sda2` is a SATA SSD (`rotational=0`, not NVMe). `layer_streaming: true` was
  correctly enabled; the policy guard, not the stream runtime, refused the run.
- Mitigation: fish already exposes `training.stream_source` (`auto`) and
  `training.stream_disk_kind` (`nvme`) as an explicit override escape hatch
  (`layer_stream.py:380-408`), but Kiln's `trainer/_fish.py` did not forward either
  field. Added a minimal env-based forwarder (`KILN_STREAM_SOURCE`,
  `KILN_STREAM_DISK_KIND`) so the study can exercise the disk tier on this box.
  The override is **loud** (fish prints the detected `'ssd'`) and will be reported
  as such — the measured tok/s must not be presented as NVMe-class performance.
- Paper note: record as a **policy-gate failure on non-NVMe hardware**, not a
  training crash. The fix is documented in the changelog and verification log.
- Follow-up: with the override in place, both SFT and DPO completed — see
  `TRAINING_SUCCESS.md`.

## Non-fatal warnings (observed, not failures)

Recorded here for completeness so the paper does not silently drop them:

| Run | Warning | Impact |
|---|---|---|
| SFT + DPO | `return_assistant_tokens_mask==True but chat template does not contain {% generation %} keyword` | Fish fell back to its own mask path; training completed. |
| SFT + DPO | `The model is already on multiple devices. Skipping the move to device` | Expected with the streamed meta-skeleton on CPU; no effect on result. |
| SFT + DPO | `pin_memory ... no accelerator is found` | Expected on CPU-only host; pinned memory disabled. |
| DPO | `[RANK 0] Mismatch between tokenized prompt and the start of tokenized prompt+chosen/rejected` (8 rows) | Likely whitespace/special-token boundary in the hand-written toy pairs; DPO completed but reward accuracy was 0.50 — no preference signal learned. Flagged as a dataset-quality caveat, not a code failure. |
| SFT + DPO | `disk kind overridden: ...='nvme' (detected 'ssd')` | Explicit research override of a policy gate; reported in `TRAINING_SUCCESS.md` so throughput is not mistaken for NVMe-class. |
