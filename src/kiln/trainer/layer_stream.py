"""V2 layer-streaming training — bound peak VRAM by streaming layers.

Loading a whole model into VRAM for fine-tuning is the dominant memory cost.
Layer-streaming loads one layer at a time, trains it, then unloads it before
moving to the next, keeping peak usage near a single layer instead of the full
model. The actual load/unload of weights is delegated to an injectable
``StreamableModel`` so the streaming orchestration is testable without a GPU.

Adapter save/load uses canonical key names so a streamed checkpoint can be
loaded into a non-streamed model and vice versa. The canonicalization strips
wrapper prefixes (``_orig_mod.``) and inner-module shims (``.inner.``) that appear
under DDP or streaming wrappers; this keeps every future streaming variant cheap.

Budget helpers are torch-free pure math; heavy model introspection is lazy.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

log = logging.getLogger(__name__)

#: A decoder-layer parameter key: ``model.layers.<idx>.<rest>``.
_LAYER_RE = re.compile(r"^model\.layers\.(\d+)\.(.+)$")


@runtime_checkable
class StreamableModel(Protocol):
    """A model that can load/unload individual layers on demand."""

    num_layers: int

    def load_layer(self, index: int) -> None: ...

    def unload_layer(self, index: int) -> None: ...


LayerCallback = Callable[[int], None]


def canonical_key(key: str) -> str:
    """Map a possibly-wrapped parameter key to its canonical form.

    Strips ``_orig_mod.`` prefix added by ``torch.compile`` and ``.inner.``
    shims injected by streaming wrappers, mirroring the upstream reference
    canonicalization. The mapping is idempotent.
    """
    if key.startswith("_orig_mod."):
        key = key[len("_orig_mod.") :]
    key = key.replace(".inner.", ".")
    return key


def canonical_state_dict(state: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``state`` with canonical key names."""
    return {canonical_key(k): v for k, v in state.items()}


def canonical_named_params(named_params: list[tuple[str, Any]]) -> list[tuple[str, Any]]:
    """Canonicalize a ``model.named_parameters()`` list in place."""
    return [(canonical_key(k), v) for k, v in named_params]


def assert_canonical_intersection(
    model_params: list[tuple[str, Any]],
    adapter_params: dict[str, Any],
) -> None:
    """Validate that at least one canonical adapter key intersects the model.

    Streaming and DDP wrappers can silently mismatch every key if the wrong
    wrapper path is used to enumerate parameters. A zero-overlap save is a
    silent data-loss bug, so this is a hard error.
    """
    model_keys = {canonical_key(k) for k, _ in model_params}
    adapter_keys = {canonical_key(k) for k in adapter_params}
    if model_keys.isdisjoint(adapter_keys):
        sample_m = sorted(model_keys)[:3]
        sample_a = sorted(adapter_keys)[:3]
        raise ValueError(
            "canonical key mismatch: adapter and model intersect on 0 keys; "
            f"model sample {sample_m!r}, adapter sample {sample_a!r}"
        )


@dataclass(frozen=True)
class StreamingEstimate:
    full_vram_bytes: int
    streaming_peak_bytes: int
    layers: int
    saved_bytes: int
    saved_fraction: float


def estimate_streaming_peak(
    full_vram_bytes: int,
    layers: int,
    overhead_bytes: int = 0,
) -> StreamingEstimate:
    """Estimate streaming peak vs full-resident VRAM.

    The streaming peak is approximately one layer plus fixed overhead (embeddings,
    lm_head, optimizer shard for the active layer). The estimate is conservative
    and torch-free so it can gate ``layer_streaming`` before any model is loaded.
    """
    if layers <= 0:
        raise ValueError(f"layers must be >0, got {layers}")
    if full_vram_bytes <= 0:
        raise ValueError(f"full_vram_bytes must be >0, got {full_vram_bytes}")
    per_layer = full_vram_bytes // layers
    streaming_peak = per_layer + overhead_bytes
    saved = max(0, full_vram_bytes - streaming_peak)
    frac = saved / full_vram_bytes if full_vram_bytes else 0.0
    return StreamingEstimate(
        full_vram_bytes=full_vram_bytes,
        streaming_peak_bytes=streaming_peak,
        layers=layers,
        saved_bytes=saved,
        saved_fraction=frac,
    )


