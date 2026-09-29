"""
Saved preset files carry one pullback value.

The Context-tab pullback box is shared, hidden and forced to 0 outside Hammer with
candle 35%; a Hammer-with-candles preset must not also store the box's leftover text
(fields.entry_pullback_pct "35.0" next to trade_rules.entry_pullback_pct 0.0).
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

import hammer_context_logic  # noqa: E402


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    import dashboard

    tmp = tmp_path_factory.mktemp("pullback_save")
    ini = str(tmp / "settings.ini")
    mp = pytest.MonkeyPatch()
    mp.setattr(dashboard, "QSettings", lambda *a, **k: QSettings(ini, QSettings.IniFormat))
    mp.setattr(dashboard, "DEFAULT_OUTPUT_DIR", str(tmp / "output"))
    mp.setattr(dashboard, "PRESETS_DIR", str(tmp / "presets"))
    mp.setattr(dashboard.BacktestDashboard, "_restore_session_state", lambda self: None)
    mp.setattr(dashboard.BacktestDashboard, "_save_session_state", lambda self, force=False: None)
    for name in ("information", "warning", "critical", "question"):
        mp.setattr(QMessageBox, name, staticmethod(lambda *a, **k: 0))
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    yield w, Path(tmp / "presets")
    w.deleteLater()
    app.processEvents()
    mp.undo()


def _save(w, presets_dir, pattern, pullback_text, name):
    w.pattern_combo.setCurrentText(pattern)
    w._apply_pattern_field_visibility()
    w.field_widgets["entry_pullback_pct"].setText(pullback_text)
    QApplication.processEvents()
    assert w._write_preset_file(f"{name}.json", name)
    return json.loads((presets_dir / f"{name}.json").read_text(encoding="utf-8"))


def test_hwc_preset_stores_only_the_effective_pullback(window):
    w, presets_dir = window
    data = _save(w, presets_dir, hammer_context_logic.PATTERN_LABEL, "35.0", "hwc_pull")
    assert "entry_pullback_pct" not in data["fields"]
    assert data["trade_rules"]["entry_pullback_pct"] == 0.0


def test_hwc35_preset_keeps_its_pullback(window):
    w, presets_dir = window
    data = _save(w, presets_dir, hammer_context_logic.PATTERN_LABEL_35, "40", "hwc35_pull")
    assert data["fields"]["entry_pullback_pct"] == "40"
    assert data["trade_rules"]["entry_pullback_pct"] == 40.0


def test_session_snapshot_still_keeps_hidden_pullback_text(window):
    w, _ = window
    w.pattern_combo.setCurrentText(hammer_context_logic.PATTERN_LABEL)
    w._apply_pattern_field_visibility()
    w.field_widgets["entry_pullback_pct"].setText("40")
    snap = w._collect_preset_snapshot()
    assert snap["fields"]["entry_pullback_pct"] == "40"
    assert snap["trade_rules"]["entry_pullback_pct"] == 0.0


def test_old_hwc_preset_with_stale_pullback_still_runs_market(window):
    w, presets_dir = window
    old = _save(w, presets_dir, hammer_context_logic.PATTERN_LABEL, "0", "hwc_old")
    old["fields"]["entry_pullback_pct"] = "35.0"
    w._apply_preset_snapshot(old)
    QApplication.processEvents()
    cfg = w._build_strategy_config()
    assert float(cfg.entry_pullback_pct) == 0.0
