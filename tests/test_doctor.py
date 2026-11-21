"""Tests for kiln.doctor (system health checks)."""

from __future__ import annotations

import shutil
from pathlib import Path

from kiln.doctor import (
    _DEPS,
    CheckResult,
    DoctorReport,
    _check_deps,
    _check_disk,
    _check_llama_cpp,
    _check_platform,
    _check_python,
    _version_ok,
    run_doctor,
)


class TestCheckResult:
    def test_dataclass(self):
        c = CheckResult(id="test", status="pass", summary="ok")
        assert c.id == "test"
        assert c.status == "pass"


class TestDoctorReport:
    def test_to_dict(self):
        report = DoctorReport(
            schema_version=1,
            status="pass",
            checks=[CheckResult(id="python", status="pass", summary="3.12.0")],
        )
        d = report.to_dict()
        assert d["schema_version"] == 1
        assert d["status"] == "pass"
        assert len(d["checks"]) == 1
        assert d["checks"][0]["id"] == "python"

    def test_empty_report(self):
        report = DoctorReport()
        d = report.to_dict()
        assert d["schema_version"] == 1
        assert d["status"] == "pass"
        assert d["checks"] == []


class TestCheckPython:
    def test_pass(self):
        result = _check_python()
        assert result.status == "pass"
        assert result.id == "python"
        assert "3." in result.summary


class TestCheckPlatform:
    def test_pass(self):
        result = _check_platform()
        assert result.status == "pass"
        assert result.id == "platform"


class TestCheckDeps:
    def test_returns_list(self):
        results = _check_deps()
        assert isinstance(results, list)
        assert len(results) > 0

    def test_pydantic_required(self):
        results = _check_deps()
        pydantic = [r for r in results if r.id == "dep:pydantic"]
        assert len(pydantic) == 1
        assert pydantic[0].status == "pass"


class TestRunDoctor:
    def test_quick_mode(self):
        report = run_doctor(deep=False)
        assert report.schema_version == 1
        assert report.status in ("pass", "warn", "fail")
        assert len(report.checks) > 0

        check_ids = [c.id for c in report.checks]
        assert "python" in check_ids
        assert "platform" in check_ids

    def test_deep_mode(self):
        report = run_doctor(deep=True)
        check_ids = [c.id for c in report.checks]
        assert "llama_cpp" in check_ids

    def test_status_is_consistent(self):
        report = run_doctor()
        statuses = [c.status for c in report.checks]
        if "fail" in statuses:
            assert report.status == "fail"
        elif "warn" in statuses:
            assert report.status == "warn"
        else:
            assert report.status == "pass"


class TestCheckDisk:
    def test_healthy_disk(self, monkeypatch):
        import kiln.doctor as doctor

        monkeypatch.setattr(
            "kiln.utils.platform.disk_free_bytes", lambda: 20 * 1024**3
        )
        result = doctor._check_disk()
        assert result.status == "pass"
        assert "20.0 GB free" in result.summary

    def test_low_disk_warns(self, monkeypatch):
        monkeypatch.setattr(
            "kiln.utils.platform.disk_free_bytes", lambda: 2 * 1024**3
        )
        assert _check_disk().status == "warn"

    def test_unknown_disk_skips(self, monkeypatch):
        monkeypatch.setattr("kiln.utils.platform.disk_free_bytes", lambda: None)
        result = _check_disk()
        assert result.status == "skip"
        assert result.id == "disk"


class TestVersionOk:
    def test_parses_three_components(self):
        assert _version_ok("2.15.0+cpu", "2.0.0") is True
        assert _version_ok("4.40.0", "5.0.0") is False

    def test_unparseable_returns_false(self):
        assert _version_ok("?", "13.0.0") is False
        assert _version_ok("unknown", "13.0.0") is False


class TestDependencyChecks:
    def test_rich_uses_distribution_metadata(self):
        results = {r.id: r for r in _check_deps()}
        rich = results["dep:rich"]
        assert rich.status == "pass"
        assert "?" not in rich.summary

    def test_version_missing_module_attribute_falls_back(self, monkeypatch):
        import kiln.doctor as doctor

        monkeypatch.setattr(
            doctor.importlib.metadata, "version",
            lambda name: (_ for _ in ()).throw(
                doctor.importlib.metadata.PackageNotFoundError(name)
            ),
        )
        results = {r.id: r for r in _check_deps()}
        assert results["dep:rich"].status == "fail"

    def test_transformers_floor_matches_project_pin(self):
        mins = {pkg: minimum for _, pkg, minimum, _ in _DEPS}
        assert mins["transformers"] == "4.40.0"

    def test_no_installed_required_dep_fails(self):
        required = {pkg for _, pkg, _, is_required in _DEPS if is_required}
        results = {r.id: r for r in _check_deps()}
        for pkg in required:
            result = results[f"dep:{pkg}"]
            assert result.status in ("pass", "skip"), (pkg, result.summary)


    def test_cim_gpu_is_labeled_as_lower_bound(self, monkeypatch):
        import kiln.doctor as doctor

        monkeypatch.setattr(
            "kiln.utils.platform.gpu_devices",
            lambda: [{"family": "amd", "name": "AMD Radeon RX 7900 GRE",
                      "vram_mib": 4096, "uuid": None, "vram_source": "cim"}],
        )
        assert "[CIM lower bound]" in doctor._detect_gpu()


class TestLlamaCppPrerequisites:
    def test_reports_missing_build_tools(self, monkeypatch, tmp_path):
        base = tmp_path / ".kiln" / "llama.cpp"
        base.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(shutil, "which", lambda name: None)

        result = _check_llama_cpp()
        assert result.status == "warn"
        assert "git, cmake" in result.summary
