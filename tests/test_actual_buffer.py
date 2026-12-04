"""Actual buffer: the SL keeps its buffer, the target is RR x (entry -> candle low/high).
Off by default; off must leave every target exactly as before."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import doji_logic
import hammer_context_logic
from live import history as live_history
import logic
from API.runtime import strategy_from_preset
from live.engine import reanchor_sl_tp_to_fill
from strategy import hammer_with_candles_35_logic as hwc35
from strategy import hammer_with_candles_logic as hwc

TF = {"3m": logic.TimeframeSetting(2.0, 100.0)}
BUY_HAMMER = logic.Candle("s", 4036.0, 4050.0, 4000.0, 4042.0)      # classic green, low 4000
SELL_HAMMER = logic.Candle("s", 4004.0, 4040.0, 3990.0, 3998.0)     # inverted red, high 4040


def _hammer_signal(candle, next_open, **cfg_kw):
    cfg = logic.StrategyConfig(**{
        "timeframe_settings": dict(TF), "enable_risk_limit": False,
        "buffer_mode": logic.BufferMode.FLAT_AMOUNT, "sl_buffer_flat": 10.0,
        "inverted_buffer_mode": logic.BufferMode.FLAT_AMOUNT, "inverted_sl_buffer_flat": 10.0,
        **cfg_kw,
    })
    nxt = logic.Candle("n", next_open, next_open + 5, next_open - 5, next_open)
    hr = logic.check_hammer(candle, cfg)
    return logic.build_trade_signal(hr, nxt, "3m", cfg)


def test_users_example_buy_sl_50_with_buffer_10_rr_2_gives_target_80_points():
    off = _hammer_signal(BUY_HAMMER, 4040.0)
    on = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True)
    assert off.stop_loss == on.stop_loss == 3990.0
    assert off.risk == on.risk == 50.0
    assert off.target == 4140.0 and off.tp_buffer == 0.0
    assert on.target == 4120.0 and on.tp_buffer == 10.0
    assert not on.ignored


def test_sell_side_has_its_own_switch():
    off = _hammer_signal(SELL_HAMMER, 4000.0, actual_buffer=True)
    on = _hammer_signal(SELL_HAMMER, 4000.0, inverted_actual_buffer=True)
    assert off.direction == on.direction == logic.TradeDirection.SELL
    assert off.stop_loss == on.stop_loss == 4050.0
    assert off.target == 3900.0
    assert on.target == 3920.0 and on.tp_buffer == 10.0


def test_percent_of_range_buffer_is_left_out_too():
    sig = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True,
                         buffer_mode=logic.BufferMode.PERCENT_OF_RANGE, sl_buffer_pct=10.0)
    assert sig.stop_loss == 3995.0 and sig.tp_buffer == 5.0
    assert sig.target == 4040.0 + 2 * 40.0


def test_fixed_distance_stop_has_no_buffer_so_switch_changes_nothing():
    kw = dict(sl_mode=logic.StopLossMode.FIXED_FROM_ENTRY, sl_fixed_distance=30.0)
    off = _hammer_signal(BUY_HAMMER, 4040.0, **kw)
    on = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True, **kw)
    assert on.tp_buffer == 0.0 and on.target == off.target == 4100.0


def test_no_distance_left_without_the_buffer_is_skipped():
    sig = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True, entry_rule=logic.EntryRule.HAMMER_LOW)
    assert sig.entry_price == 4000.0 and sig.risk == 10.0
    assert sig.ignored and sig.ignore_reason == logic.ACTUAL_BUFFER_NO_TARGET_REASON


def test_doji():
    candle = logic.Candle("s", 4020.0, 4040.0, 4000.0, 4020.5)
    nxt = logic.Candle("n", 4025.0, 4030.0, 4020.0, 4025.0)
    sigs = []
    for on in (False, True):
        cfg = doji_logic.DojiStrategyConfig(
            timeframe_settings=dict(TF), enable_risk_limit=False, actual_buffer=on,
            buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=10.0,
        )
        sigs.append(doji_logic.build_trade_signal(doji_logic.check_doji(candle, cfg), nxt, "3m", cfg))
    off, on = sigs
    assert off.stop_loss == on.stop_loss and on.tp_buffer == 10.0
    assert abs(on.target - on.entry_price) == pytest.approx(2 * (off.risk - 10.0))
    assert abs(off.target - off.entry_price) == pytest.approx(2 * off.risk)


def _hwc_signal(module, **kw):
    signal = logic.Candle("s", 100.0, 103.5, 90.0, 102.0)
    nxt = logic.Candle("n", 102.0, 103.0, 101.0, 102.5)
    cfg = module.prepare_config(module.HammerContextConfig(
        lookback_candles=1, enable_sell=False, enable_risk_limit=False, timeframe_settings=dict(TF),
        buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=0.5, **kw,
    ))
    pads = [logic.Candle("p", 95.0, 96.0, 94.0, 95.0), signal, nxt]
    (sig,) = [s for s in module.run_strategy(pads, "3m", cfg) if not s.ignored]
    return sig


def test_hammer_with_candles():
    off, on = _hwc_signal(hwc), _hwc_signal(hwc, actual_buffer=True)
    assert off.stop_loss == on.stop_loss == 89.5
    assert off.target == 102.0 + 2 * 12.5
    assert on.target == 102.0 + 2 * 12.0 and on.tp_buffer == 0.5


def test_hammer_with_candle_35_pullback_keeps_target_from_signal_entry_minus_buffer():
    off = _hwc_signal(hwc35, entry_pullback_pct=35.0)
    on = _hwc_signal(hwc35, entry_pullback_pct=35.0, actual_buffer=True)
    assert on.await_limit_fill and on.entry_price == off.entry_price < 102.0
    assert off.target == 102.0 + 2 * 12.5
    assert on.target == 102.0 + 2 * 12.0


def test_live_rebuilds_target_from_fill_without_the_buffer():
    on = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True)
    sl, tp = reanchor_sl_tp_to_fill(on, fill_price=4042.0)
    assert sl == 3990.0 and tp == pytest.approx(4042.0 + 2 * 42.0)
    off = _hammer_signal(BUY_HAMMER, 4040.0)
    assert reanchor_sl_tp_to_fill(off, fill_price=4042.0)[1] == pytest.approx(4042.0 + 2 * 52.0)


def test_live_history_and_trade_details_explain_the_target():
    import trade_explain

    on = _hammer_signal(BUY_HAMMER, 4040.0, actual_buffer=True)
    cfg = logic.StrategyConfig(actual_buffer=True, buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=10.0)
    assert live_history.signal_breakdown(on, cfg, "hammer")["tp_buffer"] == 10.0
    text = live_history.tp_calc_text({"rr_multiple": "2", "strategy_sl": "3990", "strategy_tp": "4120",
                                      "signal_entry": "4040", "tp_buffer": "10"})
    assert "risk 40.00" in text and "minus buffer 10.00" in text and "= 80.00" in text
    checks = trade_explain._checks(
        {"tp_buffer": 10.0}, [], None, None, None, [], True, "WIN", 4040.0, 3990.0, 4120.0, 4040.0, 2.0,
        4120.0, 1.0, 80.0, 50.0, None, 0.0, 0.0, False, False,
    )
    target_check = next(c for c in checks if c[1].startswith("Target"))
    assert target_check[0] and "minus buffer 10" in target_check[1]


def test_backtest_ledger_has_tp_buffer_column():
    import backtest

    assert "tp_buffer" in backtest.ledger_to_polars([]).columns


def test_presets_for_live_accounts_carry_the_switch_and_old_presets_are_off():
    for pattern in ("Hammer", hammer_context_logic.PATTERN_LABEL):
        cfg = strategy_from_preset({"pattern": pattern,
                                    "fields": {"actual_buffer": True, "inverted_actual_buffer": "true"}})[2]
        assert cfg.actual_buffer is True and cfg.inverted_actual_buffer is True
        old = strategy_from_preset({"pattern": pattern, "fields": {}})[2]
        assert old.actual_buffer is False and old.inverted_actual_buffer is False
    assert strategy_from_preset({"pattern": "Doji", "fields": {"actual_buffer": True}})[2].actual_buffer is True


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox

    import dashboard

    tmp = tmp_path_factory.mktemp("actual_buffer")
    mp = pytest.MonkeyPatch()
    mp.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(str(tmp / "s.ini"), QSettings.IniFormat))
    mp.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp / "output"))
    mp.setattr(dashboard, "PRESETS_DIR", str(tmp / "presets"))
    mp.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    mp.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    for name in ("information", "warning", "critical", "question"):
        mp.setattr(QMessageBox, name, staticmethod(lambda *a, **k: 0))
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    yield w
    w.deleteLater()
    app.processEvents()
    mp.undo()


def test_dashboard_checkbox_off_by_default_with_info_example(window):
    from PySide6.QtWidgets import QToolButton

    for name in ("actual_buffer", "inverted_actual_buffer"):
        box = window.field_widgets[name]
        assert not box.isChecked()
        assert window.field_labels[name].text() == "Actual Buffer (TP ignores buffer)"
        info = box.parentWidget().findChild(QToolButton, "infoHintButton")
        assert info is not None and "80 points" in info.toolTip() and "100 points" in info.toolTip()


def test_dashboard_switch_reaches_every_pattern_and_round_trips_presets(window):
    for pattern in ("Hammer", hammer_context_logic.PATTERN_LABEL, hammer_context_logic.PATTERN_LABEL_35):
        window.pattern_combo.setCurrentText(pattern)
        window.field_widgets["actual_buffer"].setChecked(True)
        window.field_widgets["inverted_actual_buffer"].setChecked(False)
        cfg = window._build_strategy_config()
        assert cfg.actual_buffer is True and cfg.inverted_actual_buffer is False
    window.pattern_combo.setCurrentText("Doji")
    assert window._build_strategy_config().actual_buffer is True

    window.pattern_combo.setCurrentText("Hammer")
    snap = window._collect_preset_snapshot()
    assert snap["fields"]["actual_buffer"] is True
    window.field_widgets["actual_buffer"].setChecked(False)
    window._apply_preset_snapshot(snap)
    assert window.field_widgets["actual_buffer"].isChecked()
    old = dict(snap, fields={k: v for k, v in snap["fields"].items()
                             if k not in ("actual_buffer", "inverted_actual_buffer")})
    window._apply_preset_snapshot(old)
    assert not window.field_widgets["actual_buffer"].isChecked()


def test_dashboard_greys_out_switch_for_fixed_distance_stop(window):
    combo = window.field_widgets["sl_mode"]
    combo.setCurrentIndex(combo.findData(logic.StopLossMode.FIXED_FROM_ENTRY.value))
    assert not window.field_widgets["actual_buffer"].isEnabled()
    combo.setCurrentIndex(combo.findData(logic.StopLossMode.CANDLE_EXTREME.value))
    assert window.field_widgets["actual_buffer"].isEnabled()
