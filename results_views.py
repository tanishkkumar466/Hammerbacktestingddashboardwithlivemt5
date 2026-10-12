"""
Results screen helpers without Qt: metric names, saved show/hide + order lists,
the run's parameter snapshot (run_parameters.json) and Compare differences.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

PARAMS_FILE = "run_parameters.json"

# Columns of every metrics table (summary_*.csv) after group / exit_model, in engine order.
METRIC_KEYS = [
    "total_signals", "total_trades", "skipped_overlap", "still_open", "wins", "losses",
    "win_rate_pct", "gross_profit", "gross_loss", "net_pnl", "avg_win_usd", "avg_loss_usd",
    "avg_trade_usd", "largest_win_usd", "largest_loss_usd", "gap_past_sl_losses",
    "trades_where_models_differ", "profit_factor", "expectancy_usd", "payoff_ratio",
    "avg_rr_achieved", "avg_bars_held_win", "avg_bars_held_loss", "max_drawdown_usd",
    "max_drawdown_pct", "max_consecutive_wins", "max_consecutive_losses", "sharpe_ratio",
    "sortino_ratio", "starting_capital", "ending_capital", "total_return_pct",
]
TABLE_ID_COLUMNS = ("group", "exit_model")

# Metrics sub-tabs of Results → Metrics, in default order.
METRIC_TAB_NAMES = [
    "Overall", "By Timeframe", "By Direction", "By Session", "By Market", "By Year", "By Month",
]

# Panels above the metrics that can be hidden: key → label.
METRIC_PANELS = [
    ("params", "Run details & strategy parameters"),
    ("color_key", "Color key / how to read the tables"),
    ("buy_sell", "BUY vs SELL summary card"),
]

# Run history DB column (Backtest_Results) → label, in Compare / History order.
DB_METRIC_LABELS = [
    ("NetProfit", "Net PnL"),
    ("WinRatePercent", "Win Rate %"),
    ("ProfitFactor", "Profit Factor"),
    ("TotalTrades", "Total Trades"),
    ("MaxDrawdownPercent", "Max Drawdown %"),
    ("MaxDrawdownUsd", "Max Drawdown $"),
    ("TotalReturnPct", "Total Return %"),
    ("TotalSignals", "Total Signals"),
    ("SkippedOverlap", "Skipped Overlap"),
    ("StillOpen", "Still Open"),
    ("Wins", "Wins"),
    ("Losses", "Losses"),
    ("GrossProfit", "Gross Profit"),
    ("GrossLoss", "Gross Loss"),
    ("AvgWin", "Avg Win $"),
    ("AvgLoss", "Avg Loss $"),
    ("AvgTradeUsd", "Avg Trade $"),
    ("LargestWinUsd", "Largest Win $"),
    ("LargestLossUsd", "Largest Loss $"),
    ("ExpectedPayoff", "Expectancy $"),
    ("PayoffRatio", "Payoff Ratio"),
    ("AvgRRAchieved", "Avg RR Achieved"),
    ("AvgBarsHeldWin", "Avg Bars Held (Win)"),
    ("AvgBarsHeldLoss", "Avg Bars Held (Loss)"),
    ("MaxConsecutiveWins", "Max Consecutive Wins"),
    ("MaxConsecutiveLosses", "Max Consecutive Losses"),
    ("SharpeRatio", "Trade P/L Sharpe Ratio"),
    ("SortinoRatio", "Trade P/L Sortino Ratio"),
    ("RecoveryFactor", "Recovery Factor"),
    ("StartingCapital", "Starting Capital"),
    ("EndingCapital", "Ending Capital"),
    ("Verdict", "Verdict"),
]
DB_METRIC_KEYS = [k for k, _ in DB_METRIC_LABELS]
DB_METRIC_LABEL = dict(DB_METRIC_LABELS)
COMPARE_DEFAULT_METRICS = [
    "NetProfit", "WinRatePercent", "ProfitFactor", "TotalTrades", "MaxDrawdownPercent",
    "TotalReturnPct", "ExpectedPayoff", "AvgWin", "AvgLoss", "SkippedOverlap",
]


# Results → History: metrics per exit model (column key suffix, DB ExitModel, header tag).
HISTORY_EXIT_MODELS = [("WC", "worst_case", "WC"), ("CB", "candle_bias", "Bias"), ("BC", "best_case", "BC")]
PERCENT_METRICS = {"WinRatePercent", "MaxDrawdownPercent", "TotalReturnPct"}
COUNT_METRICS = {"TotalTrades", "TotalSignals", "SkippedOverlap", "StillOpen", "Wins", "Losses",
                 "MaxConsecutiveWins", "MaxConsecutiveLosses"}
PARAM_COLUMN_PREFIX = "P:"


def history_metric_columns() -> List[tuple]:
    """[(key, header)] — every DB metric for Worst / Bias / Best, grouped by metric."""
    return [(f"{key}_{suffix}", f"{label} ({tag})")
            for key, label in DB_METRIC_LABELS
            for suffix, _model, tag in HISTORY_EXIT_MODELS]


def history_param_columns(param_rows_per_run: Iterable[List[Dict[str, str]]]) -> List[tuple]:
    """[(P:key, header)] for every parameter seen in any run, first-seen order."""
    seen: Dict[str, Dict[str, str]] = {}
    for rows in param_rows_per_run:
        for r in rows or []:
            k = r.get("key")
            if k and k not in seen:
                seen[k] = r
    dupes = duplicate_labels(seen.values())
    return [(PARAM_COLUMN_PREFIX + k, param_header(r, dupes)) for k, r in seen.items()]


def format_history_metric(metric_key: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    num = as_number(value)
    if num is None:
        return str(value)
    if metric_key in COUNT_METRICS:
        return f"{int(round(num))}"
    if metric_key in PERCENT_METRICS:
        return f"{num:.2f}%"
    return f"{num:,.2f}"


def metric_label(key: str) -> str:
    """Same wording the metrics tables have always used (net_pnl → Net Pnl)."""
    return key.replace("_", " ").title()


def split_setting(raw: Any) -> List[str]:
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def ordered_visible(all_keys: Sequence[str], saved_order: Iterable[str],
                    hidden: Iterable[str] = ()) -> List[str]:
    """
    Keys to show, in the saved order. Keys the saved order does not know yet (new
    metrics / columns) keep their default place after their default predecessor.
    """
    all_list = list(dict.fromkeys(all_keys))
    known = set(all_list)
    order = [k for k in dict.fromkeys(saved_order) if k in known]
    for i, key in enumerate(all_list):
        if key in order:
            continue
        prev = next((all_list[j] for j in range(i - 1, -1, -1) if all_list[j] in order), None)
        order.insert(order.index(prev) + 1 if prev is not None else 0, key)
    hide = set(hidden)
    return [k for k in order if k not in hide]


def full_order(all_keys: Sequence[str], saved_order: Iterable[str]) -> List[str]:
    """Every key (shown or hidden) in the saved order — for the arrange dialogs."""
    return ordered_visible(all_keys, saved_order, ())


# ---------------------------------------------------------------- run parameter snapshot

def param_row(section: str, label: str, value: Any, key: str = "") -> Dict[str, str]:
    return {"section": str(section), "label": str(label), "value": format_value(value),
            "key": str(key or f"{section}|{label}")}


def format_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, (list, tuple)):
        return ", ".join(format_value(v) for v in value)
    if hasattr(value, "value") and not isinstance(value, str):
        return str(value.value)
    return str(value)


def write_run_parameters(output_dir: str, rows: List[Dict[str, str]], extra: Optional[dict] = None) -> str:
    path = os.path.join(output_dir, PARAMS_FILE)
    payload = {"version": 1, "created": datetime.now().isoformat(timespec="seconds"), "rows": rows}
    if extra:
        payload.update(extra)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def load_run_parameters(output_dir: str) -> List[Dict[str, str]]:
    if not output_dir:
        return []
    try:
        with open(os.path.join(output_dir, PARAMS_FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    rows = data.get("rows") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def load_run_summary(output_dir: str) -> List[List[str]]:
    """[[label, value], …] short summary saved with the run ([] for older runs)."""
    if not output_dir:
        return []
    try:
        with open(os.path.join(output_dir, PARAMS_FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    rows = data.get("summary") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [[str(r[0]), str(r[1])] for r in rows if isinstance(r, (list, tuple)) and len(r) == 2]


def rows_from_json(raw: Any) -> List[Dict[str, str]]:
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def group_by_section(rows: List[Dict[str, str]]) -> List[tuple]:
    """[(section, [rows…]), …] keeping first-seen section order."""
    out: Dict[str, List[Dict[str, str]]] = {}
    for r in rows:
        out.setdefault(r.get("section", ""), []).append(r)
    return list(out.items())


def param_header(row: Dict[str, str], duplicate_labels: set) -> str:
    """History / Compare header for one parameter; section added when the label repeats."""
    label = row.get("label", "")
    if label in duplicate_labels:
        return f"{label} ({row.get('section', '')})"
    return label


def duplicate_labels(rows: Iterable[Dict[str, str]]) -> set:
    seen: Dict[str, set] = {}
    for r in rows:
        seen.setdefault(r.get("label", ""), set()).add(r.get("key", ""))
    return {label for label, keys in seen.items() if len(keys) > 1}


# ---------------------------------------------------------------- compare

def as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def format_metric(key: str, value: Any) -> str:
    if value is None or value == "":
        return "—"
    num = as_number(value)
    if num is None:
        return str(value)
    if key in ("TotalTrades", "TotalSignals", "SkippedOverlap", "StillOpen", "Wins", "Losses",
               "MaxConsecutiveWins", "MaxConsecutiveLosses"):
        return f"{int(round(num))}"
    return f"{num:,.2f}"


def difference(key: str, a: Any, b: Any) -> str:
    """B − A for numbers ('' when either side is missing or not a number)."""
    na, nb = as_number(a), as_number(b)
    if na is None or nb is None:
        return ""
    d = nb - na
    if key in ("TotalTrades", "TotalSignals", "SkippedOverlap", "StillOpen", "Wins", "Losses",
               "MaxConsecutiveWins", "MaxConsecutiveLosses"):
        return f"{int(round(d)):+d}"
    return f"{d:+,.2f}"


def parameter_diff_rows(rows_a: List[Dict[str, str]], rows_b: List[Dict[str, str]]) -> List[dict]:
    """One row per parameter key in either run: section, label, a, b, differs."""
    by_a = {r.get("key"): r for r in rows_a}
    by_b = {r.get("key"): r for r in rows_b}
    keys = list(dict.fromkeys([r.get("key") for r in rows_a] + [r.get("key") for r in rows_b]))
    out = []
    for k in keys:
        ra, rb = by_a.get(k), by_b.get(k)
        ref = ra or rb or {}
        va = ra.get("value", "") if ra else "—"
        vb = rb.get("value", "") if rb else "—"
        out.append({"section": ref.get("section", ""), "label": ref.get("label", ""),
                    "a": va, "b": vb, "differs": va != vb})
    return out
