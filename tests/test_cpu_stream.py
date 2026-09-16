"""Tests for the cpu_stream backend — registration, selection, dispatch."""

import pytest

from kiln.engine.backends import clear_registry, select_backend
from kiln.engine.engine import Engine
from kiln.engine.messages import LoadModelRequest, QueueTransport


@pytest.fixture
def cpu_stream_registered():
    clear_registry()
    from kiln.engine.backends.cpu_stream import register as register_cpu_stream
    from kiln.engine.backends.cuda_native import register as register_cuda
    from kiln.engine.backends.llama_cpp import register as register_cpu

    register_cuda()
    register_cpu()
    register_cpu_stream()
    yield
    clear_registry()


@pytest.fixture
def transports():
    return QueueTransport(maxsize=8), QueueTransport(maxsize=8)


@pytest.fixture
def engine(transports):
    return Engine(
        gateway_transport=transports[0], engine_transport=transports[1]
    )


class TestCPUSteamSelection:
    def test_explicit_prefer_selects_cpu_stream(self, cpu_stream_registered):
        info = select_backend(prefer="cpu_stream")
        assert info is not None
        assert info.name == "cpu_stream"
        assert info.requires_torch is True
        assert info.supports_gguf is False
        assert info.supports_gpu is False
        assert info.supports_nf4 is True
        assert info.supports_cpu is False  # opt-in only, never auto

    def test_auto_never_selects_cpu_stream(self, cpu_stream_registered):
        # auto (no prefer) picks the first GPU-capable backend; cpu_stream is
        # supports_cpu=False and supports_gpu=False so it can never win auto.
        info = select_backend()
        assert info is not None
        assert info.name != "cpu_stream"


class TestCPUStreamDispatch:
    @pytest.mark.asyncio
    async def test_dispatch_loads_cpu_stream_backend(
        self, cpu_stream_registered, engine, monkeypatch
    ):
        """_load_backend routes cpu_stream requests to CPUStreamBackend."""
        import kiln.engine.backends.cpu_stream as cpu_stream_mod

        calls: list[dict] = []

        class _StubBackend:
            def __init__(self):
                pass

            @property
            def is_loaded(self):
                return True

            def load_model(self, model_path, **kwargs):
                calls.append({"path": model_path, "kwargs": kwargs})

            def unload(self):
                pass

        monkeypatch.setattr(cpu_stream_mod, "CPUStreamBackend", _StubBackend)

        req = LoadModelRequest(
            request_id="l1",
            model_path="/tmp/ckpt",
            backend="cpu_stream",
            n_ctx=1024,
            low_ram=True,
        )
        engine._backend_info = select_backend(prefer="cpu_stream")
        engine._load_backend(req)

        assert calls and calls[0]["path"] == "/tmp/ckpt"
        assert calls[0]["kwargs"]["n_ctx"] == 1024
        assert calls[0]["kwargs"]["prefetch_depth"] == 0  # low_ram -> zero-prefetch
        assert calls[0]["kwargs"]["tier"] == "disk"  # low_ram -> disk tier

    @pytest.mark.asyncio
    async def test_dispatch_explicit_stream_knobs(
        self, cpu_stream_registered, engine, monkeypatch
    ):
        """Explicit tier/prefetch_depth/buffers override the low_ram default."""
        import kiln.engine.backends.cpu_stream as cpu_stream_mod

        calls: list[dict] = []

        class _StubBackend:
            def __init__(self):
                pass

            def load_model(self, model_path, **kwargs):
                calls.append(kwargs)

            def unload(self):
                pass

        monkeypatch.setattr(cpu_stream_mod, "CPUStreamBackend", _StubBackend)

        req = LoadModelRequest(
            request_id="l3",
            model_path="/tmp/ckpt",
            backend="cpu_stream",
            low_ram=True,  # would force disk/0, but explicit knobs win
            tier="ram",
            prefetch_depth=3,
            buffers=4,
        )
        engine._backend_info = select_backend(prefer="cpu_stream")
        engine._load_backend(req)

        assert calls and calls[0]["tier"] == "ram"
        assert calls[0]["prefetch_depth"] == 3
        assert calls[0]["buffers"] == 4

    @pytest.mark.asyncio
    async def test_reload_calls_unload_on_previous_backend(
        self, cpu_stream_registered, engine, monkeypatch
    ):
        """Repeated loads must unload the prior backend to avoid handle leaks."""
        import kiln.engine.backends.cpu_stream as cpu_stream_mod

        unloaded: list[str] = []
        instances: list[object] = []

        class _StubBackend:
            def __init__(self, tag):
                self.tag = tag
                instances.append(self)

            def load_model(self, model_path, **kwargs):
                pass

            def unload(self):
                unloaded.append(self.tag)

        monkeypatch.setattr(
            cpu_stream_mod, "CPUStreamBackend", lambda: _StubBackend(len(instances))
        )

        engine._backend_info = select_backend(prefer="cpu_stream")
        engine._load_backend(LoadModelRequest(
            request_id="l1", model_path="/tmp/a", backend="cpu_stream",
        ))
        engine._load_backend(LoadModelRequest(
            request_id="l2", model_path="/tmp/b", backend="cpu_stream",
        ))

        assert len(instances) == 2
        assert unloaded == [0]  # first backend unloaded before second load

    @pytest.mark.asyncio
    async def test_dispatch_non_low_ram_keeps_prefetch(
        self, cpu_stream_registered, engine, monkeypatch
    ):
        """Without low_ram, prefetch_depth stays 1."""
        import kiln.engine.backends.cpu_stream as cpu_stream_mod

        calls: list[dict] = []

        class _StubBackend:
            def __init__(self):
                pass

            def load_model(self, model_path, **kwargs):
                calls.append(kwargs)

            def unload(self):
                pass

        monkeypatch.setattr(cpu_stream_mod, "CPUStreamBackend", _StubBackend)

        engine._backend_info = select_backend(prefer="cpu_stream")
        engine._load_backend(LoadModelRequest(
            request_id="l2", model_path="/tmp/ckpt", backend="cpu_stream", n_ctx=512,
        ))

        assert calls and calls[0]["prefetch_depth"] == 1
        assert calls[0]["tier"] == "ram"  # default -> ram tier

    @pytest.mark.asyncio
    async def test_dispatch_defaults_to_bf16(self, cpu_stream_registered, engine, monkeypatch):
        """Default dtype is bfloat16, not the old float32."""
        import kiln.engine.backends.cpu_stream as cpu_stream_mod

        calls: list[dict] = []

        class _StubBackend:
            def __init__(self):
                pass

            def load_model(self, model_path, **kwargs):
                calls.append(kwargs)

            def unload(self):
                pass

        monkeypatch.setattr(cpu_stream_mod, "CPUStreamBackend", _StubBackend)

        engine._backend_info = select_backend(prefer="cpu_stream")
        engine._load_backend(LoadModelRequest(
            request_id="l4", model_path="/tmp/ckpt", backend="cpu_stream",
        ))

        assert calls and calls[0]["dtype"] == "bfloat16"
        assert calls[0]["quant"] == "none"

    def test_load_rejects_bad_dtype_and_quant(self, cpu_stream_registered):
        """Unsupported dtype/quant must fail fast before any torch import work."""
        from kiln.engine.backends.cpu_stream import CPUStreamBackend

        b = CPUStreamBackend()

        with pytest.raises(ValueError, match="dtype"):
            b.load_model("/tmp/does-not-exist", dtype="bogus")
        with pytest.raises(ValueError, match="quant"):
            b.load_model("/tmp/does-not-exist", quant="q8_0")
