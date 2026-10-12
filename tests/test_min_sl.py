"""Min SL per timeframe: defaults to 0 (off), skips signals whose SL distance is smaller, same
switch as Max SL (Enable Risk Limit), saved in presets and read by API accounts."""
from __future__ import annotations

import os
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import backtest
import logic
from API.runtime import strategy_from_preset


def test_every_default_timeframe_starts_with_min_sl_zero():
    assert all(s.min_sl_usd == 0.0 for s in logic.DEFAULT_TIMEFRAME_SETTINGS.values())
    assert logic.TimeframeSetting(2.0, 10.0).min_sl_usd == 0.0
    custom = logic.resolve_timeframe_setting({"3m": logic.TimeframeSetting(2.0, 10.0, 2.5)}, "4m")
    assert custom.min_sl_usd == 2.5


def test_breach_messages_and_off_values():
    assert logic.sl_limit_breach(1.0, 2.0, 10.0) == "is below min SL 2"
    assert logic.sl_limit_breach(12.0, 2.0, 10.0) == "exceeds max SL 10"
    assert logic.sl_limit_breach(5.0, 2.0, 10.0) is None
    assert logic.sl_limit_breach(0.1, None, None) is None
    assert logic.min_sl_of(logic.TimeframeSetting(2.0, 10.0, -3.0)) == 0.0
    assert logic.below_min_sl_reason(1.0, logic.TimeframeSetting(2.0, 10.0), "3m") is None


def test_backtest_gap_check_uses_min_sl_only_when_risk_limit_is_on():
    tf = {"3m": logic.TimeframeSetting(2.0, 10.0, 2.0)}
    on = backtest.BacktestConfig(strategy_config=logic.StrategyConfig(enable_risk_limit=True, timeframe_settings=tf))
    off = backtest.BacktestConfig(strategy_config=logic.StrategyConfig(enable_risk_limit=False, timeframe_settings=tf))
    assert backtest._min_sl_for(on, "3m") == 2.0
    assert backtest._min_sl_for(off, "3m") is None


def test_api_accounts_read_min_sl_from_preset_and_old_presets_get_zero():
    preset = {"pattern": "Hammer", "fields": {"enable_risk_limit": True},
              "timeframes": {"3m": {"enabled": True, "rr": "2", "sl": "15", "min_sl": "3.5"},
                             "5m": {"enabled": True, "rr": "2", "sl": "15"}}}
    cfg = strategy_from_preset(preset)[2]
    assert cfg.timeframe_settings["3m"].min_sl_usd == 3.5
    assert cfg.timeframe_settings["5m"].min_sl_usd == 0.0


def test_trade_details_show_min_sl_row_and_check():
    import trade_explain

    out = trade_explain._checks(
        {}, [], None, None, None, [], True, "WIN", 100.0, 98.0, 104.0, 100.0, 2.0, 104.0, 1.0, 4.0,
        2.0, None, 0.0, 0.0, False, False, min_sl=3.0,
    )
    assert (False, "SL distance 2 ≥ min SL 3") in out


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox

    import dashboard

    tmp = tmp_path_factory.mktemp("min_sl")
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


def test_dashboard_table_has_min_sl_column_defaulting_to_zero(window):
    table = window.timeframe_widgets["3m"]["rr"].parentWidget()
    while table is not None and not hasattr(table, "horizontalHeaderItem"):
        table = table.parentWidget()
    assert table.horizontalHeaderItem(4).text() == "Min SL ($)"
    assert all(w["min_sl"].text() == "0" for w in window.timeframe_widgets.values())
    assert all(w["min_sl"].text() == "0" for w in window.custom_timeframe_widgets.values())
    assert all(s.min_sl_usd == 0.0 for s in window._collect_timeframe_settings_from_ui().values())


def test_dashboard_min_sl_reaches_the_strategy_and_round_trips_through_presets(window):
    window.timeframe_widgets["3m"]["min_sl"].setText("2.5")
    assert window._collect_timeframe_settings_from_ui()["3m"].min_sl_usd == 2.5
    snap = window._collect_preset_snapshot()
    assert snap["timeframes"]["3m"]["min_sl"] == "2.5"
    window.timeframe_widgets["3m"]["min_sl"].setText("0")
    window._apply_preset_snapshot(snap)
    assert window.timeframe_widgets["3m"]["min_sl"].text() == "2.5"
    old = dict(snap, timeframes={tf: {k: v for k, v in c.items() if k != "min_sl"}
                                 for tf, c in snap["timeframes"].items()})
    window._apply_preset_snapshot(old)
    assert window.timeframe_widgets["3m"]["min_sl"].text() == "0"
    assert strategy_from_preset(snap)[2].timeframe_settings["3m"].min_sl_usd == 2.5


def test_dashboard_flags_bad_min_sl_and_min_above_max(window):
    edits = window.timeframe_widgets["5m"]
    edits["min_sl"].setText("-1")
    assert window._show_field_check(edits["min_sl"])
    edits["min_sl"].setText("abc")
    assert window._show_field_check(edits["min_sl"])
    edits["sl"].setText("10")
    edits["min_sl"].setText("12")
    assert "above Max SL" in window._show_field_check(edits["min_sl"])
    edits["sl"].setText("15")
    assert window._show_field_check(edits["min_sl"]) == ""
    edits["min_sl"].setText("0")
    edits["sl"].setText(f"{logic.DEFAULT_TIMEFRAME_SETTINGS['5m'].max_sl_usd:g}")
