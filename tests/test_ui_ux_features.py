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
    # Worker-loop tests run in-process and clear this child-process variable.
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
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


# Multiple sources are independent runs, including matching symbols from two accounts.
def test_dataset_selection_deduplicates_source_not_symbol_and_roundtrips_preset(dash, tmp_path):
    from PySide6.QtCore import Qt
    w, _, _, _ = dash
    datasets = [dict(account_name=name, data_root=str(tmp_path / name), symbol="XAUUSD", market="spot")
                for name in ("Primary", "Demo")]
    w._set_backtest_datasets(datasets + [datasets[0]])
    assert w.backtest_dataset_table.rowCount() == 2
    w.backtest_dataset_table.item(1, 0).setCheckState(Qt.Unchecked)
    assert len(w._backtest_datasets(True)) == 1
    snapshot = w._collect_preset_snapshot()
    w._set_backtest_datasets([])
    w._apply_preset_snapshot(snapshot)
    assert len(w._backtest_datasets()) == 2
    assert len(w._backtest_datasets(True)) == 1
    w._apply_preset_snapshot({k: v for k, v in snapshot.items() if k != "datasets"})
    assert w._backtest_datasets() == []  # Legacy presets still run a single source.


def test_batch_result_selection_switches_all_source_state_and_restores_session(dash, tmp_path, monkeypatch):
    import dataclasses
    from PySide6.QtCore import Qt
    w, _, _, d = dash
    monkeypatch.setattr(w, "_display_charts", lambda path: None)
    cfg = w._build_backtest_config(w._build_strategy_config())
    results = []
    for index, name in enumerate(("Primary", "Demo")):
        out = tmp_path / name
        out.mkdir()
        tables = _tables()
        tables["overall"] = tables["overall"].with_columns(pl.lit(100.0 + index).alias("net_pnl"))
        for key, filename in d.session_state.RUN_TABLE_FILES.items():
            if key in tables:
                tables[key].write_csv(out / filename)
        source_cfg = dataclasses.replace(cfg, data_root=str(out), symbol="XAUUSD")
        d.session_state.save_run_config(d.session_state.run_config_path(str(out)), source_cfg)
        results.append(dict(label=f"{name} · XAUUSD", account_name=name, symbol="XAUUSD", market="spot",
                            output_dir=str(out), plots_dir=str(out / "plots"), config=source_cfg, tables=tables))
    w._set_batch_results(results, [{"label":"Missing source", "error":"CSV missing"}])
    w._activate_batch_result(1)
    assert w.last_backtest_config.data_root == str(tmp_path / "Demo")
    assert w.last_trade_ledger_path == str(tmp_path / "Demo" / "trade_ledger.csv")
    assert w.last_tables["overall"]["net_pnl"][0] == 101.0
    assert w.batch_comparison_table.rowCount() == 3
    assert w.batch_comparison_table.item(2, 0).data(Qt.UserRole) is None
    # Comparing is not a portfolio sum. Each source has its own net P&L.
    pnl_col = next(c for c in range(w.batch_comparison_table.columnCount())
                   if w.batch_comparison_table.horizontalHeaderItem(c).text() == rv.metric_label("net_pnl"))
    assert [w.batch_comparison_table.item(r, pnl_col).text() for r in (0, 1)] == ["100", "101"]
    state = w._collect_session_state()
    assert "tables" not in state["last_run"]["datasets"][0]
    w._set_batch_results([])
    w._apply_session_state(state)
    assert w.dataset_result_combo.currentIndex() == 1
    assert len(w._batch_results) == 2
    w._activate_batch_result(0)
    assert w.last_backtest_config.data_root == str(tmp_path / "Primary")
    assert w.last_tables["overall"]["net_pnl"][0] == 100.0
    w._open_batch_comparison_row(1, 0)
    assert w.last_backtest_config.data_root == str(tmp_path / "Demo")


def test_batch_missing_timeframe_blocks_entire_run_and_no_checked_rows_warn(dash, tmp_path, monkeypatch):
    w, popups, _, d = dash
    w._set_backtest_datasets([dict(account_name="Demo", data_root=str(tmp_path), symbol="XAUUSD", market="spot")])
    cfg = w._build_backtest_config(w._build_strategy_config())
    monkeypatch.setattr(d.backtest, "expand_market_targets", lambda *a, **k: [("spot", str(tmp_path), "XAUUSD")])
    monkeypatch.setattr(d.backtest, "find_csv_files", lambda *a, **k: [])
    w._start_multi_dataset_run(cfg, {})
    assert popups[-1][1] == "Dataset data missing"
    assert w.run_button.isEnabled()
    from PySide6.QtCore import Qt
    w.backtest_dataset_table.item(0, 0).setCheckState(Qt.Unchecked)
    w._start_multi_dataset_run(cfg, {})
    assert popups[-1][1] == "No datasets selected"


