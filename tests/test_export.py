"""Tests for kiln.export (GGUF export module)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from kiln.export import (
    _QUANT_PROFILES,
    GGUFResult,
    _build_llama_cpp,
    _convert_script_exists,
    _llama_quantize_exists,
    _require_tool,
    _resolve_quantize_binary,
    export_gguf,
    list_quantizations,
)
from kiln.utils.errors import KilnError
from kiln.utils.exitcodes import RUNTIME


class TestQuantizations:
    def test_list_quantizations_returns_list(self):
        result = list_quantizations()
        assert isinstance(result, list)
        assert "Q4_K_M" in result
        assert "Q5_K_M" in result
        assert "Q8_0" in result
        assert "F16" in result

    def test_quant_profiles_are_strings(self):
        for k, v in _QUANT_PROFILES.items():
            assert isinstance(k, str)
            assert isinstance(v, str)


class TestGGUFResult:
    def test_frozen_dataclass(self):
        r = GGUFResult(
            output_path="/tmp/test.gguf",
            quant="Q4_K_M",
            size_bytes=1024,
            llama_cpp_dir="/tmp/llama.cpp",
        )
        assert r.output_path == "/tmp/test.gguf"
        assert r.quant == "Q4_K_M"
        assert r.size_bytes == 1024

        with pytest.raises(AttributeError):
            r.output_path = "/other"


class TestLlamaQuantizeExists:
    def test_false_when_empty_dir(self, tmp_path):
        assert _llama_quantize_exists(tmp_path) is False

    def test_true_when_binary_present(self, tmp_path):
        (tmp_path / "llama-quantize").touch()
        assert _llama_quantize_exists(tmp_path) is True

    def test_true_when_in_build_bin(self, tmp_path):
        build_bin = tmp_path / "build" / "bin"
        build_bin.mkdir(parents=True)
        (build_bin / "llama-quantize").touch()
        assert _llama_quantize_exists(tmp_path) is True


class TestConvertScriptExists:
    def test_false_when_empty(self, tmp_path):
        assert _convert_script_exists(tmp_path) is False

    def test_true_when_present(self, tmp_path):
        (tmp_path / "convert_hf_to_gguf.py").touch()
        assert _convert_script_exists(tmp_path) is True


class TestExportGGUF:
    def test_rejects_unknown_quant(self, tmp_path):
        with pytest.raises(ValueError, match="Unknown quantization"):
            export_gguf(
                model_dir=str(tmp_path),
                output_dir=str(tmp_path / "out"),
                quant="INVALID",
            )

    def test_rejects_missing_model_dir(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="Model directory not found"):
            export_gguf(
                model_dir=str(tmp_path / "nonexistent"),
                output_dir=str(tmp_path / "out"),
            )

    def test_rejects_invalid_model_dir(self, tmp_path):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        with pytest.raises(FileNotFoundError, match="Not a valid HF model"):
            export_gguf(
                model_dir=str(model_dir),
                output_dir=str(tmp_path / "out"),
            )

    def test_rejects_unbuilt_llama_cpp(self, tmp_path):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}")

        with pytest.raises(FileNotFoundError, match="llama-quantize not found"):
            export_gguf(
                model_dir=str(model_dir),
                output_dir=str(tmp_path / "out"),
                llama_cpp_dir=str(tmp_path / "llama"),
            )

    @patch("kiln.export._run_quantize")
    @patch("kiln.export._run_convert_to_f16")
    @patch("kiln.export._llama_quantize_exists", return_value=True)
    def test_success_path(
        self, mock_exists, mock_convert, mock_quantize, tmp_path
    ):
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}")

        out_dir = tmp_path / "out"
        out_dir.mkdir()

        def write_output(base, f16_path, output, quant):
            Path(output).touch()

        mock_quantize.side_effect = write_output

        result = export_gguf(
            model_dir=str(model_dir),
            output_dir=str(out_dir),
            quant="Q8_0",
            llama_cpp_dir=str(tmp_path / "llama"),
        )

        assert result.quant == "Q8_0"
        assert result.output_path.endswith("model.Q8_0.gguf")
        assert result.size_bytes == 0
        mock_convert.assert_called_once()
        mock_quantize.assert_called_once()


class TestBuildPrerequisites:
    def test_missing_tool_has_actionable_error(self, monkeypatch):
        import kiln.export as export

        monkeypatch.setattr(export.shutil, "which", lambda name: None)
        with pytest.raises(KilnError) as exc:
            _require_tool("cmake")
        assert exc.value.exit_code == RUNTIME
        assert "cmake not found" in exc.value.message
        assert "--llama-cpp-dir" in exc.value.hint

    def test_available_tool_is_silent(self, monkeypatch):
        import kiln.export as export

        monkeypatch.setattr(export.shutil, "which", lambda name: "/usr/bin/cmake")
        _require_tool("cmake")

    def test_locked_previous_clone_has_actionable_error(self, monkeypatch, tmp_path):
        import kiln.export as export

        base = tmp_path / "llama.cpp"
        base.mkdir()
        monkeypatch.setattr(export, "_LLAMA_CPP_DIR", base)
        monkeypatch.setattr(export, "_llama_quantize_exists", lambda path: False)

        def locked(path):
            raise PermissionError("Access is denied")

        monkeypatch.setattr(export.shutil, "rmtree", locked)
        with pytest.raises(KilnError) as exc:
            export._ensure_llama_cpp()
        assert exc.value.exit_code == RUNTIME
        assert "--llama-cpp-dir" in exc.value.hint

    def test_build_preflights_cmake_before_subprocess(self, monkeypatch, tmp_path):
        import kiln.export as export

        monkeypatch.setattr(export.shutil, "which", lambda name: None)

        def boom(*args, **kwargs):
            raise AssertionError("subprocess must not run without cmake")

        monkeypatch.setattr(export.subprocess, "run", boom)
        with pytest.raises(KilnError, match="cmake not found"):
            _build_llama_cpp(tmp_path)

    def test_windows_quantize_binary_resolves(self, tmp_path):
        exe = tmp_path / "llama-quantize.exe"
        exe.touch()
        assert _resolve_quantize_binary(tmp_path) == exe

    def test_windows_quantize_binary_is_detected(self, tmp_path):
        (tmp_path / "build" / "bin").mkdir(parents=True)
        (tmp_path / "build" / "bin" / "llama-quantize.exe").touch()
        assert _llama_quantize_exists(tmp_path) is True


class TestWindowsPrebuilt:
    def test_windows_downloads_prebuilt_binaries_and_converter(self, monkeypatch, tmp_path):
        import kiln.export as export

        monkeypatch.setattr("kiln.utils.platform.is_windows", lambda: True)
        calls: list[tuple[str, bool]] = []

        def fake_download(url, base, *, convert_sources=False):
            calls.append((url, convert_sources))
            if convert_sources:
                (base / "convert_hf_to_gguf.py").touch()
                (base / "gguf-py" / "gguf").mkdir(parents=True, exist_ok=True)
            else:
                (base / "llama-quantize.exe").touch()

        monkeypatch.setattr(export, "_download_zip", fake_download)
        assert export._install_windows_prebuilt(tmp_path) is True
        assert len(calls) == 2
        assert "win-avx2" in calls[0][0]
        assert calls[1][1] is True

    def test_posix_keeps_clone_and_cmake_path(self, monkeypatch, tmp_path):
        import kiln.export as export

        monkeypatch.setattr("kiln.utils.platform.is_windows", lambda: False)

        def boom(*args, **kwargs):
            raise AssertionError("no download on POSIX")

        monkeypatch.setattr(export, "_download_zip", boom)
        assert export._install_windows_prebuilt(tmp_path) is False

    def test_source_zip_extracts_only_converter_and_gguf_py(
        self, monkeypatch, tmp_path
    ):
        import io
        import urllib.request
        import zipfile

        import kiln.export as export

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("llama-b5270/convert_hf_to_gguf.py", "converter")
            archive.writestr("llama-b5270/gguf-py/gguf/__init__.py", "gguf")
            archive.writestr("llama-b5270/src/llama.cpp", "ignored")
        payload = buffer.getvalue()

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return payload

        monkeypatch.setattr(
            urllib.request, "urlopen", lambda url, timeout: _Response()
        )
        export._download_zip("https://example.test/source.zip", tmp_path,
                             convert_sources=True)
        assert (tmp_path / "convert_hf_to_gguf.py").is_file()
        assert (tmp_path / "gguf-py" / "gguf" / "__init__.py").is_file()
        assert not (tmp_path / "src").exists()


class TestExportCliError:
    def test_missing_tool_exits_runtime_with_hint(self, monkeypatch, tmp_path):
        from typer.testing import CliRunner

        from kiln.cli import app

        def boom(**kwargs):
            raise KilnError(
                "cmake not found; cannot build llama.cpp for GGUF export.",
                hint="Install cmake and a C++ toolchain, or pass --llama-cpp-dir.",
                exit_code=RUNTIME,
            )

        monkeypatch.setattr("kiln.export.export_gguf", boom)
        result = CliRunner().invoke(app, ["export-gguf", str(tmp_path)])
        assert result.exit_code == RUNTIME
        assert "cmake not found" in result.stdout
        assert "Install cmake" in result.stdout
