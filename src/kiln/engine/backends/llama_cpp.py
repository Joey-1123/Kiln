"""CPU backend — llama.cpp via llama-cpp-python.

Heavy import (llama_cpp) happens ONLY inside functions.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.engine.backends import BackendInfo, register_backend
from kiln.engine.parity import GenerationRecord

log = logging.getLogger(__name__)

_INFO = BackendInfo(
    name="cpu",
    supports_gpu=False,
    supports_cpu=True,
    supports_streaming=True,
    supports_tools=True,  # engine-side marker/JSON tool protocol over plain text
    supports_nf4=False,
    supports_gptq=False,
    supports_gguf=True,
    supports_continuous_batching=True,
    supports_cuda_graph=False,
    supports_triton=False,
    requires_cuda=False,
    requires_torch=False,
    description="llama.cpp via llama-cpp-python, GGUF format, batched (CPU)",
)


def register() -> None:
    """Register the CPU backend (never imports llama_cpp)."""
    register_backend(_INFO)


def _default_n_threads() -> int:
    """Physical core count, falling back gracefully. ht unless pinned."""
    try:
        import psutil

        n = psutil.cpu_count(logical=False)
        if n and n > 0:
            return int(n)
    except Exception:
        pass
    import os

    return int(os.cpu_count() or 4)


class CPUBackend:
    """CPU inference backend using llama.cpp.

    All heavy imports are inside methods.
    """

    def __init__(self) -> None:
        self._llm: Any = None
        self._model_path: str = ""

    @property
    def is_loaded(self) -> bool:
        """Whether a model is currently loaded in this backend."""
        return self._llm is not None

    @property
    def model_path(self) -> str:
        """Path of the currently loaded model, or None."""
        return self._model_path

    def load_model(
        self,
        model_path: str,
        *,
        n_ctx: int | None = None,
        n_threads: int | None = None,
        n_batch: int | None = None,
        n_ubatch: int | None = None,
        n_gpu_layers: int | None = None,
        flash_attn: bool | None = None,
        use_mmap: bool | None = None,
        use_mlock: bool | None = None,
        kv_cache_quant: str | None = None,
    ) -> None:
        """Load a GGUF model.

        All knobs map 1:1 to ``llama_cpp.Llama`` constructor args. ``n_ctx``
        defaults to 4096; ``n_threads`` defaults to physical core count
        (hyper-threads inflate llama.cpp CPU contention). ``n_gpu_layers``
        offloads layers to a Vulkan/HIP accelerator when the installed wheel
        supports it; 0 keeps the CPU-only behaviour.
        """
        from llama_cpp import Llama

        if n_ctx is None:
            n_ctx = 4096
        if n_threads is None:
            n_threads = _default_n_threads()
        if use_mmap is None:
            use_mmap = True
        if use_mlock is None:
            use_mlock = False
        if n_batch is None:
            n_batch = 256
        if n_ubatch is None:
            n_ubatch = 512
        if n_gpu_layers is None:
            n_gpu_layers = 0
        if flash_attn is None:
            flash_attn = False
        kv_quant = kv_cache_quant or "f16"
        if kv_quant not in ("f16", "q8_0"):
            raise ValueError(f"Unsupported KV cache quant: {kv_quant}")

        # llama-cpp-python >=0.3.35 requires GGML_TYPE_* enum constants for
        # type_k/type_v instead of raw strings. "q8_0" quantizes the K cache
        # only and leaves V in f16: fully quantized V fails to create the
        # llama_context in this build (observed ValueError at load), and K-only
        # is llama.cpp's conventional low-RAM balance.
        from llama_cpp import GGML_TYPE_F16, GGML_TYPE_Q8_0

        kv_type = GGML_TYPE_Q8_0 if kv_quant == "q8_0" else GGML_TYPE_F16

        log.info(
            "Loading llama.cpp model: %s (n_ctx=%d, n_threads=%d, n_batch=%s, "
            "n_ubatch=%s, n_gpu_layers=%s, flash=%s, mmap=%s, mlock=%s, kv=%s)",
            model_path, n_ctx, n_threads, n_batch or "default",
            n_ubatch, n_gpu_layers, flash_attn, use_mmap, use_mlock, kv_quant,
        )
        self._llm = Llama(
            model_path=model_path,
            n_ctx=n_ctx,
            n_threads=n_threads,
            n_batch=n_batch,
            n_ubatch=n_ubatch,
            n_gpu_layers=n_gpu_layers,
            flash_attn=flash_attn,
            use_mmap=use_mmap,
            use_mlock=use_mlock,
            type_k=kv_type,
            type_v=GGML_TYPE_F16,
        )
        self._model_path = model_path
        log.info("Model loaded: %s", model_path)

    def generate(self, prompt: str, **kwargs: Any) -> str:
        return self.generate_with_usage(prompt, **kwargs)["choices"][0]["text"]

    def generate_with_usage(
        self,
        prompt: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.7,
        top_p: float = 1.0,
        stop: tuple[str, ...] = (),
        grammar: str = "",
    ) -> dict[str, Any]:
        if self._llm is None:
            raise RuntimeError("No model loaded")

        if grammar:
            raise RuntimeError(
                "CPU backend does not support constrained decoding (grammar)."
            )

        result = self._llm(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=list(stop) if stop else None,
        )
        return result

    def generate_stream(
        self,
        prompt: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.7,
        top_p: float = 1.0,
        stop: tuple[str, ...] = (),
        grammar: str = "",
    ):
        """Generate text token-by-token (streaming generator).

        Yields (token_text, finish_reason_or_none).
        """
        if self._llm is None:
            raise RuntimeError("No model loaded")

        if grammar:
            raise RuntimeError(
                "CPU backend does not support constrained decoding (grammar)."
            )

        finish_reason = None
        for chunk in self._llm(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=list(stop) if stop else None,
            stream=True,
        ):
            text = chunk["choices"][0]["text"]
            finish_reason = chunk["choices"][0].get("finish_reason")
            yield text, finish_reason if finish_reason != "stop" else None

        if finish_reason == "stop":
            yield "", "stop"

    def unload(self) -> None:
        """Release model from memory."""
        self._llm = None
        self._model_path = ""

    def generate_parity(
        self,
        prompt: str,
        *,
        max_tokens: int = 64,
        temperature: float = 0.0,
        topk: int = 10,
        n_ctx: int = 4096,
    ) -> GenerationRecord:
        """Decode while capturing top-k logits for the parity oracle.

        Uses llama.cpp ``logprobs`` to recover the top-k token ids and
        probabilities per step. Token ids are recovered by re-tokenizing
        the decoded text (llama.cpp returns top tokens as strings).
        """
        if self._llm is None:
            raise RuntimeError("No model loaded")

        result = self._llm.create_completion(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=1.0,
            logprobs=topk,
            stream=False,
        )
        choice = result["choices"][0]
        text = choice.get("text", "")
        tokens = list(self._llm.tokenize(text.encode("utf-8"))) if text else []

        topk_ids: list[list[int]] = []
        topk_probs: list[list[float]] = []
        lp = (choice.get("logprobs") or {}).get("top_logprobs") or []
        for step in lp:
            ids: list[int] = []
            probs: list[float] = []
            for tok_str, logp in list(step.items())[:topk]:
                tid = self._llm.tokenize(tok_str.encode("utf-8"))
                ids.append(int(tid[0]) if tid else -1)
                probs.append(float(logp))
            topk_ids.append(ids)
            topk_probs.append(probs)

        return GenerationRecord(
            tokens=tokens,
            topk_token_ids=topk_ids,
            topk_probs=topk_probs,
        )
