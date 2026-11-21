"""Hermetic tests for the centralized accelerator probe (ROCm A1).

The probe functions lazy-import torch via ``platform._import_torch``, so we
exercise every branch by patching that helper with a fake torch — no real
torch / CUDA / HIP required, and no sys.modules surgery that would fight a
real torch already loaded in the test session.
"""


from kiln.utils import platform


def _fake_torch(*, cuda_available=False, cuda_ver=None, hip_ver=None, has_cuda=True):
    """Build a bare fake torch module object for the probe to inspect.

    ``cuda_available`` may be a bool or a callable used as ``is_available``.
    """
    import types

    fake = types.SimpleNamespace()
    fake.version = types.SimpleNamespace(cuda=cuda_ver, hip=hip_ver)
    if has_cuda:
        is_available = cuda_available if callable(cuda_available) else lambda: cuda_available
        fake.cuda = types.SimpleNamespace(is_available=is_available)
    return fake


class TestAccelerator:
    def test_no_torch_returns_none(self, monkeypatch):
        def boom():
            raise ImportError("no torch")

        monkeypatch.setattr(platform, "_import_torch", boom)
        assert platform.accelerator() == "none"

    def test_torch_without_cuda_attr_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(has_cuda=False)
        )
        assert platform.accelerator() == "none"

    def test_cuda_not_available_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=False)
        )
        assert platform.accelerator() == "none"

    def test_cuda_available_returns_nvidia(self, monkeypatch):
        monkeypatch.setattr(
            platform,
            "_import_torch",
            lambda: _fake_torch(cuda_available=True, cuda_ver="12.1"),
        )
        assert platform.accelerator() == "nvidia"

    def test_hip_build_returns_amd(self, monkeypatch):
        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=True, hip_ver="6.0")
        )
        assert platform.accelerator() == "amd"

    def test_raise_returns_none(self, monkeypatch):
        def raise_err():
            raise RuntimeError("driver error")

        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=raise_err)
        )
        assert platform.accelerator() == "none"


class TestTorchGpuAvailable:
    def test_no_torch_false(self, monkeypatch):
        def boom():
            raise ImportError("no torch")

        monkeypatch.setattr(platform, "_import_torch", boom)
        assert platform.torch_gpu_available() is False

    def test_cuda_true(self, monkeypatch):
        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=True)
        )
        assert platform.torch_gpu_available() is True

    def test_cuda_false(self, monkeypatch):
        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=False)
        )
        assert platform.torch_gpu_available() is False

    def test_is_available_raises_returns_false(self, monkeypatch):
        def raise_err():
            raise RuntimeError("driver error")

        monkeypatch.setattr(
            platform, "_import_torch", lambda: _fake_torch(cuda_available=raise_err)
        )
        assert platform.torch_gpu_available() is False


class TestTorchAccelVersion:
    def test_no_torch_none(self, monkeypatch):
        def boom():
            raise ImportError("no torch")

        monkeypatch.setattr(platform, "_import_torch", boom)
        assert platform.torch_accel_version() is None

    def test_cuda_banner(self, monkeypatch):
        monkeypatch.setattr(
            platform,
            "_import_torch",
            lambda: _fake_torch(cuda_available=True, cuda_ver="12.1"),
        )
        assert platform.torch_accel_version() == "cuda 12.1"

    def test_hip_banner(self, monkeypatch):
        monkeypatch.setattr(
            platform,
            "_import_torch",
            lambda: _fake_torch(cuda_available=True, hip_ver="6.0"),
        )
        assert platform.torch_accel_version() == "hip 6.0"

    def test_no_toolkit_none(self, monkeypatch):
        monkeypatch.setattr(
            platform,
            "_import_torch",
            lambda: _fake_torch(cuda_available=True, cuda_ver=None, hip_ver=None),
        )
        assert platform.torch_accel_version() is None


