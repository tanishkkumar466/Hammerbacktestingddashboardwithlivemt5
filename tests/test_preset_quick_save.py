"""
Presets: one-click Save (and Ctrl+S) writes into the preset you are working on
without asking for a name; Save as new… still creates a separate file.
"""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox  # noqa: E402


@pytest.fixture
def ui(tmp_path):
    import dashboard

    presets = tmp_path / "presets"
    mp = pytest.MonkeyPatch()
    mp.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    mp.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    mp.setattr(dashboard, "PRESETS_DIR", str(presets))
    mp.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    mp.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    for name in ("information", "warning", "critical"):
        mp.setattr(QMessageBox, name, staticmethod(lambda *a, **k: 0))
    calls = {"name_asked": 0, "confirm_asked": 0, "names": [], "answers": []}

    def get_text(*_a, **_k):
        calls["name_asked"] += 1
        return (calls["names"].pop(0), True) if calls["names"] else ("", False)

    def question(*_a, **_k):
        calls["confirm_asked"] += 1
        return calls["answers"].pop(0) if calls["answers"] else QMessageBox.No

    mp.setattr(QInputDialog, "getText", staticmethod(get_text))
    mp.setattr(QMessageBox, "question", staticmethod(question))
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    w._refresh_preset_combo(keep_selection=False)
    yield w, presets, calls
    w.deleteLater()
    app.processEvents()
    mp.undo()


def _capital(path) -> float:
    return float(json.loads(path.read_text(encoding="utf-8"))["fields"]["starting_capital"])


def _select(w, filename):
    idx = w.preset_combo.findData(filename)
    assert idx >= 0, filename
    w.preset_combo.setCurrentIndex(idx)


def test_save_with_no_preset_selected_asks_for_a_name_once(ui):
    w, presets, calls = ui
    w.preset_combo.setCurrentIndex(0)
    calls["names"] = ["My Gold Set"]
    w._quick_save_preset()
    assert calls["name_asked"] == 1
    assert (presets / "my_gold_set.json").is_file()
    assert w.preset_combo.currentData() == "my_gold_set.json"

    w._set_field_widget_value("starting_capital", 12345)
    w._quick_save_preset()
    assert calls["name_asked"] == 1, "second Save must not ask for a name again"
    assert calls["confirm_asked"] == 0
    assert _capital(presets / "my_gold_set.json") == 12345


def test_save_after_load_overwrites_that_preset_and_keeps_its_name(ui):
    w, presets, calls = ui
    calls["names"] = ["Client A"]
    w._save_preset_dialog()
    w.preset_combo.setCurrentIndex(0)
    _select(w, "client_a.json")
    w._load_selected_preset()

    w._set_field_widget_value("starting_capital", 777)
    w._quick_save_preset()
    data = json.loads((presets / "client_a.json").read_text(encoding="utf-8"))
    assert calls["name_asked"] == 1 and calls["confirm_asked"] == 0
    assert float(data["fields"]["starting_capital"]) == 777
    assert data["display_name"] == "Client A"
    assert data.get("saved_at")


def test_save_into_a_preset_that_was_only_picked_asks_first(ui):
    w, presets, calls = ui
    for name in ("Alpha", "Beta"):
        calls["names"] = [name]
        w._save_preset_dialog()
    before = (presets / "alpha.json").read_text(encoding="utf-8")

    # Working on Beta, then only *picked* Alpha in the list (not loaded).
    w._set_field_widget_value("starting_capital", 999)
    _select(w, "alpha.json")
    calls["answers"] = [QMessageBox.No]
    w._quick_save_preset()
    assert calls["confirm_asked"] == 1
    assert (presets / "alpha.json").read_text(encoding="utf-8") == before, "No must leave the file untouched"

    calls["answers"] = [QMessageBox.Yes]
    w._quick_save_preset()
    assert _capital(presets / "alpha.json") == 999
    calls["confirm_asked"] = 0
    w._quick_save_preset()
    assert calls["confirm_asked"] == 0, "after saving into it, Alpha is the working preset"


def test_save_as_new_keeps_both_presets(ui):
    w, presets, calls = ui
    calls["names"] = ["First"]
    w._save_preset_dialog()
    w._set_field_widget_value("starting_capital", 5000)
    calls["names"] = ["Second"]
    w._save_preset_dialog()
    assert (presets / "first.json").is_file() and (presets / "second.json").is_file()
    assert _capital(presets / "second.json") == 5000
    assert _capital(presets / "first.json") != 5000
    assert w.preset_combo.currentData() == "second.json"


def test_deleting_the_working_preset_makes_save_ask_for_a_name(ui):
    w, presets, calls = ui
    calls["names"] = ["Temp"]
    w._save_preset_dialog()
    calls["answers"] = [QMessageBox.Yes]
    w._delete_selected_preset()
    assert not (presets / "temp.json").exists()
    calls["names"] = ["Fresh"]
    w._quick_save_preset()
    assert calls["name_asked"] == 2
    assert (presets / "fresh.json").is_file()