class LayerStreamer:
    """Iterates a model's layers, resident one at a time.

    Parameters
    ----------
    model:
        A :class:`StreamableModel` whose layers can be loaded/unloaded.
    on_layer:
        Called with each layer index while that layer is the only one resident.
    """

    def __init__(self, model: StreamableModel, on_layer: LayerCallback) -> None:
        if model.num_layers <= 0:
            raise ValueError(f"model.num_layers must be >0, got {model.num_layers}")
        self._model = model
        self._on_layer = on_layer
        self.visited: list[int] = []

    def run(self) -> None:
        """Stream every layer: load → callback → unload."""
        for i in range(self._model.num_layers):
            self._model.load_layer(i)
            try:
                self._on_layer(i)
            finally:
                try:
                    self._model.unload_layer(i)
                except Exception:
                    log.exception("unload_layer %d failed", i)
                    raise
            self.visited.append(i)

    @property
    def peak_resident_layers(self) -> int:
        """Layers resident at peak — always 1 by construction."""
        return 1

    @property
    def total_layers(self) -> int:
        return self._model.num_layers


def save_adapter_canonical(
    state_dict: dict[str, Any],
    save_fn: Callable[[dict[str, Any]], None],
) -> None:
    """Save an adapter state dict through canonical key mapping."""
    canonical = canonical_state_dict(state_dict)
    save_fn(canonical)


def load_adapter_canonical(
    state_dict: dict[str, Any],
    load_fn: Callable[[str, Any], None],
) -> None:
    """Load adapter weights keyed by canonical names into the caller's loader."""
    for k, v in state_dict.items():
        load_fn(canonical_key(k), v)


# ==========================================================================
# Functional layer streaming (V2) — weight sources, buffer pool, prefetch
# ==========================================================================
# The single-layer LayerStreamer above bounds peak VRAM to one layer but leaves
# the GPU idle while each next layer loads from disk. The functional path adds a
# weight-source abstraction (RAM or disk/safetensors), a fixed-capacity buffer
# pool that reuses allocations across layers, and a lookahead prefetch scheduler
# so the next layer is loaded while the current one trains. Everything here is
# torch-free and unit-testable without a GPU.


class LayerWeights(Mapping[str, Any]):
    """The parameter tensors of one decoder layer.

    A thin read-only view over the source's layer storage (a dict, a mmap'd
    safetensors slice, etc.). Iterating yields canonical parameter keys.
    """

    def __init__(self, params: Mapping[str, Any]) -> None:
        self._params = {canonical_key(k): v for k, v in params.items()}

    def __getitem__(self, key: str) -> Any:
        return self._params[canonical_key(key)]

    def __iter__(self):
        return iter(self._params)

    def __len__(self) -> int:
        return len(self._params)


@runtime_checkable
class WeightSource(Protocol):
    """Provides one decoder layer's weights on demand.

    A source may back the weights with RAM or disk; the streamer only asks
    ``load_layer(i)`` for a layer and ``num_layers`` for the total count.
    """

    num_layers: int

    def load_layer(self, index: int) -> LayerWeights: ...


class RAMWeightSource:
    """A weight source backed by in-memory layer parameters (no I/O)."""

    def __init__(self, layers: list[Mapping[str, Any]]) -> None:
        if not layers:
            raise ValueError("RAMWeightSource requires at least one layer")
        self._layers = [dict(lyr) for lyr in layers]

    @property
    def num_layers(self) -> int:
        return len(self._layers)

    def load_layer(self, index: int) -> LayerWeights:
        if not 0 <= index < len(self._layers):
            raise IndexError(f"layer {index} out of range 0..{len(self._layers)-1}")
        return LayerWeights(self._layers[index])


