"""Tests for engine.gateway — testable pieces without a running engine."""

import asyncio
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient

from kiln.engine.gateway import _auto_load, _sse_format, create_gateway, route_response
from kiln.engine.messages import (
    CacheRebuildRequest,
    CacheRebuildResponse,
    GenerateComplete,
    GenerateError,
    GenerateRequest,
    HealthCheck,
    HealthResponse,
    LoadModelRequest,
    ModelLoaded,
    QueueTransport,
    TokenDelta,
)
from kiln.engine.metrics import MemoryBars


async def _get(app, path, **kw):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.get(path, **kw)


async def _stream_lines(app, payload: dict) -> list[str]:
    """POST /v1/chat/completions streaming and collect data: lines."""
    out: list[str] = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        async with c.stream(
            "POST", "/v1/chat/completions", json=payload
        ) as r:
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    out.append(line)
            return out


class TestModelsEndpoint:
    async def test_list_models(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="test-model")
        r = await _get(app, "/v1/models")
        assert r.status_code == 200
        assert r.json()["data"][0]["id"] == "test-model"


class TestHealthEndpoint:
    async def test_timeout_without_engine(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m")
        r = await _get(app, "/health")
        assert r.status_code == 200
        assert r.json()["status"] == "timeout"


class TestMetricsEndpoint:
    async def test_empty_summary(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m")
        r = await _get(app, "/v1/metrics")
        assert r.status_code == 200
        assert r.json()["requests"] == 0.0

    async def test_offload_stats_feed_memory_bars(self):
        t = QueueTransport(maxsize=4)

        def provider() -> MemoryBars:
            return MemoryBars(
                gpu_used_bytes=5 << 30,
                gpu_capacity_bytes=8 << 30,
                resident_experts=6,
                registered_experts=12,
                phase="decode",
            )

        app = create_gateway(transport=t, model_name="m", offload_stats=provider)
        r = await _get(app, "/v1/metrics")
        assert r.status_code == 200
        body = r.json()
        assert body["gpu_used_bytes"] == float(5 << 30)
        assert body["gpu_capacity_bytes"] == float(8 << 30)
        assert body["resident_experts"] == 6.0
        assert body["registered_experts"] == 12.0
        assert body["phase"] == "decode"


class TestAuthMiddleware:
    async def test_no_token_by_default(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/v1/models")).status_code == 200

    async def test_token_required(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m", api_token="secret")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/v1/models")).status_code == 401
            r = await c.get("/v1/models", headers={"X-API-Token": "secret"})
            assert r.status_code == 200
            r = await c.get("/v1/models", headers={"X-API-Token": "wrong"})
            assert r.status_code == 401

    async def test_health_skips_auth(self):
        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m", api_token="secret")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/health")).status_code == 200


class TestSSEFormat:
    def test_basic(self):
        out = _sse_format({"a": 1})
        assert "data: " in out
        assert '"a": 1' in out

    def test_with_event(self):
        out = _sse_format({}, event="ping")
        assert "event: ping" in out


