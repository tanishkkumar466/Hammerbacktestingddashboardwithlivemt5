"""
Results / Parameters UX: typing-mistake warnings block Run and Live, exit confirmation,
run parameter table above the metrics, metric arrange (order / hide / tabs / panels),
History columns + editable Notes, Compare metrics + parameter differences.
"""
from __future__ import annotations

import os
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

import polars as pl  # noqa: E402
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QCloseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox  # noqa: E402

import results_views as rv  # noqa: E402


def _metric_df(groups):
    rows = []
    for g in groups:
        for model in ("best_case", "candle_bias", "worst_case"):
            row = {"group": g, "exit_model": model}
            for i, key in enumerate(rv.METRIC_KEYS):
                row[key] = float(i + 1)
            rows.append(row)
    return pl.DataFrame(rows)


def _tables():
    return {"overall": _metric_df(["ALL"]), "by_timeframe": _metric_df(["15min"]),
            "by_direction": _metric_df(["BUY", "SELL"]), "by_session": _metric_df(["Asian"]),
            "by_market": _metric_df(["spot"]), "by_year": _metric_df(["2026"]),
            "by_month": _metric_df(["2026-09"])}


@pytest.fixture()
def dash(tmp_path, monkeypatch):
    import dashboard

    ini = str(tmp_path / "settings.ini")
    monkeypatch.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(dashboard, "PRESETS_DIR", str(tmp_path / "presets"))
    monkeypatch.setattr(dashboard, "LIVE_DESK_PATH", str(tmp_path / "live_desk.json"))
    monkeypatch.setattr(dashboard, "RUN_DATABASE_PATH", str(tmp_path / "run_history.db"))
    monkeypatch.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    monkeypatch.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    popups = []
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name,
                            staticmethod(lambda *a, _n=name, **k: popups.append((_n, a[1], a[2])) or 0))
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    w._wire_field_checks()
    yield w, popups, app, dashboard
    w.deleteLater()
    app.processEvents()


# ---------------------------------------------------------------- 4) typing mistakes

def test_comma_turns_field_red_with_hover_warning_and_clears_when_fixed(dash):
    w, _popups, app, _d = dash
    field = w.field_widgets["body_pct"]
    field.setText("2,0")
    app.processEvents()
    assert field.property("invalidInput") is True
    assert field.toolTip().startswith("\u26a0") and "comma" in field.toolTip()
    field.setText("20")
    app.processEvents()
    assert field.property("invalidInput") is False
    assert not field.toolTip().startswith("\u26a0")


def test_run_is_refused_and_lists_the_bad_field(dash, monkeypatch):
    w, popups, app, dashboard = dash
    started = []
    monkeypatch.setattr(dashboard, "BacktestWorker", lambda *a, **k: started.append(a))
    w.field_widgets["body_pct"].setText("2,0")
    w._on_run_clicked()
    assert started == []
    assert popups and popups[-1][0] == "critical"
    assert "Body" in popups[-1][2] and "2,0" in popups[-1][2] and "comma" in popups[-1][2]


def test_bad_rr_on_a_selected_timeframe_blocks_run_but_unselected_does_not(dash):
    w, _popups, app, _d = dash
    selected = set(w._selected_timeframe_folders())
    rr_selected = rr_unselected = None
    for store in (w.timeframe_widgets, w.custom_timeframe_widgets):
        for tf, tw in store.items():
            folder = tw["rr"].property("checkFolder")
            if folder in selected and rr_selected is None:
                rr_selected = tw["rr"]
            elif folder not in selected and rr_unselected is None:
                rr_unselected = tw["rr"]
    assert rr_selected is not None
    rr_selected.setText("1,5")
    assert any(b["widget"] is rr_selected for b in w._invalid_parameter_fields())
    rr_selected.setText("1.5")
    if rr_unselected is not None:
        rr_unselected.setText("abc")
        assert not any(b["widget"] is rr_unselected for b in w._invalid_parameter_fields())
        # Live uses every timeframe's RR / SL
        assert any(b["widget"] is rr_unselected for b in w._invalid_parameter_fields(for_live=True))


