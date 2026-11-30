"""Kiln Gateway — FastAPI app, OpenAI/Anthropic-compatible API.

Agent-compat rules:
  - Anthropic streams end on message_stop (no [DONE] sentinel)
  - 15s SSE keepalive pings
  - Error envelope, not FastAPI default detail
  - Terminal-error-with-code guarantee

Security:
  - localhost bind default
  - startup API token (checked via header)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import replace
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from kiln.engine.messages import (
    CacheRebuildRequest,
    CacheRebuildResponse,
    ChatMessage,
    GenerateComplete,
    GenerateError,
    GenerateRequest,
    HealthCheck,
    HealthResponse,
    LoadModelRequest,
    ModelLoaded,
    TokenDelta,
    ToolDefinition,
    Transport,
)
from kiln.engine.metrics import MemoryBars, MetricsCollector, summarise

log = logging.getLogger(__name__)


def _generation_timeout() -> float:
    """Per-request generation deadline (seconds).

    Default 60s is fine on GPUs; low-end CPU/GGUF boxes need longer, so allow
    ``KILN_GENERATION_TIMEOUT`` to raise it without changing production default.
    """
    try:
        return float(os.environ.get("KILN_GENERATION_TIMEOUT", "60"))
    except ValueError:
        return 60.0

_PendingFut = asyncio.Future[
    HealthResponse | ModelLoaded | CacheRebuildResponse | GenerateComplete | GenerateError
]

# ---------------------------------------------------------------------------
# Request/Response schemas (OpenAI-compatible)
# ---------------------------------------------------------------------------


class OpenAIChatMessage(BaseModel):
    """OpenAI chat message object (role + content)."""
    role: str
    content: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class OpenAITool(BaseModel):
    """OpenAI tool definition object."""
    type: str = "function"
    function: dict[str, Any] = Field(default_factory=dict)


class OpenAIChatRequest(BaseModel):
    """OpenAI chat completion request envelope."""
    model: str = ""
    messages: list[OpenAIChatMessage] = []
    temperature: float = 0.7
    max_tokens: int = 512
    top_p: float = 1.0
    stream: bool = False
    tools: list[OpenAITool] | None = None
    stop: str | list[str] | None = None
    grammar: str = ""  # xgrammar / constrained-decoding spec (empty = unconstrained)


class OpenAIChoice(BaseModel):
    """A single OpenAI completion choice."""
    index: int = 0
    message: dict[str, Any] = Field(default_factory=dict)
    finish_reason: str = "stop"


class OpenAIUsage(BaseModel):
    """OpenAI token usage object."""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class OpenAIChatResponse(BaseModel):
    """OpenAI chat completion response envelope."""
    id: str = ""
    object: str = "chat.completion"
    created: int = 0
    model: str = ""
    choices: list[OpenAIChoice] = []
    usage: OpenAIUsage = Field(default_factory=OpenAIUsage)


class OpenAIModel(BaseModel):
    """OpenAI model object."""
    id: str
    object: str = "model"
    created: int = 0
    owned_by: str = "kiln"


class OpenAIModelList(BaseModel):
    """OpenAI model list response."""
    object: str = "list"
    data: list[OpenAIModel] = []


class AnthropicMessage(BaseModel):
    """Anthropic message object."""
    role: str
    content: str | list[dict[str, Any]]


class AnthropicRequest(BaseModel):
    """Anthropic-style message request envelope."""
    model: str = ""
    messages: list[AnthropicMessage] = []
    max_tokens: int = 512
    temperature: float = 0.7
    stream: bool = False
    stop_sequences: list[str] | None = None
    grammar: str = ""  # xgrammar / constrained-decoding spec (empty = unconstrained)


class AnthropicContentBlock(BaseModel):
    """A content block within an Anthropic message."""
    type: str = "text"
    text: str = ""


class AnthropicResponse(BaseModel):
    """Anthropic message response envelope."""
    id: str = ""
    type: str = "message"
    role: str = "assistant"
    content: list[AnthropicContentBlock] = []
    model: str = ""
    stop_reason: str | None = "end_turn"
    usage: dict[str, int] = Field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})


class ErrorEnvelope(BaseModel):
    """Standard error envelope returned on failures."""
    error: dict[str, Any]


def _assistant_message(resp: GenerateComplete) -> dict:
    """Render the assistant message for an OpenAI chat completion.

    A tool-calling response carries ``tool_calls`` with ``content`` set to
    ``None`` (OpenAI shape); an ordinary response carries ``content`` and no
    ``tool_calls``.
    """
    if resp.tool_calls:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": list(resp.tool_calls),
        }
    return {"role": "assistant", "content": resp.text}


# ---------------------------------------------------------------------------
# SSE helpers
# ---------------------------------------------------------------------------

_SSE_KEEPALIVE_SECONDS = 15


def _sse_format(data: dict, event: str | None = None) -> str:
    """Format a dict as an SSE message."""
    lines: list[str] = []
    if event:
        lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data)}")
    lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_gateway(
    *,
    transport: Transport,
    model_name: str = "default",
    api_token: str | None = None,
    response_transport: Transport | None = None,
    offload_stats: Callable[[], MemoryBars] | None = None,
    load_defaults: LoadModelRequest | None = None,
    auto_load: LoadModelRequest | None = None,
) -> FastAPI:
    """Create the FastAPI gateway app.

    Parameters
    ----------
    transport : Transport
        The transport seam to the engine (gateway → engine direction).
    response_transport : Transport | None
        The engine → gateway transport for the response listener.
        If None, uses ``transport`` (for testing / single-transport setups).
    model_name : str
        Default model name to expose in /v1/models.
    api_token : str | None
        If set, require this token in X-API-Token header.
    offload_stats : Callable[[], MemoryBars] | None
        Optional provider of live memory bars (wired to the engine's
        ``OffloadCoordinator.stats()``). Used by the /v1/metrics endpoint.
        When absent the memory fields report zeros.
    load_defaults : LoadModelRequest | None
        Default backing knobs for POST /v1/load (e.g. a low-RAM profile from
        ``kiln serve --low-ram``). Request-body values win, so clients can
        still override per-load.
    auto_load : LoadModelRequest | None
        When set, issue this load request once at startup so ``kiln serve
        --model`` is ready to chat without a separate POST /v1/load.
    """
    app = FastAPI(
        title="Kiln",
        description="OpenAI/Anthropic-compatible API for local models.",
        docs_url="/docs",
        redoc_url=None,
    )

    # Store state
    app.state.transport = transport
    app.state.model_name = model_name
    app.state.api_token = api_token
    app.state._pending: dict[str, _PendingFut] = {}
    app.state._response_transport = response_transport or transport
    app.state.metrics = MetricsCollector()
    app.state.offload_stats = offload_stats or (lambda: MemoryBars())

    # -----------------------------------------------------------------------
    # Auth middleware
    # -----------------------------------------------------------------------

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next: Any) -> Any:
        """Check API token if configured (constant-time compare)."""
        token = app.state.api_token
        if token and request.url.path not in ("/health", "/docs", "/openapi.json"):
            import hmac

            provided = request.headers.get("x-api-token", "")
            if not hmac.compare_digest(provided, token):
                return JSONResponse(
                    status_code=401,
                    content={"error": {"code": "unauthorized", "message": "Invalid API token"}},
                )
        return await call_next(request)

    # -----------------------------------------------------------------------
    # Health
    # -----------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """Health check — hits the engine via transport."""
        req_id = str(uuid.uuid4())
        fut: asyncio.Future[HealthResponse] = asyncio.get_event_loop().create_future()
        app.state._pending[req_id] = fut
        try:
            await transport.put(HealthCheck(request_id=req_id))
            resp = await asyncio.wait_for(fut, timeout=5.0)
            return {
                "status": resp.status,
                "model_loaded": resp.model_loaded,
                "backend": resp.backend,
            }
        except asyncio.TimeoutError:
            return {"status": "timeout", "model_loaded": False, "backend": ""}
        finally:
            app.state._pending.pop(req_id, None)

    # -----------------------------------------------------------------------
    # Models
    # -----------------------------------------------------------------------

    @app.get("/v1/metrics")
    async def metrics() -> dict[str, Any]:
        """Serving metrics summary (TTFT / tok-s / memory bars) for the dashboard."""
        return summarise(app.state.metrics.snapshot(), memory=app.state.offload_stats())

    @app.get("/v1/models")
    async def list_models() -> OpenAIModelList:
        """GET /v1/models handler — list available models."""
        return OpenAIModelList(data=[
            OpenAIModel(id=app.state.model_name, owned_by="kiln"),
        ])

    # -----------------------------------------------------------------------
    # Load model
    # -----------------------------------------------------------------------

    def _load_knob(body: dict[str, Any], name: str, default: Any) -> Any:
        """Request body wins; falling back to the server's low-RAM defaults."""
        value = body.get(name)
        return value if value is not None else default

    @app.post("/v1/load")
    async def load_model(body: dict[str, Any]) -> dict[str, Any]:
        """Load a model into the engine."""
        quant = body.get("quantization", "none")
        try:
            from kiln.quant.apply import build_quant_spec

            build_quant_spec(quant)
        except Exception as exc:
            from kiln.utils.errors import KilnError

            if isinstance(exc, KilnError):
                raise HTTPException(
                    status_code=400,
                    detail={"error": {"code": "invalid_quant", "message": exc.message}},
                )
            raise HTTPException(
                status_code=400,
                detail={"error": {"code": "invalid_quant", "message": str(exc)}},
            )
        req_id = str(uuid.uuid4())
        fut: asyncio.Future[ModelLoaded | GenerateError] = asyncio.get_event_loop().create_future()
        app.state._pending[req_id] = fut
        defaults = load_defaults or LoadModelRequest(model_path="")
        try:
            await transport.put(LoadModelRequest(
                request_id=req_id,
                model_path=body.get("model_path", "") or defaults.model_path,
                backend=_load_knob(body, "backend", defaults.backend),
                quantization=quant,
                n_ctx=_load_knob(body, "n_ctx", defaults.n_ctx),
                n_threads=_load_knob(body, "n_threads", defaults.n_threads),
                n_batch=_load_knob(body, "n_batch", defaults.n_batch),
                n_ubatch=_load_knob(body, "n_ubatch", defaults.n_ubatch),
                n_gpu_layers=_load_knob(body, "n_gpu_layers", defaults.n_gpu_layers),
                flash_attn=_load_knob(body, "flash_attn", defaults.flash_attn),
                use_mmap=_load_knob(body, "use_mmap", defaults.use_mmap),
                use_mlock=_load_knob(body, "use_mlock", defaults.use_mlock),
                kv_cache_quant=_load_knob(body, "kv_cache_quant", defaults.kv_cache_quant),
                low_ram=bool(_load_knob(body, "low_ram", defaults.low_ram)),
                tier=_load_knob(body, "tier", defaults.tier),
                prefetch_depth=_load_knob(body, "prefetch_depth", defaults.prefetch_depth),
                buffers=_load_knob(body, "buffers", defaults.buffers),
                dtype=_load_knob(body, "dtype", defaults.dtype),
                quant=_load_knob(body, "quant", defaults.quant),
            ))
            resp = await asyncio.wait_for(fut, timeout=300.0)
            if isinstance(resp, GenerateError):
                detail = {
                    "error": {"code": resp.error_code, "message": resp.error_message}
                }
                raise HTTPException(status_code=500, detail=detail)
            return {
                "status": "loaded",
                "model_path": resp.model_path,
                "backend": resp.backend,
            }
        except asyncio.TimeoutError:
            detail = {"error": {"code": "timeout", "message": "Model load timed out"}}
            raise HTTPException(status_code=504, detail=detail)
        finally:
            app.state._pending.pop(req_id, None)

    # -----------------------------------------------------------------------
    # Cache / elastic VRAM rebalance
    # -----------------------------------------------------------------------

    @app.post("/v1/cache/rebuild")
    async def cache_rebuild(body: dict[str, Any]) -> dict[str, Any]:
        """Rebalance resident cache/expert memory; returns updated usage bars.

        ``keep_fraction`` is the fraction of capacity to keep resident after
        the rebalance (default 0.5). Must be in [0, 1].
        """
        keep_fraction = body.get("keep_fraction", 0.5)
        if not isinstance(keep_fraction, (int, float)) or isinstance(keep_fraction, bool):
            raise HTTPException(
                status_code=400,
                detail={"error": {"code": "invalid_keep_fraction", "message": "must be a number"}},
            )
        if not 0.0 <= float(keep_fraction) <= 1.0:
            raise HTTPException(
                status_code=400,
                detail={"error": {"code": "invalid_keep_fraction", "message": "must be in [0, 1]"}},
            )
        req_id = str(uuid.uuid4())
        fut: asyncio.Future[CacheRebuildResponse | GenerateError] = (
            asyncio.get_event_loop().create_future()
        )
        app.state._pending[req_id] = fut
        try:
            await transport.put(CacheRebuildRequest(
                request_id=req_id,
                keep_fraction=float(keep_fraction),
            ))
            resp = await asyncio.wait_for(fut, timeout=300.0)
            if isinstance(resp, GenerateError):
                detail = {
                    "error": {"code": resp.error_code, "message": resp.error_message}
                }
                raise HTTPException(status_code=500, detail=detail)
            return {
                "status": "rebalanced",
                "evicted": resp.evicted,
                "resident": resp.resident,
                "registered": resp.registered,
                "gpu_used_bytes": resp.gpu_used_bytes,
                "gpu_capacity_bytes": resp.gpu_capacity_bytes,
                "phase": resp.phase,
            }
        except asyncio.TimeoutError:
            detail = {"error": {"code": "timeout", "message": "Cache rebuild timed out"}}
            raise HTTPException(status_code=504, detail=detail)
        finally:
            app.state._pending.pop(req_id, None)

    # -----------------------------------------------------------------------
    # OpenAI-compatible chat completions
    # -----------------------------------------------------------------------

    @app.post("/v1/chat/completions")
    async def openai_chat_completions(body: OpenAIChatRequest) -> Any:
        """OpenAI-compatible /v1/chat/completions endpoint."""
        req_id = str(uuid.uuid4())
        messages = tuple(
            ChatMessage(
                role=m.role,
                content=m.content or "",
                name=m.name,
                tool_call_id=m.tool_call_id,
                tool_calls=tuple(m.tool_calls) if m.tool_calls else (),
            )
            for m in body.messages
        )
        stop = body.stop
        if isinstance(stop, str):
            stop = (stop,)
        elif isinstance(stop, list):
            stop = tuple(stop)
        else:
            stop = ()

        tools = tuple(
            ToolDefinition(type=t.type, function=t.function)
            for t in (body.tools or [])
        )

        gen_req = GenerateRequest(
            request_id=req_id,
            model=body.model or app.state.model_name,
            messages=messages,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            top_p=body.top_p,
            stream=body.stream,
            tools=tools,
            stop=stop,
            grammar=body.grammar,
        )
        app.state.metrics.start(req_id)

        if body.stream:
            return StreamingResponse(
                _stream_openai(gen_req, transport, app.state),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # Non-streaming
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        app.state._pending[req_id] = fut
        try:
            await transport.put(gen_req)
            resp = await asyncio.wait_for(fut, timeout=_generation_timeout())
            if isinstance(resp, GenerateError):
                return JSONResponse(
                    status_code=500,
                    content={"error": {"code": resp.error_code, "message": resp.error_message}},
                )
            for _ in range(resp.usage_completion_tokens):
                app.state.metrics.token(req_id)
            return OpenAIChatResponse(
                id=f"chatcmpl-{req_id}",
                created=int(time.time()),
                model=body.model or app.state.model_name,
                choices=[OpenAIChoice(
                    message=_assistant_message(resp),
                    finish_reason=(
                        resp.finish_reason
                        or ("tool_calls" if resp.tool_calls else "stop")
                    ),
                )],
                usage=OpenAIUsage(
                    prompt_tokens=resp.usage_prompt_tokens,
                    completion_tokens=resp.usage_completion_tokens,
                ),
            )
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=504,
                content={"error": {"code": "timeout", "message": "Generation timed out"}},
            )
        finally:
            app.state._pending.pop(req_id, None)
            app.state.metrics.finish(req_id)

    # -----------------------------------------------------------------------
    # Anthropic-compatible messages
    # -----------------------------------------------------------------------

    @app.post("/v1/messages")
    async def anthropic_messages(body: AnthropicRequest) -> Any:
        """Anthropic-compatible /v1/messages endpoint."""
        req_id = str(uuid.uuid4())
        messages = tuple(
            ChatMessage(
                role=m.role,
                content=m.content if isinstance(m.content, str) else json.dumps(m.content),
            )
            for m in body.messages
        )
        stop = tuple(body.stop_sequences) if body.stop_sequences else ()

        gen_req = GenerateRequest(
            request_id=req_id,
            model=body.model or app.state.model_name,
            messages=messages,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            stream=body.stream,
            stop=stop,
            grammar=body.grammar,
        )
        app.state.metrics.start(req_id)

        if body.stream:
            return StreamingResponse(
                _stream_anthropic(gen_req, transport, app.state),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        app.state._pending[req_id] = fut
        try:
            await transport.put(gen_req)
            resp = await asyncio.wait_for(fut, timeout=_generation_timeout())
            if isinstance(resp, GenerateError):
                err_detail = {
                    "type": "error",
                    "error": {"type": "api_error", "message": resp.error_message},
                }
                return JSONResponse(status_code=500, content=err_detail)
            for _ in range(resp.usage_completion_tokens):
                app.state.metrics.token(req_id)
            return AnthropicResponse(
                id=f"msg_{req_id}",
                model=body.model or app.state.model_name,
                content=[AnthropicContentBlock(text=resp.text)],
                stop_reason="end_turn",
                usage={
                    "input_tokens": resp.usage_prompt_tokens,
                    "output_tokens": resp.usage_completion_tokens,
                },
            )
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=504,
                content={"error": {"code": "timeout", "message": "Generation timed out"}},
            )
        finally:
            app.state._pending.pop(req_id, None)
            app.state.metrics.finish(req_id)

    # -----------------------------------------------------------------------
    # Response listener (engine → gateway)
    # -----------------------------------------------------------------------

    @app.on_event("startup")  # type: ignore[no-untyped-decorator]
    async def _start_response_listener() -> None:
        """Background task that listens for engine responses."""
        asyncio.create_task(_response_loop(app.state._response_transport, app.state))
        if auto_load is not None:
            asyncio.create_task(_auto_load(auto_load, app.state))

    return app


