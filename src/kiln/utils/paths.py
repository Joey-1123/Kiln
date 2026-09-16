"""Path containment utilities (single implementation, lives here).

Windows-safe: uses os.path.realpath + os.path.commonpath instead of
Path.resolve() + relative_to(), which breaks on Windows 8.3 short names.
All untrusted/user-supplied paths that must stay inside a root go through
these helpers.

This module is the one-source-of-truth path module for the whole CLI —
containment, symlink/junction rejection (TOCTOU defense), and atomic
mkstemp + os.replace writes all live here. The fish trainer tree imports
from ``kiln.utils.paths`` rather than carrying its own copy.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Union


class PathEscapeError(Exception):
    """A path tried to escape its allowed root."""


def contained_path(root: str | os.PathLike[str], candidate: str | os.PathLike[str]) -> Path:
    """Resolve ``candidate`` and require it to live inside ``root``.

    Returns the resolved absolute path. Raises PathEscapeError if the
    candidate escapes the root (including via symlink traversal, which
    realpath resolves before comparison).
    """
    root_real = os.path.realpath(str(root))
    candidate_real = os.path.realpath(str(candidate))
    try:
        common = os.path.commonpath([root_real, candidate_real])
    except ValueError as exc:  # mixed drives on Windows
        raise PathEscapeError(f"{candidate!r} is not inside {root!r}") from exc
    if common != root_real:
        raise PathEscapeError(f"{candidate!r} escapes allowed root {root!r}")
    return Path(candidate_real)


def atomic_write(target: Path, data: bytes) -> None:
    """Write bytes to ``target`` atomically via mkstemp + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = _mkstemp_in(target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _mkstemp_in(directory: Path) -> tuple[int, str]:
    return tempfile.mkstemp(prefix=".kiln-tmp-", dir=str(directory))


def reject_symlink(path: str | os.PathLike[str]) -> None:
    """Raise if any component of ``path`` is a symlink or junction."""
    current = Path(path)
    for part in [current, *current.parents]:
        if part.is_symlink():
            raise PathEscapeError(f"symlinked path component rejected: {part}")


def is_under(path: Union[str, Path], base: Union[str, Path]) -> bool:
    """Return True when ``path`` resolves inside ``base``."""
    try:
        resolved_path = os.path.realpath(str(path))
        resolved_base = os.path.realpath(str(base))
    except (OSError, ValueError):
        return False
    if os.name == "nt":
        resolved_path = resolved_path.lower()
        resolved_base = resolved_base.lower()
    try:
        return os.path.commonpath([resolved_path, resolved_base]) == resolved_base
    except ValueError:
        return False


def is_under_cwd(path: Union[str, Path]) -> bool:
    """Whether ``path`` is inside the current working directory."""
    return is_under(path, Path.cwd())


def enforce_under_cwd_and_no_symlink(path: str, field: str) -> str:
    """Apply cwd containment + ``os.lstat + S_ISLNK`` rejection (TOCTOU defence).

    Shared helper for export / merge / advanced-GGUF dispatch and the fish
    trainer tree. Rejects symlinks at the target path before any open/write so
    a pre-placed symlink cannot redirect a write to an arbitrary location.
    """
    if not isinstance(path, str):
        raise TypeError(f"{field} must be str, got {type(path).__name__}")
    if not path:
        raise ValueError(f"{field} must be non-empty")
    if "\x00" in path:
        raise ValueError(f"{field} must not contain null bytes")
    if not is_under_cwd(path):
        raise ValueError(
            f"{field} {os.path.basename(path)!r} must stay under cwd"
        )
    if os.path.lexists(path):
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise ValueError(
                f"{field} unreadable: {type(exc).__name__}"
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(
                f"{field} must not be a symlink (TOCTOU defence)"
            )
        # Windows junctions / mount-point reparse points do NOT report
        # S_ISLNK (they carry IO_REPARSE_TAG_MOUNT_POINT, not _SYMLINK), so
        # the check above misses them — yet shutil.rmtree would happily delete
        # the junction TARGET's contents. Refuse any reparse point on Windows.
        if os.name == "nt":
            reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if getattr(st, "st_file_attributes", 0) & reparse:
                raise ValueError(
                    f"{field} must not be a reparse point / junction "
                    "(TOCTOU defence)"
                )
    return path


def _mkstemp_under_cwd(parent: str, prefix: str, suffix: str) -> tuple[int, str]:
    return tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=parent)


def atomic_write_text(
    text: str,
    output_path: str,
    *,
    prefix: str = ".fish.",
    suffix: str = ".tmp",
    field: str = "output",
) -> str:
    """Atomically write ``text`` to ``output_path`` under cwd containment.

    Pipeline: ``enforce_under_cwd_and_no_symlink`` -> ``mkstemp`` in the
    parent dir -> write -> ``os.replace`` -> best-effort cleanup of the
    tmp file on failure. Returns the realpath of the written file.
    """
    enforce_under_cwd_and_no_symlink(output_path, field)
    parent = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = _mkstemp_under_cwd(parent, prefix, suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, output_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return os.path.realpath(output_path)


def atomic_write_bytes(
    data: bytes,
    output_path: str,
    *,
    prefix: str = ".fish.",
    suffix: str = ".tmp",
    field: str = "output",
) -> str:
    """Atomically write ``data`` (bytes) to ``output_path`` under cwd containment.

    Binary sibling of :func:`atomic_write_text`. Same TOCTOU-safe pipeline.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes")
    enforce_under_cwd_and_no_symlink(output_path, field)
    parent = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = _mkstemp_under_cwd(parent, prefix, suffix)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(bytes(data))
        os.replace(tmp_path, output_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return os.path.realpath(output_path)
