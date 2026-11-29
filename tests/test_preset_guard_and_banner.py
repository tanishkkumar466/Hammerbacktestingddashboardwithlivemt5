"""
A run never silently uses settings that differ from the selected preset, and the Results
screen names the data (files, range, fingerprint, account, preset) the run was fed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import run_manifest  # noqa: E402


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    import dashboard

    tmp = tmp_path_factory.mktemp("preset_guard")
    ini = str(tmp / "settings.ini")
    mp = pytest.MonkeyPatch()
    mp.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(ini, QSettings.IniFormat))
    mp.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp / "output"))
    mp.setattr(dashboard, "PRESETS_DIR", str(tmp / "presets"))
    mp.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    mp.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    for name in ("information", "warning", "critical", "question"):
        mp.setattr(QMessageBox, name, staticmethod(lambda *a, **k: 0))
    mp.setattr(QMessageBox, "exec", lambda self: 0)
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    yield w, Path(tmp)
    w.deleteLater()
    app.processEvents()
    mp.undo()


def _select(w, filename):
    w._refresh_preset_combo(keep_selection=True)
    w.preset_combo.setCurrentIndex(w.preset_combo.findData(filename))


def test_just_saved_preset_matches_the_screen(window):
    w, _ = window
    w.field_widgets["starting_capital"].setText("10000")
    assert w._write_preset_file("guard_a.json", "guard a")
    _select(w, "guard_a.json")
    state = w._preset_state_for_run()
    assert state["file"] == "guard_a.json" and state["differences"] == []
    assert len(state["sha256"]) == 64


def test_edit_after_loading_is_listed(window):
    w, _ = window
    assert w._write_preset_file("guard_b.json", "guard b")
    _select(w, "guard_b.json")
    w.field_widgets["starting_capital"].setText("25000")
    diffs = w._preset_state_for_run()["differences"]
    assert len(diffs) == 1 and "starting_capital" in diffs[0] and "25000" in diffs[0]


def test_restored_session_that_never_loaded_the_preset_is_compared_with_the_file(window):
    w, tmp = window
    w.field_widgets["starting_capital"].setText("10000")
    assert w._write_preset_file("guard_c.json", "guard c")
    w._preset_baseline = None          # as after a restart: selected in the list, never loaded
    w.field_widgets["starting_capital"].setText("5000")
    _select(w, "guard_c.json")
    state = w._preset_state_for_run()
    assert "not loaded in this session" in state["compared_with"]
    assert any("starting_capital" in d for d in state["differences"])


def test_hidden_fields_and_data_folder_are_not_differences(window):
    w, tmp = window
    assert w._write_preset_file("guard_d.json", "guard d")
    path = tmp / "presets" / "guard_d.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["fields"]["data_root"] = "C:/Users/client/Hammer/data/capitalnine"
    assert "doji_max_body_pct" in data["fields"]
    data["fields"]["doji_max_body_pct"] = "999"   # Doji-only box while pattern is not Doji
    path.write_text(json.dumps(data), encoding="utf-8")
    w._preset_baseline = None
    _select(w, "guard_d.json")
    assert w.pattern_combo.currentText() != "Doji"
    assert w._preset_state_for_run()["differences"] == []


def test_run_starts_without_asking_and_records_the_differences(window, monkeypatch):
    import dashboard

    w, tmp = window
    # This UI-start test must not depend on a developer's local gold downloads.
    w.data_account_combo.setCurrentIndex(w.data_account_combo.findData(""))
    root = tmp / "test-data"
    for tf in w._selected_timeframe_folders():
        folder = root / "XAUUSD" / tf
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "bars.csv").write_text("datetime,open,high,low,close\n2026-01-01 00:00:00,100,104,98,102\n")
    w.field_widgets["data_root"].setText(str(root))
    w.field_widgets["starting_capital"].setText("10000")
    assert w._write_preset_file("guard_e.json", "guard e")
    _select(w, "guard_e.json")
    w.field_widgets["starting_capital"].setText("777")

    popups = []
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: popups.append(a) or 0))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: popups.append(self.text()) or 0)
    started = []
    monkeypatch.setattr(dashboard.BacktestWorker, "run", lambda self: started.append(self.manifest_extra))
    w._on_run_clicked()
    w._worker_thread.join(5)
    assert popups == []
    assert w.field_widgets["starting_capital"].text() == "777"       # screen settings are used
    assert len(started) == 1
    preset = started[0]["preset"]
    assert preset["file"] == "guard_e.json"
    assert len(preset["differences"]) == 1 and "777" in preset["differences"][0]
    w.run_button.setEnabled(True)


def _manifest(tmp: Path, name: str, diffs, ok=True) -> Path:
    out = tmp / "output" / name
    out.mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_name": name, "symbol": "XAUUSD", "app_version": "1.0.44", "git_commit": "abcdef1234567890-dirty",
        "data_fingerprint": "f00dfeedbeef" + "0" * 52, "output_dir": str(out),
        "preset": {"file": "testthis.json", "sha256": "12" * 32, "differences": diffs},
        "inputs": [{
            "market": "spot", "timeframe": "15min", "symbol_dir": "/data/capitalnine/XAUUSD",
            "candles_in_range": 1844, "warmup_candles": 1000, "first_in_range": "2026-09-01 01:00",
            "last": "2026-09-29 04:15", "files_read": 2, "files_used": 1,
            "files": [{"name": "XAUUSD_15min_2026-09.csv", "used": True}],
            "account": {"data_folder": "capitalnine", "server": "CapitalNine-Live", "logins": [123456],
                        "account_names": ["CapitalNine"], "stamped": True},
            "check": {"ok": ok},
        }],
    }
    (out / run_manifest.MANIFEST_JSON).write_text(json.dumps(manifest), encoding="utf-8")
    return out


def test_results_banner_names_the_data_without_warnings(window):
    w, tmp = window
    w._show_run_manifest(str(_manifest(tmp, "clean_run", [])))
    text = w.run_data_banner.text()          # collapsed: one summary line
    for part in ("XAUUSD (spot)", "15min 1,844", "2026-09-01 01:00", "2026-09-29 04:15",
                 "CapitalNine-Live", "f00dfeedbeef", "screen matches file", "show details"):
        assert part in text, part
    assert "XAUUSD_15min_2026-09.csv" not in text
    w._toggle_run_data_banner("toggle")        # expanded: every line, remembered
    text = w.run_data_banner.text()
    for part in ("XAUUSD 15min", "1,844 candles", "2026-09-01 01:00", "2026-09-29 04:15",
                 "XAUUSD_15min_2026-09.csv", "CapitalNine-Live", "f00dfeedbeef", "abcdef123456-dirty",
                 "screen matches file", "hide details"):
        assert part in text, part
    assert "differ" not in text
    assert w.run_data_details_btn.isEnabled()

    w._show_run_manifest(str(_manifest(tmp, "drift_run", ["Starting Capital: preset '10000' · screen '777'"])))
    text = w.run_data_banner.text()
    assert "screen differs from file in 1 setting(s)" in text
    assert "C5221F" not in text and "FEF7E0" not in w.run_data_banner.styleSheet()
    w._show_run_manifest(str(_manifest(tmp, "bad_data_run", [], ok=False)))
    assert "C5221F" not in w.run_data_banner.text()

    empty = tmp / "output" / "old_run"
    empty.mkdir(parents=True, exist_ok=True)
    w._show_run_manifest(str(empty))
    assert "No data manifest" in w.run_data_banner.text()
    assert not w.run_data_details_btn.isEnabled()
