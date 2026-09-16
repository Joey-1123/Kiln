"""Tests for engine.tool_calls — prompt formatting and output parsing."""

import json

import pytest

from kiln.engine.messages import ToolDefinition
from kiln.engine.tool_calls import format_tools_prompt, parse_tool_calls


def _tool(name: str, description: str = "", parameters: dict | None = None) -> ToolDefinition:
    return ToolDefinition(function={
        "name": name,
        "description": description,
        "parameters": parameters or {"type": "object", "properties": {}},
    })


class TestFormatToolsPrompt:
    def test_lists_function(self):
        prompt = format_tools_prompt((_tool("get_weather", "Current weather", {
            "type": "object",
            "properties": {"city": {"type": "string"}},
        }),))
        assert "get_weather" in prompt
        assert "<|available_functions|>" in prompt
        assert "Current weather" in prompt
        assert "<|function_call|>" in prompt

    def test_multiple_tools_all_present(self):
        prompt = format_tools_prompt((_tool("a"), _tool("b")))
        assert "a" in prompt
        assert "b" in prompt

    def test_empty_tools_is_empty_section(self):
        prompt = format_tools_prompt(())
        assert "<|available_functions|>" in prompt
        assert "[]" in prompt


class TestParseToolCalls:
    def test_marker_single_call(self):
        out = '{"name": "get_weather", "arguments": {"city": "Paris"}}'
        calls = parse_tool_calls(f"<|function_call|>\n{out}")
        assert calls is not None
        assert len(calls) == 1
        assert calls[0]["type"] == "function"
        assert calls[0]["function"]["name"] == "get_weather"
        args = json.loads(calls[0]["function"]["arguments"])
        assert args == {"city": "Paris"}

    def test_marker_multiple_calls(self):
        out = (
            '[{"name": "a", "arguments": {"x": 1}}, '
            '{"name": "b", "arguments": {"y": 2}}]'
        )
        calls = parse_tool_calls(f"<|function_call|>\n{out}")
        assert calls is not None
        assert [c["function"]["name"] for c in calls] == ["a", "b"]

    def test_marker_within_code_fence(self):
        out = '<|function_call|>\n```json\n{"name": "f", "arguments": {"n": 0}}\n```'
        calls = parse_tool_calls(out)
        assert calls is not None
        assert calls[0]["function"]["name"] == "f"

    def test_strict_form_single(self):
        calls = parse_tool_calls('{"name": "f", "arguments": {"k": "v"}}')
        assert calls is not None
        assert calls[0]["function"]["name"] == "f"

    def test_strict_form_array(self):
        calls = parse_tool_calls('[{"name": "f"}]')
        assert calls is not None
        assert calls[0]["function"]["name"] == "f"

    def test_plain_text_is_not_a_tool_call(self):
        assert parse_tool_calls("Hello there, happy to help!") is None

    def test_bare_json_without_name_is_not_a_tool_call(self):
        assert parse_tool_calls('{"answer": 42}') is None

    def test_empty_and_whitespace(self):
        assert parse_tool_calls("") is None
        assert parse_tool_calls("   ") is None

    def test_generated_ids_are_unique(self):
        calls = parse_tool_calls(
            '<|function_call|>\n[{"name": "a"}, {"name": "b"}]'
        )
        assert calls is not None
        ids = {c["id"] for c in calls}
        assert len(ids) == 2

    def test_ids_are_openai_shaped(self):
        calls = parse_tool_calls('<|function_call|>\n{"name": "a"}')
        assert calls[0]["id"].startswith("call_")
        assert calls[0]["type"] == "function"


class TestToolParseNoFalsePositive:
    PROSE = [
        "I cannot look up the weather right now, sorry.",
        "The capital of France is Paris.",
        "```python\nprint('hi')\n```",
    ]

    @pytest.mark.parametrize("text", PROSE)
    def test_prose_returns_none(self, text):
        assert parse_tool_calls(text) is None
