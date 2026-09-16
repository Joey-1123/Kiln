"""Tool-calling protocol: prompt formatting and output parsing.

The backends are a plain-text interface; tool dispatch is layered on top
with two conventions the prompt teaches the model:

* **Marker form** — the assistant opens with ``<|function_call|>`` then a
  JSON object/array naming the functions to invoke.
* **Strict form** — the assistant emits a bare JSON object or array (no
  marker) matching the function-calling instruction block.

``parse_tool_calls`` accepts both forms and returns OpenAI-shaped
``tool_calls`` entries (``id``, ``type``, ``function.name``,
``function.arguments`` as a JSON string) or ``None`` when the output is
ordinary text. Parsing happens in the engine, so every backend that can
produce text inherits tool dispatch for free.
"""

from __future__ import annotations

import json
import re
import uuid

from kiln.engine.messages import ToolDefinition

_FUNCTION_CALL_MARKER = "<|function_call|>"
_MARKER_RE = re.compile(
    r"^\s*<\|function_call\|>\s*(?:```(?:json)?\s*)?(.*?)(?:\s*```)?\s*$",
    re.DOTALL,
)


def format_tools_prompt(tools: tuple[ToolDefinition, ...]) -> str:
    """Build the tool block appended to the chat prompt.

    Lists the available functions as JSON and teaches the calling
    convention (marker + JSON object, or an array for parallel calls).
    """
    definitions = [_tool_body(t) for t in tools]
    rules = (
        "To call one of the available functions, start your response with "
        "`<|function_call|>` followed by exactly one JSON object:\n"
        '{"name": "function_name", "arguments": {"arg": "value"}}\n'
        "To call several functions at once, put an array of such objects after the "
        "marker. If you have nothing to call, answer normally."
    )
    return (
        "<|available_functions|>\n"
        + json.dumps(definitions, indent=2, ensure_ascii=False)
        + "\n<|function_calling_rules|>\n"
        + rules
        + "\n"
    )


def _tool_body(tool: ToolDefinition) -> dict:
    fn = tool.function if isinstance(tool.function, dict) else {}
    return {
        "name": fn.get("name", ""),
        "description": fn.get("description", ""),
        "parameters": fn.get("parameters") or fn.get("input_schema") or {
            "type": "object",
            "properties": {},
        },
    }


def parse_tool_calls(text: str) -> list[dict] | None:
    """Parse model output into OpenAI-shaped tool_calls, or None.

    Accepts the marker form (``<|function_call|>`` prefix) and the strict
    JSON-object/array form. Returns ``None`` for ordinary text or malformed
    output, so a normal answer is never mislabelled as a tool call.
    """
    stripped = text.strip()
    if not stripped:
        return None

    payload: str | None = None
    if _FUNCTION_CALL_MARKER in stripped:
        m = _MARKER_RE.match(stripped)
        if m:
            payload = m.group(1).strip()
    elif stripped.startswith(("{", "[")):
        payload = stripped

    if payload is None:
        return None

    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None

    items = obj if isinstance(obj, list) else [obj]
    calls: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        name = item.get("name")
        if not isinstance(name, str) or not name:
            return None
        arguments = item.get("arguments", {})
        calls.append({
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False)
                if isinstance(arguments, (dict, list))
                else str(arguments),
            },
        })
    return calls or None
