"""CPU tests for ``kiln.trainer._trl_compat`` — run without trl installed.

trl is a [train]-extra dep; these tests exercise the resolver and the config
keyword helpers against fake modules/classes so they pass on a light install.
The one live-import test confirms the resolver fails cleanly when trl is
genuinely not installed (the local reality today).
"""

import sys
from dataclasses import dataclass
from types import ModuleType

import pytest

from kiln.trainer._trl_compat import (
    config_accepts,
    prompt_length_kwargs,
    resolve_trl_symbol,
    seed_kwargs,
)


@dataclass
class _WithPromptLen:
    max_length: int = 1024
    max_prompt_length: int = 512


@dataclass
class _NoPromptLen:
    max_length: int = 1024


def _install_fake_trl(
    public: dict[str, object], experimental: dict[str, object] | None = None
) -> None:
    """Put a fake ``trl`` (+ optional ``trl.experimental.<mod>``) in sys.modules."""
    sys.modules["trl"] = ModuleType("trl", "fake trl for tests")
    for k, v in public.items():
        setattr(sys.modules["trl"], k, v)
    if experimental:
        for mod_name, symbols in experimental.items():
            mod = ModuleType(mod_name, "fake trl experimental module")
            for k, v in symbols.items():
                setattr(mod, k, v)
            sys.modules[mod_name] = mod


def test_seed_kwargs_default(monkeypatch):
    assert seed_kwargs(42) == {"seed": 42}


def test_seed_kwargs_data_seed(monkeypatch):
    assert seed_kwargs(42, data_seed=7) == {"seed": 42, "data_seed": 7}


def test_config_accepts_present_and_absent():
    assert config_accepts(_WithPromptLen, "max_prompt_length") is True
    assert config_accepts(_NoPromptLen, "max_prompt_length") is False


def test_prompt_length_kwargs_both_branches():
    assert prompt_length_kwargs(_WithPromptLen, 512) == {"max_prompt_length": 512}
    assert prompt_length_kwargs(_NoPromptLen, 512) == {}


def test_resolve_uses_public_namespace_first(monkeypatch):
    _install_fake_trl({"DPOConfig": int})
    assert resolve_trl_symbol("DPOConfig") is int


def test_resolve_falls_back_to_experimental(monkeypatch):
    _install_fake_trl({}, {"trl.experimental.cpo": {"CPOConfig": str}})
    assert resolve_trl_symbol("CPOConfig", "trl.experimental.cpo") is str


def test_resolve_raises_when_missing_everywhere(monkeypatch):
    _install_fake_trl({}, {})
    with pytest.raises(ImportError):
        resolve_trl_symbol("Nope", "trl.experimental.cpo")


def test_resolve_raises_when_trl_absent(monkeypatch):
    """Live absence check — only meaningful in a light (non-[train]) env."""
    try:
        import trl  # noqa: F401
    except ImportError:
        trl = None
    if trl is not None:
        pytest.skip("trl is installed; absence semantics cannot be tested live")
    monkeypatch.delitem(sys.modules, "trl", raising=False)
    with pytest.raises(ImportError):
        resolve_trl_symbol("DPOConfig")
