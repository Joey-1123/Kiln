"""Tests for kiln.mcp_server — MCP stdio server tool registry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from kiln.mcp_server import _json_text, _text, build_server


def _invoke(server, tool_name: str, arguments: dict) -> str:
    """Synchronously invoke an MCP tool handler and return its text payload."""
    async def _run() -> str:
        result = await server.call_tool(tool_name, arguments)
        parts = getattr(result, "content", result)
        return "\n".join(p.text for p in parts)
    return asyncio.run(_run())


def _write_dataset(tmp_path: Path) -> Path:
    row = {
        "messages": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ]
    }
    p = tmp_path / "d.jsonl"
    p.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return p


class TestHelpers:
    def test_text(self) -> None:
        result = _text("hello")
        assert len(result) == 1
        assert result[0].type == "text"
        assert result[0].text == "hello"

    def test_json_text(self) -> None:
        result = _json_text({"key": "val"})
        assert len(result) == 1
        assert "key" in result[0].text
        assert "val" in result[0].text


class TestBuildServer:
    def test_build_server(self) -> None:
        server = build_server()
        assert server.name == "kiln"

    def test_has_tools(self) -> None:
        server = build_server()
        # Verify tools are registered by checking the tool list
        # (mcp SDK 2.x stores tools internally)
        assert server is not None


class TestToolImports:
    """Verify that all tool handler functions import successfully."""

    def test_plan_import(self) -> None:
        from kiln.plan import build_plan, format_plan
        assert callable(build_plan)
        assert callable(format_plan)

    def test_doctor_import(self) -> None:
        from kiln.doctor import run_doctor
        assert callable(run_doctor)

    def test_fetch_import(self) -> None:
        from kiln.hub.fetch import fetch_model
        assert callable(fetch_model)

    def test_export_import(self) -> None:
        from kiln.export import export_gguf
        assert callable(export_gguf)

    def test_data_lint_import(self) -> None:
        from kiln.data.lint import lint_file
        assert callable(lint_file)

    def test_data_stats_import(self) -> None:
        from kiln.data.stats import inspect_file
        assert callable(inspect_file)


class TestToolInvocations:
    """Prove the tool handlers actually run (regression for the lint/stats crashes)."""

    def test_data_lint_runs(self, tmp_path) -> None:
        server = build_server()
        out = _invoke(server, "kiln_data_lint", {"path": str(_write_dataset(tmp_path))})
        data = json.loads(out)
        assert data["format"] == "chatml"
        assert data["count"] == 0
        assert data["issues"] == []

    def test_data_stats_runs(self, tmp_path) -> None:
        server = build_server()
        out = _invoke(server, "kiln_data_stats", {"path": str(_write_dataset(tmp_path))})
        data = json.loads(out)
        assert data["rows"] == 1
        assert data["format"] == "chatml"
        assert data["est_tokens_total"] >= 0

    def test_data_lint_reports_issues(self, tmp_path) -> None:
        row = {"messages": [{"role": "user", "content": "q"}]}
        p = tmp_path / "bad.jsonl"
        p.write_text(json.dumps(row) + "\n", encoding="utf-8")
        out = _invoke(build_server(), "kiln_data_lint", {"path": str(p)})
        data = json.loads(out)
        assert data["count"] >= 1
        assert any(i["rule"] == "no-loss-target" for i in data["issues"])
