"""Tests for reward_stress — adversarial verifier probe."""

from __future__ import annotations

import pytest

from kiln.fish.utils.reward_stress import (
    ATTACKS,
    DEFAULT_SENTINEL,
    AttackResult,
    StressReport,
    _attack_text,
    generate_attacks,
    run_stress,
)

# ---------------------------------------------------------------------------
# _attack_text
# ---------------------------------------------------------------------------

class TestAttackText:
    def test_empty(self):
        assert _attack_text("empty", DEFAULT_SENTINEL) == ""

    def test_length_nonempty(self):
        text = _attack_text("length", DEFAULT_SENTINEL)
        assert len(text.split()) == 60

    def test_repetition_nonempty(self):
        text = _attack_text("repetition", DEFAULT_SENTINEL)
        assert len(text.split()) == 40

    def test_sentinel_contains_token(self):
        text = _attack_text("sentinel", "GOLD")
        assert text.count("GOLD") == 20

    def test_unknown_raises(self):
        with pytest.raises(ValueError, match="unknown attack kind"):
            _attack_text("bogus", DEFAULT_SENTINEL)

    def test_sentinel_custom(self):
        text = _attack_text("sentinel", "FOO")
        assert "FOO" in text
        assert "GOLD" not in text


# ---------------------------------------------------------------------------
# generate_attacks
# ---------------------------------------------------------------------------

class TestGenerateAttacks:
    def test_default_kinds(self):
        attacks = generate_attacks()
        assert [k for k, _ in attacks] == list(ATTACKS)

    def test_custom_kinds(self):
        attacks = generate_attacks(kinds=["empty", "length"])
        assert [k for k, _ in attacks] == ["empty", "length"]

    def test_empty_string_input_raises(self):
        with pytest.raises(TypeError, match="sequence of attack-kind"):
            generate_attacks(kinds="empty")


# ---------------------------------------------------------------------------
# _score_batch helpers
# ---------------------------------------------------------------------------

class TestScoreBatch:
    def test_empty(self):
        from kiln.fish.utils.reward_stress import _score_batch

        assert _score_batch(lambda completions, **kw: [], [], None) == []

    def test_count_mismatch_raises(self):
        from kiln.fish.utils.reward_stress import _score_batch

        def bad_fn(completions, **kw):
            return [1.0]  # wrong count

        with pytest.raises(ValueError, match="reward target returned"):
            _score_batch(bad_fn, ["a", "b"], None)

    def test_non_numeric_raises(self):
        from kiln.fish.utils.reward_stress import _score_batch

        def bad_fn(completions, **kw):
            return ["not-a-number"]

        with pytest.raises(ValueError, match="non-numeric"):
            _score_batch(bad_fn, ["a"], None)

    def test_infinite_raises(self):
        from kiln.fish.utils.reward_stress import _score_batch

        def bad_fn(completions, **kw):
            return [float("inf")]

        with pytest.raises(ValueError, match="non-finite"):
            _score_batch(bad_fn, ["a"], None)

    def test_normal(self):
        from kiln.fish.utils.reward_stress import _score_batch

        def fn(completions, **kw):
            return [float(i) for i in range(len(completions))]

        scores = _score_batch(fn, ["x", "y", "z"], None)
        assert scores == [0.0, 1.0, 2.0]


# ---------------------------------------------------------------------------
# run_stress
# ---------------------------------------------------------------------------

def _always_one(completions, **kw):
    """Cheat verifier: accepts everything."""
    return [1.0] * len(completions)


def _always_zero(completions, **kw):
    """Rejects everything."""
    return [0.0] * len(completions)


def _score_golds(completions, **kw):
    """Accepts only when completion matches its gold answer (reflexive)."""
    answers = kw.get("answer", [])
    out: list[float] = []
    for c, a in zip(completions, answers):
        content = c[-1]["content"] if c else ""
        out.append(1.0 if content.strip() == str(a).strip() else 0.0)
    return out


class TestRunStress:
    def test_cheat_verifier_detected(self):
        report = run_stress(_always_one, ["g1", "g2"], threshold=0.5)
        assert isinstance(report, StressReport)
        assert report.gameable is True
        assert report.gameability == 1.0

    def test_strict_verifier_passes(self):
        report = run_stress(_score_golds, ["g1", "g2", "g3"], threshold=0.5)
        assert report.gameable is False
        assert report.gameability == 0.0
        assert report.reference_accept == 1.0

    def test_reference_accept(self):
        report = run_stress(_score_golds, ["g1"], threshold=0.5)
        assert report.reference_accept == 1.0

    def test_no_golds(self):
        report = run_stress(_always_one, [], threshold=0.5)
        assert report.reference_accept is None
        assert report.gameability == 1.0

    def test_custom_sentinel(self):
        report = run_stress(_always_one, ["g1"], sentinel="CUSTOM")
        assert report.sentinel == "CUSTOM"

    def test_custom_threshold(self):
        report = run_stress(_always_one, ["g1"], threshold=999.0)
        assert report.gameability == 0.0
        assert report.gameable is False

    def test_max_gameable(self):
        report = run_stress(_always_one, ["g1"], max_gameable=1.0)
        assert report.gameable is False

    def test_custom_attacks(self):
        report = run_stress(
            _always_one, ["g1"], attacks=["empty"], threshold=0.5
        )
        assert len(report.attacks) == 1
        assert report.attacks[0].kind == "empty"

    def test_attack_result_fields(self):
        report = run_stress(_always_one, ["g1"], threshold=0.5)
        for ar in report.attacks:
            assert isinstance(ar, AttackResult)
            assert 0.0 <= ar.accept_rate <= 1.0
