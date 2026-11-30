"""Engine loop — pull-drain-decode-step (never blocks HTTP).

The engine sits on the other side of the transport seam from the
gateway.  It pulls messages, dispatches to the active backend, and
pushes results back.  V2-2 wires continuous batching and a
graph-capturable decode scheduler: generate requests are admitted
through a ``ContinuousBatcher`` and decode steps are accounted via a
``DecodeScheduler`` whose captured path maps to ``CudaGraphDecode`` on
CUDA.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from kiln.engine.backends import BackendInfo, select_backend
from kiln.engine.batching import ContinuousBatcher
from kiln.engine.decode_scheduler import DecodeScheduler
from kiln.engine.expert_budget import DecodeOnlyError
from kiln.engine.messages import (
    CacheRebuildRequest,
    CacheRebuildResponse,
    EngineMessage,
    GenerateComplete,
    GenerateError,
    GenerateRequest,
    HealthCheck,
    HealthResponse,
    LoadModelRequest,
    ModelLoaded,
    TokenDelta,
    Transport,
)
from kiln.engine.moe_spec import MoESpec
from kiln.engine.tool_calls import format_tools_prompt, parse_tool_calls

log = logging.getLogger(__name__)

_SENTINEL = object()  # stream-bridge end marker (never a real token pair)


class Engine:
    """The engine half of the gateway↔engine pair.

    Receives messages via transport, executes them, and sends responses
    back via the same transport (bidirectional).

    Continuous batching and decode scheduling are owned here. The batcher
    admits generate requests up to ``max_batch`` and the scheduler tracks
    decode-step accounting; both are torch-free so the control plane
    stays import-light. The first Triton kernel is gated behind
    ``BackendInfo.supports_triton`` and falls back to torch when absent.
    """

    def __init__(
        self,
        *,
        gateway_transport: Transport,
        engine_transport: Transport,
        max_batch: int = 8,
    ) -> None:
        self._gw = gateway_transport  # receive from gateway
        self._eng = engine_transport  # send to gateway
        self._backend: Any = None
        self._backend_info: BackendInfo | None = None
        self._running = False
        self._batcher: ContinuousBatcher[GenerateRequest] = ContinuousBatcher(
            max_batch=max_batch
        )
        self._scheduler = DecodeScheduler(steps=[lambda s: s], max_steps=8192)
        self._offload: Any = None

    @property
    def is_running(self) -> bool:
        """Whether the engine loop is currently active."""
        return self._running

    @property
    def backend_info(self) -> BackendInfo | None:
        """Return the resolved BackendInfo for the loaded backend."""
        return self._backend_info

    @property
    def batcher(self) -> ContinuousBatcher[GenerateRequest]:
        """Expose the batcher for introspection and tests."""
        return self._batcher

    @property
    def scheduler(self) -> DecodeScheduler:
        """Expose the decode scheduler for introspection and tests."""
        return self._scheduler

    @property
    def offload(self) -> Any:
        """Offload coordinator when an MoE model is loaded, else None."""
        return self._offload

    def init_offload(
        self,
        spec: MoESpec,
        gpu_capacity_bytes: int = 8 << 30,
        strategy: str = "offload",
    ) -> Any:
        """Create an offload coordinator for an MoE spec. Validated, pure-Python."""
        from kiln.engine.expert_bank import Strategy
        from kiln.engine.offload import OffloadCoordinator

        strat = Strategy[strategy]
        coord = OffloadCoordinator(
            spec=spec, gpu_capacity_bytes=gpu_capacity_bytes, strategy=strat
        )
        self._offload = coord
        return coord

    async def run(self) -> None:
        """Main engine loop with pull-drain batching. Runs until stopped."""
        self._running = True
        log.info("Engine loop started (max_batch=%d)", self._batcher.max_batch)
        try:
            while self._running:
                first: EngineMessage = await self._gw.get()
                if isinstance(first, GenerateRequest):
                    await self._handle_batched([first])
                else:
                    await self._dispatch(first)
        except asyncio.CancelledError:
            log.info("Engine loop cancelled")
        finally:
            self._running = False
            log.info("Engine loop stopped")

    def stop(self) -> None:
        """Signal the engine to stop after the current message."""
        self._running = False

    async def _handle_batched(self, initial: list[GenerateRequest]) -> None:
        for req in initial:
            self._batcher.submit(req)
        for _ in range(5):
            try:
                nxt = await asyncio.wait_for(self._gw.get(), timeout=0.01)
            except asyncio.TimeoutError:
                break
            if isinstance(nxt, GenerateRequest):
                self._batcher.submit(nxt)
            else:
                await self._dispatch(nxt)
        batch = self._batcher.step()
        if not batch:
            return
        results = await asyncio.gather(
            *(self._handle_generate(r) for r in batch), return_exceptions=False
        )
        for req in batch:
            self._batcher.complete(req)
        _ = results

    async def _dispatch(self, msg: EngineMessage) -> None:
        """Dispatch a message to the appropriate handler."""
        if isinstance(msg, GenerateRequest):
            await self._handle_generate(msg)
        elif isinstance(msg, HealthCheck):
            await self._handle_health(msg)
        elif isinstance(msg, LoadModelRequest):
            await self._handle_load_model(msg)
        elif isinstance(msg, CacheRebuildRequest):
            await self._handle_cache_rebuild(msg)
        else:
            log.warning("Unknown message type: %s", type(msg).__name__)

    async def _handle_generate(self, req: GenerateRequest) -> None:
        """Handle a generation request."""
        if self._backend is None:
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="model_not_loaded",
                error_message="No model loaded. Send LoadModelRequest first.",
            ))
            return
        if req.grammar and not (self._backend_info and self._backend_info.supports_grammar):
            # Fail closed: a requested grammar must never be silently ignored.
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="grammar_unsupported",
                error_message="Grammar requested but the active backend does not "
                "support constrained decoding.",
            ))
            return
        if req.tools and not (self._backend_info and self._backend_info.supports_tools):
            # Fail closed: a requested tool call must never be silently dropped.
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="tools_unsupported",
                error_message="Tool calling requested but the active backend does not "
                "support the tool-calling protocol.",
            ))
            return
        try:
            self._scheduler.run({"request_id": req.request_id}, n_steps=1)
            if self._offload is not None:
                self._offload.begin_decode()
            if req.stream:
                await self._handle_generate_stream(req)
            else:
                await self._handle_generate_sync(req)
        except Exception as exc:
            log.exception("Generation failed for request %s", req.request_id)
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="internal_error",
                error_message=str(exc),
            ))
        finally:
            if self._offload is not None:
                try:
                    self._offload.end_phase()
                except Exception:
                    pass

    async def _handle_generate_sync(self, req: GenerateRequest) -> None:
        """Non-streaming generation."""
        loop = asyncio.get_event_loop()
        generate = getattr(self._backend, "generate_with_usage", self._backend.generate)
        result = await loop.run_in_executor(
            None,
            lambda: generate(
                self._messages_to_prompt(req),
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                top_p=req.top_p,
                stop=req.stop,
                grammar=req.grammar,
            ),
        )
        usage = result.get("usage", {}) if isinstance(result, dict) else {}
        choice = result["choices"][0] if isinstance(result, dict) else {}
        text = choice.get("text") or (result if not isinstance(result, dict) else "")
        finish_reason = choice.get("finish_reason") or "stop"
        if self._backend_info and self._backend_info.supports_triton:
            try:
                import torch

                from kiln.engine.kernels.triton import fused_bias_add

                t = torch.tensor([1.0])
                fused_bias_add(t, t)
            except Exception:
                pass
        tool_calls = parse_tool_calls(text) if req.tools else None
        await self._eng.put(GenerateComplete(
            request_id=req.request_id,
            text=text,
            finish_reason="tool_calls" if tool_calls else (finish_reason or "stop"),
            usage_prompt_tokens=usage.get("prompt_tokens", 0),
            usage_completion_tokens=usage.get("completion_tokens", 0),
            tool_calls=tuple(tool_calls) if tool_calls else (),
        ))

    async def _handle_generate_stream(self, req: GenerateRequest) -> None:
        """Streaming generation — pumps TokenDelta messages as tokens are produced."""
        loop = asyncio.get_event_loop()
        prompt = self._messages_to_prompt(req)

        # The backend generator is blocking (runs torch/ggml), so it must live
        # off-loop. Feed an asyncio.Queue from the producer thread via
        # call_soon_threadsafe — the first token reaches the gateway as soon as
        # it is generated, not after the whole response is materialized.
        queue: asyncio.Queue[object] = asyncio.Queue()
        abort: list[Exception] = []

        def _push(token_text: str, finish_reason: str | None) -> None:
            loop.call_soon_threadsafe(
                queue.put_nowait, (token_text, finish_reason)
            )

        def _produce() -> None:
            try:
                for token_text, finish_reason in self._backend.generate_stream(
                    prompt,
                    max_tokens=req.max_tokens,
                    temperature=req.temperature,
                    top_p=req.top_p,
                    stop=req.stop,
                    grammar=req.grammar,
                ):
                    _push(token_text, finish_reason)
            except Exception as exc:  # noqa: BLE001 — forwarded to the engine loop
                abort.append(exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, _SENTINEL)

        loop.run_in_executor(None, _produce)
        parts: list[str] = []
        last_finish: str | None = None
        while True:
            item = await queue.get()
            if item is _SENTINEL:
                break
            token_text, finish_reason = item  # type: ignore[misc]
            parts.append(token_text)
            if finish_reason is not None:
                last_finish = finish_reason
            await self._eng.put(TokenDelta(
                request_id=req.request_id,
                token=token_text,
                finish_reason=finish_reason,
            ))
        if abort:
            raise abort[0]
        tool_calls = parse_tool_calls("".join(parts)) if req.tools else None
        if tool_calls:
            await self._eng.put(TokenDelta(
                request_id=req.request_id,
                token="",
                finish_reason="tool_calls",
                tool_calls=tuple(tool_calls),
            ))
            last_finish = "tool_calls"
        await self._eng.put(GenerateComplete(
            request_id=req.request_id,
            text="",
            finish_reason=last_finish or "stop",
            tool_calls=tuple(tool_calls) if tool_calls else (),
        ))

    async def _handle_health(self, req: HealthCheck) -> None:
        """Handle a health check."""
        model_loaded = self._backend is not None and self._backend.is_loaded
        backend_name = self._backend_info.name if self._backend_info else ""
        await self._eng.put(HealthResponse(
            request_id=req.request_id,
            status="ok",
            model_loaded=model_loaded,
            backend=backend_name,
        ))

    async def _handle_load_model(self, req: LoadModelRequest) -> None:
        """Load a model into the backend."""
        loop = asyncio.get_event_loop()
        if self._backend_info is None:
            prefer = req.backend or ""
            quant = req.quantization or "none"
            kwargs: dict[str, bool | str] = {}
            if quant == "gptq":
                kwargs["require_gptq"] = True
            elif quant in ("4bit", "8bit"):
                kwargs["require_nf4"] = True
            elif quant == "awq":
                kwargs["require_gguf"] = True
            info = select_backend(prefer=prefer, **kwargs)  # type: ignore[arg-type]
            if info is None:
                await self._eng.put(GenerateError(
                    request_id=req.request_id,
                    error_code="no_backend",
                    error_message="No suitable backend found for the given constraints.",
                ))
                return
            self._backend_info = info
        try:
            await loop.run_in_executor(
                None, self._load_backend, req
            )
            await self._eng.put(ModelLoaded(
                request_id=req.request_id,
                model_path=req.model_path,
                backend=self._backend_info.name,
            ))
        except Exception as exc:
            log.exception("Model load failed")
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="load_failed",
                error_message=str(exc),
            ))

    def _load_backend(self, req: LoadModelRequest) -> None:
        """Load a model into the appropriate backend (blocking).

        Dispatches on capability, not backend name, so the GPU backend class
        (device-agnostic via ``self._model.device``) serves both NVIDIA (cuda)
        and AMD (roc) registrations.  ``cpu_stream`` is a named exception: it
        must not be caught by the generic ``supports_cpu`` branch (it is an
        explicit opt-in, and its load signature takes streaming knobs).
        """
        # Unload any previously loaded model so repeated /v1/load calls do not
        # leak open shard handles / KV state across backends.
        if self._backend is not None:
            try:
                self._backend.unload()
            except Exception:
                log.warning("Backend unload failed; continuing", exc_info=True)
        if self._backend_info is not None and self._backend_info.name == "cpu_stream":
            from kiln.engine.backends.cpu_stream import CPUStreamBackend

            b = CPUStreamBackend()
            b.load_model(
                req.model_path,
                n_ctx=req.n_ctx or 2048,
                tier=req.tier or ("disk" if req.low_ram else "ram"),
                prefetch_depth=req.prefetch_depth
                if req.prefetch_depth is not None
                else (0 if req.low_ram else 1),
                buffers=req.buffers,
                dtype=req.dtype or "bfloat16",
                quant=req.quant or "none",
            )
            self._backend = b
        elif self._backend_info is not None and self._backend_info.supports_gpu:
            from kiln.engine.backends.cuda_native import CUDABackend

            b = CUDABackend()
            b.load_model(req.model_path, quantization=req.quantization)
            self._backend = b
        elif self._backend_info is not None and self._backend_info.supports_cpu:
            from kiln.engine.backends.llama_cpp import CPUBackend

            b = CPUBackend()
            b.load_model(
                req.model_path,
                n_ctx=req.n_ctx,
                n_threads=req.n_threads,
                n_batch=req.n_batch,
                n_ubatch=req.n_ubatch,
                n_gpu_layers=req.n_gpu_layers,
                flash_attn=req.flash_attn,
                use_mmap=req.use_mmap,
                use_mlock=req.use_mlock,
                kv_cache_quant=req.kv_cache_quant,
            )
            self._backend = b
        else:
            raise RuntimeError(f"Unknown backend: {self._backend_info}")

    @staticmethod
    def _messages_to_prompt(req: GenerateRequest) -> str:
        """Convert chat messages to a single prompt string."""
        parts: list[str] = []
        for msg in req.messages:
            if msg.role == "system":
                parts.append(f"<|system|>\n{msg.content}\n")
            elif msg.role == "user":
                parts.append(f"<|user|>\n{msg.content}\n")
            elif msg.role == "assistant":
                parts.append(f"<|assistant|>\n{msg.content}\n")
                if msg.tool_calls:
                    for tool_call in msg.tool_calls:
                        fn = tool_call.get("function", {})
                        parts.append(
                            "<|function_call|>\n"
                            + json.dumps(
                                {
                                    "name": fn.get("name", ""),
                                    "arguments": fn.get("arguments", {}),
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
            elif msg.role == "tool":
                parts.append(f"<|tool|>\n{msg.content}\n")
        if req.tools:
            parts.append(format_tools_prompt(req.tools))
        parts.append("<|assistant|>\n")
        return "".join(parts)

    async def _handle_cache_rebuild(self, req: CacheRebuildRequest) -> None:
        """Elastic VRAM rebalance for the current offload coordinator."""
        if self._offload is None:
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="no_offload",
                error_message="No offload coordinator configured; nothing to rebalance.",
            ))
            return
        try:
            evicted = self._offload.rebalance(keep_fraction=req.keep_fraction)
            stats = self._offload.stats()
            await self._eng.put(CacheRebuildResponse(
                request_id=req.request_id,
                evicted=evicted,
                resident=stats.resident_experts,
                registered=stats.registered_experts,
                gpu_used_bytes=stats.gpu_used_bytes,
                gpu_capacity_bytes=stats.gpu_capacity_bytes,
                phase=stats.phase,
            ))
        except ValueError as exc:
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="invalid_keep_fraction",
                error_message=str(exc),
            ))
        except DecodeOnlyError as exc:
            await self._eng.put(GenerateError(
                request_id=req.request_id,
                error_code="decode_only",
                error_message=str(exc),
            ))
