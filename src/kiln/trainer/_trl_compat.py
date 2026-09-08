"""Version-tolerant access to the ``trl`` symbols the preference trainers use.

Mirrors the reference learning here: TRL has moved configs out of the public
``trl`` namespace and dropped keyword arguments in stages, and a version bound
derived by reading source is a hypothesis — the experiment that settles it is
CONSTRUCTING THE OBJECT. These helpers are capability probes asked of the
installed class, never version tables.

Two things move:

**1. ``max_prompt_length`` was removed from the preference configs, in stages.**
Measured by constructing each config with the exact keyword the wrappers pass::

    trl              dpo   kto   orpo   cpo   bco
    0.14.0 - 0.26.2  yes   yes   yes    yes   yes
    0.27.0 - 0.27.2  yes   NO    yes    yes   yes
    0.28.0           yes   NO    NO     NO    NO
    0.29.0 - 1.x     NO    NO    NO     NO    NO

``max_length`` survives on every version; ``prompt_length_kwargs`` returns an
empty dict on a trl that removed the field.

**2. ``ORPOConfig`` / ``ORPOTrainer`` left the public namespace at 0.29.0.**
They still exist under ``trl.experimental.orpo`` — the break is an
``ImportError`` unless resolved there. ``resolve_trl_symbol`` tries the public
namespace first and falls back to the experimental home.

These helpers are deliberately lazy (``trl`` is a ``[train]``-extra dep) so the
light CLI stays light.
"""

from __future__ import annotations

import importlib
import inspect
from typing import Any


def _installed_trl_version() -> str:
    """Best-effort version string, for error messages only."""
    try:
        import trl

        return str(getattr(trl, "__version__", "unknown"))
    except Exception:  # pragma: no cover - trl ships in the [train] extra
        return "unknown"


def resolve_trl_symbol(name: str, experimental_module: str | None = None) -> Any:
    """Return ``trl.<name>``, falling back to its ``trl.experimental`` home.

    The public namespace is tried FIRST, so any trl that still exports the
    symbol keeps the supported, non-experimental path. The fallback only
    engages on a trl that has already moved the symbol.

    ``getattr`` rather than ``hasattr``: trl exposes these through a lazy
    module, so a submodule that fails to import raises something other than
    ``AttributeError``. The original exception is chained onto the raised
    ``ImportError`` rather than swallowed.
    """
    import trl

    public_error: Exception | None = None
    try:
        return getattr(trl, name)
    except Exception as exc:  # noqa: BLE001 - chained below, never swallowed
        public_error = exc

    experimental_error: Exception | None = None
    if experimental_module:
        try:
            return getattr(importlib.import_module(experimental_module), name)
        except Exception as exc:  # noqa: BLE001 - chained below
            experimental_error = exc

    where = f" nor in {experimental_module}" if experimental_module else ""
    raise ImportError(
        f"installed trl {_installed_trl_version()} does not provide {name!r} "
        f"in the `trl` namespace{where}. The [train] extra's version bounds and "
        f"this trainer disagree — see pyproject.toml. "
        f"(trl.{name}: {type(public_error).__name__}: {public_error}"
        + (
            f"; {experimental_module}.{name}: "
            f"{type(experimental_error).__name__}: {experimental_error})"
            if experimental_module
            else ")"
        )
    ) from public_error


def config_accepts(config_cls: type, field: str) -> bool:
    """Does this trl config class actually take ``field`` as a keyword?

    Asked of the class the caller is about to construct, so it stays correct
    across a namespace move as well as a version bump. Configs are dataclasses,
    so the generated ``__init__`` signature is the authoritative list of
    accepted keywords — including those inherited from ``TrainingArguments``.
    """
    try:
        return field in inspect.signature(config_cls).parameters
    except (TypeError, ValueError):  # pragma: no cover - C-level __init__
        return False


def prompt_length_kwargs(config_cls: type, max_prompt_length: int) -> dict[str, int]:
    """``{'max_prompt_length': N}`` iff the config still accepts it."""
    if config_accepts(config_cls, "max_prompt_length"):
        return {"max_prompt_length": max_prompt_length}
    return {}


def seed_kwargs(seed: int, data_seed: int | None = None) -> dict[str, int]:
    """The ``seed`` / ``data_seed`` pair a TrainingArguments subclass accepts.

    ``Trainer.__init__`` runs ``set_seed(args.seed)`` itself, so a seed applied
    before the trainer object exists is overwritten by ``args.seed``. Threading
    the root seed through the config keeps every wrapper seed-identical to the
    recipe without a separate global call.
    """
    kwargs: dict[str, int] = {"seed": seed}
    if data_seed is not None:
        kwargs["data_seed"] = data_seed
    return kwargs
