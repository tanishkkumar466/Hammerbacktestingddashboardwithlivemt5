"""ADX indicator: values (Wilder, independent reference), filter rules, backtest/live/API/dashboard wiring."""

import math
from datetime import datetime, timedelta

import numpy as np
import polars as pl
import pytest

import logic
from indicators import adx as a
from indicators.config import ADXConfig, IndicatorStackConfig
from indicators.filter import _adx_passes, apply_indicator_filters, verify_signal_passes_indicators_at_bar

BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL


def _ref_adx(high, low, close, n):
    """Plain-Python Wilder ADX written from the textbook definition (no numpy)."""
    size = len(close)
    tr, pdm, mdm = [0.0] * size, [0.0] * size, [0.0] * size
    for i in range(1, size):
        up, down = high[i] - high[i - 1], low[i - 1] - low[i]
        pdm[i] = up if (up > down and up > 0) else 0.0
        mdm[i] = down if (down > up and down > 0) else 0.0
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

    def rma(x, start):
        out = [math.nan] * size
        prev = sum(x[start:start + n]) / n
        out[start + n - 1] = prev
        for i in range(start + n, size):
            prev = (prev * (n - 1) + x[i]) / n
            out[i] = prev
        return out

    atr, sp, sm = rma(tr, 1), rma(pdm, 1), rma(mdm, 1)
    pdi = [math.nan if math.isnan(t) else (100 * p / t if t > 0 else 0.0) for t, p in zip(atr, sp)]
    mdi = [math.nan if math.isnan(t) else (100 * m / t if t > 0 else 0.0) for t, m in zip(atr, sm)]
    dx = [math.nan if math.isnan(p) else (100 * abs(p - m) / (p + m) if p + m > 0 else 0.0)
          for p, m in zip(pdi, mdi)]
    return rma(dx, n), pdi, mdi


def _ohlc(n=500, seed=3, drift=0.0):
    rng = np.random.default_rng(seed)
    close = 2000.0 + np.cumsum(rng.normal(drift, 1.5, n))
    high = close + rng.uniform(0.1, 2.0, n)
    low = close - rng.uniform(0.1, 2.0, n)
    return high, low, close


@pytest.mark.parametrize("period", [5, 14, 30])
def test_adx_matches_independent_reference(period):
    high, low, close = _ohlc()
    got = a.compute_adx(high, low, close, period)
    ref = _ref_adx(list(high), list(low), list(close), period)
    for g, r in zip(got, ref):
        np.testing.assert_allclose(g, r, rtol=0, atol=1e-9, equal_nan=True)


def test_adx_warmup_bars():
    high, low, close = _ohlc(100)
    adx, pdi, mdi = a.compute_adx(high, low, close, 14)
    assert np.isnan(pdi[13]) and not np.isnan(pdi[14]) and not np.isnan(mdi[14])
    assert np.isnan(adx[26]) and not np.isnan(adx[27])
    assert all(np.isnan(x).all() for x in a.compute_adx(high[:10], low[:10], close[:10], 14))


def test_adx_strong_trend_vs_flat_market():
    n = 200
    up = np.linspace(2000, 2200, n)
    adx, pdi, mdi = a.compute_adx(up + 0.5, up - 0.5, up, 14)
    assert adx[-1] > 50 and pdi[-1] > mdi[-1]
    down = up[::-1].copy()
    adx_d, pdi_d, mdi_d = a.compute_adx(down + 0.5, down - 0.5, down, 14)
    assert adx_d[-1] > 50 and mdi_d[-1] > pdi_d[-1]
    flat = 2000 + np.where(np.arange(n) % 2 == 0, 1.0, -1.0)
    adx_f, _, _ = a.compute_adx(flat + 0.5, flat - 0.5, flat, 14)
    assert adx_f[-1] < 20