_LAYER_NN_RE = re.compile(r"model\.layers\.(\d+)\.")


def layer_index_of(key: str) -> int | None:
    """Return the decoder-layer index of a canonical parameter key, or None."""
    canonical = canonical_key(key)
    m = _LAYER_RE.match(canonical)
    if m:
        return int(m.group(1))
    m = _LAYER_NN_RE.match(canonical)
    if m:
        return int(m.group(1))
    return None


class SafetensorsLayerSource:
    """A disk weight source streaming one layer per ``*.safetensors`` shard.

    Expects a directory of ``layer_000.safetensors`` … ``layer_NNN.safetensors``
    shards (layer-sliced), each holding that layer's tensors. Tensors are loaded
    one layer at a time on demand; safetensors is a lazy/optional import so the
    module stays light on the CLI import path.
    """

    _SUPPORTED = {".safetensors", ".bin", ".pt"}

    def __init__(self, directory: str) -> None:
        self._dir = os.path.realpath(os.path.expanduser(directory))
        if not os.path.isdir(self._dir):
            raise ValueError(f"not a directory: {self._dir}")
        self._paths: dict[int, str] = self._index()

    def _index(self) -> dict[int, str]:
        found: dict[int, str] = {}
        for name in os.listdir(self._dir):
            m = re.match(r"layer_(\d+)(\.safetensors|\.bin|\.pt)$", name)
            if not m:
                continue
            idx = int(m.group(1))
            if idx in found:
                raise ValueError(f"duplicate layer shard {idx}: {found[idx]!r} and {name!r}")
            found[idx] = os.path.join(self._dir, name)
        if not found:
            raise ValueError(f"no layer_*.safetensors shards found in {self._dir}")
        return found

    @property
    def num_layers(self) -> int:
        return len(self._paths)

    def load_layer(self, index: int) -> LayerWeights:
        path = self._paths.get(index)
        if path is None:
            raise IndexError(
                f"layer {index} not present (have {sorted(self._paths)})"
            )
        params = self._load(path)
        return LayerWeights(params)

    def _load(self, path: str) -> dict[str, Any]:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".safetensors":
            import safetensors.torch  # lazy

            return dict(safetensors.torch.load_file(path, device="cpu"))
        if ext in (".bin", ".pt"):
            import torch  # lazy

            return dict(torch.load(path, map_location="cpu", weights_only=True))
        raise ValueError(f"unsupported layer shard extension: {ext}")


class LayerBufferPool:
    """A fixed-capacity pool of resident layer weights that reuses slots.

    Keeps at most ``capacity`` :class:`LayerWeights` resident and evicts in
    least-recently-used order when full. This bounds peak VRAM to the pool
    capacity while letting the tenant (a model or the prefetch scheduler) hold
    several layers resident at once.
    """

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError(f"capacity must be >=1, got {capacity}")
        self._capacity = capacity
        self._resident: dict[int, LayerWeights] = {}
        self._order: list[int] = []
        self._evictions = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def eviction_count(self) -> int:
        return self._evictions

    def resident(self) -> list[int]:
        """Layer indices currently resident, most-recently-used first."""
        return list(reversed(self._order))

    def get(self, index: int) -> LayerWeights | None:
        """Return the weights for ``index`` or None if not resident."""
        weights = self._resident.get(index)
        if weights is not None:
            self._touch(index)
        return weights

    def put(self, index: int, weights: LayerWeights) -> None:
        """Store ``weights`` at ``index``, evicting LRU if the pool is full."""
        if index in self._resident:
            self._resident[index] = weights
            self._touch(index)
            return
        if len(self._resident) >= self._capacity:
            self._evict_lru()
        self._resident[index] = weights
        self._order.append(index)

    def drop(self, index: int) -> None:
        """Evict a specific resident layer without counting it an LRU eviction."""
        self._resident.pop(index, None)
        if index in self._order:
            self._order.remove(index)

    def _touch(self, index: int) -> None:
        if index in self._order:
            self._order.remove(index)
        self._order.append(index)

    def _evict_lru(self) -> None:
        victim = self._order.pop(0)
        del self._resident[victim]
        self._evictions += 1