class TestGpuDiscoveryParsers:
    def test_parse_nvidia_smi_single(self):
        out = platform.parse_nvidia_smi(
            "NVIDIA GeForce RTX 4090, 24564, GPU-abc123\n"
        )
        assert out == [
            {"family": "nvidia", "name": "NVIDIA GeForce RTX 4090",
             "vram_mib": 24564, "uuid": "GPU-abc123"}
        ]

    def test_parse_nvidia_smi_multi_and_blanklines(self):
        out = platform.parse_nvidia_smi(
            "RTX 4090, 24564, GPU-1\n\nGTX 1080, 8192, GPU-2\n"
        )
        assert len(out) == 2
        assert out[1]["uuid"] == "GPU-2"

    def test_parse_nvidia_smi_bad_vram_defaults_zero(self):
        out = platform.parse_nvidia_smi("Unknown GPU, n/a, GPU-x")
        assert out[0]["vram_mib"] == 0

    def test_parse_rocm_smi_json(self):
        raw = (
            '{"card0": {"Card series": "AMD Radeon RX 7900 XTX", '
            '"VRAM Total Memory (B)": "26843545600", "Unique ID": "0x1234"}}'
        )
        out = platform.parse_rocm_smi_json(raw)
        assert out == [
            {"family": "amd", "name": "AMD Radeon RX 7900 XTX",
             "vram_mib": 25600, "uuid": "0x1234"}
        ]

    def test_parse_rocm_smi_json_system_wrapper(self):
        raw = (
            '{"system": {"card1": {"Card series": "AMD Instinct MI300X", '
            '"VRAM Total Memory (B)": "107374182400"}}}'
        )
        out = platform.parse_rocm_smi_json(raw)
        assert out[0]["family"] == "amd"
        assert out[0]["name"] == "AMD Instinct MI300X"
        assert out[0]["vram_mib"] == 102400

    def test_parse_rocm_smi_bad_json_falls_back_to_plain(self):
        out = platform.parse_rocm_smi_json("not json at all")
        assert isinstance(out, list)

    def test_parse_rocm_smi_empty(self):
        assert platform.parse_rocm_smi_json("") == []


class TestIsRotationalDisk:
    def test_non_linux_returns_none(self, monkeypatch):
        monkeypatch.setattr(platform, "is_linux", lambda: False)
        assert platform.is_rotational_disk("/some/path") is None

    def test_findmnt_silent_failure_returns_none(self, monkeypatch):
        import subprocess

        monkeypatch.setattr(platform, "is_linux", lambda: True)
        fake = subprocess.CompletedProcess([], 2, stdout="", stderr="mount error")
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        assert platform.is_rotational_disk("/no/such/file") is None

    def test_rotational_flag_read(self, monkeypatch):
        import subprocess

        monkeypatch.setattr(platform, "is_linux", lambda: True)

        def fake_findmnt(args, *a, **k):
            target = args[args.index("--target") + 1]
            dev = "sda" if "hdd" in target else "sdb"
            return subprocess.CompletedProcess(args, 0, stdout=f"/dev/{dev}\n", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_findmnt)
        monkeypatch.setattr(platform, "_rotational_flag", lambda dev: dev == "sda")
        assert platform.is_rotational_disk("/mnt/hdd/model.gguf") is True
        assert platform.is_rotational_disk("/mnt/ssd/model.gguf") is False

    def test_loop_device_returns_none(self, monkeypatch):
        import subprocess

        monkeypatch.setattr(platform, "is_linux", lambda: True)
        fake = subprocess.CompletedProcess([], 0, stdout="/dev/loop3\n", stderr="")
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        assert platform.is_rotational_disk("/snap/pkg/file") is None


class TestReleaseSystemMemory:
    def test_non_linux_noop(self, monkeypatch):
        monkeypatch.setattr(platform, "is_linux", lambda: False)
        assert platform.release_system_memory() is False

    def test_returns_bool_linux(self, monkeypatch):
        monkeypatch.setattr(platform, "is_linux", lambda: True)
        assert isinstance(platform.release_system_memory(), bool)


