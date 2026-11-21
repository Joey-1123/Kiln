"""Platform differences live here and nowhere else (the compat.h rule)."""

from __future__ import annotations

import sys


def is_windows() -> bool:
    """True when running on Windows."""
    return sys.platform == "win32"


def is_macos() -> bool:
    """True when running on macOS."""
    return sys.platform == "darwin"


def is_linux() -> bool:
    """True when running on Linux."""
    return sys.platform.startswith("linux")


def _import_torch():
    """Import torch lazily. Starting any probe imports torch here, never at
    module import, so the light control plane stays torch-free."""
    import torch

    return torch


def torch_gpu_available() -> bool:
    """True when a GPU-capable torch build sees usable hardware.

    Single source of truth for "can this process actually use a GPU". CUDA and
    ROCm/HIP builds both surface ``torch.cuda.is_available()``, so this works
    for NVIDIA and AMD alike. Returns False (never raises) if torch is absent.
    """
    try:
        torch = _import_torch()
    except ImportError:
        return False
    try:
        return torch.cuda.is_available()
    except Exception:
        return False


def torch_accel_version() -> str | None:
    """Return the accelerator toolkit banner (``"cuda 12.1"`` or ``"hip 6.0"``).

    Returns None when no GPU torch build is importable or reachable. Kept
    torch-free at module import (lazy import inside the call).
    """
    try:
        torch = _import_torch()
    except ImportError:
        return None
    cuda = getattr(torch.version, "cuda", None)
    if cuda:
        return f"cuda {cuda}"
    hip = getattr(torch.version, "hip", None)
    if hip:
        return f"hip {hip}"
    return None


def accelerator() -> str:
    """Return ``"nvidia"``, ``"amd"``, or ``"none"``.

    Centralized probe used across the tool so accelerator detection never
    diverges. ROCm builds set ``torch.version.hip`` while ``torch.cuda`` stays
    available; CUDA builds set ``torch.version.cuda``.
    """
    try:
        torch = _import_torch()
    except ImportError:
        return "none"
    try:
        if not getattr(torch, "cuda", None) or not torch.cuda.is_available():
            return "none"
    except Exception:
        return "none"
    if getattr(torch.version, "hip", None):
        return "amd"
    return "nvidia"


# ---------------------------------------------------------------------------
# GPU discovery — vendor CLIs are parsed here (pure functions, hermetic-tested)
# so doctor / plan / tune never hand-roll nvidia-smi/rocm-smi parsing.

def parse_nvidia_smi(csv_text: str) -> list[dict]:
    """Parse ``nvidia-smi --query-gpu=name,memory.total,uuid`` csv output.

    Returns dicts with keys: family ("nvidia"), name, vram_mib, uuid.
    """
    devices: list[dict] = []
    for line in csv_text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        name = parts[0]
        try:
            vram_mib = int(parts[1])
        except ValueError:
            vram_mib = 0
        uuid = parts[2] if len(parts) > 2 else None
        devices.append(
            {"family": "nvidia", "name": name, "vram_mib": vram_mib, "uuid": uuid}
        )
    return devices


def parse_rocm_smi_json(json_text: str) -> list[dict]:
    """Parse ``rocm-smi --json`` output into per-card device dicts.

    rocm-smi JSON wraps each card under a ``cardN`` key with string-valued
    fields; parse defensively (missing/odd keys degrade to zeros). We accept
    both the plain JSON object and the ``--json`` wrapper.
    """
    import json

    devices: list[dict] = []
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return items if (items := _parse_rocm_smi_plain(json_text)) else devices

    cards = data.get("system") if isinstance(data.get("system"), dict) else data
    for key, value in cards.items():
        if not isinstance(value, dict):
            continue
        name = value.get("Card series") or value.get("Marketing name") or key
        vram_b = _to_int(value.get("VRAM Total Memory (B)"))
        devices.append(
            {
                "family": "amd",
                "name": str(name).strip(),
                "vram_mib": vram_b // (1024 * 1024),
                "uuid": value.get("Unique ID") or None,
            }
        )
    return devices


def _parse_rocm_smi_plain(text: str) -> list[dict]:
    """Fallback parser for non-JSON ``rocm-smi`` output (best effort)."""
    devices: list[dict] = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or "GPU[" not in line:
            continue
        name = line.split("GPU[")[1].split("]")[0]
        devices.append(
            {"family": "amd", "name": name, "vram_mib": 0, "uuid": None}
        )
    return devices


def _to_int(value) -> int:
    try:
        return int(str(value).replace(",", "").strip() or 0)
    except ValueError:
        return 0


def _run_cli(cmd: list[str]) -> str:
    import subprocess

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return ""