def test_adx_start_value_washes_out_within_backtest_warmup():
    import backtest
    from types import SimpleNamespace

    high, low, close = _ohlc(4000)
    warm = backtest.warmup_bars_for(SimpleNamespace(indicator_stack=IndicatorStackConfig(adx=ADXConfig(enabled=True))))
    assert warm == 2 * 60 * 14
    full = a.compute_adx(high, low, close, 14)
    cut = a.compute_adx(high[500:], low[500:], close[500:], 14)
    for f, c in zip(full, cut):
        assert np.max(np.abs(f[500 + warm:] - c[warm:])) < 1e-9


V = dict(adx=30.0, pdi=25.0, mdi=15.0)


@pytest.mark.parametrize("cfg_kw, direction, values, ok", [
    (dict(min_adx=0, max_adx=0), BUY, V, True),                         # every limit off
    (dict(min_adx=30, max_adx=0), BUY, V, True),                        # exactly at min passes
    (dict(min_adx=30.01, max_adx=0), BUY, V, False),
    (dict(min_adx=0, max_adx=30), SELL, V, True),                       # exactly at max passes
    (dict(min_adx=0, max_adx=29.99), SELL, V, False),
    (dict(min_adx=15, max_adx=35), BUY, V, True),
    (dict(max_adx=0, di_rule=a.DI_WITH), BUY, V, True),                 # +DI > −DI
    (dict(max_adx=0, di_rule=a.DI_WITH), SELL, V, False),
    (dict(max_adx=0, di_rule=a.DI_AGAINST), BUY, V, False),
    (dict(max_adx=0, di_rule=a.DI_AGAINST), SELL, V, True),
    (dict(max_adx=0, di_rule=a.DI_WITH), BUY, dict(adx=30.0, pdi=20.0, mdi=20.0), False),  # tie = no side
])
def test_adx_rules(cfg_kw, direction, values, ok):
    cfg = ADXConfig(enabled=True, **cfg_kw)
    got, reason = _adx_passes(direction, values["adx"], values["pdi"], values["mdi"], cfg)
    assert got is ok, reason
    if not ok:
        assert reason.startswith("ADX(14) filter:") and "ADX=" in reason


def test_adx_fails_closed_on_warmup_and_min_above_max():
    ok, reason = _adx_passes(BUY, float("nan"), 20.0, 10.0, ADXConfig(enabled=True))
    assert not ok and "not enough history" in reason
    ok, reason = _adx_passes(BUY, 20.0, 20.0, 10.0, ADXConfig(enabled=True, min_adx=40, max_adx=25))
    assert not ok and "must not be above" in reason


def test_adx_level_and_rule_coercion():
    assert a.coerce_adx_level("", 25.0) == 0.0 and a.coerce_adx_level(None, 25.0) == 0.0
    assert a.coerce_adx_level("abc", 25.0) == 25.0 and a.coerce_adx_level(150, 25.0) == 100.0
    assert a.coerce_adx_period("1") == a.MIN_PERIOD and a.coerce_adx_period("x") == 14
    assert a.coerce_di_rule("nonsense") == a.DI_OFF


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


def test_adx_filter_end_to_end_backtest_and_live_gate_agree():
    close = np.linspace(2000, 2100, 150)  # strong uptrend: ADX high, +DI on top
    df = _df(close)
    last = len(close) - 1
    cases = [
        (ADXConfig(enabled=True, max_adx=25), [True, True]),                         # too strong for both
        (ADXConfig(enabled=True, max_adx=0, di_rule=a.DI_WITH), [False, True]),      # BUY with trend only
        (ADXConfig(enabled=True, max_adx=0, di_rule=a.DI_AGAINST), [True, False]),   # SELL against the rise
        (ADXConfig(enabled=True, max_adx=25, apply_trade_filter=False), [False, False]),
    ]
    for cfg, ignored in cases:
        stack = IndicatorStackConfig(adx=cfg)
        out = apply_indicator_filters([_signal(df, last, BUY), _signal(df, last, SELL)], df, stack)
        assert [s.ignored for s in out] == ignored, cfg
        for d, ign in ((BUY, ignored[0]), (SELL, ignored[1])):
            assert verify_signal_passes_indicators_at_bar(df, last, d, stack)[0] is (not ign)
    out = apply_indicator_filters([_signal(df, last, BUY)], df, IndicatorStackConfig(adx=ADXConfig(enabled=True)))
    assert "ADX(14) filter: needs ADX at or below 25 — trend too strong" in out[0].ignore_reason