class TestAvailableRamBytes:
    def test_linux_reads_meminfo(self, monkeypatch, tmp_path):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       16000000 kB\n"
                           "MemFree:         2000000 kB\n"
                           "MemAvailable:    3000000 kB\n"
                           "Buffers:          200000 kB\n", encoding="utf-8")
        real_open = open

        monkeypatch.setattr(platform, "is_linux", lambda: True)
        monkeypatch.setattr(platform, "is_macos", lambda: False)
        monkeypatch.setattr("builtins.open",
                            lambda p, *a, **k: real_open(meminfo, *a, **k))
        assert platform.available_ram_bytes() == 3_000_000 * 1024

    def test_non_linux_non_macos_returns_none(self, monkeypatch):
        monkeypatch.setattr(platform, "is_linux", lambda: False)
        monkeypatch.setattr(platform, "is_macos", lambda: False)
        assert platform.available_ram_bytes() is None

    def test_unreadable_meminfo_returns_none(self, monkeypatch):
        monkeypatch.setattr(platform, "is_linux", lambda: True)
        monkeypatch.setattr(platform, "is_macos", lambda: False)
        monkeypatch.setattr("builtins.open",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        assert platform.available_ram_bytes() is None


class TestParseWmiVideoController:
    def test_amd_and_nvidia_families(self):
        out = platform.parse_wmi_video_controller(
            "AMD Radeon RX 7900 GRE|4293918720\n"
            "NVIDIA GeForce RTX 4090|25753026560\n"
        )
        assert out[0] == {
            "family": "amd", "name": "AMD Radeon RX 7900 GRE",
            "vram_mib": 4096, "uuid": None, "vram_source": "cim",
        }
        assert out[1]["family"] == "nvidia"
        assert out[1]["vram_mib"] == 24576
        assert out[1]["vram_source"] == "cim"

    def test_unknown_family_and_bad_vram(self):
        out = platform.parse_wmi_video_controller(
            "Microsoft Basic Display Adapter|n/a\n|134217728\n"
        )
        assert out[0]["family"] == "unknown"
        assert out[0]["vram_mib"] == 0
        assert len(out) == 1

    def test_empty(self):
        assert platform.parse_wmi_video_controller("") == []


class TestGpuDevices:
    def test_nvidia_cli_wins(self, monkeypatch):
        calls = []

        def fake_cli(cmd):
            calls.append(cmd[0])
            if cmd[0] == "nvidia-smi":
                return "RTX 4090, 24564, GPU-1\n"
            return ""

        monkeypatch.setattr(platform, "_run_cli", fake_cli)
        devices = platform.gpu_devices()
        assert devices[0]["family"] == "nvidia"
        assert calls == ["nvidia-smi"]

    def test_rocm_cli_second(self, monkeypatch):
        calls = []

        def fake_cli(cmd):
            calls.append(cmd[0])
            if cmd[0] == "rocm-smi":
                return ('{"card0": {"Card series": "AMD Radeon RX 7900 XTX", '
                        '"VRAM Total Memory (B)": "26843545600"}}')
            return ""

        monkeypatch.setattr(platform, "_run_cli", fake_cli)
        assert platform.gpu_devices()[0]["family"] == "amd"
        assert calls == ["nvidia-smi", "rocm-smi"]

    def test_windows_cim_fallback(self, monkeypatch):
        calls = []

        def fake_cli(cmd):
            calls.append(cmd[0])
            if cmd[0] == "powershell":
                return "AMD Radeon RX 7900 GRE|4293918720\n"
            return ""

        monkeypatch.setattr(platform, "_run_cli", fake_cli)
        monkeypatch.setattr(platform, "is_windows", lambda: True)
        devices = platform.gpu_devices()
        assert devices[0]["name"] == "AMD Radeon RX 7900 GRE"
        assert calls[-1] == "powershell"

    def test_no_probe_returns_empty(self, monkeypatch):
        monkeypatch.setattr(platform, "_run_cli", lambda cmd: "")
        monkeypatch.setattr(platform, "is_windows", lambda: False)
        assert platform.gpu_devices() == []


class TestDiskFreeBytes:
    def test_returns_free_bytes(self, monkeypatch):
        import shutil
        from types import SimpleNamespace

        monkeypatch.setattr(
            shutil, "disk_usage",
            lambda path: SimpleNamespace(free=42 * 1024**3),
        )
        assert platform.disk_free_bytes() == 42 * 1024**3

    def test_failure_returns_none(self, monkeypatch):
        import shutil

        def boom(path):
            raise OSError("no volume")

        monkeypatch.setattr(shutil, "disk_usage", boom)
        assert platform.disk_free_bytes() is None
