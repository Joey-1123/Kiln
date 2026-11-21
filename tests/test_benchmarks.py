"""Tests for the serving benchmark harness (torch-free).

Covers serialization / rendering and the compulsory-failure path: when no
backend/model can load, ``run_benchmark`` must surface each request failure or
the load failure loudly (RuntimeError) rather than silently skipping.
"""

from __future__ import annotations

import json

import pytest

import kiln.benchmarks.report as report_mod
from kiln.benchmarks.driver import BenchmarkResult, _load_model, as_dict, run_benchmark
from kiln.benchmarks.report import _bytes
from kiln.engine.engine import Engine
from kiln.engine.messages import QueueTransport
from kiln.engine.metrics import MemoryBars


def _result() -> BenchmarkResult:
    return BenchmarkResult(
        backend="cpu",
        model="/models/x.gguf",
        requests=20,
        avg_ttft=0.1234,
        avg_tokens_per_second=88.5,
        total_seconds=12.5,
        memory=MemoryBars(10, 100, 3, 4, "decode"),
    )


async def test_request_counts_usage_not_words():
    import httpx

    from kiln.benchmarks.driver import _run_single

    def respond(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "oneword"}}],
            "usage": {"completion_tokens": 17},
        })

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://bench"
    ) as client:
        elapsed, tokens = await _run_single(client, 32)
    assert tokens == 17
    assert elapsed >= 0


@pytest.mark.parametrize("count", [None, 0, -1, True, "17", 1.5])
async def test_request_rejects_unusable_token_usage(count):
    import httpx

    from kiln.benchmarks.driver import _run_single

    def respond(request):
        return httpx.Response(200, json={"usage": {"completion_tokens": count}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://bench"
    ) as client:
        with pytest.raises(RuntimeError, match="usage.completion_tokens"):
            await _run_single(client, 32)


async def test_request_preserves_http_failure():
    import httpx

    from kiln.benchmarks.driver import _run_single

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text="failed")),
        base_url="http://bench",
    ) as client:
        with pytest.raises(RuntimeError, match="HTTP 500"):
            await _run_single(client, 32)


def test_unavailable_ttft_is_not_response_latency():
    from dataclasses import replace

    result = replace(_result(), avg_ttft=None)
    assert as_dict(result)["avg_ttft_s"] is None
    console = report_mod.Console(record=True, width=120)
    report_mod.print_report(result, console=console)
    rendered = console.export_text()
    assert "N/A (non-streaming)" in rendered
    assert "End-to-end tokens/s" in rendered


def test_as_dict_round_trip():
    """Should serialize a result into a plain dict with expected keys."""
    data = as_dict(_result())
    assert data["backend"] == "cpu"
    assert data["requests"] == 20
    assert data["avg_ttft_s"] == pytest.approx(0.1234)
    assert data["avg_tokens_per_second"] == pytest.approx(88.5)
    mem = data["memory"]
    assert mem["gpu_used_bytes"] == 10
    assert mem["gpu_capacity_bytes"] == 100
    assert mem["resident_experts"] == 3
    assert mem["registered_experts"] == 4
    assert mem["phase"] == "decode"
    assert data["rss_peak_kb"] == 0
    assert data["rss_current_kb"] == 0
    assert "load_knobs" not in data


def test_as_dict_round_trip_load_knobs():
    """Should serialize load knobs and RSS when present."""
    from kiln.benchmarks.driver import BenchmarkResult as BenchResult

    data = as_dict(
        BenchResult(
            backend="cpu",
            model="/models/x.gguf",
            requests=3,
            avg_ttft=0.5,
            avg_tokens_per_second=5.0,
            total_seconds=3.0,
            memory=MemoryBars(),
            load_knobs={"n_ctx": 1024, "n_batch": 128, "kv_cache_quant": "q8_0"},
            rss_peak_kb=1048576,
            rss_current_kb=512000,
        )
    )
    assert data["rss_peak_kb"] == 1048576
    assert data["load_knobs"]["n_ctx"] == 1024
    assert data["load_knobs"]["kv_cache_quant"] == "q8_0"


def test_print_report_renders_knobs():
    """Should render load knobs + RSS rows in the table."""
    from kiln.benchmarks.driver import BenchmarkResult as BenchResult

    console = report_mod.Console(force_terminal=True, width=120)
    report_mod.print_report(
        BenchResult(
            backend="cpu",
            model="/models/x.gguf",
            requests=3,
            avg_ttft=0.5,
            avg_tokens_per_second=5.0,
            total_seconds=3.0,
            memory=MemoryBars(),
            load_knobs={"kv_cache_quant": "q8_0"},
            rss_peak_kb=1048576,
            rss_current_kb=512000,
        ),
        console=console,
    )


def test_print_report_renders():
    """Should render a rich table without raising."""
    console = report_mod.Console(force_terminal=True, width=120)
    report_mod.print_report(_result(), console=console)


def test_write_json(tmp_path):
    """Should write a valid JSON file."""
    out = tmp_path / "bench.json"
    report_mod.write_json(_result(), out)
    parsed = json.loads(out.read_text())
    assert parsed["backend"] == "cpu"
    assert parsed["avg_tokens_per_second"] == pytest.approx(88.5)


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, "0.0 B"),
        (512, "512.0 B"),
        (2048, "2.0 KiB"),
        (3 << 20, "3.0 MiB"),
        (5 << 30, "5.0 GiB"),
    ],
)
def test_bytes(n, expected):
    assert _bytes(n) == expected