def test_adx_off_changes_nothing_for_existing_setups():
    import backtest
    from types import SimpleNamespace

    stack = IndicatorStackConfig()
    assert "adx" not in stack.enabled_indicator_ids()
    assert backtest.warmup_bars_for(SimpleNamespace(indicator_stack=stack)) == backtest.WARMUP_MIN_BARS
    close = np.linspace(2000, 2100, 150)
    df = _df(close)
    sigs = [_signal(df, 149, BUY), _signal(df, 149, SELL)]
    assert apply_indicator_filters(sigs, df, stack) is sigs


def test_api_accounts_read_adx_from_preset():
    from API.runtime import build_indicator_stack

    stack = build_indicator_stack({
        "indicators_added": ["adx"],
        "fields": {"indicators_adx_period": "10", "indicators_adx_min": "15", "indicators_adx_max": "0",
                   "indicators_adx_di_rule": a.DI_WITH, "indicators_adx_apply_filter": True},
    })
    assert stack.adx == ADXConfig(enabled=True, period=10, min_adx=15.0, max_adx=0.0, di_rule=a.DI_WITH)
    assert build_indicator_stack({"indicators": {"adx": {"enabled": True, "di_rule": "nonsense"}}}).adx \
        == ADXConfig(enabled=True)
    assert build_indicator_stack({}).adx == ADXConfig()


def test_live_log_line_shows_adx_values():
    from live import engine as live

    rows = [logic.Candle(timestamp=datetime(2024, 1, 1) + timedelta(minutes=3 * i), open=c, high=c + 0.5,
                         low=c - 0.5, close=c, volume=1.0) for i, c in enumerate(np.linspace(2000, 2100, 150))]
    line = live.indicator_snapshot_text(rows[:-1], rows[-1], IndicatorStackConfig(adx=ADXConfig(enabled=True)))
    assert line.startswith("ADX(14)=") and "+DI=" in line and "−DI=" in line


def test_dashboard_adx_fields_build_the_same_config_save_in_presets_and_show_in_inspect(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    import dashboard

    w = dashboard.BacktestDashboard()
    try:
        assert "adx" in dashboard.INDICATOR_REGISTRY
        w._add_indicator("adx")
        app.processEvents()
        w.field_widgets["indicators_adx_period"].setText("10")
        w.field_widgets["indicators_adx_min"].setText("15")
        w.field_widgets["indicators_adx_max"].setText("40")
        w.field_widgets["indicators_adx_di_rule"].setCurrentText(a.DI_AGAINST)
        stack = w._build_indicator_stack()
        assert stack.adx == ADXConfig(enabled=True, period=10, min_adx=15.0, max_adx=40.0, di_rule=a.DI_AGAINST)
        snap = w._collect_preset_snapshot()
        assert "adx" in snap["indicators_added"] and snap["indicators"]["adx"]["di_rule"] == a.DI_AGAINST

        from API.runtime import build_indicator_stack
        assert build_indicator_stack(snap).adx == stack.adx
        assert any(line.startswith("ADX(10) filter ON") for line in w._live_indicator_preflight_lines(stack))

        html = dashboard.TradeInspectDialog._build_indicator_panel_html(
            dashboard.TradeInspectDialog.__new__(dashboard.TradeInspectDialog),
            {"direction": "BUY"}, stack, close_sig=100.0, close_ent=101.0, signal_ts=None, entry_ts=None,
            adx_sig=(30.0, 12.0, 22.0), adx_ent=(45.0, 12.0, 22.0),
        )
        assert "ADX" in html and "+DI" in html and "30" in html
        assert html.count("700'>PASS") == 1 and html.count("700'>FAIL") == 1  # 45 > max 40 on the entry bar
    finally:
        w._skip_exit_confirm = True
        w.close()
        w.deleteLater()
        app.processEvents()
