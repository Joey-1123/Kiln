"""Machine-readable CLI output must stay parseable JSON."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from kiln.cli import app

runner = CliRunner()


def test_doctor_json_is_parseable() -> None:
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert "status" in payload


def test_plan_json_is_parseable() -> None:
    result = runner.invoke(app, ["plan", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert "backend" in payload
    assert "reasoning" in payload
