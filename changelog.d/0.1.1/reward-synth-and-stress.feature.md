Reward-hacking subsystem gains two companion modules under `kiln.fish.utils`:

- `reward_stress` — an adversarial verifier probe that threatens a reward function
  with degenerate completions (empty / length-padded / repetition / sentinel-spam)
  and reports a gameability score, refusing nothing but flagging cheatable
  verifiers against a `max_gameable` budget.
- `reward_synth` — deterministic reward-verifier synthesis: auto-detects
  `numeric | json_schema | regex | tool_call` from a reference dataset, induces
  the spec, renders a self-contained, committable, editable `reward_fn` `.py`
  source, then calibrates it over positives + auto-perturbed negatives. A
  verifier is only emitted if it accepts its own references and rejects the
  perturbations — degenerate always-accept verifiers are refused.

Both are pure stdlib (no torch / no new dependencies) and keep the reward-hack
hardening loop closed: detect drift, stress the verifier, and when the verifier
itself is the weak point, synthesize a calibrated replacement.