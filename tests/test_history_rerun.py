"""Results -> History: Re-run selected (exact settings, files reattached) and Free disk space."""

import hashlib
import json
import os
import sqlite3
from datetime import datetime

import polars as pl
import pytest

import dashboard
import hammer_context_logic as hc
import logic
from backtest import BacktestConfig, PositionSizingMode
from dashboard import RunDatabase


def _config(**strategy):
    tfs = {"1h": logic.TimeframeSetting(2.0, 20.0), "15m": logic.TimeframeSetting(3.0, 10.0)}
    for tf, min_sl in (strategy.pop("min_sl", None) or {}).items():
        tfs[tf] = logic.TimeframeSetting(tfs[tf].rr_multiple, tfs[tf].max_sl_usd, min_sl)
    strategy.setdefault("lookback_candles", 3)
    return BacktestConfig(
        strategy_config=hc.HammerContextConfig(timeframe_settings=tfs, **strategy),
        pattern_type="hammer_with_candles", symbol="XAUUSD", data_root="data",
        start_date=datetime(2026, 1, 1), timeframes_to_test=["1hour"],
        position_sizing_mode=PositionSizingMode.FIXED_RISK_USD, fixed_risk_usd=100.0, starting_capital=10000.0,
    )


def _hash_without(cfg, features):
    cd = json.loads(json.dumps(dashboard._config_to_dict(cfg), default=str))
    for f in features:
        assert dashboard._drop_feature_keys(cd, f)
    return hashlib.sha256(json.dumps(cd, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _tables(net=500.0, trades=10):
    rows = [{"exit_model": m, "total_signals": 12, "total_trades": trades, "wins": 4, "losses": trades - 4,
             "net_pnl": net, "profit_factor": 1.5, "max_drawdown_usd": 200.0, "win_rate_pct": 40.0}
            for m in ("worst_case", "candle_bias", "best_case")]
    return {"overall": pl.DataFrame(rows)}


# ------------------------------------------------------------------ fingerprint match

def test_exact_settings_match_the_saved_fingerprint():
    cfg = _config()
    assert dashboard._param_hash_match(cfg, dashboard._compute_param_hash(cfg)) == []
    other = _config(lookback_candles=4)
    assert dashboard._param_hash_match(other, dashboard._compute_param_hash(cfg)) is None


@pytest.mark.parametrize("features", [
    ["Custom context"], ["Actual buffer"], ["Min SL"], ["ADX"], ["MACD", "ADX"],
    ["Custom context", "Actual buffer", "Min SL", "MACD"],
    ["Custom context", "Actual buffer", "Min SL", "MACD", "ADX"],
])
def test_run_saved_before_a_feature_existed_matches_with_that_feature_off(features):
    cfg = _config()
    assert dashboard._param_hash_match(cfg, _hash_without(cfg, features)) == features


@pytest.mark.parametrize("on, feature", [
    (dict(min_sl={"1h": 5.0}), "Min SL"),
    (dict(context_mode="custom"), "Custom context"),
    (dict(actual_buffer=True), "Actual buffer"),
])
def test_a_feature_switched_on_never_matches_a_run_saved_before_it_existed(on, feature):
    old_hash = _hash_without(_config(), [feature])
    assert dashboard._param_hash_match(_config(**on), old_hash) is None


# ------------------------------------------------------------------ results compare

def test_results_diff_is_empty_only_when_every_metric_matches():
    db_rows = {r["exit_model"]: dashboard._metrics_from_row(r) for r in _tables()["overall"].to_dicts()}
    assert dashboard._history_results_diff(db_rows, _tables()) == []
    diffs = dashboard._history_results_diff(db_rows, _tables(net=499.0))
    assert any(d.startswith("worst_case NetProfit: saved 500.0 · now 499.0") for d in diffs)


# ------------------------------------------------------------------ database

def test_database_keeps_settings_and_reattaches_rebuilt_files(tmp_path):
    db = RunDatabase(str(tmp_path / "h.db"))
    cols = {r[1] for r in db._connect().execute("PRAGMA table_info(Strategies_Master)")}
    assert "PresetJson" in cols
    sid, dup, _ = db.save_run(_config(), _tables(), "/x/out1", "/x/plots1", preset_json='{"pattern": "P"}')
    assert not dup
    saved, out, plots = db.latest_results(sid)
    assert (out, plots) == ("/x/out1", "/x/plots1") and set(saved) == {"worst_case", "candle_bias", "best_case"}
    assert dashboard._history_results_diff(saved, _tables()) == []
    db.fill_preset_json(sid, '{"pattern": "other"}')            # never overwrites the saved screen
    assert db._connect().execute("SELECT PresetJson FROM Strategies_Master").fetchone()[0] == '{"pattern": "P"}'
    db.point_results_to(sid, "/x/out2", "/x/plots2")
    assert db.latest_results(sid)[1:] == ("/x/out2", "/x/plots2")
    assert db.fetch_run_history()[0]["OutputDir"] == "/x/out2"
    db.add_results(sid, _tables(net=900.0), "/x/out3", "/x/plots3")
    assert db.fetch_run_history()[0]["NetProfitWC"] == 900.0
    assert len(db.fetch_run_history()) == 1
    assert {f[1] for f in db.result_folders()} >= {"/x/out2", "/x/out3"}


def test_only_app_run_folders_can_be_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(dashboard, "DEFAULT_PLOTS_DIR", str(tmp_path / "plots"))
    ok = [tmp_path / "output" / "dashboard_run_1", tmp_path / "plots" / "dashboard_run_1"]
    bad = [tmp_path / "output", tmp_path / "output" / "session", tmp_path / "data" / "dashboard_run_1",
           tmp_path / "output" / "dashboard_run_1" / "dashboard_run_2", tmp_path / "presets"]
    assert all(dashboard._is_run_files_dir(str(p)) for p in ok)
    assert not any(dashboard._is_run_files_dir(str(p)) for p in bad)
    assert not dashboard._is_run_files_dir("")


# ------------------------------------------------------------------ dashboard

@pytest.fixture
def window(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr(dashboard, "RUN_DATABASE_PATH", str(tmp_path / "h.db"))
    monkeypatch.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(dashboard, "DEFAULT_PLOTS_DIR", str(tmp_path / "plots"))
    monkeypatch.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    monkeypatch.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    monkeypatch.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    yield w, app
    w.deleteLater()
    app.processEvents()


def test_rebuilt_settings_reproduce_the_run_fingerprint(window):
    """A run saved with only its parameter list (older runs) is rebuilt exactly after the screen changed."""
    w, app = window
    w.pattern_combo.setCurrentText("Hammer with candles")
    app.processEvents()
    fw = w.field_widgets
    fw["context_lookback_candles"].setText("4")
    fw["buy_body_pct"].setText("12")
    cfg = w._build_backtest_config(w._build_strategy_config())
    row = {"ParamHash": dashboard._compute_param_hash(cfg),
           "ParamsJson": json.dumps(w._run_parameter_rows(cfg)),
           "TimeframeSettingsJson": json.dumps(dashboard._config_to_dict(cfg)["strategy_config"]["timeframe_settings"])}
    fw["context_lookback_candles"].setText("7")
    fw["buy_body_pct"].setText("30")
    w.pattern_combo.setCurrentText("Hammer")
    app.processEvents()
    snap, source = w._history_run_snapshot(row)
    assert source == "rebuilt"
    w._apply_history_snapshot(snap)
    app.processEvents()
    rebuilt = w._build_backtest_config(w._build_strategy_config())
    assert dashboard._param_hash_match(rebuilt, row["ParamHash"]) == []
    assert fw["context_lookback_candles"].text() == "4" and fw["buy_body_pct"].text() == "12"


def test_free_disk_space_deletes_rerunnable_run_folders_only(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog

    w, app = window
    out, plots = tmp_path / "output", tmp_path / "plots"

    def folders(name):
        o, p = out / name, plots / name
        for d in (o, p):
            d.mkdir(parents=True)
            (d / "f.csv").write_text("x" * 1000)
        return str(o), str(p)

    runs = {}
    for name, preset in (("dashboard_run_a", '{"pattern": "Hammer"}'), ("dashboard_run_b", '{"pattern": "Hammer"}'),
                         ("dashboard_run_old", None)):
        o, p = folders(name)
        sid, _dup, _ = w.run_db.save_run(_config(lookback_candles=len(runs) + 2), _tables(), o, p, preset_json=preset)
        runs[name] = (sid, o, p)
    orphan = folders("dashboard_run_orphan")
    (out / "session").mkdir()
    w.last_output_dir, w.last_plots_dir = runs["dashboard_run_b"][1:]
    w._refresh_run_history_table()
    monkeypatch.setattr(QDialog, "exec", lambda dlg: QDialog.Accepted)
    w._free_history_disk_space()
    assert not os.path.isdir(runs["dashboard_run_a"][1]) and not os.path.isdir(runs["dashboard_run_a"][2])
    assert os.path.isdir(runs["dashboard_run_b"][1])           # shown in Results
    assert os.path.isdir(runs["dashboard_run_old"][1])         # no saved settings: cannot be re-run
    assert os.path.isdir(orphan[0]) and os.path.isdir(out / "session")
    assert len(w.run_db.fetch_run_history()) == 3
    assert "Freed" in w.status_label.text()
    cell = w._format_history_cell("OutputDir", {"OutputDir": runs["dashboard_run_a"][1]})
    assert cell.startswith("(files cleared — Re-run to restore)")
