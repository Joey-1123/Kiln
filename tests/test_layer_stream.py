"""Tests for layer-streaming training (plan D5)."""

import pytest

from kiln.trainer.layer_stream import (
    LayerBufferPool,
    LayerStreamer,
    LayerWeights,
    RAMWeightSource,
    StreamingScheduler,
    canonical_key,
    configure_streaming,
    layer_index_of,
    prefetch_plan,
)


class _FakeModel:
    def __init__(self, n: int) -> None:
        self.num_layers = n
        self.resident: set[int] = set()
        self.peak = 0

    def load_layer(self, i: int) -> None:
        assert i not in self.resident, f"layer {i} already resident (not streamed)"
        self.resident.add(i)
        self.peak = max(self.peak, len(self.resident))

    def unload_layer(self, i: int) -> None:
        self.resident.discard(i)


def test_stream_visits_each_layer_once():
    model = _FakeModel(4)
    seen: list[int] = []
    streamer = LayerStreamer(model, on_layer=seen.append)
    streamer.run()
    assert seen == [0, 1, 2, 3]
    assert streamer.total_layers == 4


def test_stream_keeps_peak_single_layer():
    model = _FakeModel(5)
    streamer = LayerStreamer(model, on_layer=lambda i: None)
    streamer.run()
    # Only one layer resident at a time → peak VRAM ~= one layer.
    assert model.peak == 1
    assert streamer.peak_resident_layers == 1


def test_stream_unloads_after_callback():
    model = _FakeModel(3)
    streamer = LayerStreamer(model, on_layer=lambda i: None)
    streamer.run()
    assert model.resident == set()  # all unloaded at end


# --- LayerWeights / canonical access --------------------------------------


def test_layer_weights_canonicalizes_keys():
    w = LayerWeights({"_orig_mod.model.layers.0.self_attn.q.weight": 1})
    assert w["model.layers.0.self_attn.q.weight"] == 1
    assert dict(w) == {"model.layers.0.self_attn.q.weight": 1}


# --- RAMWeightSource -------------------------------------------------------


def test_ram_source_round_trips():
    src = RAMWeightSource([{"a.weight": 1}, {"a.weight": 2}])
    assert src.num_layers == 2
    assert src.load_layer(1)["a.weight"] == 2


def test_ram_source_requires_nonempty():
    with pytest.raises(ValueError):
        RAMWeightSource([])


def test_ram_source_index_bounds():
    src = RAMWeightSource([{"a.weight": 1}])
    with pytest.raises(IndexError):
        src.load_layer(5)


# --- layer_index_of --------------------------------------------------------


def test_layer_index_of_extracts_index():
    assert layer_index_of("model.layers.3.self_attn.q.weight") == 3
    assert layer_index_of("_orig_mod.model.layers.7.mlp.w1.weight") == 7
    assert layer_index_of("model.embed_tokens.weight") is None


# --- LayerBufferPool --------------------------------------------------------


def test_pool_holds_up_to_capacity():
    pool = LayerBufferPool(2)
    pool.put(0, LayerWeights({"a": 1}))
    pool.put(1, LayerWeights({"a": 2}))
    pool.put(2, LayerWeights({"a": 3}))  # evicts 0 (LRU)
    assert pool.eviction_count == 1
    assert pool.get(0) is None
    assert pool.get(1)["a"] == 2
    assert pool.get(2)["a"] == 3


def test_pool_put_same_index_recends():
    pool = LayerBufferPool(2)
    pool.put(0, LayerWeights({"a": 1}))
    pool.put(1, LayerWeights({"a": 2}))
    pool.put(0, LayerWeights({"a": 10}))  # touches 0, no eviction
    assert pool.eviction_count == 0
    assert pool.resident() == [0, 1]  # 0 most-recently-used after re-put


def test_pool_drop_evicts_specific():
    pool = LayerBufferPool(2)
    pool.put(0, LayerWeights({"a": 1}))
    pool.put(1, LayerWeights({"a": 2}))
    pool.drop(1)
    assert pool.get(1) is None
    assert pool.get(0) is not None
    assert pool.eviction_count == 0  # drop is not an LRU eviction