def parse_wmi_video_controller(text: str) -> list[dict]:
    """Parse ``Name|AdapterRAM`` lines from PowerShell CIM output."""
    import math

    devices: list[dict] = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2 or not parts[0]:
            continue
        name = parts[0]
        lowered = name.lower()
        if "nvidia" in lowered or "geforce" in lowered or "quadro" in lowered:
            family = "nvidia"
        elif "amd" in lowered or "radeon" in lowered:
            family = "amd"
        else:
            family = "unknown"
        # shortcut: WMI AdapterRAM is a lower bound on modern GPUs; round up to
        # whole GiB so a 16 GB card reporting 4095 MiB is not classed as sub-4 GB.
        devices.append({
            "family": family,
            "name": name,
            "vram_mib": math.ceil(_to_int(parts[1]) / 1024**3) * 1024,
            "uuid": None,
            "vram_source": "cim",
        })
    return devices


def gpu_devices() -> list[dict]:
    """Discover GPUs via vendor CLI, falling back to Windows CIM.

    Returns a list of device dicts (family/name/vram_mib/uuid). Empty when no
    probe responds. Pure detection — importing torch is not required.
    """
    nvidia_out = _run_cli(
        ["nvidia-smi", "--query-gpu=name,memory.total,uuid",
         "--format=csv,noheader,nounits"]
    )
    if nvidia_out.strip():
        return parse_nvidia_smi(nvidia_out)
    rocm_out = _run_cli(["rocm-smi", "--json"])
    if rocm_out.strip():
        return parse_rocm_smi_json(rocm_out)
    if is_windows():
        cim_out = _run_cli([
            "powershell", "-NoProfile", "-Command",
            "Get-CimInstance Win32_VideoController | "
            'ForEach-Object { "$($_.Name)|$($_.AdapterRAM)" }',
        ])
        return parse_wmi_video_controller(cim_out)
    return []


# ---------------------------------------------------------------------------
# Low-RAM CPU serving helpers.

def _rotational_flag(dev: str) -> bool | None:
    """Read the kernel's ``queue/rotational`` flag for a block device."""
    try:
        with open(
            f"/sys/class/block/{dev}/queue/rotational", encoding="utf-8"
        ) as fh:
            return fh.read().strip() == "1"
    except OSError:
        return None


def is_rotational_disk(path: str) -> bool | None:
    """Return True when the file lives on a rotational (HDD) filesystem.

    True => page-cache thrash will hurt badly with mmap'd weights (the
    low-RAM page-cache death spiral). False => SSD/NVMe. None => unknown
    (sysfs lookup failed or path not on a block device) — callers must treat
    None as "proceed but warn".

    Fast: reads ``/sys/class/block/<dev>/queue/rotational`` instead of
    benchmarking the device. Linux-only; other platforms return None.
    """
    if not is_linux():
        return None
    import subprocess

    try:
        out = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "--target", path],
            capture_output=True, text=True, timeout=5,
        )
        src = out.stdout.strip()
        if not src:
            return None
        dev = src.rsplit("/", 1)[-1]
        if dev.startswith("loop"):
            # loop devices (fuse/snap mounts) don't expose queue/rotational.
            return None
        return _rotational_flag(dev)
    except (OSError, subprocess.TimeoutExpired, FileNotFoundError):
        return None


def release_system_memory() -> bool:
    """Return freed arenas to the OS (Linux glibc ``malloc_trim(0)``).

    llama.cpp's heap grows per allocate/free; on low-RAM boxes this keeps
    RSS from ratcheting up across long generations. No-op (False) on
    non-glibc platforms.
    """
    if not is_linux():
        return False
    import ctypes

    try:
        libc = ctypes.CDLL("libc.so.6")
        result = libc.malloc_trim(0)
        return bool(result)
    except (OSError, AttributeError):
        return False


def available_ram_bytes() -> int | None:
    """Return currently available RAM in bytes, or None if unknown.

    Reads ``/proc/meminfo`` ``MemAvailable`` (Linux) or ``vm_stat`` (macOS);
    Windows returns None. Torch-free so the CLI can preflight without pulling
    heavy deps.
    """
    if is_linux():
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) * 1024
        except (OSError, ValueError):
            return None
    elif is_macos():
        try:
            import subprocess

            out = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, timeout=5, check=False
            ).stdout
            free = pages = 0
            for line in out.splitlines():
                key, _, val = line.partition(":")
                if key.strip() == "Pages free":
                    free += int(val.strip().rstrip(".").replace(" ", ""))
                elif key.strip() == "Pages inactive":
                    pages += int(val.strip().rstrip(".").replace(" ", ""))
            return (free + pages) * 4096
        except (OSError, subprocess.TimeoutExpired):
            return None
    return None


def disk_free_bytes(path: str = "/") -> int | None:
    """Free bytes at ``path`` on any platform; None when unknowable."""
    import shutil

    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None