class TestStreamingEndToEnd:
    """Whole-path streaming: >256 tokens + terminal must survive the queue."""

    async def test_long_stream_loses_no_tokens(self):
        n_tokens = 300  # exceeds the old bounded queue size of 256
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    for i in range(n_tokens):
                        await resp_t.put(TokenDelta(
                            request_id=msg.request_id, token=f"tok{i}"
                        ))
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id, text="", finish_reason="stop"
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            payload = {
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "max_tokens": n_tokens,
            }
            lines = await asyncio.wait_for(_stream_lines(app, payload), timeout=15)
        finally:
            task.cancel()
            listener.cancel()

        chunks = [
            line for line in lines
            if '"delta"' in line and '"content"' in line
        ]
        assert len(chunks) == n_tokens, f"dropped tokens: got {len(chunks)}/{n_tokens}"
        assert any("data: [DONE]" == line for line in lines)

    async def test_stream_cleans_up_response_queue(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await resp_t.put(TokenDelta(request_id=msg.request_id, token="a"))
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id, text="", finish_reason="stop"
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            payload = {
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
            await asyncio.wait_for(_stream_lines(app, payload), timeout=10)
        finally:
            task.cancel()
            listener.cancel()
        assert app.state._response_queues == {}


class TestRouteResponse:
    def test_routes_to_queue(self):
        q = asyncio.Queue()
        state = type("S", (), {"_response_queues": {"r1": q}})()
        route_response(state, GenerateComplete(request_id="r1", text="ok"))
        assert q.get_nowait().text == "ok"

    def test_routes_error(self):
        q = asyncio.Queue()
        state = type("S", (), {"_response_queues": {"r1": q}})()
        err = GenerateError(
            request_id="r1", error_code="err", error_message="boom"
        )
        route_response(state, err)
        msg = q.get_nowait()
        assert msg.error_code == "err"

    def test_missing_queue_noop(self):
        state = type("S", (), {"_response_queues": {}})()
        route_response(state, GenerateComplete(request_id="x", text="x"))

    def test_full_queue_noop(self):
        q = asyncio.Queue(maxsize=1)
        q.put_nowait(GenerateComplete(request_id="r1"))
        state = type("S", (), {"_response_queues": {"r1": q}})()
        # Should not raise — just logs warning
        route_response(state, GenerateComplete(request_id="r1", text="overfill"))


class TestPendingResolution:
    """route_response must resolve the blocking endpoint futures.

    Regression: /health, /v1/load and non-streaming chat awaited a future in
    state._pending that route_response never set_result, so every such call
    hung until its timeout even with a live engine.
    """

    def _state(self, pending: dict | None = None):
        return type("S", (), {"_response_queues": {}, "_pending": pending or {}})()

    async def test_health_response_resolves(self):
        fut = asyncio.get_running_loop().create_future()
        state = self._state({"h1": fut})
        route_response(state, HealthResponse(request_id="h1", status="ok", backend="cuda"))
        assert fut.done()
        assert fut.result().status == "ok"
        assert "h1" not in state._pending

    async def test_model_loaded_resolves(self):
        fut = asyncio.get_running_loop().create_future()
        state = self._state({"l1": fut})
        route_response(state, ModelLoaded(request_id="l1", model_path="/m", backend="cuda"))
        assert fut.done()
        assert fut.result().model_path == "/m"
        assert "l1" not in state._pending

    async def test_generate_complete_resolves_and_queues(self):
        fut = asyncio.get_running_loop().create_future()
        q = asyncio.Queue()
        state = type("S", (), {"_response_queues": {"g1": q}, "_pending": {"g1": fut}})()
        route_response(state, GenerateComplete(request_id="g1", text="done"))
        assert fut.done()
        assert fut.result().text == "done"
        assert q.get_nowait().text == "done"

    async def test_generate_error_resolves_and_queues(self):
        fut = asyncio.get_running_loop().create_future()
        q = asyncio.Queue()
        state = type("S", (), {"_response_queues": {"g2": q}, "_pending": {"g2": fut}})()
        route_response(state, GenerateError(request_id="g2", error_code="e", error_message="m"))
        assert fut.done()
        assert fut.result().error_code == "e"
        assert q.get_nowait().error_code == "e"

    async def test_token_delta_never_resolves_pending(self):
        fut = asyncio.get_running_loop().create_future()
        q = asyncio.Queue()
        state = type("S", (), {"_response_queues": {"s1": q}, "_pending": {"s1": fut}})()
        route_response(state, TokenDelta(request_id="s1", token="a"))
        assert not fut.done()
        assert q.get_nowait().token == "a"

    async def test_unknown_pending_id_noop(self):
        fut = asyncio.get_running_loop().create_future()
        state = self._state({"real": fut})
        route_response(state, HealthResponse(request_id="other", status="ok"))
        assert not fut.done()


class TestGrammarPassthrough:
    async def test_grammar_flows_to_engine(self):
        import asyncio

        from kiln.engine.messages import GenerateRequest

        t = QueueTransport(maxsize=4)
        app = create_gateway(transport=t, model_name="m")
        captured: asyncio.Queue = asyncio.Queue()

        async def drain() -> None:
            await captured.put(await t.get())

        task = asyncio.create_task(drain())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            try:
                await c.post(
                    "/v1/chat/completions",
                    json={"messages": [{"role": "user", "content": "hi"}], "grammar": "[a-z]+"},
                    timeout=0.5,
                )
            except Exception:
                pass
        req = await asyncio.wait_for(captured.get(), timeout=2)
        assert isinstance(req, GenerateRequest)
        assert req.grammar == "[a-z]+"
        task.cancel()


class TestRoundTrip:
    """End-to-end gateway ⇄ engine round trips over the transport seam.

    Regression: blocking endpoints (/health, /v1/load) awaited a pending
    future that route_response never resolved, so they hung until timeout
    even when a live engine replied. These tests drive a real request out to
    a responding engine side and assert the gateway resolves normally.
    """

    async def _run(self, request_transport, response_transport, handler, **client_kw):
        app = create_gateway(
            transport=request_transport,
            response_transport=response_transport,
            model_name="m",
        )
        stopped = asyncio.Event()

        async def engine() -> None:
            # Reads gateway → engine requests and replies on the opposite
            # transport, imitating Engine.run().
            while True:
                msg = await request_transport.get()
                resp = await handler(msg)
                if resp is not None:
                    await response_transport.put(resp)

        task = asyncio.create_task(engine())
        # ASGITransport does not fire FastAPI's on_event("startup"), so start
        # the engine→gateway response bridge explicitly (as cli.serve does for
        # the real uvicorn runtime).
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(response_transport, app.state))
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t", **client_kw
            ) as c:
                yield c, app
        finally:
            task.cancel()
            listener.cancel()
            stopped.set()

    async def test_health_round_trip(self):
        async def _go():
            async def handler(msg):
                if isinstance(msg, HealthCheck):
                    return HealthResponse(
                        request_id=msg.request_id,
                        status="ok",
                        model_loaded=True,
                        backend="cuda",
                    )
                return None

            gen = self._run(QueueTransport(maxsize=4), QueueTransport(maxsize=4), handler)
            async for client, app in gen:
                r = await client.get("/health")
                assert r.status_code == 200
                body = r.json()
                assert body["status"] == "ok"
                assert body["model_loaded"] is True
                assert body["backend"] == "cuda"
                return r

        r = await asyncio.wait_for(_go(), timeout=10)
        assert r is not None

    async def test_load_round_trip(self):
        async def _go():
            async def handler(msg):
                if isinstance(msg, LoadModelRequest):
                    return ModelLoaded(
                        request_id=msg.request_id,
                        model_path=msg.model_path,
                        backend="cuda",
                    )
                return None

            gen = self._run(QueueTransport(maxsize=4), QueueTransport(maxsize=4), handler)
            async for client, app in gen:
                r = await client.post(
                    "/v1/load",
                    json={"model_path": "/tmp/m", "quantization": "none"},
                )
                assert r.status_code == 200
                body = r.json()
                assert body["status"] == "loaded"
                assert body["backend"] == "cuda"
                return r

        r = await asyncio.wait_for(_go(), timeout=10)
        assert r is not None

    async def test_load_passes_cpu_knobs_through(self):
        captured: list[LoadModelRequest] = []

        async def _go():
            async def handler(msg):
                if isinstance(msg, LoadModelRequest):
                    captured.append(msg)
                    return ModelLoaded(
                        request_id=msg.request_id,
                        model_path=msg.model_path,
                        backend="cpu",
                    )
                return None

            gen = self._run(QueueTransport(maxsize=4), QueueTransport(maxsize=4), handler)
            async for client, app in gen:
                r = await client.post(
                    "/v1/load",
                    json={
                        "model_path": "/tmp/m.gguf",
                        "quantization": "none",
                        "n_ctx": 1024,
                        "n_threads": 4,
                        "n_batch": 128,
                        "n_ubatch": 640,
                        "n_gpu_layers": 99,
                        "flash_attn": True,
                        "use_mmap": True,
                        "use_mlock": False,
                        "kv_cache_quant": "q8_0",
                    },
                )
                assert r.status_code == 200
                return r

        await asyncio.wait_for(_go(), timeout=10)
        assert len(captured) == 1
        req = captured[0]
        assert req.model_path == "/tmp/m.gguf"
        assert req.n_ctx == 1024
        assert req.n_threads == 4
        assert req.n_batch == 128
        assert req.n_ubatch == 640
        assert req.n_gpu_layers == 99
        assert req.flash_attn is True
        assert req.use_mmap is True
        assert req.use_mlock is False
        assert req.kv_cache_quant == "q8_0"

    async def test_load_passes_low_ram_through(self):
        captured: list[LoadModelRequest] = []

        async def _go():
            async def handler(msg):
                if isinstance(msg, LoadModelRequest):
                    captured.append(msg)
                    return ModelLoaded(
                        request_id=msg.request_id,
                        model_path=msg.model_path,
                        backend="cpu_stream",
                    )
                return None

            gen = self._run(QueueTransport(maxsize=4), QueueTransport(maxsize=4), handler)
            async for client, app in gen:
                r = await client.post(
                    "/v1/load",
                    json={
                        "model_path": "/tmp/model",
                        "quantization": "none",
                        "backend": "cpu_stream",
                        "low_ram": True,
                    },
                )
                assert r.status_code == 200
                return r

        await asyncio.wait_for(_go(), timeout=10)
        assert len(captured) == 1
        req = captured[0]
        assert req.backend == "cpu_stream"
        assert req.low_ram is True

    async def test_load_passes_stream_knobs_through(self):
        """tier/prefetch_depth/buffers must flow through /v1/load."""
        captured: list[LoadModelRequest] = []

        async def _go():
            async def handler(msg):
                if isinstance(msg, LoadModelRequest):
                    captured.append(msg)
                    return ModelLoaded(
                        request_id=msg.request_id,
                        model_path=msg.model_path,
                        backend="cpu_stream",
                    )
                return None

            gen = self._run(QueueTransport(maxsize=4), QueueTransport(maxsize=4), handler)
            async for client, app in gen:
                r = await client.post(
                    "/v1/load",
                    json={
                        "model_path": "/tmp/model",
                        "quantization": "none",
                        "backend": "cpu_stream",
                        "tier": "disk",
                        "prefetch_depth": 3,
                        "buffers": 4,
                    },
                )
                assert r.status_code == 200
                return r

        await asyncio.wait_for(_go(), timeout=10)
        req = captured[0]
        assert req.tier == "disk"
        assert req.prefetch_depth == 3
        assert req.buffers == 4


    async def test_load_defaults_fill_missing_knobs(self):
        captured: list[LoadModelRequest] = []
        defaults = LoadModelRequest(
            model_path="/default/model.gguf",
            backend="cpu",
            n_ctx=1024,
            n_batch=128,
            n_ubatch=640,
            n_gpu_layers=99,
            flash_attn=True,
            use_mmap=True,
            use_mlock=False,
            kv_cache_quant="q8_0",
        )
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(
            transport=req_t,
            response_transport=resp_t,
            model_name="m",
            load_defaults=defaults,
        )

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, LoadModelRequest):
                    await resp_t.put(
                        ModelLoaded(
                            request_id=msg.request_id,
                            model_path=msg.model_path,
                            backend="cpu",
                        )
                    )
                    captured.append(msg)

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t"
            ) as c:
                # No knobs in the body: defaults must apply.
                r = await c.post("/v1/load", json={"quantization": "none"})
                assert r.status_code == 200
        finally:
            task.cancel()
            listener.cancel()

        assert len(captured) == 1
        req = captured[0]
        assert req.model_path == "/default/model.gguf"
        assert req.backend == "cpu"
        assert req.n_ctx == 1024
        assert req.n_batch == 128
        assert req.n_ubatch == 640
        assert req.n_gpu_layers == 99
        assert req.flash_attn is True
        assert req.kv_cache_quant == "q8_0"
        # A TokenDelta for a streaming request must never resolve an unrelated
        # pending waiter, and a non-streaming chat waiter still resolves.
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await resp_t.put(
                        GenerateComplete(
                            request_id=msg.request_id, text="hi there", finish_reason="stop"
                        )
                    )

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await asyncio.wait_for(
                    c.post(
                        "/v1/chat/completions",
                        json={"messages": [{"role": "user", "content": "say hi"}], "stream": False},
                    ),
                    timeout=10,
                )
                assert r.status_code == 200
                assert "hi there" in r.text
        finally:
            task.cancel()
            listener.cancel()

    async def test_cache_rebuild_round_trip(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")
        captured = asyncio.Queue()

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, CacheRebuildRequest):
                    await captured.put(msg)
                    await resp_t.put(
                        CacheRebuildResponse(
                            request_id=msg.request_id,
                            evicted=3,
                            resident=6,
                            registered=12,
                            gpu_used_bytes=5 << 30,
                            gpu_capacity_bytes=8 << 30,
                            phase="decode",
                        )
                    )

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await asyncio.wait_for(
                    c.post("/v1/cache/rebuild", json={"keep_fraction": 0.5}),
                    timeout=10,
                )
            req = await asyncio.wait_for(captured.get(), timeout=2)
            assert isinstance(req, CacheRebuildRequest)
            assert req.keep_fraction == 0.5
            assert r.status_code == 200
            body = r.json()
            assert body["status"] == "rebalanced"
            assert body["evicted"] == 3
            assert body["resident"] == 6
            assert body["gpu_used_bytes"] == 5 << 30
            assert body["gpu_capacity_bytes"] == 8 << 30
        finally:
            task.cancel()
            listener.cancel()

    async def test_cache_rebuild_rejects_bad_fraction(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            # Never reply: validation must reject before any request is sent.
            await asyncio.sleep(0)

        task = asyncio.create_task(engine())
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                for bad in (1.5, -0.1, "x"):
                    r = await c.post("/v1/cache/rebuild", json={"keep_fraction": bad})
                    assert r.status_code == 400
                    assert "invalid_keep_fraction" in r.text
        finally:
            task.cancel()


class TestToolDispatch:
    """Gateway renders engine-produced tool_calls in OpenAI shape."""

    def _tool_call(self, name: str = "get_weather") -> dict:
        return {
            "id": "call_abc123",
            "type": "function",
            "function": {"name": name, "arguments": '{"city": "Paris"}'},
        }

    async def test_non_streaming_renders_tool_calls(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")
        captured = asyncio.Queue()

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await captured.put(msg)
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id,
                        text="<|function_call|>...",
                        finish_reason="tool_calls",
                        tool_calls=(self._tool_call(),),
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await asyncio.wait_for(
                    c.post(
                        "/v1/chat/completions",
                        json={
                            "messages": [{"role": "user", "content": "weather?"}],
                            "tools": [{"type": "function", "function": {"name": "get_weather"}}],
                            "stream": False,
                        },
                    ),
                    timeout=10,
                )
        finally:
            task.cancel()
            listener.cancel()

        assert r.status_code == 200
        body = r.json()
        msg = body["choices"][0]["message"]
        assert msg["role"] == "assistant"
        assert msg["content"] is None
        assert msg["tool_calls"][0]["function"]["name"] == "get_weather"
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        # tools reach the engine verbatim
        req = await asyncio.wait_for(captured.get(), timeout=2)
        assert req.tools and req.tools[0].function["name"] == "get_weather"

    async def test_non_streaming_plain_text_unaffected(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id, text="plain answer", finish_reason="stop"
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await asyncio.wait_for(
                    c.post(
                        "/v1/chat/completions",
                        json={"messages": [{"role": "user", "content": "hi"}]},
                    ),
                    timeout=10,
                )
        finally:
            task.cancel()
            listener.cancel()

        body = r.json()
        assert body["choices"][0]["message"]["content"] == "plain answer"
        assert "tool_calls" not in body["choices"][0]["message"]

    async def test_streaming_emits_tool_calls_delta(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await resp_t.put(TokenDelta(request_id=msg.request_id, token="<|function"))
                    await resp_t.put(TokenDelta(
                        request_id=msg.request_id,
                        token="",
                        finish_reason="tool_calls",
                        tool_calls=(self._tool_call(),),
                    ))
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id, text="", finish_reason="tool_calls",
                        tool_calls=(self._tool_call(),),
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            payload = {
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [{"type": "function", "function": {"name": "get_weather"}}],
                "stream": True,
            }
            lines = await asyncio.wait_for(_stream_lines(app, payload), timeout=10)
        finally:
            task.cancel()
            listener.cancel()

        tc_deltas = [
            line for line in lines
            if '"tool_calls"' in line
        ]
        assert len(tc_deltas) >= 1
        import json as _json
        chunk = _json.loads(tc_deltas[0].split("data: ", 1)[1])
        delta = chunk["choices"][0]["delta"]
        assert delta["tool_calls"][0]["function"]["name"] == "get_weather"
        assert any("data: [DONE]" == line for line in lines)

    async def test_tool_results_round_trip_to_engine(self):
        """Tool-role messages with tool_call_id flow through unchanged."""
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")
        captured = asyncio.Queue()

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await captured.put(msg)
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id, text="18C", finish_reason="stop"
                    ))

        task = asyncio.create_task(engine())
        from kiln.engine.gateway import _response_loop

        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                await asyncio.wait_for(
                    c.post(
                        "/v1/chat/completions",
                        json={
                            "messages": [
                                {"role": "user", "content": "weather in Paris?"},
                                {"role": "assistant", "content": None, "tool_calls": [
                                    {"id": "c1", "type": "function",
                                     "function": {"name": "get_weather", "arguments": "{}"}},
                                ]},
                                {"role": "tool", "tool_call_id": "c1", "content": '{"temp": 18}'},
                            ],
                        },
                    ),
                    timeout=10,
                )
        finally:
            task.cancel()
            listener.cancel()

        req = await asyncio.wait_for(captured.get(), timeout=2)
        assistant = [m for m in req.messages if m.role == "assistant"][0]
        assert assistant.tool_calls and assistant.tool_calls[0]["id"] == "c1"
        tool_msg = [m for m in req.messages if m.role == "tool"][0]
        assert tool_msg.tool_call_id == "c1"
        assert tool_msg.content == '{"temp": 18}'


class TestNonStreamingMetrics:
    async def test_non_streaming_chat_records_ttft(self):
        req_t = QueueTransport(maxsize=4)
        resp_t = QueueTransport(maxsize=4)
        app = create_gateway(transport=req_t, response_transport=resp_t, model_name="m")

        async def engine() -> None:
            while True:
                msg = await req_t.get()
                if isinstance(msg, GenerateRequest):
                    await asyncio.sleep(0.01)
                    await resp_t.put(GenerateComplete(
                        request_id=msg.request_id,
                        text="answer",
                        finish_reason="stop",
                        usage_prompt_tokens=2,
                        usage_completion_tokens=4,
                    ))

        from kiln.engine.gateway import _response_loop

        task = asyncio.create_task(engine())
        listener = asyncio.create_task(_response_loop(resp_t, app.state))
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await asyncio.wait_for(
                    c.post("/v1/chat/completions",
                           json={"messages": [{"role": "user", "content": "hi"}]}),
                    timeout=10,
                )
                assert r.status_code == 200
                summary = (await c.get("/v1/metrics")).json()
        finally:
            task.cancel()
            listener.cancel()

        assert summary["requests"] == 1.0
        assert summary["avg_ttft"] is not None
        assert summary["avg_ttft"] > 0
        assert summary["avg_tokens_per_second"] > 0


class TestAutoLoad:
    def test_serve_help_exposes_opt_out(self):
        from typer.testing import CliRunner

        from kiln.cli import app

        result = CliRunner().invoke(app, ["serve", "--help"])
        assert result.exit_code == 0
        assert "--no-auto-load" in result.stdout

    async def test_auto_load_enqueues_model_and_resolves(self):
        class _Transport:
            def __init__(self):
                self.msg = None

            async def put(self, msg):
                self.msg = msg

        transport = _Transport()
        state = SimpleNamespace(transport=transport, _pending={})
        req = LoadModelRequest(request_id="original", model_path="/model", backend="cpu")

        task = asyncio.create_task(_auto_load(req, state))
        await asyncio.sleep(0)
        assert transport.msg is not None
        assert transport.msg.model_path == "/model"
        assert transport.msg.backend == "cpu"
        request_id = transport.msg.request_id
        assert request_id in state._pending
        state._pending[request_id].set_result(
            ModelLoaded(request_id=request_id, model_path="/model", backend="cpu")
        )
        await asyncio.wait_for(task, timeout=2)
        assert request_id not in state._pending