def test_hidden_or_disabled_fields_never_block(dash):
    w, _popups, app, _d = dash
    hidden = next((x for x in w._value_checked_widgets()
                   if not x.property("checkFolder") and not w._field_is_relevant(x)), None)
    if hidden is not None:
        hidden.setText("abc")
        assert not any(b["widget"] is hidden for b in w._invalid_parameter_fields())
    field = w.field_widgets["body_pct"]
    field.setText("abc")
    field.setEnabled(False)
    assert not any(b["widget"] is field for b in w._invalid_parameter_fields())
    field.setEnabled(True)
    field.setText("20")


def test_dates_checked_for_format_and_order(dash):
    w, _popups, app, _d = dash
    w.field_widgets["start_date"].setText("2026-09-19")
    w.field_widgets["end_date"].setText("2026-09-01")
    assert any("after End Date" in b["problem"] for b in w._invalid_parameter_fields())
    w.field_widgets["end_date"].setText("19/09/2026")
    assert any("YYYY-MM-DD" in b["problem"] for b in w._invalid_parameter_fields())
    w.field_widgets["start_date"].setText("")
    w.field_widgets["end_date"].setText("")
    assert not any(b["where"].endswith("Date") for b in w._invalid_parameter_fields())


def test_live_strategy_collect_raises_on_typing_mistake(dash):
    w, _popups, app, _d = dash
    w.field_widgets["body_pct"].setText("2,0")
    with pytest.raises(ValueError, match="comma"):
        w._collect_live_strategy_from_parameters()
    w.field_widgets["body_pct"].setText("20")
    w._collect_live_strategy_from_parameters()


# ---------------------------------------------------------------- 6) exit confirmation

def test_close_asks_first_and_stay_keeps_the_app_open(dash, monkeypatch):
    w, _popups, app, dashboard = dash
    asked = []
    monkeypatch.setattr(dashboard.BacktestDashboard, "_confirm_exit",
                        lambda self: asked.append(1) or False)
    event = QCloseEvent()
    w.closeEvent(event)
    assert asked == [1]
    assert not event.isAccepted()


def test_confirm_exit_defaults_to_stay(dash, monkeypatch):
    w, _popups, app, dashboard = dash
    seen = {}

    def fake_exec(box):
        seen["text"] = box.text()
        seen["default"] = box.defaultButton().text()
        seen["escape"] = box.escapeButton().text()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert w._confirm_exit() is False           # nothing clicked (Esc / window X) = stay
    assert "exit" in seen["text"].lower()
    assert seen["default"] == "Stay" and seen["escape"] == "Stay"


# ---------------------------------------------------------------- 1) parameter table

def test_run_parameter_rows_cover_run_details_timeframes_and_visible_fields(dash):
    w, _popups, app, _d = dash
    w.field_widgets["start_date"].setText("2026-09-01")
    w.field_widgets["end_date"].setText("2026-09-19")
    cfg = w._build_backtest_config(w._build_strategy_config())
    rows = w._run_parameter_rows(cfg)
    by_label = {(r["section"], r["label"]): r["value"] for r in rows}
    assert by_label[("Run", "Strategy")] == w.pattern_combo.currentText()
    assert by_label[("Run", "Start date")] == "2026-09-01 (included)"
    assert by_label[("Run", "End date")] == "2026-09-19 (included)"
    assert ("Run", "Timeframes tested") in by_label
    tf_rows = [r for r in rows if r["section"] == "Timeframes"]
    assert len(tf_rows) == 3 * len(cfg.timeframes_to_test)  # RR, Max SL, Min SL
    keys = {r["key"] for r in rows}
    assert "field|body_pct" in keys
    assert "field|symbol" not in keys and "field|start_date" not in keys
    # nothing from a hidden (other-pattern) field
    for r in rows:
        name = r["key"].split("|", 1)[1] if r["key"].startswith("field|") else None
        if name:
            assert w._field_is_relevant(w.field_widgets[name]) if isinstance(w.field_widgets[name], QLineEdit) else True