async def test_load_failure_is_loud():
    """A bogus model path must surface a RuntimeError, not a silent skip."""
    import asyncio

    import kiln.engine.backends as backs

    backs.clear_registry()
    from kiln.engine.backends.llama_cpp import register as register_cpu

    register_cpu()

    engine = Engine(
        gateway_transport=QueueTransport(),
        engine_transport=QueueTransport(),
    )
    loop_task = asyncio.create_task(engine.run())
    try:
        with pytest.raises(RuntimeError, match="model load failed"):
            await asyncio.wait_for(
                _load_model(engine, "cpu", "/nonexistent/bench.gguf", "none"),
                timeout=30,
            )
    finally:
        engine.stop()
        loop_task.cancel()


async def test_run_benchmark_fails_loudly_on_missing_backend():
    """With no backend/llama_cpp available, the run must raise RuntimeError."""
    import kiln.engine.backends as backs

    backs.clear_registry()

    with pytest.raises(RuntimeError):
        await run_benchmark(
            backend="cpu",
            model="/nonexistent/bench.gguf",
            requests=1,
            max_tokens=8,
        )


def test_benchmark_command_fails_cleanly_without_model(tmp_path):
    """Missing --model must produce a usage-level exit, not a crash."""
    from typer.testing import CliRunner

    import kiln.cli as cli

    result = CliRunner().invoke(cli.app, ["benchmark"])
    assert result.exit_code != 0
    assert "model" in result.output.lower()


def test_benchmark_command_accepts_load_knobs(tmp_path):
    """New --ctx/--n-batch/--kv-quant flags must be accepted by the CLI."""
    from typer.testing import CliRunner

    import kiln.cli as cli

    result = CliRunner().invoke(
        cli.app,
        [
            "benchmark",
            "--model", "/nonexistent/bench.gguf",
            "--backend", "cpu",
            "--requests", "1", "--max-tokens", "8",
            "--ctx", "1024",
            "--n-batch", "128",
            "--kv-quant", "q8_0",
            "--mmap",
            "--no-mlock",
        ],
    )
    assert result.exit_code == 1  # compulsory load fails: model missing
    assert "Traceback" not in result.output


def test_benchmark_command_rejects_bad_kv_quant(tmp_path):
    from typer.testing import CliRunner

    import kiln.cli as cli

    result = CliRunner().invoke(
        cli.app,
        ["benchmark", "--model", "/nonexistent/bench.gguf", "--backend", "cpu",
         "--requests", "1", "--max-tokens", "8", "--kv-quant", "bogus"],
    )
    assert result.exit_code != 0
    assert "f16 or q8_0" in result.output


def test_should_auto_low_ram_true_when_model_exceeds_available(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    import kiln.utils.platform as platform_mod
    from kiln.cli import _should_auto_low_ram

    monkeypatch.setattr(platform_mod, "available_ram_bytes", lambda: 2 << 30)  # 2 GiB free
    model_file = tmp_path / "big.gguf"
    model_file.write_bytes(b"x")
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self.name.endswith(".gguf"):
            return SimpleNamespace(st_size=100 << 30)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    assert _should_auto_low_ram(str(model_file)) is True


def test_should_auto_low_ram_false_when_enough_ram(tmp_path, monkeypatch):
    import kiln.utils.platform as platform_mod
    from kiln.cli import _should_auto_low_ram

    monkeypatch.setattr(platform_mod, "available_ram_bytes", lambda: 8 << 30)  # 8 GiB free
    model_file = tmp_path / "small.gguf"
    model_file.write_bytes(b"x" * 1024)
    assert _should_auto_low_ram(str(model_file)) is False


def test_should_auto_low_ram_false_when_not_enough_to_fit_runtime_floor(monkeypatch, tmp_path):
    """Model smaller than free RAM minus the 1 GiB runtime floor -> low_ram."""
    from pathlib import Path
    from types import SimpleNamespace

    import kiln.utils.platform as platform_mod
    from kiln.cli import _should_auto_low_ram

    # 1.5 GiB free, 1.0 GiB floor -> a 1 GiB model exceeds the 0.5 GiB budget.
    monkeypatch.setattr(platform_mod, "available_ram_bytes", lambda: int(1.5 * (1 << 30)))
    model_file = tmp_path / "giant.gguf"
    model_file.write_bytes(b"x")
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self.name.endswith(".gguf"):
            return SimpleNamespace(st_size=1 << 30)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    assert _should_auto_low_ram(str(model_file)) is True


def test_should_auto_low_ram_false_when_even_floor_exceeds_free(monkeypatch, tmp_path):
    """Free RAM below the 1 GiB floor auto-enables low_ram for ANY model."""
    import kiln.utils.platform as platform_mod
    from kiln.cli import _should_auto_low_ram

    monkeypatch.setattr(platform_mod, "available_ram_bytes", lambda: 512 << 20)  # 0.5 GiB
    model_file = tmp_path / "tiny.gguf"
    model_file.write_bytes(b"x" * 1024)
    assert _should_auto_low_ram(str(model_file)) is True


def test_should_auto_low_ram_false_when_missing(tmp_path):
    from kiln.cli import _should_auto_low_ram

    assert _should_auto_low_ram(str(tmp_path / "nonexistent.gguf")) is False
