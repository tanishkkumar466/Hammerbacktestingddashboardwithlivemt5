"""
Data → Fetch → each account → each symbol of that account → Run backtest.

Run Settings picks an account, then only that account's fetched symbols; the backtest
reads only data/<account>/…; a preset or session can't point it at another account's
folder; slots whose symbol/timeframe was never fetched are listed. Fetch never pops a
warning for the file check.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import data_paths  # noqa: E402
import fetch as fetcher  # noqa: E402
from live import accounts as live_accounts  # noqa: E402


def _csv(root: Path, rel_symbol_dir: str, symbol: str, tf: str) -> None:
    folder = root / rel_symbol_dir / tf / "2026"
    folder.mkdir(parents=True, exist_ok=True)
    t0 = datetime(2026, 9, 1, 1, 0)
    step = timedelta(minutes=60 if tf == "1hour" else int(tf.replace("min", "")))
    rows = [{"datetime": t0 + i * step, "open": 1.0, "high": 1.5, "low": 0.5, "close": 1.2, "volume": 1}
            for i in range(5)]
    fetcher.write_csv(str(folder / f"{symbol}_{tf}_2026-09.csv"), rows)


@pytest.fixture()
def data_tree(tmp_path):
    data = tmp_path / "data"
    _csv(data, "alpha/XAUUSD", "XAUUSD", "15min")
    _csv(data, "alpha/XAUUSD", "XAUUSD", "1hour")
    _csv(data, "beta/GBPUSD", "GBPUSD", "5min")
    _csv(data, "beta/futures/GC", "GC", "15min")
    _csv(data, "XAUUSD", "XAUUSD", "15min")          # legacy data/XAUUSD from before accounts
    return data


def test_symbols_with_data_lists_one_account_and_flags_a_second_copy(data_tree):
    _csv(data_tree, "alpha/spot/XAUUSD", "XAUUSD", "15min")
    inv = data_paths.symbols_with_data(str(data_tree / "alpha"))
    assert [(e["symbol"], e["market"]) for e in inv] == [("XAUUSD", "spot")]
    assert inv[0]["symbol_dir"].endswith(os.path.join("alpha", "spot", "XAUUSD"))
    assert inv[0]["also_in"] == [str(data_tree / "alpha" / "XAUUSD")]

    beta = data_paths.symbols_with_data(str(data_tree / "beta"))
    assert [(e["symbol"], e["market"], e["timeframes"]) for e in beta] == [
        ("GBPUSD", "spot", ["5min"]), ("GC", "futures", ["15min"]),
    ]
    legacy = data_paths.symbols_with_data(str(data_tree))
    assert [e["symbol"] for e in legacy] == ["XAUUSD"]          # account folders are not symbols


def test_missing_for_slots_names_symbol_and_timeframe_gaps(data_tree):
    inv = data_paths.symbols_with_data(str(data_tree / "alpha"))
    missing = data_paths.missing_for_slots(inv, [
        ("Gold 15", "XAUUSD.r", "15min"), ("Gold 3", "XAUUSD", "3min"), ("EU", "EURUSD", "15min"),
    ])
    assert missing == [
        {"slot": "Gold 3", "symbol": "XAUUSD", "timeframe": "3min", "reason": "timeframe not fetched"},
        {"slot": "EU", "symbol": "EURUSD", "timeframe": "15min", "reason": "symbol not fetched"},
    ]


pytest.importorskip("PySide6")
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402


@pytest.fixture()
def dash(tmp_path, data_tree, monkeypatch):
    import dashboard

    desk = live_accounts.LiveDesk()
    alpha = live_accounts.LiveAccount.new("Alpha")
    beta = live_accounts.LiveAccount.new("Beta", live_accounts.MAGIC_BASE + live_accounts.MAGIC_SERIES_SIZE)
    desk.accounts = [alpha, beta]
    desk.active_account_id = alpha.id
    slots = [(alpha, "Gold 15", "XAUUSD", "15m"), (alpha, "Gold 3", "XAUUSD", "3m"),
             (alpha, "EU 15", "EURUSD", "15m"), (beta, "Cable 5", "GBPUSD", "5m")]
    for i, (acc, name, sym, tf) in enumerate(slots):
        slot = live_accounts.LiveSlot.new(acc.id, name, acc.magic_base + i)
        slot.symbol, slot.timeframe = sym, tf
        desk.slots.append(slot)
    desk_path = tmp_path / "live_desk.json"
    live_accounts.save_desk(str(desk_path), desk)

    ini = str(tmp_path / "settings.ini")
    monkeypatch.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(dashboard, "PRESETS_DIR", str(tmp_path / "presets"))
    monkeypatch.setattr(dashboard, "LIVE_DESK_PATH", str(desk_path))
    monkeypatch.setattr(dashboard, "DEFAULT_DATA_DIR", str(data_tree))
    monkeypatch.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    monkeypatch.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    popups = []
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name,
                            staticmethod(lambda *a, _n=name, **k: popups.append((_n, a[1], a[2])) or 0))
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    yield w, data_tree, popups, alpha, beta
    w.deleteLater()
    app.processEvents()


def _pick_account(w, acc):
    w.data_account_combo.setCurrentIndex(w.data_account_combo.findData(acc.id))


def _items(combo):
    return [(combo.itemText(i), combo.model().item(i).isEnabled()) for i in range(combo.count())]


def test_run_settings_lists_only_the_picked_accounts_symbols(dash):
    w, data, _popups, alpha, _beta = dash
    w.field_widgets["symbol"].setText("XAUUSD")
    _pick_account(w, alpha)
    assert w.field_widgets["data_root"].text() == str(data / "alpha")
    assert w.field_widgets["data_root"].isReadOnly() and w.field_widgets["symbol"].isReadOnly()
    assert _items(w.data_symbol_combo) == [
        ("XAUUSD — 15min, 1hour", True),
        ("EURUSD — not fetched yet (used by a Live slot)", False),
    ]
    assert w.data_symbol_combo.currentIndex() == 0
    summary = w.data_account_path_label.text()
    assert "Folder: data/alpha" in summary
    assert "XAUUSD (15min, 1hour)" in summary
    assert "XAUUSD 3min (slot &#x27;Gold 3&#x27;)" in summary
    assert "EURUSD 15min (slot &#x27;EU 15&#x27;)" in summary
    assert "GBPUSD" not in summary and "GC" not in summary


def test_switching_account_switches_folder_and_symbol(dash):
    w, data, _popups, alpha, beta = dash
    w.field_widgets["symbol"].setText("XAUUSD")
    _pick_account(w, alpha)
    _pick_account(w, beta)
    assert w.field_widgets["data_root"].text() == str(data / "beta")
    assert w.field_widgets["symbol"].text() == "GBPUSD"            # XAUUSD was never fetched for Beta
    assert [t for t, _ in _items(w.data_symbol_combo)] == ["GBPUSD — 5min", "futures/GC — 15min"]

    w.data_symbol_combo.setCurrentIndex(1)
    w._on_data_symbol_chosen(1)
    assert w.field_widgets["symbol"].text() == "GC"
    assert w.field_widgets["market_data"].currentData() == "futures"
    cfg = w._build_backtest_config(w._build_strategy_config())
    assert cfg.data_root == str(data / "beta" / "futures") and cfg.symbol == "GC"


def test_preset_from_another_account_cannot_move_the_data_folder(dash):
    w, data, _popups, alpha, beta = dash
    _pick_account(w, beta)
    os.makedirs(os.path.dirname(w._preset_path("from_alpha.json")), exist_ok=True)
    assert w._write_preset_file("from_alpha.json", "saved on alpha")
    path = Path(w._preset_path("from_alpha.json"))
    preset = json.loads(path.read_text(encoding="utf-8"))
    preset.setdefault("fields", {})["data_root"] = str(data / "alpha")
    preset.setdefault("backtest", {})["data_root"] = str(data / "alpha")
    path.write_text(json.dumps(preset), encoding="utf-8")
    assert w._load_preset_file("from_alpha.json")
    assert w.field_widgets["data_root"].text() == str(data / "beta")
    cfg = w._build_backtest_config(w._build_strategy_config())
    assert cfg.data_root == str(data / "beta")


def test_run_with_a_symbol_the_account_never_fetched_names_the_account(dash, monkeypatch):
    import dashboard

    w, _data, popups, _alpha, beta = dash
    started = []
    monkeypatch.setattr(dashboard.BacktestWorker, "run", lambda self: started.append(True))
    _pick_account(w, beta)
    w.field_widgets["symbol"].setText("XAUUSD")
    popups.clear()
    w._on_run_clicked()
    assert started == []
    assert len(popups) == 1 and popups[0][0] == "critical" and popups[0][1] == "Symbol Not Found"
    assert "Account 'Beta' has no data for 'XAUUSD'" in popups[0][2]
    assert "GBPUSD (5min)" in popups[0][2] and "futures/GC (15min)" in popups[0][2]


def test_custom_folder_lists_legacy_symbols_not_account_folders(dash):
    w, data, _popups, _alpha, _beta = dash
    w.data_account_combo.setCurrentIndex(0)
    w.field_widgets["data_root"].setText(str(data))
    w._on_data_account_combo_changed()
    assert not w.field_widgets["data_root"].isReadOnly()
    texts = [t for t, _ in _items(w.data_symbol_combo)]
    assert "XAUUSD — 15min" in texts
    assert not any(t.startswith(("alpha", "beta")) for t in texts)


def test_fetch_dialog_locks_account_folder_and_warns_about_invalid_data(dash):
    import dashboard

    w, data, popups, alpha, _beta = dash
    dlg = dashboard.FetchDataDialog(w)
    dlg.fetch_account_combo.setCurrentIndex(dlg.fetch_account_combo.findData(alpha.id))
    assert dlg.data_root_edit.text() == str(data / "alpha")
    assert dlg.data_root_edit.isReadOnly() and not dlg._browse_data_btn.isEnabled()
    assert "EURUSD 15min (slot 'EU 15')" in dlg.detect_label.text()

    popups.clear()
    dlg._on_fetch_ok({
        "total_saved": 9, "market_type": "spot", "write_root": str(data / "alpha"), "verify_problems": 1,
        "source": {"server": "Alpha-Live", "login": 1},
        "results": [("XAUUSD", "15min", {"verify": {"ok": False, "candles": 5, "first": "a", "last": "b"}})],
    })
    assert [p[0] for p in popups] == ["warning"]
    assert popups[0][1] == "Fetch incomplete / needs review"
    assert "15min: 5 candles a → b · invalid files — needs repair / re-fetch" in popups[0][2]
    dlg.deleteLater()