def test_run_summary_rows_read_like_the_live_card(dash):
    w, _popups, app, _d = dash
    w.field_widgets["start_date"].setText("2026-09-01")
    w.field_widgets["end_date"].setText("2026-09-19")
    cfg = w._build_backtest_config(w._build_strategy_config())
    summary = dict((k, v) for k, v in w._run_summary_rows(cfg))
    assert summary["Pattern"] == w.pattern_combo.currentText()
    assert summary["Dates"] == "2026-09-01 \u2192 2026-09-19 (both days included)"
    assert "RR" in summary["Timeframes"] and "SL $" in summary["Timeframes"]
    assert summary["Sizing"].startswith("fixed risk $") or "per trade" in summary["Sizing"]
    for live_key, _v in w._live_strategy_detail_rows(w.pattern_combo.currentText()):
        assert live_key in summary
    assert all("<" not in v for v in summary.values())


def test_summary_card_placeholder_fallback_and_full_parameter_table(dash):
    from PySide6.QtWidgets import QTableWidget

    w, _popups, app, _d = dash
    w.last_output_dir = None
    w._show_run_parameters(None)
    assert "After a run" in w.run_params_summary.text()
    assert not w.run_params_all_btn.isEnabled()
    rows = [rv.param_row("Run", "Symbol", "XAUUSD"), rv.param_row("Run", "Strategy", "Hammer"),
            rv.param_row("Run", "Market data", "spot"), rv.param_row("Body", "Body %", 20)]
    w._show_run_parameters(rows)                       # older run: summary from the Run rows
    assert "XAUUSD" in w.run_params_summary.text() and "Body %" not in w.run_params_summary.text()
    assert w.run_params_all_btn.isEnabled()
    w._show_run_parameters(rows, [["Pattern", "Hammer"], ["Dates", "all data"]])
    assert "all data" in w.run_params_summary.text() and "XAUUSD" not in w.run_params_summary.text()
    table = QTableWidget()
    w._fill_run_parameters_table(table, rows)
    texts = [table.item(r, 0).text() for r in range(table.rowCount())]
    assert texts == ["Run", "Symbol", "Market data", "Body", "Body %"]
    assert table.item(1, 3).text() == "Hammer"      # two parameters per row


def test_run_complete_writes_parameters_file_and_reloads_it(dash, tmp_path, monkeypatch):
    w, _popups, app, dashboard = dash
    out = tmp_path / "run1"
    out.mkdir()
    monkeypatch.setattr(dashboard.BacktestDashboard, "_display_charts", lambda self, d: None)
    monkeypatch.setattr(dashboard.BacktestDashboard, "_save_run_to_database", lambda self, *a: ("", ""))
    monkeypatch.setattr(dashboard.session_state, "save_run_config", lambda *a, **k: None)
    w._pending_run_parameters = [rv.param_row("Run", "Symbol", "XAUUSD")]
    w._pending_run_summary = [["Pattern", "Hammer"], ["Data", "XAUUSD \u00b7 spot"]]
    w._worker = None
    w._on_run_complete(_tables(), str(out), str(tmp_path / "plots"))
    assert rv.load_run_parameters(str(out)) == [rv.param_row("Run", "Symbol", "XAUUSD")]
    assert rv.load_run_summary(str(out)) == [["Pattern", "Hammer"], ["Data", "XAUUSD \u00b7 spot"]]
    assert "XAUUSD" in w.run_params_summary.text() and "Pattern" in w.run_params_summary.text()
    assert w._pending_run_parameters == [] and w._pending_run_summary == []
    assert w.overall_table.rowCount() == 32          # Overall metrics filled under the card


# ---------------------------------------------------------------- 3) arrange metrics

