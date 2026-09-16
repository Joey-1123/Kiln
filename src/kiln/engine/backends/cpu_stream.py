"""CPU-streamed backend — layer-wise streaming on CPU via the existing fish
machinery (build_meta_skeleton + shard_checkpoint + install_streaming).

Layer streaming keeps ONE (or two) decoder layers resident at a time while
computing; KV cache is preserved externally by transformers' forward loop.
GGUF is NOT supported — this backend reads HF safetensors checkpoints only.

Heavy imports (torch/transformers) happen ONLY inside methods.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Iterator

from kiln.engine.backends import BackendInfo, register_backend

log = logging.getLogger(__name__)

_INFO = BackendInfo(
    name="cpu_stream",
    supports_gpu=False,
    supports_cpu=False,      # explicit opt-in only; NOT the default CPU path
    supports_streaming=True,
    supports_tools=False,    # JSON tool protocol not yet wired
    supports_nf4=False,
    supports_gptq=False,
    supports_gguf=False,
    supports_continuous_batching=False,
    supports_cuda_graph=False,
    supports_triton=False,
    requires_cuda=False,
    requires_torch=True,
    description="Layer-wise HF streaming on CPU (safetensors, 1-2 layers resident, KV cache)",
)


def register() -> None:
    """Register cpu_stream in the backend registry (never imports torch)."""
    register_backend(_INFO)


def _default_n_threads() -> int:
    """Physical-core count, with safe fallback."""
    try:
        import psutil

        n = psutil.cpu_count(logical=False)
        if n and n > 0:
            return int(n)
    except Exception:
        pass
    return int(os.cpu_count() or 4)


class CPUStreamBackend:
    """Layer-streamed HF inference on CPU.

    All heavy imports are deferred to method call time.
    """

    def __init__(self) -> None:
        self._session: Any = None
        self._stream: Any = None
        self._model_path: str = ""
        self._n_ctx: int = 2048
        self._tokenizer: Any = None

    @property
    def is_loaded(self) -> bool:
        return self._session is not None

    @property
    def model_path(self) -> str:
        return self._model_path

    def load_model(
        self,
        model_path: str,
        *,
        n_ctx: int = 2048,
        n_threads: int | None = None,
        tier: str = "ram",
        prefetch_depth: int = 1,
        kv_cache_quant: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """Load an HF checkpoint via layer streaming on CPU.

        ``model_path`` must be a local transformers checkpoint directory
        (containing config.json and safetensors).  ``tier`` is forwarded to
        ``install_streaming`` (``"ram"`` or ``"disk"``).
        """

        from transformers import AutoConfig, AutoTokenizer

        from kiln.fish.utils.layer_shard import (
            QUANT_NONE,
            resolve_shard_dir,
            shard_checkpoint,
        )
        from kiln.fish.utils.layer_stream import (
            SUPPORTED_STREAM_ARCHS,
            stream_arch_of,
        )
        from kiln.fish.utils.layer_stream_runtime import (
            build_meta_skeleton,
            install_streaming,
            materialize_extras,
        )

        if not os.path.isfile(os.path.join(model_path, "config.json")):
            raise FileNotFoundError(
                f"cpu_stream requires a local HF checkpoint dir with config.json, "
                f"got: {model_path}"
            )

        config = AutoConfig.from_pretrained(model_path, trust_remote_code=False)
        arch = stream_arch_of(config)
        if arch not in SUPPORTED_STREAM_ARCHS:
            raise ValueError(
                f"cpu_stream does not support architecture {arch!r}. "
                f"Supported: {', '.join(SUPPORTED_STREAM_ARCHS)}"
            )

        shard_dir = resolve_shard_dir(
            model_path,
            cache_dir=os.path.join(os.path.dirname(model_path), "_shards"),
        )
        log.info("cpu_stream: sharding checkpoint -> %s", shard_dir)
        index = shard_checkpoint(
            model_path,
            shard_dir,
            dtype="float32",
            arch=arch,
            quant=QUANT_NONE,
            quant_suffixes=(),
            double_quant=True,
            quant_device="cpu",
            force=False,
            notify=log.info,
        )

        log.info("cpu_stream: building meta skeleton (arch=%s, dtype=float32)", arch)
        model = build_meta_skeleton(
            model_path, dtype="float32", quant=QUANT_NONE, trust_remote_code=False
        )

        log.info("cpu_stream: materializing extras + installing streaming (tier=%s)", tier)
        materialize_extras(model, shard_dir, index, device="cpu", dtype="float32")
        stream = install_streaming(
            model,
            shard_dir=shard_dir,
            index=index,
            buffers=2,
            pin=False,
            require_pin=False,
            device="cpu",
            console=None,
            codes=None,
            tier=tier,
            prefetch_depth=prefetch_depth,
        )
        model.config.use_cache = True
        model.eval()

        self._session = model
        self._stream = stream
        self._model_path = model_path
        self._n_ctx = n_ctx
        self._tokenizer = AutoTokenizer.from_pretrained(
            model_path, trust_remote_code=False
        )
        if self._tokenizer.pad_token is None:
            self._tokenizer.pad_token = self._tokenizer.eos_token

        log.info(
            "cpu_stream loaded: %s (arch=%s, tier=%s, n_ctx=%d)",
            model_path, arch, tier, n_ctx,
        )

    def generate(
        self,
        prompt: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.7,
        top_p: float = 1.0,
        stop: tuple[str, ...] = (),
        grammar: str = "",
    ) -> str:
        if self._session is None:
            raise RuntimeError("No model loaded")
        if grammar:
            raise RuntimeError("cpu_stream does not support constrained decoding")

        import torch

        input_ids = self._tokenizer.encode(prompt, return_tensors="pt")
        ctx_limit = self._n_ctx - max_tokens
        if ctx_limit > 0 and input_ids.shape[1] > ctx_limit:
            input_ids = input_ids[:, -ctx_limit:]

        cache = None
        generated: list[int] = []
        start = time.time()

        with torch.no_grad():
            for i in range(max_tokens):
                out = self._session(input_ids, past_key_values=cache, use_cache=True)
                logits = out.logits[:, -1, :]

                if temperature <= 0.0:
                    next_id = logits.argmax(dim=-1, keepdim=True)
                else:
                    probs = torch.nn.functional.softmax(logits / temperature, dim=-1)
                    next_id = self._top_p_sample(probs, top_p)

                tok = next_id.item()
                generated.append(tok)
                input_ids = next_id  # already (1, 1)
                cache = out.past_key_values

                text_so_far = self._tokenizer.decode(generated)
                if any(s in text_so_far for s in stop):
                    break

                if (i + 1) % 64 == 0:
                    from kiln.utils.platform import release_system_memory
                    release_system_memory()

        log.info(
            "cpu_stream generate: %d tokens in %.2fs",
            len(generated), time.time() - start,
        )
        return self._tokenizer.decode(generated, skip_special_tokens=True)

    def generate_stream(
        self,
        prompt: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.7,
        top_p: float = 1.0,
        stop: tuple[str, ...] = (),
        grammar: str = "",
    ) -> Iterator[tuple[str, str | None]]:
        if self._session is None:
            raise RuntimeError("No model loaded")
        if grammar:
            raise RuntimeError("cpu_stream does not support constrained decoding")

        import torch

        input_ids = self._tokenizer.encode(prompt, return_tensors="pt")
        ctx_limit = self._n_ctx - max_tokens
        if ctx_limit > 0 and input_ids.shape[1] > ctx_limit:
            input_ids = input_ids[:, -ctx_limit:]

        cache = None
        generated: list[int] = []

        with torch.no_grad():
            for i in range(max_tokens):
                out = self._session(input_ids, past_key_values=cache, use_cache=True)
                logits = out.logits[:, -1, :]

                if temperature <= 0.0:
                    next_id = logits.argmax(dim=-1, keepdim=True)
                else:
                    probs = torch.nn.functional.softmax(logits / temperature, dim=-1)
                    next_id = self._top_p_sample(probs, top_p)

                tok = next_id.item()
                generated.append(tok)
                input_ids = next_id  # already (1, 1)
                cache = out.past_key_values

                finish_reason = None
                text_so_far = self._tokenizer.decode(generated)
                if any(s in text_so_far for s in stop):
                    finish_reason = "stop"
                elif i + 1 >= max_tokens:
                    finish_reason = "length"
                elif tok == self._tokenizer.eos_token_id:
                    finish_reason = "stop"

                yield self._tokenizer.decode([tok]), finish_reason
                if finish_reason:
                    yield "", finish_reason
                    return

                if (i + 1) % 64 == 0:
                    from kiln.utils.platform import release_system_memory
                    release_system_memory()

    def unload(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._session = None
        self._model_path = ""
        self._tokenizer = None

    @staticmethod
    def _top_p_sample(probs: Any, top_p: float) -> Any:
        """Top-p (nucleus) sampling, temperature already applied."""
        import torch

        sorted_probs, sorted_ids = torch.sort(probs, descending=True)
        cumulative = torch.cumsum(sorted_probs, dim=-1)
        cutoff = cumulative[:, -1:] * top_p
        mask = cumulative - sorted_probs[:, :1] < cutoff
        filtered = sorted_probs * mask.float()
        filtered = filtered / filtered.sum(dim=-1, keepdim=True)
        idx = torch.multinomial(filtered, 1)
        return sorted_ids.gather(-1, idx)
