"""Tests for reward_synth — reward-verifier synthesis."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from kiln.fish.utils.reward_synth import (
    DEFAULT_NUMERIC_TOLERANCE,
    CalibrationReport,
    NumericSpec,
    SynthResult,
    ToolCallSpec,
    calibrate,
    detect_kind,
    extract_golds,
    induce_json_schema,
    induce_numeric,
    induce_regex,
    induce_tool_call,
    perturb_negatives,
    synthesize,
)


def _row(text: str) -> dict[str, Any]:
    return {"messages": [{"role": "assistant", "content": text}]}


def _row_field(text: str, field: str = "answer") -> dict[str, Any]:
    return {field: text}


def _always_one(completions, **kw):
    return [1.0] * len(completions)


def _score_golds(completions, **kw):
    answers = kw.get("answer", [])
    return [
        1.0 if c[-1]["content"].strip() == str(a).strip() else 0.0
        for c, a in zip(completions, answers)
    ]


# ---------------------------------------------------------------------------
# extract_golds
# ---------------------------------------------------------------------------

class TestExtractGolds:
    def test_field_extraction(self):
        rows = [_row_field("42"), _row_field("99")]
        assert extract_golds(rows, field="answer") == ["42", "99"]

    def test_chat_messages(self):
        rows = [_row("hello")]
        assert extract_golds(rows) == ["hello"]

    def test_missing_field_returns_none_skipped(self):
        rows = [{"other": "data"}]
        with pytest.raises(ValueError, match="no gold outputs found"):
            extract_golds(rows)

    def test_dict_value_stringified(self):
        rows = [{"answer": {"key": "val"}}]
        assert extract_golds(rows) == [json.dumps({"key": "val"})]

    def test_max_rows_cap(self):
        with pytest.raises(ValueError, match="rows exceed cap"):
            extract_golds([{}] * 1_000_001)

    def test_bad_type_raises(self):
        with pytest.raises(TypeError):
            extract_golds("not a list")


# ---------------------------------------------------------------------------
# detect_kind
# ---------------------------------------------------------------------------

class TestDetectKind:
    def test_numeric_integers(self):
        assert detect_kind(["1", "2", "3"]) == "numeric"

    def test_numeric_floats(self):
        assert detect_kind(["1.5", "2.7", "3.14"]) == "numeric"

    def test_json_schema(self):
        golds = [
            json.dumps({"name": "x", "score": 5}),
            json.dumps({"name": "y", "score": 10}),
        ]
        assert detect_kind(golds) == "json_schema"

    def test_tool_call(self):
        golds = [
            json.dumps({"name": "search", "arguments": {"q": "foo"}}),
            json.dumps({"name": "search", "arguments": {"q": "bar"}}),
        ]
        assert detect_kind(golds) == "tool_call"

    def test_regex(self):
        golds = ["abc", "def", "ghi"]
        assert detect_kind(golds) == "regex"

    def test_mixed_returns_none(self):
        assert detect_kind(["hello", "123", '{"a": 1}']) is None

    def test_empty_returns_none(self):
        assert detect_kind([]) is None

    def test_single_numeric(self):
        assert detect_kind(["42"]) == "numeric"


# ---------------------------------------------------------------------------
# induce_numeric
# ---------------------------------------------------------------------------

class TestInduceNumeric:
    def test_integer_spec(self):
        spec = induce_numeric(["1", "2", "3"])
        assert spec.is_float is False
        assert spec.tolerance == 0.0

    def test_float_spec(self):
        spec = induce_numeric(["1.5", "2.7"])
        assert spec.is_float is True
        assert spec.tolerance == DEFAULT_NUMERIC_TOLERANCE

    def test_custom_tolerance(self):
        spec = induce_numeric(["1.5"], tolerance=0.1)
        assert spec.tolerance == 0.1

    def test_negative_tolerance_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            induce_numeric(["1"], tolerance=-1.0)

    def test_non_numeric_raises(self):
        with pytest.raises(ValueError, match="not numeric"):
            induce_numeric(["hello", "world"])


# ---------------------------------------------------------------------------
# induce_json_schema
# ---------------------------------------------------------------------------

class TestInduceJsonSchema:
    def test_object_schema(self):
        golds = [
            json.dumps({"name": "x", "score": 5}),
            json.dumps({"name": "y", "score": 10}),
        ]
        schema = induce_json_schema(golds)
        assert schema["type"] == "object"
        assert set(schema["required"]) == {"name", "score"}

    def test_array_schema(self):
        golds = [
            json.dumps([1, 2, 3]),
            json.dumps([4, 5, 6]),
        ]
        schema = induce_json_schema(golds)
        assert schema["type"] == "array"

    def test_mixed_raises(self):
        with pytest.raises(ValueError, match="mix JSON"):
            induce_json_schema([json.dumps({"a": 1}), json.dumps([1, 2])])

    def test_no_json_raises(self):
        with pytest.raises(ValueError, match="no JSON"):
            induce_json_schema(["plain text", "more text"])


# ---------------------------------------------------------------------------
# induce_tool_call
# ---------------------------------------------------------------------------

class TestInduceToolCall:
    def test_basic(self):
        golds = [
            json.dumps({"name": "search", "arguments": {"q": "foo"}}),
            json.dumps({"name": "search", "arguments": {"q": "bar", "limit": 5}}),
        ]
        spec = induce_tool_call(golds)
        assert isinstance(spec, ToolCallSpec)
        assert "search" in spec.tools
        assert "q" in spec.tools["search"]["required"]
        assert "limit" in spec.tools["search"]["allowed"]

    def test_multiple_tools(self):
        golds = [
            json.dumps({"name": "search", "arguments": {"q": "x"}}),
            json.dumps({"name": "translate", "arguments": {"text": "y"}}),
        ]
        spec = induce_tool_call(golds)
        assert "search" in spec.tools
        assert "translate" in spec.tools

    def test_no_tool_calls_raises(self):
        with pytest.raises(ValueError, match="no tool-call"):
            induce_tool_call(["plain text"])

    def test_names_property(self):
        spec = ToolCallSpec(
            tools={
                "b": {"required": (), "allowed": ("x",)},
                "a": {"required": (), "allowed": ("y",)},
            }
        )
        assert spec.names == ("a", "b")

    def test_arg_keys_property(self):
        spec = ToolCallSpec(
            tools={"t": {"required": (), "allowed": ("x", "y")}}
        )
        assert spec.arg_keys == ("x", "y")


# ---------------------------------------------------------------------------
# induce_regex
# ---------------------------------------------------------------------------

class TestInduceRegex:
    def test_all_same_length(self):
        pattern = induce_regex(["abc", "def", "ghi"])
        assert pattern is not None
        assert re.compile(pattern).fullmatch("abc")

    def test_different_lengths_returns_none(self):
        assert induce_regex(["ab", "abc"]) is None

    def test_single_returns_none(self):
        assert induce_regex(["abc"]) is None

    def test_digits(self):
        pattern = induce_regex(["123", "456", "789"])
        assert pattern is not None
        assert re.compile(pattern).fullmatch("000")

    def test_empty_returns_none(self):
        assert induce_regex([]) is None


# ---------------------------------------------------------------------------
# perturb_negatives
# ---------------------------------------------------------------------------

class TestPerturbNegatives:
    def test_numeric(self):
        negatives = perturb_negatives(["42"], "numeric")
        assert len(negatives) >= 2
        assert "10041.0" in negatives

    def test_json_schema(self):
        negatives = perturb_negatives(['{"a":1}'], "json_schema")
        assert len(negatives) >= 2

    def test_tool_call(self):
        golds = [json.dumps({"name": "search", "arguments": {"q": "x"}})]
        negatives = perturb_negatives(golds, "tool_call")
        assert len(negatives) >= 3

    def test_regex(self):
        negatives = perturb_negatives(["abc"], "regex")
        assert len(negatives) >= 2
        assert any("ZZZ_definitely_wrong" in n for n in negatives)

    def test_empty_always_added(self):
        negatives = perturb_negatives(["1"], "numeric")
        assert "" in negatives

    def test_unknown_kind_raises(self):
        with pytest.raises(ValueError, match="unknown kind"):
            perturb_negatives(["x"], "bogus")


# ---------------------------------------------------------------------------
# calibrate
# ---------------------------------------------------------------------------

class TestCalibrate:
    def test_cheat_verifier(self):
        report = calibrate(_always_one, ["g1", "g2"], ["n1", "n2"])
        assert isinstance(report, CalibrationReport)
        assert report.pos_accept == 1.0
        assert report.neg_accept == 1.0
        assert report.discrimination == 0.0
        assert report.refused is True

    def test_strict_verifier(self):
        report = calibrate(_score_golds, ["g1", "g2"], ["n1", "n2"])
        assert report.pos_accept == 1.0
        assert report.neg_accept == 0.0
        assert report.discrimination == 1.0
        assert report.refused is False

    def test_custom_min_discrimination(self):
        report = calibrate(
            _score_golds, ["g1"], ["n1"],
            min_discrimination=0.1,
        )
        assert report.refused is False

    def test_empty_negatives(self):
        report = calibrate(_score_golds, ["g1", "g2"], [])
        assert report.pos_accept == 1.0
        assert report.neg_accept == 0.0
        assert report.refused is False


# ---------------------------------------------------------------------------
# synthesize
# ---------------------------------------------------------------------------

class TestSynthesize:
    def test_auto_numeric(self):
        rows = [_row_field("42"), _row_field("99")]
        result = synthesize(rows, field="answer")
        assert isinstance(result, SynthResult)
        assert result.kind == "numeric"
        assert "reward_fn" in result.source

    def test_explicit_kind(self):
        rows = [_row_field("abc"), _row_field("def")]
        result = synthesize(rows, field="answer", kind="regex")
        assert result.kind == "regex"

    def test_auto_fail(self):
        rows = [_row_field("abc"), _row_field("def"), _row_field("ghi")]
        result = synthesize(rows, field="answer", kind="regex")
        assert result.kind == "regex"

    def test_bad_kind_raises(self):
        with pytest.raises(ValueError, match="unknown kind"):
            synthesize([_row_field("1")], field="answer", kind="bogus")

    def test_tool_call_synth(self):
        rows = [_row(json.dumps({"name": "go", "arguments": {"x": 1}}))]
        result = synthesize(rows, kind="tool_call")
        assert result.kind == "tool_call"

    def test_json_synth(self):
        rows = [_row(json.dumps({"a": 1}))]
        result = synthesize(rows, kind="json_schema")
        assert result.kind == "json_schema"


# ---------------------------------------------------------------------------
# render_verifier_py (integration)
# ---------------------------------------------------------------------------

class TestRenderVerifierPy:
    def test_numeric_render(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        spec = NumericSpec(is_float=False, tolerance=0.0)
        source = render_verifier_py(
            "numeric", spec,
            meta={"n_refs": 5, "rel_hint": "reward.py"},
        )
        assert "_TOLERANCE = 0.0" in source
        assert "reward_fn(completions" in source

    def test_json_schema_render(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        source = render_verifier_py(
            "json_schema", {"type": "object"},
            meta={"n_refs": 3, "rel_hint": "reward.py"},
        )
        assert "_SCHEMA = " in source

    def test_regex_render(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        source = render_verifier_py(
            "regex", r"^[a-z]+$",
            meta={"n_refs": 4, "rel_hint": "reward.py"},
        )
        assert "_PATTERN = " in source

    def test_tool_call_render(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        spec = ToolCallSpec(
            tools={"go": {"required": ("x",), "allowed": ("x", "y")}}
        )
        source = render_verifier_py(
            "tool_call", spec,
            meta={"n_refs": 2, "rel_hint": "reward.py"},
        )
        assert "_TOOLS = " in source

    def test_unknown_kind_raises(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        with pytest.raises(ValueError, match="unknown verifier kind"):
            render_verifier_py("bogus", None, meta={})

    def test_bad_spec_type_raises(self):
        from kiln.fish.utils.reward_synth import render_verifier_py

        with pytest.raises(TypeError):
            render_verifier_py("numeric", "not-a-spec", meta={})