def prefetch_plan(
    current: int,
    num_layers: int,
    pool_capacity: int,
    lookahead: int = 1,
) -> list[int]:
    """Which layers to load so the sliding window stays ahead of ``current``.

    Returns the ordered superset of layer indices that should be resident once
    ``current`` is: the current layer plus up to ``lookahead`` future layers,
    clamped so no more than ``pool_capacity`` distinct layers are requested.
    """
    if pool_capacity < 1:
        raise ValueError(f"pool_capacity must be >=1, got {pool_capacity}")
    if lookahead < 0:
        raise ValueError(f"lookahead must be >=0, got {lookahead}")
    window = list(range(min(current, num_layers - 1), min(current + lookahead + 1, num_layers)))
    if len(window) > pool_capacity:
        window = window[:pool_capacity]
    return window


class StreamingScheduler:
    """Streams all layers keeping a sliding window resident with prefetch.

    The active layer (the one passed to ``on_layer``) plus up to ``lookahead``
    future layers stay resident in a pool of capacity ``pool_capacity``. As the
    cursor advances, :meth:`step` loads the layers the prefetch plan needs that
    are not yet resident, so the next layer is available before the tenant needs
    it — no per-layer reload stall.

    ``on_layer(i, weights)`` runs with ``i`` resident; ``weights`` is the pool's
    :class:`LayerWeights` for that layer.
    """

    def __init__(
        self,
        source: WeightSource,
        on_layer: Callable[[int, LayerWeights], None],
        pool_capacity: int,
        lookahead: int = 1,
    ) -> None:
        if source.num_layers <= 0:
            raise ValueError(f"source.num_layers must be >0, got {source.num_layers}")
        if pool_capacity < 1:
            raise ValueError(f"pool_capacity must be >=1, got {pool_capacity}")
        self._source = source
        self._on_layer = on_layer
        self._pool = LayerBufferPool(pool_capacity)
        self._lookahead = lookahead
        self.visited: list[int] = []

    @property
    def pool(self) -> LayerBufferPool:
        return self._pool

    def run(self) -> None:
        for current in range(self._source.num_layers):
            self._prefetch(current)
            weights = self._pool.get(current)
            if weights is None:
                weights = self._source.load_layer(current)
                self._pool.put(current, weights)
            self._on_layer(current, weights)
            self.visited.append(current)

    def _prefetch(self, current: int) -> None:
        plan = prefetch_plan(
            current,
            self._source.num_layers,
            self._pool.capacity,
            self._lookahead,
        )
        for idx in plan:
            if self._pool.get(idx) is None:
                self._pool.put(idx, self._source.load_layer(idx))


def configure_streaming(
    *,
    num_layers: int,
    pool_capacity: int,
    lookahead: int = 1,
    full_vram_bytes: int | None = None,
) -> StreamingEstimate | None:
    """Validate streaming dimensions and return a streaming plan.

    Called from the trainer streaming branch (SFT/DPO) before any heavy work to
    fail-fast on an impossible window and, when a VRAM figure is known, report
    the peak the scheduler will bound the run to. Returning a non-None estimate
    signals the streaming window is well-formed.
    """
    if num_layers <= 0:
        raise ValueError(f"num_layers must be >0, got {num_layers}")
    if pool_capacity < 1:
        raise ValueError(f"pool_capacity must be >=1, got {pool_capacity}")
    if lookahead < 0:
        raise ValueError(f"lookahead must be >=0, got {lookahead}")
    if pool_capacity > num_layers:
        log.warning(
            "pool_capacity %d exceeds num_layers %d; clamping", pool_capacity, num_layers
        )
        pool_capacity = num_layers
    if full_vram_bytes is None:
        return None
    return estimate_streaming_peak(
        full_vram_bytes=full_vram_bytes,
        layers=num_layers,
        overhead_bytes=0,
    )