def test_pool_rejects_zero_capacity():
    with pytest.raises(ValueError):
        LayerBufferPool(0)


# --- prefetch_plan ----------------------------------------------------------


def test_prefetch_plan_window():
    assert prefetch_plan(0, 6, pool_capacity=3, lookahead=2) == [0, 1, 2]
    assert prefetch_plan(4, 6, pool_capacity=3, lookahead=2) == [4, 5]
    assert prefetch_plan(5, 6, pool_capacity=3, lookahead=2) == [5]


def test_prefetch_plan_clamped_to_capacity():
    assert prefetch_plan(0, 10, pool_capacity=2, lookahead=4) == [0, 1]


def test_prefetch_plan_guardrails():
    with pytest.raises(ValueError):
        prefetch_plan(0, 6, 0, 1)
    with pytest.raises(ValueError):
        prefetch_plan(0, 6, 2, -1)


# --- StreamingScheduler ------------------------------------------------------


def test_scheduler_visits_all_with_prefetch():
    src = RAMWeightSource([{"l": i} for i in range(5)])
    seen: list[int] = []
    sched = StreamingScheduler(
        src,
        on_layer=lambda i, _w: seen.append(i),
        pool_capacity=2,
        lookahead=1,
    )
    sched.run()
    assert seen == [0, 1, 2, 3, 4]


def test_scheduler_prefetches_ahead():
    layers = [{"l": i} for i in range(4)]
    loads: list[int] = []

    class _Recording(RAMWeightSource):
        def load_layer(self, index):
            loads.append(index)
            return super().load_layer(index)

    src = _Recording(layers)
    sched = StreamingScheduler(
        src, on_layer=lambda i, _w: None, pool_capacity=2, lookahead=1
    )
    sched.run()
    # layer 0 loads first; layer 1 is prefetched (into the pool) before its callback.
    assert loads[0] == 0
    assert 1 in loads


# --- SafetensorsLayerSource (disk) -------------------------------------------

try:
    import safetensors.torch  # noqa: F401

    _HAS_ST = True
except ImportError:
    _HAS_ST = False


@pytest.mark.skipif(not _HAS_ST, reason="safetensors not installed")
def test_safetensors_source_loads_layer(tmp_path):
    import safetensors.torch

    safetensors.torch.save_file(
        {"model.layers.0.self_attn.q.weight": pytest.importorskip("torch").ones(4)},
        str(tmp_path / "layer_000.safetensors"),
    )
    safetensors.torch.save_file(
        {"a.w": pytest.importorskip("torch").ones(2)},
        str(tmp_path / "layer_001.safetensors"),
    )
    src = __import__(
        "kiln.trainer.layer_stream", fromlist=["SafetensorsLayerSource"]
    ).SafetensorsLayerSource(str(tmp_path))
    assert src.num_layers == 2
    w = src.load_layer(0)
    assert set(w) == {"model.layers.0.self_attn.q.weight"}


def test_canonical_key_strips_wrappers():
    assert canonical_key("_orig_mod.model.layers.0.inner.weight") == "model.layers.0.weight"


# --- configure_streaming ------------------------------------------------------


def test_configure_streaming_validates_dimensions():
    est = configure_streaming(num_layers=32, pool_capacity=2, lookahead=1)
    assert est is None  # no full_vram given


def test_configure_streaming_reports_estimate():
    est = configure_streaming(
        num_layers=32, pool_capacity=2, lookahead=1, full_vram_bytes=3200
    )
    assert est is not None
    assert est.layers == 32
    assert est.streaming_peak_bytes < est.full_vram_bytes


def test_configure_streaming_clamps_capacity():
    est = configure_streaming(num_layers=2, pool_capacity=8, lookahead=1)
    assert est is None  # valid after clamping, no vram


def test_configure_streaming_guardrails():
    with pytest.raises(ValueError):
        configure_streaming(num_layers=0, pool_capacity=2)
    with pytest.raises(ValueError):
        configure_streaming(num_layers=4, pool_capacity=0)
    with pytest.raises(ValueError):
        configure_streaming(num_layers=4, pool_capacity=2, lookahead=-1)