def test_arranged_metrics_order_hide_tabs_and_panels(dash):
    w, _popups, app, _d = dash
    w._set_settings_list("metrics/order", ["net_pnl", "win_rate_pct"] + [
        k for k in rv.METRIC_KEYS if k not in ("net_pnl", "win_rate_pct")])
    w._set_settings_list("metrics/hidden", ["total_signals"])
    w._set_settings_list("metrics/tab_order", ["By Session", "Overall"] + [
        n for n in rv.METRIC_TAB_NAMES if n not in ("By Session", "Overall")])
    w._set_settings_list("metrics/tabs_hidden", ["By Month"])
    w._set_settings_list("metrics/panels_hidden", ["params", "buy_sell"])
    w._apply_metrics_layout_widgets()
    w.last_tables = _tables()
    w._fill_metric_tables(w.last_tables)

    first_rows = [w.overall_table.item(r, 0).text() for r in range(3)]
    assert first_rows == ["Net Pnl", "Win Rate Pct", "Total Trades"]
    all_rows = [w.overall_table.item(r, 0).text() for r in range(w.overall_table.rowCount())]
    assert "Total Signals" not in all_rows and len(all_rows) == 31

    headers = [w.by_session_table.horizontalHeaderItem(c).text() for c in range(w.by_session_table.columnCount())]
    assert headers[:4] == ["Group", "Exit Model", "Net Pnl", "Win Rate Pct"]
    assert "Total Signals" not in headers

    tabs = [w.metrics_sub_tabs.tabText(i) for i in range(w.metrics_sub_tabs.count())]
    assert tabs[:2] == ["By Session", "Overall"] and "By Month" not in tabs and len(tabs) == 6
    assert w.run_params_box.isHidden() and w.buy_sell_summary.isHidden()
    assert not w.results_color_legend.isHidden()

    for key in ("metrics/order", "metrics/hidden", "metrics/tab_order", "metrics/tabs_hidden",
                "metrics/panels_hidden"):
        w._settings.remove(key)
    w._apply_metrics_layout_widgets()
    w._fill_metric_tables(w.last_tables)
    assert w.metrics_sub_tabs.count() == 7
    assert w.overall_table.item(0, 0).text() == "Total Signals"
    assert not w.run_params_box.isHidden()


# ---------------------------------------------------------------- 2) history + 5) compare

@pytest.fixture()
def saved_runs(dash, tmp_path):
    import hammer_context_logic as hc
    import logic
    from backtest import BacktestConfig, PositionSizingMode

    w, _popups, app, dashboard = dash
    ratios = logic.HammerRatioConfig(body_pct=20.0, body_tol=25.0)

    def cfg(risk):
        return BacktestConfig(
            strategy_config=hc.HammerContextConfig(
                buy_hammer_ratios=ratios, sell_hammer_ratios=ratios, lookback_candles=2,
                timeframe_settings={"1h": logic.TimeframeSetting(1.6, 18.0)},
            ),
            pattern_type="hammer_with_candles", symbol="XAUUSD", data_root="data",
            start_date=datetime(2026, 1, 1), timeframes_to_test=["1hour"],
            position_sizing_mode=PositionSizingMode.FIXED_RISK_USD, fixed_risk_usd=risk,
            starting_capital=10000.0,
        )

    params_a = [rv.param_row("Body", "Body %", 20, key="field|body_pct"),
                rv.param_row("Run Settings", "Fixed Risk per Trade ($)", 100, key="field|fixed_risk_usd")]
    params_b = [rv.param_row("Body", "Body %", 20, key="field|body_pct"),
                rv.param_row("Run Settings", "Fixed Risk per Trade ($)", 250, key="field|fixed_risk_usd")]
    sid_a, _, _ = w.run_db.save_run(cfg(100.0), _tables(), str(tmp_path / "a"), "", params_rows=params_a)
    sid_b, _, _ = w.run_db.save_run(cfg(250.0), _tables(), str(tmp_path / "b"), "", params_rows=params_b)
    sid_c, _, _ = w.run_db.save_run(cfg(300.0), _tables(), str(tmp_path / "c"), "")   # older-style run
    w._refresh_run_history_table()
    return w, sid_a, sid_b, sid_c


def test_history_has_metrics_per_exit_model_and_parameter_columns(saved_runs):
    w, sid_a, sid_b, sid_c = saved_runs
    catalog = dict(w._history_column_catalog())
    assert "NetProfit_WC" in catalog and "NetProfit_CB" in catalog and "NetProfit_BC" in catalog
    assert catalog["P:field|fixed_risk_usd"] == "Fixed Risk per Trade ($)"
    assert "Notes" in w._history_visible_column_keys()

    w._save_history_columns(["StrategyID", "P:field|fixed_risk_usd", "NetProfit_BC", "Notes"] +
                            [k for k in catalog if k not in ("StrategyID", "P:field|fixed_risk_usd",
                                                             "NetProfit_BC", "Notes")],
                            ["StrategyID", "P:field|fixed_risk_usd", "NetProfit_BC", "Notes"])
    w._populate_history_table(w._history_rows_all)
    headers = [w.history_table.horizontalHeaderItem(c).text() for c in range(w.history_table.columnCount())]
    assert headers == ["Strategy ID", "Fixed Risk per Trade ($)", "Net PnL (BC)", "Notes"]
    by_sid = {w.history_table.item(r, 0).text(): r for r in range(w.history_table.rowCount())}
    assert w.history_table.item(by_sid[str(sid_b)], 1).text() == "250"
    assert w.history_table.item(by_sid[str(sid_c)], 1).text() == ""          # no snapshot -> blank


