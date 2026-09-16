"""Tests for kiln.plan.cpu_fit (CPU serving RAM-fit estimator)."""

from __future__ import annotations

from kiln.config.schema import PlanPolicyConfig
from kiln.plan import PlanResult, Verdict, build_plan
from kiln.plan.cpu_fit import (
    RUNTIME_FLOOR_BYTES,
    STREAM_PAGE_RESERVE_BYTES,
    CPUFit,
    classify_cpu_serve,
    estimate_cpu_serve_bytes,
    estimate_kv_bytes,
    estimate_vocab_bytes,
    max_safe_ctx,
    quant_bytes_per_param,
)


class TestQuantBytes:
    def test_table_values(self):
        assert quant_bytes_per_param("Q8_0") > quant_bytes_per_param("Q4_K_M")
        assert quant_bytes_per_param("Q4_K_M") > quant_bytes_per_param("Q3_K_M")

    def test_unknown_quant_falls_back(self):
        assert quant_bytes_per_param("NO_SUCH") == 0.700


class TestKvBytes:
    def test_formula(self):
        # 2 (K,V) * 32 layers * 4096 ctx * 8 heads * 128 dim * 2 bytes
        assert estimate_kv_bytes(
            n_ctx=4096, layers=32, n_kv_heads=8, head_dim=128
        ) == 2 * 32 * 4096 * 8 * 128 * 2

    def test_q8_no_entity_halves(self):
        f16 = estimate_kv_bytes(n_ctx=4096, layers=32, n_kv_heads=8, head_dim=128)
        q8 = estimate_kv_bytes(
            n_ctx=4096, layers=32, n_kv_heads=8, head_dim=128, kv_dtype="q8_0"
        )
        assert q8 == f16 // 2

    def test_scales_with_context(self):
        base = estimate_kv_bytes(n_ctx=1024, layers=32, n_kv_heads=8, head_dim=128)
        assert estimate_kv_bytes(n_ctx=2048, layers=32, n_kv_heads=8, head_dim=128) == base * 2


class TestVocabBytes:
    def test_tied_is_half(self):
        tied = estimate_vocab_bytes(vocab_size=256_000, hidden_size=4096, tied=True)
        untied = estimate_vocab_bytes(vocab_size=256_000, hidden_size=4096, tied=False)
        assert untied == 2 * tied

    def test_large_vocab_is_large(self):
        # 256k vocab * 4096 hidden * 2 bytes (fp16) > 2 GiB for untied.
        assert estimate_vocab_bytes(vocab_size=256_000, hidden_size=4096, tied=False) > 2 * 1024**3


class TestMaxSafeCtx:
    def test_none_when_fixed_exceeds_ram(self):
        assert max_safe_ctx(fixed_bytes=5 * 1024**3, ram_bytes=4 * 1024**3,
                            layers=32, n_kv_heads=8, head_dim=128) is None

    def test_scales_budget_by_kv_slice(self):
        per_ctx = 2 * 32 * 8 * 128 * 2  # f16, one context token
        fixed = 1 * 1024**3
        ram = fixed + per_ctx * 100
        assert max_safe_ctx(fixed_bytes=fixed, ram_bytes=ram,
                            layers=32, n_kv_heads=8, head_dim=128) == 100


class TestEstimateCpuServeBytes:
    def test_matches_reality_4b_q4_on_4gb(self):
        # 4B at Q4_K_M (0.582 B/param) ≈ 2.3 GiB weights + KV (512 MiB) + floor
        # (1 GiB) ≈ 3.6 GiB < 4 GiB — the whole point of the feature is that
        # a 4B Q4 model DOES fit on a 4 GiB box (tight, mmap).
        fit = estimate_cpu_serve_bytes(
            param_count=4_000_000_000,
            quant="Q4_K_M",
            n_ctx=4096,
            available_ram_bytes=4 * 1024**3,
            streamed=False,
        )
        assert fit.weights_bytes < 3 * 1024**3  # ~2.3 GiB
        assert fit.total_bytes < 4 * 1024**3
        assert fit.total_bytes > 3 * 1024**3  # tight, not comfortable
        verdict = classify_cpu_serve(fit=fit, available_bytes=4 * 1024**3,
                                     policy=PlanPolicyConfig())
        assert verdict in ("Recommended", "Possible (constrained settings)")

    def test_streamed_prices_one_layer_plus_extras(self):
        # 4B streamed: one layer (~2.3GiB total / 32) + extras is far below
        # the full resident footprint; page-cache reserve is charged.
        full = estimate_cpu_serve_bytes(
            param_count=4_000_000_000, quant="Q4_K_M",
            available_ram_bytes=8 * 1024**3, streamed=False,
        )
        streamed = estimate_cpu_serve_bytes(
            param_count=4_000_000_000, quant="Q4_K_M",
            extras_bytes=int(100 * 1024**2),
            available_ram_bytes=8 * 1024**3, streamed=True,
        )
        assert streamed.weights_bytes < full.weights_bytes
        assert streamed.page_reserve_bytes == STREAM_PAGE_RESERVE_BYTES
        assert streamed.streamed is True

    def test_max_ctx_reflects_available_ram(self):
        fit_small = estimate_cpu_serve_bytes(
            param_count=4_000_000_000, quant="Q4_K_M",
            available_ram_bytes=4 * 1024**3, streamed=False,
        )
        fit_big = estimate_cpu_serve_bytes(
            param_count=4_000_000_000, quant="Q4_K_M",
            available_ram_bytes=16 * 1024**3, streamed=False,
        )
        assert fit_big.max_safe_ctx > fit_small.max_safe_ctx

    def test_to_dict_round_trip(self):
        fit = estimate_cpu_serve_bytes(
            param_count=4_000_000_000, quant="Q4_K_M",
            available_ram_bytes=8 * 1024**3, streamed=False,
        )
        d = fit.to_dict()
        assert d["total_bytes"] == fit.total_bytes
        assert d["streamed"] is False


class TestClassifyCpuServe:
    def test_recommended_with_headroom(self):
        fit = CPUFit(
            weights_bytes=1 * 1024**3,
            kv_bytes=int(0.5 * 1024**3),
            runtime_bytes=RUNTIME_FLOOR_BYTES,
            page_reserve_bytes=0,
            streamed=False,
            max_safe_ctx=4096,
        )
        assert classify_cpu_serve(fit=fit, available_bytes=8 * 1024**3,
                                  policy=PlanPolicyConfig()) == "Recommended"


class TestBuildPlanServingFields:
    def test_plan_exposes_serving_fields(self):
        result = build_plan()
        assert isinstance(result, PlanResult)
        assert result.serving_est_gb is None or result.serving_est_gb > 0
        assert result.serving_max_ctx is None or isinstance(result.serving_max_ctx, int)

    def test_plan_to_dict_serializes_serving_verdict(self):
        result = PlanResult(
            backend="cpu", quant_recommendation="Q4_K_M", vram_gb=None,
            ram_gb=4.0, disk_free_gb=50.0, reasoning="test",
            serving_verdict=Verdict.POSSIBLE_CONSTRAINED,
            serving_est_gb=4.5,
        )
        d = result.to_dict()
        assert d["serving_verdict"] == "Possible (constrained settings)"
        assert d["serving_est_gb"] == 4.5
        assert d["training_verdict"] is None