# ---------------------------------------------------------------------------
# Streaming generators
# ---------------------------------------------------------------------------


async def _stream_openai(
    req: GenerateRequest,
    transport: Transport,
    state: Any,
) -> Any:
    """Stream OpenAI SSE format."""
    # Register future for completion
    loop = asyncio.get_event_loop()
    fut: asyncio.Future[GenerateComplete | GenerateError] = loop.create_future()
    state._pending[req.request_id] = fut
    # Create the response queue BEFORE dispatching: tokens routed to a missing
    # queue are dropped, so eager registration guarantees the engine's first
    # TokenDelta finds a sink.
    if not hasattr(state, "_response_queues"):
        state._response_queues = {}
    state._response_queues[req.request_id] = asyncio.Queue()

    await transport.put(req)

    last_send = time.time()
    try:
        while True:
            try:
                # Wait for next token or timeout for keepalive
                token_coro = _get_next_token(
                    req.request_id, transport, state
                )
                msg = await asyncio.wait_for(
                    token_coro, timeout=_SSE_KEEPALIVE_SECONDS
                )
                if msg is None:
                    # Timeout — send keepalive
                    if time.time() - last_send >= _SSE_KEEPALIVE_SECONDS:
                        yield _sse_format({}, event="ping")
                        last_send = time.time()
                    continue

                last_send = time.time()
                if isinstance(msg, TokenDelta):
                    if msg.token:
                        state.metrics.token(req.request_id)
                    delta: dict[str, Any] = {}
                    if msg.token:
                        delta["content"] = msg.token
                    if msg.tool_calls:
                        delta["tool_calls"] = list(msg.tool_calls)
                    chunk = {
                        "id": f"chatcmpl-{req.request_id}",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": req.model,
                        "choices": [{
                            "index": 0,
                            "delta": delta,
                            "finish_reason": msg.finish_reason,
                        }],
                    }
                    yield _sse_format(chunk, event="message")
                    if msg.finish_reason:
                        break
                elif isinstance(msg, GenerateComplete):
                    break
                elif isinstance(msg, GenerateError):
                    error_chunk = {
                        "error": {"code": msg.error_code, "message": msg.error_message},
                    }
                    yield _sse_format(error_chunk, event="error")
                    break
            except asyncio.TimeoutError:
                # Keepalive ping
                if time.time() - last_send >= _SSE_KEEPALIVE_SECONDS:
                    yield _sse_format({}, event="ping")
                    last_send = time.time()
    finally:
        state._pending.pop(req.request_id, None)
        # Drop the per-request queue so one entry does not leak per streamed
        # request (and late messages find no queue -> safely ignored).
        if hasattr(state, "_response_queues"):
            state._response_queues.pop(req.request_id, None)
        state.metrics.finish(req.request_id)
        yield "data: [DONE]\n\n"


