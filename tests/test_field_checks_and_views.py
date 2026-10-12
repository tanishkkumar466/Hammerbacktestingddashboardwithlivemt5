"""Typed-value checks + Results helpers (order / hide lists, parameter snapshot, Compare, History)."""
from __future__ import annotations

import json

import field_checks as fc
import results_views as rv


# ---------------------------------------------------------------- typed values

def test_number_problem_catches_the_typing_mistakes_that_used_to_run_silently():
    assert fc.number_problem("1.5") == ""
    assert fc.number_problem(" 12 ") == ""
    assert fc.number_problem(".5") == ""
    assert "comma" in fc.number_problem("1,5")
    assert "comma" in fc.number_problem("10,000")
    assert "space" in fc.number_problem("1 5")
    assert "one decimal dot" in fc.number_problem("1.2.3")
    assert "'a'" in fc.number_problem("12a")
    assert "Empty" in fc.number_problem("")
    assert "Empty" in fc.number_problem("   ")
    assert "negative" in fc.number_problem("-2")
    assert fc.number_problem("-2", allow_negative=True) == ""
    assert "Whole number" in fc.number_problem("14.5", integer=True)
    assert fc.number_problem("14", integer=True) == ""
    assert "greater than 0" in fc.number_problem("0", positive=True)
    assert "finite" in fc.number_problem("9" * 400)


def test_date_and_time_problems():
    assert fc.date_problem("") == ""
    assert fc.date_problem("2026-09-01") == ""
    assert "YYYY-MM-DD" in fc.date_problem("01/09/2026")
    assert "YYYY-MM-DD" in fc.date_problem("2026-9-1")
    assert "real date" in fc.date_problem("2026-02-30")
    assert fc.hhmm_problem("09:15") == ""
    assert "HH:MM" in fc.hhmm_problem("9.15")
    assert "Hours" in fc.hhmm_problem("24:00")
    assert "after End Date" in fc.date_order_problem("2026-09-19", "2026-09-01")
    assert fc.date_order_problem("2026-09-01", "2026-09-01") == ""
    assert fc.date_order_problem("", "2026-09-01") == ""


# ---------------------------------------------------------------- saved order / hidden

def test_ordered_visible_keeps_saved_order_and_places_new_keys_by_default_position():
    all_keys = ["a", "b", "c", "d"]
    # keys missing from the saved order go right after their default predecessor
    assert rv.ordered_visible(all_keys, ["c", "a"], ["b"]) == ["c", "d", "a"]
    assert rv.ordered_visible(all_keys, ["d", "a", "c"]) == ["d", "a", "b", "c"]
    assert rv.ordered_visible(all_keys, ["zzz"]) == all_keys
    assert rv.full_order(all_keys, ["c", "a"]) == ["c", "d", "a", "b"]


def test_split_setting_handles_strings_lists_and_empty():
    assert rv.split_setting("a, b,,c") == ["a", "b", "c"]
    assert rv.split_setting(["a", " b "]) == ["a", "b"]
    assert rv.split_setting(None) == []


def test_metric_keys_cover_db_labels():
    assert len(rv.METRIC_KEYS) == 32
    assert len(rv.DB_METRIC_KEYS) == 32
    assert set(rv.COMPARE_DEFAULT_METRICS) <= set(rv.DB_METRIC_KEYS)


# ---------------------------------------------------------------- parameter snapshot

def test_run_parameters_round_trip(tmp_path):
    rows = [rv.param_row("Run", "Symbol", "XAUUSD"), rv.param_row("Body", "Body %", 20.0, key="field|body_pct"),
            rv.param_row("Run", "Overlap", False)]
    path = rv.write_run_parameters(str(tmp_path), rows)
    assert path.endswith(rv.PARAMS_FILE)
    loaded = rv.load_run_parameters(str(tmp_path))
    assert loaded == rows
    assert loaded[1]["value"] == "20" and loaded[2]["value"] == "No"
    assert rv.load_run_parameters(str(tmp_path / "missing")) == []
    assert rv.load_run_parameters("") == []
    (tmp_path / rv.PARAMS_FILE).write_text("not json")
    assert rv.load_run_parameters(str(tmp_path)) == []
    assert rv.rows_from_json(json.dumps(rows)) == rows
    assert rv.rows_from_json("") == [] and rv.rows_from_json("{bad") == []


def test_group_by_section_keeps_first_seen_order():
    rows = [rv.param_row("Run", "A", 1), rv.param_row("Body", "B", 2), rv.param_row("Run", "C", 3)]
    grouped = rv.group_by_section(rows)
    assert [s for s, _ in grouped] == ["Run", "Body"]
    assert [r["label"] for r in grouped[0][1]] == ["A", "C"]


# ---------------------------------------------------------------- compare / history

def test_parameter_diff_rows_marks_changed_missing_and_equal():
    a = [rv.param_row("Body", "Body %", 20, key="k1"), rv.param_row("Run", "Symbol", "XAUUSD", key="k2")]
    b = [rv.param_row("Body", "Body %", 25, key="k1"), rv.param_row("Run", "Symbol", "XAUUSD", key="k2"),
         rv.param_row("Wicks", "Small", 10, key="k3")]
    diff = {d["label"]: d for d in rv.parameter_diff_rows(a, b)}
    assert diff["Body %"]["differs"] and (diff["Body %"]["a"], diff["Body %"]["b"]) == ("20", "25")
    assert not diff["Symbol"]["differs"]
    assert diff["Small"]["differs"] and diff["Small"]["a"] == "\u2014"


def test_difference_and_format_metric():
    assert rv.difference("NetProfit", 100, 250.5) == "+150.50"
    assert rv.difference("TotalTrades", 10, 7) == "-3"
    assert rv.difference("NetProfit", None, 3) == ""
    assert rv.format_metric("TotalTrades", 12.0) == "12"
    assert rv.format_metric("NetProfit", None) == "\u2014"
    assert rv.format_history_metric("WinRatePercent", 25.456) == "25.46%"
    assert rv.format_history_metric("NetProfit", 1234.5) == "1,234.50"
    assert rv.format_history_metric("Verdict", "Rejected") == "Rejected"
    assert rv.format_history_metric("NetProfit", None) == ""


def test_history_metric_and_param_columns():
    cols = rv.history_metric_columns()
    assert len(cols) == 32 * 3
    keys = [k for k, _ in cols]
    assert keys[:3] == ["NetProfit_WC", "NetProfit_CB", "NetProfit_BC"]
    run1 = [rv.param_row("Entry / Exit \u203a Classic hammer", "SL Buffer %", 5, key="field|sl_buffer_pct"),
            rv.param_row("Entry / Exit \u203a Inverted hammer", "SL Buffer %", 5, key="field|inverted_sl_buffer_pct")]
    run2 = [rv.param_row("Body", "Body %", 20, key="field|body_pct")]
    pcols = rv.history_param_columns([run1, run2, []])
    assert [k for k, _ in pcols] == ["P:field|sl_buffer_pct", "P:field|inverted_sl_buffer_pct", "P:field|body_pct"]
    headers = [h for _, h in pcols]
    assert headers[0] != headers[1] and "Classic hammer" in headers[0]
    assert headers[2] == "Body %"
