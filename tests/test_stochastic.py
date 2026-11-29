"""Independent formula, causal-window, live/backtest and persistence checks."""
from dataclasses import replace
from datetime import datetime, timedelta
import pickle
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

import logic
from indicators import stochastic as st
from indicators.config import IndicatorCombineMode, IndicatorStackConfig
from indicators.filter import apply_indicator_filters, verify_signal_passes_indicators_at_bar


def _prices(n=120):
    rng = np.random.default_rng(53)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    return close + rng.uniform(.1, 3, n), close - rng.uniform(.1, 3, n), close


@pytest.mark.parametrize("period,smooth,dperiod", [(14, 3, 3), (5, 1, 3), (1, 1, 1), (20, 5, 8)])
def test_formula_matches_independent_window_reference(period, smooth, dperiod):
    h, l, c = _prices()
    raw = np.full(len(c), np.nan)
    for i in range(period - 1, len(c)):
        lo, hi = min(l[i-period+1:i+1]), max(h[i-period+1:i+1])
        raw[i] = 100 * (c[i] - lo) / (hi - lo)
    def average(a, p):
        return np.array([np.mean(a[i-p+1:i+1]) if i >= p-1 else np.nan for i in range(len(a))])
    expected_k = average(raw, smooth)
    expected_d = average(expected_k, dperiod)
    k, d = st.compute_stochastic(h, l, c, period, smooth, dperiod)
    np.testing.assert_allclose(k, expected_k, atol=1e-10)
    np.testing.assert_allclose(d, expected_d, atol=1e-10)
    assert np.flatnonzero(np.isfinite(k))[0] == period + smooth - 2
    assert np.flatnonzero(np.isfinite(d))[0] == period + smooth + dperiod - 3
    # Future prices cannot change prior values.
    for actual, prefix in zip((k, d), st.compute_stochastic(h[:60], l[:60], c[:60], period, smooth, dperiod)):
        np.testing.assert_allclose(actual[:60], prefix, atol=1e-10)


def test_empty_short_flat_and_missing_data_are_unavailable_and_recover():
    assert all(len(a) == 0 for a in st.compute_stochastic([], [], []))
    assert all(np.isnan(a).all() for a in st.compute_stochastic([1]*20, [1]*20, [1]*20))
    h, l, c = _prices(70)
    h[25] = np.nan
    k, d = st.compute_stochastic(h, l, c, 5, 2, 3)
    assert np.isnan(k[25:30]).all()
    assert np.isfinite(k[31:]).all() and np.isfinite(d[33:]).all()
    with pytest.raises(ValueError):
        st.compute_stochastic([1, 2], [0], [1])
    with pytest.raises(ValueError):
        st.compute_stochastic([[1]], [[0]], [[1]])


@pytest.mark.parametrize("direction,k,d,rule,expected", [
    ("BUY", [40, 60], [50, 50], st.RULE_SIGNAL, True),
    ("SELL", [40, 60], [50, 50], st.RULE_SIGNAL, False),
    ("BUY", [40, 60], [50, 50], st.RULE_CROSS, True),
    ("BUY", [60, 70], [50, 50], st.RULE_CROSS, False),
    ("SELL", [60, 40], [50, 50], st.RULE_CROSS, True),
    ("SELL", [60, 50], [50, 50], st.RULE_CROSS, False),
    ("BUY", [30, 19], [40, 25], st.RULE_LEVELS, True),
    ("BUY", [30, 20], [40, 25], st.RULE_LEVELS, False),
    ("SELL", [70, 81], [60, 75], st.RULE_LEVELS, True),
    ("SELL", [70, 80], [60, 75], st.RULE_LEVELS, False),
    ("BUY", [40, np.nan], [50, 50], st.RULE_SIGNAL, False),
    ("BUY", [np.nan, 60], [50, 50], st.RULE_CROSS, False),
])
def test_rules_and_strict_boundaries(direction, k, d, rule, expected):
    cfg = st.StochasticConfig(rule=rule)
    ok, reason = st.stochastic_passes(direction, 1, np.array(k), np.array(d), cfg)
    assert bool(ok) is expected
    assert bool(reason) is not expected