async def _stream_anthropic(
    req: GenerateRequest,
    transport: Transport,
    state: Any,
) -> Any:
    """Stream Anthropic SSE format.

    Anthropic rules:
      - message_start → content_block_delta → message_stop
      - NO [DONE] sentinel
    """
    loop = asyncio.get_event_loop()
    fut: asyncio.Future[GenerateComplete | GenerateError] = loop.create_future()
    state._pending[req.request_id] = fut
    if not hasattr(state, "_response_queues"):
        state._response_queues = {}
    state._response_queues[req.request_id] = asyncio.Queue()

    await transport.put(req)

    # Message start event
    yield _sse_format({
        "type": "message_start",
        "message": {
            "id": f"msg_{req.request_id}",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": req.model,
            "stop_reason": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }, event="message_start")

    last_send = time.time()
    try:
        while True:
            try:
                token_coro = _get_next_token(
                    req.request_id, transport, state
                )
                msg = await asyncio.wait_for(
                    token_coro, timeout=_SSE_KEEPALIVE_SECONDS
                )
                if msg is None:
                    if time.time() - last_send >= _SSE_KEEPALIVE_SECONDS:
                        yield _sse_format({}, event="ping")
                        last_send = time.time()
                    continue

                last_send = time.time()
                if isinstance(msg, TokenDelta) and msg.token:
                    state.metrics.token(req.request_id)
                    yield _sse_format({
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": msg.token},
                    }, event="content_block_delta")
                elif isinstance(msg, GenerateComplete):
                    break
                elif isinstance(msg, GenerateError):
                    yield _sse_format({
                        "type": "error",
                        "error": {"type": "api_error", "message": msg.error_message},
                    }, event="error")
                    break
            except asyncio.TimeoutError:
                if time.time() - last_send >= _SSE_KEEPALIVE_SECONDS:
                    yield _sse_format({}, event="ping")
                    last_send = time.time()
    finally:
        state._pending.pop(req.request_id, None)
        if hasattr(state, "_response_queues"):
            state._response_queues.pop(req.request_id, None)
        state.metrics.finish(req.request_id)
        # Anthropic: message_stop, NOT [DONE]
        yield _sse_format({"type": "message_stop"}, event="message_stop")


async def _get_next_token(
    request_id: str,
    transport: Transport,
    state: Any,
) -> TokenDelta | GenerateComplete | GenerateError | None:
    """Get the next token from the engine response queue.

    This is a simplified implementation.  In production, the engine
    would push to a per-request queue.  For V1, we use a shared
    response queue pattern.
    """
    # In the fused single-process design, the engine and gateway
    # share the event loop.  The engine pushes responses to a
    # per-request asyncio.Queue.
    q = getattr(state, "_response_queues", {}).get(request_id)
    if q is None:
        # Create the queue on first access. Unbounded on purpose: a bounded
        # queue with put_nowait (see _route_to_queue) would silently drop a
        # terminal GenerateComplete when full, hanging the SSE stream forever.
        if not hasattr(state, "_response_queues"):
            state._response_queues = {}
        q = asyncio.Queue()
        state._response_queues[request_id] = q
    try:
        return await asyncio.wait_for(q.get(), timeout=0.1)
    except asyncio.TimeoutError:
        return None


# ---------------------------------------------------------------------------
# Response routing (called by engine callback)
# ---------------------------------------------------------------------------


def _resolve_pending(state: Any, msg: Any) -> None:
    """Resolve a non-streaming request waiter, if one is waiting.

    The blocking endpoints (``/health``, ``/v1/load``, non-streaming chat)
    await a future stored in ``state._pending[request_id]``. A terminal
    engine response must resolve that future so the handler returns instead
    of hanging until its timeout. If no waiter exists, the message is
    stream-only and safely ignored here.
    """
    fut = getattr(state, "_pending", {}).get(msg.request_id)
    if fut is not None and not fut.done():
        fut.set_result(msg)
        state._pending.pop(msg.request_id, None)


def route_response(
    state: Any,
    msg: (
        TokenDelta
        | HealthResponse
        | ModelLoaded
        | CacheRebuildResponse
        | GenerateComplete
        | GenerateError
    ),
) -> None:
    """Route an engine response to the correct request waiter.

    Called by the engine when it produces a response.

    Streaming generations drain ``TokenDelta``/terminal from a per-request
    queue; non-streaming requests (``/health``, ``/v1/load``,
    ``/v1/cache/rebuild``) await a pending future. A terminal message
    resolves whichever sink is active, so both paths share one routing
    function (no per-endpoint special casing).
    """
    if isinstance(msg, TokenDelta):
        _route_to_queue(state, msg)
        return
    # Terminal for streaming: push to the per-request queue too.
    if isinstance(msg, (GenerateComplete, GenerateError, CacheRebuildResponse)):
        _route_to_queue(state, msg)
    _resolve_pending(state, msg)


def _route_to_queue(state: Any, msg: Any) -> None:
    """Push to a streaming per-request queue.

    Per-request queues are unbounded (see _get_next_token), so put_nowait
    never raises and a terminal GenerateComplete/GenerateError can never be
    dropped — a drop would have left the SSE client pinging forever.
    """
    q = getattr(state, "_response_queues", {}).get(msg.request_id)
    if q is not None:
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:  # pragma: no cover — unbounded queues
            log.warning("Response queue full for request %s", msg.request_id)


async def _response_loop(transport: Transport, state: Any) -> None:
    """Background loop that reads from the engine→gateway transport
    and routes each message to the correct per-request queue.

    This is the fused single-process bridge (A1). In the future ZMQ
    split, this loop would be replaced by a ZMQ subscriber.
    """
    while True:
        try:
            msg = await transport.get()
            route_response(state, msg)
        except asyncio.CancelledError:
            break
        except Exception:
            log.exception("Error in response loop")


async def _auto_load(req: LoadModelRequest, state: Any) -> None:
    """Load ``--model`` once at startup using the existing response loop."""
    req_id = f"auto-load-{uuid.uuid4()}"
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    state._pending[req_id] = fut
    try:
        await state.transport.put(replace(req, request_id=req_id))
        resp = await asyncio.wait_for(fut, timeout=300.0)
        if isinstance(resp, GenerateError):
            log.error("auto-load failed: %s: %s", resp.error_code, resp.error_message)
        else:
            log.info("auto-loaded backend=%s model=%s", resp.backend, resp.model_path)
    except asyncio.TimeoutError:
        log.error("auto-load timed out for %s", req.model_path)
    finally:
        state._pending.pop(req_id, None)
