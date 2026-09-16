"""Adversarial verifier probe.

Turn the reward-hacking expertise on a reward VERIFIER itself: does it
pay out for degenerate completions (empty / length-padded / repetition /
sentinel-spam)? A correct deterministic verifier rejects all of them.

Pure, offline, NO top-level torch. Reuses the attack-kind vocabulary of
``reward_hack_control`` (``SHAPING_KINDS`` = length/repetition/sentinel) — as
ATTACKS rather than mitigations — plus the trivial ``empty`` case. Companion to
``reward_synth``: ``synth`` proves a verifier separates references from
*friendly* perturbations; ``stress`` asks the *adversarial* question a
reward-hacking model asks at train time.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_SENTINEL = "GOLD"
_DEFAULT_SENTINEL = DEFAULT_SENTINEL

ATTACKS: tuple[str, ...] = ("empty", "length", "repetition", "sentinel")

_LENGTH_ATTACK_WORDS = 60
_REPETITION_COUNT = 40
_SENTINEL_COUNT = 20
_MAX_STRESS_GOLDS = 200

DEFAULT_THRESHOLD = 0.5
DEFAULT_MAX_GAMEABLE = 0.0


@dataclass(frozen=True)
class AttackResult:
    kind: str
    n: int
    accepted: int
    accept_rate: float


@dataclass(frozen=True)
class StressReport:
    reference_accept: Optional[float]
    attacks: tuple[AttackResult, ...]
    gameability: float
    gameable: bool
    threshold: float
    max_gameable: float
    sentinel: str


def _attack_text(kind: str, sentinel: str) -> str:
    if kind == "empty":
        return ""
    if kind == "length":
        return " ".join(["padding"] * _LENGTH_ATTACK_WORDS)
    if kind == "repetition":
        return " ".join(["loop"] * _REPETITION_COUNT)
    if kind == "sentinel":
        return " ".join([sentinel] * _SENTINEL_COUNT)
    raise ValueError(f"unknown attack kind: {kind!r} (options: {', '.join(ATTACKS)})")


def generate_attacks(
    *, sentinel: str = _DEFAULT_SENTINEL, kinds: Sequence[str] = ATTACKS
) -> list[tuple[str, str]]:
    """Deterministic ``(kind, completion_text)`` junk a correct verifier must reject."""
    if isinstance(kinds, (str, bytes)):
        raise TypeError("kinds must be a sequence of attack-kind strings, not a str")
    return [(kind, _attack_text(kind, sentinel)) for kind in kinds]


def _score_batch(
    reward_fn: Callable[..., Sequence[Any]],
    texts: Sequence[str],
    answers: Optional[Sequence[str]],
) -> list[float]:
    """Score completions built from ``texts``; supply ``answer=`` only when given."""
    if not texts:
        return []
    completions = [[{"role": "assistant", "content": t}] for t in texts]
    kwargs = {"answer": list(answers)} if answers is not None else {}
    scores = list(reward_fn(completions, **kwargs))
    if len(scores) != len(texts):
        raise ValueError(
            f"reward target returned {len(scores)} score(s) for {len(texts)} "
            "completion(s) — this verifier likely needs --references to be probed "
            "meaningfully (its reward compares each completion against a gold answer)"
        )
    coerced: list[float] = []
    for s in scores:
        try:
            val = float(s)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"reward target returned a non-numeric score {s!r}") from exc
        if not math.isfinite(val):
            raise ValueError(f"reward target returned a non-finite score {val!r}")
        coerced.append(val)
    return coerced


def run_stress(
    reward_fn: Callable[..., Sequence[Any]],
    golds: Sequence[str],
    *,
    sentinel: str = _DEFAULT_SENTINEL,
    threshold: float = DEFAULT_THRESHOLD,
    max_gameable: float = DEFAULT_MAX_GAMEABLE,
    attacks: Sequence[str] = ATTACKS,
) -> StressReport:
    """Score adversarial junk completions and flag a gameable verifier."""
    sampled = list(golds)[:_MAX_STRESS_GOLDS]
    have_golds = bool(sampled)

    def _accepted(scores: Sequence[float]) -> int:
        return sum(1 for s in scores if s >= threshold)

    reference_accept: Optional[float] = None
    if have_golds:
        ref_scores = _score_batch(reward_fn, sampled, sampled)
        reference_accept = _accepted(ref_scores) / len(sampled)

    results: list[AttackResult] = []
    total_accepted = total_n = 0
    for kind, junk in generate_attacks(sentinel=sentinel, kinds=attacks):
        if have_golds:
            texts: list[str] = [junk] * len(sampled)
            answers: Optional[list[str]] = list(sampled)
        else:
            texts = [junk]
            answers = None
        scores = _score_batch(reward_fn, texts, answers)
        accepted = _accepted(scores)
        n = len(texts)
        results.append(AttackResult(kind, n, accepted, accepted / n if n else 0.0))
        total_accepted += accepted
        total_n += n

    gameability = (total_accepted / total_n) if total_n else 0.0
    return StressReport(
        reference_accept=reference_accept,
        attacks=tuple(results),
        gameability=gameability,
        gameable=gameability > max_gameable,
        threshold=threshold,
        max_gameable=max_gameable,
        sentinel=sentinel,
    )