@pytest.mark.parametrize("pattern", ["Hammer", "Hammer with candles", "Hammer with candle 35%", "Doji", "Engulfing", "Marubozu"])
def test_batch_exports_match_individual_runs_for_every_pattern(dash, tmp_path, monkeypatch, pattern):
    import dataclasses
    import hashlib
    import random
    from datetime import timedelta
    import plotting

    w, _, _, d = dash
    assert w.pattern_combo.findText(pattern) >= 0
    w.pattern_combo.setCurrentText(pattern)
    base = w._build_backtest_config(w._build_strategy_config())
    base.timeframes_to_test = ["1hour"]
    base.start_date = base.end_date = None
    base.output_root = str(tmp_path / "output")
    base.max_forward_candles = 50
    jobs = []
    for index in range(2):
        root = tmp_path / f"account{index}"
        folder = root / "XAUUSD" / "1hour" / "2024"
        folder.mkdir(parents=True)
        rnd, px = random.Random(index), 2000.0
        rows = []
        for bar in range(320):
            close = round(px + rnd.gauss(0, 2), 2)
            rows.append(dict(datetime=datetime(2024, 1, 1) + timedelta(hours=bar), open=px,
                             high=max(px, close)+rnd.random(), low=min(px, close)-rnd.random(), close=close, volume=100))
            px = close
        pl.DataFrame(rows).with_columns(pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S")).write_csv(folder / "XAUUSD_1hour_2024.csv")
        cfg = dataclasses.replace(base, data_root=str(root), symbol="XAUUSD", run_name=f"batch_{index}")
        jobs.append(dict(config=cfg, label=f"Account {index} · XAUUSD", params=[], summary=[]))
    monkeypatch.setattr(plotting, "generate_all_plots", lambda cfg: None)
    monkeypatch.setattr(plotting, "generate_yearly_summary", lambda cfg: None)
    worker = d.BacktestWorker(base, jobs=jobs)
    worker.run()
    assert not worker.errors
    assert len(worker.results) == 2
    hashes = []
    for index, result in enumerate(worker.results):
        individual = dataclasses.replace(jobs[index]["config"], run_name=f"individual_{index}")
        d.backtest.run_backtest_and_export(individual)
        batch_dir = tmp_path / "output" / f"batch_{index}"
        single_dir = tmp_path / "output" / f"individual_{index}"
        files = {p.name for p in batch_dir.glob("*.csv")}
        assert files == {p.name for p in single_dir.glob("*.csv")}
        for filename in files:
            assert (batch_dir / filename).read_bytes() == (single_dir / filename).read_bytes(), (pattern, index, filename)
        assert result["tables"]["ledger"].height > 0
        hashes.append(hashlib.sha256((tmp_path / "output" / f"batch_{index}" / "trade_ledger.csv").read_bytes()).hexdigest())
    print(f"{pattern}: individual == batch ledger SHA256 {hashes}")


def test_batch_worker_continues_after_failure_and_reports_it(dash, tmp_path, monkeypatch):
    import dataclasses
    import plotting
    w, _, _, d = dash
    cfg = w._build_backtest_config(w._build_strategy_config())
    cfg.output_root = str(tmp_path)
    calls = []
    def run(config, extra):
        calls.append(config.run_name)
        if config.run_name == "bad":
            raise ValueError("Missing CSV")
        (tmp_path / config.run_name).mkdir()
        return _tables()
    monkeypatch.setattr(d.backtest, "run_backtest_and_export", run)
    monkeypatch.setattr(plotting, "generate_all_plots", lambda c: None)
    monkeypatch.setattr(plotting, "generate_yearly_summary", lambda c: None)
    worker = d.BacktestWorker(cfg, jobs=[dict(config=dataclasses.replace(cfg, run_name=name), label=name)
                                      for name in ("bad", "good")])
    worker.run()
    assert calls == ["bad", "good"]
    assert worker.errors == [{"label":"bad", "error":"Missing CSV"}]
    assert [r["label"] for r in worker.results] == ["good"]


def test_batch_run_builds_isolated_jobs_and_saves_each_to_history(dash, tmp_path, monkeypatch):
    import json
    import plotting
    w, popups, _, d = dash
    datasets = [dict(account_name=name, account_id="", data_root=str(tmp_path / name), symbol="XAUUSD", market="spot")
                for name in ("Primary", "Demo")]
    for dataset in datasets:
        (tmp_path / dataset["account_name"] / "XAUUSD").mkdir(parents=True)
    w._set_backtest_datasets(datasets)
    cfg = w._build_backtest_config(w._build_strategy_config())
    monkeypatch.setattr(d.backtest, "expand_market_targets", lambda root, sym, *a, **k: [("spot", root, sym)])
    sample_csv = tmp_path / "sample.csv"
    sample_csv.write_text("datetime,open,high,low,close\n2026-01-01 00:00:00,100,104,98,102\n")
    monkeypatch.setattr(d.backtest, "find_csv_files", lambda *a, **k: [str(sample_csv)])
    monkeypatch.setattr(plotting, "generate_all_plots", lambda c: None)
    monkeypatch.setattr(plotting, "generate_yearly_summary", lambda c: None)
    monkeypatch.setattr(w, "_display_charts", lambda path: None)
    # Run synchronously here; production uses the existing worker thread.
    class ImmediateThread:
        def __init__(self, target, daemon):
            self.target = target
        def start(self):
            self.target()
    monkeypatch.setattr(d.threading, "Thread", ImmediateThread)
    def run(config, extra):
        out = tmp_path / "output" / config.run_name
        out.mkdir(parents=True)
        tables = _tables()
        for key, filename in d.session_state.RUN_TABLE_FILES.items():
            if key in tables:
                tables[key].write_csv(out / filename)
        return tables
    monkeypatch.setattr(d.backtest, "run_backtest_and_export", run)
    w._start_multi_dataset_run(cfg, {})
    assert not popups
    assert w.run_button.isEnabled()
    assert len(w._batch_results) == 2
    assert len(w._history_rows_all) == 2
    jobs = w._worker.jobs
    assert jobs[0]["config"].strategy_config is not jobs[1]["config"].strategy_config
    assert jobs[0]["config"].data_root != jobs[1]["config"].data_root
    assert jobs[0]["config"].run_name != jobs[1]["config"].run_name
    for job in jobs:
        snap = json.loads(job["preset_json"])
        assert snap["datasets"] == []
        assert snap["fields"]["data_root"] == job["config"].data_root
        w._apply_history_snapshot(snap)
        restored = w._build_backtest_config(w._build_strategy_config())
        assert restored.data_root == job["config"].data_root
        assert restored.symbol == "XAUUSD"
    assert all("tables" not in result for result in w._batch_results)


def test_dataset_comparison_model_all_metrics_and_export(dash, tmp_path, monkeypatch):
    import csv
    w, _, _, d = dash
    df = _metric_df(["ALL"]).with_columns(
        pl.when(pl.col("exit_model") == "worst_case").then(10.0).otherwise(20.0).alias("net_pnl"))
    w._set_batch_results([dict(label="Primary · XAUUSD", account_name="Primary", symbol="XAUUSD", market="spot",
                              tables={"overall":df}, output_dir=str(tmp_path), plots_dir="")])
    col = next(c for c in range(w.batch_comparison_table.columnCount())
               if w.batch_comparison_table.horizontalHeaderItem(c).text() == rv.metric_label("net_pnl"))
    assert w.batch_comparison_table.item(0, col).text() == "10"
    w.batch_exit_model_combo.setCurrentIndex(w.batch_exit_model_combo.findData("best_case"))
    assert w.batch_comparison_table.item(0, col).text() == "20"
    w.batch_all_metrics.setChecked(True)
    assert w.batch_comparison_table.columnCount() == 4+len(rv.METRIC_KEYS)
    path = tmp_path / "comparison.csv"
    monkeypatch.setattr(d.QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), "CSV"))
    w._export_batch_comparison()
    with path.open(encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["Account / source"] == "Primary"
    assert rows[0][rv.metric_label("net_pnl")] == "20"


def test_fetch_dialog_warns_on_failed_empty_or_unconfirmed_history(dash, monkeypatch):
    from types import SimpleNamespace
    w, popups, app, d = dash
    dialog = d.FetchDataDialog(w)
    result = dict(total_saved=10, market_type="spot", write_root="", source={},
                  results=[("XAUUSD","1min",dict(failed_chunks=["2026-01"],preserved_chunks=["2026-01"],
                            verify=dict(ok=True, candles=10, gaps_unexpected=1, first="2026-01-01",last="2026-01-02")))])
    dialog._on_fetch_ok(result)
    assert popups[-1][0] == "warning"
    assert "NOT refreshed" in popups[-1][2]
    assert "coverage" in popups[-1][2]
    result.update(total_saved=0, up_to_date_count=0, results=[], cancelled=True)
    dialog._on_fetch_ok(result)
    assert popups[-1][1] == "Fetch cancelled"
    # Closing a dialog must not destroy a QThread still using MT5.
    calls=[]
    dialog._worker = SimpleNamespace(isRunning=lambda:True,request_stop=lambda:calls.append("stop"),wait=lambda ms:None)
    event = QCloseEvent()
    dialog.closeEvent(event)
    assert calls == ["stop"] and not event.isAccepted()
    dialog._worker = None
    dialog.deleteLater()
    app.processEvents()


def test_engulfing_new_c1_rules_preset_and_api_roundtrip(dash):
    from API.runtime import build_engulfing_strategy
    w, _, app, _ = dash
    w.pattern_combo.setCurrentText('Engulfing')
    app.processEvents()
    values={'buy_min_c1_body':'.12','buy_max_c1_body':'.5','buy_min_c1_body_pct':'10',
            'buy_max_c1_body_pct':'60','buy_max_body_ratio':'1.3',
            'sell_min_c1_body':'.25','sell_max_c1_body':'1.5','sell_max_body_ratio':'1.5'}
    for name,value in values.items():
        w.field_widgets['engulfing_'+name].setText(value)
    w.field_widgets['engulfing_buy_context_reference'].setCurrentText('C1 low')
    w.field_widgets['engulfing_sell_context_reference'].setCurrentText('C1 high')
    w.field_widgets['engulfing_sell_require_close_beyond_c1_open'].setChecked(False)
    snapshot=w._collect_preset_snapshot()
    cfg=w._build_engulfing_strategy_config()
    parsed=build_engulfing_strategy(snapshot)
    for name,value in values.items():
        assert getattr(cfg,name)==getattr(parsed,name)==float(value)
        assert 'engulfing_'+name in snapshot['fields']
    assert parsed.buy_context_reference=='C1 low'
    assert parsed.sell_context_reference=='C1 high'
    assert parsed.buy_require_close_beyond_c1_open
    assert not parsed.sell_require_close_beyond_c1_open
    assert not w._invalid_parameter_fields()
    w._redraw_engulfing_preview()
    assert w.candle_widget.engulfing_pair[2] <= 1.3
    w.field_widgets['engulfing_buy_max_body_ratio'].setText('1')
    assert any('must exceed 1' in p['problem'] for p in w._invalid_parameter_fields())


def test_live_row_start_targets_clicked_slot_not_selected_row(dash, monkeypatch):
    from live.accounts import LiveSlot
    from PySide6.QtWidgets import QPushButton
    from unittest.mock import Mock
    w, _, _, _ = dash
    aid=w._primary_live_account_id
    first=w._live_desk.slots_for_account(aid)[0]
    second=LiveSlot.new(aid,'Another strategy',1101)
    w._live_desk.slots.append(second)
    w._refresh_live_desk_tables()
    w._select_live_slot_row(aid,first.id)
    start_account=Mock()
    monkeypatch.setattr(w,'_on_live_start_account',start_account)
    table=w.live_desk_table
    buttons=[b for b in table.findChildren(QPushButton) if b.property('slotAction')=='start' and b.property('slotId')==second.id]
    assert len(buttons)==1 and buttons[0].isEnabled()
    buttons[0].click()
    start_account.assert_called_once_with(aid)
    assert w._selected_live_slot_id(aid)==second.id
    assert w.live_start_btn.text()=='Start selected'
    assert w.live_stop_btn.text()=='Stop all'


def test_live_individual_stop_isolated_and_global_stop_still_available(dash, monkeypatch):
    from live.accounts import LiveSlot,LiveAccount
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QPushButton
    from unittest.mock import Mock
    w, _, _, _ = dash
    aid=w._primary_live_account_id
    first=w._live_desk.slots_for_account(aid)[0]
    second=LiveSlot.new(aid,'Second strategy',1101)
    other=LiveAccount.new('Other',1200)
    third=LiveSlot.new(other.id,'Other account strategy',1200)
    w._live_desk.accounts.append(other)
    w._live_desk.slots.extend([second,third])
    handle=Mock();handle.is_alive.return_value=True
    other_handle=Mock();other_handle.is_alive.return_value=True
    w._account_handles={aid:handle,other.id:other_handle}
    w._live_workers={s.id:dict(remote=True,account_id=s.account_id) for s in (first,second,third)}
    w._refresh_live_desk_tables()
    w._select_live_slot_row(aid,first.id)
    stop=next(b for b in w.live_desk_table.findChildren(QPushButton)
              if b.property('slotAction')=='stop' and b.property('slotId')==second.id)
    stop.click()
    handle.send.assert_called_once_with('stop_slot',slot_id=second.id)
    other_handle.send.assert_not_called()
    assert w._live_stopping_slots=={second.id}
    assert set(w._live_workers)=={first.id,second.id,third.id}
    row=next(r for r in range(w.live_desk_table.rowCount()) if w.live_desk_table.item(r,0).data(Qt.UserRole)==second.id)
    controls=w.live_desk_table.cellWidget(row,9).findChildren(QPushButton)
    assert all(not b.isEnabled() for b in controls)
    assert any(b.text()=='Stopping…' for b in controls)
    w._stop_live_slot(second.id)  # repeat click must not send another command
    assert handle.send.call_count==1
    handle.send.reset_mock()
    w.live_stop_btn.click()
    handle.send.assert_called_once_with('stop_all_slots')
    other_handle.send.assert_not_called()
    assert third.id not in w._live_stopping_slots
    w._live_workers.clear();w._live_stopping_slots.clear();w._account_handles.clear()


def test_live_local_stop_waits_for_finish_without_stopping_sibling(dash):
    from live.accounts import LiveSlot
    from unittest.mock import Mock
    w, _, _, _ = dash
    aid=w._primary_live_account_id
    first=w._live_desk.slots_for_account(aid)[0]
    second=LiveSlot.new(aid,'Second',1101);w._live_desk.slots.append(second)
    engines=[Mock(),Mock()];threads=[Mock(),Mock()]
    for th in threads: th.isRunning.return_value=True
    w._live_workers={s.id:dict(account_id=aid,engine=eng,thread=th)
                     for s,eng,th in zip((first,second),engines,threads)}
    w._stop_live_slot(first.id)
    engines[0].request_stop.assert_called_once()
    engines[1].request_stop.assert_not_called()
    threads[0].wait.assert_not_called()
    threads[1].request_stop.assert_not_called()
    assert w._live_stopping_slots=={first.id} and len(w._live_workers)==2
    w._on_live_slot_finished(first.id)
    assert first.last_run_state=='stopped'
    assert not w._live_stopping_slots and set(w._live_workers)=={second.id}
    w._live_workers.clear()


def test_live_failed_individual_stop_keeps_row_running(dash):
    from unittest.mock import Mock
    w, _, _, _ = dash
    slot=w._live_desk.slots[0]
    handle=Mock();handle.is_alive.return_value=True;handle.send.side_effect=RuntimeError('queue closed')
    w._account_handles={slot.account_id:handle}
    w._live_workers={slot.id:dict(remote=True,account_id=slot.account_id)}
    w._stop_live_slot(slot.id)
    assert slot.id in w._live_workers and slot.id not in w._live_stopping_slots
    w._live_workers.clear();w._account_handles.clear()


def _email_inspector(dash,monkeypatch):
    import backtest
    w,_,app,dashboard=dash
    def draw(self,fig,trade,cfg): self._ax=fig.add_subplot(111)
    monkeypatch.setattr(dashboard.TradeInspectDialog,'_draw_chart',draw)
    monkeypatch.setattr(dashboard.TradeInspectDialog,'_install_draw_events',lambda self:None)
    monkeypatch.setattr(dashboard.TradeInspectDialog,'_disconnect_draw_events',lambda self:None)
    monkeypatch.setattr(dashboard.TradeInspectDialog,'_refresh_details',lambda self,trade:setattr(self,'_details_text','Exact report '+trade['outcome']))
    first=dict(direction='BUY',timeframe='3m',outcome='WIN',entry_price=100,stop_loss=99,target=102,pnl_usd=20)
    second=dict(first,outcome='LOSS',pnl_usd=-10)
    return dashboard.TradeInspectDialog(w,first,backtest.BacktestConfig(),trades=[first,second])


def _wait_for_email(app):
    import time
    deadline=time.monotonic()+3
    while getattr(app,'_trade_email_workers',set()) and time.monotonic()<deadline:
        app.processEvents();time.sleep(.005)
    assert not getattr(app,'_trade_email_workers',set())


def test_one_click_email_captures_trade_without_form_and_prevents_duplicates(dash,monkeypatch):
    import time,threading
    from PySide6.QtCore import QTimer
    from notification import email as mail
    w,_,app,dashboard=dash
    cfg=mail.SMTPSettings(host='smtp.example.com',sender='sender@example.com')
    mail.save_settings(w._settings,cfg)
    entered=threading.Event();release=threading.Event();sent=[]
    def send(config,details,**kwargs):
        sent.append((config,details,kwargs));entered.set();release.wait(3)
        return True,'Report accepted by the SMTP server.'
    monkeypatch.setattr(mail,'send_trade_report',send)
    dialog=_email_inspector(dash,monkeypatch)
    monkeypatch.setattr(dashboard,'TradeEmailSettingsDialog',lambda *a:pytest.fail('Report must not open a setup form'))
    assert dialog._email_report_button.width()<=28
    tick=[];QTimer.singleShot(0,lambda:tick.append(True))
    try:
        dialog._email_report_button.click()
        deadline=time.monotonic()+2
        while not entered.is_set() and time.monotonic()<deadline:
            app.processEvents();time.sleep(.005)
        app.processEvents()
        assert entered.is_set() and tick
        assert not dialog._email_report_button.isEnabled()
        dialog._email_trade_report()
        assert len(sent)==1
        dialog._navigate(1)  # in-flight report must keep the originally clicked trade
    finally:
        release.set();_wait_for_email(app)
    assert dialog._email_report_status.text()=='Sent'
    assert sent[0][1]=='Exact report WIN'
    assert sent[0][0].recipient=='tanishkkumar466@gmail.com'
    assert 'XAUUSD' in sent[0][2]['summary']
    dialog._email_report_button.click();_wait_for_email(app)
    assert sent[1][1]=='Exact report LOSS'
    dialog._navigate(-1);dialog._email_report_button.click()
    assert len(sent)==2 and dialog._email_report_status.text()=='Already sent'
    dialog.deleteLater();app.processEvents()


def test_one_click_email_survives_inspector_close(dash,monkeypatch):
    import threading
    from notification import email as mail
    w,_,app,_=dash
    mail.save_settings(w._settings,mail.SMTPSettings(host='smtp.example.com',sender='sender@example.com'))
    release=threading.Event()
    monkeypatch.setattr(mail,'send_trade_report',lambda *a,**kw:(release.wait(2) or True,'accepted'))
    dialog=_email_inspector(dash,monkeypatch)
    dialog._email_report_button.click()
    worker=dialog._email_report_worker
    dialog.deleteLater();app.sendPostedEvents(None,0);app.processEvents()
    assert worker.parent() is app
    release.set();_wait_for_email(app)


def test_email_admin_settings_saved_once_and_missing_setup_never_opens_form(dash,monkeypatch):
    from unittest.mock import Mock
    from notification import email as mail
    w,_,app,dashboard=dash
    send=Mock(return_value=(False,'SMTP connection failed'))
    monkeypatch.setattr(mail,'send_trade_report',send)
    dialog=_email_inspector(dash,monkeypatch)
    dialog._email_report_button.click()
    assert dialog._email_report_status.text()=='Setup needed'
    send.assert_not_called()
    settings=dashboard.TradeEmailSettingsDialog(w)
    for name,value in {'host':'smtp.example.com','sender':'sender@example.com','username':''}.items():
        settings._smtp_fields[name].setText(value)
    settings._save_settings()
    send.assert_not_called()
    assert mail.load_settings(w._settings).host=='smtp.example.com'
    dialog._email_report_button.click();_wait_for_email(app)
    assert dialog._email_report_status.text()=='Failed'
    assert not dialog._email_report_sent
    settings.deleteLater();dialog.deleteLater();app.processEvents()


def test_zero_trade_worker_completes_instead_of_csv_failure(dash,tmp_path,monkeypatch):
    import backtest
    w,_,_,dashboard=dash
    folder=tmp_path/'legacy-empty';folder.mkdir()
    (folder/'trade_ledger.csv').write_text('exit_model,outcome,entry_time,pnl_usd\n')
    for name in ['overall','by_year','by_month','by_timeframe','by_direction','by_session']:
        (folder/f'summary_{name}.csv').write_text('\n')
    tables={'ledger':pl.DataFrame(),'overall':pl.DataFrame()}
    monkeypatch.setattr(backtest,'run_backtest_and_export',lambda *a,**kw:tables)
    cfg=backtest.BacktestConfig(output_root=str(tmp_path),run_name='legacy-empty')
    worker=dashboard.BacktestWorker(cfg)
    completed=[];failed=[]
    worker.finished.connect(lambda *args:completed.append(args))
    worker.failed.connect(lambda *args:failed.append(args))
    worker.run()
    assert len(completed)==1 and not failed
    w._fill_overall_vertical(tables['overall'])
    assert 'No trades matched' in w.overall_table.item(0,0).text()


def _all_indicator_inspector(dash,monkeypatch):
    import math
    from datetime import datetime,timedelta
    import backtest
    from indicators.config import IndicatorStackConfig
    w,_,_,dashboard=dash
    rows=[]
    for i in range(160):
        o=100+8*math.sin((i-1)/4)
        c=100+8*math.sin(i/4)
        rows.append(dict(datetime=datetime(2026,1,2)+timedelta(minutes=3*i),open=o,high=max(o,c)+1,
                         low=min(o,c)-1,close=c,volume=100+i))
    df=pl.DataFrame(rows)
    monkeypatch.setattr(backtest,'load_candles_with_warmup',lambda *a,**kw:(df,0))
    stack=IndicatorStackConfig()
    for name in ('supertrend','vwap','rolling_vwap','rsi','macd','adx','stochastic','ema'):
        getattr(stack,name).enabled=True
    cfg=backtest.BacktestConfig(indicator_stack=stack)
    first=dict(direction='BUY',timeframe='3m',outcome='WIN',entry_price=102.,stop_loss=98.,target=110.,pnl_usd=800.,
               entry_time=rows[80]['datetime'],signal_time=rows[79]['datetime'],exit_time=rows[85]['datetime'],bars_held=6)
    second=dict(first,entry_time=rows[81]['datetime'],signal_time=rows[80]['datetime'])
    return dashboard.TradeInspectDialog(w,first,cfg,trades=[first,second]),cfg


def test_inspector_indicator_style_updates_without_recalculation_or_losing_zoom(dash,monkeypatch):
    import pickle,json
    import numpy as np
    from PySide6.QtGui import QColor
    _,_,app,dashboard=dash
    dialog,cfg=_all_indicator_inspector(dash,monkeypatch)
    before=pickle.dumps(cfg)
    assert {'supertrend_up','supertrend_down','vwap','rolling_vwap','rsi','macd','macd_signal',
            'adx','adx_plus_di','adx_minus_di'} <= set(dialog._indicator_artists)
    dialog._indicator_style_combo.setCurrentIndex(dialog._indicator_style_combo.findData('vwap'))
    line=dialog._indicator_artists['vwap']['artists'][0]
    x,y=line.get_data();x=np.array(x).copy();y=np.array(y).copy()
    dialog._ax.set_xlim(5,20);dialog._ax.set_ylim(90,115)
    drawing=dialog._ax.axhline(105,color='black')
    dialog._indicator_width.setValue(4.5)
    monkeypatch.setattr(dashboard.QColorDialog,'getColor',lambda *a,**kw:QColor('#ff00aa'))
    dialog._pick_indicator_color()
    dialog._indicator_line_style.setCurrentIndex(dialog._indicator_line_style.findData(':'))
    dialog._indicator_visible.setChecked(False)
    assert line.get_linewidth()==4.5 and line.get_color()=='#ff00aa' and line.get_linestyle()==':'
    assert not line.get_visible()
    assert dialog._ax.get_xlim()==(5,20) and dialog._ax.get_ylim()==(90,115)
    assert drawing in dialog._ax.lines and drawing.get_visible()
    np.testing.assert_array_equal(line.get_xdata(),x);np.testing.assert_array_equal(line.get_ydata(),y)
    assert pickle.dumps(cfg)==before
    saved=json.loads(dialog._appearance_settings.value('inspection/indicator_styles'))
    assert saved['vwap']['width']==4.5 and not saved['vwap']['visible']
    dialog._navigate(1)
    new=dialog._indicator_artists['vwap']['artists'][0]
    assert new is not line and new.get_linewidth()==4.5 and not new.get_visible()
    dialog._indicator_style_combo.setCurrentIndex(dialog._indicator_style_combo.findData('vwap'))
    dialog._reset_indicator_style()
    assert new.get_linewidth()==2 and new.get_visible() and new.get_color().lower()=='#1a73e8'
    assert 'vwap' not in json.loads(dialog._appearance_settings.value('inspection/indicator_styles'))
    dialog.deleteLater();app.processEvents()


def test_inspector_supertrend_styles_all_segments_and_double_click_opens_controls(dash,monkeypatch):
    from types import SimpleNamespace
    _,_,app,_=dash
    dialog,_=_all_indicator_inspector(dash,monkeypatch)
    key='supertrend_up'
    dialog._indicator_style_toggle.setChecked(False)
    artists=dialog._indicator_artists[key]['artists']
    assert len(artists)>1
    dialog._on_indicator_pick(SimpleNamespace(mouseevent=SimpleNamespace(dblclick=True),artist=artists[0]))
    assert dialog._indicator_style_toggle.isChecked() and dialog._indicator_style_combo.currentData()==key
    dialog._indicator_width.setValue(6)
    assert all(a.get_linewidth()==6 for a in artists)
    assert all(a.get_linewidth()==2.2 for a in dialog._indicator_artists['supertrend_down']['artists'])
    dialog.deleteLater();app.processEvents()


def test_inspector_appearance_restores_and_invalid_saved_styles_do_not_break_chart(dash,monkeypatch):
    import json
    w,_,app,_=dash
    w._settings.setValue('inspection/indicator_styles',json.dumps({'rsi':{'width':3,'color':'#123456','style':'-.','visible':True},
        'vwap':{'width':'not-a-number','color':'bad-colour','style':'invalid','visible':'false'}}))
    dialog,_=_all_indicator_inspector(dash,monkeypatch)
    rsi=dialog._indicator_artists['rsi']['artists'][0]
    vwap=dialog._indicator_artists['vwap']['artists'][0]
    assert rsi.get_linewidth()==3 and rsi.get_color()=='#123456' and rsi.get_linestyle()=='-.'
    assert vwap.get_linewidth()==2 and vwap.get_visible()
    dialog.deleteLater();app.processEvents()


def test_stochastic_dashboard_preset_and_inspection(dash, monkeypatch):
    from API.runtime import build_indicator_stack
    from indicators.stochastic import RULE_CROSS
    w, _, app, _ = dash
    w._add_indicator("stochastic")
    app.processEvents()
    assert not w.field_widgets["indicators_stochastic_apply_filter"].isChecked()
    w.field_widgets["indicators_stochastic_k_period"].setText("9")
    w.field_widgets["indicators_stochastic_smooth_k"].setText("2")
    w.field_widgets["indicators_stochastic_d_period"].setText("4")
    w.field_widgets["indicators_stochastic_rule"].setCurrentText(RULE_CROSS)
    w.field_widgets["indicators_stochastic_apply_filter"].setChecked(True)
    expected = w._build_indicator_stack().stochastic
    snap = w._collect_preset_snapshot()
    assert build_indicator_stack(snap).stochastic == expected
    assert snap["indicators"]["stochastic"]["k_period"] == "9"
    w._remove_indicator("stochastic")
    w._apply_preset_snapshot(snap)
    assert w._build_indicator_stack().stochastic == expected
    assert any("Stochastic(9,2,4) filter ON" in line for line in w._live_indicator_preflight_lines(w._build_indicator_stack()))
    dialog, cfg = _all_indicator_inspector(dash, monkeypatch)
    assert {"stochastic_k", "stochastic_d"} <= set(dialog._indicator_artists)
    assert "Stochastic %K" in dialog._chart_indicator_values
    dialog._indicator_style_combo.setCurrentIndex(dialog._indicator_style_combo.findData("stochastic_k"))
    dialog._indicator_width.setValue(4)
    assert dialog._indicator_artists["stochastic_k"]["artists"][0].get_linewidth() == 4
    assert "Stochastic" in dialog._summary_html({"direction": "BUY"}, cfg, cfg.indicator_stack).title()
    dialog.deleteLater()
    app.processEvents()


def test_ema_controls_and_preset_roundtrip_for_both_modes(dash):
    from indicators import EMA as e
    from API.runtime import build_indicator_stack
    w, _, app, _ = dash
    w._add_indicator("ema")
    field = w.field_widgets
    mode, rule = field["indicators_ema_mode"], field["indicators_ema_rule"]
    assert not field["indicators_ema_apply_filter"].isChecked()
    assert not field["indicators_ema_slow_period"].isEnabled()
    assert not field["indicators_ema_cross_within_bars"].isEnabled()
    assert [rule.itemText(i) for i in range(rule.count())] == e.SINGLE_RULES
    for selected_mode, selected_rule in ((e.MODE_DOUBLE,e.RULE_PAIR_CROSS),(e.MODE_SINGLE,e.RULE_PRICE_SLOPE)):
        mode.setCurrentText(selected_mode)
        rule.setCurrentText(selected_rule)
        field["indicators_ema_fast_period"].setText("9")
        field["indicators_ema_slow_period"].setText("21")
        field["indicators_ema_source"].setCurrentText("OHLC4")
        field["indicators_ema_cross_within_bars"].setText("3")
        field["indicators_ema_slope_bars"].setText("2")
        field["indicators_ema_apply_filter"].setChecked(True)
        expected=w._build_indicator_stack().ema
        assert expected.mode==selected_mode and expected.rule==selected_rule
        assert field["indicators_ema_slow_period"].isEnabled() == (selected_mode==e.MODE_DOUBLE)
        assert field["indicators_ema_cross_within_bars"].isEnabled() == (selected_rule==e.RULE_PAIR_CROSS)
        assert field["indicators_ema_slope_bars"].isEnabled() == (selected_rule==e.RULE_PRICE_SLOPE)
        snap=w._collect_preset_snapshot()
        assert build_indicator_stack(snap).ema==expected
        assert snap["indicators"]["ema"]["source"]=="OHLC4"
        # External JSON key order must not change the selected mode/condition.
        snap["fields"]=dict(reversed(list(snap["fields"].items())))
        mode.setCurrentText(e.MODE_SINGLE)
        rule.setCurrentText(e.RULE_PRICE)
        w._apply_preset_snapshot(snap)
        assert w._build_indicator_stack().ema==expected
        assert any("EMA (" in line and "filter ON" in line for line in w._live_indicator_preflight_lines(w._build_indicator_stack()))
    field["indicators_ema_fast_period"].setText("501")
    assert any("between 1 and 500" in row["problem"] for row in w._invalid_parameter_fields())
    field["indicators_ema_fast_period"].setText("9")
    mode.setCurrentText(e.MODE_DOUBLE)
    field["indicators_ema_slow_period"].setText("5")
    assert any("fast EMA period must be smaller" in row["problem"] for row in w._invalid_parameter_fields())
    assert any("fast EMA period must be smaller" in row["problem"] for row in w._invalid_parameter_fields(for_live=True))
    w._remove_indicator("ema")
    assert not any("fast EMA period must be smaller" in row["problem"] for row in w._invalid_parameter_fields())
    app.processEvents()


def test_ema_inspection_lines_styles_values_and_filter_explanations(dash,monkeypatch):
    from indicators import EMA as e
    _, _, app, _ = dash
    dialog,cfg=_all_indicator_inspector(dash,monkeypatch)
    # Start in single-EMA mode: one editable price overlay, no extra oscillator pane.
    assert 'ema_fast' in dialog._indicator_artists and 'ema_slow' not in dialog._indicator_artists
    assert 'EMA fast' in dialog._chart_indicator_values
    line=dialog._indicator_artists['ema_fast']['artists'][0]
    dialog._indicator_style_combo.setCurrentIndex(dialog._indicator_style_combo.findData('ema_fast'))
    dialog._indicator_width.setValue(3.5)
    assert line.get_linewidth()==3.5
    cfg.indicator_stack.ema.mode=e.MODE_DOUBLE
    cfg.indicator_stack.ema.rule=e.RULE_PAIR
    cfg.indicator_stack.ema.apply_trade_filter=True
    dialog._navigate(1)
    assert {'ema_fast','ema_slow'} <= set(dialog._indicator_artists)
    assert dialog._indicator_artists['ema_fast']['artists'][0].get_linewidth()==3.5
    assert 'EMA slow' in dialog._chart_indicator_values
    html=dialog._build_indicator_panel_html({'direction':'BUY'},cfg.indicator_stack,
        close_sig=100,close_ent=101,signal_ts=None,entry_ts=None,
        ema_sig=(98,95),ema_ent=(98,99),ema_checks={'Signal':(True,''),'Entry':(False,'EMA condition fails')})
    assert 'EMA' in html and '98' in html and '95' in html and 'PASS' in html and 'FAIL' in html
    assert 'EMA condition fails' in html
    assert 'EMA' in dialog._summary_html({'direction':'BUY'},cfg,cfg.indicator_stack)
    dialog.deleteLater();app.processEvents()


def test_local_tradingview_source_picker_refreshes_new_symbols_and_sets_source_clock(dash,tmp_path,monkeypatch):
    w, _, app, dashboard = dash
    root=tmp_path/'csv-data'
    nifty=root/'NIFTY';nifty.mkdir(parents=True)
    empty=root/'BANKNIFTY';empty.mkdir()
    content='time,open,high,low,close\n2026-11-27T09:15:00+05:30,100,104,98,102\n2026-11-27T09:20:00+05:30,102,106,100,104\n'
    (nifty/'NSE_DLY_NIFTY, 5 (1).csv').write_text(content)
    monkeypatch.setattr(dashboard,'DEFAULT_DATA_DIR',str(root))
    w._refresh_data_account_combo()
    index=w.data_account_combo.findData('__local_csv__')
    assert index>=0
    w.data_account_combo.setCurrentIndex(index)
    app.processEvents()
    assert w.field_widgets['data_root'].text()==str(root)
    values=[w.data_symbol_combo.itemData(i) for i in range(w.data_symbol_combo.count())]
    assert ('NIFTY','spot') in values and ('BANKNIFTY','spot') not in values
    w.data_symbol_combo.setCurrentIndex(w.data_symbol_combo.findData(('NIFTY','spot')))
    w._on_data_symbol_chosen(w.data_symbol_combo.currentIndex())
    for tf,checkbox in w.timeframe_enabled_widgets.items():checkbox.setChecked(tf=='5min')
    cfg=w._build_backtest_config(w._build_strategy_config())
    assert cfg.symbol=='NIFTY' and cfg.data_root==str(root) and cfg.broker_utc_offset_hours==5.5
    assert 'Local CSVs' in w.data_account_path_label.text()
    (empty/'NSE_BANKNIFTY, 5.csv').write_text(content)
    w.data_inventory_refresh_button.click();app.processEvents()
    assert ('BANKNIFTY','spot') in [w.data_symbol_combo.itemData(i) for i in range(w.data_symbol_combo.count())]
    assert w._selected_data_account() is None


# Automatic market-data updates: real Qt UI/controller, no real broker calls.
def _auto_setup(dash, tmp_path, monkeypatch):
    from types import SimpleNamespace
    w, popups, app, d = dash
    monkeypatch.setattr(d, 'DEFAULT_DATA_DIR', str(tmp_path / 'data'))
    scheduler = d.AutoFetchScheduler(w)
    scheduler._timer.stop()
    w._auto_fetch_scheduler._timer.stop()
    w._auto_fetch_scheduler = scheduler
    acc = w._live_desk.accounts[0]
    acc.login, acc.server = '101', 'Demo'
    monkeypatch.setattr(w, '_broker_credentials_for_account', lambda a:
                        SimpleNamespace(login=101, server='Demo', password='test-secret', terminal_path=''))
    sent = []
    handle = SimpleNamespace(connected=True, is_alive=lambda: True,
                             poll_events=lambda **kwargs: [], running_slots=set(), account_name=acc.name,
                             send=lambda cmd, **payload: sent.append((cmd, payload)))
    w._account_handles[acc.id] = handle
    row = d.data_fetcher.AutoFetchSchedule(acc.id, ['XAUUSD'], ['5min'], at_time='18:00')
    scheduler.save_row(row, reset_next=True, now=datetime(2026, 11, 28, 17))
    return w, app, d, scheduler, acc, row, sent


def test_auto_fetch_window_editor_and_saved_account_schedules(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    dialog = d.FetchDataDialog(w)
    assert [dialog.fetch_pages.tabText(i) for i in range(2)] == ['Fetch now', 'Auto-update']
    assert dialog.auto_table.rowCount() == 1
    editor = d.AutoFetchScheduleDialog(w, row)
    editor.frequency.setCurrentText('Weekly')
    editor.weekday.setCurrentIndex(4)
    editor.symbols.setText('XAUUSD, XAGUSD')
    editor._save()
    assert editor.result_row.symbols == ['XAUUSD', 'XAGUSD']
    assert editor.result_row.frequency == 'Weekly' and editor.result_row.weekday == 4
    scheduler.save_row(editor.result_row, reset_next=True, now=datetime(2026,11,29,19))
    assert scheduler.reload()[0].next_run == '2026-12-04T18:00:00'
    saved = str(w._settings.value(scheduler.SETTINGS_KEY))
    assert 'test-secret' not in saved and 'password' not in saved
    # Recreating the view/controller preserves both config and next occurrence.
    restored = d.AutoFetchScheduler(w)
    restored._timer.stop()
    assert restored.reload()[0].to_dict() == scheduler.reload()[0].to_dict()
    dialog.deleteLater()
    editor.deleteLater()


def test_auto_fetch_catchup_account_routing_and_stale_result_isolation(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    now = datetime(2026,11,29,19)
    scheduler.tick(now)
    assert scheduler.busy and len(sent) == 1
    cmd, job = sent[0]
    assert cmd == 'fetch_job' and job['expected_login'] == 101
    assert job['update_existing'] and job['flat_under_root']
    assert job['output_root'] == str(tmp_path / 'data' / acc.data_slug())
    assert 'password' not in job and 'login' not in job
    scheduler.tick(now)
    assert len(sent) == 1
    request = scheduler.active['request_id']
    assert scheduler.on_worker_event('other-account', dict(kind='fetch_done', request_id=request, result={}))
    assert scheduler.busy
    assert not scheduler.on_worker_event(acc.id, dict(kind='fetch_done',result={}))
    result = dict(results=[('XAUUSD','5min',{})], total_saved=0, up_to_date_count=1)
    scheduler.on_worker_event(acc.id, dict(kind='fetch_done',request_id=request,result=result))
    assert not scheduler.busy
    assert scheduler.reload()[0].state == 'complete'
    assert datetime.fromisoformat(scheduler.reload()[0].next_run) > datetime.now()


def test_auto_fetch_stop_retains_lock_until_completion_and_redacts_errors(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    assert scheduler.start(row.id, force=True)
    scheduler.cancel()
    assert sent[-1][0] == 'fetch_stop' and scheduler.busy
    request = scheduler.active['request_id']
    scheduler.on_worker_event(acc.id,dict(kind='fetch_failed',request_id=request,message='test-secret failed'))
    assert not scheduler.busy and scheduler.reload()[0].state == 'cancelled'
    assert 'test-secret' not in str(scheduler.logs) + str(w._settings.value(scheduler.SETTINGS_KEY))


def test_auto_fetch_partial_symbols_retry_instead_of_success(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    row.symbols.append('XAGUSD')
    scheduler.save_row(row)
    scheduler.start(row.id, force=True)
    request = scheduler.active['request_id']
    scheduler.on_worker_event(acc.id,dict(kind='fetch_done',request_id=request,
        result=dict(results=[('XAUUSD','5min',{})],total_saved=10)))
    stored = scheduler.reload()[0]
    assert stored.state == 'error' and 'Not all requested' in stored.last_result
    delay = (datetime.fromisoformat(stored.next_run) - datetime.now()).total_seconds()
    assert 295 < delay <= 300


def test_auto_fetch_manual_overlap_and_other_account_connection_protected(dash, tmp_path, monkeypatch):
    from types import SimpleNamespace
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    dialog = d.FetchDataDialog(w)
    dialog._fetch_via_worker = True
    assert not scheduler.start(row.id, force=True)
    dialog._fetch_via_worker = False
    w._account_handles.pop(acc.id)
    w._account_handles['other'] = SimpleNamespace(connected=True)
    assert not scheduler.start(row.id, force=True)
    assert 'other connected accounts' in scheduler.reload()[0].last_result
    assert not scheduler.busy and not sent
    assert scheduler._lock.tryLock(0)
    scheduler._lock.unlock()
    dialog.deleteLater()


def test_auto_fetch_corrupt_settings_are_not_overwritten(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    for raw in ['{broken', '[]', '{"version":99,"schedules":[]}']:
        w._settings.setValue(scheduler.SETTINGS_KEY,raw)
        assert scheduler.reload() == [] and scheduler.load_error
        with pytest.raises(ValueError):
            scheduler.save_row(row)
        assert w._settings.value(scheduler.SETTINGS_KEY) == raw


def test_auto_fetch_local_qthread_completion_waits_for_worker_and_does_not_change_backtest(dash, tmp_path, monkeypatch):
    import time
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    w._account_handles.clear()
    calls=[]
    def download(**kwargs):
        calls.append(kwargs)
        return dict(results=[('XAUUSD','5min',{})], total_saved=3)
    monkeypatch.setattr(d.data_fetcher, 'run_fetch_job', download)
    before = w.field_widgets['symbol'].text()
    assert scheduler.start(row.id, force=True)
    deadline = time.monotonic()+5
    while scheduler.busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert not scheduler.busy
    assert scheduler.reload()[0].state == 'complete'
    assert calls[0]['own_connection'] and calls[0]['expected_login'] == 101
    assert w.field_widgets['symbol'].text() == before
    assert not sent


def test_auto_fetch_other_app_instance_cannot_duplicate_run(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    second = d.AutoFetchScheduler(w)
    second._timer.stop()
    assert scheduler.start(row.id, force=True)
    assert not second.start(row.id, force=True)
    assert len(sent) == 1
    scheduler._finish(True, 'Already up to date')
    assert not second.start(row.id, now=datetime.now())
    assert len(sent) == 1


def test_auto_fetch_close_and_connection_changes_wait_for_remote_completion(dash, tmp_path, monkeypatch):
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    scheduler.start(row.id, force=True)
    w._on_live_connect_account(acc.id)
    assert len(sent) == 1  # no reconnect command while history is downloading
    assert not scheduler.prepare_close()
    assert scheduler.busy and sent[-1][0] == 'fetch_stop'
    scheduler._finish(False, 'Cancelled')
    assert scheduler.prepare_close()


def test_auto_fetch_shares_main_broker_without_login_or_shutdown(dash, tmp_path, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    w._account_handles.clear()
    broker = SimpleNamespace(is_connected=True, raw_mt5=object(), api_lock=threading.RLock())
    monkeypatch.setattr(w, 'mt5_broker', broker)
    w._live_desk.active_account_id = acc.id
    calls=[]
    monkeypatch.setattr(d.data_fetcher, 'run_fetch_job', lambda **kwargs:
                        calls.append(kwargs) or dict(results=[('XAUUSD','5min',{})],total_saved=1))
    assert scheduler.start(row.id, force=True)
    deadline=time.monotonic()+5
    while scheduler.busy and time.monotonic()<deadline:
        app.processEvents()
        time.sleep(.01)
    assert not scheduler.busy and scheduler.reload()[0].state == 'complete'
    assert calls[0]['mt5_module'] is broker.raw_mt5
    assert calls[0]['api_lock'] is broker.api_lock and calls[0]['own_connection'] is False
    assert calls[0]['login'] == 0 and calls[0]['password'] == ''
    assert broker.is_connected


def test_auto_fetch_does_not_start_when_schedule_cannot_be_persisted(dash, tmp_path, monkeypatch):
    from types import SimpleNamespace
    w, app, d, scheduler, acc, row, sent = _auto_setup(dash, tmp_path, monkeypatch)
    original=w._settings
    broken=SimpleNamespace(sync=original.sync, value=original.value, setValue=original.setValue,
                           status=lambda: 1)
    monkeypatch.setattr(w, '_settings', broken)
    assert not scheduler.start(row.id, force=True)
    assert not scheduler.busy and sent==[]
    assert any('could not be saved' in message for message in scheduler.logs)
    assert scheduler._lock.tryLock(0)
    scheduler._lock.unlock()


def _user_access(monkeypatch, role='user'):
    import time
    from auth import access,tokens,license_config
    private,public=tokens.new_keypair()
    monkeypatch.setattr(license_config,'PUBLIC_KEY_B64',public)
    token=tokens.sign(dict(aud='app',role=role,exp=time.time()+300),private)
    monkeypatch.setattr(access,'_session_token',token)
    return access,private


def test_backtest_user_has_no_live_docks_or_live_start_and_can_export_preset(dash,tmp_path,monkeypatch):
    import json
    from PySide6.QtCore import Qt
    w,popups,app,d=dash
    _user_access(monkeypatch)
    w._apply_access_policy()
    assert not w._live_menu.menuAction().isVisible()
    for dock in [w.live_dock,w.api_dock]+list(w._live_account_docks.values()):
        assert w.dockWidgetArea(dock)==Qt.NoDockWidgetArea
        assert not dock.toggleViewAction().isEnabled()
        dock.show();app.processEvents()
        assert not dock.isVisible()
    assert w._on_live_start() is False
    w._reset_dock_layout();app.processEvents()
    assert w.dockWidgetArea(w.live_dock)==Qt.NoDockWidgetArea
    w._place_docks_default_layout();app.processEvents()
    assert w.dockWidgetArea(w.live_dock)==Qt.NoDockWidgetArea
    assert w.dockWidgetArea(w.api_dock)==Qt.NoDockWidgetArea
    path=tmp_path/'client-strategy.json'
    monkeypatch.setattr(d.QFileDialog,'getSaveFileName',staticmethod(lambda *a,**k:(str(path),'JSON')))
    w._export_share_preset()
    preset=json.loads(path.read_text())
    assert preset['pattern']==w.pattern_combo.currentText()
    assert 'fields' in preset


def test_backtest_user_can_regain_admin_ui_on_verified_account_switch(dash,monkeypatch):
    import time
    from auth import tokens
    from PySide6.QtCore import Qt
    w,popups,app,d=dash
    access,private=_user_access(monkeypatch)
    w._apply_access_policy()
    access.set_session_token(tokens.sign(dict(aud='app',role='admin',exp=time.time()+300),private))
    w._apply_access_policy()
    assert w._live_menu.menuAction().isVisible()
    assert w.dockWidgetArea(w.live_dock)!=Qt.NoDockWidgetArea
    assert w.live_dock.toggleViewAction().isEnabled()


def test_support_help_ui_preserves_preview_and_preset_export_without_login(dash,monkeypatch):
    from auth.support_ui import SupportDialog
    w,popups,app,d=dash
    _user_access(monkeypatch)
    dialog=SupportDialog(w)
    app.processEvents()
    assert 'Log in' in dialog.status.text()
    data=dialog._details()
    assert data['preset']['pattern']==w.pattern_combo.currentText()
    assert data['app_version']
    dialog.title.setText('Missing trade');dialog.message.setPlainText('Gold 3min')
    dialog._send()
    assert dialog.message.toPlainText()=='Gold 3min'
    assert dialog.worker is None
    dialog.deleteLater();app.processEvents()


def test_backtest_only_role_is_applied_before_window_is_shown(dash,monkeypatch):
    from PySide6.QtCore import Qt
    w,popups,app,d=dash
    _user_access(monkeypatch)
    fresh=d.BacktestDashboard()
    app.processEvents()
    assert fresh.dockWidgetArea(fresh.live_dock)==Qt.NoDockWidgetArea
    assert fresh.dockWidgetArea(fresh.api_dock)==Qt.NoDockWidgetArea
    assert not fresh._live_menu.menuAction().isVisible()
    assert not fresh._live_history_menu.menuAction().isVisible()
    fresh.deleteLater();app.processEvents()


def test_unreadable_live_desk_blocks_start_and_clock_actions(dash,monkeypatch):
    from unittest.mock import Mock
    w,_,_,_=dash
    w._live_desk._save_blocked=True;w._live_desk.load_warning='Damaged configuration'
    sync=Mock();monkeypatch.setattr(w,'_sync_selected_slot_from_widgets',sync)
    clock=Mock();monkeypatch.setattr(w,'_schedule_fire_once',clock)
    assert w._on_live_start(confirm=False) is False
    w._check_live_schedule_timers()
    sync.assert_not_called();clock.assert_not_called()


def test_live_recovery_restores_file_without_starting_strategies(dash,monkeypatch,tmp_path):
    from PySide6.QtWidgets import QFileDialog,QMessageBox
    from unittest.mock import Mock
    from live import accounts as live_accounts
    w,popups,app,d=dash
    saved=live_accounts.LiveDesk();saved.ensure_defaults()
    account=live_accounts.LiveAccount.new('Recovered account',1200)
    saved.accounts.append(account);saved.slots.append(live_accounts.LiveSlot.new(account.id,'Restored strategy',1200))
    source=str(tmp_path/'older_desk.json');live_accounts.save_desk(source,saved)
    monkeypatch.setattr(QFileDialog,'getOpenFileName',lambda *a,**k:(source,''))
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k:QMessageBox.Yes)
    monkeypatch.setattr(w,'_live_worker_running',lambda:False)
    start=Mock();monkeypatch.setattr(w,'_on_live_start',start)
    w._recover_live_desk()
    recovered=live_accounts.load_desk(d.LIVE_DESK_PATH)
    assert len(recovered.accounts)==2 and all(not slot.enabled for slot in recovered.slots)
    assert w._live_desk._save_blocked and 'Restart' in w._live_desk.load_warning
    start.assert_not_called()
    assert any('restored' in title.lower() for _,title,_ in popups)


def test_global_stop_notifies_all_local_engines_before_waiting(dash,monkeypatch):
    from unittest.mock import Mock
    w,_,_,_=dash
    first,second=Mock(),Mock()
    threads=[Mock(),Mock()]
    for thread in threads:thread.isRunning.return_value=True
    threads[0].wait.side_effect=lambda *args: second.request_stop.called or (_ for _ in ()).throw(AssertionError('Second engine was not stopped before waiting'))
    w._live_workers={'one':{'engine':first,'thread':threads[0]},'two':{'engine':second,'thread':threads[1]}}
    w._account_handles={};w._live_engine=None;w._live_thread=None
    monkeypatch.setattr(w,'_finalize_live_worker_stopped',lambda:None)
    w._stop_live_trading()
    assert first.request_stop.called and second.request_stop.called