def test_history_notes_edit_saves_and_other_cells_are_read_only(saved_runs):
    import dashboard
    from PySide6.QtCore import Qt

    w, sid_a, _sid_b, _sid_c = saved_runs
    keys = w._history_shown_keys
    row = next(r for r in range(w.history_table.rowCount())
               if w.history_table.item(r, 0).text() == str(sid_a))
    notes = w.history_table.item(row, keys.index("Notes"))
    assert notes.flags() & Qt.ItemIsEditable
    assert not (w.history_table.item(row, 0).flags() & Qt.ItemIsEditable)
    notes.setText("best so far")
    saved = {r["StrategyID"]: r["Notes"] for r in w.run_db.fetch_run_history()}
    assert saved[sid_a] == "best so far"
    with pytest.raises(ValueError):
        w.run_db.update_strategy_text(sid_a, "NetProfit", "1")
    assert notes.data(dashboard._HistoryItem.SID_ROLE) == sid_a


def test_history_header_drag_is_remembered(saved_runs):
    w, *_ = saved_runs
    keys = list(w._history_shown_keys)
    header = w.history_table.horizontalHeader()
    header.moveSection(header.visualIndex(len(keys) - 1), 1)
    assert w._history_visible_column_keys()[1] == keys[-1]
    w._populate_history_table(w._history_rows_all)
    assert w.history_table.horizontalHeaderItem(1).text() == \
        w._history_header_map()[keys[-1]]


def test_compare_uses_chosen_metrics_models_and_shows_parameter_differences(saved_runs):
    w, sid_a, sid_b, sid_c = saved_runs
    w._set_settings_list("compare/metric_order", ["TotalTrades", "NetProfit"])
    w._set_settings_list("compare/metrics", ["TotalTrades", "NetProfit"])
    w.compare_combo_a.setCurrentIndex(w.compare_combo_a.findData(sid_a))
    w.compare_combo_b.setCurrentIndex(w.compare_combo_b.findData(sid_b))
    w.compare_model_combo.setCurrentIndex(w.compare_model_combo.findData("all"))
    w._run_history_compare()
    t = w.compare_results_table
    assert [t.item(r, 0).text() for r in range(t.rowCount())] == ["Total Trades", "Net PnL"]
    assert t.columnCount() == 1 + 3 * 3
    assert t.horizontalHeaderItem(3).text().startswith("B \u2212 A")
    s = w.compare_session_table
    assert [s.horizontalHeaderItem(c).text() for c in range(s.columnCount())] == \
        ["Session", "Total Trades A", "Total Trades B", "Net PnL A", "Net PnL B"]
    p = w.compare_params_table
    rows = {p.item(r, 1).text(): (p.item(r, 2).text(), p.item(r, 3).text()) for r in range(p.rowCount())}
    assert rows["Fixed Risk per Trade ($)"] == ("100", "250")
    assert "1 of 2 differ" in w.compare_params_box.title()

    w.compare_only_diff_check.setChecked(True)          # re-renders the last comparison
    assert w.compare_params_table.rowCount() == 1

    # snapshot vs older run: both sides fall back to the settings saved in history
    w.compare_only_diff_check.setChecked(False)
    w.compare_combo_b.setCurrentIndex(w.compare_combo_b.findData(sid_c))
    w._run_history_compare()
    sections = {w.compare_params_table.item(r, 0).text() for r in range(w.compare_params_table.rowCount())}
    assert sections == {"Saved settings"}
    assert f"#{sid_c}" in w.compare_params_box.title()
