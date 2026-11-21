"""Contract: pyproject version and kiln.__version__ must agree."""

from __future__ import annotations

from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

import kiln

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def test_version_sync() -> None:
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    declared = pyproject["project"]["name"]
    version = pyproject["project"]["dynamic"][0] if "dynamic" in pyproject["project"] else None
    assert declared == "kiln-cli"
    assert version == "version"  # version comes from src/kiln/__init__.py via hatch
    assert isinstance(kiln.__version__, str)
    assert kiln.__version__


def test_version_matches_hatch_source() -> None:
    """The hatch [tool.hatch.version] path must point at the module we read."""
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    path = pyproject["tool"]["hatch"]["version"]["path"]
    source = (PYPROJECT.parent / path).read_text(encoding="utf-8")
    assert f'__version__ = "{kiln.__version__}"' in source


def test_doctor_dependency_floors_do_not_contradict_pyproject() -> None:
    """A doctor minimum must be satisfiable by the project's own install spec."""
    import re

    from kiln.doctor import _DEPS

    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    specs: dict[str, str] = {}
    groups = [pyproject["project"]["dependencies"], *pyproject["project"]
              ["optional-dependencies"].values()]
    for group in groups:
        for requirement in group:
            match = re.match(r"^([A-Za-z0-9_.-]+)", requirement)
            if match:
                specs.setdefault(match.group(1).lower(), requirement)

    def version(value: str) -> tuple[int, ...]:
        parts = tuple(int(part) for part in re.findall(r"\d+", value)[:3])
        return parts + (0,) * (3 - len(parts))

    for _, pkg_name, doctor_min, _ in _DEPS:
        requirement = specs.get(pkg_name.lower())
        if requirement is None:
            continue
        low = re.search(r">=\s*([0-9.]+)", requirement)
        high = re.search(r"<\s*([0-9.]+)", requirement)
        assert low is not None, requirement
        assert version(doctor_min) <= version(low.group(1)), (pkg_name, requirement)
        if high:
            assert version(doctor_min) < version(high.group(1)), (pkg_name, requirement)