@pytest.mark.parametrize("rule", st.RULE_CHOICES)
def test_backtest_live_gate_parity_and_display_only(rule):
    h, l, c = _prices(70)
    times = [datetime(2026, 1, 1) + timedelta(minutes=3*i) for i in range(len(c))]
    df = pl.DataFrame(dict(datetime=times, high=h, low=l, close=c, open=c))
    stack = IndicatorStackConfig(stochastic=st.StochasticConfig(enabled=True, apply_trade_filter=True, rule=rule))
    k, d = st.compute_stochastic(h, l, c)
    for i in (0, 13, 17, 30, 69):
        for side in logic.TradeDirection:
            candle = logic.Candle(times[i], c[i], h[i], l[i], c[i])
            signal = logic.TradeSignal(side, candle, candle, c[i], c[i]-1, 1, 2, c[i]+2, "3min")
            expected = st.stochastic_passes(side, i, k, d, stack.stochastic)[0]
            filtered = apply_indicator_filters([signal], df, stack)[0]
            assert filtered.ignored == (not expected)
            assert verify_signal_passes_indicators_at_bar(df, i, side, stack)[0] == expected
            display = replace(stack, stochastic=replace(stack.stochastic, apply_trade_filter=False))
            assert apply_indicator_filters([signal], df, display)[0] is signal
    # A disabled new indicator leaves existing filters unchanged.
    disabled = IndicatorStackConfig()
    assert disabled.enabled_indicator_ids() == []
    assert apply_indicator_filters([signal], df, disabled)[0] is signal


def test_any_all_include_stochastic_and_missing_arrays_fail_closed():
    from indicators.filter import _combine_checks, _indicator_checks_at_index
    cfg = IndicatorStackConfig(stochastic=st.StochasticConfig(enabled=True, apply_trade_filter=True))
    zero = np.zeros(1)
    checks = _indicator_checks_at_index(logic.TradeDirection.BUY, 0, zero, zero, zero, zero, zero, zero, cfg)
    assert checks and not checks[0][0] and "Stochastic" in checks[0][1]
    assert not _combine_checks(cfg, checks + [(True, "")])[0]
    cfg.combine_mode = IndicatorCombineMode.ANY
    assert _combine_checks(cfg, checks + [(True, "")])[0]


def test_api_nested_and_flat_presets_and_old_session_pickles():
    from API.runtime import build_indicator_stack
    nested = dict(enabled=True, k_period=9, smooth_k=2, d_period=4, rule=st.RULE_LEVELS,
                  buy_below=25, sell_above=75, apply_trade_filter=True)
    assert build_indicator_stack({"indicators": {"stochastic": nested}}).stochastic == st.StochasticConfig(**nested)
    fields = {"indicators_stochastic_"+k: v for k, v in nested.items() if k != "enabled"}
    fields["indicators_stochastic_apply_filter"] = "true"
    assert build_indicator_stack({"indicators_added": ["stochastic"], "fields": fields}).stochastic == st.StochasticConfig(**nested)
    assert not build_indicator_stack({}).stochastic.enabled
    assert not build_indicator_stack({"indicators_added": ["stochastic"]}).stochastic.apply_trade_filter
    old = IndicatorStackConfig()
    del old.stochastic
    restored = pickle.loads(pickle.dumps(old))
    assert restored.stochastic == st.StochasticConfig()


def test_coercion_and_warmup():
    import backtest
    assert st.coerce_period(float("inf")) == 14
    assert st.coerce_period(-5) == 1 and st.coerce_period(999) == 500
    assert st.coerce_level(float("nan"), 20) == 20
    cfg = IndicatorStackConfig(stochastic=st.StochasticConfig(enabled=True, k_period=500, smooth_k=500, d_period=500))
    assert backtest.warmup_bars_for(SimpleNamespace(indicator_stack=cfg)) >= 1497
