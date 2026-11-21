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

# Nucleus sampling prefilter: sort/scan only the top-k logits instead of the
# full vocab (~128k for Qwen3), a big win on the CPU decode hot path. The
# unselected tail contributes negligible probability mass for sane top-p.
_TOP_K_PREFILTER = 4096

_INFO = BackendInfo(
    name="cpu_stream",
    supports_gpu=False,
    supports_cpu=False,      # explicit opt-in only; NOT the default CPU path
    supports_streaming=True,
    supports_tools=False,    # JSON tool protocol not yet wired
    supports_nf4=True,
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
        buffers: int | None = None,
        dtype: str = "bfloat16",
        quant: str = "none",
        **_kwargs: Any,
    ) -> None:
        """Load an HF checkpoint via layer streaming on CPU.

        ``model_path`` must be a local transformers checkpoint directory
        (containing config.json and safetensors).  ``tier`` is forwarded to
        ``install_streaming`` (``"ram"`` or ``"disk"``). ``dtype`` selects the
        resident weight precision (``bfloat16`` halves the fp32 footprint —
        the default for low-RAM; use ``float32`` for exact parity with the
        source checkpoint). ``quant`` accepts ``"none"`` or ``"nf4"``.
        """

        from transformers import AutoConfig, AutoTokenizer

        from kiln.fish.utils.layer_shard import (
            QUANT_NF4,
            QUANT_NONE,
            SUPPORTED_STREAM_QUANTS,
            resolve_shard_dir,
            shard_checkpoint,
        )
        from kiln.fish.utils.layer_stream import (
            SUPPORTED_STREAM_ARCHS,
            SUPPORTED_STREAM_DTYPES,
            stream_arch_of,
        )
        from kiln.fish.utils.layer_stream_runtime import (
            build_meta_skeleton,
            install_streaming,
            materialize_extras,
            quantised_layer_suffixes,
        )

        if dtype not in SUPPORTED_STREAM_DTYPES:
            raise ValueError(
                f"unsupported dtype {dtype!r} for cpu_stream; supported: "
                f"{', '.join(SUPPORTED_STREAM_DTYPES)}"
            )
        if quant not in SUPPORTED_STREAM_QUANTS:
            raise ValueError(
                f"unsupported quant {quant!r} for cpu_stream; supported: "
                f"{', '.join(SUPPORTED_STREAM_QUANTS)}"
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

        quant = QUANT_NF4 if quant == "nf4" else QUANT_NONE
        quant_suffixes: tuple[str, ...] = ()
        if quant == QUANT_NF4:
            probe = build_meta_skeleton(
                model_path, dtype=dtype, quant=quant, trust_remote_code=False
            )
            quant_suffixes = tuple(quantised_layer_suffixes(probe))
            del probe

        shard_dir = resolve_shard_dir(
            model_path,
            cache_dir=os.path.join(os.path.dirname(model_path), "_shards"),
        )
        log.info("cpu_stream: sharding checkpoint -> %s", shard_dir)
        index = shard_checkpoint(
            model_path,
            shard_dir,
            dtype=dtype,
            arch=arch,
            quant=quant,
            quant_suffixes=quant_suffixes,
            double_quant=True,
            quant_device="cpu",
            force=False,
            notify=log.info,
        )

        log.info(
            "cpu_stream: building meta skeleton (arch=%s, dtype=%s, quant=%s)",
            arch, dtype, quant,
        )
        model = build_meta_skeleton(
            model_path, dtype=dtype, quant=quant, trust_remote_code=False
        )

        log.info("cpu_stream: materializing extras + installing streaming (tier=%s)", tier)
        extras = materialize_extras(model, shard_dir, index, device="cpu", dtype=dtype)
        stream = install_streaming(
            model,
            shard_dir=shard_dir,
            index=index,
            buffers=buffers or 2,
            pin=False,
            require_pin=False,
            device="cpu",
            console=None,
            codes=extras.codes or None,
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

        # Stop-string check is O(len(decoded)) per call, so only decode once
        # the generated text is long enough to possibly contain the shortest
        # stop string. sample_buffer holds tokens for streaming; stop-check
        # and generation-shaping use decode of the full list.
        min_stop_len = min((len(s) for s in stop), default=1)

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

                text_so_far = ""
                if tok == self._tokenizer.eos_token_id:
                    break
                # Decode for the stop check only when the text is long enough
                # to contain the shortest stop string.
                if stop and len(generated) >= min_stop_len:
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

    def generate_with_usage(
        self,
        prompt: str,
        *,
        max_tokens: int = 512,
        temperature: float = 0.7,
        top_p: float = 1.0,
        stop: tuple[str, ...] = (),
        grammar: str = "",
    ) -> dict:
        """Generate text with token counts for the serving benchmark."""
        text = self.generate(
            prompt, max_tokens=max_tokens, temperature=temperature,
            top_p=top_p, stop=stop, grammar=grammar,
        )
        return {
            "choices": [{"text": text, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": len(self._tokenizer.encode(prompt)),
                "completion_tokens": len(
                    self._tokenizer.encode(text, add_special_tokens=False)
                ),
            },
        }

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
        # Only decode the whole context for a stop-string check once it is
        # long enough to possibly contain the shortest stop string; the
        # per-token delta decode below is the streamed output itself.
        min_stop_len = min((len(s) for s in stop), default=1)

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
                if tok == self._tokenizer.eos_token_id:
                    finish_reason = "stop"
                elif stop and len(generated) >= min_stop_len:
                    text_so_far = self._tokenizer.decode(generated)
                    if any(s in text_so_far for s in stop):
                        finish_reason = "stop"
                if finish_reason is None and i + 1 >= max_tokens:
                    finish_reason = "length"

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
        """Top-p (nucleus) sampling, temperature already applied.

        Prefilters to the top ``_TOP_K_PREFILTER`` logits before sorting so the
        full-vocab (32k-128k) sort only ever touches ~k elements. The nucleus
        cutoff is computed on the truncated distribution; the unselected tail
        has negligible mass for reasonable temperature/top-p and this matches
        llama.cpp's in-practice nucleus behaviour far more cheaply.
        """
        import torch

        top_k = min(_TOP_K_PREFILTER, probs.shape[-1])
        top_probs, top_ids = torch.topk(probs, top_k, dim=-1)
        sorted_probs, sort_idx = torch.sort(top_probs, descending=True)
        sorted_ids = top_ids.gather(-1, sort_idx)
        cumulative = torch.cumsum(sorted_probs, dim=-1)
        cutoff = cumulative[:, -1:] * top_p
        mask = cumulative - sorted_probs[:, :1] < cutoff
        filtered = sorted_probs * mask.float()
        if filtered.sum(dim=-1, keepdim=True).item() <= 0.0:
            # Empty nucleus (top_p below the top-1 mass): fall back to argmax.
            return sorted_ids[:, :1]
        filtered = filtered / filtered.sum(dim=-1, keepdim=True)
        idx = torch.multinomial(filtered, 1)
        return sorted_ids.gather(-1, idx)
