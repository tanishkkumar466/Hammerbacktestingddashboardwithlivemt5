"""MACD indicator: values (TradingView + MT5 style), filter rules, backtest/live/API/dashboard wiring."""

import os
from datetime import datetime, timedelta

import numpy as np
import polars as pl
import pytest

import logic
from indicators import macd as m
from indicators.config import IndicatorStackConfig, MACDConfig
from indicators.filter import _macd_passes, apply_indicator_filters, verify_signal_passes_indicators_at_bar

BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL


def _ref_ema(x, n):
    out = [float("nan")] * len(x)
    first = next(i for i, v in enumerate(x) if v == v)
    prev = sum(x[first:first + n]) / n
    out[first + n - 1] = prev
    k = 2.0 / (n + 1)
    for i in range(first + n, len(x)):
        prev = x[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _ref_sma(x, n):
    out = [float("nan")] * len(x)
    first = next(i for i, v in enumerate(x) if v == v)
    for i in range(first + n - 1, len(x)):
        out[i] = sum(x[i - n + 1:i + 1]) / n
    return out


def _prices(n=400, seed=7):
    rng = np.random.default_rng(seed)
    return 2000.0 + np.cumsum(rng.normal(0, 1.5, n))


def test_macd_matches_independent_reference_tradingview_and_mt5():
    close = _prices()
    fast, slow = _ref_ema(list(close), 12), _ref_ema(list(close), 26)
    line_ref = [a - b for a, b in zip(fast, slow)]
    for source, sig_ref in ((m.SOURCE_TRADINGVIEW, _ref_ema(line_ref, 9)), (m.SOURCE_MT5, _ref_sma(line_ref, 9))):
        line, sig, hist = m.compute_macd(close, 12, 26, 9, source)
        np.testing.assert_allclose(line, line_ref, rtol=0, atol=1e-9, equal_nan=True)
        np.testing.assert_allclose(sig, sig_ref, rtol=0, atol=1e-9, equal_nan=True)
        np.testing.assert_allclose(hist, line - sig, equal_nan=True)


def test_macd_warmup_and_styles_differ():
    close = _prices(120)
    line, tv, _ = m.compute_macd(close, 12, 26, 9, m.SOURCE_TRADINGVIEW)
    _, mt5, _ = m.compute_macd(close, 12, 26, 9, m.SOURCE_MT5)
    assert np.isnan(line[24]) and not np.isnan(line[25])
    assert np.isnan(tv[32]) and not np.isnan(tv[33]) and not np.isnan(mt5[33])
    assert np.nanmax(np.abs(tv - mt5)) > 0


def test_macd_start_value_washes_out_after_warmup():
    """Backtest warmup is long enough that the EMA start (SMA seed vs first price) no longer matters."""
    close = _prices(1500)
    line, sig, _ = m.compute_macd(close)

    def ema_first_value(x, n):
        out, k = np.empty(len(x)), 2.0 / (n + 1)
        out[0] = x[0]
        for i in range(1, len(x)):
            out[i] = x[i] * k + out[i - 1] * (1 - k)
        return out

    alt_line = ema_first_value(close, 12) - ema_first_value(close, 26)
    alt_sig = ema_first_value(alt_line, 9)
    warm = 40 * (26 + 9)
    assert np.max(np.abs(line[warm:] - alt_line[warm:])) < 1e-9
    assert np.max(np.abs(sig[warm:] - alt_sig[warm:])) < 1e-9


def _arrays(line, sig):
    return np.array(line, dtype=float), np.array(sig, dtype=float)


@pytest.mark.parametrize("rule,line,sig,buy_ok,sell_ok", [
    (m.RULE_SIGNAL, [1.0], [0.5], True, False),
    (m.RULE_SIGNAL, [-1.0], [-0.5], False, True),
    (m.RULE_ZERO, [0.2], [0.9], True, False),
    (m.RULE_ZERO, [-0.2], [-0.9], False, True),
    (m.RULE_BOTH, [0.2], [0.1], True, False),
    (m.RULE_BOTH, [-0.2], [0.1], False, True),
    (m.RULE_BOTH, [-0.2], [-0.5], False, False),
    (m.RULE_BOTH, [0.2], [0.5], False, False),
])
def test_macd_rules_on_one_bar(rule, line, sig, buy_ok, sell_ok):
    l, s = _arrays(line, sig)
    cfg = MACDConfig(enabled=True, rule=rule)
    assert _macd_passes(BUY, 0, l, s, cfg)[0] is buy_ok
    assert _macd_passes(SELL, 0, l, s, cfg)[0] is sell_ok


def test_macd_crossed_recently_rule():
    #        bar:  0     1     2     3     4     5
    line, sig = _arrays([-1.0, -0.5, 0.2, 0.5, 0.8, 1.0], [0.0, 0.0, 0.0, 0.1, 0.2, 0.3])
    cross_at = 2
    for bars in (1, 2, 3, 4):
        cfg = MACDConfig(enabled=True, rule=m.RULE_CROSS, cross_within_bars=bars)
        ok, reason = _macd_passes(BUY, 5, line, sig, cfg)
        assert ok is (5 - cross_at < bars), (bars, reason)
    cfg = MACDConfig(enabled=True, rule=m.RULE_CROSS, cross_within_bars=1)
    assert _macd_passes(BUY, cross_at, line, sig, cfg)[0] is True
    assert _macd_passes(SELL, cross_at, line, sig, cfg)[0] is False
    down_line, down_sig = -line, -sig
    assert _macd_passes(SELL, cross_at, down_line, down_sig, cfg)[0] is True


def test_macd_fails_closed_on_warmup_and_bad_periods():
    l, s = _arrays([np.nan, 1.0], [np.nan, np.nan])
    ok, reason = _macd_passes(BUY, 1, l, s, MACDConfig(enabled=True))
    assert not ok and "not enough history" in reason
    ok, reason = _macd_passes(BUY, 0, *_arrays([1.0], [0.0]), MACDConfig(enabled=True, fast_period=30, slow_period=26))
    assert not ok and "fast period must be smaller" in reason


def _df(close):
    start = datetime(2024, 1, 1)
    n = len(close)
    return pl.DataFrame({
        "datetime": [start + timedelta(minutes=3 * i) for i in range(n)],
        "open": close, "high": close + 0.5, "low": close - 0.5, "close": close, "volume": np.ones(n),
    })


def _signal(df, i, direction):
    row = df.row(i, named=True)
    candle = logic.Candle(timestamp=row["datetime"], open=row["open"], high=row["high"],
                          low=row["low"], close=row["close"], volume=row["volume"])
    return logic.TradeSignal(direction=direction, hammer_candle=candle, entry_candle=candle,
                             entry_price=row["close"], stop_loss=row["close"] - 1, risk=1.0,
                             rr_multiple=2.0, target=row["close"] + 2, timeframe="3min")


def test_macd_filter_end_to_end_backtest_and_live_gate_agree():
    close = np.concatenate([np.linspace(2000, 1990, 60), np.linspace(1990, 2030, 60)])
    df = _df(close)
    stack = IndicatorStackConfig(macd=MACDConfig(enabled=True))
    last = len(close) - 1
    out = apply_indicator_filters([_signal(df, last, BUY), _signal(df, last, SELL)], df, stack)
    assert [s.ignored for s in out] == [False, True]
    assert "MACD(12,26,9) filter: SELL requires MACD below the signal line" in out[1].ignore_reason
    assert verify_signal_passes_indicators_at_bar(df, last, BUY, stack)[0] is True
    assert verify_signal_passes_indicators_at_bar(df, last, SELL, stack)[0] is False

    off = IndicatorStackConfig(macd=MACDConfig(enabled=True, apply_trade_filter=False))
    assert [s.ignored for s in apply_indicator_filters([_signal(df, last, SELL)], df, off)] == [False]


def test_macd_off_changes_nothing_for_existing_setups():
    stack = IndicatorStackConfig()
    assert "macd" not in stack.enabled_indicator_ids()
    import backtest
    from types import SimpleNamespace

    assert backtest.warmup_bars_for(SimpleNamespace(indicator_stack=stack)) == backtest.WARMUP_MIN_BARS
    on = IndicatorStackConfig(macd=MACDConfig(enabled=True, slow_period=26, signal_period=9))
    assert backtest.warmup_bars_for(SimpleNamespace(indicator_stack=on)) == 40 * 35 > backtest.WARMUP_MIN_BARS


def test_api_accounts_read_macd_from_preset():
    from API.runtime import build_indicator_stack

    stack = build_indicator_stack({
        "indicators_added": ["macd"],
        "fields": {"indicators_macd_fast": "8", "indicators_macd_slow": "21", "indicators_macd_signal": "5",
                   "indicators_macd_rule": m.RULE_CROSS, "indicators_macd_cross_bars": "2",
                   "indicators_macd_source": m.SOURCE_MT5, "indicators_macd_apply_filter": True},
    })
    assert stack.macd == MACDConfig(enabled=True, fast_period=8, slow_period=21, signal_period=5,
                                    rule=m.RULE_CROSS, cross_within_bars=2, source=m.SOURCE_MT5)
    assert build_indicator_stack({"indicators": {"macd": {"enabled": True, "rule": "nonsense"}}}).macd.rule \
        == m.RULE_SIGNAL


def test_dashboard_macd_fields_build_the_same_config_and_save_in_presets(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    import dashboard

    w = dashboard.BacktestDashboard()
    try:
        assert "macd" in dashboard.INDICATOR_REGISTRY
        w._add_indicator("macd")
        app.processEvents()
        w.field_widgets["indicators_macd_fast"].setText("8")
        w.field_widgets["indicators_macd_rule"].setCurrentText(m.RULE_ZERO)
        w.field_widgets["indicators_macd_source"].setCurrentText(m.SOURCE_MT5)
        stack = w._build_indicator_stack()
        assert stack.macd == MACDConfig(enabled=True, fast_period=8, rule=m.RULE_ZERO, source=m.SOURCE_MT5)
        snap = w._collect_preset_snapshot()
        assert "macd" in snap["indicators_added"]
        assert snap["indicators"]["macd"]["rule"] == m.RULE_ZERO

        from API.runtime import build_indicator_stack
        assert build_indicator_stack(snap).macd == stack.macd
        assert any("MACD(8,26,9) filter ON" in line for line in w._live_indicator_preflight_lines(stack))
    finally:
        w._skip_exit_confirm = True
        w.close()
        w.deleteLater()
        app.processEvents()
