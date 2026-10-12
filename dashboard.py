"""
dashboard_qt.py
================
PySide6 (Qt) version of the Hammer Candle Backtest Dashboard.

WHY THIS FILE EXISTS / RELATIONSHIP TO dashboard.py
------------------------------------------------------
This is a GUI FRAMEWORK MIGRATION, not a functional change. The client
asked for a horizontal-tabbed layout and a more modern, "finished" look
than Tkinter can give -- Qt (via PySide6) is the standard choice for
that in Python. Every backend call in this file is IDENTICAL to
dashboard.py: same logic.StrategyConfig / backtest.BacktestConfig
construction, same backtest.run_backtest_and_export() call, same
plotting.generate_all_plots() / generate_yearly_summary() calls. Nothing
in logic.py, backtest.py, or plotting.py changes or needs to change.

WHY PYSIDE6 AND NOT PYQT6
----------------------------
Same Qt API either way. PySide6 is Qt's own official binding under the
LGPL license, which is the legally cleaner choice for a closed-source
app you're packaging into an exe and delivering to a client. PyQt6 has
the same functionality but a stricter commercial licensing requirement
for closed-source distribution.

LAYOUT CHANGE FROM dashboard.py (per client request: "horizontal not
vertical")
--------------------------------------------------------------------------
The old Tkinter version stacked parameter sections top-to-bottom in one
tall scrolling column (Candle Body, then Candle Wicks, then Direction
Rules, etc. -- all vertical). This version uses a QTabWidget with
HORIZONTAL TABS across the top of the parameter panel -- Body / Wicks /
Direction / Entry & Stop Loss / Timeframes / Run Settings each
get their own tab, selected left-to-right, instead of one long scroll.
The candle preview + tolerance preview keep their own dedicated panel
(center of the window), same idea as before, always visible regardless
of which parameter tab is active.

WHAT STAYS EXACTLY THE SAME
------------------------------
- Every field, every default value, every dataclass mapping
- The live candle preview (redraws on every relevant field change)
- The tolerance boundary preview (loosest/tightest valid shapes)
- Threaded backtest execution (no GUI freeze)
- Path anchoring (data/output/plots resolve next to the exe, not CWD)
- The "Overall" metrics vertical layout (metric=row, exit_model=column)
- Click-to-zoom on chart thumbnails
- Friendly errors for missing data folder / missing symbol

REQUIREMENTS
--------------
    pip install PySide6 matplotlib polars numpy pillow openpyxl
"""

import dataclasses
import hashlib
import itertools
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import threading
import traceback
from datetime import datetime, timezone
from enum import Enum
from html import escape as html_escape
from typing import Any, Dict, List, Optional, Tuple, Set

from PySide6.QtCore import Qt, Signal, QObject, QTimer, QDir, QPoint, QPointF, QSettings, QRectF, QUrl, QThread, QTime
from PySide6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPixmap, QPolygonF, QImage, QAction, QKeySequence,
    QLinearGradient, QRadialGradient, QPainterPath, QFontMetrics, QIcon, QDesktopServices,
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QCheckBox, QComboBox, QPushButton, QTabWidget,
    QScrollArea, QGroupBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QProgressBar, QMessageBox, QFrame, QDialog, QSizePolicy,
    QDockWidget, QInputDialog, QPlainTextEdit, QFormLayout,
    QAbstractItemView, QDialogButtonBox, QButtonGroup, QColorDialog, QRadioButton,
    QFileDialog, QTimeEdit, QTextBrowser, QToolButton, QToolTip,
    QStackedWidget, QSpinBox, QListWidget, QListWidgetItem, QTabBar, QSplitter,
)

import logic
import doji_logic
import hammer_context_logic
import backtest
# plotting + polars are heavy (matplotlib/polars). Load lazily when plots / ledger sort run.
import sessions
from indicators.config import (
    IndicatorCombineMode,
    IndicatorStackConfig,
    MACDConfig,
    RollingVWAPConfig,
    RSIConfig,
    SuperTrendConfig,
    VWAPConfig,
)
from indicators import macd as macd_ind
from indicators.registry import INDICATOR_REGISTRY, INDICATOR_COMBINE_HELP, INDICATOR_FILTER_LOGIC_FILE
import live as live_trading
from notification import TelegramTestWorker
from notification.manager import NotificationManager
from notification.store import (
    default_bots_path,
    load_bots,
    migrate_legacy_single_bot,
    save_bots,
    bot_from_dict,
)
from API.accounts import (
    KIND_HEADLESS,
    ApiAccount,
    ApiAccountStore,
    load_accounts as load_api_accounts,
    save_accounts as save_api_accounts,
)
from API.bindings import (
    BindingStore,
    StrategyBinding,
    load_bindings as load_api_bindings,
    save_bindings as save_api_bindings,
)
from API.fleet import DEFAULT_STAGGER_MS, FleetClient, build_fleet_plan_from_stores
from API.algo_desk import start_api_trading_parallel, stop_api_trading
from API.engine_process import EngineProcess
from API.paths import prepare_portable_terminal
from API.preset_meta import enabled_timeframes_from_preset, read_preset_file
from API.runtime import shared_live_settings_from
from API.service import HeadlessEngineClient, build_connect_payload, discover_mt5_path_windows

try:
    from shiboken6 import isValid as _qt_widget_valid
except ImportError:
    def _qt_widget_valid(_w) -> bool:  # type: ignore[misc]
        return True
import fetch as data_fetcher
import data_paths
from broker import BrokerCredentials, MT5Broker
from live_journal import (
    append_log_file,
    append_session_log,
    app_live_log_path,
    app_logs_dir,
    live_journal_dir,
    session_log_path,
    slot_journal_dir,
)
import live_accounts
from live_account_ipc import AccountWorkerHandle, apply_worker_event
import live_history
from live_history_view import LiveHistoryDialog
import run_manifest
import session_state
import field_checks
import results_views
import trade_explain
from arrange_dialog import ArrangeDialog, ArrangeList


# ============================================================================
# PATH ANCHORING -- identical logic to dashboard.py, required for
# PyInstaller packaging so data/output/plots resolve next to the exe
# regardless of the launch working directory.
# ============================================================================
def get_app_dir() -> str:
    try:
        from update.paths import install_root

        return install_root()
    except Exception:
        if getattr(sys, "frozen", False):
            return os.path.dirname(sys.executable)
        return os.path.dirname(os.path.abspath(__file__))


def get_asset_path(filename: str) -> str:
    """
    Resolves a bundled, fixed application asset (like the app icon) --
    NOT the same as get_app_dir(). get_app_dir() points at user-editable
    folders that live beside the exe (data/output/plots, meant to be
    added or changed by whoever runs the app). This instead resolves
    files that were baked into the build itself: in a normal Python run
    that's just next to this script; in a PyInstaller --onefile exe,
    bundled data is unpacked to a temp folder exposed as sys._MEIPASS.
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, filename)


APP_DIR = get_app_dir()
DOCK_LAYOUT_VERSION = 9  # API Accounts dock tabbed with Live / Results / Parameters
DEFAULT_DATA_DIR = os.path.join(APP_DIR, "data")
DEFAULT_OUTPUT_DIR = os.path.join(APP_DIR, "output")
PRESETS_DIR = os.path.join(APP_DIR, "presets")
DEFAULT_PLOTS_DIR = os.path.join(APP_DIR, "plots")
RUN_DATABASE_PATH = os.path.join(APP_DIR, "run_history.db")
# Live trading text logs + trade CSVs (safe to delete logs/ anytime)
LOGS_DIR = app_logs_dir(APP_DIR)
LIVE_JOURNAL_DIR = live_journal_dir(APP_DIR)
# Account desk config stays under output/ so clearing logs does not wipe accounts
LIVE_DESK_PATH = os.path.join(DEFAULT_OUTPUT_DIR, "live", "live_desk.json")
NOTIFICATION_BOTS_PATH = default_bots_path(APP_DIR)
APP_LIVE_LOG_PATH = app_live_log_path(APP_DIR)
API_ACCOUNTS_PATH = os.path.join(APP_DIR, "API", "accounts.json")
API_BINDINGS_PATH = os.path.join(APP_DIR, "API", "bindings.json")

LIVE_ORDER_MODES = (
    ("market", "Market — instant at ask/bid"),
    ("limit_entry", "Limit — at strategy entry price"),
    ("limit_offset", "Limit — entry price ± offset (points)"),
)


# ============================================================================
# RUN HISTORY DATABASE
# ----------------------------------------------------------------------------
# A local SQLite file (run_history.db, sitting next to the exe like
# data/output/plots) recording every backtest that's actually been run.
# Modeled on the same idea as the client's Strategy Configurator
# workbook: one row per unique parameter combination (a "param set"),
# linked to the metrics that combination produced.
#
# DEDUPLICATION: every time a backtest finishes, its full configuration
# (everything except the always-different output folder / run name) is
# hashed. If that exact hash has already been saved, nothing new is
# written -- same parameters + same data means nothing changed, so
# there's nothing new to record. A different hash (any parameter
# changed) always gets its own row. This is a straight SQLite table,
# not a change to logic.py/backtest.py -- the backend's output is only
# ever read here, never altered.
# ============================================================================
def _to_jsonable(obj):
    """Recursively converts config objects (dataclasses, enums, dicts,
    nested objects) into plain JSON-safe Python values, without needing
    to know their exact types in advance."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(v) for v in obj]
    if hasattr(obj, "__dict__"):
        return {k: _to_jsonable(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def _config_to_dict(backtest_config) -> dict:
    d = _to_jsonable(backtest_config)
    if isinstance(d, dict):
        # Always different between runs, and not actually part of "the
        # parameters" -- excluded so identical settings still hash the same.
        d.pop("output_root", None)
        d.pop("run_name", None)
    return d if isinstance(d, dict) else {}


def _compute_param_hash(backtest_config) -> str:
    canonical = json.dumps(_config_to_dict(backtest_config), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Config keys added after older History runs were saved. A run saved before a feature existed
# was hashed without its keys; with the feature switched off the engine behaves as before it existed.
LATER_CONFIG_FEATURES = ("Custom context", "Actual buffer", "Min SL", "MACD")


def _drop_feature_keys(cd: dict, feature: str) -> bool:
    """Remove one later feature's keys from a config dict in place; False when it is switched on."""
    sc = cd.get("strategy_config") or {}
    if feature == "Custom context":
        if str(sc.get("context_mode", "standard")) != "standard":
            return False
        for k in [k for k in sc if k == "context_mode" or k.startswith(("buy_ctx_", "sell_ctx_"))]:
            sc.pop(k)
    elif feature == "Actual buffer":
        if sc.get("actual_buffer") or sc.get("inverted_actual_buffer"):
            return False
        sc.pop("actual_buffer", None)
        sc.pop("inverted_actual_buffer", None)
    elif feature == "Min SL":
        tfs = [v for v in (sc.get("timeframe_settings") or {}).values() if isinstance(v, dict)]
        if any(float(v.get("min_sl_usd") or 0) for v in tfs):
            return False
        for v in tfs:
            v.pop("min_sl_usd", None)
    elif feature == "MACD":
        stack = cd.get("indicator_stack") or {}
        if (stack.get("macd") or {}).get("enabled"):
            return False
        stack.pop("macd", None)
    return True


def _param_hash_match(backtest_config, stored_hash: str) -> Optional[List[str]]:
    """[] when the config hashes to stored_hash; the later features (all switched off) that had
    to be left out to match a run saved before they existed; None when it does not match."""
    base = json.loads(json.dumps(_config_to_dict(backtest_config), default=str))
    for n in range(len(LATER_CONFIG_FEATURES) + 1):
        for combo in itertools.combinations(LATER_CONFIG_FEATURES, n):
            cd = json.loads(json.dumps(base))
            if not all(_drop_feature_keys(cd, f) for f in combo):
                continue
            canonical = json.dumps(cd, sort_keys=True, default=str)
            if hashlib.sha256(canonical.encode("utf-8")).hexdigest() == stored_hash:
                return list(combo)
    return None


def _same_metric(a, b) -> bool:
    def num(v):
        if isinstance(v, bool) or v is None or v == "":
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if f != f else f
    fa, fb = num(a), num(b)
    if fa is not None and fb is not None:
        return abs(fa - fb) <= 1e-6 * max(1.0, abs(fa), abs(fb))
    blank = lambda v: v is None or v == "" or (isinstance(v, float) and v != v)
    if blank(a) and blank(b):
        return True
    return str(a) == str(b)


def _history_results_diff(saved: Dict[str, dict], tables) -> List[str]:
    """Metrics that differ between a saved History result ({exit_model: metrics}) and a
    fresh run's tables — [] when every metric of every exit model is identical."""
    fresh = {
        str(r.get("exit_model", "")): _metrics_from_row(r)
        for r in _rows_from_metrics_table((tables or {}).get("overall"))
    }
    out: List[str] = []
    for model in sorted(set(saved) | set(fresh)):
        a, b = saved.get(model), fresh.get(model)
        if a is None or b is None:
            out.append(f"{model}: {'not in this run' if b is None else 'not in the saved run'}")
            continue
        for col in BACKTEST_RESULT_METRIC_COLUMNS:
            if not _same_metric(a.get(col), b.get(col)):
                out.append(f"{model} {col}: saved {a.get(col)} · now {b.get(col)}")
    return out


def _is_run_files_dir(path: str) -> bool:
    """Only folders the app makes per run: output/dashboard_run_* and plots/dashboard_run_*."""
    if not path:
        return False
    real = os.path.realpath(path)
    roots = {os.path.realpath(DEFAULT_OUTPUT_DIR), os.path.realpath(DEFAULT_PLOTS_DIR)}
    return os.path.basename(real).startswith("dashboard_run_") and os.path.dirname(real) in roots


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path or ""):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _mb(n: int) -> str:
    return f"{n / 1e6:,.1f} MB"


def _rows_from_metrics_table(df):
    """Best-effort conversion of a metrics table (polars or pandas
    DataFrame) to a list of plain dicts, without hard-depending on
    either library."""
    if df is None:
        return []
    for method_name in ("to_dicts", "to_dict"):
        method = getattr(df, method_name, None)
        if method is None:
            continue
        try:
            result = method() if method_name == "to_dicts" else method("records")
            if isinstance(result, list):
                return result
        except Exception:
            continue
    return []


def _migrate_table_columns(conn, table: str, column_defs: dict) -> None:
    """Add missing columns on existing SQLite databases (safe re-run)."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col, sql_type in column_defs.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}")


def _metrics_verdict(profit_factor, net_pnl) -> str:
    if profit_factor is not None and net_pnl is not None:
        return "Promising" if (profit_factor > 1.2 and net_pnl > 0) else "Rejected"
    return "Not yet tested"


def _metrics_from_row(row_dict: dict) -> dict:
    """Map backtest summary row (snake_case) to DB column names."""
    if not row_dict:
        return {}
    wins = row_dict.get("wins")
    losses = row_dict.get("losses")
    total_trades = row_dict.get("total_trades")
    if total_trades is None and (wins is not None or losses is not None):
        total_trades = (wins or 0) + (losses or 0)
    net_pnl = row_dict.get("net_pnl")
    max_dd_usd = row_dict.get("max_drawdown_usd")
    profit_factor = row_dict.get("profit_factor")
    recovery_factor = (net_pnl / max_dd_usd) if (net_pnl is not None and max_dd_usd) else None
    return {
        "TotalSignals": row_dict.get("total_signals"),
        "TotalTrades": total_trades,
        "SkippedOverlap": row_dict.get("skipped_overlap"),
        "StillOpen": row_dict.get("still_open"),
        "Wins": wins,
        "Losses": losses,
        "WinRatePercent": row_dict.get("win_rate_pct"),
        "GrossProfit": row_dict.get("gross_profit"),
        "GrossLoss": row_dict.get("gross_loss"),
        "NetProfit": net_pnl,
        "AvgWin": row_dict.get("avg_win_usd"),
        "AvgLoss": row_dict.get("avg_loss_usd"),
        "AvgTradeUsd": row_dict.get("avg_trade_usd"),
        "LargestWinUsd": row_dict.get("largest_win_usd"),
        "LargestLossUsd": row_dict.get("largest_loss_usd"),
        "ProfitFactor": profit_factor,
        "ExpectedPayoff": row_dict.get("expectancy_usd"),
        "PayoffRatio": row_dict.get("payoff_ratio"),
        "AvgRRAchieved": row_dict.get("avg_rr_achieved"),
        "AvgBarsHeldWin": row_dict.get("avg_bars_held_win"),
        "AvgBarsHeldLoss": row_dict.get("avg_bars_held_loss"),
        "MaxDrawdownUsd": max_dd_usd,
        "MaxDrawdownPercent": row_dict.get("max_drawdown_pct"),
        "MaxConsecutiveWins": row_dict.get("max_consecutive_wins"),
        "MaxConsecutiveLosses": row_dict.get("max_consecutive_losses"),
        "SharpeRatio": row_dict.get("sharpe_ratio"),
        "SortinoRatio": row_dict.get("sortino_ratio"),
        "StartingCapital": row_dict.get("starting_capital"),
        "EndingCapital": row_dict.get("ending_capital"),
        "TotalReturnPct": row_dict.get("total_return_pct"),
        "RecoveryFactor": recovery_factor,
        "Verdict": _metrics_verdict(profit_factor, net_pnl),
    }


BACKTEST_RESULT_METRIC_COLUMNS = [
    "TotalSignals", "TotalTrades", "SkippedOverlap", "StillOpen", "Wins", "Losses",
    "WinRatePercent", "GrossProfit", "GrossLoss", "NetProfit", "AvgWin", "AvgLoss",
    "AvgTradeUsd", "LargestWinUsd", "LargestLossUsd", "ProfitFactor", "ExpectedPayoff",
    "PayoffRatio", "AvgRRAchieved", "AvgBarsHeldWin", "AvgBarsHeldLoss",
    "MaxDrawdownUsd", "MaxDrawdownPercent", "MaxConsecutiveWins", "MaxConsecutiveLosses",
    "SharpeRatio", "SortinoRatio", "StartingCapital", "EndingCapital", "TotalReturnPct",
    "RecoveryFactor", "Verdict",
]

METRICS_BREAKDOWN_SOURCES = (
    ("by_session", "session"),
    ("by_timeframe", "timeframe"),
    ("by_direction", "direction"),
    ("by_year", "year"),
    ("by_month", "month"),
)

# Custom N-minute bars built by resampling on-disk 1min CSVs (Fetch → Convert).
CUSTOM_TIMEFRAME_MINUTES = [2, 4, 6, 8, 12, 20]


class RunDatabase:
    """
    Mirrors the client's Strategy Configurator workbook schema exactly:
    same table names, same column names, in the same order. Populated
    with real values wherever this app has a genuine equivalent to an
    MT4/MT5 Expert Advisor field; left NULL wherever it doesn't (e.g.
    MagicNumber, GridStepPoints, IndicatorFast_Period -- none of that
    exists in a candlestick-pattern backtester).

    Three things are appended AFTER the original columns, because the
    original schema has no column at all for them and literally cannot
    represent this app's data without them:
      - Strategies_Master: ParamHash (dedup key) + Hammer shape parameters
        + PatternType, SlMode, lookback, overlap, date range, etc.
      - Backtest_Results: ExitModel + full metrics (gross PnL, streaks,
        Sharpe/Sortino, return %, skipped overlap, …).
      - Backtest_Metrics_Breakdown: per-session / timeframe / direction /
        year / month rows (same metrics, for deeper analysis).
    Nothing in the original column set is renamed, reordered, or removed.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._ensure_schema()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _ensure_schema(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS Strategies_Master (
                    StrategyID INTEGER PRIMARY KEY AUTOINCREMENT,
                    StrategyName TEXT,
                    StrategyType TEXT,
                    Symbol TEXT,
                    Timeframe TEXT,
                    TradingStartHour TEXT,
                    TradingStopHour TEXT,
                    TradeDaysAllowed TEXT,
                    NewsFilterMinutes REAL,
                    MaxSpreadPoints REAL,
                    EntrySignalType TEXT,
                    IndicatorFast_Period REAL,
                    IndicatorSlow_Period REAL,
                    IndicatorAppliedPrice TEXT,
                    EntryTriggerCondition TEXT,
                    ConfirmationFilter TEXT,
                    TradeDirection TEXT,
                    StopLossMode TEXT,
                    StopLossValue REAL,
                    TakeProfitMode TEXT,
                    TakeProfitValue REAL,
                    RiskRewardRatio REAL,
                    TrailingStopEnabled TEXT,
                    TrailingStopDistance REAL,
                    TrailingStopStep REAL,
                    BreakEvenTriggerPips REAL,
                    PositionSizingMethod TEXT,
                    RiskPercentPerTrade REAL,
                    FixedLotSize REAL,
                    MaxOpenPositions REAL,
                    MaxDailyLossPercent REAL,
                    MagicNumber REAL,
                    MaxSlippagePoints REAL,
                    OrderType TEXT,
                    GridStepPoints REAL,
                    GridMaxLevels REAL,
                    Status TEXT,
                    Notes TEXT,
                    ParamHash TEXT UNIQUE NOT NULL,
                    BodyPct REAL,
                    DominantWickPct REAL,
                    SmallWickPct REAL,
                    WickSide TEXT,
                    BodyTolerance REAL,
                    DominantWickTolerance REAL,
                    SmallWickTolerance REAL,
                    TimeframesTested TEXT,
                    CreatedAt TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS Lookup_Lists (
                    StrategyType TEXT, Timeframe TEXT, EntrySignalType TEXT,
                    IndicatorAppliedPrice TEXT, TradeDirection TEXT, StopLossMode TEXT,
                    TakeProfitMode TEXT, PositionSizingMethod TEXT, OrderType TEXT,
                    Status TEXT, TrailingStopEnabled TEXT
                );

                CREATE TABLE IF NOT EXISTS Tester_Config (
                    StrategyID INTEGER NOT NULL REFERENCES Strategies_Master(StrategyID),
                    TestSymbol TEXT,
                    TestTimeframe TEXT,
                    DateFrom TEXT,
                    DateTo TEXT,
                    ModelingMethod TEXT,
                    SpreadSetting TEXT,
                    CustomSpreadPoints REAL,
                    InitialDeposit REAL,
                    AccountCurrency TEXT,
                    Leverage TEXT,
                    OptimizationEnabled TEXT,
                    VisualMode TEXT,
                    ExecutionDelayMs REAL
                );

                CREATE TABLE IF NOT EXISTS Optimization_Ranges (
                    StrategyID INTEGER NOT NULL REFERENCES Strategies_Master(StrategyID),
                    ParameterName TEXT,
                    MinValue REAL,
                    MaxValue REAL,
                    StepValue REAL,
                    OptimizationCriterion TEXT
                );

                CREATE TABLE IF NOT EXISTS Backtest_Results (
                    StrategyID INTEGER NOT NULL REFERENCES Strategies_Master(StrategyID),
                    TestDate TEXT,
                    NetProfit REAL,
                    ProfitFactor REAL,
                    ExpectedPayoff REAL,
                    MaxDrawdownPercent REAL,
                    WinRatePercent REAL,
                    TotalTrades REAL,
                    AvgWin REAL,
                    AvgLoss REAL,
                    SharpeRatio REAL,
                    RecoveryFactor REAL,
                    Verdict TEXT,
                    ExitModel TEXT,
                    OutputDir TEXT,
                    PlotsDir TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_param_hash ON Strategies_Master(ParamHash);
                CREATE INDEX IF NOT EXISTS idx_tester_strategy ON Tester_Config(StrategyID);
                CREATE INDEX IF NOT EXISTS idx_results_strategy ON Backtest_Results(StrategyID);

                CREATE TABLE IF NOT EXISTS Backtest_Metrics_Breakdown (
                    BreakdownID INTEGER PRIMARY KEY AUTOINCREMENT,
                    StrategyID INTEGER NOT NULL REFERENCES Strategies_Master(StrategyID),
                    TestDate TEXT NOT NULL,
                    ExitModel TEXT NOT NULL,
                    BreakdownType TEXT NOT NULL,
                    GroupName TEXT NOT NULL,
                    TotalSignals REAL,
                    TotalTrades REAL,
                    SkippedOverlap REAL,
                    StillOpen REAL,
                    Wins REAL,
                    Losses REAL,
                    WinRatePercent REAL,
                    GrossProfit REAL,
                    GrossLoss REAL,
                    NetProfit REAL,
                    AvgWin REAL,
                    AvgLoss REAL,
                    AvgTradeUsd REAL,
                    LargestWinUsd REAL,
                    LargestLossUsd REAL,
                    ProfitFactor REAL,
                    ExpectedPayoff REAL,
                    PayoffRatio REAL,
                    AvgRRAchieved REAL,
                    AvgBarsHeldWin REAL,
                    AvgBarsHeldLoss REAL,
                    MaxDrawdownUsd REAL,
                    MaxDrawdownPercent REAL,
                    MaxConsecutiveWins REAL,
                    MaxConsecutiveLosses REAL,
                    SharpeRatio REAL,
                    SortinoRatio REAL,
                    StartingCapital REAL,
                    EndingCapital REAL,
                    TotalReturnPct REAL,
                    RecoveryFactor REAL,
                    Verdict TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_breakdown_strategy
                    ON Backtest_Metrics_Breakdown(StrategyID);
                CREATE INDEX IF NOT EXISTS idx_breakdown_type
                    ON Backtest_Metrics_Breakdown(StrategyID, BreakdownType, ExitModel);
            """)
            _migrate_table_columns(conn, "Strategies_Master", {
                "PatternType": "TEXT",
                "SlMode": "TEXT",
                "SlFixedDistance": "REAL",
                "LookbackCandles": "REAL",
                "AllowOverlappingTrades": "TEXT",
                "FixedRiskUsd": "REAL",
                "DateRangeStart": "TEXT",
                "DateRangeEnd": "TEXT",
                "MarketData": "TEXT",
                # Custom / multi-TF backtests: full RR-SL map + which list was used
                "TimeframeSettingsJson": "TEXT",
                "TfListMode": "TEXT",
                # Results -> Metrics parameter snapshot (run_parameters.json rows)
                "ParamsJson": "TEXT",
                # Full screen settings at Run (Results -> History -> Re-run)
                "PresetJson": "TEXT",
            })
            _migrate_table_columns(conn, "Backtest_Results", {
                col: "REAL" if col not in ("Verdict",) else "TEXT"
                for col in BACKTEST_RESULT_METRIC_COLUMNS
                if col not in (
                    "NetProfit", "ProfitFactor", "ExpectedPayoff", "MaxDrawdownPercent",
                    "WinRatePercent", "TotalTrades", "AvgWin", "AvgLoss", "SharpeRatio",
                    "RecoveryFactor", "Verdict",
                )
            })
            self._seed_lookup_lists(conn)
            self._ensure_custom_timeframe_lookups(conn)

    def _seed_lookup_lists(self, conn):
        """Populates Lookup_Lists with the client's own reference values,
        exactly as in their workbook -- only once, if the table is empty."""
        existing = conn.execute("SELECT COUNT(*) FROM Lookup_Lists").fetchone()[0]
        if existing:
            return
        rows = [
            ("Trend Following", "M1", "MA Crossover", "Close", "Buy Only", "Fixed Pips", "Fixed Pips", "Fixed Lot", "Market", "Draft", "Yes"),
            ("Breakout", "M5", "RSI", "Open", "Sell Only", "ATR-based", "Risk-Reward", "Risk % of Equity", "Limit", "Testing", "No"),
            ("Mean Reversion", "M15", "Breakout", "High", "Both", "Fibonacci-based", "ATR-based", "Risk % of Balance", "Stop", "Active", None),
            ("Range/Grid/Scalping", "M30", "Range Breakout", "Low", None, "Structure-based (Swing High/Low)", "Structure-based", "Martingale", "Stop-Limit", "Paused", None),
            ("News Trading", "H1", "Price Action", "Median", None, None, None, "Anti-Martingale", None, "Retired", None),
            ("Arbitrage", "H4", "Bollinger Bands", "Typical", None, None, None, None, None, None, None),
            (None, "D1", "Custom Indicator", "Weighted", None, None, None, None, None, None, None),
            (None, "W1", "MACD", "Bid", None, None, None, None, None, None, None),
            (None, "MN1", None, "Ask", None, None, None, None, None, None, None),
        ]
        conn.executemany(
            "INSERT INTO Lookup_Lists VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows
        )

    def _ensure_custom_timeframe_lookups(self, conn):
        """Add custom N-minute labels (M2, M4, …) into Lookup_Lists.Timeframe."""
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT Timeframe FROM Lookup_Lists WHERE Timeframe IS NOT NULL"
            ).fetchall()
        }
        extras = []
        for mins in CUSTOM_TIMEFRAME_MINUTES:
            label = f"M{mins}"
            if label not in existing:
                extras.append(
                    (None, label, None, None, None, None, None, None, None, None, None)
                )
        # Also accept folder-style names used by this app (4min, 12min, …)
        for mins in CUSTOM_TIMEFRAME_MINUTES:
            folder = f"{mins}min"
            if folder not in existing:
                extras.append(
                    (None, folder, None, None, None, None, None, None, None, None, None)
                )
        if extras:
            conn.executemany(
                "INSERT INTO Lookup_Lists VALUES (?,?,?,?,?,?,?,?,?,?,?)", extras
            )

    def save_run(self, backtest_config, tables: dict, output_dir: str, plots_dir: str,
                 params_rows: Optional[List[dict]] = None, preset_json: Optional[str] = None):
        """
        Saves this run unless an identical parameter set (ParamHash) has
        already been saved. Returns (strategy_id, was_duplicate, existing_run_info).
        existing_run_info is only set when was_duplicate is True.
        params_rows (the Results parameter table) fill ParamsJson when it is still empty.
        """
        params_json = json.dumps(params_rows, ensure_ascii=False) if params_rows else None
        param_hash = _compute_param_hash(backtest_config)
        config_dict = _config_to_dict(backtest_config)
        now = datetime.now().isoformat(timespec="seconds")

        strategy = config_dict.get("strategy_config") or {}
        pattern_type = config_dict.get("pattern_type", "hammer")
        hammer = strategy.get("hammer_ratios") or {}
        doji = strategy.get("doji_ratios") or {}
        timeframes = list(config_dict.get("timeframes_to_test") or [])
        primary_tf = timeframes[0] if timeframes else None
        timeframe_settings = strategy.get("timeframe_settings") or {}
        # Folder names (4min) vs strategy keys (4m) — resolve both.
        primary_logic = primary_tf
        if primary_tf:
            try:
                from candle_resample import logic_label_for_folder

                primary_logic = logic_label_for_folder(str(primary_tf))
            except Exception:
                primary_logic = primary_tf
        raw_primary_settings = (
            timeframe_settings.get(primary_logic)
            or timeframe_settings.get(primary_tf)
            or {}
        )
        if hasattr(raw_primary_settings, "rr_multiple"):
            primary_rr = raw_primary_settings.rr_multiple
        elif isinstance(raw_primary_settings, dict):
            primary_rr = raw_primary_settings.get("rr_multiple")
        else:
            primary_rr = None

        standard_folders = set(data_fetcher.TIMEFRAMES.keys())
        tf_list_mode = (
            "custom"
            if timeframes and any(str(tf) not in standard_folders for tf in timeframes)
            else "standard"
        )
        try:
            tf_settings_json = json.dumps(timeframe_settings, sort_keys=True, default=str)
        except Exception:
            tf_settings_json = "{}"

        symbol = config_dict.get("symbol")
        buffer_mode = str(strategy.get("buffer_mode") or "")
        stop_loss_value = (strategy.get("sl_buffer_pct") if "PERCENT" in buffer_mode.upper()
                            else strategy.get("sl_buffer_flat"))

        if pattern_type == "doji":
            pattern_label = "Doji"
            entry_signal = "Doji Candle"
            trade_direction = (
                f"Mode={strategy.get('doji_direction_mode')}, "
                f"Fallback={strategy.get('fallback_direction')}"
            )
            body_pct = doji.get("max_body_pct")
            dominant_wick_pct = doji.get("min_upper_wick_pct")
            small_wick_pct = doji.get("min_lower_wick_pct")
            wick_side = strategy.get("doji_style")
            body_tol = doji.get("max_body_tol")
            dominant_wick_tol = doji.get("min_wick_tol")
            small_wick_tol = doji.get("min_wick_tol")
        elif hammer_context_logic.is_context_pattern_type(pattern_type):
            if pattern_type == hammer_context_logic.PATTERN_TYPE_35:
                pattern_label = hammer_context_logic.PATTERN_LABEL_35
                entry_signal = hammer_context_logic.PATTERN_LABEL_35
            else:
                pattern_label = hammer_context_logic.PATTERN_LABEL
                entry_signal = hammer_context_logic.PATTERN_LABEL
            buy = strategy.get("buy_hammer_ratios") or {}
            sell = strategy.get("sell_hammer_ratios") or {}
            try:
                trade_direction = hammer_context_logic.describe_hammer_context_rules(
                    backtest_config.strategy_config
                )
            except Exception:
                trade_direction = (
                    f"BUY lookback={strategy.get('lookback_candles', 5)}; "
                    f"wick buy={strategy.get('buy_require_wick', True)} "
                    f"sell={strategy.get('sell_require_wick', True)}"
                )
            body_pct = buy.get("body_pct")
            dominant_wick_pct = buy.get("dominant_wick_pct")
            small_wick_pct = buy.get("small_wick_pct")
            buy_wick = bool(strategy.get("buy_require_wick", True))
            sell_wick = bool(strategy.get("sell_require_wick", True))
            wick_side = (
                f"BUY wick={'on' if buy_wick else 'off'} / "
                f"SELL wick={'on' if sell_wick else 'off'}"
            )
            body_tol = buy.get("body_tol")
            dominant_wick_tol = buy.get("dominant_wick_tol")
            small_wick_tol = buy.get("small_wick_tol")
            if sell:
                trade_direction += (
                    f" | BUY body {buy.get('body_pct')}% / SELL body {sell.get('body_pct')}%"
                )
        else:
            pattern_label = "Hammer"
            entry_signal = "Hammer Candle"
            trade_direction = logic.describe_hammer_direction_matrix(
                logic.StrategyConfig(
                    classic_green=logic.coerce_trade_action(strategy.get("classic_green", "BUY")),
                    classic_red=logic.coerce_trade_action(strategy.get("classic_red", "SELL")),
                    inverted_green=logic.coerce_trade_action(strategy.get("inverted_green", "BUY")),
                    inverted_red=logic.coerce_trade_action(strategy.get("inverted_red", "SELL")),
                )
            ) if strategy.get("classic_green") is not None else (
                f"Green={strategy.get('green_direction')}, Red={strategy.get('red_direction')}"
            )
            body_pct = hammer.get("body_pct")
            dominant_wick_pct = hammer.get("dominant_wick_pct")
            small_wick_pct = hammer.get("small_wick_pct")
            wick_side = strategy.get("hammer_wick_side")
            body_tol = hammer.get("body_tol")
            dominant_wick_tol = hammer.get("dominant_wick_tol")
            small_wick_tol = hammer.get("small_wick_tol")

        sl_mode = strategy.get("sl_mode") or strategy.get("inverted_sl_mode")
        sl_fixed = strategy.get("sl_fixed_distance") or strategy.get("inverted_sl_fixed_distance")
        lookback = strategy.get("lookback_candles")
        allow_overlap = "Yes" if config_dict.get("allow_overlapping_trades") else "No"
        fixed_risk = config_dict.get("fixed_risk_usd")
        date_start = str(config_dict.get("start_date") or "")
        date_end = str(config_dict.get("end_date") or "")
        market_data = config_dict.get("market_data")
        if hasattr(market_data, "value"):
            market_data = market_data.value
        market_data = str(market_data or "spot")
        stop_loss_mode_col = sl_mode or strategy.get("buffer_mode")

        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT StrategyID FROM Strategies_Master WHERE ParamHash = ?", (param_hash,))
            existing = cur.fetchone()

            if existing is not None:
                strategy_id = existing[0]
                self._fill_params_json(cur, strategy_id, params_json)
                self._fill_preset_json(cur, strategy_id, preset_json)
                cur.execute(
                    "SELECT TestDate FROM Backtest_Results WHERE StrategyID = ? ORDER BY rowid DESC LIMIT 1",
                    (strategy_id,),
                )
                existing_result = cur.fetchone()
                if existing_result is not None:
                    return None, True, {"run_id": strategy_id, "run_timestamp": existing_result[0]}
            else:
                cur.execute(
                    """INSERT INTO Strategies_Master (
                        StrategyName, StrategyType, Symbol, Timeframe, TradingStartHour, TradingStopHour,
                        TradeDaysAllowed, NewsFilterMinutes, MaxSpreadPoints, EntrySignalType,
                        IndicatorFast_Period, IndicatorSlow_Period, IndicatorAppliedPrice,
                        EntryTriggerCondition, ConfirmationFilter, TradeDirection, StopLossMode,
                        StopLossValue, TakeProfitMode, TakeProfitValue, RiskRewardRatio,
                        TrailingStopEnabled, TrailingStopDistance, TrailingStopStep, BreakEvenTriggerPips,
                        PositionSizingMethod, RiskPercentPerTrade, FixedLotSize, MaxOpenPositions,
                        MaxDailyLossPercent, MagicNumber, MaxSlippagePoints, OrderType, GridStepPoints,
                        GridMaxLevels, Status, Notes, ParamHash, BodyPct, DominantWickPct, SmallWickPct,
                        WickSide, BodyTolerance, DominantWickTolerance, SmallWickTolerance,
                        TimeframesTested, PatternType, SlMode, SlFixedDistance, LookbackCandles,
                        AllowOverlappingTrades, FixedRiskUsd, DateRangeStart, DateRangeEnd,
                        MarketData, TimeframeSettingsJson, TfListMode, CreatedAt
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        f"{pattern_label}_{symbol}_{primary_logic or primary_tf}",
                        "Candlestick Pattern", symbol, primary_logic or primary_tf,
                        None, None, None, None, None, entry_signal,
                        None, None, None,
                        strategy.get("entry_rule"), None,
                        trade_direction,
                        stop_loss_mode_col, stop_loss_value, "Risk-Reward", None,
                        primary_rr,
                        "No", None, None, None,
                        config_dict.get("position_sizing_mode"), config_dict.get("risk_pct_of_equity"),
                        config_dict.get("position_size"),
                        1 if not config_dict.get("allow_overlapping_trades") else None,
                        None, None, None, "Market", None, None,
                        "Tested", None, param_hash,
                        body_pct, dominant_wick_pct, small_wick_pct,
                        wick_side, body_tol,
                        dominant_wick_tol, small_wick_tol,
                        ",".join(str(t) for t in timeframes), pattern_type, sl_mode, sl_fixed, lookback,
                        allow_overlap, fixed_risk, date_start, date_end, market_data,
                        tf_settings_json, tf_list_mode, now,
                    ),
                )
                strategy_id = cur.lastrowid
                self._fill_params_json(cur, strategy_id, params_json)
                self._fill_preset_json(cur, strategy_id, preset_json)

                cur.execute(
                    """INSERT INTO Tester_Config (
                        StrategyID, TestSymbol, TestTimeframe, DateFrom, DateTo, ModelingMethod,
                        SpreadSetting, CustomSpreadPoints, InitialDeposit, AccountCurrency, Leverage,
                        OptimizationEnabled, VisualMode, ExecutionDelayMs
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        strategy_id, symbol, ",".join(str(t) for t in timeframes),
                        str(config_dict.get("start_date") or ""), str(config_dict.get("end_date") or ""),
                        None, None, None,
                        config_dict.get("starting_capital"), None, None,
                        "No", "No", None,
                    ),
                )

            # ---- Backtest_Results: one row per exit model, since this
            # engine (unlike a single-result MT4 strategy tester) always
            # produces Best Case / Candle Bias / Worst Case together.
            overall_rows = _rows_from_metrics_table((tables or {}).get("overall"))
            for row_dict in overall_rows:
                self._insert_backtest_result(
                    cur, strategy_id, now, row_dict.get("exit_model", ""),
                    output_dir, plots_dir, row_dict,
                )

            self._insert_metrics_breakdown(cur, strategy_id, now, tables)

            conn.commit()
            return strategy_id, False, None

    @staticmethod
    def _fill_params_json(cur, strategy_id, params_json) -> None:
        if not params_json:
            return
        cur.execute(
            "UPDATE Strategies_Master SET ParamsJson = ? "
            "WHERE StrategyID = ? AND (ParamsJson IS NULL OR ParamsJson = '')",
            (params_json, strategy_id),
        )

    @staticmethod
    def _fill_preset_json(cur, strategy_id, preset_json) -> None:
        if not preset_json:
            return
        cur.execute(
            "UPDATE Strategies_Master SET PresetJson = ? "
            "WHERE StrategyID = ? AND (PresetJson IS NULL OR PresetJson = '')",
            (preset_json, strategy_id),
        )

    def fill_preset_json(self, strategy_id: int, preset_json: Optional[str]) -> None:
        with self._connect() as conn:
            self._fill_preset_json(conn.cursor(), int(strategy_id), preset_json)
            conn.commit()

    def latest_results(self, strategy_id: int) -> Tuple[Dict[str, dict], str, str]:
        """({exit_model: metrics}, OutputDir, PlotsDir) of a run's newest saved result."""
        cols = ", ".join(BACKTEST_RESULT_METRIC_COLUMNS)
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            last = conn.execute(
                "SELECT TestDate FROM Backtest_Results WHERE StrategyID = ? "
                "ORDER BY TestDate DESC, rowid DESC LIMIT 1",
                (int(strategy_id),),
            ).fetchone()
            if last is None:
                return {}, "", ""
            rows = conn.execute(
                f"SELECT ExitModel, OutputDir, PlotsDir, {cols} FROM Backtest_Results "
                "WHERE StrategyID = ? AND TestDate = ? ORDER BY rowid",
                (int(strategy_id), last["TestDate"]),
            ).fetchall()
        saved = {r["ExitModel"]: {c: r[c] for c in BACKTEST_RESULT_METRIC_COLUMNS} for r in rows}
        return saved, rows[0]["OutputDir"] or "", rows[0]["PlotsDir"] or ""

    def result_folders(self) -> List[Tuple[int, str, str]]:
        """Every (StrategyID, OutputDir, PlotsDir) History points at."""
        with self._connect() as conn:
            return [
                (int(sid), out or "", plots or "")
                for sid, out, plots in conn.execute(
                    "SELECT DISTINCT StrategyID, OutputDir, PlotsDir FROM Backtest_Results"
                ).fetchall()
            ]

    def point_results_to(self, strategy_id: int, output_dir: str, plots_dir: str) -> None:
        """A re-run with identical results: the newest saved result now opens these folders."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE Backtest_Results SET OutputDir = ?, PlotsDir = ? WHERE StrategyID = ? AND TestDate = "
                "(SELECT MAX(TestDate) FROM Backtest_Results WHERE StrategyID = ?)",
                (output_dir, plots_dir, int(strategy_id), int(strategy_id)),
            )
            conn.commit()

    def add_results(self, strategy_id: int, tables: dict, output_dir: str, plots_dir: str) -> None:
        """A re-run with the same settings but different results: kept as the run's newest
        result (History shows the newest); the older result rows stay in the database."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.cursor()
            for row_dict in _rows_from_metrics_table((tables or {}).get("overall")):
                self._insert_backtest_result(
                    cur, int(strategy_id), now, row_dict.get("exit_model", ""), output_dir, plots_dir, row_dict,
                )
            self._insert_metrics_breakdown(cur, int(strategy_id), now, tables)
            conn.commit()

    HISTORY_EDITABLE_COLUMNS = ("Notes", "StrategyName")

    def update_strategy_text(self, strategy_id: int, column: str, text: str) -> None:
        """History edits: only the free-text columns (Notes, name) — never parameters or results."""
        if column not in self.HISTORY_EDITABLE_COLUMNS:
            raise ValueError(f"{column} cannot be edited")
        with self._connect() as conn:
            conn.execute(
                f"UPDATE Strategies_Master SET {column} = ? WHERE StrategyID = ?",
                (text, int(strategy_id)),
            )
            conn.commit()

    def _insert_backtest_result(self, cur, strategy_id, test_date, exit_model,
                                output_dir, plots_dir, row_dict):
        metrics = _metrics_from_row(row_dict)
        cols = ["StrategyID", "TestDate", "ExitModel", "OutputDir", "PlotsDir"] + BACKTEST_RESULT_METRIC_COLUMNS
        values = [strategy_id, test_date, exit_model, output_dir, plots_dir]
        values += [metrics.get(c) for c in BACKTEST_RESULT_METRIC_COLUMNS]
        cur.execute(
            f"INSERT INTO Backtest_Results ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            values,
        )

    def _insert_metrics_breakdown(self, cur, strategy_id, test_date, tables):
        for table_key, breakdown_type in METRICS_BREAKDOWN_SOURCES:
            for row_dict in _rows_from_metrics_table((tables or {}).get(table_key)):
                metrics = _metrics_from_row(row_dict)
                cols = (
                    ["StrategyID", "TestDate", "ExitModel", "BreakdownType", "GroupName"]
                    + BACKTEST_RESULT_METRIC_COLUMNS
                )
                values = [
                    strategy_id,
                    test_date,
                    row_dict.get("exit_model", ""),
                    breakdown_type,
                    row_dict.get("group", ""),
                ]
                values += [metrics.get(c) for c in BACKTEST_RESULT_METRIC_COLUMNS]
                cur.execute(
                    f"INSERT INTO Backtest_Metrics_Breakdown ({','.join(cols)}) "
                    f"VALUES ({','.join('?' * len(cols))})",
                    values,
                )

    def fetch_run_history(self):
        metric_selects = ",\n".join(
            f"{alias}.{col} AS {col}_{suffix}"
            for suffix, _model, _tag in results_views.HISTORY_EXIT_MODELS
            for alias in (suffix.lower(),)
            for col in BACKTEST_RESULT_METRIC_COLUMNS
        )
        model_joins = "\n".join(
            f"""LEFT JOIN Backtest_Results {suffix.lower()} ON {suffix.lower()}.rowid = (
                    SELECT rowid FROM Backtest_Results
                    WHERE StrategyID = s.StrategyID AND ExitModel = '{model}'
                    ORDER BY TestDate DESC, rowid DESC LIMIT 1
                )"""
            for suffix, model, _tag in results_views.HISTORY_EXIT_MODELS
            if suffix != "WC"
        )
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(f"""
                SELECT s.*,
                       t.InitialDeposit,
                       {metric_selects},
                       wc.NetProfit AS NetProfitWC,
                       wc.WinRatePercent AS WinRateWC,
                       wc.ProfitFactor AS ProfitFactorWC,
                       wc.TotalTrades AS TotalTradesWC,
                       wc.MaxDrawdownPercent AS MaxDrawdownWC,
                       wc.TotalReturnPct AS TotalReturnWC,
                       COALESCE(wc.OutputDir, cb.OutputDir, bc.OutputDir) AS OutputDir,
                       (SELECT GroupName FROM Backtest_Metrics_Breakdown b
                        WHERE b.StrategyID = s.StrategyID AND b.BreakdownType = 'session'
                              AND b.ExitModel = 'worst_case' AND b.ProfitFactor IS NOT NULL
                        ORDER BY b.ProfitFactor DESC, b.NetProfit DESC LIMIT 1) AS BestSessionWC
                FROM Strategies_Master s
                LEFT JOIN Tester_Config t ON t.StrategyID = s.StrategyID
                LEFT JOIN Backtest_Results wc ON wc.rowid = (
                    SELECT rowid FROM Backtest_Results
                    WHERE StrategyID = s.StrategyID AND ExitModel = 'worst_case'
                    ORDER BY TestDate DESC, rowid DESC
                    LIMIT 1
                )
                {model_joins}
                ORDER BY s.StrategyID DESC
            """)
            return [dict(r) for r in cur.fetchall()]

    def fetch_backtest_results(self, strategy_id: int):
        """Per exit-model metrics row(s) for run comparison."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                f"""
                SELECT ExitModel, {", ".join(BACKTEST_RESULT_METRIC_COLUMNS)}
                FROM Backtest_Results
                WHERE StrategyID = ?
                ORDER BY ExitModel
                """,
                (strategy_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def fetch_metrics_breakdown(self, strategy_id: int, breakdown_type: str = "session",
                                exit_model: str = "worst_case"):
        """Session / timeframe / direction / year / month rows for one run."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                f"""
                SELECT BreakdownType, GroupName, ExitModel, {", ".join(BACKTEST_RESULT_METRIC_COLUMNS)}
                FROM Backtest_Metrics_Breakdown
                WHERE StrategyID = ? AND BreakdownType = ? AND ExitModel = ?
                ORDER BY GroupName
                """,
                (strategy_id, breakdown_type, exit_model),
            )
            return [dict(r) for r in cur.fetchall()]

    def export_to_excel(self, path: str):
        import openpyxl
        from openpyxl.styles import Font, PatternFill

        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            sheets_data = {}
            for table in ("Strategies_Master", "Lookup_Lists", "Tester_Config",
                          "Optimization_Ranges", "Backtest_Results", "Backtest_Metrics_Breakdown"):
                sheets_data[table] = [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]

        wb = openpyxl.Workbook()
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="34A853")

        readme = wb.active
        readme.title = "README"
        readme["A1"] = "Hammer Candle Backtest -- Run History"
        readme["A1"].font = Font(bold=True, size=14)
        readme["A3"] = "Schema matches Strategy_Configurator_FINAL.xlsx"
        readme["A4"], readme["B4"] = "Strategies_Master", "One row per unique parameter set actually backtested. Columns not applicable to this engine (MagicNumber, GridStepPoints, indicator periods, etc.) are blank."
        readme["A5"], readme["B5"] = "Backtest_Results", "One row per (StrategyID, ExitModel) with full metrics (PnL, PF, drawdown, Sharpe, sortino, streaks, etc.)."
        readme["A6"], readme["B6"] = "Backtest_Metrics_Breakdown", "Granular rows per session, timeframe, direction, year, and month — same metrics as Backtest_Results for deeper analysis."
        readme["A7"], readme["B7"] = "Dedup rule", "Identical parameters (same config, same data) are only ever saved once -- re-running them does not create a duplicate row."
        readme["A8"], readme["B8"] = "Optimization_Ranges", "Present for schema compatibility; this app doesn't run parameter sweeps, so it's always empty."
        readme.column_dimensions["A"].width = 20
        readme.column_dimensions["B"].width = 90

        def write_sheet(name, rows):
            sheet = wb.create_sheet(name)
            if not rows:
                sheet["A1"] = "(no data)"
                return sheet
            headers = list(rows[0].keys())
            sheet.append(headers)
            for cell in sheet[1]:
                cell.font = header_font
                cell.fill = header_fill
            for r in rows:
                sheet.append([r.get(h) for h in headers])
            for col_cells in sheet.columns:
                width = max((len(str(c.value)) for c in col_cells if c.value is not None), default=8)
                sheet.column_dimensions[col_cells[0].column_letter].width = min(40, width + 2)
            return sheet

        for table_name, rows in sheets_data.items():
            write_sheet(table_name, rows)

        wb.save(path)


# ============================================================================
# PATTERN REGISTRY -- identical to dashboard.py
# ============================================================================
PATTERN_REGISTRY = {
    "Hammer": {
        "description": "Classic hammer / inverted hammer candle (logic.py: check_hammer)",
        "ratio_config_class": logic.HammerRatioConfig,
        "pattern_type": "hammer",
    },
    "Doji": {
        "description": "Doji candle -- very small body, wick rules vary by style (doji_logic.py: check_doji)",
        "ratio_config_class": doji_logic.DojiRatioConfig,
        "pattern_type": "doji",
    },
    "Hammer with candles": {
        "description": (
            "Classic green hammer + N prior closes not below hammer low (BUY); "
            "inverted red hammer + N prior closes not above hammer high (SELL). "
            "Separate Body/Wicks for BUY vs SELL. Wick off: body ≤ Body % only — "
            "signal color ignored; previous candle red→BUY, green→SELL."
        ),
        "ratio_config_class": logic.HammerRatioConfig,
        "pattern_type": hammer_context_logic.PATTERN_TYPE,
    },
    "Hammer with candle 35%": {
        "description": (
            "Same shape/context as Hammer with candles, but entry waits for a configurable "
            "% of the SL distance toward the stop (default 35%). "
            "BUY: wait for a drop; SELL: wait for a rise. Then enter; SL stays at candle extreme."
        ),
        "ratio_config_class": logic.HammerRatioConfig,
        "pattern_type": hammer_context_logic.PATTERN_TYPE_35,
    },
}


# ============================================================================
# FIELD METADATA -- identical to dashboard.py (same fields, same order)
# ============================================================================
FIELD_TYPE_TEXT = "text"
FIELD_TYPE_CHECK = "check"
FIELD_TYPE_DROPDOWN = "dropdown"


def enum_choices(enum_cls) -> List[str]:
    return [e.value for e in enum_cls]


ENTRY_RULE_LABELS_WICK_ON = {
    "NEXT_CANDLE_OPEN": "Next candle open",
    "NEXT_CANDLE_CLOSE": "Next candle close",
    "HAMMER_CLOSE": "Hammer candle close",
    "HAMMER_HIGH": "Hammer candle high",
    "HAMMER_LOW": "Hammer candle low",
}

ENTRY_RULE_LABELS_WICK_OFF = {
    "NEXT_CANDLE_OPEN": "Next candle open",
    "NEXT_CANDLE_CLOSE": "Next candle close",
    "HAMMER_CLOSE": "Signal candle close",
    "HAMMER_HIGH": "Signal candle high",
    "HAMMER_LOW": "Signal candle low",
}


def _populate_enum_combo(combo: QComboBox, choices: List[Any], default_val: Any) -> None:
    """Dropdown stores enum value in itemData; label can be changed without breaking reads."""
    combo.clear()
    default_str = default_val.value if isinstance(default_val, Enum) else str(default_val)
    for choice in choices:
        if isinstance(choice, (tuple, list)) and len(choice) >= 2:
            value, label = str(choice[0]), str(choice[1])
        else:
            value = label = str(choice)
        combo.addItem(label, value)
    idx = combo.findData(default_str)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    elif combo.findText(default_str) >= 0:
        combo.setCurrentText(default_str)


MARKET_DATA_CHOICES = [
    ("spot", "Spot"),
    ("futures", "Futures"),
    ("both", "Both (spot + futures)"),
]


def _prefixed_shape_fields(prefix: str, field_defs) -> List[tuple]:
    """Duplicate Body/Wicks rows for Hammer with candles (group box title shows BUY vs SELL)."""
    return [
        (f"{prefix}_{name}", label, ftype, choices)
        for name, label, ftype, choices in field_defs
    ]


BODY_FIELDS = [
    ("body_pct", "Body % (target)", FIELD_TYPE_TEXT, None),
    ("body_tol", "Body Tolerance (+/-)", FIELD_TYPE_TEXT, None),
    ("body_tol_is_symmetric", "Body Tolerance Symmetric?", FIELD_TYPE_CHECK, None),
    ("body_tol_lower", "Body Tolerance Lower (if asymmetric)", FIELD_TYPE_TEXT, None),
    ("body_tol_upper", "Body Tolerance Upper (if asymmetric)", FIELD_TYPE_TEXT, None),
]

WICK_SHAPE_FIELDS = [
    ("dominant_wick_pct", "Dominant Wick % (target)", FIELD_TYPE_TEXT, None),
    ("dominant_wick_tol", "Dominant Wick Tolerance (+/-)", FIELD_TYPE_TEXT, None),
    ("dominant_tol_is_symmetric", "Dominant Wick Tolerance Symmetric?", FIELD_TYPE_CHECK, None),
    ("dominant_tol_lower", "Dominant Tolerance Lower (if asymmetric)", FIELD_TYPE_TEXT, None),
    ("dominant_tol_upper", "Dominant Tolerance Upper (if asymmetric)", FIELD_TYPE_TEXT, None),
    ("small_wick_pct", "Small Wick % (target)", FIELD_TYPE_TEXT, None),
    ("small_wick_tol", "Small Wick Tolerance (+/-)", FIELD_TYPE_TEXT, None),
    ("small_tol_is_symmetric", "Small Wick Tolerance Symmetric?", FIELD_TYPE_CHECK, None),
    ("small_tol_lower", "Small Tolerance Lower (if asymmetric)", FIELD_TYPE_TEXT, None),
    ("small_tol_upper", "Small Tolerance Upper (if asymmetric)", FIELD_TYPE_TEXT, None),
]

WICK_SIDE_FIELD = [
    ("hammer_wick_side", "Hammer Wick Side", FIELD_TYPE_DROPDOWN, enum_choices(logic.WickSide)),
]

WICK_FIELDS = WICK_SHAPE_FIELDS
HAMMER_SHAPE_FIELDS = BODY_FIELDS + WICK_SHAPE_FIELDS

HAMMER_RATIO_FIELD_NAMES = {f[0] for f in HAMMER_SHAPE_FIELDS}

BUY_CONTEXT_BODY_FIELDS = _prefixed_shape_fields("buy", BODY_FIELDS)
SELL_CONTEXT_BODY_FIELDS = _prefixed_shape_fields("sell", BODY_FIELDS)
BUY_CONTEXT_WICK_FIELDS = _prefixed_shape_fields("buy", WICK_SHAPE_FIELDS)
SELL_CONTEXT_WICK_FIELDS = _prefixed_shape_fields("sell", WICK_SHAPE_FIELDS)

BUY_WICK_REQUIRE_FIELDS = [
    ("buy_require_wick", "Require wick shape?", FIELD_TYPE_CHECK, None),
]
SELL_WICK_REQUIRE_FIELDS = [
    ("sell_require_wick", "Require wick shape?", FIELD_TYPE_CHECK, None),
]

BUY_MIN_WICK_FIELDS = [
    ("buy_min_lower_wick_enabled", "Min lower wick filter?", FIELD_TYPE_CHECK, None),
    ("buy_min_lower_wick_pct", "Min lower wick % of range", FIELD_TYPE_TEXT, None),
]
SELL_MIN_WICK_FIELDS = [
    ("sell_min_upper_wick_enabled", "Min upper wick filter?", FIELD_TYPE_CHECK, None),
    ("sell_min_upper_wick_pct", "Min upper wick % of range", FIELD_TYPE_TEXT, None),
]
MIN_WICK_FIELD_PAIRS = (
    ("buy_min_lower_wick_enabled", "buy_min_lower_wick_pct"),
    ("sell_min_upper_wick_enabled", "sell_min_upper_wick_pct"),
)

HAMMER_WITH_CANDLES_SHAPE_FIELD_NAMES = {
    f[0] for f in (
        BUY_CONTEXT_BODY_FIELDS + SELL_CONTEXT_BODY_FIELDS
        + BUY_CONTEXT_WICK_FIELDS + SELL_CONTEXT_WICK_FIELDS
        + BUY_WICK_REQUIRE_FIELDS + SELL_WICK_REQUIRE_FIELDS
        + BUY_MIN_WICK_FIELDS + SELL_MIN_WICK_FIELDS
    )
}

DOJI_ONLY_FIELD_NAMES = {
    "doji_max_body_pct", "doji_max_body_tol",
    "doji_min_upper_wick_pct", "doji_min_lower_wick_pct", "doji_min_wick_tol",
    "doji_dominant_wick_pct", "doji_dominant_wick_tol",
    "doji_small_wick_pct", "doji_small_wick_tol", "doji_wick_bias_threshold_pct",
    "doji_style", "doji_direction_mode", "doji_fallback_direction",
    "doji_green_direction", "doji_red_direction",
    "doji_allow_green_trades", "doji_allow_red_trades",
}

DOJI_BODY_FIELDS = [
    ("doji_max_body_pct", "Max Body % (doji must be <= this)", FIELD_TYPE_TEXT, None),
    ("doji_max_body_tol", "Max Body Tolerance (+)", FIELD_TYPE_TEXT, None),
]

DOJI_WICK_FIELDS = [
    ("doji_min_upper_wick_pct", "Min Upper Wick %", FIELD_TYPE_TEXT, None),
    ("doji_min_lower_wick_pct", "Min Lower Wick %", FIELD_TYPE_TEXT, None),
    ("doji_min_wick_tol", "Min Wick Tolerance (-)", FIELD_TYPE_TEXT, None),
    ("doji_dominant_wick_pct", "Dominant Wick % (dragonfly/gravestone)", FIELD_TYPE_TEXT, None),
    ("doji_dominant_wick_tol", "Dominant Wick Tolerance (+/-)", FIELD_TYPE_TEXT, None),
    ("doji_small_wick_pct", "Small Wick % (dragonfly/gravestone)", FIELD_TYPE_TEXT, None),
    ("doji_small_wick_tol", "Small Wick Tolerance (+/-)", FIELD_TYPE_TEXT, None),
    ("doji_wick_bias_threshold_pct", "Wick Bias Threshold %", FIELD_TYPE_TEXT, None),
]

DOJI_DIRECTION_FIELDS = [
    ("doji_style", "Doji Style", FIELD_TYPE_DROPDOWN, enum_choices(doji_logic.DojiStyle)),
    ("doji_direction_mode", "Direction Mode", FIELD_TYPE_DROPDOWN, enum_choices(doji_logic.DojiDirectionMode)),
    ("doji_fallback_direction", "Fallback Direction (neutral doji / ties)", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeDirection)),
]

DOJI_CANDLE_COLOR_FIELDS = [
    ("doji_green_direction", "Green Doji → Direction", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeDirection)),
    ("doji_red_direction", "Red Doji → Direction", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeDirection)),
    ("doji_allow_green_trades", "Allow trades on GREEN doji", FIELD_TYPE_CHECK, None),
    ("doji_allow_red_trades", "Allow trades on RED doji", FIELD_TYPE_CHECK, None),
]

DOJI_SHAPE_FIELDS = DOJI_BODY_FIELDS + DOJI_WICK_FIELDS

# Dashboard widgets use a doji_ prefix; dataclass fields on DojiRatioConfig /
# DojiStrategyConfig do not — map UI names -> attribute names for defaults.
DOJI_UI_ATTR_OVERRIDES = {
    "doji_fallback_direction": "fallback_direction",
    "doji_green_direction": "green_direction",
    "doji_red_direction": "red_direction",
    "doji_allow_green_trades": "allow_green_trades",
    "doji_allow_red_trades": "allow_red_trades",
}

CONTEXT_UI_ATTR_OVERRIDES = {
    "context_lookback_candles": "lookback_candles",
    "context_enable_buy": "enable_buy",
    "context_enable_sell": "enable_sell",
    "entry_pullback_pct": "entry_pullback_pct",
}
CONTEXT_UI_ATTR_OVERRIDES.update(hammer_context_logic.custom.PRESET_FIELDS)

# Per-indicator parameter widgets (field name -> label, type). Registry keys = dropdown ids.
INDICATOR_WIDGET_GROUPS: Dict[str, List[tuple]] = {
    "supertrend": [
        ("indicators_st_atr_period", "ATR period", FIELD_TYPE_TEXT, None),
        ("indicators_st_multiplier", "Multiplier", FIELD_TYPE_TEXT, None),
        ("indicators_st_apply_filter", "Apply trade filter (backtest + live)", FIELD_TYPE_CHECK, None),
    ],
    "vwap": [
        ("indicators_vwap_apply_filter", "Apply trade filter (backtest + live)", FIELD_TYPE_CHECK, None),
    ],
    "rolling_vwap": [
        ("indicators_rolling_vwap_period", "Period (bars)", FIELD_TYPE_TEXT, None),
        ("indicators_rolling_vwap_apply_filter", "Apply trade filter (backtest + live)", FIELD_TYPE_CHECK, None),
    ],
    "rsi": [
        ("indicators_rsi_period", "RSI period", FIELD_TYPE_TEXT, None),
        ("indicators_rsi_buy_above", "BUY if RSI above", FIELD_TYPE_TEXT, None),
        ("indicators_rsi_sell_below", "SELL if RSI below", FIELD_TYPE_TEXT, None),
        ("indicators_rsi_apply_filter", "Apply trade filter (backtest + live)", FIELD_TYPE_CHECK, None),
    ],
    "macd": [
        ("indicators_macd_fast", "Fast EMA period", FIELD_TYPE_TEXT, None),
        ("indicators_macd_slow", "Slow EMA period", FIELD_TYPE_TEXT, None),
        ("indicators_macd_signal", "Signal period", FIELD_TYPE_TEXT, None),
        ("indicators_macd_rule", "Filter rule", FIELD_TYPE_DROPDOWN, macd_ind.RULE_CHOICES),
        ("indicators_macd_cross_bars", "Crossover within last N candles", FIELD_TYPE_TEXT, None),
        ("indicators_macd_source", "Calculate like", FIELD_TYPE_DROPDOWN, macd_ind.SOURCE_CHOICES),
        ("indicators_macd_apply_filter", "Apply trade filter (backtest + live)", FIELD_TYPE_CHECK, None),
    ],
}


def default_value_for_field(name: str, sources: List) -> Any:
    """Resolve the initial widget value from one of the default dataclass instances."""
    if name in INDICATOR_UI_DEFAULTS:
        return INDICATOR_UI_DEFAULTS[name]
    if name.startswith("indicators_"):
        return INDICATOR_UI_DEFAULTS.get(name, "")

    if name.startswith("buy_"):
        ratio_attr = name[4:]
        if ratio_attr in HAMMER_RATIO_FIELD_NAMES:
            for candidate in sources:
                if candidate is not None and hasattr(candidate, "buy_hammer_ratios"):
                    return getattr(candidate.buy_hammer_ratios, ratio_attr)
    if name.startswith("sell_"):
        ratio_attr = name[5:]
        if ratio_attr in HAMMER_RATIO_FIELD_NAMES:
            for candidate in sources:
                if candidate is not None and hasattr(candidate, "sell_hammer_ratios"):
                    return getattr(candidate.sell_hammer_ratios, ratio_attr)

    attr = DOJI_UI_ATTR_OVERRIDES.get(name)
    if attr is None:
        attr = CONTEXT_UI_ATTR_OVERRIDES.get(name)
    if attr is None and name.startswith("doji_"):
        attr = name[len("doji_"):]
    elif attr is None:
        attr = name

    for candidate in sources:
        if candidate is None:
            continue
        if hasattr(candidate, attr):
            return getattr(candidate, attr)
    return ""

DIRECTION_FIELDS = [
    ("classic_green", "Classic Hammer — green candle", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeAction)),
    ("classic_red", "Classic Hammer — red candle", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeAction)),
    ("inverted_green", "Inverted Hammer — green candle", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeAction)),
    ("inverted_red", "Inverted Hammer — red candle", FIELD_TYPE_DROPDOWN, enum_choices(logic.TradeAction)),
]

DIRECTION_FIELD_NAMES = {f[0] for f in DIRECTION_FIELDS}

CONTEXT_MODE_CHOICES = [("standard", "Standard"), ("custom", "Custom")]
CONTEXT_PATTERN_FIELDS = [
    ("context_mode", "Context mode", FIELD_TYPE_DROPDOWN, CONTEXT_MODE_CHOICES),
    ("context_lookback_candles", "Prior candles to check (count)", FIELD_TYPE_TEXT, None),
    ("context_enable_buy", "Enable BUY (classic green hammer)", FIELD_TYPE_CHECK, None),
    ("context_enable_sell", "Enable SELL (inverted red hammer)", FIELD_TYPE_CHECK, None),
    (
        "entry_pullback_pct",
        "Entry pullback % of SL (any %, e.g. 20 / 35 / 50)",
        FIELD_TYPE_TEXT,
        None,
    ),
]
_CTX_SOURCE_CHOICES = [
    (s, hammer_context_logic.custom.PRICE_SOURCE_LABELS[s]) for s in hammer_context_logic.custom.PRICE_SOURCES
]
CONTEXT_CUSTOM_SIDE_FIELDS = {
    side: [
        (f"context_{side}_price_source", "Price source", FIELD_TYPE_DROPDOWN, _CTX_SOURCE_CHOICES),
        (f"context_{side}_hammer_check",
         "Hammer low check (price ≥ signal low)" if side == "buy" else "Hammer high check (price ≤ signal high)",
         FIELD_TYPE_CHECK, None),
        (f"context_{side}_chain",
         "Chain: lower and lower into the signal" if side == "buy" else "Chain: higher and higher into the signal",
         FIELD_TYPE_CHECK, None),
        (f"context_{side}_max_violations", "Chain: wrong-way steps allowed", FIELD_TYPE_TEXT, None),
        (f"context_{side}_last_k_strict", "Chain: last K steps strict", FIELD_TYPE_TEXT, None),
        (f"context_{side}_min_net_move", "Chain: min net move (price)", FIELD_TYPE_TEXT, None),
    ]
    for side in ("buy", "sell")
}
CONTEXT_CUSTOM_FIELDS = CONTEXT_CUSTOM_SIDE_FIELDS["buy"] + CONTEXT_CUSTOM_SIDE_FIELDS["sell"]
CONTEXT_CUSTOM_CHAIN_TOLERANCE = ("max_violations", "last_k_strict", "min_net_move")
# Old presets have none of these keys: they load as Standard with the defaults below.
CONTEXT_CUSTOM_PRESET_DEFAULTS = {
    key: (value if isinstance(value, bool) else str(value))
    for key, value in (
        (k, getattr(hammer_context_logic.HammerContextConfig(), a))
        for k, a in hammer_context_logic.custom.PRESET_FIELDS.items()
    )
}
CONTEXT_PATTERN_FIELD_NAMES = {f[0] for f in CONTEXT_PATTERN_FIELDS + CONTEXT_CUSTOM_FIELDS}
ENTRY_PULLBACK_FIELD_NAMES = {"entry_pullback_pct"}

INDICATOR_UI_DEFAULTS = {
    "indicators_st_atr_period": 10,
    "indicators_st_multiplier": 3.0,
    "indicators_st_apply_filter": True,
    "indicators_vwap_apply_filter": True,
    "indicators_rolling_vwap_period": 20,
    "indicators_rolling_vwap_apply_filter": True,
    "indicators_rsi_period": 14,
    "indicators_rsi_buy_above": 50.0,
    "indicators_rsi_sell_below": 60.0,
    "indicators_rsi_apply_filter": True,
    "indicators_macd_fast": macd_ind.DEFAULT_FAST,
    "indicators_macd_slow": macd_ind.DEFAULT_SLOW,
    "indicators_macd_signal": macd_ind.DEFAULT_SIGNAL,
    "indicators_macd_rule": macd_ind.RULE_SIGNAL,
    "indicators_macd_cross_bars": macd_ind.DEFAULT_CROSS_BARS,
    "indicators_macd_source": macd_ind.SOURCE_TRADINGVIEW,
    "indicators_macd_apply_filter": True,
    "indicators_combine_mode": IndicatorCombineMode.ALL.value,
}

# Field names used to show/hide parameter rows when the user switches pattern.
INVERTED_ENTRY_EXIT_FIELD_NAMES = {
    "inverted_entry_rule", "inverted_entry_offset",
    "inverted_buffer_mode", "inverted_sl_buffer_pct", "inverted_sl_buffer_flat",
    "inverted_actual_buffer",
}
# Check fields that get an ℹ button with a worked example next to the box.
INFO_ICON_FIELD_NAMES = {"actual_buffer", "inverted_actual_buffer", "context_buy_chain", "context_sell_chain"}
HAMMER_ONLY_FIELD_NAMES = {
    f[0] for f in HAMMER_SHAPE_FIELDS + DIRECTION_FIELDS
} | INVERTED_ENTRY_EXIT_FIELD_NAMES
PATTERN_SPECIFIC_FIELD_NAMES = (
    HAMMER_ONLY_FIELD_NAMES | DOJI_ONLY_FIELD_NAMES
    | HAMMER_WITH_CANDLES_SHAPE_FIELD_NAMES | CONTEXT_PATTERN_FIELD_NAMES
)


# Machine-specific; the data a run actually used is shown by its data manifest instead.
PRESET_COMPARE_SKIP_FIELDS = {"data_root"}


def _same_setting(a: Any, b: Any) -> bool:
    """Preset vs screen value: booleans and numbers by value ('1.50' == 1.5), text trimmed."""
    def norm(v: Any) -> Any:
        if isinstance(v, bool):
            return v
        s = "" if v is None else str(v).strip()
        if s.lower() in ("true", "false"):
            return s.lower() == "true"
        try:
            return float(s)
        except ValueError:
            return s
    x, y = norm(a), norm(b)
    if isinstance(x, float) and isinstance(y, float):
        return abs(x - y) <= 1e-9 * max(1.0, abs(x), abs(y))
    return x == y


def _field_visible_for_pattern(name: str, pattern: str) -> bool:
    """Whether a Parameters field is shown (and used) for this pattern label."""
    is_hwc = hammer_context_logic.is_context_pattern_label(pattern)
    if name in CONTEXT_PATTERN_FIELD_NAMES:
        if name in ENTRY_PULLBACK_FIELD_NAMES:
            return pattern == hammer_context_logic.PATTERN_LABEL_35
        return is_hwc
    if name in HAMMER_WITH_CANDLES_SHAPE_FIELD_NAMES:
        return is_hwc
    if name in DOJI_ONLY_FIELD_NAMES:
        return pattern == "Doji"
    if name in HAMMER_ONLY_FIELD_NAMES:
        if name in DIRECTION_FIELD_NAMES or name in HAMMER_RATIO_FIELD_NAMES:
            return pattern == "Hammer"
        return pattern == "Hammer" or is_hwc
    return True

CLASSIC_ENTRY_EXIT_FIELDS = [
    ("entry_rule", "Entry Rule", FIELD_TYPE_DROPDOWN, enum_choices(logic.EntryRule)),
    ("entry_offset", "Entry Offset ($)", FIELD_TYPE_TEXT, None),
    ("sl_mode", "Stop Loss Mode", FIELD_TYPE_DROPDOWN, enum_choices(logic.StopLossMode)),
    ("sl_fixed_distance", "Fixed SL Distance ($)", FIELD_TYPE_TEXT, None),
    ("buffer_mode", "Buffer Mode (candle SL)", FIELD_TYPE_DROPDOWN, enum_choices(logic.BufferMode)),
    ("sl_buffer_pct", "SL Buffer %", FIELD_TYPE_TEXT, None),
    ("sl_buffer_flat", "SL Buffer Flat ($)", FIELD_TYPE_TEXT, None),
    ("actual_buffer", "Actual Buffer (TP ignores buffer)", FIELD_TYPE_CHECK, None),
]

INVERTED_ENTRY_EXIT_FIELDS = [
    ("inverted_entry_rule", "Entry Rule", FIELD_TYPE_DROPDOWN, enum_choices(logic.EntryRule)),
    ("inverted_entry_offset", "Entry Offset ($)", FIELD_TYPE_TEXT, None),
    ("inverted_sl_mode", "Stop Loss Mode", FIELD_TYPE_DROPDOWN, enum_choices(logic.StopLossMode)),
    ("inverted_sl_fixed_distance", "Fixed SL Distance ($)", FIELD_TYPE_TEXT, None),
    ("inverted_buffer_mode", "Buffer Mode (candle SL)", FIELD_TYPE_DROPDOWN, enum_choices(logic.BufferMode)),
    ("inverted_sl_buffer_pct", "SL Buffer %", FIELD_TYPE_TEXT, None),
    ("inverted_sl_buffer_flat", "SL Buffer Flat ($)", FIELD_TYPE_TEXT, None),
    ("inverted_actual_buffer", "Actual Buffer (TP ignores buffer)", FIELD_TYPE_CHECK, None),
]

ENTRY_EXIT_FIELDS = CLASSIC_ENTRY_EXIT_FIELDS + INVERTED_ENTRY_EXIT_FIELDS

DOJI_ENTRY_EXIT_FIELDS = [
    ("entry_rule", "Entry Rule", FIELD_TYPE_DROPDOWN, enum_choices(logic.EntryRule)),
    ("entry_offset", "Entry Offset ($)", FIELD_TYPE_TEXT, None),
    ("sl_mode", "Stop Loss Mode", FIELD_TYPE_DROPDOWN, enum_choices(logic.StopLossMode)),
    ("sl_fixed_distance", "Fixed SL Distance ($)", FIELD_TYPE_TEXT, None),
    ("buffer_mode", "Buffer Mode (candle SL)", FIELD_TYPE_DROPDOWN, enum_choices(logic.BufferMode)),
    ("sl_buffer_pct", "SL Buffer %", FIELD_TYPE_TEXT, None),
    ("sl_buffer_flat", "SL Buffer Flat ($)", FIELD_TYPE_TEXT, None),
    ("actual_buffer", "Actual Buffer (TP ignores buffer)", FIELD_TYPE_CHECK, None),
]

RISK_CONTROL_FIELDS = [
    ("enable_risk_limit", "Enable Risk Limit?", FIELD_TYPE_CHECK, None),
    ("reject_zero_or_negative_risk", "Reject Zero/Negative Risk?", FIELD_TYPE_CHECK, None),
]

STRATEGY_FIELDS = (
    DIRECTION_FIELDS
    + ENTRY_EXIT_FIELDS + RISK_CONTROL_FIELDS
)

TIMEFRAME_LABELS = ["1h", "30m", "15m", "10m", "5m", "3m", "1m"]

# Results → History table: (key, header, default_visible)
# Values come from RunDatabase.fetch_run_history() rows.
HISTORY_COLUMN_DEFS = [
    ("StrategyID", "Strategy ID", True),
    ("CreatedAt", "Created At", True),
    ("PatternType", "Pattern", True),
    ("Symbol", "Symbol", True),
    ("MarketData", "Market", True),
    ("TimeframesTested", "Timeframes", True),
    ("BodyPct", "Body %", True),
    ("NetProfitWC", "Net PnL (WC)", True),
    ("WinRateWC", "Win Rate (WC)", True),
    ("ProfitFactorWC", "PF (WC)", True),
    ("TotalTradesWC", "Trades (WC)", False),
    ("MaxDrawdownWC", "Max DD % (WC)", True),
    ("TotalReturnWC", "Return % (WC)", False),
    ("BestSessionWC", "Best Session (WC)", True),
    ("DominantWickPct", "Dominant Wick %", True),
    ("PositionSizingMethod", "Position Sizing", True),
    ("SlMode", "SL Mode", False),
    ("LookbackCandles", "Lookback", False),
    ("AllowOverlappingTrades", "Overlap", False),
    ("FixedRiskUsd", "Fixed Risk $", False),
    ("InitialDeposit", "Initial Deposit", True),
    ("OutputDir", "Output Folder", True),
    ("Notes", "Notes", True),
    ("StrategyName", "Name", False),
    ("DateRangeStart", "Start Date", False),
    ("DateRangeEnd", "End Date", False),
    ("TradeDirection", "Direction Rules", False),
    ("EntryTriggerCondition", "Entry Rule", False),
    ("StopLossMode", "Stop Loss Mode", False),
    ("StopLossValue", "SL Buffer", False),
    ("SlFixedDistance", "Fixed SL $", False),
    ("RiskRewardRatio", "RR (first TF)", False),
    ("TimeframeSettingsJson", "RR / Max SL / Min SL per TF", False),
    ("SmallWickPct", "Small Wick %", False),
    ("WickSide", "Wick Side", False),
    ("BodyTolerance", "Body Tol", False),
    ("DominantWickTolerance", "Dominant Wick Tol", False),
    ("SmallWickTolerance", "Small Wick Tol", False),
    ("RiskPercentPerTrade", "Risk % / Trade", False),
    ("FixedLotSize", "Position Size", False),
    ("TfListMode", "TF List", False),
    ("Status", "Status", False),
]

HISTORY_COLUMN_KEYS = [k for k, _h, _d in HISTORY_COLUMN_DEFS]
HISTORY_DEFAULT_VISIBLE = [k for k, _h, _d in HISTORY_COLUMN_DEFS if _d]
HISTORY_HEADER_BY_KEY = {k: h for k, h, _d in HISTORY_COLUMN_DEFS}


class _HistoryItem(QTableWidgetItem):
    """History cell: shows formatted text, sorts numerically when a number is stored."""
    SORT_ROLE = int(Qt.UserRole) + 2
    SID_ROLE = int(Qt.UserRole) + 3
    KEY_ROLE = int(Qt.UserRole) + 4

    def __lt__(self, other):
        a, b = self.data(self.SORT_ROLE), other.data(self.SORT_ROLE)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return a < b
        if isinstance(a, (int, float)) != isinstance(b, (int, float)):
            return isinstance(a, (int, float))
        return self.text().lower() < other.text().lower()

# Results → Charts gallery: (filename, title, default_visible)
# Order here is the default display order (equity first).
CHART_GALLERY_DEFS = [
    ("equity_curves_all_models.png", "Equity curves (all models)", True),
    ("equity_with_regression.png", "Equity with regression", True),
    ("price_line_with_trades.png", "Price line with trades", True),
    ("drawdown.png", "Drawdown", True),
    ("tear_sheet.png", "Tear sheet", True),
    ("win_rate_by_year.png", "Win rate by year", True),
    ("net_pnl_by_year.png", "Net PnL by year", True),
    ("profit_factor_by_timeframe.png", "Profit factor by timeframe", True),
    ("direction_comparison.png", "Direction comparison", True),
    ("session_performance.png", "Session performance", True),
    ("profit_factor_by_session.png", "Profit factor by session", True),
    ("monthly_heatmap.png", "Monthly heatmap", True),
    ("r_multiple_distribution.png", "R-multiple distribution", True),
    ("hammer_color_breakdown.png", "Hammer color breakdown", True),
    ("metrics_comparison_table.png", "Metrics comparison table", True),
    ("bars_held_distribution.png", "Bars held distribution", True),
    ("rolling_performance.png", "Rolling performance", True),
    ("drawdown_duration.png", "Drawdown duration", True),
    ("time_of_day_performance.png", "Time of day", True),
    ("day_of_week_performance.png", "Day of week", True),
    ("parameter_sensitivity.png", "Parameter sensitivity", True),
    ("monte_carlo_simulation.png", "Monte Carlo", True),
]
CHART_GALLERY_KEYS = [k for k, _t, _d in CHART_GALLERY_DEFS]
CHART_GALLERY_TITLE = {k: t for k, t, _d in CHART_GALLERY_DEFS}
CHART_GALLERY_DEFAULT_VISIBLE = [k for k, _t, d in CHART_GALLERY_DEFS if d]

TIMEFRAME_TO_FOLDER = {
    "1h": "1hour",
    "30m": "30min",
    "15m": "15min",
    "10m": "10min",
    "5m": "5min",
    "3m": "3min",
    "1m": "1min",
}

FOLDER_TO_TIMEFRAME_LABEL = {v: k for k, v in TIMEFRAME_TO_FOLDER.items()}


def _logic_label_for_folder(folder: str) -> str:
    f = (folder or "").strip()
    if f in FOLDER_TO_TIMEFRAME_LABEL:
        return FOLDER_TO_TIMEFRAME_LABEL[f]
    try:
        from candle_resample import logic_label_for_folder

        return logic_label_for_folder(f)
    except Exception:
        return f


def _enabled_timeframes_from_preset_file(path: str) -> List[str]:
    """
    Live-slot TF labels enabled in a saved preset.json (timeframes.*.enabled).
    Falls back to all TIMEFRAME_LABELS if the file has none marked.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, TypeError):
        return list(TIMEFRAME_LABELS)
    if not isinstance(data, dict):
        return list(TIMEFRAME_LABELS)

    enabled: List[str] = []
    tfs = data.get("timeframes")
    if isinstance(tfs, dict):
        for label, cfg in tfs.items():
            lab = str(label).strip()
            if not lab:
                continue
            if isinstance(cfg, dict):
                if cfg.get("enabled") is False:
                    continue
            enabled.append(lab)
        # Prefer known order, then any custom labels from the preset
        ordered = [t for t in TIMEFRAME_LABELS if t in enabled]
        extras = [t for t in enabled if t not in ordered]
        if ordered or extras:
            return ordered + extras

    # Older presets: backtest.timeframes_to_test as folder names
    bt = data.get("backtest") if isinstance(data.get("backtest"), dict) else {}
    folders = bt.get("timeframes_to_test") if isinstance(bt, dict) else None
    if isinstance(folders, list) and folders:
        labels = []
        for folder in folders:
            lab = _logic_label_for_folder(str(folder))
            if lab and lab not in labels:
                labels.append(lab)
        if labels:
            return labels

    return list(TIMEFRAME_LABELS)


def _folder_for_logic_label(tf: str) -> str:
    if tf in TIMEFRAME_TO_FOLDER:
        return TIMEFRAME_TO_FOLDER[tf]
    try:
        from candle_resample import folder_for_logic_label

        return folder_for_logic_label(tf)
    except Exception:
        return tf


def _timeframe_sort_key(folder: str) -> Tuple[int, str]:
    try:
        from candle_resample import minutes_from_folder

        mins = minutes_from_folder(folder)
    except Exception:
        mins = None
    return (mins if mins is not None else 10 ** 6, folder)


def _positive_number(value) -> Optional[float]:
    """Positive number from text/number, else None (blank, 0, invalid)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _default_custom_tf_setting(minutes: int) -> logic.TimeframeSetting:
    m = int(minutes)
    if m >= 20:
        return logic.TimeframeSetting(rr_multiple=2.0, max_sl_usd=15)
    if m >= 10:
        return logic.TimeframeSetting(rr_multiple=2.0, max_sl_usd=12)
    if m >= 6:
        return logic.TimeframeSetting(rr_multiple=2.2, max_sl_usd=10)
    return logic.TimeframeSetting(rr_multiple=2.4, max_sl_usd=8)

# Real price action gets choppier as the timeframe shortens -- used by
# PatternContextChart so the illustrative chart on each timeframe tab
# looks like a distinct, plausible chart instead of an identical shape
# repeated seven times. Values are a noise/pullback-frequency scale, not
# real backtest statistics.
TIMEFRAME_CHOPPINESS = {
    "1h": 0.018,
    "30m": 0.026,
    "15m": 0.034,
    "10m": 0.042,
    "5m": 0.052,
    "3m": 0.064,
    "1m": 0.080,
}

BACKTEST_FIELDS = [
    ("symbol", "Instrument / Symbol", FIELD_TYPE_TEXT, None),
    ("data_root", "Data Folder", FIELD_TYPE_TEXT, None),
    ("market_data", "Market data (spot / futures)", FIELD_TYPE_DROPDOWN, MARKET_DATA_CHOICES),
    ("start_date", "Backtest Start Date (YYYY-MM-DD, blank = all)", FIELD_TYPE_TEXT, None),
    ("end_date", "Backtest End Date (YYYY-MM-DD, blank = all)", FIELD_TYPE_TEXT, None),
    ("max_forward_candles", "Max Forward Scan (candles)", FIELD_TYPE_TEXT, None),
    ("position_sizing_mode", "Position Sizing Mode", FIELD_TYPE_DROPDOWN,
     enum_choices(backtest.PositionSizingMode)),
    ("position_size", "Position Size (if Fixed Units)", FIELD_TYPE_TEXT, None),
    ("fixed_risk_usd", "Fixed Risk per Trade ($)", FIELD_TYPE_TEXT, None),
    ("risk_pct_of_equity", "Risk per Trade (% of Equity)", FIELD_TYPE_TEXT, None),
    ("starting_capital", "Starting Capital ($)", FIELD_TYPE_TEXT, None),
    ("usd_per_price_unit", "USD per Price Unit (per position unit)", FIELD_TYPE_TEXT, None),
    ("equity_floor_usd", "Equity Floor ($) -- halt below this", FIELD_TYPE_TEXT, None),
    ("max_equity_multiple", "Max Equity Multiple (compounding cap)", FIELD_TYPE_TEXT, None),
    ("allow_overlapping_trades", "Allow Overlapping Trades?", FIELD_TYPE_CHECK, None),
    ("commission_per_trade", "Commission per Trade ($)", FIELD_TYPE_TEXT, None),
    ("slippage_usd", "Slippage (price units, per side)", FIELD_TYPE_TEXT, None),
    ("spread_price_units", "Spread (price units, round turn)", FIELD_TYPE_TEXT, None),
]


# ============================================================================
# FIELD HELP TEXT -- shown as a tooltip on hover for every parameter, so
# the client can see what each setting actually does without leaving the
# dashboard. Falls back to the field's label if a field isn't listed here.
# ============================================================================
FIELD_HELP: Dict[str, str] = {
    "body_pct": "Target candle body size as a % of the candle's full high-low range.",
    "body_tol": "How far the body % can drift from the target above and below (used when Symmetric is on).",
    "body_tol_is_symmetric": "On: one tolerance value applies equally above and below the target.\nOff: set separate lower/upper tolerances.",
    "body_tol_lower": "Body % tolerance only on the low side (used when Symmetric is off).",
    "body_tol_upper": "Body % tolerance only on the high side (used when Symmetric is off).",
    "dominant_wick_pct": "Target size of the long (dominant) wick as a % of the candle's range.",
    "dominant_wick_tol": "How far the dominant wick % can drift from the target (symmetric case).",
    "dominant_tol_is_symmetric": "On: one tolerance value applies both directions.\nOff: set separate lower/upper tolerances for the dominant wick.",
    "dominant_tol_lower": "Dominant wick % tolerance on the low side only.",
    "dominant_tol_upper": "Dominant wick % tolerance on the high side only.",
    "small_wick_pct": "Target size of the short wick on the opposite side of the candle.",
    "small_wick_tol": "How far the small wick % can drift from the target (symmetric case).",
    "small_tol_is_symmetric": "On: one tolerance value applies both directions.\nOff: set separate lower/upper tolerances for the small wick.",
    "small_tol_lower": "Small wick % tolerance on the low side only.",
    "small_tol_upper": "Small wick % tolerance on the high side only.",
    "hammer_wick_side": (
        "Preview fallback only. Detection follows the Direction tab: "
        "if any Classic row is Buy/Sell, classic (long lower wick) is on; "
        "if any Inverted row is Buy/Sell, inverted (long upper wick) is on."
    ),
    "doji_max_body_pct": "Maximum body size (% of range) for a valid doji -- body must be at or below this (+ tolerance).",
    "doji_max_body_tol": "Extra body % allowed above the max (effective ceiling = max + tolerance).",
    "doji_min_upper_wick_pct": "Minimum upper wick % for CLASSIC / LONG_LEGGED doji styles.",
    "doji_min_lower_wick_pct": "Minimum lower wick % for CLASSIC / LONG_LEGGED doji styles.",
    "doji_min_wick_tol": "How far min wick % can drop below the target and still pass.",
    "doji_dominant_wick_pct": "Long wick target % for DRAGONFLY / GRAVESTONE / LONG_LEGGED styles.",
    "doji_dominant_wick_tol": "Tolerance around the dominant wick % target.",
    "doji_small_wick_pct": "Short wick target % for DRAGONFLY / GRAVESTONE styles.",
    "doji_small_wick_tol": "Tolerance around the small wick % target.",
    "doji_wick_bias_threshold_pct": "Minimum upper/lower wick difference before WICK_BIAS picks BUY vs SELL.",
    "doji_style": "Which doji sub-type must match: ANY, CLASSIC, DRAGONFLY, GRAVESTONE, or LONG_LEGGED.",
    "doji_direction_mode": "How to pick trade direction: WICK_BIAS, CANDLE_COLOR (green/red on the doji), FIXED_BUY/SELL, or NEXT_CANDLE_COLOR.",
    "doji_fallback_direction": "Direction used when wicks are tied (WICK_BIAS) or next candle is also a doji.",
    "doji_green_direction": "When Direction Mode is CANDLE_COLOR: trade direction if the doji closes green.",
    "doji_red_direction": "When Direction Mode is CANDLE_COLOR: trade direction if the doji closes red.",
    "doji_allow_green_trades": "When off, green dojis never produce a trade (CANDLE_COLOR mode).",
    "doji_allow_red_trades": "When off, red dojis never produce a trade (CANDLE_COLOR mode).",
    "indicators_combine_mode": "When two or more indicators are added: ALL = every filter must pass; ANY = at least one.",
    "green_direction": "Legacy field — use Classic/Inverted green dropdowns on the Direction tab.",
    "red_direction": "Legacy field — use Classic/Inverted red dropdowns on the Direction tab.",
    "classic_green": "When a CLASSIC hammer (long lower wick) closes green: BUY, SELL, or NO (skip).",
    "context_lookback_candles": (
        "How many candles BEFORE the signal bar must pass the context check "
        "(0, 1, 2, 3, 5, …). "
        "BUY: each of those closes must stay at/above the signal candle low. "
        "SELL: each close must stay at/below the signal candle high. "
        "0 = no prior-close check (signal bar only). "
        "Changing 1→2 only changes trades when that older candle’s close pierces "
        "the hammer low/high — deep-wick hammers often look the same on 1 and 2. "
        "Re-run Backtest after editing; check the run log line for lookback=N."
    ),
    "context_mode": (
        "Standard = the original rule: every prior close stays at/above the signal low (BUY) "
        "or at/below the signal high (SELL). "
        "Custom = choose the price (open/high/low/close/HL2/body mid) per side, switch the "
        "hammer low/high check on or off, and add the chain rule (prices step toward the "
        "signal candle) with tolerances. Old presets load as Standard."
    ),
    **{f"context_{side}_price_source": (
        f"Custom {side.upper()}: which price of each prior candle the checks use "
        "(replaces 'close'). HL2 = (high + low) / 2, body mid = (open + close) / 2."
    ) for side in ("buy", "sell")},
    "context_buy_hammer_check": (
        "Custom BUY: every prior candle's chosen price must be at or above the signal "
        "candle low (Standard's rule, with your price source). Use it alone, with the chain, or both."
    ),
    "context_sell_hammer_check": (
        "Custom SELL: every prior candle's chosen price must be at or below the signal "
        "candle high. Use it alone, with the chain, or both."
    ),
    "context_buy_chain": (
        "BUY chain: the chosen price should fall step by step toward the signal candle — "
        "price(-N) ≥ price(-N+1) ≥ … ≥ price(-1). A step that goes UP is a wrong-way step "
        "(an equal price is fine).\n\n"
        "Example (N=5, close, wrong-way steps allowed 1, min net move 3):\n"
        "closes -5..-1 = 4340, 4338, 4339, 4334, 4331\n"
        "-4→-3 goes up (4338→4339) = 1 wrong-way step ≤ 1 → chain passes\n"
        "net move 4340 − 4331 = 9 ≥ 3 → passes\n"
        "With wrong-way steps allowed 0 the same candles fail."
    ),
    "context_sell_chain": (
        "SELL chain: the chosen price should rise step by step toward the signal candle — "
        "price(-N) ≤ price(-N+1) ≤ … ≤ price(-1). A step that goes DOWN is a wrong-way step "
        "(an equal price is fine).\n\n"
        "Example (N=5, close, wrong-way steps allowed 1, min net move 3):\n"
        "closes -5..-1 = 4331, 4334, 4333, 4338, 4340\n"
        "-3→-2 goes down (4334→4333) = 1 wrong-way step ≤ 1 → chain passes\n"
        "net move 4340 − 4331 = 9 ≥ 3 → passes\n"
        "With wrong-way steps allowed 0 the same candles fail."
    ),
    **{f"context_{side}_max_violations": (
        f"Custom {side.upper()} chain: how many of the N−1 steps may go the wrong way and still pass. "
        "0 = every step must follow the chain."
    ) for side in ("buy", "sell")},
    **{f"context_{side}_last_k_strict": (
        f"Custom {side.upper()} chain: the last K steps before the signal candle may not go the wrong way "
        "at all (even if wrong-way steps are allowed earlier). 0 = off. K above N−1 = every step."
    ) for side in ("buy", "sell")},
    "context_buy_min_net_move": (
        "Custom BUY chain: price(-N) − price(-1) must be at least this price distance (not dollars). "
        "0 = off. Example: -5 close 4340, -1 close 4331 → net move 9."
    ),
    "context_sell_min_net_move": (
        "Custom SELL chain: price(-1) − price(-N) must be at least this price distance (not dollars). "
        "0 = off. Example: -5 close 4331, -1 close 4340 → net move 9."
    ),
    "context_enable_buy": (
        "Turn BUY setups on. Wick on = classic green hammer. "
        "Wick off = signal body ≤ Body % (any color); previous candle must be red. "
        "Prior closes must stay at or above candle low."
    ),
    "context_enable_sell": (
        "Turn SELL setups on. Wick on = inverted red hammer. "
        "Wick off = signal body ≤ Body % (any color); previous candle must be green. "
        "Prior closes must stay at or below candle high."
    ),
    "entry_pullback_pct": (
        "After the signal, do not enter at the normal entry. Wait for price to move this "
        "percent of the SL distance toward the stop, then enter there. "
        "You can set any value from 0 up to 100 (examples: 20, 35, 40, 50). "
        "0 = no pullback: market entry, same results as Hammer with candles. "
        "Blank = default 35. "
        "BUY example: entry 4010, SL 4000 → 35% wait at 4006.5; 20% wait at 4008. "
        "Target still uses signal entry × RR (4010 + 2×10 = 4030 if RR=2) — pullback does not move TP. "
        "SELL is the mirror (wait for a rise toward the high SL). "
        "Only used by Hammer with candle 35%."
    ),
    "buy_require_wick": (
        "On (default): BUY needs a classic hammer (long lower wick) that closes green.\n"
        "Off: ignore wick shape AND signal candle color. BUY when the previous candle is RED "
        "and the signal body is at most Body % of range (e.g. Body % = 10)."
    ),
    "sell_require_wick": (
        "On (default): SELL needs an inverted hammer (long upper wick) that closes red.\n"
        "Off: ignore wick shape AND signal candle color. SELL when the previous candle is GREEN "
        "and the signal body is at most Body % of range (e.g. Body % = 10)."
    ),
    "buy_min_lower_wick_enabled": (
        "Extra BUY filter (off by default). On: the signal candle's LOWER wick must be at "
        "least 'Min lower wick %' of the candle range (High − Low), otherwise the BUY is skipped.\n"
        "Works with Require wick shape on or off. Used by Hammer with candles and Hammer with candle 35%."
    ),
    "buy_min_lower_wick_pct": (
        "Minimum lower wick as % of range for BUY (e.g. 35 or 40). "
        "Example: High 110, Low 100, body bottom 104 → lower wick 4 = 40% → passes at 35, fails at 45."
    ),
    "sell_min_upper_wick_enabled": (
        "Extra SELL filter (off by default). On: the signal candle's UPPER wick must be at "
        "least 'Min upper wick %' of the candle range (High − Low), otherwise the SELL is skipped.\n"
        "Works with Require wick shape on or off. Used by Hammer with candles and Hammer with candle 35%."
    ),
    "sell_min_upper_wick_pct": (
        "Minimum upper wick as % of range for SELL (e.g. 35 or 40). "
        "Example: High 110, Low 100, body top 106 → upper wick 4 = 40% → passes at 35, fails at 45."
    ),
    "classic_red": "When a CLASSIC hammer (long lower wick) closes red: BUY, SELL, or NO (skip).",
    "inverted_green": "When an INVERTED hammer (long upper wick) closes green: BUY, SELL, or NO (skip).",
    "inverted_red": "When an INVERTED hammer (long upper wick) closes red: BUY, SELL, or NO (skip).",
    "enable_classic_hammer": "Legacy — set Classic green and Classic red to NO to turn classic off.",
    "enable_inverted_hammer": "Legacy — set Inverted green and Inverted red to NO to turn inverted off.",
    "classic_hammer_allow_buy": "Legacy — use Classic green/red = BUY instead.",
    "classic_hammer_allow_sell": "Legacy — use Classic green/red = SELL instead.",
    "inverted_hammer_allow_buy": "Legacy — use Inverted green/red = BUY instead.",
    "inverted_hammer_allow_sell": "Legacy — use Inverted green/red = SELL instead.",
    "indicators_st_enabled": "Compute SuperTrend and show it in Pattern In Context; optional backtest filter.",
    "indicators_vwap_enabled": "Compute session VWAP (resets daily) and show it in Pattern In Context; optional backtest filter.",
    "indicators_rolling_vwap_period": (
        "Number of bars in the Rolling VWAP window on the same timeframe as the run "
        "(e.g. 20 on 3m = last 20 three-minute bars). Does not reset at the day."
    ),
    "indicators_rolling_vwap_apply_filter": (
        "On: BUY only if close is above Rolling VWAP; SELL only if close is below. "
        "Off: still drawn on inspect charts, but does not block trades."
    ),
    "indicators_rsi_period": "Wilder RSI length on close. Default 14 (same as TradingView RSI).",
    "indicators_rsi_buy_above": (
        "BUY only if RSI is strictly above this level (example 50). "
        "Independent from the sell level."
    ),
    "indicators_rsi_sell_below": (
        "SELL only if RSI is strictly below this level (example 60). "
        "Independent from the buy level."
    ),
    "indicators_rsi_apply_filter": (
        "On: block BUY when RSI is at or below the buy level, and block SELL when RSI is at or above the sell level."
    ),
    "indicators_macd_fast": "Fast EMA length on close. Default 12. Must be smaller than the slow period.",
    "indicators_macd_slow": "Slow EMA length on close. Default 26. MACD line = fast EMA − slow EMA.",
    "indicators_macd_signal": "Length of the signal line (average of the MACD line). Default 9.",
    "indicators_macd_rule": (
        "Line vs signal: BUY if MACD > signal, SELL if MACD < signal. "
        "Line vs zero: BUY if MACD > 0, SELL if MACD < 0. "
        "Signal AND zero: both. "
        "Crossed recently: BUY only if MACD crossed above signal within the last N candles (SELL: crossed below)."
    ),
    "indicators_macd_cross_bars": (
        "Only for the rule “Crossed signal line recently”: the crossover must be on the signal candle "
        "or one of the N − 1 candles before it. 1 = crossover on the signal candle itself."
    ),
    "indicators_macd_source": (
        "TradingView: signal line is an EMA of MACD (TradingView MACD). "
        "MT5: signal line is a simple average of MACD (MT5 built-in MACD). Values differ slightly."
    ),
    "indicators_macd_apply_filter": (
        "On: block trades that fail the chosen MACD rule (backtest + live). Off: MACD is computed and logged only."
    ),
    "entry_rule": (
        "Classic hammer entry: next candle open/close, or this candle’s close / high / low. "
        "Backtest: a close / high / low price only fills once price trades there "
        "(limit below / breakout stop above for BUY); unfilled setups are listed as ignored."
    ),
    "entry_offset": (
        "Classic hammer: extra $ added to the classic entry price. "
        "Backtest: a non-zero offset only fills once price trades at that level."
    ),
    "sl_mode": (
        "Stop anchor: CANDLE_EXTREME = signal candle low (BUY) or high (SELL) plus buffer. "
        "FIXED_FROM_ENTRY = entry price minus/plus Fixed SL Distance ($). "
        "Live keeps this SL price absolute — it must not slide when the fill differs from "
        "strategy entry (entry offset / market ask)."
    ),
    "sl_fixed_distance": "Price distance from entry when Stop Loss Mode is Fixed from entry (e.g. 5.0 on XAUUSD).",
    "buffer_mode": "Classic hammer: extra SL room type when Stop Loss Mode is Candle extreme.",
    "sl_buffer_pct": "Classic hammer: extra SL room as % (when Buffer Mode is percent-based).",
    "sl_buffer_flat": (
        "Classic hammer: extra SL room beyond the candle extreme as a flat $ "
        "(BUY: low − flat; SELL: high + flat). Does not move entry. "
        "Live must place this same SL — never shrink it toward the fill."
    ),
    "inverted_sl_mode": "Inverted / SELL stop anchor — same choices as classic Stop Loss Mode.",
    "inverted_sl_fixed_distance": "Fixed SL distance ($) for inverted/SELL when using Fixed from entry.",
    "inverted_entry_rule": (
        "Inverted hammer entry — separate from Classic. "
        "Do not reuse Classic HAMMER_HIGH here unless you really want the long-wick tip. "
        "Backtest: a close / high / low price only fills once price trades there."
    ),
    "inverted_entry_offset": (
        "Inverted hammer: extra $ added to the inverted entry price. "
        "Backtest: a non-zero offset only fills once price trades at that level."
    ),
    "inverted_buffer_mode": "Inverted hammer stop-loss buffer type.",
    "inverted_sl_buffer_pct": "Inverted hammer: extra SL room as % (when inverted Buffer Mode is percent-based).",
    "inverted_sl_buffer_flat": "Inverted hammer: extra SL room as a flat $ (when inverted Buffer Mode is flat).",
    "actual_buffer": (
        "Actual Buffer: the buffer protects the stop but does not stretch the target.\n\n"
        "Off (normal): Target = Entry + RR × (Entry → SL, buffer included).\n"
        "On: Target = Entry + RR × (Entry → candle low). The SL still includes the buffer.\n\n"
        "Example BUY, RR 2: entry 4040, candle low 4000 (40 points), buffer 10 → SL 3990 (50 points).\n"
        "• Off: target 4040 + 2 × 50 = 4140 (100 points).\n"
        "• On: target 4040 + 2 × 40 = 4120 (80 points). SL stays 3990, so you risk 50 to make 80.\n\n"
        "Max SL / Min SL and position size still use the full 50-point SL. "
        "Only works with Stop Loss Mode 'Signal candle low/high + buffer' (a fixed SL has no buffer)."
    ),
    "inverted_actual_buffer": (
        "Actual Buffer: the buffer protects the stop but does not stretch the target.\n\n"
        "Off (normal): Target = Entry − RR × (Entry → SL, buffer included).\n"
        "On: Target = Entry − RR × (Entry → candle high). The SL still includes the buffer.\n\n"
        "Example SELL, RR 2: entry 4000, candle high 4040 (40 points), buffer 10 → SL 4050 (50 points).\n"
        "• Off: target 4000 − 2 × 50 = 3900 (100 points).\n"
        "• On: target 4000 − 2 × 40 = 3920 (80 points). SL stays 4050, so you risk 50 to make 80.\n\n"
        "Max SL / Min SL and position size still use the full 50-point SL. "
        "Only works with Stop Loss Mode 'Signal candle low/high + buffer' (a fixed SL has no buffer)."
    ),
    "enable_risk_limit": ("On: trades whose stop-loss distance is above the timeframe's Max SL, or below its "
                          "Min SL (0 = no minimum), are skipped."),
    "reject_zero_or_negative_risk": "On: skip any trade where entry and stop-loss end up on the same side (zero or negative risk).",
    "symbol": "Instrument folder name under the Data Folder to backtest (e.g. EURUSD).",
    "data_root": (
        "Folder containing historical CSVs. Prefer Run Settings → Use data from "
        "(Live account) so this points at data/<account>/. "
        "Also supports legacy data/spot, data/futures, or data/SYMBOL."
    ),
    "market_data": (
        "Which CSV tree to backtest (default Spot):\n"
        "• Spot — data/spot/SYMBOL, or your existing data/SYMBOL folder\n"
        "• Futures — data/futures/SYMBOL\n"
        "• Both — run spot and futures in one backtest (tagged in results)\n"
        "No need to move folders; Spot still finds legacy data/SYMBOL."
    ),
    "start_date": "Only include candles on/after this date. Leave blank to use all available history.",
    "end_date": "Only include candles on/before this date. Leave blank to use all available history.",
    "max_forward_candles": "How many candles forward the backtest scans looking for the trade's exit before giving up.",
    "position_sizing_mode": (
        "Backtest only — pick how lot size / $ P&L is simulated:\n"
        "• FIXED_UNITS — every trade uses Position Size (lots/units). Equity does NOT change size.\n"
        "• FIXED_RISK_USD — every trade risks the same Fixed Risk $ (recommended). Equity does NOT compound size.\n"
        "• PERCENT_OF_EQUITY — risks % of current equity (this is the only compounding mode).\n"
        "Live MT5 uses the lot size on the Live panel, not these fields."
    ),
    "position_size": "Units/lots per trade when Position Sizing Mode is Fixed Units. Same size on every trade.",
    "fixed_risk_usd": "$ risked per trade when mode is Fixed Risk. Size = this $ / (entry − stop). Does not grow with wins.",
    "risk_pct_of_equity": "% of current equity risked per trade (Percent of Equity mode only). This is the compounding mode.",
    "usd_per_price_unit": "Dollar P/L for one price-unit move of one position unit. Read this from the broker contract specification; it is 1 only when one unit of price movement is worth $1 per unit.",
    "starting_capital": "Account the equity curve starts from. Used for % of equity sizing and for return % / drawdown.",
    "equity_floor_usd": "Percent of Equity only: stop taking new trades if equity falls to/below this.",
    "max_equity_multiple": "Percent of Equity only: never size off more than this × Starting Capital (stops runaway compounding).",
    "allow_overlapping_trades": "On: a new signal can open a trade while a previous one is still open.",
    "commission_per_trade": "Flat $ commission charged per trade, subtracted from P&L.",
    "slippage_usd": "Price movement applied against you on each side of the trade. It is converted to dollars using USD per Price Unit.",
    "spread_price_units": "Bid/ask spread paid across the round trip, in price units. It is converted to dollars using USD per Price Unit.",
}

# Hammer with candles: same tooltips as plain hammer fields, per BUY/SELL side.
for _side_prefix in ("buy", "sell"):
    for _base_name, _help_text in list(FIELD_HELP.items()):
        if _base_name in HAMMER_RATIO_FIELD_NAMES:
            FIELD_HELP[f"{_side_prefix}_{_base_name}"] = _help_text

SYMMETRIC_TOLERANCE_GROUPS = (
    ("body_tol_is_symmetric", "body_tol", "body_tol_lower", "body_tol_upper"),
    ("dominant_tol_is_symmetric", "dominant_wick_tol", "dominant_tol_lower", "dominant_tol_upper"),
    ("small_tol_is_symmetric", "small_wick_tol", "small_tol_lower", "small_tol_upper"),
)

# Which Run Settings fields matter for each position sizing mode (UI highlight only).
SIZING_MODE_ACTIVE_FIELDS: Dict[str, List[str]] = {
    "FIXED_UNITS": ["position_size", "starting_capital", "commission_per_trade", "slippage_usd"],
    "fixed_units": ["position_size", "starting_capital", "commission_per_trade", "slippage_usd"],
    "FIXED_RISK_USD": ["fixed_risk_usd", "starting_capital", "commission_per_trade", "slippage_usd"],
    "fixed_risk_usd": ["fixed_risk_usd", "starting_capital", "commission_per_trade", "slippage_usd"],
    "PERCENT_OF_EQUITY": [
        "risk_pct_of_equity", "starting_capital", "equity_floor_usd", "max_equity_multiple",
        "commission_per_trade", "slippage_usd",
    ],
    "percent_of_equity": [
        "risk_pct_of_equity", "starting_capital", "equity_floor_usd", "max_equity_multiple",
        "commission_per_trade", "slippage_usd",
    ],
}

PARAMETERS_GUIDE_TEXT = """
<b>Project goal</b><br>
Find hammer/doji setups on historical data, filter with indicators, compare position-sizing and RR/SL — then run the same signal rules live on MT5 (Windows).<br><br>

<b>What affects a trade signal</b> (backtest + live)<br>
• <b>Body / Wicks</b> — hammer shape percentages.<br>
• <b>Direction</b> — four choices: Classic green, Classic red, Inverted green, Inverted red. Each is BUY, SELL, or NO. Entry is the <i>next</i> bar.<br>
• <b>Hammer types</b> — a type is on if either of its color rows is Buy or Sell (NO + NO turns that type off).<br>
• <b>Entry / Exit</b> — Classic and Inverted each have their own entry rule and SL buffer. HAMMER_HIGH is candle high (wrong wick on inverted unless you set Inverted separately).<br>
• <b>Timeframes</b> — RR and max SL per TF, risk-limit toggles, and include-in-run checkboxes.<br>
• <b>Indicators</b> — add SuperTrend/VWAP; “Apply trade filter” must be on to block trades live/backtest.<br><br>

<b>Backtest only</b> (Run Settings tab)<br>
• <b>Position sizing</b> — FIXED_UNITS | FIXED_RISK_USD | PERCENT_OF_EQUITY (compare strategies).<br>
• Starting capital, equity floor, max equity multiple, overlap, commission, slippage, date range, max forward scan.<br>
• Outputs: CSV ledger with position_size, risk_usd, pnl_usd per exit model.<br><br>

<b>Live only</b> (Live panel + Live settings)<br>
• Symbol, timeframe, lots, magic, dry run, daily loss/trade caps — not backtest sizing fields.<br><br>

<b>Presets (v2 JSON)</b><br>
Save/load includes trade_rules, backtest block, indicators, all field widgets, and timeframe RR/SL — use for client sign-off.
"""

# Results table row/column tints (BUY / SELL / candle_bias exit model).
RESULT_BG_BUY = QColor("#D7F5DD")
RESULT_BG_SELL = QColor("#FADBD8")
RESULT_BG_CANDLE_BIAS = QColor("#D2E3FC")
RESULT_BG_NEUTRAL = QColor("#FFFFFF")
# Trade ledger text: win / loss (direction stays on row background).
RESULT_FG_WIN = QColor("#137333")
RESULT_FG_LOSS = QColor("#C5221F")
TRADE_LEDGER_DISPLAY_MAX_ROWS = 2500

RESULTS_MAX_SL_NOTE = (
    '<br><b>Max SL</b> caps the stop <b>distance</b>; a normal SL loss = distance × position size. '
    '<b>Gap Past Sl Losses</b> = the market opened beyond the SL (weekend / news gap), so the '
    'exit is that open price — like an MT5 stop — and the loss can be bigger than Max SL × size. '
    'Trades tab → sort <b>biggest loss first</b> and read <b>Exit Reason</b>.'
    '<br><b>Trades Where Models Differ</b> = trades where ONE candle touched both SL and TP '
    '(or the pullback fill and TP), so the order inside that candle is unknown: worst case takes SL, '
    'best case takes TP, candle bias follows the candle colour. On every other trade the first level '
    'touched decides, the same in all three. <b>0 here means Best / Candle Bias / Worst are '
    'identical — that is correct, not a bug.</b> Trades tab → <b>Models Disagree</b> = true marks them.'
)


def _normalize_result_label(val) -> str:
    if val is None:
        return ""
    return str(val).strip().upper().replace(" ", "_")


def result_tint_for_row(row: Dict[str, Any]) -> Optional[QColor]:
    """
    Row background for metrics / trade tables.
    Candle-bias exit model wins over direction when both are present.
    """
    exit_model = _normalize_result_label(row.get("exit_model"))
    if exit_model == "CANDLE_BIAS":
        return RESULT_BG_CANDLE_BIAS
    direction = _normalize_result_label(row.get("direction"))
    group = _normalize_result_label(row.get("group"))
    side = direction or group
    if side == "BUY":
        return RESULT_BG_BUY
    if side == "SELL":
        return RESULT_BG_SELL
    return None


def result_fg_for_outcome(row: Dict[str, Any]) -> Optional[QColor]:
    """Trade text color from outcome: WIN = green, LOSS = red."""
    outcome = _normalize_result_label(row.get("outcome"))
    if outcome == "WIN":
        return RESULT_FG_WIN
    if outcome == "LOSS":
        return RESULT_FG_LOSS
    return None


def result_tint_for_exit_model_column(exit_model_name: str) -> Optional[QColor]:
    if _normalize_result_label(exit_model_name) == "CANDLE_BIAS":
        return RESULT_BG_CANDLE_BIAS
    return None


def _parameter_error_text(e: Exception) -> str:
    # zlib "incorrect header check" = the one-file exe was replaced under this
    # running window, so every later lazy import reads garbage.
    if "while decompressing data" in str(e):
        return (
            "Hammer was updated while this window was open, so this window can no "
            "longer load its program files.\n\n"
            "Close every Hammer window (also end HammerRuntime.exe in Task Manager "
            "if it is still listed), then open Hammer again."
        )
    return f"Could not read parameters:\n{e}"


def _table_item(
    text: str,
    background: Optional[QColor] = None,
    foreground: Optional[QColor] = None,
) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    if background is not None:
        item.setBackground(background)
    if foreground is not None:
        item.setForeground(foreground)
    return item


def _configure_table_widget_mac(table: QTableWidget):
    """Reduce NSTableView + dock reparent crashes on macOS."""
    if sys.platform != "darwin":
        return
    table.setAttribute(Qt.WA_MacShowFocusRect, False)
    table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)


# ============================================================================
# MODERN QT STYLESHEET -- gives the "finished" look the client asked for
# ============================================================================
def _stylesheet_font_family() -> str:
    if sys.platform == "darwin":
        return "'Helvetica Neue', Arial, sans-serif"
    return "'Segoe UI', 'Helvetica Neue', Arial, sans-serif"


def _stylesheet_mono_font_family() -> str:
    if sys.platform == "darwin":
        return "Menlo, monospace"
    return "Consolas, monospace"


STYLESHEET = """
/* Page chrome only — do NOT paint every QWidget grey (that boxed every field label). */
QMainWindow, QDialog {
    background-color: #F3F5F7;
    font-family: @@APP_FONT@@;
    font-size: 13px;
    color: #202124;
}
/* Opaque base — transparent QWidget paints BLACK on some Windows/Qt6 GPU paths */
QWidget {
    font-family: @@APP_FONT@@;
    font-size: 13px;
    color: #202124;
    background-color: #F3F5F7;
}
QLabel, QCheckBox, QRadioButton {
    background-color: transparent;
}
QMenu, QMenuBar, QToolTip, QMessageBox, QInputDialog {
    background-color: #FFFFFF;
    color: #202124;
}
QMenu::item:selected { background-color: #E6F4EA; color: #188038; }
QAbstractScrollArea {
    background-color: #FFFFFF;
    border: none;
}
QPlainTextEdit, QTextEdit {
    background-color: #FFFFFF;
    color: #202124;
}
QGroupBox {
    background-color: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 10px;
    margin-top: 16px; padding: 14px; font-weight: 600; font-size: 13.5px; color: #202124;
}
QGroupBox::title { subcontrol-origin: margin; left: 14px; padding: 0 8px; color: #188038; }

/* ---- Tabs: sized to fit their text, never truncated ---- */
QTabWidget::pane { border: 1px solid #DDE1E6; border-radius: 10px; background: #FFFFFF; top: -1px; }
QTabWidget::tab-bar { alignment: left; }
QTabBar { qproperty-drawBase: 0; }
QTabBar::tab {
    background: #E9ECEF; color: #444B52; padding: 10px 20px; margin-right: 4px;
    border-top-left-radius: 8px; border-top-right-radius: 8px; font-weight: 600;
    font-size: 12.5px; min-width: 80px;
}
QTabBar::tab:selected { background: #FFFFFF; color: #188038; font-weight: 700; border: 1px solid #DDE1E6; border-bottom: none; }
QTabBar::tab:hover:!selected { background: #F1F3F4; color: #188038; }

/* ---- Inputs ---- */
QLineEdit, QComboBox, QTimeEdit, QSpinBox, QDoubleSpinBox {
    border: 1px solid #D2D6DB; border-radius: 6px; padding: 7px 10px;
    background: #FFFFFF; selection-background-color: #34A853; selection-color: white;
    font-size: 13.5px; font-weight: 500;
}
QLineEdit:hover, QComboBox:hover, QTimeEdit:hover { border: 1px solid #9AA0A6; }
QLineEdit:focus, QComboBox:focus, QTimeEdit:focus { border: 1.5px solid #34A853; }
QLineEdit:disabled, QComboBox:disabled, QTimeEdit:disabled { background: #F1F3F4; color: #9AA0A6; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox::down-arrow {
    image: none; width: 0; height: 0;
    border-left: 4px solid transparent; border-right: 4px solid transparent;
    border-top: 5px solid #5F6368; margin-right: 10px;
}
QComboBox QAbstractItemView {
    border: 1px solid #D2D6DB; border-radius: 6px; background: #FFFFFF;
    selection-background-color: #34A853; selection-color: #FFFFFF; outline: none;
    padding: 2px;
}

/* ---- Buttons: green, primary action colour, with hover/press states ---- */
QPushButton {
    background-color: #34A853; color: white; border: none; border-radius: 7px;
    padding: 11px 24px; font-weight: 700; font-size: 14px;
}
QPushButton:hover { background-color: #2E9549; }
QPushButton:pressed { background-color: #257A3C; }
QPushButton:disabled { background-color: #BDC1C6; color: #F1F1F1; }
QPushButton#previewSideToggle {
    background-color: #FFFFFF;
    color: #1A1A1A;
    border: 1px solid #DADCE0;
    padding: 6px 12px;
    border-radius: 6px;
}
QPushButton#previewSideToggle:hover { background-color: #F1F3F4; }
QPushButton#previewSideToggle:checked {
    background-color: #E6F4EA;
    border-color: #188038;
    color: #188038;
    font-weight: bold;
}
QPushButton#tfModeToggle {
    background-color: #FFFFFF;
    color: #5F6368;
    border: 1px solid #DADCE0;
    padding: 8px 22px;
    font-size: 13px;
    font-weight: 600;
}
QPushButton#tfModeToggle[side="left"] {
    border-top-left-radius: 18px;
    border-bottom-left-radius: 18px;
    border-top-right-radius: 0px;
    border-bottom-right-radius: 0px;
    margin-right: -1px;
}
QPushButton#tfModeToggle[side="right"] {
    border-top-right-radius: 18px;
    border-bottom-right-radius: 18px;
    border-top-left-radius: 0px;
    border-bottom-left-radius: 0px;
}
QPushButton#tfModeToggle:hover { background-color: #F1F3F4; }
QPushButton#tfModeToggle:checked {
    background-color: #188038;
    border-color: #188038;
    color: #FFFFFF;
    font-weight: 700;
}
QPushButton#secondaryButton {
    background-color: #FFFFFF; color: #188038; border: 1.5px solid #34A853;
    font-weight: 600; padding: 8px 18px; font-size: 12px;
}
QPushButton#secondaryButton:hover { background-color: #E6F4EA; }
QPushButton#secondaryButton:pressed { background-color: #CEEAD6; }

/* ---- Tables ---- */
QTableWidget {
    background: #FFFFFF; alternate-background-color: #F7F9FA; gridline-color: #EDEDED;
    border: 1px solid #DDE1E6; border-radius: 8px; font-size: 12.5px;
}
QTableWidget::item { padding: 3px; }
QTableWidget::item:selected { background-color: #C2E7FF; color: #202124; }
QHeaderView::section {
    background-color: #34A853; color: white; padding: 7px; border: none; font-weight: 700; font-size: 12px;
}
QLineEdit#tableNumberInput {
    border: 1px solid transparent; border-radius: 5px; background: transparent;
    font-size: 14px; font-weight: 700; color: #202124; padding: 4px 6px;
}
QLineEdit#tableNumberInput:hover { border: 1px solid #D2D6DB; background: #FFFFFF; }
QLineEdit#tableNumberInput:focus { border: 1.5px solid #34A853; background: #FFFFFF; }

QProgressBar { border: 1px solid #DDE1E6; border-radius: 6px; text-align: center; background: #F1F3F4; height: 10px; }
QProgressBar::chunk { background-color: #34A853; border-radius: 6px; }
QScrollArea { border: none; background-color: #F3F5F7; }
QScrollArea > QWidget > QWidget { background-color: #F3F5F7; }

QCheckBox { spacing: 8px; font-size: 12.5px; background: transparent; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 4px; border: 1.5px solid #9AA0A6; background: #FFFFFF; }
QCheckBox::indicator:hover { border: 1.5px solid #34A853; }
QCheckBox::indicator:checked { background-color: #34A853; border: 1.5px solid #34A853; image: url(checkicon:checkmark.png); }
QRadioButton { background: transparent; spacing: 8px; font-size: 12.5px; }

QLabel#sectionHint { color: #5F6368; font-size: 11.5px; background: transparent; }
QFrame#topBar { background-color: #FFFFFF; border-bottom: 1px solid #DDE1E6; }
QFrame#candleCard { background-color: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 10px; }

QFrame#liveHero {
    background-color: transparent; border: none;
    padding: 0px;
}
QLabel#liveHeroTitle { font-size: 15px; font-weight: 700; color: #188038; }
QLabel#liveStepChip {
    background-color: transparent; color: #5F6368; border: none;
    padding: 0px; font-size: 11.5px; font-weight: 600;
}
QFrame#liveControlBar {
    background-color: transparent; border: none;
    padding: 0px;
}
QFrame#liveNotifyBar {
    background-color: transparent; border: none;
    padding: 0px;
}
QLabel#liveNotifyTitle { font-size: 12.5px; font-weight: 700; color: #188038; }
QLabel#liveNotifyStatus {
    background-color: #F1F3F4; border: 1px solid #E8EAED; border-radius: 6px;
    padding: 3px 10px; font-size: 11px; font-weight: 600; color: #5F6368;
}
QLabel#liveNotifyStatus[ready="true"] {
    background-color: #E6F4EA; border-color: #CEEAD6; color: #188038;
}
QLabel#liveStatusBadge {
    background-color: #F1F3F4; border: 1px solid #DDE1E6; border-radius: 8px;
    padding: 10px 14px; font-size: 12.5px; font-weight: 600; color: #444B52;
}
QLabel#liveStatusChip {
    border-radius: 6px; padding: 5px 10px; font-size: 11.5px; font-weight: 700;
    background-color: #F1F3F4; border: 1px solid #E8EAED; color: #5F6368;
}
QLabel#liveStatusChip[tone="ok"] {
    background-color: #E6F4EA; border-color: #CEEAD6; color: #137333;
}
QLabel#liveStatusChip[tone="run"] {
    background-color: #E8F0FE; border-color: #D2E3FC; color: #1967D2;
}
QLabel#liveStatusChip[tone="warn"] {
    background-color: #FEF7E0; border-color: #FDE293; color: #B06000;
}
QLabel#liveStatusChip[tone="bad"] {
    background-color: #FCE8E6; border-color: #F5C6C2; color: #C5221F;
}
QToolButton#infoHintButton {
    font-size: 13px; font-weight: 700; color: #1967D2;
    border: 1px solid #D2E3FC; border-radius: 11px; background: #E8F0FE;
    padding: 0px;
}
QToolButton#infoHintButton:hover { background: #D2E3FC; }
QToolButton#liveAdvancedToggle {
    border: none; background: transparent; font-size: 12.5px; font-weight: 700;
    color: #3C4043; text-align: left; padding: 2px 0;
}
QToolButton#liveAdvancedToggle:hover { color: #188038; }

QLabel#liveSummaryCard {
    background-color: transparent; border: none;
    padding: 4px 0px; font-size: 12px; color: #5F6368; line-height: 140%;
}
QLabel#previewSummary {
    color: #5F6368; font-size: 11.5px; background: transparent; border: none;
}
QPlainTextEdit, QTextBrowser, QTextEdit {
    background: #FFFFFF; border: 1px solid #E8EAED; border-radius: 8px;
    color: #202124;
}
QPlainTextEdit#liveLogConsole {
    font-family: @@MONO_FONT@@; font-size: 11.5px;
    background: #FAFBFC; border: 1px solid #E8EAED; border-radius: 8px; padding: 8px;
}
QTabWidget { background: transparent; }
QStatusBar { background: #FFFFFF; }
QGroupBox#liveLogGroup { margin-top: 12px; }

QLabel#fieldLabel {
    color: #3C4043; font-size: 12.5px; font-weight: 600;
    background-color: transparent;
}
QLabel#appStatus {
    color: #188038; font-size: 12.5px; font-weight: 600;
}
QLabel#emptyState {
    color: #80868B; font-size: 13px; padding: 24px;
    background: #FAFBFC; border: 1px dashed #DDE1E6; border-radius: 10px;
}
QFrame#paramsHeader {
    background: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 10px;
    padding: 4px 12px;
}
QFrame#resultsToolbar {
    background: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 10px;
    padding: 8px 10px;
}
QPushButton#primaryRunButton {
    min-height: 20px; padding: 12px 28px; font-size: 15px;
}
QPushButton#liveStartButton {
    min-width: 120px;
}
QStatusBar#appStatusBar {
    background: #FFFFFF; border-top: 1px solid #DDE1E6; color: #444B52; font-size: 12px;
}
QTabWidget#mainParamTabs QTabBar::tab { padding: 8px 16px; min-width: 72px; }
QTabWidget#resultsMainTabs QTabBar::tab { padding: 9px 18px; }

QScrollBar:vertical { background: #F3F5F7; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #C7CBD1; border-radius: 5px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: #34A853; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QToolTip {
    background-color: #202124; color: #FFFFFF; border: 1px solid #34A853;
    border-radius: 5px; padding: 6px 9px; font-size: 12px;
}

/* ---- Menu bar / View menu ---- */
QMenuBar { background-color: #FFFFFF; border-bottom: 1px solid #DDE1E6; padding: 2px; }
QMenuBar::item { padding: 6px 12px; background: transparent; border-radius: 5px; }
QMenuBar::item:selected { background-color: #E6F4EA; color: #188038; }
QMenu { background-color: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 6px; padding: 4px; }
QMenu::item { padding: 6px 20px; border-radius: 4px; }
QMenu::item:selected { background-color: #E6F4EA; color: #188038; }

/* ---- Dock widgets: draggable/floatable/resizable panels ---- */
QDockWidget { font-weight: 700; font-size: 12.5px; color: #202124; }
QDockWidget > QWidget { background-color: #F3F5F7; }
QDockWidget::title {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #FFFFFF, stop:1 #EEF0F2);
    padding: 10px 12px; text-align: left;
    border-bottom: 2px solid #34A853;
    border-top-left-radius: 8px; border-top-right-radius: 8px;
}
QDockWidget::close-button, QDockWidget::float-button {
    background: transparent; border: none; padding: 2px; icon-size: 13px;
}

/* ---- Panel dividers: wide enough to actually grab and drag.
   Without this rule the native separator is ~1px and users think
   the panels are not resizable at all. ---- */
QMainWindow::separator {
    background: #DDE1E6;
    width: 7px;    /* separator between side-by-side panels */
    height: 7px;   /* separator between stacked panels */
    border-radius: 3px;
}
QMainWindow::separator:hover {
    background: #34A853;
}

/* ---- Pattern-In-Context timeframe tabs: 7 tabs need to fit in a
   narrower dock, so give this specific tab bar tighter sizing than
   the main parameter tabs. ---- */
QTabWidget#contextTimeframeTabs QTabBar::tab {
    min-width: 40px; padding: 7px 10px; font-size: 11.5px;
}

/* ---- Parameter typed wrong (comma, letter, empty…): red until fixed ---- */
QLineEdit[invalidInput="true"], QLineEdit[invalidInput="true"]:hover,
QLineEdit[invalidInput="true"]:focus,
QLineEdit#tableNumberInput[invalidInput="true"],
QLineEdit#tableNumberInput[invalidInput="true"]:hover,
QLineEdit#tableNumberInput[invalidInput="true"]:focus {
    border: 2px solid #C5221F; background: #FCE8E6;
}
"""
STYLESHEET = STYLESHEET.replace("@@APP_FONT@@", _stylesheet_font_family())
STYLESHEET = STYLESHEET.replace("@@MONO_FONT@@", _stylesheet_mono_font_family())


# ============================================================================
# CANDLE PREVIEW WIDGET -- Qt equivalent of the Tkinter Canvas drawing
# ============================================================================
class CandleWidget(QWidget):
    """
    Paints ONE candle from explicit body/dominant/small percentages.
    This is the Qt equivalent of dashboard.py's _draw_candle_on_canvas --
    same math (proportional body/wick heights from the three
    percentages), just using QPainter instead of Tkinter Canvas calls.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.body_pct = 20.0
        self.dominant_pct = 60.0
        self.small_pct = 20.0
        self.wick_side = "LOWER"
        self.is_green = True
        self.setMinimumSize(120, 160)

    def set_shape(self, body_pct, dominant_pct, small_pct, wick_side, is_green):
        self.body_pct = body_pct
        self.dominant_pct = dominant_pct
        self.small_pct = small_pct
        self.wick_side = wick_side
        self.is_green = is_green
        self.update()  # triggers a repaint

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor("#FFFFFF"))
        painter.setPen(QPen(QColor("#CCCCCC"), 1))
        painter.drawRect(0, 0, w - 1, h - 1)

        total = self.body_pct + self.dominant_pct + self.small_pct
        if total <= 0:
            return

        body_frac = self.body_pct / total
        dominant_frac = self.dominant_pct / total
        small_frac = self.small_pct / total

        margin = max(10, h * 0.08)
        usable_h = h - 2 * margin
        center_x = w // 2
        # Cap body width so a wide, short dock (e.g. floated panel) does not draw a flat green bar.
        body_width = min(max(20, w * 0.35), max(28, h * 0.5))

        body_h = max(4.0, usable_h * body_frac)
        dominant_h = max(4.0, usable_h * dominant_frac)
        small_h = max(2.0, usable_h * small_frac)

        long_wick_on_bottom = (self.wick_side != "UPPER")

        if long_wick_on_bottom:
            small_top = margin
            body_top = margin + small_h
            body_bottom = body_top + body_h
            dominant_bottom = body_bottom + dominant_h
        else:
            dominant_top = margin
            body_top = margin + dominant_h
            body_bottom = body_top + body_h
            small_bottom = body_bottom + small_h

        body_color = QColor("#2ECC71") if self.is_green else QColor("#E74C3C")
        wick_pen = QPen(QColor("#555555"), 2)

        painter.setPen(wick_pen)
        if long_wick_on_bottom:
            painter.drawLine(center_x, int(small_top), center_x, int(body_top))
            painter.drawLine(center_x, int(body_bottom), center_x, int(dominant_bottom))
        else:
            painter.drawLine(center_x, int(dominant_top), center_x, int(body_top))
            painter.drawLine(center_x, int(body_bottom), center_x, int(small_bottom))

        painter.setPen(QPen(QColor("#333333"), 1.5))
        painter.setBrush(QBrush(body_color))
        painter.drawRect(int(center_x - body_width / 2), int(body_top),
                          int(body_width), int(body_bottom - body_top))


# ============================================================================
# PATTERN-IN-CONTEXT CHART -- shows the signal candle inside a small
# illustrative trade setup (downtrend -> signal -> entry -> uptrend to a
# profit target), one per timeframe, so the client can see how the
# parameters they're setting translate into an actual trade idea instead
# of an isolated candle shape. Modeled on the reference chart the client
# provided (SELL / PROFIT / RESISTANCE / SUPPORT / BUY annotations).
#
# This is a conceptual guide, not real price data -- there is no chart
# to draw from until a backtest actually runs. The lead-in/trail-out
# candles are a fixed illustrative shape; only the signal candle (shape +
# colour) and the RR/SL caption are driven by the live parameter values,
# per timeframe.
#
# add_overlay() is a deliberate extension point: future indicator
# overlays (moving averages, etc.) can be added here later without
# touching the rest of the chart.
# ============================================================================
class PatternContextChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(260, 210)
        self.body_pct = 20.0
        self.dominant_pct = 60.0
        self.small_pct = 20.0
        self.wick_side = "LOWER"
        self.is_green = True
        self.rr_multiple = 2.0
        self.max_sl_usd = 50.0
        self.timeframe_label = "1h"
        self.is_doji = False
        self.doji_style = ""
        self.preview_show_st = False
        self.preview_st_bullish = True
        self.preview_show_vwap = False
        self.preview_price_above_vwap = True
        self.preview_show_rolling_vwap = False
        self.preview_price_above_rolling_vwap = True
        self.preview_show_rsi = False
        self.preview_rsi_ok = True
        self.preview_trade_side = "BUY"
        self.context_lookback = 5
        self.entry_rule = "NEXT_CANDLE_OPEN"
        self.entry_offset = 0.0
        self.buffer_mode = "PERCENT_OF_RANGE"
        self.sl_buffer_pct = 5.0
        self.sl_buffer_flat = 0.0
        self.sl_mode = logic.StopLossMode.CANDLE_EXTREME.value
        self.sl_fixed_distance = 5.0
        self.entry_pullback_pct = 0.0
        self.actual_buffer = False
        self._context_trade_side = None
        self._overlays = []
        self._lead_candles = []
        self._trail_candles = []
        self._context_timeframe = None
        self._regenerate_context_candles("1h")

    def set_data(self, body_pct, dominant_pct, small_pct, wick_side, is_green,
                 rr_multiple, max_sl_usd, timeframe_label, is_doji=False, doji_style="",
                 preview_show_st=False, preview_st_bullish=True,
                 preview_show_vwap=False, preview_price_above_vwap=True,
                 preview_show_rolling_vwap=False, preview_price_above_rolling_vwap=True,
                 preview_show_rsi=False, preview_rsi_ok=True,
                 preview_trade_side="BUY",
                 context_lookback=5,
                 entry_rule="NEXT_CANDLE_OPEN",
                 entry_offset=0.0,
                 buffer_mode="PERCENT_OF_RANGE",
                 sl_buffer_pct=5.0,
                 sl_buffer_flat=0.0,
                 sl_mode=logic.StopLossMode.CANDLE_EXTREME.value,
                 sl_fixed_distance=5.0,
                 entry_pullback_pct=0.0,
                 actual_buffer=False):
        self.body_pct = body_pct
        self.dominant_pct = dominant_pct
        self.small_pct = small_pct
        self.wick_side = wick_side
        self.is_green = is_green
        self.is_doji = is_doji
        self.doji_style = doji_style or ""
        self.preview_show_st = preview_show_st
        self.preview_st_bullish = preview_st_bullish
        self.preview_show_vwap = preview_show_vwap
        self.preview_price_above_vwap = preview_price_above_vwap
        self.preview_show_rolling_vwap = preview_show_rolling_vwap
        self.preview_price_above_rolling_vwap = preview_price_above_rolling_vwap
        self.preview_show_rsi = preview_show_rsi
        self.preview_rsi_ok = preview_rsi_ok
        self.preview_trade_side = preview_trade_side or "BUY"
        try:
            raw_lb = 0 if context_lookback is None else context_lookback
            self.context_lookback = max(0, min(60, int(raw_lb)))
        except (TypeError, ValueError):
            self.context_lookback = 5
        self.entry_rule = str(entry_rule or "NEXT_CANDLE_OPEN")
        try:
            self.entry_offset = float(entry_offset or 0.0)
        except (TypeError, ValueError):
            self.entry_offset = 0.0
        self.buffer_mode = str(buffer_mode or "PERCENT_OF_RANGE")
        try:
            self.sl_buffer_pct = float(sl_buffer_pct or 0.0)
        except (TypeError, ValueError):
            self.sl_buffer_pct = 0.0
        try:
            self.sl_buffer_flat = float(sl_buffer_flat or 0.0)
        except (TypeError, ValueError):
            self.sl_buffer_flat = 0.0
        raw_sl_mode = sl_mode if sl_mode is not None else logic.StopLossMode.CANDLE_EXTREME.value
        if isinstance(raw_sl_mode, logic.StopLossMode):
            raw_sl_mode = raw_sl_mode.value
        self.sl_mode = str(raw_sl_mode)
        try:
            self.sl_fixed_distance = float(sl_fixed_distance or 0.0)
        except (TypeError, ValueError):
            self.sl_fixed_distance = 0.0
        try:
            self.entry_pullback_pct = max(0.0, min(100.0, float(entry_pullback_pct or 0.0)))
        except (TypeError, ValueError):
            self.entry_pullback_pct = 0.0
        self.actual_buffer = bool(actual_buffer)
        self.rr_multiple = rr_multiple
        self.max_sl_usd = max_sl_usd
        self.timeframe_label = timeframe_label
        if (
            timeframe_label != self._context_timeframe
            or self.preview_trade_side != self._context_trade_side
            or self.context_lookback != getattr(self, "_last_context_lookback", None)
        ):
            self._regenerate_context_candles(timeframe_label, self.preview_trade_side)
            self._last_context_lookback = self.context_lookback
        self.update()

    def _regenerate_context_candles(self, timeframe_label: str, trade_side: str = "BUY"):
        choppiness = TIMEFRAME_CHOPPINESS.get(timeframe_label, 0.04)
        side_key = "SELL" if trade_side == "SELL" else "BUY"
        rng = random.Random(f"pattern-context::{timeframe_label}::{side_key}::{self.context_lookback}")
        n_lead = max(0, int(self.context_lookback or 0))
        # BUY: downtrend into signal at support, then rally toward resistance (TP up).
        # SELL: downtrend into signal, then continuation down toward support (TP down).
        self._lead_candles = (
            self._generate_leg(rng, 0.16, 0.80, n_lead, choppiness) if n_lead else []
        )
        if side_key == "SELL":
            self._trail_candles = self._generate_leg(rng, 0.78, 0.92, 5, choppiness)
        else:
            self._trail_candles = self._generate_leg(rng, 0.78, 0.20, 5, choppiness)
        self._context_timeframe = timeframe_label
        self._context_trade_side = side_key

    @staticmethod
    def _generate_leg(rng: random.Random, start_frac: float, end_frac: float,
                       n: int, choppiness: float):
        """n candles trending from start_frac to end_frac (y-fraction
        space; smaller = closer to resistance/top), with per-candle
        noise, body-size variation, and occasional counter-trend
        candles, all scaled by choppiness. Returns a list of
        (center_frac, body_half_frac, is_counter_trend)."""
        legs = []
        for i in range(n):
            t = (i + 1) / (n + 1)
            base = start_frac + (end_frac - start_frac) * t
            noise = rng.uniform(-1.0, 1.0) * choppiness * 2.4
            center = min(0.94, max(0.06, base + noise))
            body_half = 0.025 + choppiness * rng.uniform(1.2, 2.3)
            is_counter = rng.random() < min(0.34, choppiness * 3.4)
            legs.append((center, body_half, is_counter))
        return legs

    def add_overlay(self, draw_fn):
        """Hook for future indicator overlays: draw_fn(painter, plot_rect)."""
        self._overlays.append(draw_fn)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        w, h = self.width(), self.height()

        # ---- panel background: soft gradient + rounded border ----
        panel_path = QPainterPath()
        panel_path.addRoundedRect(0.5, 0.5, w - 1, h - 1, 10, 10)
        bg_gradient = QLinearGradient(0, 0, 0, h)
        bg_gradient.setColorAt(0.0, QColor("#FCFDFD"))
        bg_gradient.setColorAt(1.0, QColor("#F3F5F7"))
        painter.fillPath(panel_path, QBrush(bg_gradient))
        painter.setPen(QPen(QColor("#DDE1E6"), 1))
        painter.drawPath(panel_path)
        painter.setClipPath(panel_path)

        margin_x, margin_top, margin_bottom = 16, 28, 46
        plot_w = w - 2 * margin_x
        plot_top = margin_top
        plot_bottom = h - margin_bottom
        plot_h = plot_bottom - plot_top
        if plot_w <= 60 or plot_h <= 60:
            painter.end()
            return

        # ---- timeframe chip, top-left ----
        header_font = painter.font()
        header_font.setBold(True)
        header_font.setPointSize(9)
        painter.setFont(header_font)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor("#E6F4EA")))
        chip_w = QFontMetrics(header_font).horizontalAdvance(self.timeframe_label) + 16
        painter.drawRoundedRect(10, 8, chip_w, 18, 5, 5)
        painter.setPen(QPen(QColor("#188038")))
        painter.drawText(18, 21, self.timeframe_label)

        if self.is_doji and self.doji_style:
            style_label = self.doji_style.replace("_", " ").title()
            chip_text = f"Doji · {style_label}"
            style_font = painter.font()
            style_font.setBold(True)
            style_font.setPointSize(8)
            painter.setFont(style_font)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(QColor("#FEF7E0")))
            style_x = 10 + chip_w + 6
            style_chip_w = QFontMetrics(style_font).horizontalAdvance(chip_text) + 14
            painter.drawRoundedRect(style_x, 8, style_chip_w, 18, 5, 5)
            painter.setPen(QPen(QColor("#B06000")))
            painter.drawText(style_x + 7, 21, chip_text)
            trade_x = style_x + style_chip_w + 6
        else:
            trade_x = 10 + chip_w + 6

        side = self.preview_trade_side if self.preview_trade_side in ("BUY", "SELL") else ("BUY" if self.is_green else "SELL")
        if self.is_doji:
            chip2 = side
        elif self.wick_side in ("BODY", "BODY_ONLY"):
            chip2 = f"Body · {side}"
        else:
            variant = "Inv." if self.wick_side == "UPPER" else "Classic"
            chip2 = f"{variant} · {side}"
        side_font = painter.font()
        side_font.setBold(True)
        side_font.setPointSize(8)
        painter.setFont(side_font)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor("#E8F0FE")))
        chip2_w = QFontMetrics(side_font).horizontalAdvance(chip2) + 14
        painter.drawRoundedRect(trade_x, 8, chip2_w, 18, 5, 5)
        painter.setPen(QPen(QColor("#1A73E8")))
        painter.drawText(trade_x + 7, 21, chip2)

        # ---- faint horizontal grid, purely decorative depth ----
        painter.setPen(QPen(QColor("#ECEEF1"), 1))
        for frac in (0.25, 0.5, 0.75):
            gy = int(plot_top + frac * plot_h)
            painter.drawLine(int(margin_x), gy, int(w - margin_x), gy)

        n_lead, n_trail = len(self._lead_candles), len(self._trail_candles)
        total_candles = max(1, n_lead + 1 + n_trail)
        slot_w = plot_w / total_candles
        candle_w = max(4.0, slot_w * 0.5)

        def y_of(frac):
            return plot_top + frac * plot_h

        support_y = y_of(0.86)
        resistance_y = y_of(0.14)
        support_color = QColor("#188038")
        resistance_color = QColor("#B3261E")

        small_font = painter.font()
        small_font.setBold(True)
        small_font.setPointSize(7)
        painter.setFont(small_font)
        fm_small = QFontMetrics(small_font)

        def dashed_line_with_label(y, color, text, text_above):
            pen = QPen(color, 1, Qt.DashLine)
            pen.setDashPattern([4, 3])
            painter.setPen(pen)
            painter.drawLine(int(margin_x), int(y), int(w - margin_x), int(y))
            text_w = fm_small.horizontalAdvance(text)
            tx = int(w - margin_x - text_w)
            ty = int(y - 5) if text_above else int(y + 12)
            painter.setPen(QPen(color))
            painter.drawText(tx, ty, text)

        dashed_line_with_label(support_y, support_color, "Support", text_above=False)
        dashed_line_with_label(resistance_y, resistance_color, "Resistance", text_above=True)

        # ---- indicator preview lines (conceptual — not live market data) ----
        ind_font = painter.font()
        ind_font.setBold(True)
        ind_font.setPointSize(7)
        painter.setFont(ind_font)
        if self.preview_show_vwap:
            vwap_y = y_of(0.72 if self.preview_price_above_vwap else 0.88)
            vwap_pen = QPen(QColor("#1A73E8"), 1.6, Qt.DashLine)
            vwap_pen.setDashPattern([6, 4])
            painter.setPen(vwap_pen)
            painter.drawLine(int(margin_x), int(vwap_y), int(w - margin_x), int(vwap_y))
            painter.setPen(QPen(QColor("#1A73E8")))
            painter.drawText(int(margin_x + 4), int(vwap_y - 4), "VWAP")

        if self.preview_show_rolling_vwap:
            rv_y = y_of(0.60 if self.preview_price_above_rolling_vwap else 0.92)
            rv_pen = QPen(QColor("#9334E6"), 1.6, Qt.DashLine)
            rv_pen.setDashPattern([2, 4])
            painter.setPen(rv_pen)
            painter.drawLine(int(margin_x), int(rv_y), int(w - margin_x), int(rv_y))
            painter.setPen(QPen(QColor("#9334E6")))
            painter.drawText(int(margin_x + 4), int(rv_y - 4), "Rolling VWAP")

        if self.preview_show_rsi:
            rsi_color = QColor("#188038") if self.preview_rsi_ok else QColor("#B3261E")
            painter.setPen(QPen(rsi_color))
            painter.drawText(
                int(margin_x + 4),
                int(h - 38),
                "RSI pass" if self.preview_rsi_ok else "RSI block",
            )

        if self.preview_show_st:
            st_y = y_of(0.82 if self.preview_st_bullish else 0.68)
            st_color = QColor("#188038") if self.preview_st_bullish else QColor("#B3261E")
            st_pen = QPen(st_color, 2.0)
            painter.setPen(st_pen)
            painter.drawLine(int(margin_x), int(st_y), int(w - margin_x), int(st_y))
            painter.setPen(QPen(st_color))
            label = "SuperTrend ▲" if self.preview_st_bullish else "SuperTrend ▼"
            painter.drawText(int(margin_x + 4), int(st_y - 4), label)

        # The signal candle (driven by live parameters) keeps real
        # green/red BUY/SELL colouring. Prior N pattern bars (Context tab)
        # are also green/red. Trail-out bars after the signal stay grey.
        down_color = QColor("#EA4335")
        up_color = QColor("#34A853")
        wick_color = QColor("#8A8F98")
        context_color = QColor("#B0B4BA")
        context_counter_color = QColor("#8F949C")

        def draw_candle(cx, top_y, bot_y, cw, color, wick_extend=5, colored_wick=False):
            wick_pen = QPen(color.darker(145) if colored_wick else wick_color, 1.3)
            wick_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(wick_pen)
            painter.drawLine(int(cx), int(top_y - wick_extend), int(cx), int(bot_y + wick_extend))
            body_gradient = QLinearGradient(0, top_y, 0, bot_y)
            body_gradient.setColorAt(0.0, color.lighter(112))
            body_gradient.setColorAt(1.0, color.darker(105))
            painter.setPen(QPen(color.darker(130), 1))
            painter.setBrush(QBrush(body_gradient))
            painter.drawRoundedRect(cx - cw / 2, top_y, cw, max(2.0, bot_y - top_y), 1.5, 1.5)

        x = margin_x + slot_w / 2
        lead_is_buy = self.preview_trade_side != "SELL"
        for center, body_half, is_counter in self._lead_candles:
            top_y = y_of(max(0.05, center - body_half))
            bot_y = y_of(min(0.95, center + body_half))
            # Pattern bars (prior N) use green/red. Trail after the signal stays grey.
            if lead_is_buy:
                candle_color = up_color if is_counter else down_color
            else:
                candle_color = down_color if is_counter else up_color
            draw_candle(x, top_y, bot_y, candle_w, candle_color, colored_wick=True)
            x += slot_w

        # ---- signal candle: shape + colour driven by live parameters ----
        signal_x = x
        signal_center_y = support_y
        total_pct = self.body_pct + self.dominant_pct + self.small_pct
        total_pct = total_pct if total_pct > 0 else 1.0
        signal_h = plot_h * 0.32
        body_h = signal_h * (self.body_pct / total_pct)
        dominant_h = signal_h * (self.dominant_pct / total_pct)
        small_h = signal_h * (self.small_pct / total_pct)

        long_wick_on_bottom = (self.wick_side != "UPPER")
        if long_wick_on_bottom:
            small_top = signal_center_y - signal_h / 2
            body_top = small_top + small_h
            body_bottom = body_top + body_h
            dominant_bottom = body_bottom + dominant_h
        else:
            dominant_top = signal_center_y - signal_h / 2
            body_top = dominant_top + dominant_h
            body_bottom = body_top + body_h
            small_bottom = body_bottom + small_h

        # ---- key trade levels (screen Y: smaller = higher price / toward resistance)
        is_buy = self.preview_trade_side == "BUY"
        if long_wick_on_bottom:
            candle_low_y = dominant_bottom
            candle_high_y = small_top
        else:
            candle_low_y = small_bottom
            candle_high_y = dominant_top

        hammer_open_y = body_bottom if self.is_green else body_top
        hammer_close_y = body_top if self.is_green else body_bottom
        candle_range_px = max(abs(candle_low_y - candle_high_y), 1.0)
        # $1 offset is a visible slice of the hammer range (preview scale, not live ticks).
        px_per_usd = candle_range_px / 20.0

        next_open_y = hammer_close_y
        next_body = max(10.0, body_h * 0.85)
        if is_buy:
            next_close_y = next_open_y - next_body
        else:
            next_close_y = next_open_y + next_body
        next_high_y = min(next_open_y, next_close_y) - max(4.0, small_h * 0.25)
        next_low_y = max(next_open_y, next_close_y) + max(4.0, small_h * 0.25)

        rule = (self.entry_rule or "NEXT_CANDLE_OPEN").upper()
        use_next_bar = rule in ("NEXT_CANDLE_OPEN", "NEXT_CANDLE_CLOSE")
        if rule == "HAMMER_HIGH":
            entry_y = candle_high_y
            entry_flag = "ENTRY high"
        elif rule == "HAMMER_LOW":
            entry_y = candle_low_y
            entry_flag = "ENTRY low"
        elif rule == "HAMMER_CLOSE":
            entry_y = hammer_close_y
            entry_flag = "ENTRY close"
        elif rule == "NEXT_CANDLE_CLOSE":
            entry_y = next_close_y
            entry_flag = "ENTRY next close"
        else:
            entry_y = next_open_y
            entry_flag = "ENTRY next open"

        entry_y -= self.entry_offset * px_per_usd
        if self.entry_offset:
            entry_flag = f"{entry_flag} {self.entry_offset:+.1f}"

        buf_mode = (self.buffer_mode or "PERCENT_OF_RANGE").upper()
        sl_mode = str(getattr(self, "sl_mode", logic.StopLossMode.CANDLE_EXTREME.value))
        fixed_dist = max(0.0, float(getattr(self, "sl_fixed_distance", 0.0) or 0.0))
        if sl_mode == logic.StopLossMode.FIXED_FROM_ENTRY.value:
            buffer_px = fixed_dist * px_per_usd
            if is_buy:
                sl_y = entry_y + buffer_px
            else:
                sl_y = entry_y - buffer_px
            risk_label_usd = fixed_dist
        else:
            if buf_mode == "NONE":
                buffer_px = 0.0
            elif buf_mode == "FLAT_AMOUNT":
                buffer_px = abs(self.sl_buffer_flat) * px_per_usd
            elif buf_mode == "PERCENT_OF_PRICE":
                buffer_px = candle_range_px * (abs(self.sl_buffer_pct) / 100.0)
            else:
                buffer_px = candle_range_px * (abs(self.sl_buffer_pct) / 100.0)
            if is_buy:
                sl_y = candle_low_y + buffer_px
            else:
                sl_y = candle_high_y - buffer_px
            risk_label_usd = self.max_sl_usd

        # Pullback entry (Hammer with candle 35%): move ENTRY toward SL by % of risk.
        # TP stays on the signal-entry RR (pullback does not move target).
        pull_pct = float(getattr(self, "entry_pullback_pct", 0.0) or 0.0)
        signal_entry_y = entry_y
        signal_risk_y = abs(sl_y - signal_entry_y)
        if pull_pct > 0:
            shift = signal_risk_y * (min(100.0, pull_pct) / 100.0)
            if is_buy:
                # Screen Y increases downward: toward SL (higher Y)
                entry_y = entry_y + shift
            else:
                entry_y = entry_y - shift
            entry_flag = f"ENTRY −{pull_pct:g}% SL" if is_buy else f"ENTRY +{pull_pct:g}% SL"

        tp_risk_y = signal_risk_y
        if self.actual_buffer and sl_mode != logic.StopLossMode.FIXED_FROM_ENTRY.value:
            tp_risk_y = max(0.0, signal_risk_y - buffer_px)
        reward_y_dist = tp_risk_y * max(self.rr_multiple, 0.1)
        if is_buy:
            target_y = max(signal_entry_y - reward_y_dist, resistance_y)
        else:
            target_y = min(signal_entry_y + reward_y_dist, support_y)

        zone_left = signal_x - candle_w * 0.9
        zone_right = signal_x + slot_w * (1.85 if use_next_bar else 0.95)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor(242, 153, 0, 32)))
        painter.drawRect(QRectF(zone_left, min(entry_y, sl_y), zone_right - zone_left, abs(sl_y - entry_y)))
        reward_fill = QColor(52, 168, 83, 32) if is_buy else QColor(234, 67, 53, 32)
        painter.setBrush(QBrush(reward_fill))
        painter.drawRect(QRectF(zone_left, min(entry_y, target_y), zone_right - zone_left, abs(target_y - entry_y)))

        # soft radial "spotlight" glow behind the signal candle
        glow_r = candle_w * 2.2
        glow = QRadialGradient(QPointF(signal_x, signal_center_y), glow_r)
        if self.is_green:
            glow.setColorAt(0.0, QColor(24, 128, 56, 70))
        else:
            glow.setColorAt(0.0, QColor(179, 38, 30, 70))
        glow.setColorAt(1.0, QColor(24, 128, 56, 0) if self.is_green else QColor(179, 38, 30, 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(glow))
        painter.drawEllipse(QPointF(signal_x, signal_center_y), glow_r, signal_h * 0.85)

        body_color = up_color if self.is_green else down_color
        if self.is_doji and self.doji_style in ("ANY", "CLASSIC", "LONG_LEGGED"):
            body_color = QColor("#5F6368")

        signal_wick_pen = QPen(wick_color, 2)
        signal_wick_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(signal_wick_pen)
        if long_wick_on_bottom:
            painter.drawLine(int(signal_x), int(small_top), int(signal_x), int(body_top))
            painter.drawLine(int(signal_x), int(body_bottom), int(signal_x), int(dominant_bottom))
        else:
            painter.drawLine(int(signal_x), int(dominant_top), int(signal_x), int(body_top))
            painter.drawLine(int(signal_x), int(body_bottom), int(signal_x), int(small_bottom))

        body_gradient = QLinearGradient(0, body_top, 0, body_bottom)
        body_gradient.setColorAt(0.0, body_color.lighter(115))
        body_gradient.setColorAt(1.0, body_color.darker(105))
        border_color = QColor("#188038") if self.is_green else QColor("#B3261E")
        if self.is_doji and self.doji_style in ("ANY", "CLASSIC", "LONG_LEGGED"):
            border_color = QColor("#5F6368")
        painter.setPen(QPen(border_color, 2))
        painter.setBrush(QBrush(body_gradient))
        painter.drawRoundedRect(signal_x - candle_w / 2, body_top,
                                 candle_w, max(2.0, body_bottom - body_top), 2, 2)

        next_x = signal_x + slot_w
        if use_next_bar:
            # Entry bar is not part of the pattern. Keep it grey so the
            # coloured count matches Context N (plus the signal candle).
            next_color = context_color
            next_wick = QPen(wick_color, 1.6)
            next_wick.setCapStyle(Qt.RoundCap)
            painter.setPen(next_wick)
            painter.drawLine(int(next_x), int(next_high_y), int(next_x), int(next_low_y))
            nb_top = min(next_open_y, next_close_y)
            nb_bot = max(next_open_y, next_close_y)
            next_grad = QLinearGradient(0, nb_top, 0, nb_bot)
            next_grad.setColorAt(0.0, next_color.lighter(115))
            next_grad.setColorAt(1.0, next_color.darker(105))
            painter.setPen(QPen(next_color.darker(120), 1.5))
            painter.setBrush(QBrush(next_grad))
            painter.drawRoundedRect(next_x - candle_w / 2, nb_top,
                                     candle_w, max(2.0, nb_bot - nb_top), 2, 2)

        # ---- ENTRY / SL / TP flags (same rules as logic.py Entry / Exit)
        entry_color = QColor("#1A73E8")
        sl_color = QColor("#F29900")
        tp_color = up_color if is_buy else down_color

        flag_font = painter.font()
        flag_font.setBold(True)
        flag_font.setPointSize(7)
        fm_flag = QFontMetrics(flag_font)

        def draw_flag(fy, color, text):
            line_pen = QPen(color, 1.4, Qt.DashLine)
            line_pen.setDashPattern([3, 2])
            painter.setPen(line_pen)
            painter.drawLine(int(zone_left), int(fy), int(zone_right), int(fy))

            painter.setFont(flag_font)
            text_w = fm_flag.horizontalAdvance(text) + 12
            flag_x = zone_right + 3
            flag_y = fy - 8
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(color))
            painter.drawRoundedRect(flag_x, flag_y, text_w, 16, 4, 4)
            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.drawText(int(flag_x + 6), int(flag_y + 12), text)

        draw_flag(target_y, tp_color, "TP")
        draw_flag(entry_y, entry_color, entry_flag)
        draw_flag(sl_y, sl_color, "SL")

        reward_usd = risk_label_usd * self.rr_multiple
        zone_label_font = painter.font()
        zone_label_font.setBold(True)
        zone_label_font.setPointSize(7)
        painter.setFont(zone_label_font)
        risk_mid_y = (entry_y + sl_y) / 2
        reward_mid_y = (entry_y + target_y) / 2
        painter.setPen(QPen(sl_color.darker(115)))
        painter.drawText(int(zone_left + 5), int(risk_mid_y + 3), f"-${risk_label_usd:,.0f}")
        painter.setPen(QPen(tp_color.darker(120)))
        painter.drawText(int(zone_left + 5), int(reward_mid_y + 3), f"+${reward_usd:,.0f}")

        action_label = "BUY" if is_buy else "SELL"
        action_color = support_color if is_buy else resistance_color
        bold_small = painter.font()
        bold_small.setBold(True)
        bold_small.setPointSize(8)
        painter.setFont(bold_small)
        fm_bold = QFontMetrics(bold_small)
        badge_w = fm_bold.horizontalAdvance(action_label) + 14
        badge_x = signal_x - badge_w / 2
        badge_y = plot_bottom + 6
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(action_color))
        painter.drawRoundedRect(badge_x, badge_y, badge_w, 16, 5, 5)
        painter.setPen(QPen(QColor("#FFFFFF")))
        painter.drawText(int(badge_x + 7), int(badge_y + 12), action_label)

        x += slot_w
        trail = self._trail_candles
        if use_next_bar:
            x += slot_w
            trail = self._trail_candles[1:]
        for center, body_half, is_counter in trail:
            top_y = y_of(max(0.05, center - body_half))
            bot_y = y_of(min(0.95, center + body_half))
            candle_color = context_counter_color if is_counter else context_color
            draw_candle(x, top_y, bot_y, candle_w, candle_color)
            x += slot_w

        # ---- profit target label, right-aligned above resistance ----
        painter.setFont(bold_small)
        target_text = "PROFIT TARGET"
        target_w = fm_bold.horizontalAdvance(target_text)
        if is_buy:
            painter.setPen(QPen(support_color))
            painter.drawText(int(w - margin_x - target_w), int(resistance_y - 22), target_text)
        else:
            painter.setPen(QPen(resistance_color))
            painter.drawText(int(w - margin_x - target_w), int(support_y + 14), target_text)

        # ---- RR / SL caption, pill badge bottom-left -- now also
        # showing the breakeven win rate: the minimum win % this RR
        # needs just to not lose money, a number traders actually think
        # in terms of, not just the raw ratio.
        painter.setFont(small_font)
        breakeven_pct = 100.0 / (1.0 + self.rr_multiple) if self.rr_multiple > -1 else 0.0
        caption = (f"RR {self.rr_multiple:.1f}  |  Max SL ${self.max_sl_usd:,.0f}"
                   f"  |  Breakeven {breakeven_pct:.0f}% win rate")
        caption_w = QFontMetrics(small_font).horizontalAdvance(caption) + 16
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor("#EDEFF2")))
        painter.drawRoundedRect(margin_x - 2, h - 24, caption_w, 17, 5, 5)
        painter.setPen(QPen(QColor("#5F6368")))
        painter.drawText(int(margin_x + 5), int(h - 12), caption)

        # ---- legend, bottom-right: what each flag colour means ----
        legend_font = painter.font()
        legend_font.setBold(False)
        legend_font.setPointSize(7)
        painter.setFont(legend_font)
        fm_legend = QFontMetrics(legend_font)
        legend_items = [("Entry", entry_color), ("SL", sl_color), ("TP", tp_color)]
        legend_y = h - 16
        lx = w - margin_x
        for label, color in reversed(legend_items):
            text_w = fm_legend.horizontalAdvance(label)
            lx -= text_w
            painter.setPen(QPen(QColor("#5F6368")))
            painter.drawText(int(lx), int(legend_y), label)
            lx -= 12
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(color))
            painter.drawEllipse(QPointF(lx, legend_y - 3), 3.5, 3.5)
            lx -= 12

        for overlay in self._overlays:
            try:
                overlay(painter, (margin_x, plot_top, plot_w, plot_h))
            except Exception:
                pass

        painter.end()



class BacktestWorker(QObject):
    finished = Signal(dict, str, str)   # tables, output_dir, plots_dir
    failed = Signal(str, str)            # error_msg, traceback_str

    def __init__(self, backtest_config: backtest.BacktestConfig,
                 manifest_extra: Optional[Dict[str, Any]] = None):
        super().__init__()
        self.backtest_config = backtest_config
        self.manifest_extra = manifest_extra

    def run(self):
        try:
            import plotting

            tables = backtest.run_backtest_and_export(self.backtest_config, self.manifest_extra)

            plots_dir = os.path.join(DEFAULT_PLOTS_DIR, self.backtest_config.run_name)
            plot_config = plotting.PlottingConfig(
                backtest_output_dir=os.path.join(
                    self.backtest_config.output_root, self.backtest_config.run_name),
                output_dir=plots_dir,
                data_root=getattr(self.backtest_config, "data_root", None),
                symbol=getattr(self.backtest_config, "symbol", None),
                timeframes=list(getattr(self.backtest_config, "timeframes_to_test", None) or []),
                market_data=(
                    getattr(self.backtest_config.market_data, "value", None)
                    if getattr(self.backtest_config, "market_data", None) is not None
                    else None
                ),
                start_date=getattr(self.backtest_config, "start_date", None),
                end_date=getattr(self.backtest_config, "end_date", None),
            )
            plotting.generate_all_plots(plot_config)
            plotting.generate_yearly_summary(plot_config)

            output_dir = os.path.join(self.backtest_config.output_root, self.backtest_config.run_name)
            self.finished.emit(tables, output_dir, plots_dir)
        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(str(e), tb)


class FetchDataWorker(QThread):
    """Background MT5/history fetch so the UI stays responsive."""

    log_line = Signal(str)
    finished_ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, job: Dict[str, Any], parent=None):
        super().__init__(parent)
        self._job = job
        self._stop = False

    def request_stop(self):
        self._stop = True

    def run(self):
        try:
            result = data_fetcher.run_fetch_job(
                output_root=self._job["output_root"],
                symbols=self._job["symbols"],
                timeframes=self._job["timeframes"],
                update_existing=self._job["update_existing"],
                start_date=self._job.get("start_date"),
                use_mock=bool(self._job.get("use_mock", False)),
                terminal_path=self._job.get("terminal_path") or "",
                login=int(self._job.get("login") or 0),
                password=self._job.get("password") or "",
                server=self._job.get("server") or "",
                market_type=self._job.get("market_type"),
                auto_detect_market=bool(self._job.get("auto_detect_market", True)),
                flat_under_root=bool(self._job.get("flat_under_root", False)),
                mt5_module=self._job.get("mt5_module"),
                own_connection=self._job.get("own_connection"),
                api_lock=self._job.get("api_lock"),
                log=lambda msg: self.log_line.emit(str(msg)),
                should_stop=lambda: self._stop,
                expected_login=int(self._job.get("expected_login") or 0),
                account_name=str(self._job.get("account_name") or ""),
            )
            self.finished_ok.emit(result)
        except Exception as e:
            self.failed.emit(f"{e}\n{traceback.format_exc()}")
        except BaseException as e:
            # Catch SystemExit / KeyboardInterrupt-style aborts from MT5 wrappers
            self.failed.emit(f"Fetch aborted: {e}")


class ConvertCustomTFWorker(QThread):
    """Resample on-disk 1min CSVs into custom N-minute folders."""

    log_line = Signal(str)
    finished_ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, job: Dict[str, Any], parent=None):
        super().__init__(parent)
        self._job = job

    def run(self):
        try:
            import candle_resample as cr

            results = cr.convert_1min_to_custom_timeframes(
                self._job["data_root"],
                self._job["symbol"],
                self._job["minutes"],
                market_type=self._job.get("market_type"),
                log=lambda msg: self.log_line.emit(str(msg)),
            )
            self.finished_ok.emit(results)
        except Exception as e:
            self.failed.emit(f"{e}\n{traceback.format_exc()}")


class FetchDataDialog(QDialog):
    """Fetch / update historical CSVs via fetch.py (menu bar → Fetch)."""

    def __init__(self, dashboard: "BacktestDashboard"):
        super().__init__(dashboard)
        self._dash = dashboard
        self._worker: Optional[FetchDataWorker] = None
        self._convert_worker: Optional[ConvertCustomTFWorker] = None
        self._fetch_via_worker = False
        self._fetch_account_id = ""
        self.setWindowTitle("Fetch market data")
        self.setMinimumSize(560, 480)
        self.resize(620, 540)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        tip = QLabel(
            "Pick which <b>Live account</b> to fetch from · Spot/futures under "
            "<code>data/spot</code> &amp; <code>data/futures</code>"
        )
        tip.setWordWrap(True)
        tip.setTextFormat(Qt.RichText)
        tip.setObjectName("sectionHint")
        tip.setToolTip(
            "Each Live desk account has its own MT5 path/login/server. "
            "Choose the account here so Fetch hits the right broker. "
            "If that account is Connected for Live, Fetch shares its MT5 link — "
            "Live keeps running while candles download."
        )
        root.addWidget(tip)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        self.fetch_account_combo = QComboBox()
        self.fetch_account_combo.setToolTip(
            "Which Live account’s MT5 terminal/login to use for this download.\n"
            "History is saved under data/<account>/SYMBOL/timeframe/."
        )
        self.fetch_account_combo.currentIndexChanged.connect(
            lambda *_: self._on_fetch_account_changed()
        )
        form.addRow("Live account", self.fetch_account_combo)
        self._populate_fetch_account_combo()

        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        self.data_root_edit = QLineEdit(self._detected_data_root())
        self.data_root_edit.setToolTip(
            "Where CSVs are written. For a Live account this is usually "
            "data/<account_slug> (symbols go directly under it)."
        )
        browse = QPushButton("Browse…")
        browse.setObjectName("secondaryButton")
        browse.clicked.connect(self._browse_data_root)
        self._browse_data_btn = browse
        path_row.addWidget(self.data_root_edit, 1)
        path_row.addWidget(browse)
        form.addRow("Data folder", path_row)
        self._account_data_hint = QLabel("")
        self._account_data_hint.setObjectName("sectionHint")
        self._account_data_hint.setWordWrap(True)
        form.addRow("", self._account_data_hint)

        sym_market = QHBoxLayout()
        sym_market.setSpacing(8)
        self.symbol_edit = QLineEdit(self._detected_symbol())
        self.symbol_edit.setMaximumWidth(140)
        self.symbol_edit.editingFinished.connect(self._on_symbol_or_market_changed)
        sym_market.addWidget(self.symbol_edit)
        self.market_auto = QRadioButton("Auto")
        self.market_spot = QRadioButton("Spot")
        self.market_futures = QRadioButton("Futures")
        self.market_auto.setChecked(True)
        self.market_group = QButtonGroup(self)
        for btn in (self.market_auto, self.market_spot, self.market_futures):
            self.market_group.addButton(btn)
            sym_market.addWidget(btn)
        sym_market.addStretch()
        form.addRow("Symbol / market", sym_market)

        self.market_guess_label = QLabel("")
        self.market_guess_label.setObjectName("sectionHint")
        form.addRow("", self.market_guess_label)
        self.market_spot.toggled.connect(self._on_symbol_or_market_changed)
        self.market_futures.toggled.connect(self._on_symbol_or_market_changed)
        self.market_auto.toggled.connect(self._on_symbol_or_market_changed)

        self.mt5_conn_label = QLabel("")
        self.mt5_conn_label.setObjectName("sectionHint")
        self.mt5_conn_label.setTextFormat(Qt.RichText)
        form.addRow("MT5", self.mt5_conn_label)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(10)
        self.mode_update = QRadioButton("Update existing")
        self.mode_update.setChecked(True)
        self.mode_update.setToolTip("Only download bars newer than what is already on disk.")
        self.mode_full = QRadioButton("Full re-fetch")
        self.mode_full.setToolTip("Overwrite from start year through today.")
        self.start_year_edit = QLineEdit("2020")
        self.start_year_edit.setMaximumWidth(64)
        self.start_year_edit.setToolTip("Start year for full re-fetch / empty folders.")
        mode_row.addWidget(self.mode_update)
        mode_row.addWidget(self.mode_full)
        mode_row.addWidget(QLabel("from"))
        mode_row.addWidget(self.start_year_edit)
        mode_row.addStretch()
        form.addRow("Mode", mode_row)
        root.addLayout(form)

        # ---- Standard / Custom timeframe pages ----
        tf_header = QHBoxLayout()
        tf_header.setSpacing(6)
        tf_header.addWidget(QLabel("Timeframes"))
        self.fetch_tf_standard_btn = QPushButton("Standard")
        self.fetch_tf_custom_btn = QPushButton("Custom")
        for btn, side in (
            (self.fetch_tf_standard_btn, "left"),
            (self.fetch_tf_custom_btn, "right"),
        ):
            btn.setCheckable(True)
            btn.setObjectName("tfModeToggle")
            btn.setProperty("side", side)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.fetch_tf_standard_btn.setChecked(True)
        self.fetch_tf_standard_btn.clicked.connect(lambda: self._set_fetch_tf_mode("standard"))
        self.fetch_tf_custom_btn.clicked.connect(lambda: self._set_fetch_tf_mode("custom"))
        tf_header.addWidget(self.fetch_tf_standard_btn)
        tf_header.addWidget(self.fetch_tf_custom_btn)
        tf_header.addStretch()
        root.addLayout(tf_header)

        self.fetch_tf_stack = QStackedWidget()

        std_page = QWidget()
        std_layout = QVBoxLayout(std_page)
        std_layout.setContentsMargins(0, 4, 0, 0)
        std_layout.setSpacing(4)
        std_grid = QGridLayout()
        std_grid.setHorizontalSpacing(12)
        std_grid.setVerticalSpacing(4)
        self.tf_checks: Dict[str, QCheckBox] = {}
        for i, folder in enumerate(data_fetcher.TIMEFRAMES.keys()):
            cb = QCheckBox(folder)
            cb.setChecked(True)
            self.tf_checks[folder] = cb
            std_grid.addWidget(cb, i // 4, i % 4)
        std_layout.addLayout(std_grid)
        self.fetch_tf_stack.addWidget(std_page)

        custom_page = QWidget()
        custom_layout = QVBoxLayout(custom_page)
        custom_layout.setContentsMargins(0, 4, 0, 0)
        custom_layout.setSpacing(6)
        custom_hint = QLabel("Build N-minute folders from on-disk <b>1min</b> (saved next to existing TFs).")
        custom_hint.setWordWrap(True)
        custom_hint.setTextFormat(Qt.RichText)
        custom_hint.setObjectName("sectionHint")
        custom_layout.addWidget(custom_hint)
        custom_grid = QGridLayout()
        custom_grid.setHorizontalSpacing(12)
        custom_grid.setVerticalSpacing(4)
        self.custom_tf_checks: Dict[int, QCheckBox] = {}
        for i, mins in enumerate(CUSTOM_TIMEFRAME_MINUTES):
            cb = QCheckBox(f"{mins}min")
            cb.setChecked(mins in (4, 12))
            self.custom_tf_checks[mins] = cb
            custom_grid.addWidget(cb, i // 4, i % 4)
        custom_layout.addLayout(custom_grid)
        convert_row = QHBoxLayout()
        self.convert_btn = QPushButton("Convert from 1min → save folders")
        self.convert_btn.setObjectName("secondaryButton")
        self.convert_btn.setToolTip(
            "Reads existing 1min CSVs and writes e.g. 4min/12min under the same symbol."
        )
        self.convert_btn.clicked.connect(self._start_convert_custom)
        convert_row.addWidget(self.convert_btn)
        convert_row.addStretch()
        custom_layout.addLayout(convert_row)
        self.fetch_tf_stack.addWidget(custom_page)
        root.addWidget(self.fetch_tf_stack)

        detect_row = QHBoxLayout()
        detect_row.setSpacing(8)
        detect_btn = QPushButton("Scan")
        detect_btn.setObjectName("secondaryButton")
        detect_btn.setFixedWidth(72)
        detect_btn.clicked.connect(self._refresh_detect_summary)
        detect_row.addWidget(detect_btn, 0, Qt.AlignTop)
        self.detect_label = QLabel("")
        self.detect_label.setObjectName("sectionHint")
        self.detect_label.setWordWrap(True)
        self.detect_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        detect_row.addWidget(self.detect_label, 1)
        root.addLayout(detect_row)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setObjectName("liveLogConsole")
        self.log_view.setMinimumHeight(90)
        self.log_view.setMaximumHeight(140)
        self.log_view.setPlaceholderText("Fetch / convert log…")
        root.addWidget(self.log_view, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.start_btn = QPushButton("Start fetch")
        self.start_btn.setObjectName("primaryButton")
        self.start_btn.clicked.connect(self._start_fetch)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("secondaryButton")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_fetch)
        open_folder = QPushButton("Open folder")
        open_folder.setObjectName("secondaryButton")
        open_folder.clicked.connect(self._open_data_folder)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("secondaryButton")
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.start_btn)
        btn_row.addWidget(self.stop_btn)
        btn_row.addWidget(open_folder)
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        self._set_fetch_tf_mode("standard")
        self._on_symbol_or_market_changed()
        self._on_fetch_account_changed()

    def _set_fetch_tf_mode(self, mode: str):
        custom = mode == "custom"
        self.fetch_tf_standard_btn.setChecked(not custom)
        self.fetch_tf_custom_btn.setChecked(custom)
        self.fetch_tf_stack.setCurrentIndex(1 if custom else 0)
        self.start_btn.setVisible(not custom)
        self.stop_btn.setVisible(not custom)
        self.convert_btn.setVisible(custom)

    def _populate_fetch_account_combo(self) -> None:
        """Fill Live account picker from the Live desk (same accounts as Live Manager)."""
        combo = getattr(self, "fetch_account_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        desk = getattr(self._dash, "_live_desk", None)
        accounts = list(getattr(desk, "accounts", None) or [])
        if not accounts:
            combo.addItem("Live Settings (no desk accounts)", "")
            combo.blockSignals(False)
            return

        preferred = ""
        try:
            preferred = str(
                self._dash._settings.value("fetch/account_id", "", type=str) or ""
            )
        except Exception:
            preferred = ""
        if not preferred:
            preferred = str(
                getattr(desk, "active_account_id", "")
                or getattr(self._dash, "_focused_live_account_id", "")
                or ""
            )

        select_idx = 0
        for i, acc in enumerate(accounts):
            login = (acc.login or "").strip() or "?"
            server = (acc.server or "").strip() or "—"
            label = f"{acc.name} · {login} @ {server}"
            combo.addItem(label, acc.id)
            if acc.id == preferred:
                select_idx = i
        combo.setCurrentIndex(select_idx)
        combo.blockSignals(False)

    def _account_data_root_path(self, acc) -> str:
        """Absolute data/<slug> folder for this Live account."""
        slug = acc.data_slug() if acc is not None else "account"
        return os.path.normpath(os.path.join(DEFAULT_DATA_DIR, slug))

    def _on_fetch_account_changed(self) -> None:
        acc = self._selected_fetch_account()
        self.data_root_edit.setReadOnly(acc is not None)
        if hasattr(self, "_browse_data_btn"):
            self._browse_data_btn.setEnabled(acc is None)
        if acc is not None:
            path = self._account_data_root_path(acc)
            self.data_root_edit.setText(path)
            sym = (self.symbol_edit.text().strip() if hasattr(self, "symbol_edit") else "") or "XAUUSD"
            self._account_data_hint.setText(
                f"Saves as <code>data/{acc.data_slug()}/{sym}/&lt;timeframe&gt;/</code> "
                f"(per account — pick the same folder in Run Settings to backtest)."
            )
            self._account_data_hint.setTextFormat(Qt.RichText)
        elif hasattr(self, "_account_data_hint"):
            self._account_data_hint.setText(
                "No Live account selected — using the Data folder as-is "
                "(legacy data/spot or data/SYMBOL layout)."
            )
        self._refresh_mt5_connection_label()
        if hasattr(self, "detect_label"):
            self._refresh_detect_summary()

    def _selected_fetch_account(self):
        """Return LiveAccount for the Fetch picker, or None."""
        combo = getattr(self, "fetch_account_combo", None)
        desk = getattr(self._dash, "_live_desk", None)
        if combo is None or desk is None:
            return None
        acc_id = combo.currentData()
        if not acc_id:
            return None
        return desk.account_by_id(str(acc_id))

    def _credentials_for_fetch(self):
        """MT5 credentials for the selected Live account (fallback: Live form)."""
        d = self._dash
        acc = self._selected_fetch_account()
        if acc is not None and hasattr(d, "_broker_credentials_for_account"):
            return d._broker_credentials_for_account(acc), acc
        creds = (
            d._live_broker_credentials()
            if hasattr(d, "_live_broker_credentials")
            else None
        )
        return creds, acc

    def _detected_data_root(self) -> str:
        d = self._dash
        w = d.field_widgets.get("data_root") if hasattr(d, "field_widgets") else None
        if isinstance(w, QLineEdit) and w.text().strip():
            path = backtest.resolve_data_root(w.text().strip(), anchor_dir=APP_DIR)
            # Peel …/spot or …/futures so the dialog always shows the parent data root
            if os.path.basename(path).lower() in data_fetcher.MARKET_TYPES:
                path = os.path.dirname(path) or path
            return path
        return DEFAULT_DATA_DIR

    def _detected_symbol(self) -> str:
        d = self._dash
        w = d.field_widgets.get("symbol") if hasattr(d, "field_widgets") else None
        if isinstance(w, QLineEdit) and w.text().strip():
            return w.text().strip()
        return "XAUUSD"

    def _selected_market_type(self) -> Optional[str]:
        if self.market_spot.isChecked():
            return data_fetcher.MARKET_SPOT
        if self.market_futures.isChecked():
            return data_fetcher.MARKET_FUTURES
        return None  # auto

    def _on_symbol_or_market_changed(self, *_args):
        sym = self.symbol_edit.text().strip() or "XAUUSD"
        guessed = data_fetcher.classify_market_type(sym)
        selected = self._selected_market_type()
        if selected is None:
            self.market_guess_label.setText(f"Auto → <b>{guessed}</b> for {sym}")
        else:
            note = f" (name looks like {guessed})" if guessed != selected else ""
            self.market_guess_label.setText(f"Save as <b>{selected}</b>{note}")
        self.market_guess_label.setTextFormat(Qt.RichText)
        self._refresh_detect_summary()

    def _browse_data_root(self):
        path = QFileDialog.getExistingDirectory(
            self, "Select data folder", self.data_root_edit.text().strip() or DEFAULT_DATA_DIR,
        )
        if path:
            self.data_root_edit.setText(path)
            self._refresh_detect_summary()

    def _open_data_folder(self):
        path = self.data_root_edit.text().strip() or DEFAULT_DATA_DIR
        # Account-scoped roots already contain symbols directly
        acc = self._selected_fetch_account()
        if acc is not None:
            target = backtest.resolve_data_root(path, anchor_dir=APP_DIR)
        else:
            mt = self._selected_market_type() or data_fetcher.classify_market_type(
                self.symbol_edit.text().strip() or "XAUUSD"
            )
            target = data_fetcher.market_data_root(path, mt)
        os.makedirs(target, exist_ok=True)
        self._dash._open_folder(target)

    def _refresh_detect_summary(self):
        root = self.data_root_edit.text().strip() or DEFAULT_DATA_DIR
        root = backtest.resolve_data_root(root, anchor_dir=APP_DIR)
        if os.path.basename(root).lower() in data_fetcher.MARKET_TYPES:
            root = os.path.dirname(root) or root
        self.data_root_edit.setText(root)
        sym = self.symbol_edit.text().strip() or "XAUUSD"
        if not os.path.isdir(root):
            self.detect_label.setText(f"Will create: {root}")
            return
        acc = self._selected_fetch_account()
        if acc is not None and hasattr(self._dash, "_account_data_summary_lines"):
            lines = self._dash._account_data_summary_lines(acc)
        else:
            inv = data_fetcher.detect_market_inventory(root)
            lines = [
                f"spot: {', '.join(inv['spot']) or '—'} · "
                f"futures: {', '.join(inv['futures']) or '—'} · "
                f"legacy: {', '.join(inv['legacy_spot']) or '—'}"
            ]
        mt = self._selected_market_type() or data_fetcher.classify_market_type(sym)
        write_root = data_fetcher.resolve_write_root(root, sym, mt)
        latest_bits = []
        for tf in ("1hour", "15min", "1min", "4min", "12min"):
            latest = data_fetcher.detect_latest_bar(sym, tf, output_root=write_root)
            if latest is not None:
                latest_bits.append(f"{tf}→{latest:%Y-%m-%d %H:%M}")
        if latest_bits:
            lines.append(f"{mt}/{sym}: " + " · ".join(latest_bits[:5]))
        self.detect_label.setText("\n".join(lines))

    def _append_log(self, line: str):
        self.log_view.appendPlainText(line)
        bar = self.log_view.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def _refresh_mt5_connection_label(self) -> None:
        d = self._dash
        creds, acc = self._credentials_for_fetch()
        if creds is None:
            self.mt5_conn_label.setText("No Live credentials available.")
            return
        path = (creds.terminal_path or "").strip() or "nearest MT5"
        login = int(creds.login or 0)
        server = (creds.server or "").strip() or "—"
        acc_name = acc.name if acc is not None else "Live Settings"
        acc_id = acc.id if acc is not None else ""

        broker = getattr(d, "mt5_broker", None)
        live_on = hasattr(d, "_live_worker_running") and d._live_worker_running()
        connected_here = bool(broker is not None and broker.is_connected)
        desk = getattr(d, "_live_desk", None)
        active_id = str(getattr(desk, "active_account_id", "") or "") if desk else ""
        same_as_live = bool(acc_id and connected_here and active_id == acc_id)

        # Worker process connected for this account?
        worker_on = False
        if acc_id and hasattr(d, "_account_connected"):
            try:
                worker_on = bool(d._account_connected(acc_id))
            except Exception:
                worker_on = False

        if same_as_live:
            info = broker.account_info_dict() if broker is not None else {}
            share = " · shares with Live (no stop needed)" if live_on else ""
            self.mt5_conn_label.setText(
                f"<b>{acc_name}</b> connected · {info.get('login', login)} @ "
                f"{info.get('server', server)}{share}"
            )
        elif worker_on:
            self.mt5_conn_label.setText(
                f"<b>{acc_name}</b> connected (Live worker) · "
                f"Fetch shares that MT5 link — Live keeps running · "
                f"login {login or '—'} @ {server}"
            )
        else:
            login_txt = str(login) if login else "already logged in"
            self.mt5_conn_label.setText(
                f"<b>{acc_name}</b> · login {login_txt} · {server} · {path}"
            )

    def _start_fetch(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if self._fetch_via_worker:
            return
        d = self._dash

        root = self.data_root_edit.text().strip() or DEFAULT_DATA_DIR
        root = backtest.resolve_data_root(root, anchor_dir=APP_DIR)
        if os.path.basename(root).lower() in data_fetcher.MARKET_TYPES:
            root = os.path.dirname(root) or root
        symbol = self.symbol_edit.text().strip() or "XAUUSD"
        tfs = [tf for tf, cb in self.tf_checks.items() if cb.isChecked()]
        if not tfs:
            QMessageBox.warning(self, "Fetch", "Select at least one timeframe.")
            return
        try:
            year = int(self.start_year_edit.text().strip() or "2020")
            year = max(1990, min(datetime.now().year, year))
        except ValueError:
            year = 2020
        start_date = datetime(year, 1, 1, tzinfo=timezone.utc)
        update = self.mode_update.isChecked()
        market = self._selected_market_type()
        creds, acc = self._credentials_for_fetch()
        if creds is None:
            QMessageBox.warning(
                self, "Fetch",
                "No Live account credentials found. Add an account under Live first.",
            )
            return

        # Per-account history: data/<slug>/<symbol>/<tf>/…
        flat_under_root = False
        desk = getattr(d, "_live_desk", None)
        conflict = desk.data_folder_conflict(acc.id) if (acc is not None and desk is not None) else ""
        if conflict:
            QMessageBox.warning(
                self, "Fetch",
                f"{conflict}\n\nLive → edit the account → Data folder name. Nothing was fetched.",
            )
            return
        if acc is not None:
            account_root = self._account_data_root_path(acc)
            os.makedirs(account_root, exist_ok=True)
            root = account_root
            self.data_root_edit.setText(account_root)
            flat_under_root = True

        # Remember last Fetch account choice
        if acc is not None:
            try:
                d._settings.setValue("fetch/account_id", acc.id)
                d._settings.setValue("backtest/data_account_id", acc.id)
            except Exception:
                pass

        acc_id = acc.id if acc is not None else ""
        acc_name = acc.name if acc is not None else "Live Settings"
        active_id = str(getattr(desk, "active_account_id", "") or "") if desk else ""

        # Prefer Live's MT5 connection for THIS account — never second initialize/shutdown.
        shared_mt5 = None
        own_connection = True
        api_lock = None
        via_worker = False
        broker = getattr(d, "mt5_broker", None)
        same_connected = bool(
            acc_id
            and broker is not None
            and broker.is_connected
            and broker.raw_mt5 is not None
            and active_id == acc_id
        )
        worker_handle = None
        if acc_id and hasattr(d, "_account_handles"):
            worker_handle = d._account_handles.get(acc_id)
        worker_connected = bool(
            worker_handle is not None
            and worker_handle.connected
            and worker_handle.is_alive()
        )

        if same_connected:
            shared_mt5 = broker.raw_mt5
            own_connection = False
            api_lock = getattr(broker, "api_lock", None)
        elif worker_connected:
            # Route Fetch into the Live worker — shares that process MT5 + api_lock.
            via_worker = True
            own_connection = False
        elif hasattr(d, "_live_worker_running") and d._live_worker_running():
            # Live is up somewhere; opening a second attach can kill that terminal.
            QMessageBox.warning(
                self,
                "Fetch",
                "Live is running. Connect the selected Live account first so Fetch "
                "can share its MT5 link — a second attach is blocked so Live is not stopped.",
            )
            return

        if (
            int(creds.login or 0)
            and not (creds.password or "").strip()
            and shared_mt5 is None
            and not via_worker
        ):
            QMessageBox.warning(
                self,
                "Fetch",
                f"Account '{acc_name}' has a login but no password saved.\n\n"
                "Open Live → select that account → enter the password (or Connect once), "
                "then try Fetch again.",
            )
            return

        job = {
            "output_root": root,
            "symbols": [symbol],
            "timeframes": tfs,
            "update_existing": update,
            "start_date": start_date,
            "terminal_path": creds.terminal_path,
            "login": creds.login,
            "password": creds.password,
            "server": creds.server,
            "use_mock": False,
            "market_type": market,
            "auto_detect_market": True,
            "flat_under_root": flat_under_root,
            "mt5_module": shared_mt5,
            "own_connection": own_connection,
            "api_lock": api_lock,
            "expected_login": int(creds.login or 0),
            "account_name": acc_name,
        }
        self.log_view.clear()
        mt_label = market or "auto-detect"
        login_txt = str(creds.login) if creds.login else "terminal session"
        server_txt = (creds.server or "").strip() or "—"
        layout_note = (
            f" → data/{acc.data_slug()}/{symbol}/…"
            if flat_under_root and acc is not None
            else ""
        )
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        if hasattr(self, "convert_btn"):
            self.convert_btn.setEnabled(False)

        if via_worker and worker_handle is not None:
            self._fetch_via_worker = True
            self._fetch_account_id = acc_id
            d._active_fetch_dialog = self
            self._append_log(
                f"Starting fetch ({mt_label}) via Live worker for "
                f"'{acc_name}' ({login_txt} @ {server_txt}) — Live keeps running"
                f"{layout_note}…"
            )
            try:
                # Do not pickle mt5 / locks into the worker — it uses its own broker.
                worker_handle.send(
                    "fetch_job",
                    output_root=root,
                    symbols=[symbol],
                    timeframes=tfs,
                    update_existing=update,
                    start_date=start_date,
                    market_type=market,
                    auto_detect_market=True,
                    flat_under_root=flat_under_root,
                    expected_login=int(creds.login or 0),
                    account_name=acc_name,
                )
            except Exception as exc:
                self._fetch_via_worker = False
                self._fetch_account_id = ""
                if getattr(d, "_active_fetch_dialog", None) is self:
                    d._active_fetch_dialog = None
                self._on_fetch_failed(f"Could not start worker fetch: {exc}")
            return

        if shared_mt5 is not None:
            self._append_log(
                f"Starting fetch ({mt_label}) via shared Live connection for "
                f"'{acc_name}' ({login_txt} @ {server_txt}){layout_note}…"
            )
        else:
            self._append_log(
                f"Starting fetch ({mt_label}) as '{acc_name}' "
                f"({login_txt} @ {server_txt}; closes when done){layout_note}…"
            )
        self._worker = FetchDataWorker(job, self)
        self._worker.log_line.connect(self._append_log)
        self._worker.finished_ok.connect(self._on_fetch_ok)
        self._worker.failed.connect(self._on_fetch_failed)
        self._worker.finished.connect(self._on_fetch_thread_finished)
        self._worker.start()

    def _on_worker_fetch_event(self, evt: dict) -> None:
        """Called from dashboard poll when Fetch runs inside the Live account worker."""
        kind = str(evt.get("kind") or "")
        if kind == "fetch_log":
            self._append_log(str(evt.get("message") or ""))
        elif kind == "fetch_done":
            result = evt.get("result") if isinstance(evt.get("result"), dict) else {}
            self._on_fetch_ok(result)
            self._finish_worker_fetch_ui()
        elif kind == "fetch_failed":
            self._on_fetch_failed(str(evt.get("message") or "Fetch failed"))
            self._finish_worker_fetch_ui()

    def _finish_worker_fetch_ui(self) -> None:
        self._fetch_via_worker = False
        self._fetch_account_id = ""
        d = self._dash
        if getattr(d, "_active_fetch_dialog", None) is self:
            d._active_fetch_dialog = None
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        if hasattr(self, "convert_btn"):
            self.convert_btn.setEnabled(True)

    def _stop_fetch(self):
        if self._fetch_via_worker:
            d = self._dash
            handle = None
            if self._fetch_account_id and hasattr(d, "_account_handles"):
                handle = d._account_handles.get(self._fetch_account_id)
            if handle is not None and handle.is_alive():
                try:
                    handle.send("fetch_stop")
                except Exception:
                    pass
            self._append_log("[STOP] Stop requested — finishing current chunk…")
            return
        if self._worker is not None:
            self._worker.request_stop()
            self._append_log("[STOP] Stop requested — finishing current chunk…")

    def _on_fetch_ok(self, result: dict):
        total = result.get("total_saved", 0)
        up_to_date = int(result.get("up_to_date_count") or 0)
        market = result.get("market_type") or "spot"
        write_root = result.get("write_root") or result.get("output_root") or ""
        self._append_log(
            f"Fetch finished ({market}). Candles written: {total} → {write_root}"
        )
        self._refresh_detect_summary()
        # Point Parameters → data_root at the account (or market) folder used
        w = self._dash.field_widgets.get("data_root") if hasattr(self._dash, "field_widgets") else None
        if isinstance(w, QLineEdit) and write_root:
            w.setText(write_root)
        if hasattr(self._dash, "_sync_data_account_combo_from_root"):
            try:
                self._dash._sync_data_account_combo_from_root(write_root)
                self._dash._on_data_account_combo_changed()
            except Exception:
                pass
        if total == 0 and up_to_date > 0:
            detail = (
                f"Done — data already current ({up_to_date} timeframe(s) up to date).\n\n"
                f"Market: {market}\nFolder: {write_root}\n\n"
                "To force a full download, choose "
                "'Full re-fetch from start year' and run again."
            )
        elif total == 0:
            detail = (
                f"Done — 0 candles written.\n\n"
                f"Market: {market}\nFolder: {write_root}\n\n"
                "Try:\n"
                "• Use the exact symbol from MT5 Market Watch (e.g. XAUUSDm)\n"
                "• Open that symbol on a chart in MT5 and wait for history\n"
                "• Live → Connect MT5 first, then Fetch again\n"
                "• 'Full re-fetch from start year' instead of Update\n"
                "• Uncheck 3min/10min if your broker does not offer them"
            )
        else:
            detail = (
                f"Done.\n\nMarket: {market}\nCandles written: {total}\n\n"
                f"Backtest data folder set to:\n{write_root}"
            )
        source = result.get("source") or {}
        if source.get("server"):
            detail += f"\n\nCandles from: {source['server']} (login {source.get('login') or '?'})"
        check_lines = []
        for entry in result.get("results") or []:
            try:
                _sym, tf, res = entry
            except (TypeError, ValueError):
                continue
            ver = res.get("verify") if isinstance(res, dict) else None
            if not ver:
                continue
            state = "OK" if ver.get("ok") else "needs Full re-fetch"
            check_lines.append(
                f"{tf}: {ver.get('candles', 0):,} candles {ver.get('first')} → {ver.get('last')} · {state}"
            )
        if check_lines:
            detail += "\n\nSaved files:\n" + "\n".join(check_lines)
        QMessageBox.information(self, "Fetch complete", detail)

    def _on_fetch_failed(self, detail: str):
        self._append_log(detail)
        reason = detail.split("\nTraceback", 1)[0].strip()
        hint = "" if "Nothing was written" in reason or "nothing was written" in reason else (
            "Could not fetch data. On Windows, open MT5 and log in first.\n\n"
        )
        QMessageBox.critical(
            self, "Fetch failed",
            f"{hint}{reason[:800]}\n\n(Full details are in the Fetch log.)",
        )

    def _on_fetch_thread_finished(self):
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.convert_btn.setEnabled(True)
        self._worker = None

    def _start_convert_custom(self):
        if self._fetch_via_worker or (self._worker is not None and self._worker.isRunning()):
            QMessageBox.warning(self, "Busy", "Wait for the current fetch to finish.")
            return
        if self._convert_worker is not None and self._convert_worker.isRunning():
            return
        mins = [m for m, cb in self.custom_tf_checks.items() if cb.isChecked()]
        if not mins:
            QMessageBox.warning(self, "Convert", "Select at least one custom timeframe.")
            return
        root = self.data_root_edit.text().strip() or DEFAULT_DATA_DIR
        root = backtest.resolve_data_root(root, anchor_dir=APP_DIR)
        if os.path.basename(root).lower() in data_fetcher.MARKET_TYPES:
            root = os.path.dirname(root) or root
        symbol = self.symbol_edit.text().strip() or "XAUUSD"
        market = self._selected_market_type()
        job = {
            "data_root": root,
            "symbol": symbol,
            "minutes": mins,
            "market_type": market,
        }
        self._append_log(
            f"Converting 1min → {[f'{m}min' for m in mins]} for {symbol}…"
        )
        self.convert_btn.setEnabled(False)
        self.start_btn.setEnabled(False)
        self._convert_worker = ConvertCustomTFWorker(job, self)
        self._convert_worker.log_line.connect(self._append_log)
        self._convert_worker.finished_ok.connect(self._on_convert_ok)
        self._convert_worker.failed.connect(self._on_convert_failed)
        self._convert_worker.finished.connect(self._on_convert_thread_finished)
        self._convert_worker.start()

    def _on_convert_ok(self, results: dict):
        parts = [f"{folder}: {count} bars" for folder, count in sorted(results.items())]
        summary = ", ".join(parts) if parts else "(nothing written)"
        self._append_log(f"Convert finished — {summary}")
        self._refresh_detect_summary()
        QMessageBox.information(
            self,
            "Custom timeframes ready",
            "Wrote custom folders from 1min data:\n\n"
            + "\n".join(parts or ["(no bars)"])
            + "\n\nUse Backtest Parameters → Timeframes → Custom to include them.",
        )

    def _on_convert_failed(self, detail: str):
        self._append_log(detail)
        QMessageBox.critical(
            self,
            "Convert failed",
            "Could not build custom timeframes from 1min data.\n\n"
            "Fetch 1min first, then try again.\n\n"
            f"{detail[:800]}",
        )

    def _on_convert_thread_finished(self):
        self.convert_btn.setEnabled(True)
        self.start_btn.setEnabled(True)
        self._convert_worker = None

    def closeEvent(self, event):
        if self._fetch_via_worker:
            self._stop_fetch()
            self._finish_worker_fetch_ui()
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            self._worker.wait(3000)
        if self._convert_worker is not None and self._convert_worker.isRunning():
            self._convert_worker.wait(3000)
        super().closeEvent(event)


class LiveNotificationsDialog(QDialog):
    """
    Full Notification Manager:
      1) Connect Telegram (token + Live / Dry-run chats)
      2) Enable alerts per running strategy slot (full details)
      3) Recent alert log
    """

    def __init__(self, dashboard: "BacktestDashboard"):
        super().__init__(dashboard)
        self._dash = dashboard
        self.setWindowTitle("Notification Manager")
        self.setSizeGripEnabled(True)
        self.setMinimumSize(720, 720)
        self.resize(1080, 1080)
        # Keep room to shrink on smaller screens; user can drag the corner
        self.setMaximumSize(1600, 1400)

        from notification.manager import MODE_DRY_RUN, MODE_LIVE
        from notification.store import bot_to_dict
        import uuid

        self._MODE_LIVE = MODE_LIVE
        self._MODE_DRY = MODE_DRY_RUN
        self._live_id = uuid.uuid4().hex[:10]
        self._dry_id = uuid.uuid4().hex[:10]

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        tip = QLabel(
            "Connect Telegram, then toggle <b>Alert</b> on each slot. "
            "Optional <b>notify hours</b> mute Telegram outside that window — "
            "bots keep trading. All accounts / slots listed (running first)."
        )
        tip.setWordWrap(True)
        tip.setTextFormat(Qt.RichText)
        tip.setObjectName("sectionHint")
        tip.setToolTip(
            "Token from @BotFather. Chat id from @userinfobot "
            "(message your bot once first).\n"
            "Notify hours use this PC’s local clock."
        )
        root.addWidget(tip)

        # ---- 1. Connection ----
        token_box = QGroupBox("1. Telegram")
        token_box.setObjectName("fieldGroup")
        token_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        form = QFormLayout(token_box)
        form.setContentsMargins(14, 12, 14, 12)
        form.setSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        def _action_btn(label: str) -> QPushButton:
            btn = QPushButton(label)
            btn.setObjectName("secondaryButton")
            btn.setMinimumWidth(100)
            btn.setMinimumHeight(36)
            btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            return btn

        token_row = QWidget()
        token_h = QHBoxLayout(token_row)
        token_h.setContentsMargins(0, 0, 0, 0)
        token_h.setSpacing(10)
        self.shared_token = QLineEdit()
        self.shared_token.setEchoMode(QLineEdit.Password)
        self.shared_token.setPlaceholderText("Bot token from @BotFather")
        self.shared_token.setMinimumHeight(36)
        token_h.addWidget(self.shared_token, 1)
        self._show_token_btn = _action_btn("Show")
        self._show_token_btn.setCheckable(True)
        self._show_token_btn.toggled.connect(self._on_show_token_toggled)
        token_h.addWidget(self._show_token_btn)
        form.addRow("Token", token_row)

        live_row = QWidget()
        live_h = QHBoxLayout(live_row)
        live_h.setContentsMargins(0, 0, 0, 0)
        live_h.setSpacing(10)
        self.live_enabled = QCheckBox("On")
        self.live_enabled.setChecked(True)
        live_h.addWidget(self.live_enabled)
        self.live_chat = QLineEdit()
        self.live_chat.setPlaceholderText("Live chat id")
        self.live_chat.setMinimumHeight(36)
        self.live_chat.textChanged.connect(self._sync_same_chat_if_needed)
        live_h.addWidget(self.live_chat, 1)
        live_test = _action_btn("Test Live")
        live_test.clicked.connect(lambda: self._test_channel("live"))
        live_h.addWidget(live_test)
        form.addRow("Live", live_row)

        dry_row = QWidget()
        dry_h = QHBoxLayout(dry_row)
        dry_h.setContentsMargins(0, 0, 0, 0)
        dry_h.setSpacing(10)
        self.dry_enabled = QCheckBox("On")
        self.dry_enabled.setChecked(True)
        dry_h.addWidget(self.dry_enabled)
        self.dry_chat = QLineEdit()
        self.dry_chat.setPlaceholderText("Dry-run chat id (entry only)")
        self.dry_chat.setMinimumHeight(36)
        dry_h.addWidget(self.dry_chat, 1)
        dry_test = _action_btn("Test Dry")
        dry_test.clicked.connect(lambda: self._test_channel("dry"))
        dry_h.addWidget(dry_test)
        form.addRow("Dry-run", dry_row)

        self.same_chat_cb = QCheckBox("Same chat for both (testing)")
        self.same_chat_cb.toggled.connect(self._on_same_chat_toggled)
        form.addRow("", self.same_chat_cb)

        hours_row = QWidget()
        hours_h = QHBoxLayout(hours_row)
        hours_h.setContentsMargins(0, 0, 0, 0)
        hours_h.setSpacing(10)
        self.notify_window_cb = QCheckBox("Only notify between")
        self.notify_window_cb.setToolTip(
            "When on, Telegram alerts are sent only inside this local-time window.\n"
            "Trading / dry-run keep running outside the window — you just sleep in peace.\n"
            "Overnight ok (e.g. 22:00 → 07:00). Leave off to get alerts anytime."
        )
        hours_h.addWidget(self.notify_window_cb)
        self.notify_start_edit = QLineEdit("09:00")
        self.notify_start_edit.setPlaceholderText("HH:MM start")
        self.notify_start_edit.setMaximumWidth(90)
        self.notify_start_edit.setMinimumHeight(36)
        hours_h.addWidget(self.notify_start_edit)
        hours_h.addWidget(QLabel("→"))
        self.notify_end_edit = QLineEdit("22:00")
        self.notify_end_edit.setPlaceholderText("HH:MM end")
        self.notify_end_edit.setMaximumWidth(90)
        self.notify_end_edit.setMinimumHeight(36)
        hours_h.addWidget(self.notify_end_edit)
        hours_h.addWidget(QLabel("(local)"))
        hours_h.addStretch()
        self.notify_window_cb.toggled.connect(self._on_notify_window_toggled)
        self._on_notify_window_toggled(False)
        form.addRow("Notify hours", hours_row)
        root.addWidget(token_box)

        # ---- 2. All slots ----
        strat_box = QGroupBox("2. All slots — Alert on/off")
        strat_box.setObjectName("fieldGroup")
        strat_layout = QVBoxLayout(strat_box)
        strat_layout.setContentsMargins(12, 10, 12, 10)
        strat_layout.setSpacing(8)

        head = QHBoxLayout()
        self.slot_count_label = QLabel("")
        self.slot_count_label.setObjectName("sectionHint")
        head.addWidget(self.slot_count_label, 1)
        refresh_s = _action_btn("Refresh")
        refresh_s.clicked.connect(self._reload_strategies)
        head.addWidget(refresh_s)
        strat_layout.addLayout(head)

        self.strategy_table = QTableWidget(0, 8)
        self.strategy_table.setHorizontalHeaderLabels(
            ["Alert", "Account", "Slot", "Symbol", "TF", "Strategy", "Magic", "Status"]
        )
        self.strategy_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.strategy_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.strategy_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.strategy_table.verticalHeader().setVisible(False)
        hdr = self.strategy_table.horizontalHeader()
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setMinimumSectionSize(70)
        self.strategy_table.setAlternatingRowColors(True)
        self.strategy_table.setMinimumHeight(320)
        self.strategy_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        strat_layout.addWidget(self.strategy_table, 1)

        strat_btns = QHBoxLayout()
        all_on = _action_btn("All on")
        all_on.clicked.connect(lambda: self._set_all_alerts(True))
        all_off = _action_btn("All off")
        all_off.clicked.connect(lambda: self._set_all_alerts(False))
        strat_btns.addWidget(all_on)
        strat_btns.addWidget(all_off)
        strat_btns.addStretch()
        strat_layout.addLayout(strat_btns)
        root.addWidget(strat_box, 1)

        # ---- 3. Recent ----
        recent_box = QGroupBox("3. Recent alerts")
        recent_box.setObjectName("fieldGroup")
        recent_layout = QVBoxLayout(recent_box)
        recent_layout.setContentsMargins(12, 10, 12, 10)
        filter_row = QHBoxLayout()
        self.event_filter = QComboBox()
        self.event_filter.addItem("All", "all")
        self.event_filter.addItem("Live", MODE_LIVE)
        self.event_filter.addItem("Dry-run", MODE_DRY_RUN)
        self.event_filter.setMinimumWidth(140)
        self.event_filter.currentIndexChanged.connect(self._reload_events)
        filter_row.addWidget(QLabel("Show"))
        filter_row.addWidget(self.event_filter)
        filter_row.addStretch()
        recent_layout.addLayout(filter_row)
        self.events_list = QPlainTextEdit()
        self.events_list.setReadOnly(True)
        self.events_list.setMinimumHeight(160)
        self.events_list.setPlaceholderText("Alerts appear here after trades.")
        recent_layout.addWidget(self.events_list)
        root.addWidget(recent_box)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        save_btn = buttons.button(QDialogButtonBox.Save)
        save_btn.setText("Save & close")
        save_btn.setMinimumWidth(120)
        save_btn.setMinimumHeight(40)
        cancel_btn = buttons.button(QDialogButtonBox.Cancel)
        cancel_btn.setMinimumWidth(100)
        cancel_btn.setMinimumHeight(40)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        bots = [bot_to_dict(b) for b in self._dash._notification_manager.list_bots()]
        self._load_from_bots(bots)
        self._reload_strategies()
        self._reload_events()
        self._test_btn = live_test

    def _on_show_token_toggled(self, checked: bool):
        self.shared_token.setEchoMode(
            QLineEdit.Normal if checked else QLineEdit.Password
        )
        self._show_token_btn.setText("Hide" if checked else "Show")

    def _on_notify_window_toggled(self, checked: bool):
        self.notify_start_edit.setEnabled(bool(checked))
        self.notify_end_edit.setEnabled(bool(checked))

    def _on_same_chat_toggled(self, checked: bool):
        if checked:
            self.dry_chat.setText(self.live_chat.text())
            self.dry_chat.setEnabled(False)
        else:
            self.dry_chat.setEnabled(True)

    def _sync_same_chat_if_needed(self, _text: str = ""):
        if self.same_chat_cb.isChecked():
            self.dry_chat.setText(self.live_chat.text())

    def _find_bot(self, bots: list, mode: str) -> Optional[dict]:
        exact = next((b for b in bots if b.get("mode") == mode and b.get("enabled", True)), None)
        if exact:
            return exact
        both = next((b for b in bots if b.get("mode") == "both"), None)
        return both

    def _notify_window_from_bots(self, bots: list) -> tuple:
        """Return (start_hhmm, end_hhmm) from first bot that has a window set."""
        for b in bots or []:
            start = live_accounts.normalize_hhmm(str(b.get("notify_start_hhmm") or ""))
            end = live_accounts.normalize_hhmm(str(b.get("notify_end_hhmm") or ""))
            if start or end:
                return start, end
        return "", ""

    def _load_from_bots(self, bots: list):
        live = self._find_bot(bots, self._MODE_LIVE)
        dry = self._find_bot(bots, self._MODE_DRY)
        token = ""
        if live:
            token = str(live.get("bot_token") or "")
            self._live_id = str(live.get("id") or self._live_id)
        if dry and not token:
            token = str(dry.get("bot_token") or "")
        if not token and bots:
            token = str(bots[0].get("bot_token") or "")
        self.shared_token.setText(token)

        if live:
            self.live_enabled.setChecked(bool(live.get("enabled", True)))
            self.live_chat.setText(str(live.get("chat_id") or ""))
        elif bots and str(bots[0].get("mode")) == "both":
            self.live_enabled.setChecked(bool(bots[0].get("enabled", True)))
            self.live_chat.setText(str(bots[0].get("chat_id") or ""))

        if dry:
            self._dry_id = str(dry.get("id") or self._dry_id)
            self.dry_enabled.setChecked(bool(dry.get("enabled", True)))
            self.dry_chat.setText(str(dry.get("chat_id") or ""))
        elif bots and str(bots[0].get("mode")) == "both":
            self.dry_enabled.setChecked(bool(bots[0].get("enabled", True)))
            self.dry_chat.setText(str(bots[0].get("chat_id") or ""))

        if (
            self.live_chat.text().strip()
            and self.live_chat.text().strip() == self.dry_chat.text().strip()
        ):
            self.same_chat_cb.setChecked(True)

        start, end = self._notify_window_from_bots(bots)
        if start or end:
            self.notify_window_cb.setChecked(True)
            self.notify_start_edit.setText(start or "09:00")
            self.notify_end_edit.setText(end or "22:00")
        else:
            self.notify_window_cb.setChecked(False)
            self.notify_start_edit.setText("09:00")
            self.notify_end_edit.setText("22:00")
        self._on_notify_window_toggled(self.notify_window_cb.isChecked())

    def _reload_strategies(self):
        """List every slot on every account — running slots first."""
        desk = self._dash._live_desk
        desk.ensure_defaults()
        workers = getattr(self._dash, "_live_workers", {}) or {}
        table = self.strategy_table
        table.setRowCount(0)

        slots = list(desk.slots)
        slots.sort(
            key=lambda s: (
                0 if s.id in workers else 1,
                (desk.account_by_id(s.account_id).name if desk.account_by_id(s.account_id) else ""),
                s.name or "",
                s.timeframe or "",
            )
        )
        running_n = sum(1 for s in slots if s.id in workers)
        if hasattr(self, "slot_count_label"):
            self.slot_count_label.setText(
                f"{len(slots)} slot(s) · {running_n} running · "
                f"{len(desk.accounts)} account(s)"
            )

        for slot in slots:
            acc = desk.account_by_id(slot.account_id)
            row = table.rowCount()
            table.insertRow(row)

            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Checked if getattr(slot, "notify_enabled", True) else Qt.Unchecked)
            chk.setData(Qt.UserRole, slot.id)
            chk.setToolTip("Send Telegram alerts for this slot")
            table.setItem(row, 0, chk)

            running = slot.id in workers
            stopping = slot.id in getattr(self._dash, "_live_stopping_slots", set())
            if running and stopping:
                status = "STOPPING"
            elif running:
                status = "RUNNING"
            else:
                status = "stopped"
            preset = self._dash._slot_strategy_label(slot)
            values = [
                acc.name if acc else (slot.account_id or "?"),
                slot.name,
                slot.symbol,
                slot.timeframe,
                preset,
                str(slot.magic),
                status,
            ]
            for col, text in enumerate(values, start=1):
                item = QTableWidgetItem(str(text))
                item.setData(Qt.UserRole, slot.id)
                if running and col == 7:
                    item.setForeground(Qt.darkGreen)
                table.setItem(row, col, item)
            table.setRowHeight(row, 24)
        table.resizeColumnsToContents()

    def _set_all_alerts(self, enabled: bool):
        state = Qt.Checked if enabled else Qt.Unchecked
        for row in range(self.strategy_table.rowCount()):
            item = self.strategy_table.item(row, 0)
            if item is not None:
                item.setCheckState(state)

    def _apply_strategy_alerts_to_desk(self) -> int:
        """Write Alert checkboxes back onto LiveSlot.notify_enabled. Returns enabled count."""
        desk = self._dash._live_desk
        on_count = 0
        for row in range(self.strategy_table.rowCount()):
            item = self.strategy_table.item(row, 0)
            if item is None:
                continue
            sid = item.data(Qt.UserRole)
            slot = desk.slot_by_id(str(sid)) if sid else None
            if slot is None:
                continue
            on = item.checkState() == Qt.Checked
            slot.notify_enabled = on
            if on:
                on_count += 1
        return on_count

    def _build_bots_draft(self) -> list:
        import uuid
        from notification.manager import NotificationBot
        from notification.store import bot_to_dict

        token = self.shared_token.text().strip()
        live_chat = self.live_chat.text().strip()
        dry_chat = self.dry_chat.text().strip()
        if self.same_chat_cb.isChecked():
            dry_chat = live_chat

        notify_start = ""
        notify_end = ""
        if self.notify_window_cb.isChecked():
            notify_start = live_accounts.normalize_hhmm(self.notify_start_edit.text())
            notify_end = live_accounts.normalize_hhmm(self.notify_end_edit.text())

        rows = []
        if self.live_enabled.isChecked() and token and live_chat:
            rows.append(bot_to_dict(NotificationBot(
                id=self._live_id or uuid.uuid4().hex[:10],
                name="Live trades",
                bot_token=token,
                chat_id=live_chat,
                enabled=True,
                mode=self._MODE_LIVE,
                notify_start_hhmm=notify_start,
                notify_end_hhmm=notify_end,
            )))
        if self.dry_enabled.isChecked() and token and dry_chat:
            rows.append(bot_to_dict(NotificationBot(
                id=self._dry_id or uuid.uuid4().hex[:10],
                name="Dry-run / paper",
                bot_token=token,
                chat_id=dry_chat,
                enabled=True,
                mode=self._MODE_DRY,
                notify_start_hhmm=notify_start,
                notify_end_hhmm=notify_end,
            )))
        return rows

    def _test_channel(self, which: str):
        token = self.shared_token.text().strip()
        chat = (
            self.live_chat.text().strip()
            if which == "live"
            else (
                self.live_chat.text().strip()
                if self.same_chat_cb.isChecked()
                else self.dry_chat.text().strip()
            )
        )
        if not token or not chat:
            QMessageBox.warning(
                self,
                "Telegram",
                "Enter the bot token and this channel’s chat id first.",
            )
            return
        label = "LIVE" if which == "live" else "DRY RUN"
        self._dash._test_telegram_notification_to(
            token,
            chat,
            text=(
                f"Hammer — {label} channel test\n"
                "If you see this, alerts for this lane are connected."
            ),
            test_button=self._test_btn,
        )

    def _reload_events(self):
        mode = self.event_filter.currentData()
        events = self._dash._notification_manager.list_events(
            mode=None if mode == "all" else mode,
            limit=50,
        )
        if not events:
            self.events_list.setPlainText("")
            return
        lines = []
        for ev in events:
            lane = "DRY" if ev.mode == self._MODE_DRY else "LIVE"
            acc = ev.account_name or ev.account_id or "-"
            lines.append(
                f"{ev.ts}  [{lane}]  {ev.event}  {ev.symbol} {ev.timeframe}  "
                f"{ev.direction}  · {acc}  → {ev.bot_name}"
                + (f"  ({ev.detail})" if ev.detail else "")
            )
        self.events_list.setPlainText("\n".join(lines))

    def _on_save(self):
        token = self.shared_token.text().strip()
        if (self.live_enabled.isChecked() or self.dry_enabled.isChecked()) and not token:
            QMessageBox.warning(self, "Telegram", "Paste a bot token before saving.")
            return
        if self.live_enabled.isChecked() and not self.live_chat.text().strip():
            QMessageBox.warning(self, "Telegram", "Enter a Live chat id (or turn Live alerts off).")
            return
        if self.dry_enabled.isChecked() and not (
            self.dry_chat.text().strip() or self.same_chat_cb.isChecked()
        ):
            QMessageBox.warning(self, "Telegram", "Enter a Dry-run chat id (or turn Dry-run alerts off).")
            return
        if self.notify_window_cb.isChecked():
            start = live_accounts.normalize_hhmm(self.notify_start_edit.text())
            end = live_accounts.normalize_hhmm(self.notify_end_edit.text())
            if not start or not end:
                QMessageBox.warning(
                    self,
                    "Telegram",
                    "Notify hours need valid start and end times (HH:MM), "
                    "or turn the option off for alerts anytime.",
                )
                return
            self.notify_start_edit.setText(start)
            self.notify_end_edit.setText(end)

        on_count = self._apply_strategy_alerts_to_desk()
        self._dash._save_live_desk()
        rows = self._build_bots_draft()
        self._dash._save_notification_bots(rows)
        self._dash._apply_live_telegram_settings()
        self._dash._refresh_live_telegram_status()
        self._dash._refresh_live_desk_tables()
        hours_note = "anytime"
        if self.notify_window_cb.isChecked():
            hours_note = (
                f"{live_accounts.normalize_hhmm(self.notify_start_edit.text())}"
                f"–{live_accounts.normalize_hhmm(self.notify_end_edit.text())} local"
            )
        self._dash._live_log(
            f"Notification Manager saved "
            f"(Live={'on' if self.live_enabled.isChecked() else 'off'}, "
            f"Dry-run={'on' if self.dry_enabled.isChecked() else 'off'}, "
            f"notify hours={hours_note}, "
            f"slot alerts={on_count}/{self.strategy_table.rowCount()})."
        )
        self.accept()

    def closeEvent(self, event):
        self._dash._cancel_telegram_test_worker()
        super().closeEvent(event)


class ApiAccountDialog(QDialog):
    """Add / edit one broker API account (login + server)."""

    def __init__(self, parent=None, account: Optional[ApiAccount] = None):
        super().__init__(parent)
        self._account = account
        self.setWindowTitle("Edit account" if account else "Add account")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        tip = QLabel(
            "Any broker account — login, password, and the exact server name "
            "your broker gives you. Connect from the table; no charts open here. "
            "The password is saved encrypted for your Windows user on this PC, "
            "so you do not have to type it again after restarting the app."
        )
        tip.setWordWrap(True)
        tip.setObjectName("sectionHint")
        layout.addWidget(tip)
        form = QFormLayout()
        form.setSpacing(10)
        self.name_edit = QLineEdit(account.name if account else "")
        self.name_edit.setPlaceholderText("e.g. IC Markets demo")
        self.login_edit = QLineEdit(account.login if account else "")
        self.login_edit.setPlaceholderText("Account number")
        self.password_edit = QLineEdit(account.password if account else "")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("Saved encrypted on this PC")
        self.server_edit = QLineEdit(account.server if account else "")
        self.server_edit.setPlaceholderText("Exact broker server name")
        self.server_edit.setToolTip(
            "Use the exact server string your broker provides for this account."
        )
        # Silent engine field — never shown (no official MetaQuotes cloud API).
        self._terminal_path = (account.terminal_path if account else "") or ""
        self.enabled_cb = QCheckBox("Enabled")
        self.enabled_cb.setChecked(True if account is None else bool(account.enabled))
        self.notes_edit = QLineEdit(account.notes if account else "")
        self.notes_edit.setPlaceholderText("Optional")
        form.addRow("Display name", self.name_edit)
        form.addRow("Login", self.login_edit)
        form.addRow("Password", self.password_edit)
        form.addRow("Server", self.server_edit)
        form.addRow("", self.enabled_cb)
        form.addRow("Notes", self.notes_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        login = self.login_edit.text().strip()
        if login and not login.isdigit():
            QMessageBox.warning(
                self, "Add account", "Login must be the numeric MT5 account number (digits only).",
            )
            self.login_edit.setFocus()
            return
        super().accept()

    def values(self) -> ApiAccount:
        base = self._account or ApiAccount.new()
        return ApiAccount(
            id=base.id,
            name=self.name_edit.text().strip() or "API account",
            kind=KIND_HEADLESS,
            login=self.login_edit.text().strip(),
            server=self.server_edit.text().strip(),
            terminal_path=getattr(self, "_terminal_path", "") or "",
            api_base_url="",
            api_account_id="",
            enabled=self.enabled_cb.isChecked(),
            notes=self.notes_edit.text().strip(),
            password=self.password_edit.text(),
            api_key="",
        )


class ApiStrategyAssignDialog(QDialog):
    """Bind one saved preset + timeframe to an API account (algo desk)."""

    def __init__(
        self,
        parent=None,
        *,
        account: ApiAccount,
        binding: Optional[StrategyBinding] = None,
        presets_dir: str = "",
    ):
        super().__init__(parent)
        self._account = account
        self._binding = binding
        self._presets_dir = presets_dir or PRESETS_DIR
        self.setWindowTitle(f"Assign strategy — {account.name}")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        tip = QLabel(
            "Pick a saved preset and one timeframe from that preset. "
            "Each API account can run a different strategy. "
            "Live slots are separate and unchanged."
        )
        tip.setWordWrap(True)
        tip.setObjectName("sectionHint")
        layout.addWidget(tip)
        form = QFormLayout()
        self.preset_combo = QComboBox()
        self._fill_presets()
        self.preset_combo.currentIndexChanged.connect(self._reload_timeframes)
        self.tf_combo = QComboBox()
        self.symbol_edit = QLineEdit((binding.symbol if binding else "") or "XAUUSD")
        self.magic_spin = QSpinBox()
        self.magic_spin.setRange(1, 2_000_000_000)
        self.magic_spin.setValue(int(binding.magic) if binding else 1100)
        self.volume_edit = QLineEdit((binding.volume if binding else "") or "0.01")
        self.order_mode_combo = QComboBox()
        for mode_id, label in LIVE_ORDER_MODES:
            self.order_mode_combo.addItem(label, mode_id)
        saved_mode = str(getattr(binding, "order_mode", "market") or "market") if binding else "market"
        mode_idx = self.order_mode_combo.findData(saved_mode)
        self.order_mode_combo.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
        self.order_mode_combo.setToolTip(
            "How this account enters when the strategy signals — same choices as the Live tab."
        )
        self.limit_offset_edit = QLineEdit(
            f"{float(getattr(binding, 'limit_offset_points', 0.0) or 0.0):g}" if binding else "0"
        )
        self.limit_offset_edit.setToolTip("Points added to the limit price (Limit ± offset only).")
        self.order_mode_combo.currentIndexChanged.connect(self._sync_offset_enabled)
        self._sync_offset_enabled()
        self.enabled_cb = QCheckBox("Enabled")
        self.enabled_cb.setChecked(True if binding is None else bool(binding.enabled))
        self.dry_run_cb = QCheckBox("Dry-run (no real orders)")
        self.dry_run_cb.setChecked(True if binding is None else bool(getattr(binding, "dry_run", True)))
        self.dry_run_cb.setToolTip("Uncheck only when you want this API account to place live MT5 orders.")
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("sectionHint")
        self.meta_label.setWordWrap(True)
        form.addRow("Account", QLabel(f"{account.name}  ({account.login or '—'} @ {account.server or '—'})"))
        form.addRow("Preset", self.preset_combo)
        form.addRow("Timeframe", self.tf_combo)
        form.addRow("Symbol", self.symbol_edit)
        form.addRow("Magic", self.magic_spin)
        form.addRow("Volume", self.volume_edit)
        form.addRow("Order type", self.order_mode_combo)
        form.addRow("Limit offset (points)", self.limit_offset_edit)
        form.addRow("", self.enabled_cb)
        form.addRow("", self.dry_run_cb)
        layout.addLayout(form)
        layout.addWidget(self.meta_label)
        if binding and binding.preset_file:
            idx = self.preset_combo.findData(binding.preset_file)
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
        self._reload_timeframes()
        if binding and binding.timeframe:
            tidx = self.tf_combo.findData(binding.timeframe)
            if tidx < 0:
                tidx = self.tf_combo.findText(binding.timeframe)
            if tidx >= 0:
                self.tf_combo.setCurrentIndex(tidx)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _sync_offset_enabled(self, *_args) -> None:
        self.limit_offset_edit.setEnabled(self.order_mode_combo.currentData() == "limit_offset")

    def _limit_offset_value(self) -> Optional[float]:
        try:
            return float(self.limit_offset_edit.text().strip().replace(",", ".") or "0")
        except ValueError:
            return None

    def accept(self) -> None:
        problem = ""
        if self.order_mode_combo.currentData() == "limit_offset" and self._limit_offset_value() is None:
            problem = "Limit offset must be a number of points (e.g. 20)."
        elif not self.preset_combo.currentData():
            problem = "Pick a preset (save one from Parameters first)."
        elif not self.tf_combo.currentData():
            problem = "This preset has no enabled timeframe — enable one and re-save the preset."
        else:
            raw = self.volume_edit.text().strip().replace(",", ".") or "0.01"
            try:
                ok = float(raw) > 0
            except ValueError:
                ok = False
            if not ok:
                problem = "Volume must be a number of lots above 0 (e.g. 0.01)."
        if problem:
            QMessageBox.warning(self, "Assign strategy", problem)
            return
        super().accept()

    def _fill_presets(self) -> None:
        self.preset_combo.clear()
        folder = self._presets_dir
        if not os.path.isdir(folder):
            return
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            self.preset_combo.addItem(name, name)

    def _reload_timeframes(self, *_args) -> None:
        self.tf_combo.clear()
        filename = str(self.preset_combo.currentData() or "")
        if not filename:
            self.meta_label.setText("Save a preset from Parameters first.")
            return
        path = os.path.join(self._presets_dir, filename)
        data, err = read_preset_file(path)
        if data is None:
            self.meta_label.setText(err or "Could not read preset")
            return
        tfs = enabled_timeframes_from_preset(data)
        for tf in tfs:
            self.tf_combo.addItem(tf, tf)
        saved = str(data.get("saved_at") or "—")
        pattern = str(data.get("pattern") or "—")
        self.meta_label.setText(
            f"Preset saved_at: {saved}  ·  pattern: {pattern}  ·  "
            f"{len(tfs)} enabled timeframe(s)"
        )
        if not tfs:
            self.meta_label.setText(
                self.meta_label.text() + "\nNo enabled timeframes in this preset — enable TFs and re-save."
            )

    def values(self) -> StrategyBinding:
        base = self._binding
        preset = str(self.preset_combo.currentData() or "").strip()
        tf = str(self.tf_combo.currentData() or self.tf_combo.currentText() or "").strip()
        path = os.path.join(self._presets_dir, preset) if preset else ""
        data, _ = read_preset_file(path) if path else (None, "")
        preset_saved = str((data or {}).get("saved_at") or "")
        b = StrategyBinding.new(
            self._account.id,
            preset,
            tf,
            symbol=self.symbol_edit.text().strip() or "XAUUSD",
            magic=int(self.magic_spin.value()),
            volume=self.volume_edit.text().strip() or "0.01",
        )
        if base is not None:
            b.id = base.id
        b.enabled = self.enabled_cb.isChecked()
        b.dry_run = self.dry_run_cb.isChecked()
        b.order_mode = str(self.order_mode_combo.currentData() or "market")
        b.limit_offset_points = self._limit_offset_value() or 0.0
        b.preset_saved_at = preset_saved
        return b


class LiveAccountDialog(QDialog):
    """MT5 login for one saved account. Connect always uses the Active account."""

    def __init__(self, parent=None, account: Optional[live_accounts.LiveAccount] = None):
        super().__init__(parent)
        self.setWindowTitle("Live account — MT5 login")
        self.setMinimumWidth(460)
        acc = account
        layout = QVBoxLayout(self)
        # Prefer BacktestDashboard helper when available
        host = parent
        make_info = None
        while host is not None:
            if hasattr(host, "_make_info_icon"):
                make_info = host._make_info_icon
                break
            host = host.parentWidget() if hasattr(host, "parentWidget") else None
        if make_info is not None:
            layout.addWidget(
                make_info(
                    "MT5 login lives here — not in Settings.\n"
                    "A new account opens its own Live tab (Results / Parameters stay shared).\n"
                    "Each account runs in its own worker process so two logins can trade in parallel.\n"
                    "Set a separate terminal64.exe path per account when possible.\n\n"
                    "Schedule start — Start all slots at local HH:MM (must be Connected).\n"
                    "Schedule stop — Stop slots AND close all open positions for this account’s magics.\n"
                    "Flatten all at — optional extra close-only clock if different from stop.",
                    label="How Live account works",
                )
            )
        else:
            hint = QLabel(
                "MT5 login for this account. Hover Schedule fields for start/stop/flatten help."
            )
            hint.setObjectName("sectionHint")
            layout.addWidget(hint)
        form = QFormLayout()
        self.name_edit = QLineEdit(acc.name if acc else "Account")
        self.login_edit = QLineEdit(acc.login if acc else "")
        self.password_edit = QLineEdit(acc.password if acc else "")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("Saved on this computer, not in the account file")
        self.server_edit = QLineEdit(acc.server if acc else "")
        self.path_edit = QLineEdit(acc.terminal_path if acc else "")
        self.path_edit.setPlaceholderText("Optional — path to this account’s terminal64.exe")
        self.data_folder_edit = QLineEdit(
            getattr(acc, "data_folder", "") if acc else ""
        )
        slug_preview = (
            acc.data_slug() if acc is not None else live_accounts.data_folder_slug("Account")
        )
        self.data_folder_edit.setPlaceholderText(
            f"Optional — leave empty to use '{slug_preview}' from the display name"
        )
        self.data_folder_edit.setToolTip(
            "History CSVs are saved under data/<this>/\n"
            f"Example: data/{slug_preview}/XAUUSD/1hour/\n"
            "Letters, numbers, spaces → underscored folder name."
        )
        self.loss_edit = QLineEdit(str(acc.max_daily_loss_usd if acc else 100.0))
        lo, hi = (acc.magic_range() if acc else (live_accounts.MAGIC_BASE, live_accounts.MAGIC_BASE + live_accounts.MAGIC_SERIES_SIZE - 1))
        self.magic_label = QLabel(f"{lo}–{hi}")
        self.flatten_edit = QLineEdit(acc.flatten_hhmm if acc else "")
        self.flatten_edit.setPlaceholderText("HH:MM empty = off")
        self.flatten_edit.setToolTip("Optional close-only clock (local). Use if different from Schedule stop.")
        self.sched_start_edit = QLineEdit(
            getattr(acc, "schedule_start_hhmm", "") if acc else ""
        )
        self.sched_start_edit.setPlaceholderText("HH:MM — Start all slots")
        self.sched_start_edit.setToolTip("Local time to Start all slots (account must be Connected).")
        self.sched_stop_edit = QLineEdit(
            getattr(acc, "schedule_stop_hhmm", "") if acc else ""
        )
        self.sched_stop_edit.setPlaceholderText("HH:MM — Stop + close all")
        self.sched_stop_edit.setToolTip(
            "Local time to stop all slots and close all open positions for this account’s magics."
        )
        form.addRow("Display name", self.name_edit)
        form.addRow("MT5 login", self.login_edit)
        form.addRow("Password", self.password_edit)
        form.addRow("Server", self.server_edit)
        form.addRow("Terminal path", self.path_edit)
        form.addRow("Data folder name", self.data_folder_edit)
        form.addRow("Account max daily loss ($)", self.loss_edit)
        form.addRow("Magic series", self.magic_label)
        form.addRow("Schedule start (local)", self.sched_start_edit)
        form.addRow("Schedule stop (stop + close all)", self.sched_stop_edit)
        form.addRow("Flatten all at (extra close clock)", self.flatten_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> dict:
        try:
            loss = float(self.loss_edit.text().strip() or 100)
        except ValueError:
            loss = 100.0
        return {
            "name": self.name_edit.text().strip() or "Account",
            "login": self.login_edit.text().strip(),
            "password": self.password_edit.text(),
            "server": self.server_edit.text().strip(),
            "terminal_path": self.path_edit.text().strip(),
            "data_folder": self.data_folder_edit.text().strip(),
            "max_daily_loss_usd": max(0.0, loss),
            "flatten_hhmm": live_accounts.normalize_hhmm(self.flatten_edit.text()),
            "schedule_start_hhmm": live_accounts.normalize_hhmm(self.sched_start_edit.text()),
            "schedule_stop_hhmm": live_accounts.normalize_hhmm(self.sched_stop_edit.text()),
        }


class LiveSlotDialog(QDialog):
    """One bot on this Live tab: timeframe, magic, and which preset.json to run."""

    def __init__(
        self,
        parent=None,
        slot: Optional[live_accounts.LiveSlot] = None,
        account_name: str = "",
        preset_choices: Optional[list] = None,
        dashboard: Optional["BacktestDashboard"] = None,
    ):
        super().__init__(parent)
        self._dash = dashboard
        self._slot = slot
        self.setWindowTitle("Live slot")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        hint = QLabel(
            f"This slot runs on <b>{account_name or 'this Live tab'}</b>. "
            "Save your Parameters as a <b>preset.json</b>, then pick it here — "
            "the Strategy column shows that name so you always know what is running. "
            "<b>Timeframe list only shows TFs enabled in that preset</b> "
            "(or currently checked on the Timeframes tab if you use Parameters panel). "
            "Leave preset empty only if you want whatever is currently on Backtest Parameters."
        )
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.RichText)
        hint.setObjectName("sectionHint")
        layout.addWidget(hint)
        form = QFormLayout()
        self.name_edit = QLineEdit(slot.name if slot else "Slot")
        self.symbol_edit = QLineEdit(slot.symbol if slot else "XAUUSD")
        self.tf_combo = QComboBox()
        self.tf_hint = QLabel("")
        self.tf_hint.setObjectName("sectionHint")
        self.tf_hint.setWordWrap(True)
        self.lots_edit = QLineEdit(str(slot.volume if slot else "0.01"))
        self.magic_edit = QLineEdit(str(slot.magic if slot else live_accounts.MAGIC_BASE))
        self.preset_combo = QComboBox()
        self.preset_combo.addItem("Parameters panel (no saved preset)", "")
        for label, filename in (preset_choices or []):
            self.preset_combo.addItem(label, filename)
        if slot and slot.preset_file:
            idx = self.preset_combo.findData(slot.preset_file)
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
        self.preset_combo.currentIndexChanged.connect(self._refresh_timeframe_choices)
        form.addRow("Name", self.name_edit)
        form.addRow("Symbol", self.symbol_edit)
        form.addRow("Strategy preset", self.preset_combo)
        form.addRow("Timeframe", self.tf_combo)
        form.addRow("", self.tf_hint)
        form.addRow("Lots", self.lots_edit)
        form.addRow("Magic", self.magic_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh_timeframe_choices()

    def _panel_enabled_timeframes(self) -> List[str]:
        """TFs currently checked on the dashboard Timeframes tab."""
        dash = self._dash
        if dash is None or not hasattr(dash, "_selected_timeframe_folders"):
            return list(TIMEFRAME_LABELS)
        try:
            folders = list(dash._selected_timeframe_folders() or [])
        except Exception:
            return list(TIMEFRAME_LABELS)
        labels: List[str] = []
        for folder in folders:
            lab = _logic_label_for_folder(str(folder))
            if lab and lab not in labels:
                labels.append(lab)
        if not labels:
            return list(TIMEFRAME_LABELS)
        ordered = [t for t in TIMEFRAME_LABELS if t in labels]
        extras = [t for t in labels if t not in ordered]
        return ordered + extras

    def _refresh_timeframe_choices(self, *_args) -> None:
        preferred = ""
        if self.tf_combo.count():
            preferred = self.tf_combo.currentText()
        elif self._slot is not None:
            preferred = str(self._slot.timeframe or "")

        preset_file = str(self.preset_combo.currentData() or "").strip()
        if preset_file and self._dash is not None and hasattr(self._dash, "_preset_path"):
            path = self._dash._preset_path(preset_file)
            choices = _enabled_timeframes_from_preset_file(path)
            source = "this preset"
        else:
            choices = self._panel_enabled_timeframes()
            source = "Timeframes tab (Parameters)"

        if not choices:
            choices = list(TIMEFRAME_LABELS)

        self.tf_combo.blockSignals(True)
        self.tf_combo.clear()
        self.tf_combo.addItems(choices)
        if preferred and self.tf_combo.findText(preferred) >= 0:
            self.tf_combo.setCurrentText(preferred)
        elif self.tf_combo.count():
            self.tf_combo.setCurrentIndex(0)
        self.tf_combo.blockSignals(False)

        shown = ", ".join(choices)
        self.tf_hint.setText(
            f"Only showing timeframes from <b>{source}</b>: {shown}"
        )
        self.tf_hint.setTextFormat(Qt.RichText)

    def values(self) -> dict:
        try:
            magic = int(self.magic_edit.text().strip() or live_accounts.MAGIC_BASE)
        except ValueError:
            magic = live_accounts.MAGIC_BASE
        return {
            "name": self.name_edit.text().strip() or "Slot",
            "symbol": self.symbol_edit.text().strip() or "XAUUSD",
            "timeframe": self.tf_combo.currentText() or "3m",
            "volume": self.lots_edit.text().strip() or "0.01",
            "magic": magic,
            "preset_file": str(self.preset_combo.currentData() or ""),
        }


class PresetManagerDialog(QDialog):
    """Browse presets/*.json and inspect strategy contents."""

    def __init__(self, dashboard: "BacktestDashboard"):
        super().__init__(dashboard)
        self._dash = dashboard
        self.setWindowTitle("Preset manager")
        self.setMinimumSize(720, 480)
        self.resize(800, 540)
        self.setWindowFlag(Qt.Window, True)
        root = QVBoxLayout(self)
        intro = QLabel(
            "Saved strategies in <b>presets/</b>. Assign the same file to several slots/accounts, "
            "or a different file per slot. Live Start uses the slot’s preset, not whatever is on screen."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        intro.setObjectName("sectionHint")
        root.addWidget(intro)
        split = QHBoxLayout()
        self.list_table = QTableWidget(0, 3)
        self.list_table.setHorizontalHeaderLabels(["File", "Name", "Pattern"])
        self.list_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.list_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list_table.verticalHeader().setVisible(False)
        self.list_table.horizontalHeader().setStretchLastSection(True)
        self.list_table.itemSelectionChanged.connect(self._show_selected)
        split.addWidget(self.list_table, 2)
        self.detail = QTextBrowser()
        self.detail.setOpenExternalLinks(False)
        split.addWidget(self.detail, 3)
        root.addLayout(split, 1)
        btns = QHBoxLayout()
        refresh = QPushButton("Refresh")
        refresh.setObjectName("secondaryButton")
        refresh.clicked.connect(self.refresh)
        load_p = QPushButton("Load into Parameters")
        load_p.setObjectName("secondaryButton")
        load_p.clicked.connect(self._load_into_params)
        folder = QPushButton("Open folder")
        folder.setObjectName("secondaryButton")
        folder.clicked.connect(lambda: self._dash._open_folder(PRESETS_DIR))
        btns.addWidget(refresh)
        btns.addWidget(load_p)
        btns.addWidget(folder)
        btns.addStretch()
        root.addLayout(btns)
        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.close)
        close_btn.accepted.connect(self.close)
        root.addWidget(close_btn)
        self.refresh()

    def _selected_file(self) -> str:
        rows = self.list_table.selectionModel().selectedRows() if self.list_table.selectionModel() else []
        if not rows:
            return ""
        item = self.list_table.item(rows[0].row(), 0)
        if item is None:
            return ""
        return str(item.data(Qt.UserRole) or item.text() or "")

    def refresh(self) -> None:
        self._dash._ensure_example_presets()
        os.makedirs(PRESETS_DIR, exist_ok=True)
        prev = self._selected_file()
        self.list_table.blockSignals(True)
        self.list_table.setRowCount(0)
        try:
            names = sorted(f for f in os.listdir(PRESETS_DIR) if f.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            path = self._dash._preset_path(name)
            display = name
            pattern = "—"
            try:
                with open(path, encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict):
                    display = str(meta.get("display_name") or name)
                    pattern = str(meta.get("pattern") or "—")
            except (OSError, json.JSONDecodeError, TypeError):
                pass
            row = self.list_table.rowCount()
            self.list_table.insertRow(row)
            for col, text in enumerate([name, display, pattern]):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, name)
                self.list_table.setItem(row, col, item)
        self.list_table.blockSignals(False)
        self.list_table.resizeColumnsToContents()
        if prev:
            for r in range(self.list_table.rowCount()):
                it = self.list_table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == prev:
                    self.list_table.selectRow(r)
                    break
        elif self.list_table.rowCount():
            self.list_table.selectRow(0)
        self._show_selected()

    def _show_selected(self) -> None:
        name = self._selected_file()
        if not name:
            self.detail.setHtml("<i>Select a preset.</i>")
            return
        path = self._dash._preset_path(name)
        try:
            with open(path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            self.detail.setPlainText(str(e))
            return
        if not isinstance(meta, dict):
            self.detail.setPlainText("Invalid preset.")
            return
        rules = meta.get("trade_rules") or {}
        tfs = meta.get("timeframes") or {}
        inds = meta.get("indicators_added") or rules.get("indicators_added") or []
        tf_lines = []
        for tf, cfg in tfs.items():
            if not isinstance(cfg, dict):
                continue
            tf_lines.append(
                f"{tf}: RR {cfg.get('rr', '—')} SL {cfg.get('sl', '—')} "
                + (f"min SL {cfg.get('min_sl')} " if _positive_number(cfg.get("min_sl")) else "")
                + f"{'on' if cfg.get('enabled', True) else 'off'}"
            )
        used = []
        for slot in self._dash._live_desk.slots:
            if slot.preset_file == name:
                acc = self._dash._live_desk.account_by_id(slot.account_id)
                used.append(f"{acc.name if acc else '?'} / {slot.name} @ {slot.timeframe}")
        html = (
            f"<b>{meta.get('display_name') or name}</b><br>"
            f"<b>File</b> {name}<br>"
            f"<b>Pattern</b> {meta.get('pattern') or '—'}<br>"
            f"<b>Saved</b> {meta.get('saved_at') or '—'}<br>"
            f"<b>Indicators</b> {', '.join(str(x) for x in inds) or 'none'}<br>"
            f"<b>Rules</b> {rules.get('plain_english') or rules or '—'}<br>"
            f"<b>Timeframes</b><br>{'<br>'.join(tf_lines) or '—'}<br>"
            f"<b>Used by live slots</b><br>"
            + ("<br>".join(used) if used else "<i>not assigned to a slot yet</i>")
        )
        self.detail.setHtml(html)

    def _load_into_params(self) -> None:
        name = self._selected_file()
        if not name:
            return
        path = self._dash._preset_path(name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            QMessageBox.warning(self, "Preset", str(e))
            return
        if not isinstance(data, dict):
            return
        self._dash._apply_preset_snapshot(data)
        if hasattr(self._dash, "preset_combo"):
            idx = self._dash.preset_combo.findData(name)
            if idx >= 0:
                self._dash.preset_combo.setCurrentIndex(idx)
                self._dash._active_preset_file = name
        self._dash._focus_backtest_params_dock()
        self._dash._set_app_status(f"Loaded preset {name} into Parameters.")


class LiveManagerDialog(QDialog):
    """Standalone window: every live account and slot — add, edit, delete."""

    def __init__(self, dashboard: "BacktestDashboard"):
        super().__init__(dashboard)
        self._dash = dashboard
        self.setWindowTitle("Live manager")
        self.setSizeGripEnabled(True)
        self.setMinimumSize(720, 640)
        self.resize(900, 780)
        # Independent tool window — never modal, never blocks live/backtest
        self.setModal(False)
        self.setWindowModality(Qt.NonModal)
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_QuitOnClose, False)

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addWidget(
            dashboard._make_info_icon(
                "Accounts and slots (Ctrl+M toggles this window).\n"
                "Status refreshes in the background without stealing focus from Live or Backtest.\n"
                "Each account has its own magic series (isolated MT5 positions).\n"
                "Use Schedule clocks to auto Start / Stop at local times "
                "(same time for all via Global, or different per account on Edit account).",
                label="How Live manager works",
            )
        )

        sched_box = QGroupBox("Schedule clocks (local system time)")
        sched_layout = QVBoxLayout(sched_box)
        clock_row = QHBoxLayout()
        self.clock_label = QLabel("Local clock: —")
        self.clock_label.setObjectName("sectionHint")
        clock_row.addWidget(self.clock_label, 1)
        clock_row.addWidget(
            dashboard._make_info_icon(
                "Global start / stop use your system local clock.\n"
                "Apply start/stop writes the same HH:MM onto every account "
                "(override one account via Edit account).\n\n"
                "START — Start all slots for that account (must already be Connected).\n\n"
                "STOP — Stop all slots AND close all open positions for that account’s magics "
                "(end-of-day flatten).\n\n"
                "FLATTEN (optional, Edit account) — a second close-only clock if you need "
                "a different time than Stop.\n\n"
                "Clear all schedules removes start/stop times from every account.",
                label="Schedule help",
            )
        )
        sched_layout.addLayout(clock_row)
        g_row = QHBoxLayout()
        g_row.addWidget(QLabel("Global start"))
        self.global_start_edit = QLineEdit(
            live_accounts.normalize_hhmm(
                getattr(dashboard._live_desk, "global_start_hhmm", "") or ""
            )
        )
        self.global_start_edit.setPlaceholderText("HH:MM")
        self.global_start_edit.setMaximumWidth(80)
        self.global_start_edit.setToolTip("Start all slots at this local time (account must be Connected).")
        g_row.addWidget(self.global_start_edit)
        apply_start = QPushButton("Apply start to all")
        apply_start.setObjectName("secondaryButton")
        apply_start.setToolTip("Copy this start time onto every account.")
        apply_start.clicked.connect(self._apply_global_start)
        g_row.addWidget(apply_start)
        g_row.addSpacing(16)
        g_row.addWidget(QLabel("Global stop"))
        self.global_stop_edit = QLineEdit(
            live_accounts.normalize_hhmm(
                getattr(dashboard._live_desk, "global_stop_hhmm", "") or ""
            )
        )
        self.global_stop_edit.setPlaceholderText("HH:MM")
        self.global_stop_edit.setMaximumWidth(80)
        self.global_stop_edit.setToolTip(
            "At this time: stop all slots and close all open positions for each account."
        )
        g_row.addWidget(self.global_stop_edit)
        apply_stop = QPushButton("Apply stop to all")
        apply_stop.setObjectName("secondaryButton")
        apply_stop.setToolTip("Copy this stop time onto every account (stop + close positions).")
        apply_stop.clicked.connect(self._apply_global_stop)
        g_row.addWidget(apply_stop)
        clear_sched = QPushButton("Clear all schedules")
        clear_sched.setObjectName("secondaryButton")
        clear_sched.setToolTip("Clear start and stop times on every account.")
        clear_sched.clicked.connect(self._clear_all_schedules)
        g_row.addWidget(clear_sched)
        g_row.addStretch()
        sched_layout.addLayout(g_row)
        root.addWidget(sched_box)

        acc_box = QGroupBox("Accounts (each has a Live tab)")
        acc_layout = QVBoxLayout(acc_box)
        acc_layout.addWidget(
            dashboard._make_info_icon(
                "Each row is one MT5 login with its own Live tab and magic series.\n"
                "Connect this account before Schedule Start can fire.\n"
                "Start / Stop / Flatten columns show that account’s clock times "
                "(off = empty).\n"
                "Double-click a row or use Edit account to change login, risk, and clocks.",
                label="Accounts help",
            )
        )
        self.acc_table = QTableWidget(0, 9)
        self.acc_table.setHorizontalHeaderLabels(
            ["Account", "Login", "MT5", "Bots", "Risk $", "Magics", "Start", "Stop", "Flatten"]
        )
        self.acc_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.acc_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.acc_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.acc_table.verticalHeader().setVisible(False)
        self.acc_table.horizontalHeader().setStretchLastSection(True)
        self.acc_table.setMinimumHeight(180)
        self.acc_table.setMaximumHeight(280)
        self.acc_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.acc_table.itemSelectionChanged.connect(self._on_account_selected)
        self.acc_table.cellDoubleClicked.connect(lambda *_: self._edit_account())
        acc_layout.addWidget(self.acc_table)
        acc_btns = QHBoxLayout()
        add_a = QPushButton("Add account")
        add_a.setObjectName("secondaryButton")
        add_a.clicked.connect(self._add_account)
        edit_a = QPushButton("Edit account")
        edit_a.setObjectName("secondaryButton")
        edit_a.clicked.connect(self._edit_account)
        del_a = QPushButton("Delete account")
        del_a.setObjectName("secondaryButton")
        del_a.clicked.connect(self._delete_account)
        open_a = QPushButton("Open Live tab")
        open_a.setObjectName("secondaryButton")
        open_a.clicked.connect(self._open_account_tab)
        conn_a = QPushButton("Connect this account")
        conn_a.setObjectName("secondaryButton")
        conn_a.clicked.connect(self._connect_account)
        acc_btns.addWidget(add_a)
        acc_btns.addWidget(edit_a)
        acc_btns.addWidget(del_a)
        acc_btns.addWidget(open_a)
        acc_btns.addWidget(conn_a)
        acc_btns.addStretch()
        acc_layout.addLayout(acc_btns)
        root.addWidget(acc_box)

        slot_box = QGroupBox("Slots")
        slot_layout = QVBoxLayout(slot_box)
        slot_layout.addWidget(
            dashboard._make_info_icon(
                "Each slot is one symbol + timeframe bot on an account.\n"
                "Assign a Strategy preset on Edit slot so live uses the same rules as backtest "
                "(including Hammer with candle 35% pullback %).\n"
                "Magic must be unique. Start from the account’s Live tab or Schedule start.\n"
                "Double-click a row to edit.",
                label="Slots help",
            )
        )
        self.filter_this_account = QCheckBox("Show only selected account")
        self.filter_this_account.setChecked(True)
        self.filter_this_account.toggled.connect(self.refresh)
        slot_layout.addWidget(self.filter_this_account)
        self.slot_table = QTableWidget(0, 9)
        self.slot_table.setHorizontalHeaderLabels(
            ["Alert", "Account", "Slot", "Symbol", "TF", "Strategy", "Magic", "Lots", "Status"]
        )
        self.slot_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.slot_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.slot_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.slot_table.verticalHeader().setVisible(False)
        self.slot_table.horizontalHeader().setStretchLastSection(True)
        self.slot_table.setMinimumHeight(280)
        self.slot_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.slot_table.cellDoubleClicked.connect(lambda *_: self._edit_slot())
        slot_layout.addWidget(self.slot_table, 1)
        slot_btns = QHBoxLayout()
        add_s = QPushButton("Add slot")
        add_s.setObjectName("secondaryButton")
        add_s.clicked.connect(self._add_slot)
        edit_s = QPushButton("Edit slot")
        edit_s.setObjectName("secondaryButton")
        edit_s.clicked.connect(self._edit_slot)
        del_s = QPushButton("Delete slot")
        del_s.setObjectName("secondaryButton")
        del_s.clicked.connect(self._delete_slot)
        slot_btns.addWidget(add_s)
        slot_btns.addWidget(edit_s)
        slot_btns.addWidget(del_s)
        slot_btns.addStretch()
        slot_layout.addLayout(slot_btns)
        root.addWidget(slot_box, 1)

        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.close)
        close_btn.accepted.connect(self.close)
        root.addWidget(close_btn)
        self._poll = QTimer(self)
        self._poll.setInterval(3000)
        self._poll.timeout.connect(self._poll_refresh)
        self._poll.start()
        self.refresh()

    def _poll_refresh(self) -> None:
        """Background status only — skip while a backtest worker is busy so we don't fight the UI."""
        dash = self._dash
        worker = getattr(dash, "_worker_thread", None)
        if worker is not None and getattr(worker, "is_alive", lambda: False)():
            return
        if not self.isVisible():
            return
        try:
            self.clock_label.setText(
                "Local clock: " + datetime.now().strftime("%Y-%m-%d  %H:%M:%S")
            )
        except Exception:
            pass
        self.refresh()

    def _apply_global_start(self) -> None:
        raw = self.global_start_edit.text()
        hhmm = live_accounts.normalize_hhmm(raw)
        if raw.strip() and not hhmm:
            QMessageBox.warning(self, "Schedule", "Start time must be HH:MM (e.g. 09:15).")
            return
        self.global_start_edit.setText(hhmm)
        desk = self._dash._live_desk
        desk.apply_global_schedule(start_hhmm=hhmm)
        self._dash._save_live_desk()
        self._dash._live_log(
            f"[clock] Global start → {hhmm or 'off'} applied to all accounts."
        )
        self.refresh()

    def _apply_global_stop(self) -> None:
        raw = self.global_stop_edit.text()
        hhmm = live_accounts.normalize_hhmm(raw)
        if raw.strip() and not hhmm:
            QMessageBox.warning(self, "Schedule", "Stop time must be HH:MM (e.g. 15:55).")
            return
        self.global_stop_edit.setText(hhmm)
        desk = self._dash._live_desk
        desk.apply_global_schedule(stop_hhmm=hhmm)
        self._dash._save_live_desk()
        self._dash._live_log(
            f"[clock] Global stop → {hhmm or 'off'} applied to all accounts "
            f"(at that time: stop slots + close all positions)."
        )
        self.refresh()

    def _clear_all_schedules(self) -> None:
        ans = QMessageBox.question(
            self,
            "Clear schedules",
            "Clear start and stop times on every account?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        self._dash._live_desk.apply_global_schedule(clear=True)
        self.global_start_edit.setText("")
        self.global_stop_edit.setText("")
        self._dash._save_live_desk()
        self._dash._live_log("[clock] Cleared all account start/stop schedules.")
        self.refresh()

    def closeEvent(self, event) -> None:
        # Hide instead of destroy so Ctrl+M can reopen the same window quickly
        self.hide()
        event.ignore()

    def _selected_account_id(self) -> Optional[str]:
        rows = self.acc_table.selectionModel().selectedRows() if self.acc_table.selectionModel() else []
        if not rows:
            return None
        item = self.acc_table.item(rows[0].row(), 0)
        if item is None:
            return None
        sid = item.data(Qt.UserRole)
        return str(sid) if sid else None

    def _selected_slot_id(self) -> Optional[str]:
        rows = self.slot_table.selectionModel().selectedRows() if self.slot_table.selectionModel() else []
        if not rows:
            return None
        item = self.slot_table.item(rows[0].row(), 0)
        if item is None:
            return None
        sid = item.data(Qt.UserRole)
        return str(sid) if sid else None

    def refresh(self) -> None:
        dash = self._dash
        desk = dash._live_desk
        desk.ensure_defaults()
        prev_acc = self._selected_account_id()
        prev_slot = self._selected_slot_id()
        self.acc_table.blockSignals(True)
        self.acc_table.setRowCount(0)
        for acc in desk.accounts:
            row = self.acc_table.rowCount()
            self.acc_table.insertRow(row)
            nslots = len(desk.slots_for_account(acc.id))
            nrun = sum(1 for s in desk.slots_for_account(acc.id) if s.id in dash._live_workers)
            connected = dash._account_connected(acc.id)
            mt5 = "connected" if connected else "idle"
            bots = f"{nrun}/{nslots} running" if nslots else "0 slots"
            lo, hi = acc.magic_range()
            flatten = acc.flatten_hhmm or "off"
            start_t = getattr(acc, "schedule_start_hhmm", "") or "off"
            stop_t = getattr(acc, "schedule_stop_hhmm", "") or "off"
            values = [
                acc.name,
                acc.login or "—",
                mt5,
                bots,
                f"{acc.max_daily_loss_usd:g}",
                f"{lo}–{hi}",
                start_t,
                stop_t,
                flatten,
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, acc.id)
                self.acc_table.setItem(row, col, item)
        self.acc_table.blockSignals(False)
        self.acc_table.resizeColumnsToContents()
        picked = False
        if prev_acc:
            for r in range(self.acc_table.rowCount()):
                it = self.acc_table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == prev_acc:
                    self.acc_table.selectRow(r)
                    picked = True
                    break
        if not picked and self.acc_table.rowCount():
            self.acc_table.selectRow(0)
        self.acc_table.blockSignals(False)
        self._fill_slots(prev_slot)

    def _fill_slots(self, prev_slot: Optional[str] = None) -> None:
        dash = self._dash
        desk = dash._live_desk
        filter_id = self._selected_account_id() if self.filter_this_account.isChecked() else None
        slots = desk.slots_for_account(filter_id) if filter_id else list(desk.slots)
        self.slot_table.blockSignals(True)
        self.slot_table.setRowCount(0)
        names = {a.id: a.name for a in desk.accounts}
        for slot in slots:
            row = self.slot_table.rowCount()
            self.slot_table.insertRow(row)
            if slot.id in dash._live_workers:
                status = (
                    "STOPPING"
                    if slot.id in getattr(dash, "_live_stopping_slots", set())
                    else "RUNNING"
                )
            else:
                status = "stopped"
            values = [
                "On" if getattr(slot, "notify_enabled", True) else "Off",
                names.get(slot.account_id, slot.account_id),
                slot.name,
                slot.symbol,
                slot.timeframe,
                dash._slot_strategy_label(slot),
                str(slot.magic),
                str(slot.volume),
                status,
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, slot.id)
                self.slot_table.setItem(row, col, item)
        self.slot_table.blockSignals(False)
        self.slot_table.resizeColumnsToContents()
        if prev_slot:
            for r in range(self.slot_table.rowCount()):
                it = self.slot_table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == prev_slot:
                    self.slot_table.selectRow(r)
                    break

    def _on_account_selected(self) -> None:
        if self.filter_this_account.isChecked():
            self._fill_slots()

    def _add_account(self) -> None:
        self._dash._on_add_live_account()
        self.refresh()

    def _edit_account(self) -> None:
        acc_id = self._selected_account_id()
        if not acc_id:
            return
        self._dash._on_edit_live_account(acc_id)
        self.refresh()

    def _delete_account(self) -> None:
        acc_id = self._selected_account_id()
        if not acc_id:
            return
        self._dash._delete_live_account(acc_id)
        self.refresh()

    def _open_account_tab(self) -> None:
        acc_id = self._selected_account_id()
        if not acc_id:
            return
        self._dash._raise_live_account_dock(acc_id)

    def _connect_account(self) -> None:
        acc_id = self._selected_account_id()
        if not acc_id:
            return
        self._dash._raise_live_account_dock(acc_id)
        self._dash._on_live_connect_account(acc_id)
        self.refresh()

    def _add_slot(self) -> None:
        acc_id = self._selected_account_id()
        self._dash._on_add_live_slot(acc_id)
        self.refresh()

    def _edit_slot(self) -> None:
        sid = self._selected_slot_id()
        if not sid:
            return
        slot = self._dash._live_desk.slot_by_id(sid)
        if slot is None:
            return
        self._dash._focused_live_account_id = slot.account_id
        self._dash._select_live_slot_id(slot.id, slot.account_id)
        self._dash._on_edit_live_slot(slot.account_id)
        self.refresh()

    def _delete_slot(self) -> None:
        sid = self._selected_slot_id()
        if not sid:
            return
        self._dash._delete_live_slot_by_id(sid, confirm=True)
        self.refresh()


class LiveSettingsDialog(QDialog):
    """Orders, safety, and poll/history. MT5 login is on the Live panel account, not here."""

    def __init__(self, dashboard: "BacktestDashboard"):
        super().__init__(dashboard)
        self._dash = dashboard
        self.setWindowTitle("Live trading settings")
        self.setMinimumSize(640, 520)
        self.resize(720, 580)

        root = QVBoxLayout(self)
        intro = QLabel(
            "<b>Strategy</b> comes from Backtest Parameters. "
            "<b>MT5 login</b> is on the Live panel (Active account / Add account) — not here.<br>"
            "This dialog is order type, safety caps, and poll/history. "
            "<b>Dry run</b> is on the Live panel. Click <b>Save</b> when done."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        intro.setObjectName("sectionHint")
        root.addWidget(intro)

        tabs = QTabWidget()
        root.addWidget(tabs, 1)

        d = dashboard

        # —— Strategy (read-only + shortcuts) ——
        strat_tab = QWidget()
        strat_layout = QVBoxLayout(strat_tab)
        if not hasattr(d, "live_settings_strategy_info"):
            d.live_settings_strategy_info = QLabel("Loading…")
            d.live_settings_strategy_info.setWordWrap(True)
            d.live_settings_strategy_info.setTextFormat(Qt.RichText)
            d.live_settings_strategy_info.setObjectName("liveSummaryCard")
        strat_layout.addWidget(d.live_settings_strategy_info)
        strat_btn_row = QHBoxLayout()
        refresh_strat = QPushButton("Refresh strategy summary")
        refresh_strat.setObjectName("secondaryButton")
        refresh_strat.clicked.connect(d._refresh_live_settings_strategy_tab)
        sync_exec = QPushButton("Sync symbol & timeframe from backtest")
        sync_exec.setObjectName("secondaryButton")
        sync_exec.setToolTip("Sets Live symbol from Run Settings and timeframe from the first included backtest TF.")
        sync_exec.clicked.connect(d._sync_live_execution_from_backtest)
        show_params = QPushButton("Show Backtest Parameters")
        show_params.setObjectName("secondaryButton")
        show_params.clicked.connect(d._focus_backtest_params_dock)
        strat_btn_row.addWidget(refresh_strat)
        strat_btn_row.addWidget(sync_exec)
        strat_btn_row.addWidget(show_params)
        strat_btn_row.addStretch()
        strat_layout.addLayout(strat_btn_row)
        strat_note = QLabel(
            "Live uses the <b>current Parameters panel</b> at Start (pattern, shape, entry/exit, "
            "timeframe RR/SL, indicators) — same objects as backtest Run. "
            "Adjust parameters there, optionally save/load a preset, then Start live."
        )
        strat_note.setWordWrap(True)
        strat_note.setObjectName("sectionHint")
        strat_layout.addWidget(strat_note)
        strat_layout.addStretch()
        tabs.addTab(strat_tab, "Strategy (read-only)")

        util_row = QHBoxLayout()
        open_journal = QPushButton("Open logs folder")
        open_journal.setObjectName("secondaryButton")
        open_journal.setToolTip(
            f"Opens {LOGS_DIR} — boot/crash + per-account live logs (safe to delete this folder)"
        )
        open_journal.clicked.connect(d._open_logs_folder)
        util_row.addWidget(open_journal)
        util_row.addStretch()

        # —— Execution (shared; symbol/TF/magic live on each slot) ——
        exec_tab = QWidget()
        exec_form = QFormLayout(exec_tab)
        exec_note = QLabel(
            "Symbol, timeframe, lots, and magic are set on each <b>slot</b> in the Live panel. "
            "These fields are shared by every slot in this window."
        )
        exec_note.setWordWrap(True)
        exec_note.setTextFormat(Qt.RichText)
        exec_note.setObjectName("sectionHint")
        exec_form.addRow(exec_note)
        exec_form.addRow("Max open positions (per slot)", d.live_max_positions)
        exec_form.addRow("Poll interval (sec)", d.live_poll_sec)
        exec_form.addRow("History bars (signal)", d.live_history_bars)
        tabs.addTab(exec_tab, "Execution")

        # —— Orders ——
        order_tab = QWidget()
        order_form = QFormLayout(order_tab)
        order_form.addRow("Order type", d.live_order_mode)
        off_hint = QLabel(
            "Offset applies in points (symbol point size). "
            "Buy limit: entry − offset · Sell limit: entry + offset."
        )
        off_hint.setWordWrap(True)
        off_hint.setObjectName("sectionHint")
        order_form.addRow("Limit offset (points)", d.live_limit_offset)
        order_form.addRow(off_hint)
        order_form.addRow("Max entry vs market (points)", d.live_max_entry_deviation)
        order_form.addRow(d.live_limit_offset_from_market)
        order_form.addRow("Max slippage / deviation (pts)", d.live_deviation)
        order_form.addRow("Order comment", d.live_order_comment)
        order_form.addRow(d.live_fallback_market)
        order_form.addRow(d.live_warn_tf_mismatch)
        order_note = QLabel(
            "<b>Recommended:</b> Market for bar-close strategies (signal → enter on new bar).<br>"
            "<b>Limit</b> pending orders must be on the correct side of bid/ask or MT5 rejects them.<br>"
            "Enable Algo Trading in the MT5 toolbar before live orders."
        )
        order_note.setWordWrap(True)
        order_note.setTextFormat(Qt.RichText)
        order_note.setObjectName("sectionHint")
        order_form.addRow(order_note)
        tabs.addTab(order_tab, "Order type")

        # —— Safety ——
        safety_tab = QWidget()
        safety_form = QFormLayout(safety_tab)
        safety_form.addRow(d.live_demo_only)
        safety_form.addRow("Max trades / day", d.live_max_daily_trades)
        safety_form.addRow("Max daily loss ($)", d.live_max_daily_loss)
        safety_form.addRow("Cooldown (minutes)", d.live_min_minutes_between)
        safety_form.addRow("Max spread (points)", d.live_max_spread)
        spread_hint = QLabel(
            "Spread applies to <b>this Live account</b> only and can be changed while live "
            "(no Stop needed). Other accounts keep their own limit."
        )
        spread_hint.setWordWrap(True)
        spread_hint.setTextFormat(Qt.RichText)
        spread_hint.setObjectName("sectionHint")
        safety_form.addRow(spread_hint)
        safety_form.addRow("Max lot cap", d.live_max_lot_cap)
        cap_h = QLabel("Lot cap 0 = only use lot size above.")
        cap_h.setObjectName("sectionHint")
        safety_form.addRow(cap_h)
        testing_btn = QPushButton("Apply relaxed limits for demo testing")
        testing_btn.setObjectName("secondaryButton")
        testing_btn.setToolTip("Sets spread 150 pts, cooldown 0 min — useful while validating signals.")
        testing_btn.clicked.connect(d._apply_live_demo_testing_limits)
        safety_form.addRow(testing_btn)
        tabs.addTab(safety_tab, "Safety")

        # —— Advanced ——
        adv_tab = QWidget()
        adv_layout = QVBoxLayout(adv_tab)
        if not hasattr(d, "live_adv_thread_pool"):
            d.live_adv_thread_pool = QCheckBox("Thread pool for signal CPU (recommended)")
            d.live_adv_ray = QCheckBox("Use Ray if installed (optional)")
        d.live_adv_thread_pool.setChecked(d._live_thread_pool_checked())
        d.live_adv_ray.setChecked(d._live_ray_checked())
        if getattr(sys, "frozen", False):
            d.live_adv_ray.setEnabled(False)
            d.live_adv_ray.setToolTip(
                "Not available in packaged exe — Ray spawns console workers that freeze/crash the app."
            )
        adv_layout.addWidget(d.live_adv_thread_pool)
        adv_layout.addWidget(d.live_adv_ray)
        adv_layout.addStretch()
        tabs.addTab(adv_tab, "Advanced")

        root.addLayout(util_row)

        d._refresh_live_settings_strategy_tab()

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self._on_cancel)
        root.addWidget(buttons)

    def _release_widgets(self):
        self._dash._stash_live_settings_widgets()

    def _on_cancel(self):
        self._release_widgets()
        self.reject()

    def _on_save(self):
        dash = self._dash
        if hasattr(dash, "_live_action_thread_pool"):
            dash._live_action_thread_pool.setChecked(dash.live_adv_thread_pool.isChecked())
        if hasattr(dash, "_live_action_ray"):
            dash._live_action_ray.setChecked(dash.live_adv_ray.isChecked())
        dash._save_live_settings()
        # Persist Safety (incl. spread) onto the focused account and hot-reload
        # running slots for that account only — other accounts keep trading.
        dash._apply_live_safety_to_focused_account()
        dash._refresh_live_config_summary()
        dash._refresh_live_strategy_summary()
        dash._live_log("Live settings saved.")
        self._release_widgets()
        self.accept()

    def closeEvent(self, event):
        self._release_widgets()
        super().closeEvent(event)


class LiveLogBridge(QObject):
    """Thread-safe bridge: live worker calls log(); UI appends on the main thread."""

    # account_id, line — empty account_id falls back to primary Live tab
    line_ready = Signal(str, str)


class LiveTradingThread(QThread):
    """Runs the MT5 poll loop off the UI thread so the dashboard stays responsive."""

    finished_cleanly = Signal()
    crashed = Signal(str)
    slot_finished = Signal(str)
    slot_crashed = Signal(str, str)

    def __init__(self, engine: live_trading.LiveTradingEngine, slot_id: str = "default"):
        super().__init__()
        self.engine = engine
        self.slot_id = slot_id or "default"

    def run(self):
        try:
            self.engine.run()
        except Exception as e:
            self.slot_crashed.emit(self.slot_id, f"{e}\n{traceback.format_exc()}")
            self.crashed.emit(f"{e}\n{traceback.format_exc()}")
        finally:
            self.slot_finished.emit(self.slot_id)
            self.finished_cleanly.emit()

    def request_stop(self):
        self.engine.request_stop()


# ============================================================================
# MAIN WINDOW
# ============================================================================
class BacktestDashboard(QMainWindow):
    def __init__(self):
        super().__init__()
        try:
            from version import __version__ as _app_ver
            self.setWindowTitle(f"Hammer · XAUUSD Backtest & Live  v{_app_ver}")
        except Exception:
            self.setWindowTitle("Hammer · XAUUSD Backtest & Live")

        # QSettings persists window geometry + dock layout across runs
        # (client request: "make sure it saves the state where it is
        # saved"). Uses the platform-native store (plist on macOS, ini
        # elsewhere) -- no file for us to manage.
        self._settings = QSettings("HammerDashboard", "BacktestDashboard")

        # A previous crash report showed Qt trying to restore a window
        # position from an old multi-monitor session that was now
        # off-screen ("Window position ... outside any known screen").
        # Always start from a safe, clamped, on-screen geometry first;
        # a saved geometry (if any) is only applied afterward, and only
        # if it's still valid for the current screen setup.
        self.setMinimumSize(1200, 800)
        self._apply_safe_startup_geometry()

        self.field_widgets: Dict[str, QWidget] = {}
        self.field_labels: Dict[str, QLabel] = {}
        self.timeframe_widgets: Dict[str, Dict[str, QLineEdit]] = {}
        self.timeframe_enabled_widgets: Dict[str, QCheckBox] = {}
        self.custom_timeframe_widgets: Dict[str, Dict[str, QLineEdit]] = {}
        self.custom_timeframe_enabled_widgets: Dict[str, QCheckBox] = {}
        self._tf_list_mode = "standard"
        self.session_enabled_widgets: Dict[str, QCheckBox] = {}
        self.added_indicator_ids: set = set()
        self.indicator_group_boxes: Dict[str, QGroupBox] = {}
        self.indicator_combine_row: Optional[QWidget] = None
        self.last_output_dir: Optional[str] = None
        self.last_plots_dir: Optional[str] = None
        self.last_trade_ledger_path: Optional[str] = None
        self.last_tables: Optional[dict] = None
        self.last_backtest_config = None
        self._trade_ledger_full_df = None
        self._trade_ledger_display_df = None
        self._worker_thread: Optional[threading.Thread] = None
        self.mt5_broker = MT5Broker()
        self._live_log_bridge = LiveLogBridge()
        self._live_log_bridge.line_ready.connect(self._append_live_log_line)
        try:
            os.makedirs(LOGS_DIR, exist_ok=True)
            os.makedirs(LIVE_JOURNAL_DIR, exist_ok=True)
        except OSError:
            pass
        self._live_engine: Optional[live_trading.LiveTradingEngine] = None
        self._live_thread: Optional[LiveTradingThread] = None
        self._live_workers: Dict[str, Dict[str, Any]] = {}
        # Phase 2: one OS process per MT5 login (MetaTrader5 is process-global)
        self._account_handles: Dict[str, AccountWorkerHandle] = {}
        self._live_stopping_slots: set = set()
        self._active_fetch_dialog = None
        self._account_session_equity: Optional[float] = None
        self._account_session_equity_by_id: Dict[str, float] = {}
        self._live_desk = live_accounts.load_desk(LIVE_DESK_PATH)
        self._api_account_store = load_api_accounts(API_ACCOUNTS_PATH)
        self._api_binding_store = load_api_bindings(API_BINDINGS_PATH)
        self._api_engine = HeadlessEngineClient()
        self._api_engine_process = EngineProcess(
            self._api_engine,
            app_dir=APP_DIR,
            log=lambda m: self._live_log(m, account_id=""),
        )
        # Isolated strategy workers per API account (keys "api:<id>") — parallel to Live
        self._api_handles: Dict[str, AccountWorkerHandle] = {}
        # Migrate desk from older path under output/live/ if present and new path empty
        if not os.path.isfile(LIVE_DESK_PATH):
            legacy_desk = os.path.join(DEFAULT_OUTPUT_DIR, "live", "live_desk.json")
            if os.path.isfile(legacy_desk):
                try:
                    self._live_desk = live_accounts.load_desk(legacy_desk)
                    os.makedirs(os.path.dirname(LIVE_DESK_PATH), exist_ok=True)
                    live_accounts.save_desk(LIVE_DESK_PATH, self._live_desk)
                except OSError:
                    pass
        self._notification_manager = NotificationManager(
            log=lambda m: self._live_log(m) if hasattr(self, "_live_log") else None,
        )
        self._load_notification_manager()
        self._live_desk.ensure_defaults()
        try:
            from hammer_boot import boot_log
            boot_log("dashboard: BacktestDashboard __init__")
        except Exception:
            pass
        self._live_account_docks: Dict[str, QDockWidget] = {}
        self._live_account_tables: Dict[str, QTableWidget] = {}
        self._live_account_status: Dict[str, QLabel] = {}
        self._live_account_status_chips: Dict[str, Dict[str, QLabel]] = {}
        self._live_account_summaries: Dict[str, QWidget] = {}
        self._live_account_logs: List[QPlainTextEdit] = []  # legacy list; prefer _live_account_log_views
        self._live_account_log_views: Dict[str, QPlainTextEdit] = {}
        self._live_account_dry: Dict[str, QCheckBox] = {}
        self._live_strategy_mirrors: List[QLabel] = []
        self._live_stop_buttons: Dict[str, QPushButton] = {}
        self._primary_live_account_id = (
            self._live_desk.accounts[0].id if self._live_desk.accounts else ""
        )
        self._focused_live_account_id = self._primary_live_account_id
        self._telegram_test_worker: Optional[TelegramTestWorker] = None
        self._active_live_journal_dir: Optional[str] = None
        self._live_health_timer = QTimer(self)
        self._live_health_timer.setInterval(8000)
        self._live_health_timer.timeout.connect(self._check_live_worker_health)
        self._flatten_fired_on: Dict[str, str] = {}
        self._schedule_fired_on: Dict[str, str] = {}
        self._flatten_timer = QTimer(self)
        self._flatten_timer.setInterval(4000)
        # Look up the handler when the tick fires (not at bind time) so a stale
        # reload / partial class never crashes __init__ with AttributeError.
        self._flatten_timer.timeout.connect(lambda: self._on_flatten_timer_tick())
        # Started after UI is up (see __init__ singleShot) so cold open stays lighter.
        self._account_worker_poll = QTimer(self)
        self._account_worker_poll.setInterval(400)
        self._account_worker_poll.timeout.connect(self._poll_account_worker_events)
        self._account_worker_poll.start()

        self._live_settings_host = QWidget(self)
        self._live_settings_host.setVisible(False)
        self._live_notifications_host = QWidget(self)
        self._live_notifications_host.setVisible(False)

        try:
            self.run_db: Optional[RunDatabase] = RunDatabase(RUN_DATABASE_PATH)
        except Exception as e:
            self.run_db = None
            print(f"Run history database unavailable: {e}")

        self._build_ui()
        self._build_shortcuts()
        self._dock_layout_busy = False
        self._preview_redraw_pending = False
        self._preview_redraw_timer = QTimer(self)
        self._preview_redraw_timer.setSingleShot(True)
        self._preview_redraw_timer.timeout.connect(self._redraw_candle_preview_now)
        self._last_preview_chart_args = None
        QTimer.singleShot(0, self._restore_saved_layout)
        # Defer SQLite history fill — not needed for first paint
        QTimer.singleShot(0, self._refresh_run_history_table)
        QTimer.singleShot(0, self._restore_live_settings)
        # After layout + preset list + post-show dock raise (100 ms) have run
        self._session_restored = False
        self._session_last_saved = ""
        self._session_autosave = QTimer(self)
        self._session_autosave.setInterval(30_000)
        self._session_autosave.timeout.connect(lambda: self._save_session_state())
        QTimer.singleShot(400, self._restore_session_state)
        # Flatten clock only needed once Live is in play; delay first ticks
        QTimer.singleShot(2500, self._flatten_timer.start)

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "_layout_sanitize_done", False):
            self._layout_sanitize_done = True
            QTimer.singleShot(100, self._post_show_layout_setup)

    def _post_show_layout_setup(self):
        """After the main window is visible — safe to resize docks and draw previews (macOS)."""
        try:
            self._apply_default_dock_sizes()
            if hasattr(self, "live_dock"):
                self.live_dock.raise_()
            self._sync_preview_toolbar_for_pattern()
            self._redraw_candle_preview()
        except Exception:
            pass

    def _frame_off_screen(self, frame, available) -> bool:
        if frame.isNull():
            return True
        margin = 80
        if frame.right() < available.left() + margin:
            return True
        if frame.bottom() < available.top() + margin:
            return True
        if frame.left() > available.right() - margin:
            return True
        if frame.top() > available.bottom() - margin:
            return True
        return False

    def _sanitize_window_and_docks(self):
        """Re-dock panels that floated off (Windows). macOS docks are not floatable."""
        if sys.platform == "darwin":
            return
        try:
            self._clamp_window_to_screen()
            any_floating = False
            for dock in self.findChildren(QDockWidget):
                if dock.isFloating():
                    any_floating = True
                    dock.setFloating(False)
            if any_floating:
                self._place_docks_default_layout()
                self._apply_default_dock_sizes()
        except Exception:
            pass

    def _dock_all_panels_before_save(self):
        """Persist layout with every panel docked — floating off-screen coords crash on restore."""
        for dock in self.findChildren(QDockWidget):
            try:
                if dock.isFloating():
                    dock.setFloating(False)
            except RuntimeError:
                pass

    def _apply_safe_startup_geometry(self):
        target_w, target_h = 1600, 980
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(target_w, available.width())
            height = min(target_h, available.height())
            x = available.x() + max(0, (available.width() - width) // 2)
            y = available.y() + max(0, (available.height() - height) // 2)
            self.setGeometry(x, y, width, height)
        else:
            self.resize(target_w, target_h)

    def _clamp_window_to_screen(self):
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        geo = self.geometry()
        w = min(geo.width(), available.width())
        h = min(geo.height(), available.height())
        x = max(available.x(), min(geo.x(), available.x() + available.width() - w))
        y = max(available.y(), min(geo.y(), available.y() + available.height() - h))
        if geo.x() < available.x() - 50 or geo.y() < available.y() - 50:
            x = available.x() + max(0, (available.width() - w) // 2)
            y = available.y() + max(0, (available.height() - h) // 2)
        self.setGeometry(x, y, w, h)

    def _clamp_floating_docks_to_screen(self):
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        for dock in self.findChildren(QDockWidget):
            if not dock.isFloating():
                continue
            g = dock.geometry()
            w = min(max(g.width(), 320), available.width())
            h = min(max(g.height(), 220), available.height())
            x = max(available.x(), min(g.x(), available.x() + available.width() - w))
            y = max(available.y(), min(g.y(), available.y() + available.height() - h))
            if g.x() < available.x() - 100 or g.y() < available.y() - 100:
                x = available.x() + 40
                y = available.y() + 40
            dock.setGeometry(x, y, w, h)

    def _restore_saved_layout(self):
        """Reapply saved geometry/docks only when compatible — bad dockState can crash Qt."""
        try:
            if sys.platform == "darwin":
                self._settings.remove("window/dockState")
                geometry = self._settings.value("window/geometry")
                if geometry is not None:
                    self.restoreGeometry(geometry)
                self._clamp_window_to_screen()
                return

            saved_ver = self._settings.value("window/dockLayoutVersion", 0, type=int)
            if saved_ver != DOCK_LAYOUT_VERSION:
                self._settings.remove("window/dockState")

            geometry = self._settings.value("window/geometry")
            if geometry is not None:
                self.restoreGeometry(geometry)
            self._clamp_window_to_screen()

            dock_state = self._settings.value("window/dockState")
            restored = False
            if dock_state is not None and saved_ver == DOCK_LAYOUT_VERSION:
                restored = bool(self.restoreState(dock_state))
            if not restored and getattr(self, "_default_dock_state", None) is not None:
                self.restoreState(self._default_dock_state)

            QTimer.singleShot(0, self._sanitize_window_and_docks)
            QTimer.singleShot(100, self._ensure_pattern_preview_linked)
        except Exception:
            if getattr(self, "_default_dock_state", None) is not None:
                try:
                    self.restoreState(self._default_dock_state)
                except Exception:
                    pass
            QTimer.singleShot(0, self._sanitize_window_and_docks)

    # ------------------------------------------------------------------
    # LAST SESSION -- reopen where the user left off
    # ------------------------------------------------------------------
    def _front_dock_titles(self) -> List[str]:
        titles = []
        for bar in self.findChildren(QTabBar):
            if bar.parent() is self and bar.count() and bar.currentIndex() >= 0:
                titles.append(bar.tabText(bar.currentIndex()))
        return titles

    def _collect_session_state(self) -> Dict[str, Any]:
        preset_combo = getattr(self, "preset_combo", None)
        results_tabs = getattr(self, "results_tabs", None)
        param_tabs = getattr(self, "parameter_tabs", None)
        return {
            "version": session_state.SESSION_VERSION,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "parameters": self._collect_preset_snapshot(),
            "preset_file": str(preset_combo.currentData() or "") if preset_combo is not None else "",
            "ui": {
                "param_tab": param_tabs.tabText(param_tabs.currentIndex()) if param_tabs is not None else "",
                "results_tab": results_tabs.tabText(results_tabs.currentIndex()) if results_tabs is not None else "",
                "front_docks": self._front_dock_titles(),
            },
            "last_run": {
                "output_dir": self.last_output_dir or "",
                "plots_dir": self.last_plots_dir or "",
            },
        }

    def _save_session_state(self, *, force: bool = False) -> None:
        # Never overwrite the saved session with startup defaults before it was restored.
        if not getattr(self, "_session_restored", False):
            return
        try:
            state = self._collect_session_state()
            key = session_state.comparable(state)
            if not force and key == self._session_last_saved:
                return
            session_state.save_session(session_state.session_path(DEFAULT_OUTPUT_DIR), state)
            self._session_last_saved = key
        except Exception as e:
            print(f"[session] save failed: {e}")

    def _restore_session_state(self) -> None:
        try:
            data = session_state.load_session(session_state.session_path(DEFAULT_OUTPUT_DIR))
            if data:
                self._apply_session_state(data)
        except Exception as e:
            print(f"[session] restore failed: {e}")
        finally:
            self._session_restored = True
            try:
                self._session_last_saved = session_state.comparable(self._collect_session_state())
            except Exception:
                self._session_last_saved = ""
            self._session_autosave.start()

    def _apply_session_state(self, data: Dict[str, Any]) -> None:
        preset_file = str(data.get("preset_file") or "")
        combo = getattr(self, "preset_combo", None)
        if preset_file and combo is not None:
            idx = combo.findData(preset_file)
            if idx >= 0:
                combo.blockSignals(True)
                combo.setCurrentIndex(idx)
                combo.blockSignals(False)
                self._active_preset_file = preset_file

        params = data.get("parameters")
        if isinstance(params, dict) and params:
            try:
                self._apply_preset_snapshot(params)
            except Exception as e:
                print(f"[session] parameters not restored: {e}")
            self._on_data_account_combo_changed()

        ui = data.get("ui") or {}
        param_tabs = getattr(self, "parameter_tabs", None)
        if param_tabs is not None and ui.get("param_tab"):
            for i in range(param_tabs.count()):
                if param_tabs.tabText(i) == ui["param_tab"] and param_tabs.isTabVisible(i):
                    param_tabs.setCurrentIndex(i)
                    break

        last_run = data.get("last_run") or {}
        output_dir = str(last_run.get("output_dir") or "")
        tables = session_state.load_run_tables(output_dir)
        if tables is not None:
            plots_dir = str(last_run.get("plots_dir") or "")
            self.last_output_dir = output_dir
            self.last_plots_dir = plots_dir or None
            self.last_tables = tables
            self.last_trade_ledger_path = os.path.join(output_dir, "trade_ledger.csv")
            self.last_backtest_config = session_state.load_run_config(
                session_state.run_config_path(DEFAULT_OUTPUT_DIR)
            )
            self._show_run_manifest(output_dir)
            self._show_run_parameters(results_views.load_run_parameters(output_dir),
                                      results_views.load_run_summary(output_dir))
            self._display_metrics(tables)
            self._display_charts(plots_dir)

        results_tabs = getattr(self, "results_tabs", None)
        if results_tabs is not None and ui.get("results_tab"):
            for i in range(results_tabs.count()):
                if results_tabs.tabText(i) == ui["results_tab"]:
                    results_tabs.setCurrentIndex(i)
                    break

        docks = {d.windowTitle(): d for d in self.findChildren(QDockWidget)}
        for title in ui.get("front_docks") or []:
            dock = docks.get(title)
            if dock is not None and _qt_widget_valid(dock):
                self._bring_dock_to_front(dock)

        saved_at = str(data.get("saved_at") or "").replace("T", " ")
        run_note = " and last backtest results" if tables is not None else ""
        self._set_app_status(f"Restored your last session{run_note} (saved {saved_at}).")

    def _confirm_exit(self) -> bool:
        """Ask before the whole app closes (clients have closed it by accident)."""
        text = "Are you sure you want to exit Hammer?"
        notes = []
        if self._live_worker_running():
            notes.append("Live trading is running — exiting stops it on every account.")
        worker_thread = getattr(self, "_worker_thread", None)
        if worker_thread is not None and worker_thread.is_alive():
            notes.append("A backtest is still running — its results will be lost.")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning if notes else QMessageBox.Question)
        box.setWindowTitle("Exit Hammer")
        box.setText(text)
        if notes:
            box.setInformativeText("\n".join(notes))
        exit_btn = box.addButton("Exit", QMessageBox.DestructiveRole)
        stay_btn = box.addButton("Stay", QMessageBox.RejectRole)
        box.setDefaultButton(stay_btn)
        box.setEscapeButton(stay_btn)
        box.exec()
        return box.clickedButton() is exit_btn

    def closeEvent(self, event):
        if not getattr(self, "_skip_exit_confirm", False) and not self._confirm_exit():
            event.ignore()
            return
        self._save_session_state(force=True)
        self._stop_live_trading()
        try:
            stop_api_trading(getattr(self, "_api_handles", {}))
        except Exception:
            pass
        try:
            engine_proc = getattr(self, "_api_engine_process", None)
            if engine_proc is not None:
                engine_proc.stop()
        except Exception:
            pass
        for handle in list(self._account_handles.values()):
            try:
                handle.shutdown(timeout=3.0)
            except Exception:
                pass
        self._account_handles.clear()
        if hasattr(self, "_api_handles"):
            self._api_handles.clear()
        self.mt5_broker.disconnect()
        try:
            self._dock_all_panels_before_save()
            self._clamp_window_to_screen()
            self._settings.setValue("window/geometry", self.saveGeometry())
            if sys.platform == "darwin":
                if getattr(self, "_default_dock_state", None) is not None:
                    self._settings.setValue("window/dockState", self._default_dock_state)
            else:
                self._settings.setValue("window/dockState", self.saveState())
            self._settings.setValue("window/dockLayoutVersion", DOCK_LAYOUT_VERSION)
        except Exception:
            pass
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # TOP-LEVEL LAYOUT
    # ------------------------------------------------------------------
    # Parameters / Preview / Results are QDockWidgets: drag a title bar
    # to float a panel into its own window, dock it to any edge, or tab
    # it together with another panel -- every boundary resizes freely.
    # Default sizes below are picked to match what each panel actually
    # needs (not an arbitrary % of the window), so nothing opens either
    # mostly-empty or needing immediate scrolling.
    # ------------------------------------------------------------------
    def _build_ui(self):
        if sys.platform == "darwin":
            # Tab/stack inside the main window OK; floating separate windows crashes on macOS 15.
            self.setDockOptions(
                QMainWindow.AllowNestedDocks | QMainWindow.AllowTabbedDocks
            )
        else:
            dock_opts = (
                QMainWindow.AnimatedDocks
                | QMainWindow.AllowNestedDocks
                | QMainWindow.AllowTabbedDocks
                | QMainWindow.GroupedDragging
            )
            self.setDockOptions(dock_opts)

        self.params_dock = self._make_dock("Backtest Parameters", self._build_parameter_panel())
        self.preview_dock = self._make_dock("Pattern & Preview", self._build_preview_panel())
        self.results_dock = self._make_dock("Results", self._build_results_panel())
        self.live_dock = self._make_dock("Live Trading", self._build_live_panel())
        self.api_dock = self._make_dock("API Accounts", self._build_api_accounts_panel())
        self._bind_primary_live_dock()

        # Client layout (reference): Pattern & Preview left | Live Trading right;
        # Results + Backtest Parameters + API Accounts as tabs on the right stack.
        self.setCorner(Qt.BottomLeftCorner, Qt.LeftDockWidgetArea)
        self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)

        self.addDockWidget(Qt.LeftDockWidgetArea, self.preview_dock)
        self.addDockWidget(Qt.RightDockWidgetArea, self.live_dock)
        self.splitDockWidget(self.preview_dock, self.live_dock, Qt.Horizontal)
        self.tabifyDockWidget(self.live_dock, self.results_dock)
        self.tabifyDockWidget(self.live_dock, self.params_dock)
        self.tabifyDockWidget(self.live_dock, self.api_dock)
        self.live_dock.raise_()

        self._apply_default_dock_sizes()

        self._build_menu_bar()
        self._ensure_live_account_docks()
        # Snapshot the layout we just built so "Reset Layout" can restore
        # it after panels get dragged around / floated out.
        self._default_dock_state = self.saveState()
        self._setup_status_bar()

    def _on_preview_dock_visibility_changed(self, visible: bool):
        if visible:
            self._sync_preview_toolbar_for_pattern()
            self._redraw_candle_preview()

    def _ensure_pattern_preview_linked(self):
        """Keep Pattern & Preview visible beside Results (Windows float recovery)."""
        if not hasattr(self, "preview_dock"):
            return
        if sys.platform == "darwin":
            if not self.preview_dock.isVisible():
                self.preview_dock.show()
            self._apply_default_dock_sizes()
            self._sync_preview_toolbar_for_pattern()
            QTimer.singleShot(0, self._redraw_candle_preview)
            return
        floating = any(
            d.isFloating()
            for d in self._all_main_docks()
            if d is not None
        )
        if floating:
            self._place_docks_default_layout()
        else:
            for dock in self._all_main_docks():
                if dock is not None and not dock.isVisible():
                    dock.show()
            self._apply_default_dock_sizes()
        self._sync_preview_toolbar_for_pattern()
        QTimer.singleShot(0, self._redraw_candle_preview)

    def _on_dock_top_level_changed(self, floating: bool):
        """Detached dock window (Windows only — macOS has no floatable docks)."""
        if sys.platform == "darwin":
            return
        if not floating:
            return
        QTimer.singleShot(0, self._place_docks_default_layout)
        QTimer.singleShot(30, self._apply_default_dock_sizes)
        QTimer.singleShot(50, self._redraw_candle_preview)

    def _setup_status_bar(self):
        bar = self.statusBar()
        bar.setObjectName("appStatusBar")
        self._status_bar = bar
        bar.showMessage("Ready — configure parameters and press Run Backtest (F5).")
        hint = QLabel("F2 layout · F1 help · F3–F4/F8–F9 panels")
        hint.setObjectName("sectionHint")
        bar.addPermanentWidget(hint)

    def _set_app_status(self, message: str, tooltip: str = ""):
        if hasattr(self, "status_label"):
            self.status_label.setText(message)
            self.status_label.setToolTip(tooltip or "")
        if hasattr(self, "_status_bar"):
            self._status_bar.showMessage(message, 0)

    def _apply_default_dock_sizes(self):
        try:
            # Preview column ~400px; right stack (Live / Results / Params tabs) gets the rest.
            self.resizeDocks([self.preview_dock, self.live_dock], [400, 960], Qt.Horizontal)
        except Exception:
            pass

    def _place_docks_default_layout(self):
        """Re-attach panels: Preview left | Live right; Results & Params tabbed with Live."""
        if getattr(self, "_dock_layout_busy", False):
            return
        if sys.platform == "darwin" and not self.isVisible():
            QTimer.singleShot(50, self._place_docks_default_layout)
            return
        self._dock_layout_busy = True
        docks = self._all_main_docks()
        try:
            for dock in docks:
                if dock is None:
                    continue
                dock.blockSignals(True)
            for dock in docks:
                if dock is None:
                    continue
                try:
                    self.removeDockWidget(dock)
                except Exception:
                    pass
                # Never setFloating on macOS — DockWidgetFloatable is off and it bus-errors.
                if sys.platform != "darwin" and dock.isFloating():
                    dock.setFloating(False)
                dock.show()

            self.setCorner(Qt.BottomLeftCorner, Qt.LeftDockWidgetArea)
            self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)
            self.addDockWidget(Qt.LeftDockWidgetArea, self.preview_dock)
            self.addDockWidget(Qt.RightDockWidgetArea, self.live_dock)
            self.splitDockWidget(self.preview_dock, self.live_dock, Qt.Horizontal)
            for extra in self._extra_live_docks():
                self.tabifyDockWidget(self.live_dock, extra)
            self.tabifyDockWidget(self.live_dock, self.results_dock)
            self.tabifyDockWidget(self.live_dock, self.params_dock)
            if hasattr(self, "api_dock") and self.api_dock is not None:
                self.tabifyDockWidget(self.live_dock, self.api_dock)
            self.live_dock.raise_()
            self._apply_default_dock_sizes()
        finally:
            for dock in docks:
                if dock is not None:
                    dock.blockSignals(False)
            self._dock_layout_busy = False

    def _make_dock(self, title: str, content: QWidget) -> QDockWidget:
        dock = QDockWidget(title, self)
        dock.setObjectName(title.replace(" ", "").replace("&", "And"))
        if sys.platform == "darwin":
            # Movable tabs inside the main window only — no float (separate windows break layout/preview).
            features = QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetClosable
        else:
            features = (
                QDockWidget.DockWidgetMovable
                | QDockWidget.DockWidgetClosable
                | QDockWidget.DockWidgetFloatable
            )
        dock.setFeatures(features)
        dock.setAllowedAreas(
            Qt.LeftDockWidgetArea
            | Qt.RightDockWidgetArea
            | Qt.TopDockWidgetArea
            | Qt.BottomDockWidgetArea
        )
        dock.setMinimumSize(320, 280)
        dock.setWidget(content)
        if sys.platform != "darwin":
            dock.topLevelChanged.connect(self._on_dock_float_changed)
        return dock

    def _on_dock_float_changed(self, floating: bool):
        if not floating:
            return
        dock = self.sender()
        if not isinstance(dock, QDockWidget):
            return
        # Resizing here directly, synchronously inside this signal,
        # races the platform's own window-reparenting transition (this
        # is the same class of bug as an earlier paint-corruption issue
        # in this app -- a resize firing mid-transition instead of
        # after it). Deferring to the next event-loop tick lets the
        # transition finish first. The RuntimeError guard covers the
        # dock having been closed or redocked again before the timer fires.
        QTimer.singleShot(0, lambda d=dock: self._resize_floated_dock(d))

    def _resize_floated_dock(self, dock: QDockWidget):
        try:
            if dock.isFloating():
                dock.resize(620, 680)
                screen = self.screen() or QApplication.primaryScreen()
                if screen is not None:
                    available = screen.availableGeometry()
                    g = dock.geometry()
                    if self._frame_off_screen(g, available):
                        dock.move(available.x() + 40, available.y() + 40)
        except RuntimeError:
            pass

    def _all_main_docks(self) -> list:
        docks = [self.params_dock, self.preview_dock, self.results_dock, self.live_dock]
        if hasattr(self, "api_dock") and self.api_dock is not None:
            docks.append(self.api_dock)
        docks.extend(self._extra_live_docks())
        return [d for d in docks if d is not None]

    def _extra_live_docks(self) -> list:
        extras = []
        for acc_id, dock in self._live_account_docks.items():
            if dock is None or dock is self.live_dock:
                continue
            extras.append(dock)
        return extras

    def _live_dock_title(self, acc: live_accounts.LiveAccount) -> str:
        return f"Live · {acc.name}"

    def _bind_primary_live_dock(self) -> None:
        desk = self._live_desk
        desk.ensure_defaults()
        acc = desk.accounts[0]
        self._primary_live_account_id = acc.id
        self._focused_live_account_id = acc.id
        self._register_live_account_ui(
            acc.id,
            dock=self.live_dock,
            table=self.live_desk_table,
            status=self.live_status_label,
            summary=self.live_config_summary,
            log_view=getattr(self, "live_log_view", None),
        )
        self._live_stop_buttons[acc.id] = self.live_stop_btn
        self.live_dock.setWindowTitle(self._live_dock_title(acc))
        if hasattr(self, "live_primary_account_label"):
            self.live_primary_account_label.setText(acc.name)
        self.live_dock.visibilityChanged.connect(
            lambda vis, i=acc.id: self._on_live_account_dock_shown(i, vis)
        )

    def _register_live_account_ui(
        self,
        acc_id: str,
        *,
        dock: QDockWidget,
        table: QTableWidget,
        status: QLabel,
        summary: QWidget,
        log_view: Optional[QPlainTextEdit] = None,
    ) -> None:
        self._live_account_docks[acc_id] = dock
        self._live_account_tables[acc_id] = table
        self._live_account_status[acc_id] = status
        self._live_account_summaries[acc_id] = summary
        if log_view is not None:
            self._register_live_account_log_view(acc_id, log_view)

    def _register_live_account_log_view(
        self, account_id: str, log_view: QPlainTextEdit
    ) -> None:
        """Bind this Live tab's activity console to one account only."""
        if not account_id or log_view is None:
            return
        views = getattr(self, "_live_account_log_views", None)
        if views is None:
            self._live_account_log_views = {}
            views = self._live_account_log_views
        views[str(account_id)] = log_view
        logs = getattr(self, "_live_account_logs", None)
        if isinstance(logs, list) and log_view not in logs:
            logs.append(log_view)

    def _add_live_dock_to_view_menu(self, dock: QDockWidget) -> None:
        menu = getattr(self, "_view_menu", None)
        if menu is None:
            return
        action = dock.toggleViewAction()
        reset = getattr(self, "_reset_action", None)
        if reset is not None:
            menu.insertAction(reset, action)
        else:
            menu.addAction(action)
        self._dock_toggle_actions.append(action)

    def _on_live_account_dock_shown(self, acc_id: str, visible: bool) -> None:
        if not visible:
            return
        self._focused_live_account_id = acc_id
        if not self.mt5_broker.is_connected:
            self._live_desk.active_account_id = acc_id

    def _ensure_live_account_docks(self) -> None:
        desk = self._live_desk
        desk.ensure_defaults()
        if not getattr(self, "live_dock", None):
            return
        for acc in desk.accounts:
            if acc.id in self._live_account_docks:
                dock = self._live_account_docks[acc.id]
                dock.setWindowTitle(self._live_dock_title(acc))
                continue
            self._create_extra_live_dock(acc, raise_dock=False)

    def _create_extra_live_dock(
        self, acc: live_accounts.LiveAccount, *, raise_dock: bool = True
    ) -> QDockWidget:
        panel = self._build_extra_live_panel(acc.id)
        dock = self._make_dock(self._live_dock_title(acc), panel)
        dock.setObjectName(f"LiveAccountDock_{acc.id}")
        self._live_account_docks[acc.id] = dock
        self.tabifyDockWidget(self.live_dock, dock)
        dock.show()
        self._add_live_dock_to_view_menu(dock)
        dock.visibilityChanged.connect(
            lambda vis, i=acc.id: self._on_live_account_dock_shown(i, vis)
        )
        if raise_dock:
            dock.raise_()
        return dock

    def _build_menu_bar(self):
        menu_bar = self.menuBar()
        view_menu = menu_bar.addMenu("View")
        self._view_menu = view_menu

        self._dock_toggle_actions = []
        for dock in (
            self.params_dock,
            self.preview_dock,
            self.results_dock,
            self.live_dock,
            getattr(self, "api_dock", None),
        ):
            if dock is None:
                continue
            action = dock.toggleViewAction()
            view_menu.addAction(action)
            self._dock_toggle_actions.append(action)

        view_menu.addSeparator()
        self._reset_action = QAction("Reset Layout", self)
        self._reset_action.setToolTip(
            "Snaps panels back to the default arrangement. On Mac, drag one panel title "
            "onto another to tab them together; drag to screen edges to dock side-by-side."
        )
        self._reset_action.triggered.connect(self._reset_dock_layout)
        view_menu.addAction(self._reset_action)

    def _build_live_menu(self):
        """Advanced live toggles — kept off the main Live tab for client simplicity."""
        menu_bar = self.menuBar()
        live_menu = menu_bar.addMenu("Live")
        mgr = QAction("Manager…", self)
        mgr.setToolTip("Toggle Live manager (Ctrl+M). Does not block Live or Backtest.")
        mgr.setShortcut(QKeySequence("Ctrl+M"))
        mgr.setShortcutContext(Qt.ApplicationShortcut)
        mgr.triggered.connect(self._toggle_live_manager)
        live_menu.addAction(mgr)
        presets_act = QAction("Presets…", self)
        presets_act.setToolTip("Browse saved preset.json files and see what each strategy contains.")
        presets_act.triggered.connect(self._open_preset_manager)
        live_menu.addAction(presets_act)
        open_logs = QAction("Open logs folder…", self)
        open_logs.setToolTip(
            "Boot, crash, and per-account live logs under logs/. Delete that folder to clear clutter."
        )
        open_logs.triggered.connect(self._open_logs_folder)
        live_menu.addAction(open_logs)
        live_menu.addSeparator()
        add_acc = QAction("Add live account…", self)
        add_acc.setToolTip("MT5 login/server/terminal for another account. Then set it Active and Connect.")
        add_acc.triggered.connect(self._on_add_live_account)
        live_menu.addAction(add_acc)
        edit_acc = QAction("Edit active account…", self)
        edit_acc.setToolTip("Change MT5 login, password, server, and terminal path for the Active account.")
        edit_acc.triggered.connect(self._on_edit_active_live_account)
        live_menu.addAction(edit_acc)
        add_slot = QAction("Add slot…", self)
        add_slot.setToolTip("Another timeframe/strategy on the Active account (unique magic).")
        add_slot.triggered.connect(self._on_add_live_slot)
        live_menu.addAction(add_slot)
        edit_slot = QAction("Edit selected slot…", self)
        edit_slot.setToolTip("Symbol, timeframe, lots, and magic for the selected row.")
        edit_slot.triggered.connect(self._on_edit_live_slot)
        live_menu.addAction(edit_slot)
        live_menu.addSeparator()
        open_settings = QAction("Settings…", self)
        open_settings.setToolTip("Order type, safety caps, poll interval — not MT5 login.")
        open_settings.triggered.connect(self._open_live_settings)
        live_menu.addAction(open_settings)
        live_menu.addSeparator()
        perf_menu = live_menu.addMenu("Performance")

        self._live_action_dry_run = QAction("Dry run (log signals only — no orders)", self)
        self._live_action_dry_run.setCheckable(True)
        self._live_action_dry_run.setChecked(True)
        self._live_action_dry_run.setToolTip(
            "Leave on while testing. Turn off only when you intend to send real orders to MT5."
        )
        self._live_action_dry_run.triggered.connect(self._on_live_performance_menu_changed)
        perf_menu.addAction(self._live_action_dry_run)

        self._live_action_thread_pool = QAction("Thread pool for signal CPU", self)
        self._live_action_thread_pool.setCheckable(True)
        self._live_action_thread_pool.setChecked(True)
        self._live_action_thread_pool.setToolTip("Keeps heavy signal math off the live poll thread.")
        self._live_action_thread_pool.triggered.connect(self._on_live_performance_menu_changed)
        perf_menu.addAction(self._live_action_thread_pool)

        self._live_action_ray = QAction("Use Ray if installed", self)
        self._live_action_ray.setCheckable(True)
        self._live_action_ray.setChecked(False)
        ray_tip = (
            "Not available in packaged exe (crashes). "
            "Optional when running from source: pip install ray."
        ) if getattr(sys, "frozen", False) else (
            "Optional: pip install ray — falls back to thread pool if unavailable."
        )
        self._live_action_ray.setToolTip(ray_tip)
        if getattr(sys, "frozen", False):
            self._live_action_ray.setEnabled(False)
            self._live_action_ray.setChecked(False)
        self._live_action_ray.triggered.connect(self._on_live_performance_menu_changed)
        perf_menu.addAction(self._live_action_ray)

    def _build_notifications_menu(self):
        """Top-level Notifications menu — separate from Live settings."""
        menu_bar = self.menuBar()
        notify_menu = menu_bar.addMenu("Notifications")
        open_tg = QAction("Notification Manager…", self)
        open_tg.setToolTip(
            "Connect Telegram and enable alerts per strategy slot"
        )
        open_tg.triggered.connect(self._open_live_notifications)
        notify_menu.addAction(open_tg)

    def _build_fetch_menu(self):
        """Top-level Fetch menu — pulls history from nearest MT5 into data/."""
        menu_bar = self.menuBar()
        fetch_menu = menu_bar.addMenu("Fetch")
        open_fetch = QAction("Fetch / update data from MT5…", self)
        open_fetch.setToolTip(
            "Update CSVs from MT5. Pick which Live account to fetch from. "
            "Works while Live is running when that account is connected."
        )
        open_fetch.triggered.connect(self._open_fetch_data_dialog)
        fetch_menu.addAction(open_fetch)
        open_data = QAction("Open data folder", self)
        open_data.triggered.connect(self._open_data_folder_menu)
        fetch_menu.addAction(open_data)

    def _build_history_menu(self):
        """Top-level History menu — every Live trade with its entry / SL / TP breakdown."""
        menu_bar = self.menuBar()
        history_menu = menu_bar.addMenu("History")
        open_hist = QAction("Live trade history…", self)
        open_hist.setShortcut(QKeySequence("Ctrl+Shift+H"))
        open_hist.setShortcutContext(Qt.ApplicationShortcut)
        open_hist.setToolTip(
            "All Live orders, exits, dry runs, errors and skipped setups per account/slot, "
            "with how entry and SL (candle low/high ± buffer) came from the preset."
        )
        open_hist.triggered.connect(self._open_live_history)
        history_menu.addAction(open_hist)
        export_hist = QAction("Export Live history to Excel…", self)
        export_hist.setToolTip("Opens Live trade history and exports the listed rows to .xlsx.")
        export_hist.triggered.connect(self._export_live_history_from_menu)
        history_menu.addAction(export_hist)
        history_menu.addSeparator()
        open_logs = QAction("Open logs folder", self)
        open_logs.triggered.connect(self._open_logs_folder)
        history_menu.addAction(open_logs)

    def _open_live_history(self):
        dlg = getattr(self, "_live_history_dialog", None)
        if dlg is None or not _qt_widget_valid(dlg):
            dlg = LiveHistoryDialog(
                self,
                APP_DIR,
                open_logs=self._open_logs_folder,
                open_folder=self._open_folder,
                export_dir=DEFAULT_OUTPUT_DIR,
                settings=getattr(self, "_settings", None),
            )
            self._live_history_dialog = dlg
        else:
            dlg.reload()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _export_live_history_from_menu(self):
        self._open_live_history()
        self._live_history_dialog.export_to_excel()

    def _open_fetch_data_dialog(self):
        dlg = FetchDataDialog(self)
        dlg.exec()

    def _open_data_folder_menu(self):
        w = self.field_widgets.get("data_root") if hasattr(self, "field_widgets") else None
        path = w.text().strip() if isinstance(w, QLineEdit) and w.text().strip() else DEFAULT_DATA_DIR
        path = backtest.resolve_data_root(path, anchor_dir=APP_DIR)
        os.makedirs(path, exist_ok=True)
        self._open_folder(path)

    def _live_dry_run_checked(self) -> bool:
        """Dry-run for the focused account (not a global flag across all logins)."""
        acc_id = getattr(self, "_focused_live_account_id", None) or (
            self._live_desk.active_account_id if getattr(self, "_live_desk", None) else ""
        )
        return self._account_dry_run_checked(str(acc_id or ""))

    def _account_dry_run_checked(self, account_id: str) -> bool:
        boxes = getattr(self, "_live_account_dry", None) or {}
        if isinstance(boxes, dict):
            cb = boxes.get(account_id)
            if cb is not None and _qt_widget_valid(cb):
                return bool(cb.isChecked())
        acc = None
        if getattr(self, "_live_desk", None) is not None and account_id:
            acc = self._live_desk.account_by_id(account_id)
        if acc is not None:
            return bool(getattr(acc, "dry_run", True))
        if hasattr(self, "live_dry_run_cb") and _qt_widget_valid(self.live_dry_run_cb):
            return self.live_dry_run_cb.isChecked()
        return True

    def _live_thread_pool_checked(self) -> bool:
        if hasattr(self, "_live_action_thread_pool"):
            return self._live_action_thread_pool.isChecked()
        return True

    def _live_ray_checked(self) -> bool:
        if getattr(sys, "frozen", False):
            return False
        if hasattr(self, "_live_action_ray"):
            return self._live_action_ray.isChecked()
        return False

    def _on_live_performance_menu_changed(self):
        if hasattr(self, "live_dry_run_cb") and hasattr(self, "_live_action_dry_run"):
            self.live_dry_run_cb.blockSignals(True)
            self.live_dry_run_cb.setChecked(self._live_action_dry_run.isChecked())
            self.live_dry_run_cb.blockSignals(False)
        # Toolbar dry-run applies only to the focused account
        if hasattr(self, "_live_action_dry_run"):
            self._set_account_dry_run(
                getattr(self, "_focused_live_account_id", None)
                or self._live_desk.active_account_id,
                self._live_action_dry_run.isChecked(),
            )
        self._save_live_settings()
        self._refresh_live_perf_hint()

    def _on_live_dry_run_checkbox(self, checked: bool):
        acc_id = getattr(self, "_focused_live_account_id", None) or self._live_desk.active_account_id
        sender = self.sender()
        boxes = getattr(self, "_live_account_dry", None) or {}
        if isinstance(boxes, dict):
            for aid, cb in boxes.items():
                if cb is sender:
                    acc_id = aid
                    break
        self._set_account_dry_run(acc_id, checked)
        if hasattr(self, "_live_action_dry_run") and (
            acc_id == getattr(self, "_focused_live_account_id", None)
            or acc_id == self._live_desk.active_account_id
        ):
            self._live_action_dry_run.blockSignals(True)
            self._live_action_dry_run.setChecked(checked)
            self._live_action_dry_run.blockSignals(False)
        self._save_live_settings()
        self._refresh_live_perf_hint()
        self._live_log(
            "Dry run ON — orders will not be sent." if checked else "Dry run OFF — orders will be sent when signals fire.",
            account_id=str(acc_id or ""),
        )
        self._refresh_live_config_summary()

    def _set_account_dry_run(self, account_id: Optional[str], checked: bool) -> None:
        if not account_id:
            return
        acc = self._live_desk.account_by_id(str(account_id))
        if acc is not None:
            acc.dry_run = bool(checked)
            try:
                self._save_live_desk()
            except Exception:
                pass
        boxes = getattr(self, "_live_account_dry", None) or {}
        if isinstance(boxes, dict):
            cb = boxes.get(str(account_id))
            if cb is not None and _qt_widget_valid(cb) and cb.isChecked() != bool(checked):
                cb.blockSignals(True)
                cb.setChecked(bool(checked))
                cb.blockSignals(False)
        # Primary shared checkbox mirrors primary account only
        if (
            str(account_id) == getattr(self, "_primary_live_account_id", "")
            and hasattr(self, "live_dry_run_cb")
            and _qt_widget_valid(self.live_dry_run_cb)
            and self.live_dry_run_cb.isChecked() != bool(checked)
        ):
            self.live_dry_run_cb.blockSignals(True)
            self.live_dry_run_cb.setChecked(bool(checked))
            self.live_dry_run_cb.blockSignals(False)

    def _sync_live_dry_run_boxes(self, checked: bool) -> None:
        # Intentionally no-op: dry-run is per-account so one login cannot arm another.
        return

    def _refresh_live_perf_hint(self):
        self._refresh_live_config_summary()

    def _reset_dock_layout(self):
        self._place_docks_default_layout()
        if sys.platform != "darwin" and getattr(self, "_default_dock_state", None) is not None:
            try:
                self.restoreState(self._default_dock_state)
            except Exception:
                pass
        QTimer.singleShot(0, self._apply_default_dock_sizes)
        if hasattr(self, "live_dock"):
            QTimer.singleShot(0, self.live_dock.raise_)
        QTimer.singleShot(0, self._ensure_pattern_preview_linked)

    # ------------------------------------------------------------------
    # KEYBOARD SHORTCUTS -- function keys for the actions you'd
    # otherwise have to reach for the mouse to click. All of them also
    # show up (with their key) in the Run / View / Help menus, so
    # they're discoverable, not just memorized.
    #
    # IMPORTANT: every shortcut below is explicitly given
    # Qt.ApplicationShortcut context. By default a shortcut only fires
    # when the window that owns it has keyboard focus -- but a floated
    # dock (e.g. "Pattern & Preview" popped out into its own window, as
    # in the reported case) becomes its own separate top-level window.
    # Without ApplicationShortcut context, F2 would do nothing while
    # that floated window is focused, which is exactly the "I can't get
    # my panel back" problem. With it, every shortcut below works no
    # matter which of the app's windows currently has focus.
    # ------------------------------------------------------------------
    def _build_shortcuts(self):
        menu_bar = self.menuBar()
        self._build_live_menu()
        self._build_notifications_menu()
        self._build_fetch_menu()
        self._build_history_menu()
        run_menu = menu_bar.addMenu("Run")

        run_action = QAction("Run Backtest", self)
        run_action.setShortcut(QKeySequence(Qt.Key_F5))
        run_action.setShortcutContext(Qt.ApplicationShortcut)
        run_action.triggered.connect(lambda: self.run_button.click() if self.run_button.isEnabled() else None)
        run_menu.addAction(run_action)

        output_action = QAction("Open Output Folder", self)
        output_action.setShortcut(QKeySequence(Qt.Key_F6))
        output_action.setShortcutContext(Qt.ApplicationShortcut)
        output_action.triggered.connect(self._open_output_folder)
        run_menu.addAction(output_action)

        charts_action = QAction("Open Charts Folder", self)
        charts_action.setShortcut(QKeySequence(Qt.Key_F7))
        charts_action.setShortcutContext(Qt.ApplicationShortcut)
        charts_action.triggered.connect(self._open_plots_folder)
        run_menu.addAction(charts_action)

        # All of F1-F8 are already spoken for above, so this one uses a
        # modifier combo instead -- Ctrl+E for "Export".
        export_action = QAction("Export Run History to Excel", self)
        export_action.setShortcut(QKeySequence("Ctrl+E"))
        export_action.setShortcutContext(Qt.ApplicationShortcut)
        export_action.triggered.connect(self._export_run_history_to_excel)
        run_menu.addAction(export_action)

        save_preset_action = QAction("Save Preset", self)
        save_preset_action.setShortcut(QKeySequence("Ctrl+S"))
        save_preset_action.setShortcutContext(Qt.WindowShortcut)
        save_preset_action.triggered.connect(self._quick_save_preset)
        run_menu.addAction(save_preset_action)

        verify_dir_action = QAction("Verify hammer direction rules (self-test)", self)
        verify_dir_action.triggered.connect(self._verify_hammer_direction_rules)
        run_menu.addAction(verify_dir_action)

        # F2 snaps every panel -- docked, floated, or closed -- back to
        # its default docked position. This is the answer to "how do I
        # get a detached window back": press F2 from anywhere.
        self._reset_action.setText("Snap All Panels Back (Reset Layout)")
        self._reset_action.setShortcut(QKeySequence(Qt.Key_F2))
        self._reset_action.setShortcutContext(Qt.ApplicationShortcut)
        self._reset_action.setToolTip(
            "Docks every panel back into the main window, even ones that "
            "were floated out into their own window. Works from any window -- press F2."
        )

        # F3/F4/F8 to toggle each panel -- deliberately avoiding F9-F12,
        # which several OSes reserve for window/desktop management and
        # may never reach the app.
        panel_keys = [Qt.Key_F3, Qt.Key_F4, Qt.Key_F8, Qt.Key_F9]
        for action, key in zip(self._dock_toggle_actions, panel_keys):
            action.setShortcut(QKeySequence(key))
            action.setShortcutContext(Qt.ApplicationShortcut)

        help_menu = menu_bar.addMenu("Help")

        update_action = QAction("Check for Updates…", self)
        update_action.setToolTip(
            "Check GitHub Releases for a newer Hammer version and install it."
        )
        update_action.triggered.connect(self._check_for_updates)
        help_menu.addAction(update_action)

        token_action = QAction("GitHub Update Token…", self)
        token_action.setToolTip(
            "Save a GitHub Personal Access Token for private release updates."
        )
        token_action.triggered.connect(self._show_github_token_dialog)
        help_menu.addAction(token_action)
        help_menu.addSeparator()

        shortcuts_action = QAction("Keyboard Shortcuts", self)
        shortcuts_action.setShortcut(QKeySequence(Qt.Key_F1))
        shortcuts_action.setShortcutContext(Qt.ApplicationShortcut)
        shortcuts_action.triggered.connect(self._show_shortcuts_help)
        help_menu.addAction(shortcuts_action)

        # The title bar is intentionally left blank -- this is where the
        # app's name/version lives instead.
        about_action = QAction("About", self)
        about_action.triggered.connect(self._show_about_dialog)
        help_menu.addAction(about_action)

        guide_action = QAction("Parameter Guide (what each tab does)", self)
        guide_action.triggered.connect(self._show_parameters_guide)
        help_menu.addAction(guide_action)

        license_watch = getattr(QApplication.instance(), "_hammer_license_watch", None)
        if license_watch is not None:
            help_menu.addSeparator()
            logout_action = QAction("Log out…", self)
            logout_action.setToolTip("End this login and show the login screen. Live trading keeps running.")
            logout_action.triggered.connect(lambda: license_watch.logout(self))
            help_menu.addAction(logout_action)

        # Keep references so the actions (and their shortcuts) aren't
        # garbage-collected once this method returns.
        self._shortcut_actions = [
            run_action, output_action, charts_action, export_action,
            shortcuts_action, update_action, token_action, about_action, guide_action,
            verify_dir_action,
        ]

    def _show_parameters_guide(self):
        box = QMessageBox(self)
        box.setWindowTitle("Parameter guide")
        box.setTextFormat(Qt.RichText)
        box.setText(PARAMETERS_GUIDE_TEXT)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()

    def _show_shortcuts_help(self):
        QMessageBox.information(
            self,
            "Keyboard Shortcuts",
            "F2   Snap all panels back to the default layout\n"
            "        (use if Pattern & Preview opened in its own window)\n\n"
            "Arrange panels: drag a panel title onto another to tab them; "
            "on Mac, panels stay inside this window (no separate float window).\n\n"
            "F5   Run Backtest\n"
            "F6   Open Output Folder\n"
            "F7   Open Charts Folder\n"
            "Ctrl+E   Export Run History to Excel\n"
            "Ctrl+S   Save settings into the selected preset\n"
            "F3   Toggle Backtest Parameters panel\n"
            "F4   Toggle Pattern & Preview panel\n"
            "F8   Toggle Results panel\n"
            "F9   Toggle Live Trading panel\n"
            "Notifications → Notification Manager   Telegram + per-slot alerts\n"
            "Fetch → Fetch / update data from MT5   History CSVs\n"
            "Ctrl+Shift+H   History → Live trade history (entry / SL + buffer / errors per trade)\n"
            "Live → Performance   Dry run, thread pool, Ray (advanced)\n"
            "F1   This help\n\n"
            "Help → Parameter Guide — which tabs affect signals vs backtest sizing vs live.\n\n"
            "All shortcuts work while the app has focus.",
        )

    def _check_for_updates(self):
        try:
            from update.window import open_update_window
        except Exception as e:
            QMessageBox.warning(
                self,
                "Updates unavailable",
                f"Could not open the update dialog:\n{e}",
            )
            return
        open_update_window(self)

    def _show_github_token_dialog(self):
        import update.updater as updater

        dlg = QDialog(self)
        dlg.setWindowTitle("GitHub Update Token")
        dlg.setMinimumWidth(460)
        layout = QVBoxLayout(dlg)

        intro = QLabel(
            "For private GitHub Releases, paste a Personal Access Token "
            "(classic with <b>repo</b> scope, or fine-grained with read access "
            "to this repo). It is saved as a plain text file next to the app — "
            "not inside the exe."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        layout.addWidget(intro)

        form = QFormLayout()
        token_edit = QLineEdit()
        token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        token_edit.setPlaceholderText("ghp_… or github_pat_…")
        if updater.GITHUB_TOKEN:
            token_edit.setText(updater.GITHUB_TOKEN)
        form.addRow("Token:", token_edit)
        layout.addLayout(form)

        path_label = QLabel(f"Will save to:\n{updater._primary_token_path()}")
        path_label.setWordWrap(True)
        path_label.setStyleSheet("color: #666666; font-size: 11px;")
        layout.addWidget(path_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        try:
            saved_path = updater.save_github_token(token_edit.text())
        except ValueError as e:
            QMessageBox.warning(self, "Invalid token", str(e))
            return
        except OSError as e:
            QMessageBox.warning(
                self,
                "Could not save token",
                f"Could not write the token file:\n{e}",
            )
            return

        QMessageBox.information(
            self,
            "Token saved",
            f"GitHub token saved to:\n{saved_path}\n\n"
            "Try Help → Check for Updates…",
        )

    def _show_about_dialog(self):
        try:
            from version import __version__ as app_version
        except Exception:
            app_version = "?"
        QMessageBox.about(
            self,
            "About",
            "<b>Hammer Candle Backtest Dashboard</b><br>"
            f"Version {app_version}<br><br>"
            "Hammer & Doji backtesting, indicators, run history, compare, and "
            "optional MT5 live trading (Windows).<br><br>"
            "<b>Updates:</b> Help → Check for Updates…<br>"
            "Private repo: Help → GitHub Update Token… (or a plain text file "
            "<code>.hammer_github_token</code> / <code>hammer_github_token.txt</code> "
            "next to the exe). Classic token needs <code>repo</code> scope.<br>"
            "You must also publish a GitHub <b>Release</b> with a <code>.zip</code> "
            "asset for updates to appear.<br><br>"
            "Press <b>F1</b> for keyboard shortcuts.",
        )

    # ------------------------------------------------------------------
    # RUN CONTROLS: Run button + status + progress bar. Used inline next
    # to the Candle Pattern dropdown instead of a dedicated full-width
    # top bar, to reclaim that strip of vertical space.
    # ------------------------------------------------------------------
    def _build_run_controls(self) -> QWidget:
        wrap = QWidget()
        layout = QHBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.run_button = QPushButton("Run Backtest")
        self.run_button.setObjectName("primaryRunButton")
        self.run_button.setMinimumWidth(150)
        self.run_button.setToolTip("Run Backtest  (F5)")
        self.run_button.clicked.connect(self._on_run_clicked)
        layout.addWidget(self.run_button)

        status_col = QVBoxLayout()
        status_col.setSpacing(2)
        self.status_label = QLabel("Ready.")
        self.status_label.setObjectName("appStatus")
        status_col.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)  # indeterminate
        self.progress_bar.setVisible(False)
        self.progress_bar.setMaximumHeight(8)
        self.progress_bar.setMinimumWidth(140)
        status_col.addWidget(self.progress_bar)

        status_wrap = QWidget()
        status_wrap.setLayout(status_col)
        layout.addWidget(status_wrap)

        return wrap

    # ------------------------------------------------------------------
    # PARAMETER PANEL: horizontal tabs (client's requested "horizontal
    # not vertical" structure) instead of one long scrolling column.
    # ------------------------------------------------------------------
    def _build_parameter_panel(self) -> QWidget:
        wrap = QWidget()
        wrap.setMinimumHeight(360)
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        header = QFrame()
        header.setObjectName("paramsHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(8, 6, 8, 6)
        pat_label = QLabel("Strategy")
        pat_label.setObjectName("fieldLabel")
        header_layout.addWidget(pat_label)
        self.pattern_combo = QComboBox()
        self.pattern_combo.setMinimumWidth(160)
        self.pattern_combo.addItems(list(PATTERN_REGISTRY.keys()))
        self.pattern_combo.currentTextChanged.connect(self._on_pattern_changed)
        header_layout.addWidget(self.pattern_combo)
        header_layout.addStretch()
        header_layout.addWidget(self._build_run_controls())
        layout.addWidget(header)

        tabs = QTabWidget()
        tabs.setObjectName("mainParamTabs")
        tabs.setMinimumHeight(300)
        self.parameter_tabs = tabs
        layout.addWidget(tabs, 1)

        defaults_shape = logic.HammerRatioConfig()
        defaults_doji_shape = doji_logic.DojiRatioConfig()
        defaults_strategy = logic.StrategyConfig()
        defaults_doji_strategy = doji_logic.DojiStrategyConfig()
        defaults_backtest = backtest.BacktestConfig()
        defaults_backtest.data_root = DEFAULT_DATA_DIR
        defaults_context = hammer_context_logic.HammerContextConfig()

        tabs.addTab(self._make_body_tab(
            defaults_shape, defaults_doji_shape, defaults_context,
        ), "Body")
        tabs.addTab(self._make_wicks_tab(
            defaults_shape, defaults_doji_shape, defaults_strategy, defaults_doji_strategy,
            defaults_context,
        ), "Wicks")
        self._param_tab_context = tabs.count()
        tabs.addTab(self._make_field_tab(
            CONTEXT_PATTERN_FIELDS, defaults_context, live_preview=True,
        ), "Context")
        context_tip = (
            "Hammer with candles — context rule:\n"
            "• BUY — green signal candle; prior N closes must stay at or above candle low.\n"
            "• SELL — red signal candle; prior N closes must stay at or below candle high.\n"
            "N = 0 means only the signal candle (no prior bars). Pattern In Context colours "
            "those N bars plus the signal; later bars stay grey.\n"
            "Wick shape is optional: uncheck it on the Wicks tab to detect body size + color only "
            "(set Body % to 10 for a 10% max). Wick up or down is ignored.\n"
            "Entry / stop per side on Entry / Exit.\n"
            "Hammer with candle 35%: same context, plus entry pullback % toward SL "
            "(TP still from signal entry × RR)."
        )
        self._context_tip_standard = context_tip
        ctx_tab = self.parameter_tabs.widget(self._param_tab_context)
        if isinstance(ctx_tab, QScrollArea):
            inner = ctx_tab.widget()
            if inner is not None and inner.layout() is not None:
                lay = inner.layout()
                self._context_info = self._make_info_icon(context_tip, label="How Context works")
                lay.addWidget(self._context_info)
                self._context_custom_box = self._make_context_custom_box(defaults_context)
                if isinstance(lay, QGridLayout):
                    for r in range(lay.rowCount()):
                        lay.setRowStretch(r, 0)
                    lay.addWidget(self._context_custom_box, lay.rowCount(), 0, 1, lay.columnCount() or 1)
                    lay.setRowStretch(lay.rowCount(), 1)
                else:
                    lay.addWidget(self._context_custom_box)
        self._param_tab_hammer_direction = tabs.count()
        tabs.addTab(self._make_field_tab(
            DIRECTION_FIELDS,
            defaults_strategy, live_preview=True,
        ), "Direction")
        dir_tip = (
            "Four choices — each is BUY, SELL, or NO:\n"
            "• Classic = long lower wick. Inverted = long upper wick.\n"
            "• Green / red = the signal candle’s own color (not the next entry bar).\n"
            "• NO = skip that combination. Set both colors of a type to NO to turn that type off.\n"
            "Defaults: Classic green BUY, Classic red SELL, Inverted green BUY, Inverted red SELL."
        )
        dir_tab_idx = self._param_tab_hammer_direction
        dir_tab = self.parameter_tabs.widget(dir_tab_idx)
        if isinstance(dir_tab, QScrollArea):
            inner = dir_tab.widget()
            if inner is not None and inner.layout() is not None:
                inner.layout().addWidget(
                    self._make_info_icon(dir_tip, label="How Direction works")
                )
        self._param_tab_doji_direction = tabs.count()
        tabs.addTab(self._make_field_tab(
            DOJI_DIRECTION_FIELDS + DOJI_CANDLE_COLOR_FIELDS,
            defaults_doji_strategy, live_preview=True,
        ), "Doji Direction")
        doji_tip = (
            "Doji rules (same in backtest and live):\n"
            "1) Style — ANY, Classic, Dragonfly, Gravestone, or Long-legged (shape on Body/Wicks tabs).\n"
            "2) Direction mode — wick bias, candle color, fixed buy/sell, or next candle color.\n"
            "3) Use Pattern Preview BUY / SELL toggles; Pattern In Context follows the same preview."
        )
        doji_tab = self.parameter_tabs.widget(self._param_tab_doji_direction)
        if isinstance(doji_tab, QScrollArea):
            inner = doji_tab.widget()
            if inner is not None and inner.layout() is not None:
                inner.layout().addWidget(
                    self._make_info_icon(doji_tip, label="How Doji Direction works")
                )
        tabs.addTab(self._make_indicator_tab(), "Indicators")
        tabs.addTab(self._make_entry_exit_tab(defaults_strategy), "Entry / Exit")
        tabs.addTab(
            self._make_combined_timeframes_tab(
                defaults_strategy, defaults_context, defaults_doji_strategy,
            ),
            "Timeframes",
        )
        tabs.addTab(self._make_run_settings_tab(defaults_backtest), "Run Settings")

        QTimer.singleShot(0, self._apply_pattern_field_visibility)
        QTimer.singleShot(0, self._wire_field_checks)
        QTimer.singleShot(0, self._wire_symmetric_tolerance_fields)
        QTimer.singleShot(0, self._wire_wick_requirement_fields)
        QTimer.singleShot(0, self._wire_sl_mode_fields)
        QTimer.singleShot(0, self._wire_context_mode_fields)
        # Scroll wrapper keeps the panel resizable below its natural width
        # (the wide tab bar otherwise locks the dock divider in place).
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(wrap)
        return scroll

    def _on_pattern_changed(self, _pattern_name: str = ""):
        self._apply_pattern_field_visibility()
        if self.pattern_combo.currentText() == "Doji":
            self._fill_empty_doji_widget_defaults()
        if hammer_context_logic.is_35_pattern_label(self.pattern_combo.currentText()):
            self._ensure_pullback_pct_default_if_empty()
        self._sync_preview_toolbar_for_pattern()
        self._redraw_candle_preview()
        self._sync_live_pattern_from_dashboard()
        self._refresh_live_strategy_summary()

    def _ensure_pullback_pct_default_if_empty(self) -> None:
        """Seed 35 only when the field is blank — an explicit 0 means no pullback."""
        w = self.field_widgets.get("entry_pullback_pct")
        if not isinstance(w, QLineEdit):
            return
        raw = (w.text() or "").strip()
        if not raw:
            w.blockSignals(True)
            w.setText(f"{hammer_context_logic.DEFAULT_PULLBACK_PCT_35:g}")
            w.blockSignals(False)

    def _fill_empty_doji_widget_defaults(self):
        """If doji fields were left blank (older builds), seed from DojiRatioConfig."""
        shape_defaults = doji_logic.DojiRatioConfig()
        strategy_defaults = doji_logic.DojiStrategyConfig()
        for name in DOJI_ONLY_FIELD_NAMES:
            widget = self.field_widgets.get(name)
            if not isinstance(widget, QLineEdit):
                continue
            if widget.text().strip():
                continue
            val = default_value_for_field(name, [shape_defaults, strategy_defaults])
            if val != "" and val is not None:
                if isinstance(val, Enum):
                    val = val.value
                widget.setText(str(val))

    def _apply_pattern_field_visibility(self):
        """Show hammer / doji / hammer-context fields depending on the selected pattern."""
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else "Hammer"
        is_doji = pattern == "Doji"
        is_hammer_with_candles = hammer_context_logic.is_context_pattern_label(pattern)
        is_plain_hammer = pattern == "Hammer"

        for name in PATTERN_SPECIFIC_FIELD_NAMES:
            visible = _field_visible_for_pattern(name, pattern)
            if name in self.field_widgets:
                self.field_widgets[name].setVisible(visible)
            if name in self.field_labels:
                self.field_labels[name].setVisible(visible)

        if hasattr(self, "tolerance_hint_label"):
            if is_doji:
                self._set_tolerance_hint(
                    "Loosest and tightest candles your current doji tolerance "
                    "settings will still accept."
                )
            elif is_hammer_with_candles:
                self._set_tolerance_hint(
                    "With wick required: classic BUY / inverted SELL shape. "
                    "With wick off: Body % max only; direction from previous candle "
                    "(red→BUY, green→SELL) — signal color ignored."
                )
            else:
                self._set_tolerance_hint(
                    "Loosest and tightest candles your current tolerance "
                    "settings will still accept as a valid hammer."
                )

        if hasattr(self, "parameter_tabs"):
            self.parameter_tabs.setTabVisible(self._param_tab_hammer_direction, is_plain_hammer)
            self.parameter_tabs.setTabVisible(self._param_tab_doji_direction, is_doji)
            if hasattr(self, "_param_tab_context"):
                self.parameter_tabs.setTabVisible(self._param_tab_context, is_hammer_with_candles)
        if hasattr(self, "_entry_exit_inverted_box"):
            self._entry_exit_inverted_box.setVisible(is_plain_hammer or is_hammer_with_candles)
        if hasattr(self, "_entry_exit_classic_box"):
            if is_doji:
                self._entry_exit_classic_box.setTitle("Entry / stop")
            elif not is_hammer_with_candles:
                self._entry_exit_classic_box.setTitle("Classic hammer")
                self._entry_exit_inverted_box.setTitle("Inverted hammer")
        if hasattr(self, "_entry_exit_hint"):
            if is_doji:
                self._set_info_tip(
                    self._entry_exit_hint,
                    "Doji uses these entry and stop settings for every signal.",
                )
            elif not is_hammer_with_candles:
                self._set_info_tip(
                    self._entry_exit_hint,
                    "Classic (long lower wick) and inverted (long upper wick) have their own entry and stop. "
                    "HAMMER_HIGH on classic is the short-wick side; on inverted it is the long-wick tip.",
                )
        if is_hammer_with_candles:
            self._refresh_hwc_copy_for_wick_mode()
        else:
            for fname in ("entry_rule", "inverted_entry_rule"):
                self._apply_entry_rule_combo_labels(fname, wick_required=True)

        hwc_boxes = (
            getattr(self, "_hwc_body_hint", None),
            getattr(self, "_hwc_body_buy_box", None),
            getattr(self, "_hwc_body_sell_box", None),
            getattr(self, "_hwc_wicks_hint", None),
            getattr(self, "_hwc_wicks_buy_box", None),
            getattr(self, "_hwc_wicks_sell_box", None),
        )
        for box in hwc_boxes:
            if box is not None:
                box.setVisible(is_hammer_with_candles)

        if hasattr(self, "_plain_body_box"):
            self._plain_body_box.setVisible(is_plain_hammer or is_doji)
        if hasattr(self, "_plain_wicks_box"):
            self._plain_wicks_box.setVisible(is_plain_hammer or is_doji)

    def _make_body_tab(self, defaults_shape, defaults_doji_shape, defaults_context) -> QWidget:
        """Body tab: separate BUY/SELL boxes for Hammer with candles; plain fields for Hammer/Doji."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)

        self._hwc_body_hint = self._make_info_icon(
            "Hammer with candles — body size\n"
            "Two independent sections: BUY and SELL.\n"
            "When wick is on: Body % is a target with +/- tolerance (hammer shape).\n"
            "When wick is off: Body % is a hard maximum (e.g. 10 = body ≤ 10%). "
            "Wick shape and signal candle color are ignored. "
            "Direction comes from the previous candle: red → BUY, green → SELL.",
            label="How Body works (Hammer with candles)",
        )
        layout.addWidget(self._hwc_body_hint)

        buy_box = QGroupBox("BUY — Classic green hammer")
        buy_grid = QGridLayout(buy_box)
        buy_grid.setContentsMargins(12, 16, 12, 12)
        buy_grid.setHorizontalSpacing(20)
        buy_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            buy_grid, BUY_CONTEXT_BODY_FIELDS, defaults_context,
            live_preview=True, columns_per_row=2,
        )
        layout.addWidget(buy_box)
        self._hwc_body_buy_box = buy_box

        sell_box = QGroupBox("SELL — Inverted red hammer")
        sell_grid = QGridLayout(sell_box)
        sell_grid.setContentsMargins(12, 16, 12, 12)
        sell_grid.setHorizontalSpacing(20)
        sell_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            sell_grid, SELL_CONTEXT_BODY_FIELDS, defaults_context,
            live_preview=True, columns_per_row=2,
        )
        layout.addWidget(sell_box)
        self._hwc_body_sell_box = sell_box

        plain_box = QGroupBox("Hammer / Doji body settings")
        plain_grid = QGridLayout(plain_box)
        plain_grid.setContentsMargins(12, 16, 12, 12)
        plain_grid.setHorizontalSpacing(20)
        plain_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            plain_grid, BODY_FIELDS + DOJI_BODY_FIELDS,
            defaults_shape, defaults_doji_shape,
            live_preview=True, columns_per_row=3,
        )
        layout.addWidget(plain_box)
        self._plain_body_box = plain_box

        layout.addStretch(1)
        scroll.setWidget(inner)
        return scroll

    def _make_wicks_tab(
        self,
        defaults_shape,
        defaults_doji_shape,
        defaults_strategy,
        defaults_doji_strategy,
        defaults_context,
    ) -> QWidget:
        """Wicks tab: separate BUY/SELL boxes for Hammer with candles; plain fields for Hammer/Doji."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)

        self._hwc_wicks_hint = self._make_info_icon(
            "Hammer with candles — wick size\n"
            "Unchecked (body-only mode): Dominant Wick % is not used. "
            "Only Body % counts. Signal color does not matter. "
            "Previous candle: red → BUY, green → SELL.\n"
            "Checked (default): classic long lower wick for BUY, inverted long upper wick for SELL "
            "(that is when the 60% ± 18% band applies).\n"
            "Min wick filter (optional, off by default): BUY lower wick / SELL upper wick must be "
            "at least the % you set (e.g. 35 or 40) of the candle range. Works with wick shape on or off. "
            "Applies to Hammer with candles and Hammer with candle 35%.",
            label="How Wicks works (Hammer with candles)",
        )
        layout.addWidget(self._hwc_wicks_hint)

        buy_box = QGroupBox("BUY — Classic green hammer")
        buy_grid = QGridLayout(buy_box)
        buy_grid.setContentsMargins(12, 16, 12, 12)
        buy_grid.setHorizontalSpacing(20)
        buy_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            buy_grid, BUY_MIN_WICK_FIELDS + BUY_WICK_REQUIRE_FIELDS + BUY_CONTEXT_WICK_FIELDS,
            defaults_context,
            live_preview=True, columns_per_row=2,
        )
        layout.addWidget(buy_box)
        self._hwc_wicks_buy_box = buy_box

        sell_box = QGroupBox("SELL — Inverted red hammer")
        sell_grid = QGridLayout(sell_box)
        sell_grid.setContentsMargins(12, 16, 12, 12)
        sell_grid.setHorizontalSpacing(20)
        sell_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            sell_grid, SELL_MIN_WICK_FIELDS + SELL_WICK_REQUIRE_FIELDS + SELL_CONTEXT_WICK_FIELDS,
            defaults_context,
            live_preview=True, columns_per_row=2,
        )
        layout.addWidget(sell_box)
        self._hwc_wicks_sell_box = sell_box

        plain_box = QGroupBox("Hammer / Doji wick settings")
        plain_grid = QGridLayout(plain_box)
        plain_grid.setContentsMargins(12, 16, 12, 12)
        plain_grid.setHorizontalSpacing(20)
        plain_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(
            plain_grid, WICK_FIELDS + DOJI_WICK_FIELDS,
            defaults_shape, defaults_doji_shape, defaults_strategy, defaults_doji_strategy,
            live_preview=True, columns_per_row=3,
        )
        layout.addWidget(plain_box)
        self._plain_wicks_box = plain_box

        layout.addStretch(1)
        scroll.setWidget(inner)
        return scroll

    def _wire_symmetric_tolerance_fields(self):
        """Enable +/- tolerance when Symmetric is on; enable lower/upper when off."""
        prefixes = ("", "buy_", "sell_")
        for prefix in prefixes:
            for sym_name, tol_name, lo_name, hi_name in SYMMETRIC_TOLERANCE_GROUPS:
                self._wire_one_symmetric_group(
                    f"{prefix}{sym_name}",
                    f"{prefix}{tol_name}",
                    f"{prefix}{lo_name}",
                    f"{prefix}{hi_name}",
                )

    def _wire_one_symmetric_group(
        self, sym_name: str, tol_name: str, lo_name: str, hi_name: str,
    ) -> None:
        sym_widget = self.field_widgets.get(sym_name)
        tol_widget = self.field_widgets.get(tol_name)
        lo_widget = self.field_widgets.get(lo_name)
        hi_widget = self.field_widgets.get(hi_name)
        if sym_widget is None:
            return

        def refresh():
            symmetric = sym_widget.isChecked()
            if tol_widget is not None:
                tol_widget.setEnabled(symmetric)
                label = self.field_labels.get(tol_name)
                if label is not None:
                    label.setEnabled(symmetric)
            for widget, name in ((lo_widget, lo_name), (hi_widget, hi_name)):
                if widget is not None:
                    widget.setEnabled(not symmetric)
                label = self.field_labels.get(name)
                if label is not None:
                    label.setEnabled(not symmetric)

        sym_widget.stateChanged.connect(lambda _state: refresh())
        refresh()

    def _wire_wick_requirement_fields(self):
        """Grey out wick size fields when Require wick shape? is off."""
        if getattr(self, "_wick_req_wired", False):
            for side in ("buy", "sell"):
                self._refresh_side_wick_fields_enabled(side)
            self._refresh_min_wick_fields_enabled()
            return
        self._wick_req_wired = True
        for chk_name, _pct_name in MIN_WICK_FIELD_PAIRS:
            chk = self.field_widgets.get(chk_name)
            if chk is not None:
                chk.stateChanged.connect(lambda _state: self._refresh_min_wick_fields_enabled())
        self._refresh_min_wick_fields_enabled()
        for side in ("buy", "sell"):
            chk = self.field_widgets.get(f"{side}_require_wick")
            if chk is None:
                continue
            chk.stateChanged.connect(
                lambda _state, s=side: self._refresh_side_wick_fields_enabled(s)
            )
            chk.stateChanged.connect(self._redraw_candle_preview)
            self._refresh_side_wick_fields_enabled(side)

    def _refresh_min_wick_fields_enabled(self):
        for chk_name, pct_name in MIN_WICK_FIELD_PAIRS:
            chk = self.field_widgets.get(chk_name)
            on = chk is not None and chk.isChecked()
            for widget in (self.field_widgets.get(pct_name), self.field_labels.get(pct_name)):
                if widget is not None:
                    widget.setEnabled(on)

    def _refresh_side_wick_fields_enabled(self, side: str):
        chk = self.field_widgets.get(f"{side}_require_wick")
        required = True if chk is None else chk.isChecked()
        field_defs = BUY_CONTEXT_WICK_FIELDS if side == "buy" else SELL_CONTEXT_WICK_FIELDS
        for name, _, _, _ in field_defs:
            widget = self.field_widgets.get(name)
            label = self.field_labels.get(name)
            if widget is not None:
                widget.setEnabled(required)
            if label is not None:
                label.setEnabled(required)
        if not required:
            self._refresh_side_body_fields_for_wick(side, wick_required=False)
            self._refresh_hwc_copy_for_wick_mode()
            return
        self._refresh_side_body_fields_for_wick(side, wick_required=True)
        prefix = f"{side}_"
        for sym_name, tol_name, lo_name, hi_name in SYMMETRIC_TOLERANCE_GROUPS:
            if not (sym_name.startswith("dominant_") or sym_name.startswith("small_")):
                continue
            self._apply_one_symmetric_enabled(
                f"{prefix}{sym_name}",
                f"{prefix}{tol_name}",
                f"{prefix}{lo_name}",
                f"{prefix}{hi_name}",
            )
        self._refresh_hwc_copy_for_wick_mode()

    def _require_wick_checked(self, side: str) -> bool:
        chk = self.field_widgets.get(f"{side}_require_wick")
        return True if chk is None else bool(chk.isChecked())

    def _apply_entry_rule_combo_labels(self, field_name: str, wick_required: bool) -> None:
        """Rename HAMMER_* entry options for body-only (wick off) vs hammer shape (wick on)."""
        combo = self.field_widgets.get(field_name)
        if not isinstance(combo, QComboBox):
            return
        labels = ENTRY_RULE_LABELS_WICK_ON if wick_required else ENTRY_RULE_LABELS_WICK_OFF
        current = combo.currentData()
        if current is None:
            current = combo.currentText()
        combo.blockSignals(True)
        for i in range(combo.count()):
            val = combo.itemData(i)
            if val is None:
                val = combo.itemText(i)
            combo.setItemText(i, labels.get(str(val), str(val)))
        idx = combo.findData(current)
        if idx < 0 and current is not None:
            idx = combo.findData(str(current))
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def _refresh_hwc_copy_for_wick_mode(self):
        """Entry/Exit and Body/Wicks titles: 'hammer' only when wick shape is required."""
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else ""
        if not hammer_context_logic.is_context_pattern_label(pattern):
            return
        buy_wick = self._require_wick_checked("buy")
        sell_wick = self._require_wick_checked("sell")
        buy_title = (
            "BUY — classic green hammer" if buy_wick else "BUY — prev red → signal (body only)"
        )
        sell_title = (
            "SELL — inverted red hammer" if sell_wick else "SELL — prev green → signal (body only)"
        )
        for attr, title in (
            ("_hwc_body_buy_box", buy_title),
            ("_hwc_wicks_buy_box", buy_title),
            ("_entry_exit_classic_box", buy_title),
            ("_hwc_body_sell_box", sell_title),
            ("_hwc_wicks_sell_box", sell_title),
            ("_entry_exit_inverted_box", sell_title),
        ):
            box = getattr(self, attr, None)
            if box is not None:
                box.setTitle(title)
        self._apply_entry_rule_combo_labels("entry_rule", buy_wick)
        self._apply_entry_rule_combo_labels("inverted_entry_rule", sell_wick)
        if hasattr(self, "_entry_exit_hint"):
            if not buy_wick and not sell_wick:
                self._set_info_tip(
                    self._entry_exit_hint,
                    "Wick off: signal color is ignored. Direction = previous candle "
                    "(red → BUY, green → SELL). Body % only on the signal bar. "
                    "BUY uses this box (SL at signal low + buffer by default). "
                    "SELL uses the box below (SL at signal high + buffer). "
                    "Entry Rule options say Signal candle instead of Hammer candle.",
                )
            elif buy_wick and sell_wick:
                self._set_info_tip(
                    self._entry_exit_hint,
                    "Classic green hammer (BUY) and inverted red hammer (SELL) each have their own entry and stop. "
                    "Entry Rule lists Hammer candle close / high / low for entries on the signal bar.",
                )
            else:
                wick_bits = []
                if buy_wick:
                    wick_bits.append("BUY: hammer shape — Entry Rule shows Hammer candle …")
                else:
                    wick_bits.append("BUY: body only — Entry Rule shows Signal candle …")
                if sell_wick:
                    wick_bits.append("SELL: hammer shape — Entry Rule shows Hammer candle …")
                else:
                    wick_bits.append("SELL: body only — Entry Rule shows Signal candle …")
                self._set_info_tip(self._entry_exit_hint, " ".join(wick_bits))

    def _make_context_custom_box(self, defaults_context) -> QWidget:
        """Context tab → Custom: BUY and SELL settings side by side (shown only in Custom mode)."""
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(14)
        for side, title in (("buy", "Custom — BUY (price falls into the signal)"),
                            ("sell", "Custom — SELL (price rises into the signal)")):
            group = QGroupBox(title)
            grid = QGridLayout(group)
            grid.setContentsMargins(12, 16, 12, 12)
            grid.setHorizontalSpacing(16)
            grid.setVerticalSpacing(10)
            self._add_fields_to_grid(
                grid, CONTEXT_CUSTOM_SIDE_FIELDS[side], defaults_context, live_preview=True, columns_per_row=1,
            )
            lay.addWidget(group, 1)
        return box

    def _context_mode_is_custom(self) -> bool:
        return self._read_ui_field("context_mode", "standard", FIELD_TYPE_DROPDOWN) == "custom"

    def _wire_context_mode_fields(self):
        """Custom settings only in Custom mode; chain tolerances only with that side's chain on."""
        if not getattr(self, "_context_mode_wired", False):
            self._context_mode_wired = True
            names = list(hammer_context_logic.custom.PRESET_FIELDS) + ["context_lookback_candles"]
            for name in names:
                w = self.field_widgets.get(name)
                if isinstance(w, QComboBox):
                    w.currentTextChanged.connect(lambda _t: self._refresh_context_mode_fields())
                elif isinstance(w, QCheckBox):
                    w.stateChanged.connect(lambda _s: self._refresh_context_mode_fields())
                elif isinstance(w, QLineEdit):
                    w.textChanged.connect(lambda _t: self._refresh_context_mode_fields())
        self._refresh_context_mode_fields()

    def _refresh_context_mode_fields(self):
        custom_on = self._context_mode_is_custom()
        box = getattr(self, "_context_custom_box", None)
        if box is not None and _qt_widget_valid(box):
            box.setVisible(custom_on)
        for side in ("buy", "sell"):
            chain_on = bool(self._read_ui_field(f"context_{side}_chain", False, FIELD_TYPE_CHECK))
            for part in CONTEXT_CUSTOM_CHAIN_TOLERANCE:
                for store in (self.field_widgets, self.field_labels):
                    w = store.get(f"context_{side}_{part}")
                    if w is not None and _qt_widget_valid(w):
                        w.setEnabled(chain_on)
        info = getattr(self, "_context_info", None)
        btn = getattr(info, "_info_button", None) if info is not None else None
        if btn is not None and _qt_widget_valid(btn):
            btn.setToolTip(self._context_info_text())

    def _context_info_text(self) -> str:
        """'How Context works' for the active mode."""
        base = getattr(self, "_context_tip_standard", "")
        if not self._context_mode_is_custom():
            return "Active mode: STANDARD\n" + base
        try:
            cfg = self._build_hammer_context_strategy_config()
            buy = hammer_context_logic.custom.describe_side(cfg, True)
            sell = hammer_context_logic.custom.describe_side(cfg, False)
        except Exception:
            buy = sell = "(fix the red fields to see the rule)"
        return (
            "Active mode: CUSTOM — prior candles -N … -1 (N = Prior candles to check)\n"
            f"• BUY now: {buy}\n"
            f"• SELL now: {sell}\n\n"
            "Price source replaces 'close' in every check for that side.\n"
            "Hammer low/high check: every chosen price ≥ signal low (BUY) / ≤ signal high (SELL).\n"
            "Chain: BUY prices fall step by step toward the signal (lower and lower); SELL prices "
            "rise (higher and higher). Equal is fine; a wrong-way step is a violation.\n"
            "  wrong-way steps allowed = violations that still pass (0 = strict)\n"
            "  last K strict = the last K steps may not go the wrong way\n"
            "  min net move = BUY price(-N) − price(-1) / SELL price(-1) − price(-N) ≥ this price distance\n\n"
            "Example BUY, N=5, close, 1 wrong-way step allowed, min net move 3:\n"
            "  closes 4340, 4338, 4339, 4334, 4331 → one wrong-way step (4338→4339) ≤ 1, "
            "net move 9 ≥ 3 → PASS. With 0 allowed → FAIL.\n"
            "N = 0: no prior-candle check (same as Standard). Rejected signals are listed in "
            "ignored_signals with the numbers."
        )

    def _wire_sl_mode_fields(self):
        """Enable buffer fields for candle SL; fixed distance for fixed-from-entry SL."""
        if getattr(self, "_sl_mode_wired", False):
            self._refresh_sl_mode_fields("classic")
            self._refresh_sl_mode_fields("inverted")
            return
        self._sl_mode_wired = True
        for mode_name, side in (("sl_mode", "classic"), ("inverted_sl_mode", "inverted")):
            combo = self.field_widgets.get(mode_name)
            if isinstance(combo, QComboBox):
                self._apply_stop_loss_combo_labels(mode_name)
                combo.currentTextChanged.connect(
                    lambda _t, s=side: self._refresh_sl_mode_fields(s)
                )
                combo.currentTextChanged.connect(self._redraw_candle_preview)
        for fname in ("sl_fixed_distance", "inverted_sl_fixed_distance"):
            w = self.field_widgets.get(fname)
            if isinstance(w, QLineEdit):
                w.textChanged.connect(self._redraw_candle_preview)
        self._refresh_sl_mode_fields("classic")
        self._refresh_sl_mode_fields("inverted")

    def _apply_stop_loss_combo_labels(self, field_name: str) -> None:
        labels = {
            logic.StopLossMode.CANDLE_EXTREME.value: "Signal candle low/high + buffer",
            logic.StopLossMode.FIXED_FROM_ENTRY.value: "Fixed distance from entry",
        }
        combo = self.field_widgets.get(field_name)
        if not isinstance(combo, QComboBox):
            return
        current = combo.currentData()
        if current is None:
            current = combo.currentText()
        combo.blockSignals(True)
        for i in range(combo.count()):
            val = combo.itemData(i)
            if val is None:
                val = combo.itemText(i)
            combo.setItemText(i, labels.get(str(val), str(val)))
        idx = combo.findData(current)
        if idx < 0 and current is not None:
            idx = combo.findData(str(current))
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def _sl_mode_is_fixed(self, widget_name: str) -> bool:
        combo = self.field_widgets.get(widget_name)
        if not isinstance(combo, QComboBox):
            return False
        raw = combo.currentData()
        if raw is None:
            raw = combo.currentText()
        return str(raw) == logic.StopLossMode.FIXED_FROM_ENTRY.value

    def _refresh_sl_mode_fields(self, side: str):
        if side == "classic":
            mode_name = "sl_mode"
            fixed_name = "sl_fixed_distance"
            buffer_names = ("buffer_mode", "sl_buffer_pct", "sl_buffer_flat", "actual_buffer")
        else:
            mode_name = "inverted_sl_mode"
            fixed_name = "inverted_sl_fixed_distance"
            buffer_names = ("inverted_buffer_mode", "inverted_sl_buffer_pct", "inverted_sl_buffer_flat",
                            "inverted_actual_buffer")
        fixed_on = self._sl_mode_is_fixed(mode_name)
        for name in buffer_names:
            widget = self.field_widgets.get(name)
            label = self.field_labels.get(name)
            if widget is not None:
                widget.setEnabled(not fixed_on)
            if label is not None:
                label.setEnabled(not fixed_on)
        widget = self.field_widgets.get(fixed_name)
        label = self.field_labels.get(fixed_name)
        if widget is not None:
            widget.setEnabled(fixed_on)
        if label is not None:
            label.setEnabled(fixed_on)

    def _refresh_side_body_fields_for_wick(self, side: str, wick_required: bool):
        """When wick is off, Body % is a max cap; tolerance rows are unused."""
        prefix = f"{side}_"
        pct_label = self.field_labels.get(f"{prefix}body_pct")
        if pct_label is not None:
            pct_label.setText(
                "Body % (target)" if wick_required else "Max body % (wick off)"
            )
        for name, _, _, _ in (
            BUY_CONTEXT_BODY_FIELDS if side == "buy" else SELL_CONTEXT_BODY_FIELDS
        ):
            if name.endswith("body_pct"):
                continue
            widget = self.field_widgets.get(name)
            label = self.field_labels.get(name)
            if widget is not None:
                widget.setEnabled(wick_required)
            if label is not None:
                label.setEnabled(wick_required)
        if wick_required:
            self._apply_one_symmetric_enabled(
                f"{prefix}body_tol_is_symmetric",
                f"{prefix}body_tol",
                f"{prefix}body_tol_lower",
                f"{prefix}body_tol_upper",
            )

    def _apply_one_symmetric_enabled(
        self, sym_name: str, tol_name: str, lo_name: str, hi_name: str,
    ) -> None:
        sym_widget = self.field_widgets.get(sym_name)
        if sym_widget is None:
            return
        symmetric = sym_widget.isChecked()
        tol_widget = self.field_widgets.get(tol_name)
        if tol_widget is not None:
            tol_widget.setEnabled(symmetric)
            label = self.field_labels.get(tol_name)
            if label is not None:
                label.setEnabled(symmetric)
        for widget_name in (lo_name, hi_name):
            widget = self.field_widgets.get(widget_name)
            if widget is not None:
                widget.setEnabled(not symmetric)
            label = self.field_labels.get(widget_name)
            if label is not None:
                label.setEnabled(not symmetric)

    def _make_field_tab(self, field_defs, *defaults_objs, live_preview=False) -> QWidget:
        """
        Builds one scrollable tab page containing all fields in
        field_defs, reading defaults from the given dataclass instances.
        """
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        grid = QGridLayout(inner)
        grid.setContentsMargins(16, 16, 16, 16)
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(12)

        columns_per_row = 3
        for pair_col in range(columns_per_row):
            grid.setColumnStretch(pair_col * 2 + 1, 1)
            grid.setColumnMinimumWidth(pair_col * 2, 170)

        default_sources = list(defaults_objs)

        row = 0
        col_pair = 0
        for name, label_text, ftype, choices in field_defs:
            default_val = default_value_for_field(name, default_sources)
            if isinstance(default_val, Enum):
                default_val = default_val.value
            if default_val is None:
                default_val = ""

            col_base = col_pair * 2
            help_text = FIELD_HELP.get(name, label_text)
            label = QLabel(label_text)
            label.setObjectName("fieldLabel")
            label.setWordWrap(True)
            label.setToolTip(help_text)
            grid.addWidget(label, row, col_base)
            self.field_labels[name] = label

            if ftype == FIELD_TYPE_TEXT:
                # Context-tab pullback: start at 35 so Hammer with candle 35% never
                # silently runs as a market entry (plain HWC forces 0 in its builder).
                if name == "entry_pullback_pct":
                    default_val = hammer_context_logic.DEFAULT_PULLBACK_PCT_35
                widget = QLineEdit(str(default_val))
                widget.setToolTip(help_text)
                if live_preview:
                    widget.textChanged.connect(self._redraw_candle_preview)
                grid.addWidget(widget, row, col_base + 1)
            elif ftype == FIELD_TYPE_CHECK:
                widget = QCheckBox()
                widget.setChecked(bool(default_val))
                widget.setToolTip(help_text)
                if live_preview:
                    widget.stateChanged.connect(self._redraw_candle_preview)
                grid.addWidget(widget, row, col_base + 1)
            elif ftype == FIELD_TYPE_DROPDOWN:
                widget = QComboBox()
                _populate_enum_combo(widget, choices, default_val)
                widget.setToolTip(help_text)
                if live_preview:
                    widget.currentTextChanged.connect(self._redraw_candle_preview)
                grid.addWidget(widget, row, col_base + 1)
            else:
                continue

            self.field_widgets[name] = widget

            col_pair += 1
            if col_pair >= columns_per_row:
                col_pair = 0
                row += 1

        if col_pair != 0:
            row += 1
        grid.setRowStretch(row, 1)
        scroll.setWidget(inner)
        return scroll

    def _add_fields_to_grid(
        self,
        grid: QGridLayout,
        field_defs,
        *defaults_objs,
        live_preview: bool = False,
        columns_per_row: int = 3,
    ) -> None:
        """Place labeled parameter widgets into an existing grid."""
        for pair_col in range(columns_per_row):
            grid.setColumnStretch(pair_col * 2 + 1, 1)
            grid.setColumnMinimumWidth(pair_col * 2, 140)

        default_sources = list(defaults_objs)
        row = 0
        col_pair = 0
        for name, label_text, ftype, choices in field_defs:
            default_val = default_value_for_field(name, default_sources)
            if isinstance(default_val, Enum):
                default_val = default_val.value
            if default_val is None:
                default_val = ""

            col_base = col_pair * 2
            help_text = FIELD_HELP.get(name, label_text)
            label = QLabel(label_text)
            label.setObjectName("fieldLabel")
            label.setWordWrap(True)
            label.setToolTip(help_text)
            grid.addWidget(label, row, col_base)
            self.field_labels[name] = label

            if ftype == FIELD_TYPE_TEXT:
                # Pullback field lives on the shared Context tab; show 35 as the
                # starting value so Hammer-with-candle-35% never starts at 0.
                display_val = default_val
                if name == "entry_pullback_pct":
                    display_val = hammer_context_logic.DEFAULT_PULLBACK_PCT_35
                widget = QLineEdit(str(display_val))
                widget.setToolTip(help_text)
                if live_preview:
                    widget.textChanged.connect(self._redraw_candle_preview)
                grid.addWidget(widget, row, col_base + 1)
            elif ftype == FIELD_TYPE_CHECK:
                widget = QCheckBox()
                widget.setChecked(bool(default_val))
                widget.setToolTip(help_text)
                if live_preview:
                    widget.stateChanged.connect(self._redraw_candle_preview)
                if name in INFO_ICON_FIELD_NAMES:
                    holder = QWidget()
                    hold_lay = QHBoxLayout(holder)
                    hold_lay.setContentsMargins(0, 0, 0, 0)
                    hold_lay.setSpacing(6)
                    hold_lay.addWidget(widget)
                    hold_lay.addWidget(self._make_info_icon(help_text))
                    grid.addWidget(holder, row, col_base + 1)
                else:
                    grid.addWidget(widget, row, col_base + 1)
            elif ftype == FIELD_TYPE_DROPDOWN:
                widget = QComboBox()
                _populate_enum_combo(widget, choices, default_val)
                widget.setToolTip(help_text)
                if live_preview:
                    widget.currentTextChanged.connect(self._redraw_candle_preview)
                grid.addWidget(widget, row, col_base + 1)
            else:
                continue

            self.field_widgets[name] = widget
            col_pair += 1
            if col_pair >= columns_per_row:
                col_pair = 0
                row += 1

    def _make_entry_exit_tab(self, defaults_strategy) -> QWidget:
        """Classic hammer settings in one box, inverted in another — not mixed in one grid."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)

        hint = self._make_info_icon(
            "Classic (long lower wick) and inverted (long upper wick) have their own entry and stop. "
            "HAMMER_HIGH on classic is the short-wick side; on inverted it is the long-wick tip.",
            label="How Entry / Exit works",
        )
        layout.addWidget(hint)

        classic_box = QGroupBox("Classic hammer")
        classic_grid = QGridLayout(classic_box)
        classic_grid.setContentsMargins(12, 16, 12, 12)
        classic_grid.setHorizontalSpacing(20)
        classic_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(classic_grid, CLASSIC_ENTRY_EXIT_FIELDS, defaults_strategy, live_preview=True)
        layout.addWidget(classic_box)

        inverted_box = QGroupBox("Inverted hammer")
        inverted_grid = QGridLayout(inverted_box)
        inverted_grid.setContentsMargins(12, 16, 12, 12)
        inverted_grid.setHorizontalSpacing(20)
        inverted_grid.setVerticalSpacing(10)
        self._add_fields_to_grid(inverted_grid, INVERTED_ENTRY_EXIT_FIELDS, defaults_strategy, live_preview=True)
        layout.addWidget(inverted_box)

        self._entry_exit_hint = hint
        self._entry_exit_classic_box = classic_box
        self._entry_exit_inverted_box = inverted_box
        layout.addStretch(1)
        scroll.setWidget(inner)
        return scroll

    def _make_run_settings_tab(self, defaults_backtest) -> QWidget:
        """Backtest run options + optional saved parameter sets (not required to run)."""
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(8, 8, 8, 8)

        preset_box = QGroupBox("Saved parameter sets (optional)")
        preset_layout = QVBoxLayout(preset_box)
        preset_layout.addWidget(self._make_info_icon(
            "You can backtest with any settings — no preset needed. "
            "After a run looks good, save the current parameters here to reload the same setup later "
            "(for example before live trading). Loading a preset replaces the form; it is never required.",
            label="About saved presets",
        ))

        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Saved:"))
        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(200)
        self.preset_combo.setToolTip(
            "Optional. Pick a saved file and click Load — or ignore and run backtests as usual."
        )
        preset_row.addWidget(self.preset_combo, 1)
        load_preset_btn = QPushButton("Load preset")
        load_preset_btn.setObjectName("secondaryButton")
        load_preset_btn.clicked.connect(self._load_selected_preset)
        save_preset_btn = QPushButton("Save")
        save_preset_btn.setObjectName("secondaryButton")
        save_preset_btn.setToolTip(
            "Save the settings on screen (all tabs) into the selected preset — no name to type. "
            "Shortcut: Ctrl+S. With no preset selected it asks for a name once."
        )
        save_preset_btn.clicked.connect(self._quick_save_preset)
        save_as_preset_btn = QPushButton("Save as new…")
        save_as_preset_btn.setObjectName("secondaryButton")
        save_as_preset_btn.setToolTip("Save the settings on screen as a new preset with its own name.")
        save_as_preset_btn.clicked.connect(self._save_preset_dialog)
        delete_preset_btn = QPushButton("Delete")
        delete_preset_btn.setObjectName("secondaryButton")
        delete_preset_btn.clicked.connect(self._delete_selected_preset)
        preset_row.addWidget(load_preset_btn)
        preset_row.addWidget(save_preset_btn)
        preset_row.addWidget(save_as_preset_btn)
        preset_row.addWidget(delete_preset_btn)
        preset_layout.addLayout(preset_row)
        layout.addWidget(preset_box)

        layout.addWidget(self._make_info_icon(
            "Backtest execution: pick which Live account’s history folder to use "
            "(data/<account>/SYMBOL/…), then symbol, date range, position sizing, "
            "overlap, commission/slippage. Signal rules come from the other tabs + Timeframes. "
            "Bold labels below = fields used by the current Position Sizing Mode.",
            label="How Run Settings works",
        ))

        data_acc_box = QGroupBox("History data (per Live account)")
        data_acc_layout = QVBoxLayout(data_acc_box)
        data_acc_row = QHBoxLayout()
        data_acc_row.addWidget(QLabel("Use data from:"))
        self.data_account_combo = QComboBox()
        self.data_account_combo.setToolTip(
            "Select a Live account to backtest its downloaded history "
            "(data/<account_slug>/SYMBOL/timeframe/). "
            "Choose Custom to keep whatever is in the Data Folder field."
        )
        self.data_account_combo.currentIndexChanged.connect(
            lambda *_: self._on_data_account_combo_changed(pick_symbol=True)
        )
        data_acc_row.addWidget(self.data_account_combo, 1)
        data_acc_layout.addLayout(data_acc_row)
        data_sym_row = QHBoxLayout()
        data_sym_row.addWidget(QLabel("Symbol:"))
        self.data_symbol_combo = QComboBox()
        self.data_symbol_combo.setToolTip(
            "Symbols fetched for the account above (with their timeframes). "
            "Fetch → same account adds more."
        )
        self.data_symbol_combo.activated.connect(self._on_data_symbol_chosen)
        data_sym_row.addWidget(self.data_symbol_combo, 1)
        data_acc_layout.addLayout(data_sym_row)
        self.data_account_path_label = QLabel("")
        self.data_account_path_label.setObjectName("sectionHint")
        self.data_account_path_label.setWordWrap(True)
        self.data_account_path_label.setTextFormat(Qt.RichText)
        data_acc_layout.addWidget(self.data_account_path_label)
        layout.addWidget(data_acc_box)
        QTimer.singleShot(0, self._refresh_data_account_combo)

        layout.addWidget(self._make_field_tab(BACKTEST_FIELDS, defaults_backtest), 1)
        sym_w = self.field_widgets.get("symbol")
        if isinstance(sym_w, QLineEdit):
            sym_w.textChanged.connect(self._refresh_data_symbol_combo)
        mk_w = self.field_widgets.get("market_data")
        if isinstance(mk_w, QComboBox):
            mk_w.currentIndexChanged.connect(self._refresh_data_symbol_combo)
        QTimer.singleShot(0, lambda: self._refresh_preset_combo(keep_selection=False))
        QTimer.singleShot(0, self._wire_sizing_mode_highlights)
        return wrap

    def _refresh_data_account_combo(self) -> None:
        combo = getattr(self, "data_account_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Custom / legacy Data Folder", "")
        desk = getattr(self, "_live_desk", None)
        preferred = ""
        try:
            preferred = str(self._settings.value("backtest/data_account_id", "", type=str) or "")
        except Exception:
            preferred = ""
        select_idx = 0
        for i, acc in enumerate(list(getattr(desk, "accounts", None) or [])):
            slug = acc.data_slug()
            path = os.path.join(DEFAULT_DATA_DIR, slug)
            combo.addItem(f"{acc.name} → data/{slug}", acc.id)
            if acc.id == preferred:
                select_idx = i + 1  # +1 for Custom row
            elif not preferred:
                # Prefer matching current data_root text
                root_w = self.field_widgets.get("data_root")
                if isinstance(root_w, QLineEdit):
                    cur = os.path.normpath(root_w.text().strip())
                    if cur and os.path.normpath(path) == cur:
                        select_idx = i + 1
        combo.setCurrentIndex(select_idx)
        combo.blockSignals(False)
        self._on_data_account_combo_changed()

    def _selected_data_account(self):
        """Live account picked under Run Settings → Use data from (None = Custom / legacy folder)."""
        combo = getattr(self, "data_account_combo", None)
        desk = getattr(self, "_live_desk", None)
        if combo is None or desk is None or not combo.currentData():
            return None
        return desk.account_by_id(str(combo.currentData()))

    def _account_data_inventory(self, acc) -> Tuple[str, List[dict], List[dict]]:
        """(folder, symbols with CSVs, Live slots whose symbol/timeframe has none) for acc or the Data Folder."""
        if acc is not None:
            root = os.path.normpath(os.path.join(DEFAULT_DATA_DIR, acc.data_slug()))
            desk = getattr(self, "_live_desk", None)
            slots = desk.slots_for_account(acc.id) if desk is not None else []
            wanted = [(s.name, s.symbol, _folder_for_logic_label(s.timeframe)) for s in slots]
        else:
            root_w = self.field_widgets.get("data_root")
            raw = root_w.text().strip() if isinstance(root_w, QLineEdit) else ""
            root = backtest._data_parent_root(backtest.resolve_data_root(raw or DEFAULT_DATA_DIR, anchor_dir=APP_DIR))
            wanted = []
        inventory = data_paths.symbols_with_data(root)
        return root, inventory, data_paths.missing_for_slots(inventory, wanted)

    def _account_data_summary_lines(self, acc) -> List[str]:
        """Plain-text lines: what this account's folder holds and what its Live slots still need."""
        root, inventory, missing = self._account_data_inventory(acc)
        shown = f"data/{acc.data_slug()}" if acc is not None else root
        lines = [f"Folder: {shown}"]
        if inventory:
            parts = []
            for e in inventory:
                label = e["symbol"] if e["market"] == "spot" else f"futures/{e['symbol']}"
                tfs = ", ".join(sorted(e["timeframes"], key=_timeframe_sort_key))
                when = f", last fetch {e['updated'].replace('T', ' ')[:16]}" if e["updated"] else ""
                parts.append(f"{label} ({tfs}{when})")
            lines.append("Fetched: " + " · ".join(parts))
        else:
            lines.append("Fetched: nothing yet — Fetch with this account first.")
        if missing:
            lines.append("Not fetched yet (Live slots): " + " · ".join(
                f"{m['symbol']} {m['timeframe']} (slot '{m['slot']}')" for m in missing
            ))
        for e in inventory:
            for other in e["also_in"]:
                lines.append(
                    f"Second copy of {e['symbol']}: {os.path.relpath(other, root)} — "
                    f"the backtest reads {os.path.relpath(e['symbol_dir'], root)}."
                )
        return lines

    def _on_data_account_combo_changed(self, *_args, pick_symbol: bool = False) -> None:
        """Point Data Folder at the picked account; pick_symbol (user changed account) also
        switches Symbol to one this account has when the current one was never fetched here."""
        combo = getattr(self, "data_account_combo", None)
        if combo is None or combo.count() == 0:
            return
        acc = self._selected_data_account()
        desk = getattr(self, "_live_desk", None)
        root_w = self.field_widgets.get("data_root")
        sym_w = self.field_widgets.get("symbol")
        for w in (root_w, sym_w):
            if isinstance(w, QLineEdit):
                w.setReadOnly(acc is not None)
        try:
            self._settings.setValue("backtest/data_account_id", acc.id if acc is not None else "")
        except Exception:
            pass
        if acc is not None:
            path = os.path.normpath(os.path.join(DEFAULT_DATA_DIR, acc.data_slug()))
            os.makedirs(path, exist_ok=True)
            if isinstance(root_w, QLineEdit):
                root_w.setText(path)
            if pick_symbol and isinstance(sym_w, QLineEdit):
                _root, inventory, _missing = self._account_data_inventory(acc)
                cur = data_paths.symbol_key(sym_w.text())
                if inventory and not any(data_paths.symbol_key(e["symbol"]) == cur for e in inventory):
                    self._set_data_symbol(inventory[0]["symbol"], inventory[0]["market"])
        self._refresh_data_symbol_combo()
        if not hasattr(self, "data_account_path_label"):
            return
        text = "<br>".join(html_escape(line) for line in self._account_data_summary_lines(acc))
        if acc is None:
            text += "<br>Custom folder: the Data Folder and Symbol fields below are used as typed."
        conflict = desk.data_folder_conflict(acc.id) if (acc is not None and desk is not None) else ""
        if conflict:
            text += f"<br><span style='color:#C5221F'><b>Shared folder:</b> {html_escape(conflict)}</span>"
        self.data_account_path_label.setText(text)

    def _set_data_symbol(self, symbol: str, market: str) -> None:
        sym_w = self.field_widgets.get("symbol")
        mk_w = self.field_widgets.get("market_data")
        self._data_symbol_refreshing = True
        try:
            if isinstance(sym_w, QLineEdit):
                sym_w.setText(symbol)
            if isinstance(mk_w, QComboBox) and str(mk_w.currentData() or "") != "both":
                self._set_field_widget_value("market_data", market)
        finally:
            self._data_symbol_refreshing = False

    def _on_data_symbol_chosen(self, index: int) -> None:
        data = self.data_symbol_combo.itemData(index)
        if not data:
            return
        self._set_data_symbol(*data)
        self._refresh_data_symbol_combo()

    def _refresh_data_symbol_combo(self, *_args) -> None:
        """Symbol picker = symbols with CSVs in the Run Settings account (or Data Folder)."""
        combo = getattr(self, "data_symbol_combo", None)
        if combo is None or not _qt_widget_valid(combo) or getattr(self, "_data_symbol_refreshing", False):
            return
        acc = self._selected_data_account()
        _root, inventory, missing = self._account_data_inventory(acc)
        sym_w = self.field_widgets.get("symbol")
        mk_w = self.field_widgets.get("market_data")
        cur_sym = sym_w.text().strip() if isinstance(sym_w, QLineEdit) else ""
        cur_mk = str(mk_w.currentData() or "spot") if isinstance(mk_w, QComboBox) else "spot"
        combo.blockSignals(True)
        combo.clear()
        select = -1
        for e in inventory:
            label = e["symbol"] if e["market"] == "spot" else f"futures/{e['symbol']}"
            tfs = ", ".join(sorted(e["timeframes"], key=_timeframe_sort_key))
            combo.addItem(f"{label} — {tfs}", (e["symbol"], e["market"]))
            same = data_paths.symbol_key(e["symbol"]) == data_paths.symbol_key(cur_sym)
            if select < 0 and same and cur_mk in (e["market"], "both"):
                select = combo.count() - 1
        not_fetched = sorted({m["symbol"] for m in missing if m["reason"] == "symbol not fetched"})
        for sym in not_fetched:
            combo.addItem(f"{sym} — not fetched yet (used by a Live slot)", None)
            combo.model().item(combo.count() - 1).setEnabled(False)
        if select < 0 and cur_sym:
            where = "this account" if acc is not None else "this folder"
            combo.insertItem(0, f"{cur_sym} — no data in {where}", None)
            select = 0
        if combo.count() == 0:
            combo.addItem("No symbols fetched yet — use Fetch", None)
        combo.setCurrentIndex(max(select, 0))
        combo.blockSignals(False)

    def _sync_data_account_combo_from_root(self, write_root: str) -> None:
        """After Fetch, select the matching account in Run Settings if possible."""
        combo = getattr(self, "data_account_combo", None)
        desk = getattr(self, "_live_desk", None)
        if combo is None or desk is None or not write_root:
            return
        target = os.path.normpath(write_root)
        for i in range(combo.count()):
            acc_id = combo.itemData(i)
            if not acc_id:
                continue
            acc = desk.account_by_id(str(acc_id))
            if acc is None:
                continue
            path = os.path.normpath(os.path.join(DEFAULT_DATA_DIR, acc.data_slug()))
            if path == target:
                combo.blockSignals(True)
                combo.setCurrentIndex(i)
                combo.blockSignals(False)
                try:
                    self._settings.setValue("backtest/data_account_id", acc.id)
                except Exception:
                    pass
                self._on_data_account_combo_changed()
                return

    def _wire_sizing_mode_highlights(self):
        combo = self.field_widgets.get("position_sizing_mode")
        if isinstance(combo, QComboBox):
            combo.currentTextChanged.connect(lambda _t: self._refresh_sizing_field_highlights())
        self._refresh_sizing_field_highlights()

    def _refresh_sizing_field_highlights(self):
        """Bold labels for sizing fields that apply to the selected mode (all fields stay editable)."""
        normal = "font-weight: normal; color: #3C4043; background-color: transparent;"
        active = "font-weight: bold; color: #137333; background-color: transparent;"
        mode_raw = ""
        combo = self.field_widgets.get("position_sizing_mode")
        if isinstance(combo, QComboBox):
            mode_raw = combo.currentText() or ""
        active_names = set(SIZING_MODE_ACTIVE_FIELDS.get(mode_raw, []))
        backtest_names = {n for n, _, _, _ in BACKTEST_FIELDS}
        for name, label in self.field_labels.items():
            if name not in backtest_names:
                continue
            if label is None:
                continue
            label.setStyleSheet(active if name in active_names else normal)

    def _collect_preset_backtest_settings(self) -> Dict[str, Any]:
        """Snapshot Run Settings for preset JSON (client can compare sizing setups)."""
        out: Dict[str, Any] = {}
        for name, _, ftype, _ in BACKTEST_FIELDS:
            widget = self.field_widgets.get(name)
            if widget is None:
                continue
            val = self._widget_value(widget)
            if ftype == FIELD_TYPE_CHECK:
                out[name] = bool(val)
            else:
                out[name] = "" if val is None else str(val)
        mode = str(out.get("position_sizing_mode", "FIXED_RISK_USD"))
        if mode == "FIXED_UNITS":
            out["plain_english"] = f"Backtest sizes each trade at {out.get('position_size', '?')} units/lots."
        elif mode == "PERCENT_OF_EQUITY":
            out["plain_english"] = (
                f"Backtest risks {out.get('risk_pct_of_equity', '?')}% of equity per trade "
                f"(start ${out.get('starting_capital', '?')}, cap {out.get('max_equity_multiple', '?')}×)."
            )
        else:
            out["plain_english"] = (
                f"Backtest risks ${out.get('fixed_risk_usd', '?')} per trade (fixed $ risk mode)."
            )
        out["applies_to"] = "backtest_only — live uses Live panel lot size"
        return out

    def _make_combined_timeframes_tab(
        self,
        defaults_strategy,
        defaults_context,
        defaults_doji_strategy,
    ) -> QWidget:
        """RR / max SL per timeframe, risk-limit toggles, and include-in-run checkboxes."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(14, 14, 14, 14)

        layout.addWidget(self._make_info_icon(
            "Set reward:risk and max stop-loss per timeframe, choose which folders to include in a run, "
            "and use the risk toggles below to skip trades that exceed max SL or have invalid entry/SL.",
            label="How Timeframes works",
        ))

        risk_box = QGroupBox("Signal risk filters")
        risk_box.setObjectName("fieldGroup")
        risk_grid = QGridLayout(risk_box)
        risk_grid.setContentsMargins(12, 10, 12, 10)
        risk_grid.setHorizontalSpacing(24)
        risk_grid.setVerticalSpacing(8)
        self._add_fields_to_grid(
            risk_grid,
            RISK_CONTROL_FIELDS,
            defaults_strategy,
            defaults_context,
            defaults_doji_strategy,
            columns_per_row=2,
        )
        layout.addWidget(risk_box)

        session_box = QGroupBox("When to take trades")
        session_box.setObjectName("fieldGroup")
        session_layout = QVBoxLayout(session_box)
        session_layout.addWidget(self._make_info_icon(
            "Choose one: trading sessions, or Indian time hours. "
            "IST converts IC Markets server time automatically (GMT+2 winter / GMT+3 summer). "
            "Same setting is used for backtest and live.",
            label="When to take trades",
        ))

        self.time_filter_mode_group = QButtonGroup(self)
        self.time_filter_mode_sessions = QRadioButton("Trading sessions (Asian / London / US)")
        self.time_filter_mode_sessions.setChecked(True)
        self.time_filter_mode_sessions.setToolTip(
            "Keep only entries in the sessions you tick (broker/CSV clock)."
        )
        self.time_filter_mode_ist = QRadioButton("Indian time (IST)")
        self.time_filter_mode_ist.setToolTip(
            "Keep only entries between From and To on the Indian clock."
        )
        self.time_filter_mode_group.addButton(self.time_filter_mode_sessions, 0)
        self.time_filter_mode_group.addButton(self.time_filter_mode_ist, 1)
        session_layout.addWidget(self.time_filter_mode_sessions)

        self.session_checks_row = QWidget()
        session_row = QHBoxLayout(self.session_checks_row)
        session_row.setContentsMargins(24, 0, 0, 8)
        session_row.setSpacing(24)
        for sess_name in sessions.SESSION_ORDER:
            win = sessions.SESSION_WINDOWS[sessions.SESSION_ORDER.index(sess_name)]
            cb = QCheckBox(sess_name)
            cb.setChecked(True)
            cb.setToolTip(f"{sess_name}: {win[1]}–{win[2]} on IC Markets server clock")
            self.session_enabled_widgets[sess_name] = cb
            session_row.addWidget(cb)
        session_row.addStretch()
        session_layout.addWidget(self.session_checks_row)

        session_layout.addWidget(self.time_filter_mode_ist)
        self.ist_filter_row = QWidget()
        ist_row = QHBoxLayout(self.ist_filter_row)
        ist_row.setContentsMargins(24, 0, 0, 0)
        ist_row.setSpacing(8)
        ist_row.addWidget(QLabel("From"))
        self.ist_time_start_edit = QLineEdit("09:15")
        self.ist_time_start_edit.setPlaceholderText("HH:MM")
        self.ist_time_start_edit.setMaximumWidth(70)
        self.ist_time_start_edit.setToolTip("Indian Standard Time start")
        ist_row.addWidget(self.ist_time_start_edit)
        ist_row.addWidget(QLabel("to"))
        self.ist_time_end_edit = QLineEdit("15:30")
        self.ist_time_end_edit.setPlaceholderText("HH:MM")
        self.ist_time_end_edit.setMaximumWidth(70)
        self.ist_time_end_edit.setToolTip("Indian Standard Time end")
        ist_row.addWidget(self.ist_time_end_edit)
        ist_row.addWidget(QLabel("IST"))
        ist_row.addStretch()
        session_layout.addWidget(self.ist_filter_row)

        # Keep old attribute names as no-ops / aliases so presets don't crash
        self.session_clock_combo = None
        self.broker_offset_combo = None
        self.ist_time_filter_cb = None
        self.broker_summer_cb = None

        self.time_filter_mode_sessions.toggled.connect(self._sync_time_filter_mode_ui)
        self.time_filter_mode_ist.toggled.connect(self._sync_time_filter_mode_ui)
        self._sync_time_filter_mode_ui()
        layout.addWidget(session_box)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Timeframe list:"))
        self.tf_mode_standard_btn = QPushButton("Standard")
        self.tf_mode_custom_btn = QPushButton("Custom")
        for btn, side in (
            (self.tf_mode_standard_btn, "left"),
            (self.tf_mode_custom_btn, "right"),
        ):
            btn.setCheckable(True)
            btn.setObjectName("tfModeToggle")
            btn.setProperty("side", side)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.tf_mode_standard_btn.setChecked(True)
        self.tf_mode_standard_btn.clicked.connect(lambda: self._set_tf_list_mode("standard"))
        self.tf_mode_custom_btn.clicked.connect(lambda: self._set_tf_list_mode("custom"))
        mode_row.addWidget(self.tf_mode_standard_btn)
        mode_row.addWidget(self.tf_mode_custom_btn)
        mode_row.addStretch()
        layout.addLayout(mode_row)
        layout.addWidget(self._make_info_icon(
            "Standard = broker/MT5 folders (1h…1m). "
            "Custom = N-minute bars built from your 1min CSVs "
            "(Fetch → Convert from 1-minute data), e.g. 4min / 12min.",
            label="Standard vs Custom",
        ))

        self.tf_tables_stack = QStackedWidget()
        self.standard_tf_table = self._build_standard_timeframe_table()
        self.tf_tables_stack.addWidget(self.standard_tf_table)
        custom_page = QWidget()
        custom_page_layout = QVBoxLayout(custom_page)
        custom_page_layout.setContentsMargins(0, 0, 0, 0)
        self.custom_tf_table = self._build_custom_timeframe_table()
        custom_page_layout.addWidget(self.custom_tf_table)
        add_row = QHBoxLayout()
        add_row.addWidget(QLabel("Add minutes"))
        self.custom_tf_add_spin = QSpinBox()
        self.custom_tf_add_spin.setRange(2, 240)
        self.custom_tf_add_spin.setValue(7)
        self.custom_tf_add_spin.setToolTip("Any N ≥ 2; bars are aggregated from 1min wall-clock buckets.")
        add_row.addWidget(self.custom_tf_add_spin)
        add_btn = QPushButton("Add to list")
        add_btn.setObjectName("secondaryButton")
        add_btn.clicked.connect(self._add_custom_timeframe_row)
        add_row.addWidget(add_btn)
        add_row.addStretch()
        custom_page_layout.addLayout(add_row)
        self.tf_tables_stack.addWidget(custom_page)
        layout.addWidget(self.tf_tables_stack)
        layout.addStretch()
        scroll.setWidget(inner)
        return scroll

    def _build_standard_timeframe_table(self) -> QTableWidget:
        table = QTableWidget(len(TIMEFRAME_LABELS), 5)
        table.setHorizontalHeaderLabels(["Include", "Timeframe", "RR Multiple", "Max SL ($)", "Min SL ($)"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        _configure_table_widget_mac(table)

        defaults = logic.DEFAULT_TIMEFRAME_SETTINGS
        for i, tf in enumerate(TIMEFRAME_LABELS):
            table.setRowHeight(i, 44)
            folder = TIMEFRAME_TO_FOLDER[tf]

            include_wrap = QWidget()
            include_layout = QHBoxLayout(include_wrap)
            include_layout.setContentsMargins(0, 0, 0, 0)
            include_layout.setAlignment(Qt.AlignCenter)
            default_checked = folder != "1min"
            include_cb = QCheckBox()
            include_cb.setChecked(default_checked)
            if folder == "1min":
                include_cb.setToolTip("1-minute data is large — opt in only if you need it.")
            include_layout.addWidget(include_cb)
            table.setCellWidget(i, 0, include_wrap)
            self.timeframe_enabled_widgets[folder] = include_cb

            tf_item = QTableWidgetItem(tf if tf != "1m" else "1m (slow)")
            tf_item.setFlags(tf_item.flags() & ~Qt.ItemIsEditable)
            tf_item.setTextAlignment(Qt.AlignCenter)
            table.setItem(i, 1, tf_item)

            rr_edit = QLineEdit(f"{defaults[tf].rr_multiple:.1f}")
            rr_edit.setObjectName("tableNumberInput")
            rr_edit.setAlignment(Qt.AlignCenter)
            rr_edit.setToolTip(f"Reward:risk for {tf} — profit target = this × stop distance.")
            rr_edit.textChanged.connect(self._redraw_candle_preview)

            sl_edit = QLineEdit(f"{defaults[tf].max_sl_usd:g}")
            sl_edit.setObjectName("tableNumberInput")
            sl_edit.setAlignment(Qt.AlignCenter)
            sl_edit.setToolTip(f"Maximum $ stop-loss distance allowed on {tf}; wider signals are skipped.")
            sl_edit.textChanged.connect(self._redraw_candle_preview)
            min_edit = self._min_sl_edit(tf, defaults[tf].min_sl_usd)

            table.setCellWidget(i, 2, rr_edit)
            table.setCellWidget(i, 3, sl_edit)
            table.setCellWidget(i, 4, min_edit)
            self.timeframe_widgets[tf] = {"rr": rr_edit, "sl": sl_edit, "min_sl": min_edit}
            self._attach_timeframe_checks(tf, folder, rr_edit, sl_edit, min_edit)

        table.setMinimumHeight(340)
        return table

    def _build_custom_timeframe_table(self) -> QTableWidget:
        table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels(["Include", "Timeframe", "RR Multiple", "Max SL ($)", "Min SL ($)"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        _configure_table_widget_mac(table)
        table.setMinimumHeight(280)
        for mins in CUSTOM_TIMEFRAME_MINUTES:
            self._append_custom_timeframe_row(table, mins, checked=(mins in (4, 12)))
        return table

    def _append_custom_timeframe_row(
        self,
        table: QTableWidget,
        minutes: int,
        *,
        checked: bool = True,
        rr: Optional[float] = None,
        sl: Optional[float] = None,
        min_sl: Optional[float] = None,
    ) -> None:
        from candle_resample import folder_for_minutes, logic_label_for_minutes

        mins = int(minutes)
        if mins < 2:
            return
        folder = folder_for_minutes(mins)
        label = logic_label_for_minutes(mins)
        if folder in self.custom_timeframe_enabled_widgets:
            return

        defaults = _default_custom_tf_setting(mins)
        row = table.rowCount()
        table.insertRow(row)
        table.setRowHeight(row, 44)

        include_wrap = QWidget()
        include_layout = QHBoxLayout(include_wrap)
        include_layout.setContentsMargins(0, 0, 0, 0)
        include_layout.setAlignment(Qt.AlignCenter)
        include_cb = QCheckBox()
        include_cb.setChecked(checked)
        include_cb.setToolTip(
            f"Include {folder} folder in the backtest "
            f"(build it via Fetch → Convert from 1-minute data)."
        )
        include_layout.addWidget(include_cb)
        table.setCellWidget(row, 0, include_wrap)
        self.custom_timeframe_enabled_widgets[folder] = include_cb

        tf_item = QTableWidgetItem(f"{label} ({folder})")
        tf_item.setFlags(tf_item.flags() & ~Qt.ItemIsEditable)
        tf_item.setTextAlignment(Qt.AlignCenter)
        table.setItem(row, 1, tf_item)

        rr_val = defaults.rr_multiple if rr is None else float(rr)
        sl_val = defaults.max_sl_usd if sl is None else float(sl)
        rr_edit = QLineEdit(f"{rr_val:.1f}")
        rr_edit.setObjectName("tableNumberInput")
        rr_edit.setAlignment(Qt.AlignCenter)
        rr_edit.setToolTip(f"Reward:risk for custom {label}.")
        rr_edit.textChanged.connect(self._redraw_candle_preview)

        sl_edit = QLineEdit(f"{sl_val:g}")
        sl_edit.setObjectName("tableNumberInput")
        sl_edit.setAlignment(Qt.AlignCenter)
        sl_edit.setToolTip(f"Maximum $ stop-loss for custom {label}.")
        sl_edit.textChanged.connect(self._redraw_candle_preview)
        min_edit = self._min_sl_edit(label, defaults.min_sl_usd if min_sl is None else float(min_sl))

        table.setCellWidget(row, 2, rr_edit)
        table.setCellWidget(row, 3, sl_edit)
        table.setCellWidget(row, 4, min_edit)
        self.custom_timeframe_widgets[label] = {"rr": rr_edit, "sl": sl_edit, "min_sl": min_edit}
        self._attach_timeframe_checks(label, folder, rr_edit, sl_edit, min_edit)

    def _min_sl_edit(self, tf: str, value: float) -> QLineEdit:
        edit = QLineEdit(f"{float(value or 0.0):g}")
        edit.setObjectName("tableNumberInput")
        edit.setAlignment(Qt.AlignCenter)
        edit.setToolTip(
            f"Minimum $ stop-loss distance on {tf}; tighter signals are skipped. "
            "0 = no minimum. Uses the Enable Risk Limit switch, like Max SL."
        )
        return edit

    def _attach_timeframe_checks(self, tf: str, folder: str, rr_edit: QLineEdit, sl_edit: QLineEdit,
                                 min_edit: Optional[QLineEdit] = None) -> None:
        check = lambda text: field_checks.number_problem(text, positive=True)  # noqa: E731
        self._attach_field_check(rr_edit, check, label=f"{tf} RR Multiple", folder=folder)
        self._attach_field_check(sl_edit, check, label=f"{tf} Max SL ($)", folder=folder)
        if min_edit is not None:
            def min_check(text: str) -> str:
                problem = field_checks.number_problem(text)
                if problem:
                    return problem
                try:
                    if float(text) > float(sl_edit.text()):
                        return "Min SL is above Max SL — every signal on this timeframe would be skipped."
                except ValueError:
                    pass
                return ""

            self._attach_field_check(min_edit, min_check, label=f"{tf} Min SL ($)", folder=folder)
            sl_edit.textChanged.connect(lambda _t, w=min_edit: self._show_field_check(w, live=True))

    def _add_custom_timeframe_row(self):
        mins = int(self.custom_tf_add_spin.value()) if hasattr(self, "custom_tf_add_spin") else 0
        if mins < 2:
            return
        from candle_resample import folder_for_minutes

        folder = folder_for_minutes(mins)
        if folder in self.custom_timeframe_enabled_widgets:
            QMessageBox.information(self, "Custom timeframe", f"{folder} is already in the list.")
            return
        if folder in TIMEFRAME_TO_FOLDER.values():
            QMessageBox.information(
                self,
                "Custom timeframe",
                f"{folder} is a Standard timeframe — switch to Standard to use it.",
            )
            return
        self._append_custom_timeframe_row(self.custom_tf_table, mins, checked=True)

    def _set_tf_list_mode(self, mode: str):
        mode = "custom" if mode == "custom" else "standard"
        self._tf_list_mode = mode
        if hasattr(self, "tf_mode_standard_btn"):
            self.tf_mode_standard_btn.setChecked(mode == "standard")
            self.tf_mode_custom_btn.setChecked(mode == "custom")
        if hasattr(self, "tf_tables_stack"):
            self.tf_tables_stack.setCurrentIndex(1 if mode == "custom" else 0)
        self._redraw_candle_preview()

    def _selected_timeframe_folders(self) -> List[str]:
        if getattr(self, "_tf_list_mode", "standard") == "custom":
            return [
                folder for folder, cb in self.custom_timeframe_enabled_widgets.items()
                if cb.isChecked()
            ]
        return [
            folder for folder, cb in self.timeframe_enabled_widgets.items()
            if cb.isChecked()
        ]

    def _collect_timeframe_settings_from_ui(self) -> Dict[str, logic.TimeframeSetting]:
        """RR/SL for every Standard + Custom row currently on the Timeframes tab."""
        out: Dict[str, logic.TimeframeSetting] = {
            tf: logic.TimeframeSetting(
                rr_multiple=s.rr_multiple, max_sl_usd=s.max_sl_usd, min_sl_usd=s.min_sl_usd,
            )
            for tf, s in logic.DEFAULT_TIMEFRAME_SETTINGS.items()
        }
        for store in (self.timeframe_widgets, self.custom_timeframe_widgets):
            for tf, tw in store.items():
                try:
                    rr = float(tw["rr"].text())
                    sl = float(tw["sl"].text())
                except (ValueError, AttributeError, KeyError, TypeError):
                    defaults_tf = logic.DEFAULT_TIMEFRAME_SETTINGS.get(tf)
                    if defaults_tf is not None:
                        rr, sl = defaults_tf.rr_multiple, defaults_tf.max_sl_usd
                    else:
                        rr, sl = 2.0, 12.0
                try:
                    min_sl = max(0.0, float(tw["min_sl"].text()))
                except (ValueError, AttributeError, KeyError, TypeError):
                    min_sl = 0.0
                out[tf] = logic.TimeframeSetting(rr_multiple=rr, max_sl_usd=sl, min_sl_usd=min_sl)
        return out

    # ------------------------------------------------------------------
    # PREVIEW PANEL: split into two horizontal sub-tabs -- "Signal Shape"
    # (the raw candle + tolerance range) and "Pattern In Context" (the
    # per-timeframe trade-idea charts). Splitting it this way means
    # neither tab has to stack three big sections on top of each other,
    # so the panel fits comfortably without constant scrolling, and it
    # mirrors the same horizontal-tab pattern already used for Parameters.
    # ------------------------------------------------------------------
    def _build_preview_panel(self) -> QWidget:
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(10, 10, 10, 10)

        self._preview_trade_side = "BUY"
        self._preview_hammer_shape = "CLASSIC"
        layout.addWidget(self._build_preview_toolbar())

        sub_tabs = QTabWidget()
        layout.addWidget(sub_tabs, 1)

        sub_tabs.addTab(self._build_signal_shape_tab(), "Signal Shape")
        sub_tabs.addTab(self._build_pattern_context_tab(), "Pattern In Context")

        # Scroll wrapper: without it the one-line toolbar (BUY/SELL +
        # Classic/Inverted buttons) forces a ~714px minimum width and the
        # panel divider refuses to move — panels must always be resizable.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(wrap)
        return scroll

    def _sync_time_filter_mode_ui(self) -> None:
        """Show only the controls for the selected filter mode."""
        use_ist = bool(
            getattr(self, "time_filter_mode_ist", None)
            and self.time_filter_mode_ist.isChecked()
        )
        if hasattr(self, "session_checks_row"):
            self.session_checks_row.setEnabled(not use_ist)
            self.session_checks_row.setVisible(True)
        if hasattr(self, "ist_filter_row"):
            self.ist_filter_row.setEnabled(use_ist)
            self.ist_filter_row.setVisible(True)

    def _time_filter_mode(self) -> str:
        if getattr(self, "time_filter_mode_ist", None) and self.time_filter_mode_ist.isChecked():
            return "ist"
        return "sessions"

    def _collect_time_filter_kwargs(self) -> Dict[str, Any]:
        """
        Map the simple two-option UI onto backtest/live filter fields.
        Mode 'sessions' → Asian/London/US on broker clock.
        Mode 'ist' → IST start/end window only (IC Markets → IST auto by bar date).
        """
        mode = self._time_filter_mode()
        start = (
            self.ist_time_start_edit.text().strip()
            if hasattr(self, "ist_time_start_edit") else "09:15"
        ) or "09:15"
        end = (
            self.ist_time_end_edit.text().strip()
            if hasattr(self, "ist_time_end_edit") else "15:30"
        ) or "15:30"

        if mode == "ist":
            return {
                "sessions_enabled": list(sessions.SESSION_ORDER),
                "session_clock": sessions.CLOCK_BROKER,
                "broker_utc_offset_hours": None,  # auto IC Markets GMT+2/GMT+3 per bar
                "ist_time_filter_enabled": True,
                "ist_time_start": start,
                "ist_time_end": end,
                "time_filter_mode": "ist",
            }

        enabled = [
            name for name in sessions.SESSION_ORDER
            if self.session_enabled_widgets.get(name)
            and self.session_enabled_widgets[name].isChecked()
        ]
        return {
            "sessions_enabled": enabled,
            "session_clock": sessions.CLOCK_BROKER,
            "broker_utc_offset_hours": None,
            "ist_time_filter_enabled": False,
            "ist_time_start": start,
            "ist_time_end": end,
            "time_filter_mode": "sessions",
        }

    def _build_preview_toolbar(self) -> QWidget:
        """BUY vs SELL and classic vs inverted preview toggles (hammer + context charts)."""
        outer = QWidget()
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(0, 0, 0, 6)
        outer_layout.setSpacing(6)

        self.preview_toolbar_intro = self._make_info_icon(
            "Use the toggles to preview how a valid signal looks for a BUY vs SELL and "
            "for classic (long lower wick) vs inverted (long upper wick). "
            "This mirrors logic.py: shape first, then candle color → direction from Parameters → Direction.",
            label="How Pattern Preview works",
        )
        outer_layout.addWidget(self.preview_toolbar_intro)

        row = QHBoxLayout()
        row.addWidget(QLabel("Preview trade:"))
        self.preview_side_buy_btn = QPushButton("BUY (green)")
        self.preview_side_sell_btn = QPushButton("SELL (red)")
        for btn in (self.preview_side_buy_btn, self.preview_side_sell_btn):
            btn.setCheckable(True)
            btn.setObjectName("previewSideToggle")
        self.preview_side_buy_btn.setChecked(True)
        self.preview_side_buy_btn.clicked.connect(lambda: self._set_preview_trade_side("BUY"))
        self.preview_side_sell_btn.clicked.connect(lambda: self._set_preview_trade_side("SELL"))
        row.addWidget(self.preview_side_buy_btn)
        row.addWidget(self.preview_side_sell_btn)

        row.addSpacing(16)
        self.preview_hammer_shape_row = QWidget()
        shape_row = QHBoxLayout(self.preview_hammer_shape_row)
        shape_row.setContentsMargins(0, 0, 0, 0)
        shape_row.addWidget(QLabel("Preview shape:"))
        self.preview_shape_classic_btn = QPushButton("Classic hammer")
        self.preview_shape_inverted_btn = QPushButton("Inverted hammer")
        for btn in (self.preview_shape_classic_btn, self.preview_shape_inverted_btn):
            btn.setCheckable(True)
            btn.setObjectName("previewSideToggle")
        self.preview_shape_classic_btn.setChecked(True)
        self.preview_shape_classic_btn.clicked.connect(lambda: self._set_preview_hammer_shape("CLASSIC"))
        self.preview_shape_inverted_btn.clicked.connect(lambda: self._set_preview_hammer_shape("INVERTED"))
        shape_row.addWidget(self.preview_shape_classic_btn)
        shape_row.addWidget(self.preview_shape_inverted_btn)
        row.addWidget(self.preview_hammer_shape_row)
        row.addStretch()
        outer_layout.addLayout(row)

        self.preview_summary_label = QLabel("")
        self.preview_summary_label.setWordWrap(True)
        self.preview_summary_label.setObjectName("previewSummary")
        outer_layout.addWidget(self.preview_summary_label)

        self._sync_preview_toolbar_for_pattern()
        return outer

    def _sync_preview_toolbar_for_pattern(self):
        """Hammer vs Doji: show the right preview controls and refresh summary."""
        if not hasattr(self, "preview_toolbar_intro"):
            return
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else "Hammer"
        is_doji = pattern == "Doji"
        if hasattr(self, "preview_hammer_shape_row"):
            self.preview_hammer_shape_row.setVisible(not is_doji)
        if is_doji:
            self._set_info_tip(
                self.preview_toolbar_intro,
                "Preview how a doji signal looks for BUY (green) vs SELL (red). "
                "Shape comes from Parameters → Doji Style and wick/body fields; "
                "direction comes from Doji Direction (same rules as backtest and live). "
                "Pattern In Context updates with these toggles.",
            )
        else:
            self._set_info_tip(
                self.preview_toolbar_intro,
                "Preview hammer signals: BUY vs SELL candle color, classic vs inverted wick shape. "
                "Matches logic.py and Parameters → Direction. Pattern In Context uses the same settings.",
            )
            self._sync_preview_shape_toggle_enabled()

    def _set_preview_trade_side(self, side: str):
        self._preview_trade_side = "SELL" if side == "SELL" else "BUY"
        self.preview_side_buy_btn.setChecked(self._preview_trade_side == "BUY")
        self.preview_side_sell_btn.setChecked(self._preview_trade_side == "SELL")
        self._redraw_candle_preview()

    def _set_preview_hammer_shape(self, shape: str):
        self._preview_hammer_shape = "INVERTED" if shape == "INVERTED" else "CLASSIC"
        self.preview_shape_classic_btn.setChecked(self._preview_hammer_shape == "CLASSIC")
        self.preview_shape_inverted_btn.setChecked(self._preview_hammer_shape == "INVERTED")
        self._redraw_candle_preview()

    def _sync_preview_shape_toggle_enabled(self):
        if not hasattr(self, "preview_shape_classic_btn"):
            return
        eff = self._effective_hammer_wick_side_value()
        if eff == "EITHER":
            self.preview_shape_classic_btn.setEnabled(True)
            self.preview_shape_inverted_btn.setEnabled(True)
        elif eff == "UPPER":
            self._preview_hammer_shape = "INVERTED"
            self.preview_shape_classic_btn.setEnabled(False)
            self.preview_shape_inverted_btn.setEnabled(True)
            self.preview_shape_classic_btn.setChecked(False)
            self.preview_shape_inverted_btn.setChecked(True)
        else:
            self._preview_hammer_shape = "CLASSIC"
            self.preview_shape_classic_btn.setEnabled(True)
            self.preview_shape_inverted_btn.setEnabled(False)
            self.preview_shape_inverted_btn.setChecked(False)
            self.preview_shape_classic_btn.setChecked(True)

    def _hammer_preview_trade_direction(self) -> logic.TradeDirection:
        side = getattr(self, "_preview_trade_side", "BUY")
        return logic.TradeDirection.SELL if side == "SELL" else logic.TradeDirection.BUY

    def _update_preview_summary_label(
        self,
        *,
        pattern: str,
        variant: str,
        is_green: bool,
        trade_side: str,
        detection_line: str,
    ):
        if not hasattr(self, "preview_summary_label"):
            return
        color_word = "Green" if is_green else "Red"
        if pattern == "Doji":
            self.preview_summary_label.setText(
                f"Preview: {color_word} doji · {trade_side} trade · {detection_line}"
            )
        elif hammer_context_logic.is_context_pattern_label(pattern):
            self.preview_summary_label.setText(
                f"Preview: {variant} · {color_word} candle · {trade_side} trade · {detection_line}"
            )
        else:
            allowed = self._hammer_preview_direction_allowed(variant, trade_side)
            allow_note = "" if allowed else " (this combo is set to NO)"
            self.preview_summary_label.setText(
                f"Preview: {variant} hammer · {color_word} candle · {trade_side} trade · "
                f"{detection_line}{allow_note}"
            )

    def _hammer_preview_direction_allowed(self, variant: str, trade_side: str) -> bool:
        cfg = self._build_hammer_strategy_config()
        hv = logic.HammerVariant.INVERTED if variant == "INVERTED" else logic.HammerVariant.CLASSIC
        for c in (logic.CandleColor.GREEN, logic.CandleColor.RED):
            if logic.hammer_trade_action(cfg, hv, c).value == trade_side:
                return True
        return False

    def _build_signal_shape_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        preview_box = QGroupBox("Live Candle Preview")
        preview_layout = QVBoxLayout(preview_box)
        candle_row = QHBoxLayout()
        candle_row.addStretch(1)
        self.candle_widget = CandleWidget()
        self.candle_widget.setMinimumSize(120, 180)
        self.candle_widget.setMaximumWidth(240)
        self.candle_widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        candle_row.addWidget(self.candle_widget)
        candle_row.addStretch(1)
        preview_layout.addLayout(candle_row, 1)
        layout.addWidget(preview_box, 1)

        tolerance_box = QGroupBox("Tolerance Range Preview")
        tolerance_layout = QVBoxLayout(tolerance_box)

        tip_row = self._make_info_icon(
            "Loosest and tightest candles your current tolerance "
            "settings will still accept as a valid hammer.",
            label="Tolerance preview",
        )
        self.tolerance_hint_info = tip_row
        # Keep a hidden label so existing setText call sites still work via wrapper
        self.tolerance_hint_label = QLabel("")
        self.tolerance_hint_label.setVisible(False)
        tolerance_layout.addWidget(tip_row)

        pair_row = QHBoxLayout()
        min_col = QVBoxLayout()
        self.tolerance_widget_min = CandleWidget()
        self.tolerance_widget_min.setMinimumSize(100, 130)
        min_col.addWidget(self.tolerance_widget_min)
        self.tolerance_label_min = QLabel("")
        self.tolerance_label_min.setAlignment(Qt.AlignCenter)
        self.tolerance_label_min.setStyleSheet("font-size: 11px; background-color: transparent;")
        min_col.addWidget(self.tolerance_label_min)
        pair_row.addLayout(min_col)

        max_col = QVBoxLayout()
        self.tolerance_widget_max = CandleWidget()
        self.tolerance_widget_max.setMinimumSize(100, 130)
        max_col.addWidget(self.tolerance_widget_max)
        self.tolerance_label_max = QLabel("")
        self.tolerance_label_max.setAlignment(Qt.AlignCenter)
        self.tolerance_label_max.setStyleSheet("font-size: 11px; background-color: transparent;")
        max_col.addWidget(self.tolerance_label_max)
        pair_row.addLayout(max_col)

        tolerance_layout.addLayout(pair_row)
        layout.addWidget(tolerance_box)

        scroll.setWidget(wrap)
        return scroll

    def _build_pattern_context_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # ---- Pattern in Context: one tab per timeframe, showing the
        # signal candle inside an illustrative trade setup (entry, stop,
        # profit target) that also reflects that timeframe's own RR
        # multiple / max SL from the Timeframe Table tab. This is what
        # answers "does everything I'm setting actually line up" --
        # not just an isolated candle shape.
        pic_tip = (
            "ENTRY / SL / TP follow Entry / Exit for the preview side.\n"
            "Hammer with candles: colour the signal candle and the prior N bars from the Context tab.\n"
            "Hammer with candle 35%: same, and ENTRY moves toward SL by your pullback % "
            "(BUY drops, SELL rises); TP stays on signal entry × RR (unchanged by pullback).\n"
            "Hammer and Doji colour only the signal (single-candle patterns).\n"
            "The next bar is the entry candle — it stays grey. Trail bars after that stay grey.\n"
            "Every timeframe tab uses the same N; only noise/RR/max SL change per tab."
        )
        layout.addWidget(self._make_info_icon(pic_tip, label="How Pattern In Context works"))

        self.context_tabs = QTabWidget()
        self.context_tabs.setObjectName("contextTimeframeTabs")
        self.context_charts: Dict[str, PatternContextChart] = {}
        self.context_tabs.blockSignals(True)
        for tf in TIMEFRAME_LABELS:
            chart = PatternContextChart()
            chart.setMinimumHeight(230)
            self.context_charts[tf] = chart
            self.context_tabs.addTab(chart, tf)
        self.context_tabs.blockSignals(False)
        self.context_tabs.currentChanged.connect(self._on_context_preview_tab_changed)
        layout.addWidget(self.context_tabs, 1)

        indicator_row = QHBoxLayout()
        indicator_row.addWidget(QLabel("Indicator:"))
        self.preview_indicator_combo = QComboBox()
        self.preview_indicator_combo.setMinimumWidth(140)
        self.preview_indicator_combo.addItem("— add indicator —", "")
        for ind_id, meta in sorted(INDICATOR_REGISTRY.items(), key=lambda kv: kv[1]["label"]):
            self.preview_indicator_combo.addItem(meta["label"], ind_id)
        add_indicator_btn = QPushButton("Add")
        add_indicator_btn.setObjectName("secondaryButton")
        add_indicator_btn.setToolTip("Add an indicator and configure it on the Indicators tab.")
        add_indicator_btn.clicked.connect(self._on_preview_add_indicator)
        indicator_row.addWidget(self.preview_indicator_combo)
        indicator_row.addWidget(add_indicator_btn)

        save_chart_btn = QPushButton("Save Chart as Image")
        save_chart_btn.setObjectName("secondaryButton")
        save_chart_btn.setToolTip("Saves the currently viewed timeframe's chart as a PNG, for reports or sharing with the client.")
        save_chart_btn.clicked.connect(self._save_context_chart)
        indicator_row.addWidget(save_chart_btn)

        indicator_row.addStretch()
        layout.addLayout(indicator_row)

        scroll.setWidget(wrap)
        return scroll

    def _save_context_chart(self):
        chart = self.context_tabs.currentWidget() if hasattr(self, "context_tabs") else None
        if chart is None:
            QMessageBox.information(self, "Nothing to Save", "No chart is currently visible.")
            return

        snapshots_dir = os.path.join(DEFAULT_OUTPUT_DIR, "chart_snapshots")
        try:
            os.makedirs(snapshots_dir, exist_ok=True)
        except OSError as e:
            QMessageBox.critical(self, "Save Failed", f"Could not create the snapshots folder:\n{e}")
            return

        tf_label = getattr(chart, "timeframe_label", "chart")
        filename = f"pattern_in_context_{tf_label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        path = os.path.join(snapshots_dir, filename)

        pixmap = chart.grab()
        if pixmap.save(path, "PNG"):
            self._set_app_status(f"Chart saved: {path}")
        else:
            QMessageBox.warning(self, "Save Failed", "Could not save the chart image.")

    # ------------------------------------------------------------------
    # LIVE CANDLE + TOLERANCE PREVIEW REDRAW
    # ------------------------------------------------------------------
    def _get_field_float(self, name: str, default: Optional[float] = None) -> Optional[float]:
        widget = self.field_widgets.get(name)
        if widget is None:
            return default
        try:
            if isinstance(widget, QLineEdit):
                text = widget.text().strip()
                if not text:
                    return default
                return float(text)
            return float(widget.text())
        except (ValueError, AttributeError):
            return default

    def _get_field_str(self, name: str) -> Optional[str]:
        widget = self.field_widgets.get(name)
        if widget is None:
            return None
        if isinstance(widget, QComboBox):
            return widget.currentText()
        if isinstance(widget, QLineEdit):
            return widget.text()
        return None

    def _preview_bounds_from_ratios(self, ratios) -> tuple[float, float, float, float, float, float]:
        """Use the same asymmetric/symmetric bounds logic as the engine."""
        body_lo, body_hi = ratios.body_bounds()
        dominant_lo, dominant_hi = ratios.dominant_wick_bounds()
        small_lo, small_hi = ratios.small_wick_bounds()
        return body_lo, body_hi, dominant_lo, dominant_hi, small_lo, small_hi

    def _redraw_candle_preview(self, *args):
        """Coalesce rapid field edits into one redraw (keeps typing snappy)."""
        self._preview_redraw_pending = True
        timer = getattr(self, "_preview_redraw_timer", None)
        if timer is None:
            self._redraw_candle_preview_now()
            return
        timer.start(60)

    def _redraw_candle_preview_now(self):
        self._preview_redraw_pending = False
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else "Hammer"
        if hammer_context_logic.is_context_pattern_label(pattern):
            self._redraw_hammer_context_preview()
        elif pattern == "Doji":
            self._redraw_doji_candle_preview()
        else:
            self._redraw_hammer_candle_preview()

    def _on_context_preview_tab_changed(self, _index: int = 0):
        """Repaint only the newly visible timeframe chart (args cached from last redraw)."""
        args = getattr(self, "_last_preview_chart_args", None)
        if not args:
            self._redraw_candle_preview()
            return
        body_pct, dominant_pct, small_pct, wick_side, is_green, kwargs = args
        self._update_context_charts(
            body_pct, dominant_pct, small_pct, wick_side, is_green,
            update_all=False, **kwargs,
        )

    def _redraw_hammer_context_preview(self):
        """Preview BUY classic or SELL inverted shape for Hammer with candles."""
        self._sync_preview_shape_toggle_enabled()
        trade_side = getattr(self, "_preview_trade_side", "BUY")
        is_buy = trade_side != "SELL"
        prefix = "buy_" if is_buy else "sell_"
        body_pct = self._get_field_float(f"{prefix}body_pct")
        dominant_pct = self._get_field_float(f"{prefix}dominant_wick_pct")
        small_pct = self._get_field_float(f"{prefix}small_wick_pct")
        if body_pct is None:
            return
        if dominant_pct is None:
            dominant_pct = 60.0
        if small_pct is None:
            small_pct = 20.0

        try:
            cfg = self._build_hammer_context_strategy_config()
        except Exception:
            cfg = hammer_context_logic.HammerContextConfig()

        require_wick = cfg.buy_require_wick if is_buy else cfg.sell_require_wick
        shape_choice = "CLASSIC" if is_buy else "INVERTED"
        self._preview_hammer_shape = shape_choice

        trade_dir = (
            logic.TradeDirection.BUY if is_buy else logic.TradeDirection.SELL
        )
        is_green = is_buy
        ratios = cfg.buy_hammer_ratios if is_buy else cfg.sell_hammer_ratios
        shape_cfg = cfg.to_buy_shape_config() if is_buy else cfg.to_sell_shape_config()
        draw_wick = logic.preview_draw_wick_side(shape_cfg, shape_choice)
        variant = "body ≤ max, wick ignored" if not require_wick else logic.variant_name_for_draw_wick(draw_wick)
        body_lo, body_hi, dominant_lo, dominant_hi, small_lo, small_hi = (
            self._preview_bounds_from_ratios(ratios)
        )
        body_cap = hammer_context_logic.body_only_max_pct(ratios)

        if not require_wick:
            leftover = max(0.0, 100.0 - body_cap) / 2.0
            draw_wick = "BODY"
            dominant_pct = leftover
            small_pct = leftover
            self.candle_widget.set_shape(body_cap, leftover, leftover, draw_wick, is_green)
            leftover_tiny = max(0.0, 100.0 - min(3.0, body_cap)) / 2.0
            self.tolerance_widget_min.set_shape(body_cap, leftover, leftover, draw_wick, is_green)
            self.tolerance_label_min.setText(
                f"Largest allowed body\nBody ≤ {body_cap:.0f}%  (wick ignored)"
            )
            self.tolerance_widget_max.set_shape(min(3.0, body_cap), leftover_tiny, leftover_tiny, draw_wick, is_green)
            self.tolerance_label_max.setText(
                f"Smaller body still valid\nBody ≤ {body_cap:.0f}%  (prev candle sets BUY/SELL)"
            )
        else:
            self.candle_widget.set_shape(body_pct, dominant_pct, small_pct, draw_wick, is_green)
            self.tolerance_widget_min.set_shape(body_hi, dominant_lo, small_hi, draw_wick, is_green)
            self.tolerance_label_min.setText(f"Loosest valid shape\nBody: {body_hi:.0f}%  Wick: {dominant_lo:.0f}%")
            self.tolerance_widget_max.set_shape(body_lo, dominant_hi, small_lo, draw_wick, is_green)
            self.tolerance_label_max.setText(f"Tightest valid shape\nBody: {body_lo:.0f}%  Wick: {dominant_hi:.0f}%")

        n = cfg.lookback_candles
        det = hammer_context_logic.describe_hammer_context_rules(cfg)
        pattern_label = (
            self.pattern_combo.currentText()
            if hasattr(self, "pattern_combo")
            else hammer_context_logic.PATTERN_LABEL
        )
        if hasattr(self, "tolerance_hint_label"):
            pull = float(getattr(cfg, "entry_pullback_pct", 0.0) or 0.0)
            pull_note = (
                f" Entry waits {pull:g}% of SL distance toward the stop."
                if pull > 0 else ""
            )
            self._set_tolerance_hint(
                f"{pattern_label} — preview {trade_side}. "
                + (f"Context CUSTOM: {hammer_context_logic.custom.describe_side(cfg, is_buy)}. "
                   if hammer_context_logic.custom.is_custom(cfg)
                   else f"Prior {n} candle(s) must respect hammer {'low' if is_buy else 'high'}. ")
                + f"BUY/SELL each have own Body/Wicks rows.{pull_note} {det}"
            )

        self._update_preview_summary_label(
            pattern=pattern_label,
            variant=variant,
            is_green=is_green,
            trade_side=trade_side,
            detection_line=det,
        )
        ee = self._preview_entry_exit_kwargs(False, "INVERTED" if not is_buy else "CLASSIC")
        self._update_context_charts(
            body_pct, dominant_pct, small_pct, draw_wick, is_green, is_doji=False,
            hammer_variant="INVERTED" if not is_buy else "CLASSIC", preview_trade_side=trade_side,
            context_lookback=n,
            **ee,
        )

    def _redraw_hammer_candle_preview(self):
        self._sync_preview_shape_toggle_enabled()
        body_pct = self._get_field_float("body_pct")
        dominant_pct = self._get_field_float("dominant_wick_pct")
        small_pct = self._get_field_float("small_wick_pct")

        if None in (body_pct, dominant_pct, small_pct):
            return

        try:
            cfg = self._build_hammer_strategy_config()
        except Exception:
            cfg = logic.StrategyConfig()

        trade_dir = self._hammer_preview_trade_direction()
        trade_side = trade_dir.value
        shape_choice = getattr(self, "_preview_hammer_shape", "CLASSIC")
        is_green = logic.preview_candle_is_green(trade_dir, cfg, shape_choice)
        draw_wick = logic.preview_draw_wick_side(cfg, shape_choice)
        variant = logic.variant_name_for_draw_wick(draw_wick)

        self.candle_widget.set_shape(body_pct, dominant_pct, small_pct, draw_wick, is_green)
        body_lo, body_hi, dominant_lo, dominant_hi, small_lo, small_hi = (
            self._preview_bounds_from_ratios(cfg.hammer_ratios)
        )

        self.tolerance_widget_min.set_shape(body_hi, dominant_lo, small_hi, draw_wick, is_green)
        self.tolerance_label_min.setText(f"Loosest valid shape\nBody: {body_hi:.0f}%  Wick: {dominant_lo:.0f}%")

        self.tolerance_widget_max.set_shape(body_lo, dominant_hi, small_lo, draw_wick, is_green)
        self.tolerance_label_max.setText(f"Tightest valid shape\nBody: {body_lo:.0f}%  Wick: {dominant_hi:.0f}%")

        if hasattr(self, "tolerance_hint_label"):
            self._set_tolerance_hint(
                f"Tolerance band for a valid {variant.lower()} hammer ({draw_wick.lower()} dominant wick). "
                f"Engine: {logic.describe_hammer_detection(cfg)}"
            )

        self._update_preview_summary_label(
            pattern="Hammer",
            variant=variant,
            is_green=is_green,
            trade_side=trade_side,
            detection_line=logic.describe_hammer_detection(cfg),
        )

        self._update_context_charts(
            body_pct, dominant_pct, small_pct, draw_wick, is_green, is_doji=False,
            hammer_variant=variant, preview_trade_side=trade_side,
            context_lookback=0,
        )

    def _doji_preview_is_green(self, lower_wick_pct: float, upper_wick_pct: float) -> bool:
        """Preview BUY/SELL colouring from doji direction settings."""
        mode = self._get_field_str("doji_direction_mode") or doji_logic.DojiDirectionMode.WICK_BIAS.value
        if mode == doji_logic.DojiDirectionMode.CANDLE_COLOR.value:
            allow_g = True
            allow_r = True
            w_g = self.field_widgets.get("doji_allow_green_trades")
            w_r = self.field_widgets.get("doji_allow_red_trades")
            if isinstance(w_g, QCheckBox):
                allow_g = w_g.isChecked()
            if isinstance(w_r, QCheckBox):
                allow_r = w_r.isChecked()
            green_dir = self._get_field_str("doji_green_direction") or logic.TradeDirection.BUY.value
            if allow_g and green_dir == logic.TradeDirection.BUY.value:
                return True
            if allow_r:
                red_dir = self._get_field_str("doji_red_direction") or logic.TradeDirection.SELL.value
                return red_dir == logic.TradeDirection.BUY.value
            return green_dir == logic.TradeDirection.BUY.value
        if mode == doji_logic.DojiDirectionMode.FIXED_BUY.value:
            return True
        if mode == doji_logic.DojiDirectionMode.FIXED_SELL.value:
            return False
        threshold = self._get_field_float("doji_wick_bias_threshold_pct", 5.0)
        diff = lower_wick_pct - upper_wick_pct
        if diff > threshold:
            return True
        if diff < -threshold:
            return False
        fallback = self._get_field_str("doji_fallback_direction") or logic.TradeDirection.BUY.value
        return fallback == logic.TradeDirection.BUY.value

    def _compute_doji_preview_shape(self):
        """
        Map the selected Doji Style (+ wick fields) to candle proportions for
        live preview and Pattern In Context. Each style is visually distinct.
        """
        shape_defaults = doji_logic.DojiRatioConfig()
        max_body = self._get_field_float("doji_max_body_pct", shape_defaults.max_body_pct)
        min_upper = self._get_field_float("doji_min_upper_wick_pct", shape_defaults.min_upper_wick_pct)
        min_lower = self._get_field_float("doji_min_lower_wick_pct", shape_defaults.min_lower_wick_pct)
        dom_wick = self._get_field_float("doji_dominant_wick_pct", shape_defaults.dominant_wick_pct)
        small_wick = self._get_field_float("doji_small_wick_pct", shape_defaults.small_wick_pct)
        doji_style = self._get_field_str("doji_style") or doji_logic.DojiStyle.ANY.value

        if doji_style == doji_logic.DojiStyle.DRAGONFLY.value:
            return (
                max_body, dom_wick, small_wick, "LOWER", True, doji_style,
            )
        if doji_style == doji_logic.DojiStyle.GRAVESTONE.value:
            return (
                max_body, dom_wick, small_wick, "UPPER", False, doji_style,
            )
        if doji_style == doji_logic.DojiStyle.LONG_LEGGED.value:
            leg = dom_wick
            is_green = self._doji_preview_is_green(leg, leg)
            return (min(max_body, 3.0), leg, leg, "LOWER", is_green, doji_style)
        if doji_style == doji_logic.DojiStyle.CLASSIC.value:
            is_green = self._doji_preview_is_green(min_lower, min_upper)
            return (max_body, min_lower, min_upper, "LOWER", is_green, doji_style)
        # ANY — small body, short balanced wicks (looser than CLASSIC minimums)
        any_leg = max(5.0, min(max_body * 2.0, (min_upper + min_lower) * 0.35))
        is_green = self._doji_preview_is_green(any_leg, any_leg)
        return (max_body, any_leg, any_leg, "LOWER", is_green, doji_style)

    def _redraw_doji_candle_preview(self):
        shape_defaults = doji_logic.DojiRatioConfig()
        (
            body_pct, dominant_pct, small_pct, wick_side, is_green, doji_style,
        ) = self._compute_doji_preview_shape()

        trade_side = getattr(self, "_preview_trade_side", "BUY")
        trade_dir = logic.TradeDirection.SELL if trade_side == "SELL" else logic.TradeDirection.BUY
        try:
            doji_cfg = self._build_doji_strategy_config()
            is_green = doji_logic.preview_candle_is_green(trade_dir, doji_cfg)
        except Exception:
            is_green = trade_side == "BUY"

        max_body = self._get_field_float("doji_max_body_pct", shape_defaults.max_body_pct)
        max_body_tol = self._get_field_float("doji_max_body_tol", shape_defaults.max_body_tol)
        min_upper = self._get_field_float("doji_min_upper_wick_pct", shape_defaults.min_upper_wick_pct)
        min_lower = self._get_field_float("doji_min_lower_wick_pct", shape_defaults.min_lower_wick_pct)
        min_wick_tol = self._get_field_float("doji_min_wick_tol", shape_defaults.min_wick_tol)

        self.candle_widget.set_shape(body_pct, dominant_pct, small_pct, wick_side, is_green)

        def clamp(v):
            return max(0.0, min(100.0, v))

        body_lo = clamp(max_body - max_body_tol)
        body_hi = clamp(max_body + max_body_tol)
        wick_lo = clamp(min(min_upper, min_lower) - min_wick_tol)
        wick_hi = clamp(max(min_upper, min_lower) + min_wick_tol)

        if doji_style == doji_logic.DojiStyle.DRAGONFLY.value:
            dom_tol = self._get_field_float("doji_dominant_wick_tol", shape_defaults.dominant_wick_tol)
            sm_tol = self._get_field_float("doji_small_wick_tol", shape_defaults.small_wick_tol)
            sm_w = self._get_field_float("doji_small_wick_pct", shape_defaults.small_wick_pct)
            self.tolerance_widget_min.set_shape(
                body_hi, clamp(dominant_pct - dom_tol), clamp(sm_w + sm_tol), wick_side, is_green,
            )
            self.tolerance_label_min.setText(f"Loosest ({doji_style})\nBody: {body_hi:.0f}%")
            self.tolerance_widget_max.set_shape(
                body_lo, clamp(dominant_pct + dom_tol), clamp(sm_w - sm_tol), wick_side, is_green,
            )
            self.tolerance_label_max.setText(f"Tightest ({doji_style})\nBody: {body_lo:.0f}%")
        elif doji_style == doji_logic.DojiStyle.GRAVESTONE.value:
            dom_tol = self._get_field_float("doji_dominant_wick_tol", shape_defaults.dominant_wick_tol)
            sm_tol = self._get_field_float("doji_small_wick_tol", shape_defaults.small_wick_tol)
            dom_w = self._get_field_float("doji_dominant_wick_pct", shape_defaults.dominant_wick_pct)
            sm_w = self._get_field_float("doji_small_wick_pct", shape_defaults.small_wick_pct)
            self.tolerance_widget_min.set_shape(body_hi, clamp(dom_w - dom_tol), clamp(sm_w + sm_tol), "UPPER", is_green)
            self.tolerance_label_min.setText(f"Loosest ({doji_style})\nBody: {body_hi:.0f}%")
            self.tolerance_widget_max.set_shape(body_lo, clamp(dom_w + dom_tol), clamp(sm_w - sm_tol), "UPPER", is_green)
            self.tolerance_label_max.setText(f"Tightest ({doji_style})\nBody: {body_lo:.0f}%")
        else:
            self.tolerance_widget_min.set_shape(body_hi, wick_lo, wick_lo, wick_side, is_green)
            self.tolerance_label_min.setText(f"Loosest ({doji_style})\nBody: {body_hi:.0f}%  Wick: {wick_lo:.0f}%")
            self.tolerance_widget_max.set_shape(body_lo, wick_hi, wick_hi, wick_side, is_green)
            self.tolerance_label_max.setText(f"Tightest ({doji_style})\nBody: {body_lo:.0f}%  Wick: {wick_hi:.0f}%")

        self._update_context_charts(
            body_pct, dominant_pct, small_pct, wick_side, is_green,
            is_doji=True, doji_style=doji_style,
            preview_trade_side=trade_side,
            context_lookback=0,
        )
        mode = self._get_field_str("doji_direction_mode") or "WICK_BIAS"
        try:
            det = doji_logic.describe_doji_detection(self._build_doji_strategy_config())
        except Exception:
            det = f"Doji direction mode: {mode}"
        self._update_preview_summary_label(
            pattern="Doji",
            variant=doji_style or "ANY",
            is_green=is_green,
            trade_side=trade_side,
            detection_line=det,
        )

        if hasattr(self, "tolerance_hint_label"):
            self._set_tolerance_hint(
                f"Tolerance band for doji style {doji_style}. {det}"
            )

    def _preview_entry_exit_kwargs(self, is_doji: bool, hammer_variant: str) -> dict:
        """Classic vs inverted Entry / Exit fields for Pattern In Context."""
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else "Hammer"
        if hammer_context_logic.is_context_pattern_label(pattern):
            try:
                cfg = self._build_hammer_context_strategy_config()
            except Exception:
                cfg = hammer_context_logic.HammerContextConfig()
            use_sell = str(hammer_variant).upper() == "INVERTED"
            if use_sell:
                return {
                    "entry_rule": cfg.inverted_entry_rule,
                    "entry_offset": cfg.inverted_entry_offset,
                    "sl_mode": cfg.inverted_sl_mode,
                    "sl_fixed_distance": cfg.inverted_sl_fixed_distance,
                    "buffer_mode": cfg.inverted_buffer_mode,
                    "sl_buffer_pct": cfg.inverted_sl_buffer_pct,
                    "sl_buffer_flat": cfg.inverted_sl_buffer_flat,
                    "entry_pullback_pct": float(getattr(cfg, "entry_pullback_pct", 0.0) or 0.0),
                    "actual_buffer": bool(cfg.inverted_actual_buffer),
                }
            return {
                "entry_rule": cfg.entry_rule,
                "entry_offset": cfg.entry_offset,
                "sl_mode": cfg.sl_mode,
                "sl_fixed_distance": cfg.sl_fixed_distance,
                "buffer_mode": cfg.buffer_mode,
                "sl_buffer_pct": cfg.sl_buffer_pct,
                "sl_buffer_flat": cfg.sl_buffer_flat,
                "entry_pullback_pct": float(getattr(cfg, "entry_pullback_pct", 0.0) or 0.0),
                "actual_buffer": bool(cfg.actual_buffer),
            }
        use_inverted = (not is_doji) and str(hammer_variant).upper() == "INVERTED"
        defaults = logic.StrategyConfig()
        if use_inverted:
            rule = self._read_ui_field(
                "inverted_entry_rule", defaults.inverted_entry_rule, FIELD_TYPE_DROPDOWN,
            )
            offset = self._read_ui_field(
                "inverted_entry_offset", defaults.inverted_entry_offset, FIELD_TYPE_TEXT,
            )
            sl_mode = self._read_ui_field(
                "inverted_sl_mode", defaults.inverted_sl_mode, FIELD_TYPE_DROPDOWN,
            )
            fixed = self._read_ui_field(
                "inverted_sl_fixed_distance", defaults.inverted_sl_fixed_distance, FIELD_TYPE_TEXT,
            )
            buf = self._read_ui_field(
                "inverted_buffer_mode", defaults.inverted_buffer_mode, FIELD_TYPE_DROPDOWN,
            )
            pct = self._read_ui_field(
                "inverted_sl_buffer_pct", defaults.inverted_sl_buffer_pct, FIELD_TYPE_TEXT,
            )
            flat = self._read_ui_field(
                "inverted_sl_buffer_flat", defaults.inverted_sl_buffer_flat, FIELD_TYPE_TEXT,
            )
            actual = self._read_ui_field(
                "inverted_actual_buffer", defaults.inverted_actual_buffer, FIELD_TYPE_CHECK,
            )
        else:
            rule = self._read_ui_field("entry_rule", defaults.entry_rule, FIELD_TYPE_DROPDOWN)
            offset = self._read_ui_field("entry_offset", defaults.entry_offset, FIELD_TYPE_TEXT)
            sl_mode = self._read_ui_field("sl_mode", defaults.sl_mode, FIELD_TYPE_DROPDOWN)
            fixed = self._read_ui_field("sl_fixed_distance", defaults.sl_fixed_distance, FIELD_TYPE_TEXT)
            buf = self._read_ui_field("buffer_mode", defaults.buffer_mode, FIELD_TYPE_DROPDOWN)
            pct = self._read_ui_field("sl_buffer_pct", defaults.sl_buffer_pct, FIELD_TYPE_TEXT)
            flat = self._read_ui_field("sl_buffer_flat", defaults.sl_buffer_flat, FIELD_TYPE_TEXT)
            actual = self._read_ui_field("actual_buffer", defaults.actual_buffer, FIELD_TYPE_CHECK)
        sl_mode_val = sl_mode.value if isinstance(sl_mode, logic.StopLossMode) else str(sl_mode)
        return {
            "entry_rule": rule.value if hasattr(rule, "value") else rule,
            "entry_offset": float(offset or 0.0),
            "sl_mode": sl_mode_val,
            "sl_fixed_distance": float(fixed or 0.0),
            "buffer_mode": buf.value if hasattr(buf, "value") else buf,
            "sl_buffer_pct": float(pct or 0.0),
            "sl_buffer_flat": float(flat or 0.0),
            "entry_pullback_pct": 0.0,
            "actual_buffer": bool(actual),
        }

    def _update_context_charts(
        self, body_pct, dominant_pct, small_pct, wick_side, is_green, is_doji: bool = False,
        doji_style: str = "",
        hammer_variant: str = "CLASSIC",
        preview_trade_side: str = "BUY",
        context_lookback: int = 5,
        update_all: bool = False,
        **entry_exit_kwargs,
    ):
        kwargs = dict(
            is_doji=is_doji,
            doji_style=doji_style,
            hammer_variant=hammer_variant,
            preview_trade_side=preview_trade_side,
            context_lookback=context_lookback,
            **entry_exit_kwargs,
        )
        self._last_preview_chart_args = (
            body_pct, dominant_pct, small_pct, wick_side, is_green, kwargs,
        )
        defaults = logic.DEFAULT_TIMEFRAME_SETTINGS
        charts = getattr(self, "context_charts", {}) or {}
        if not charts:
            return
        if update_all:
            targets = list(charts.items())
        else:
            # Only the visible Pattern In Context tab — 7 charts on every keystroke was slow
            current_tf = None
            tabs = getattr(self, "context_tabs", None)
            if tabs is not None:
                current_tf = tabs.tabText(tabs.currentIndex())
            if current_tf and current_tf in charts:
                targets = [(current_tf, charts[current_tf])]
            else:
                targets = list(charts.items())[:1]

        for tf, chart in targets:
            tf_widgets = self.timeframe_widgets.get(tf)
            try:
                rr_multiple = float(tf_widgets["rr"].text()) if tf_widgets else defaults[tf].rr_multiple
            except (ValueError, KeyError, AttributeError):
                rr_multiple = defaults[tf].rr_multiple
            try:
                max_sl_usd = float(tf_widgets["sl"].text()) if tf_widgets else defaults[tf].max_sl_usd
            except (ValueError, KeyError, AttributeError):
                max_sl_usd = defaults[tf].max_sl_usd

            ind = self._indicator_preview_state(
                is_green, wick_side, is_doji,
                hammer_variant=hammer_variant,
                preview_trade_side=preview_trade_side,
            )
            chart.set_data(
                body_pct, dominant_pct, small_pct, wick_side, is_green,
                rr_multiple, max_sl_usd, tf, is_doji=is_doji, doji_style=doji_style,
                preview_trade_side=preview_trade_side,
                context_lookback=context_lookback,
                **ind,
                **(entry_exit_kwargs if entry_exit_kwargs else self._preview_entry_exit_kwargs(is_doji, hammer_variant)),
            )

    def _indicator_preview_state(
        self,
        is_green: bool,
        wick_side: str,
        is_doji: bool,
        *,
        hammer_variant: str = "CLASSIC",
        preview_trade_side: str = "BUY",
    ) -> dict:
        """Illustrative ST/VWAP lines for Pattern In Context (aligned with indicators/filter.py)."""
        show_st = "supertrend" in self.added_indicator_ids
        show_vwap = "vwap" in self.added_indicator_ids
        show_rolling_vwap = "rolling_vwap" in self.added_indicator_ids
        show_rsi = "rsi" in self.added_indicator_ids
        direction = (
            logic.TradeDirection.SELL if preview_trade_side == "SELL" else logic.TradeDirection.BUY
        )
        if is_doji:
            st_bullish = is_green
            above_vwap = is_green
        else:
            variant = hammer_variant or ("INVERTED" if wick_side == "UPPER" else "CLASSIC")
            if variant == "CLASSIC" and direction == logic.TradeDirection.BUY:
                st_bullish = True
                above_vwap = True
            elif variant == "INVERTED" and direction == logic.TradeDirection.SELL:
                st_bullish = False
                above_vwap = False
            elif variant == "INVERTED" and direction == logic.TradeDirection.BUY:
                st_bullish = True
                above_vwap = False
            else:
                st_bullish = is_green
                above_vwap = is_green
        return {
            "preview_show_st": show_st,
            "preview_st_bullish": st_bullish,
            "preview_show_vwap": show_vwap,
            "preview_price_above_vwap": above_vwap,
            "preview_show_rolling_vwap": show_rolling_vwap,
            "preview_price_above_rolling_vwap": above_vwap,
            "preview_show_rsi": show_rsi,
            "preview_rsi_ok": preview_trade_side == "BUY" or not is_green,
        }

    def _add_indicator(self, ind_id: str) -> bool:
        if not ind_id or ind_id not in INDICATOR_REGISTRY:
            return False
        if ind_id in self.added_indicator_ids:
            return False
        self.added_indicator_ids.add(ind_id)
        group = self.indicator_group_boxes.get(ind_id)
        if group is not None:
            group.setVisible(True)
        self._refresh_indicator_combine_visibility()
        self._redraw_candle_preview()
        return True

    def _remove_indicator(self, ind_id: str):
        if ind_id not in self.added_indicator_ids:
            return
        self.added_indicator_ids.discard(ind_id)
        group = self.indicator_group_boxes.get(ind_id)
        if group is not None:
            group.setVisible(False)
        self._refresh_indicator_combine_visibility()
        self._redraw_candle_preview()

    def _refresh_indicator_combine_visibility(self):
        if self.indicator_combine_row is not None:
            self.indicator_combine_row.setVisible(len(self.added_indicator_ids) >= 2)

    def _on_preview_add_indicator(self):
        ind_id = self.preview_indicator_combo.currentData()
        if not self._add_indicator(ind_id):
            if ind_id:
                QMessageBox.information(
                    self, "Indicator",
                    f"{INDICATOR_REGISTRY[ind_id]['label']} is already added — edit settings on the Indicators tab.",
                )
            return
        if hasattr(self, "parameter_tabs"):
            for i in range(self.parameter_tabs.count()):
                if self.parameter_tabs.tabText(i) == "Indicators":
                    self.parameter_tabs.setCurrentIndex(i)
                    break

    def _on_add_indicator_clicked(self):
        ind_id = self.indicator_pick_combo.currentData()
        if not self._add_indicator(ind_id) and ind_id:
            QMessageBox.information(
                self, "Indicator",
                f"{INDICATOR_REGISTRY[ind_id]['label']} is already in the list.",
            )

    def _add_indicator_field_row(
        self, grid: QGridLayout, row: int, name: str, label_text: str, ftype: int, choices,
        live_preview: bool,
    ) -> int:
        default_val = default_value_for_field(name, [logic.StrategyConfig()])
        if isinstance(default_val, Enum):
            default_val = default_val.value
        help_text = FIELD_HELP.get(name, label_text)
        label = QLabel(label_text)
        label.setWordWrap(True)
        label.setToolTip(help_text)
        grid.addWidget(label, row, 0)
        self.field_labels[name] = label

        if ftype == FIELD_TYPE_TEXT:
            widget = QLineEdit(str(default_val))
            widget.setToolTip(help_text)
            if live_preview:
                widget.textChanged.connect(self._redraw_candle_preview)
            grid.addWidget(widget, row, 1)
        elif ftype == FIELD_TYPE_CHECK:
            widget = QCheckBox()
            widget.setChecked(bool(default_val))
            widget.setToolTip(help_text)
            if live_preview:
                widget.stateChanged.connect(self._redraw_candle_preview)
            grid.addWidget(widget, row, 1)
        elif ftype == FIELD_TYPE_DROPDOWN:
            widget = QComboBox()
            widget.addItems(choices)
            widget.setCurrentText(str(default_val))
            widget.setToolTip(help_text)
            grid.addWidget(widget, row, 1)
        else:
            return row

        self.field_widgets[name] = widget
        return row + 1

    def _indicator_filter_logic_path(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), INDICATOR_FILTER_LOGIC_FILE)

    def _show_indicator_filter_logic_help(self):
        lines = [
            "Trade-filter rules are not edited in the dashboard — they live in Python so you can change them anytime.",
            "",
            f"File: {self._indicator_filter_logic_path()}",
            "",
            "Combine mode (2+ indicators):",
            INDICATOR_COMBINE_HELP.replace("\n", "\n"),
            "",
        ]
        for ind_id, meta in INDICATOR_REGISTRY.items():
            lines.append(f"—— {meta['label']} ——")
            for rule in meta.get("filter_rules", []):
                lines.append(f"  • {rule}")
            fn = meta.get("filter_fn")
            if fn:
                lines.append(f"  Function: {fn}()")
            lines.append("")
        lines.append("New indicators: register in indicators/registry.py, compute in a new module, add filter fn in filter.py.")
        QMessageBox.information(self, "Indicator filter logic", "\n".join(lines))

    def _open_indicator_filter_logic_file(self):
        path = self._indicator_filter_logic_path()
        if not os.path.isfile(path):
            QMessageBox.warning(self, "File not found", path)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _make_indicator_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        outer = QVBoxLayout(inner)
        outer.setContentsMargins(12, 12, 12, 12)

        outer.addWidget(self._make_info_icon(
            "Add indicators from the dropdown (required — adding alone enables them), tune parameters, "
            "and keep “Apply trade filter (backtest + live)” checked to block trades that fail "
            "SuperTrend / VWAP / Rolling VWAP / RSI / MACD on the same timeframe as live trading. "
            "Stop and Start live after changes.",
            label="How Indicators works",
        ))

        logic_row = QHBoxLayout()
        rules_btn = QPushButton("View filter rules…")
        rules_btn.setObjectName("secondaryButton")
        rules_btn.setToolTip("Shows the exact BUY/SELL rules used in backtests.")
        rules_btn.clicked.connect(self._show_indicator_filter_logic_help)
        open_code_btn = QPushButton("Open filter logic file")
        open_code_btn.setObjectName("secondaryButton")
        open_code_btn.setToolTip(
            f"Opens {INDICATOR_FILTER_LOGIC_FILE} in your editor — edit _supertrend_passes / _vwap_passes / _rolling_vwap_passes / _rsi_passes / _macd_passes to change behavior."
        )
        open_code_btn.clicked.connect(self._open_indicator_filter_logic_file)
        logic_row.addWidget(rules_btn)
        logic_row.addWidget(open_code_btn)
        logic_row.addStretch()
        outer.addLayout(logic_row)

        add_row = QHBoxLayout()
        add_row.addWidget(QLabel("Add indicator:"))
        self.indicator_pick_combo = QComboBox()
        self.indicator_pick_combo.setMinimumWidth(180)
        self.indicator_pick_combo.addItem("— choose —", "")
        for ind_id, meta in sorted(INDICATOR_REGISTRY.items(), key=lambda kv: kv[1]["label"]):
            self.indicator_pick_combo.addItem(meta["label"], ind_id)
        add_btn = QPushButton("Add")
        add_btn.setObjectName("secondaryButton")
        add_btn.clicked.connect(self._on_add_indicator_clicked)
        add_row.addWidget(self.indicator_pick_combo, 1)
        add_row.addWidget(add_btn)
        outer.addLayout(add_row)

        for ind_id, meta in INDICATOR_REGISTRY.items():
            group = QGroupBox(meta["label"])
            group.setVisible(False)
            g_layout = QVBoxLayout(group)
            desc = QLabel(meta["description"])
            desc.setObjectName("sectionHint")
            desc.setWordWrap(True)
            g_layout.addWidget(desc)

            rules_lines = meta.get("filter_rules") or []
            if rules_lines:
                rules_box = QLabel(
                    "Backtest filter rules:\n" + "\n".join(f"• {r}" for r in rules_lines)
                )
                rules_box.setObjectName("sectionHint")
                rules_box.setWordWrap(True)
                rules_box.setStyleSheet("color: #3C4043; padding: 6px 0;")
                g_layout.addWidget(rules_box)

            grid = QGridLayout()
            grid.setColumnStretch(1, 1)
            row = 0
            for name, label_text, ftype, choices in INDICATOR_WIDGET_GROUPS.get(ind_id, []):
                row = self._add_indicator_field_row(
                    grid, row, name, label_text, ftype, choices, live_preview=True,
                )
            g_layout.addLayout(grid)

            remove_btn = QPushButton(f"Remove {meta['label']}")
            remove_btn.setObjectName("secondaryButton")
            remove_btn.clicked.connect(lambda _checked=False, i=ind_id: self._remove_indicator(i))
            g_layout.addWidget(remove_btn, alignment=Qt.AlignRight)

            outer.addWidget(group)
            self.indicator_group_boxes[ind_id] = group

        self.indicator_combine_row = QFrame()
        combine_layout = QHBoxLayout(self.indicator_combine_row)
        combine_layout.setContentsMargins(0, 8, 0, 0)
        combine_label = QLabel("Combine filters (2+ indicators):")
        combine_label.setToolTip(INDICATOR_COMBINE_HELP)
        combine_layout.addWidget(combine_label)
        combine_choices = [m.value for m in IndicatorCombineMode]
        combine_default = INDICATOR_UI_DEFAULTS["indicators_combine_mode"]
        combine_combo = QComboBox()
        combine_combo.addItems(combine_choices)
        combine_combo.setCurrentText(str(combine_default))
        combine_combo.setToolTip(INDICATOR_COMBINE_HELP)
        self.field_widgets["indicators_combine_mode"] = combine_combo
        self.field_labels["indicators_combine_mode"] = combine_label
        combine_layout.addWidget(combine_combo, 1)
        self.indicator_combine_row.setVisible(False)
        outer.addWidget(self.indicator_combine_row)

        outer.addStretch()
        scroll.setWidget(inner)
        return scroll

    @staticmethod
    def _live_pair_row(grid: QGridLayout, row: int, left_label: str, left_w: QWidget,
                       right_label: str, right_w: QWidget):
        la = QLabel(left_label)
        la.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        la.setObjectName("sectionHint")
        grid.addWidget(la, row, 0)
        grid.addWidget(left_w, row, 1)
        rb = QLabel(right_label)
        rb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        rb.setObjectName("sectionHint")
        grid.addWidget(rb, row, 2)
        grid.addWidget(right_w, row, 3)

    def _build_api_accounts_panel(self) -> QWidget:
        """Accounts Manager dock — broker logins, Connect / Disconnect."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        wrap = QWidget()
        root = QVBoxLayout(wrap)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        root.addWidget(self._make_info_icon(
            "Assign a saved preset + timeframe per account, then Start trading.\n"
            "C++ launches isolated /portable terminals (staggered); each account runs "
            "its strategy in its own process — parallel, not one-after-another.\n"
            "Live dock is unchanged.",
            label="How API Accounts works",
        ))

        status_row = QHBoxLayout()
        self.api_engine_status = QLabel("API service: —")
        self.api_engine_status.setObjectName("sectionHint")
        status_row.addWidget(self.api_engine_status, 1)
        ping_btn = QPushButton("Check service")
        ping_btn.setObjectName("secondaryButton")
        ping_btn.setToolTip("Check whether the local API service is running.")
        ping_btn.clicked.connect(self._on_api_engine_ping)
        status_row.addWidget(ping_btn)
        root.addLayout(status_row)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Search"))
        self.api_accounts_search = QLineEdit()
        self.api_accounts_search.setPlaceholderText("Filter by name, login, server, notes…")
        self.api_accounts_search.setClearButtonEnabled(True)
        self.api_accounts_search.textChanged.connect(self._refresh_api_accounts_table)
        filter_row.addWidget(self.api_accounts_search, 1)
        root.addLayout(filter_row)

        self.api_accounts_table = QTableWidget(0, 8)
        self.api_accounts_table.setHorizontalHeaderLabels(
            ["On", "Name", "Login", "Server", "Strategy", "TF", "Notes", "Id"]
        )
        self.api_accounts_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.api_accounts_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.api_accounts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.api_accounts_table.verticalHeader().setVisible(False)
        self.api_accounts_table.setAlternatingRowColors(True)
        hdr = self.api_accounts_table.horizontalHeader()
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.api_accounts_table.setColumnHidden(7, True)
        self.api_accounts_table.cellDoubleClicked.connect(
            lambda *_: self._on_edit_api_account()
        )
        self.api_accounts_table.itemChanged.connect(self._on_api_accounts_item_changed)
        _configure_table_widget_mac(self.api_accounts_table)
        root.addWidget(self.api_accounts_table, 1)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add account")
        add_btn.setObjectName("secondaryButton")
        add_btn.clicked.connect(self._on_add_api_account)
        edit_btn = QPushButton("Edit")
        edit_btn.setObjectName("secondaryButton")
        edit_btn.clicked.connect(self._on_edit_api_account)
        remove_btn = QPushButton("Remove")
        remove_btn.setObjectName("secondaryButton")
        remove_btn.clicked.connect(self._on_remove_api_account)
        assign_btn = QPushButton("Assign strategy")
        assign_btn.setObjectName("secondaryButton")
        assign_btn.setToolTip("Bind a saved preset.json + timeframe to this account (algo desk).")
        assign_btn.clicked.connect(self._on_assign_api_strategy)
        connect_btn = QPushButton("Connect")
        connect_btn.setObjectName("secondaryButton")
        connect_btn.setToolTip("Attach this account through the API service.")
        connect_btn.clicked.connect(self._on_connect_api_account)
        fleet_btn = QPushButton("Start trading")
        fleet_btn.setObjectName("secondaryButton")
        fleet_btn.setToolTip(
            f"C++ staggered terminals ({DEFAULT_STAGGER_MS}ms) + parallel strategy workers "
            "(saved presets). Each account is isolated."
        )
        fleet_btn.clicked.connect(self._on_start_api_fleet)
        stop_api_btn = QPushButton("Stop trading")
        stop_api_btn.setObjectName("secondaryButton")
        stop_api_btn.setToolTip("Stop API strategy workers (terminals can stay until Disconnect).")
        stop_api_btn.clicked.connect(self._on_stop_api_trading)
        disconnect_btn = QPushButton("Disconnect")
        disconnect_btn.setObjectName("secondaryButton")
        disconnect_btn.clicked.connect(self._on_disconnect_api_account)
        open_live_btn = QPushButton("Open Live…")
        open_live_btn.setObjectName("secondaryButton")
        open_live_btn.setToolTip("Jump to Live Trading (unchanged path).")
        open_live_btn.clicked.connect(self._focus_live_dock)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(edit_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(assign_btn)
        btn_row.addWidget(connect_btn)
        btn_row.addWidget(fleet_btn)
        btn_row.addWidget(stop_api_btn)
        btn_row.addWidget(disconnect_btn)
        btn_row.addWidget(open_live_btn)
        btn_row.addStretch()
        root.addLayout(btn_row)

        self.api_accounts_count = QLabel("")
        self.api_accounts_count.setObjectName("sectionHint")
        root.addWidget(self.api_accounts_count)

        scroll.setWidget(wrap)
        QTimer.singleShot(0, self._refresh_api_accounts_table)
        QTimer.singleShot(0, self._on_api_engine_ping)
        return scroll

    def _save_api_account_store(self) -> None:
        try:
            save_api_accounts(API_ACCOUNTS_PATH, self._api_account_store)
        except Exception as exc:
            QMessageBox.warning(self, "API Accounts", f"Could not save accounts:\n{exc}")

    def _save_api_binding_store(self) -> None:
        try:
            save_api_bindings(API_BINDINGS_PATH, self._api_binding_store)
        except Exception as exc:
            QMessageBox.warning(self, "API Accounts", f"Could not save strategy bindings:\n{exc}")

    def _primary_binding_for_account(self, account_id: str) -> Optional[StrategyBinding]:
        rows = self._api_binding_store.by_account(account_id)
        for b in rows:
            if b.enabled:
                return b
        return rows[0] if rows else None

    def _selected_api_account(self) -> Optional[ApiAccount]:
        table = getattr(self, "api_accounts_table", None)
        if table is None or not _qt_widget_valid(table):
            return None
        rows = table.selectionModel().selectedRows() if table.selectionModel() else []
        if not rows:
            return None
        id_col = table.columnCount() - 1
        item = table.item(rows[0].row(), id_col)
        if item is None:
            return None
        return self._api_account_store.by_id(str(item.data(Qt.UserRole) or item.text() or ""))

    def _refresh_api_accounts_table(self, *_args) -> None:
        table = getattr(self, "api_accounts_table", None)
        if table is None or not _qt_widget_valid(table):
            return
        query = ""
        if hasattr(self, "api_accounts_search") and _qt_widget_valid(self.api_accounts_search):
            query = self.api_accounts_search.text().strip().lower()
        rows = list(self._api_account_store.accounts)
        if query:
            filtered = []
            for a in rows:
                bind = self._primary_binding_for_account(a.id)
                hay = " ".join(
                    [
                        a.name,
                        a.login,
                        a.server,
                        a.notes,
                        a.display_target(),
                        (bind.preset_file if bind else ""),
                        (bind.timeframe if bind else ""),
                    ]
                ).lower()
                if query in hay:
                    filtered.append(a)
            rows = filtered
        table.blockSignals(True)
        table.setRowCount(0)
        id_col = table.columnCount() - 1
        for acc in rows:
            r = table.rowCount()
            table.insertRow(r)
            on = QTableWidgetItem()
            on.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            on.setCheckState(Qt.Checked if acc.enabled else Qt.Unchecked)
            on.setData(Qt.UserRole, acc.id)
            table.setItem(r, 0, on)
            bind = self._primary_binding_for_account(acc.id)
            strat = (bind.preset_file if bind else "") or "—"
            tf = (bind.timeframe if bind else "") or "—"
            if bind is not None:
                order_label = {"market": "Market", "limit_entry": "Limit", "limit_offset": "Limit±offset"}
                tf = f"{tf} · {order_label.get(bind.order_mode, 'Market')}"
            for col, text in enumerate(
                [
                    acc.name,
                    (acc.login or "").strip() or "—",
                    (acc.server or "").strip() or "—",
                    strat,
                    tf,
                    acc.notes or "",
                ],
                start=1,
            ):
                item = QTableWidgetItem(str(text))
                item.setData(Qt.UserRole, acc.id)
                table.setItem(r, col, item)
            id_item = QTableWidgetItem(acc.id)
            id_item.setData(Qt.UserRole, acc.id)
            table.setItem(r, id_col, id_item)
            table.setRowHeight(r, 28)
        table.blockSignals(False)
        if hasattr(self, "api_accounts_count") and _qt_widget_valid(self.api_accounts_count):
            total = len(self._api_account_store.accounts)
            n_bind = len(self._api_binding_store.enabled_bindings())
            self.api_accounts_count.setText(
                f"{len(rows)} shown · {total} saved · {n_bind} strategy binding(s)"
            )


    def _on_api_accounts_item_changed(self, item: QTableWidgetItem) -> None:
        if item is None or item.column() != 0:
            return
        acc_id = str(item.data(Qt.UserRole) or "")
        acc = self._api_account_store.by_id(acc_id)
        if acc is None:
            return
        want = item.checkState() == Qt.Checked
        if bool(acc.enabled) == want:
            return
        acc.enabled = want
        self._save_api_account_store()

    def _on_add_api_account(self) -> None:
        dlg = ApiAccountDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        acc = dlg.values()
        self._api_account_store.upsert(acc)
        self._save_api_account_store()
        self._refresh_api_accounts_table()
        self._set_app_status(f"API account added: {acc.name}")

    def _on_edit_api_account(self) -> None:
        acc = self._selected_api_account()
        if acc is None:
            QMessageBox.information(self, "API Accounts", "Select an account row first.")
            return
        dlg = ApiAccountDialog(self, account=acc)
        if dlg.exec() != QDialog.Accepted:
            return
        updated = dlg.values()
        self._api_account_store.upsert(updated)
        self._save_api_account_store()
        self._refresh_api_accounts_table()
        self._set_app_status(f"API account updated: {updated.name}")

    def _on_remove_api_account(self) -> None:
        acc = self._selected_api_account()
        if acc is None:
            QMessageBox.information(self, "API Accounts", "Select an account row first.")
            return
        reply = QMessageBox.question(
            self,
            "Remove API account",
            f"Remove “{acc.name}” from the API Accounts table?",
        )
        if reply != QMessageBox.Yes:
            return
        self._api_account_store.remove(acc.id)
        self._api_binding_store.remove_for_account(acc.id)
        self._save_api_account_store()
        self._save_api_binding_store()
        self._refresh_api_accounts_table()

    def _on_assign_api_strategy(self) -> None:
        acc = self._selected_api_account()
        if acc is None:
            QMessageBox.information(self, "API Accounts", "Select an account row first.")
            return
        existing = self._primary_binding_for_account(acc.id)
        dlg = ApiStrategyAssignDialog(
            self,
            account=acc,
            binding=existing,
            presets_dir=PRESETS_DIR,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        binding = dlg.values()
        # Replace prior bindings for this account (one strategy per account for v1)
        self._api_binding_store.remove_for_account(acc.id)
        self._api_binding_store.upsert(binding)
        self._save_api_binding_store()
        self._refresh_api_accounts_table()
        self._set_app_status(
            f"API strategy: {acc.name} → {binding.preset_file} @ {binding.timeframe}"
        )

    def _on_start_api_fleet(self) -> None:
        """C++ isolated terminals (staggered) + parallel strategy workers with saved presets."""
        if not self._api_binding_store.enabled_bindings():
            QMessageBox.information(
                self,
                "API Accounts",
                "No enabled accounts with a strategy binding.\n"
                "Add an account, Assign strategy (preset + timeframe), then Start trading.",
            )
            return
        missing_pw = []
        by_id = {a.id: a for a in self._api_account_store.accounts}
        for b in self._api_binding_store.enabled_bindings():
            acc = by_id.get(b.account_id)
            if acc is None or not acc.enabled:
                continue
            if not (acc.password or "").strip():
                missing_pw.append(acc.name or acc.id)
        if missing_pw:
            QMessageBox.warning(
                self,
                "API Accounts",
                "Enter the password (Edit account) for:\n• " + "\n• ".join(missing_pw[:8])
                + "\n\nIt is saved encrypted on this PC, so you only enter it once.",
            )
            return

        install = self._resolve_api_runtime_path()
        result = start_api_trading_parallel(
            accounts=self._api_account_store,
            bindings=self._api_binding_store,
            handles=self._api_handles,
            presets_dir=PRESETS_DIR,
            journal_dir=os.path.join(LIVE_JOURNAL_DIR, "api"),
            install_terminal_path=install,
            engine=getattr(self, "_api_engine", None) or HeadlessEngineClient(),
            stagger_ms=DEFAULT_STAGGER_MS,
            log=lambda m: self._live_log(m, account_id=""),
            shared_live_settings=shared_live_settings_from(self._build_live_run_config()),
            ensure_engine=self._api_engine_process.ensure_running,
        )
        self._on_api_engine_ping()
        # Poll API worker events with Live workers
        if hasattr(self, "_live_health_timer") and not self._live_health_timer.isActive():
            self._live_health_timer.start()
        if result.ok and not result.warnings:
            QMessageBox.information(self, "API Accounts", result.message)
        else:
            body = result.message
            if result.warnings:
                body += "\n\n" + "\n\n".join(result.warnings)
            QMessageBox.warning(self, "API Accounts", body)
        self._set_app_status(result.message)

    def _on_stop_api_trading(self) -> None:
        stop_api_trading(
            self._api_handles,
            log=lambda m: self._live_log(m, account_id=""),
        )
        self._set_app_status("API strategy workers stopped")
        QMessageBox.information(
            self,
            "API Accounts",
            "Stopped API strategy workers.\n"
            "Use Disconnect (per row) or the C++ engine to kill terminals if needed.",
        )

    def _api_mt5_path(self) -> str:
        try:
            saved = str(self._settings.value("api/mt5_path", "") or "").strip()
        except Exception:
            saved = ""
        if saved:
            return saved
        return ""

    def _persist_api_mt5_path(self, path: str) -> None:
        path = (path or "").strip()
        try:
            self._settings.setValue("api/mt5_path", path)
        except Exception:
            pass
        client = getattr(self, "_api_engine", None) or HeadlessEngineClient()
        if path:
            client.set_mt5_path(path)

    def _resolve_api_runtime_path(self, account: Optional[ApiAccount] = None) -> str:
        """Silent path resolve for Connect — never shown in the Accounts UI."""
        path = ""
        if account is not None:
            path = (account.terminal_path or "").strip()
        if not path:
            path = self._api_mt5_path()
        if path:
            return path
        client = getattr(self, "_api_engine", None) or HeadlessEngineClient()
        st = client.discover_path()
        path = (st.path or "").strip()
        if not path:
            try:
                from API.service import list_mt5_installs_windows

                installs = list_mt5_installs_windows()
                if installs:
                    path = installs[0]
            except Exception:
                path = ""
        if not path:
            path = (discover_mt5_path_windows() or "").strip()
        if path:
            self._persist_api_mt5_path(path)
        return path

    def _on_api_engine_ping(self) -> None:
        label = getattr(self, "api_engine_status", None)
        client = getattr(self, "_api_engine", None) or HeadlessEngineClient()
        status = client.health()
        online = status.reachable and status.ok
        if label is not None and _qt_widget_valid(label):
            if online:
                msg = "API service: online"
            else:
                msg = "API service: starts automatically when you Connect or Start trading"
            label.setText(msg)
            label.setToolTip(status.detail or status.message)
            label.setProperty("tone", "connected" if online else "idle")
        return status

    def _on_connect_api_account(self) -> None:
        acc = self._selected_api_account()
        if acc is None:
            QMessageBox.information(self, "API Accounts", "Select an account row first.")
            return
        if not acc.enabled:
            QMessageBox.warning(self, "API Accounts", "Enable the account (On) before connecting.")
            return
        client = getattr(self, "_api_engine", None) or HeadlessEngineClient()
        if not acc.login or not acc.server:
            QMessageBox.warning(
                self,
                "API Accounts",
                "Fill in Login and Server for this account.",
            )
            return
        if not (acc.password or "").strip():
            QMessageBox.warning(
                self,
                "API Accounts",
                "Enter the account password (Edit account). It is saved encrypted on this PC.",
            )
            return
        runtime_path = self._resolve_api_runtime_path(acc)
        if not runtime_path:
            QMessageBox.warning(
                self,
                "API Accounts",
                "Could not attach this account on this machine.\n"
                "Install the broker trading platform once, then try Connect again.",
            )
            return
        # Normalize legacy cloud rows to broker API on connect.
        acc.kind = KIND_HEADLESS
        eng_st = self._api_engine_process.ensure_running()
        if not (eng_st.reachable and eng_st.ok):
            self._on_api_engine_ping()
            QMessageBox.warning(
                self, "API Accounts", f"MT5 API engine not available.\n{eng_st.message}",
            )
            return
        _portable, note = prepare_portable_terminal(acc.id, runtime_path)
        self._live_log(f"[API] {acc.name}: {note}", account_id="")
        payload = build_connect_payload(
            account_id=acc.id,
            name=acc.name,
            login=acc.login,
            password=acc.password,
            server=acc.server,
            terminal_path=runtime_path,
        )
        status = client.request_connect_account(payload)
        self._on_api_engine_ping()
        if status.reachable and status.ok:
            QMessageBox.information(
                self,
                "API Accounts",
                f"Terminal opened for {acc.name}\n{acc.display_target()}\n"
                "Start trading logs in and runs the assigned strategy.",
            )
        else:
            QMessageBox.warning(
                self,
                "API Accounts",
                f"Could not open the terminal for this account.\n{status.message}",
            )

    def _on_disconnect_api_account(self) -> None:
        acc = self._selected_api_account()
        if acc is None:
            QMessageBox.information(self, "API Accounts", "Select an account row first.")
            return
        client = getattr(self, "_api_engine", None) or HeadlessEngineClient()
        status = client.request_disconnect_account(acc.id)
        self._on_api_engine_ping()
        QMessageBox.information(self, "API Accounts", status.message or status.detail or "Done")

    def _focus_live_dock(self) -> None:
        if hasattr(self, "live_dock") and self.live_dock is not None:
            self.live_dock.show()
            self.live_dock.raise_()

    def _build_live_panel(self) -> QWidget:
        """Single Live Trading dock — structured layout that scrolls inside the panel."""
        self._init_live_trading_widgets()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        wrap = QWidget()
        root = QVBoxLayout(wrap)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        hero = QFrame()
        hero.setObjectName("liveHero")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(12, 10, 12, 10)
        hero_layout.setSpacing(6)
        title = QLabel("Live trading")
        title.setObjectName("liveHeroTitle")
        hero_layout.addWidget(title)
        steps = QHBoxLayout()
        steps.setSpacing(14)
        for text in ("1 · This Live tab = one MT5 login", "2 · Add slots (TF / magic)", "3 · Dry run, then Start"):
            chip = QLabel(text)
            chip.setObjectName("liveStepChip")
            steps.addWidget(chip)
        steps.addStretch()
        hero_layout.addLayout(steps)
        hero_layout.addWidget(self._make_info_icon(
            "Add account opens another Live tab here (same Results / Parameters).\n"
            "Slot = one timeframe + magic on this login.\n"
            "Settings… = orders and safety — not the MT5 password.\n"
            "Each Live account runs in its own worker process so two MT5 logins "
            "can trade in parallel. Use a separate terminal path per account.",
            label="How Live works",
        ))
        root.addWidget(hero)

        name_bar = QFrame()
        name_bar.setObjectName("liveControlBar")
        name_layout = QHBoxLayout(name_bar)
        name_layout.setContentsMargins(10, 8, 10, 8)
        acc_lbl = QLabel("This account")
        acc_lbl.setToolTip("This Live tab is one MT5 login. Add account opens a new Live tab.")
        name_layout.addWidget(acc_lbl)
        self.live_primary_account_label = QLabel("Primary")
        self.live_primary_account_label.setObjectName("liveHeroTitle")
        name_layout.addWidget(self.live_primary_account_label, 1)
        root.addWidget(name_bar)

        root.addWidget(self._make_account_status_strip(self._primary_live_account_id))
        root.addWidget(self._make_account_ops_bar(
            self._primary_live_account_id,
            connect_btn=self.live_connect_btn,
            disconnect_btn=self.live_disconnect_btn,
            start_btn=self.live_start_btn,
            start_all_btn=self.live_start_all_btn,
            stop_btn=self.live_stop_btn,
        ))
        # Keep legacy status label for connect/disconnect text updates, but hide it —
        # chips replace the big badge for day-to-day scanning.
        self.live_status_label.setVisible(False)

        self.live_edit_account_btn = QPushButton("Edit MT5…")
        self.live_edit_account_btn.setObjectName("secondaryButton")
        self.live_edit_account_btn.setToolTip("Login, password, server, terminal path for this tab.")
        self.live_edit_account_btn.clicked.connect(
            lambda: self._on_edit_live_account(self._primary_live_account_id)
        )
        self.live_add_account_btn = QPushButton("Add account")
        self.live_add_account_btn.setObjectName("secondaryButton")
        self.live_add_account_btn.setToolTip("Opens a new Live tab for another MT5 login.")
        self.live_add_account_btn.clicked.connect(self._on_add_live_account)
        self.live_settings_btn = QPushButton("Settings…")
        self.live_settings_btn.setObjectName("secondaryButton")
        self.live_settings_btn.setToolTip("Order type, safety caps, poll/history — not MT5 login.")
        self.live_settings_btn.clicked.connect(self._open_live_settings)
        self.live_dry_run_cb = QCheckBox("Dry run (no orders)")
        _pri = self._live_desk.account_by_id(self._primary_live_account_id)
        self.live_dry_run_cb.setChecked(bool(getattr(_pri, "dry_run", True)) if _pri else True)
        self.live_dry_run_cb.setToolTip(
            "This account only — signals are logged, MT5 orders are not sent. "
            "Does not change dry-run on other Live tabs."
        )
        self.live_dry_run_cb.toggled.connect(self._on_live_dry_run_checkbox)
        self._live_account_dry[self._primary_live_account_id] = self.live_dry_run_cb
        root.addWidget(self._make_account_advanced_box(
            "Advanced (dry run · settings · MT5)",
            [
                self.live_dry_run_cb,
                self.live_settings_btn,
                self.live_edit_account_btn,
                self.live_add_account_btn,
            ],
        ))

        desk_box = QGroupBox("Slots on this account")
        desk_layout = QVBoxLayout(desk_box)
        desk_layout.addWidget(self._make_info_icon(
            "Each row is one bot on this MT5 login.\n"
            "Edit slot → assign a Strategy preset (save from Parameters first) so the Strategy column shows what runs.\n"
            "Start live = selected row. Start all = every stopped slot. Stop live = all running slots.",
            label="How slots work",
        ))
        desk_btns = QHBoxLayout()
        self.live_add_slot_btn = QPushButton("Add slot")
        self.live_add_slot_btn.setObjectName("secondaryButton")
        self.live_add_slot_btn.clicked.connect(
            lambda: self._on_add_live_slot(self._primary_live_account_id)
        )
        self.live_edit_slot_btn = QPushButton("Edit slot")
        self.live_edit_slot_btn.setObjectName("secondaryButton")
        self.live_edit_slot_btn.clicked.connect(
            lambda: self._on_edit_live_slot(self._primary_live_account_id)
        )
        self.live_remove_slot_btn = QPushButton("Remove slot")
        self.live_remove_slot_btn.setObjectName("secondaryButton")
        self.live_remove_slot_btn.clicked.connect(
            lambda: self._on_remove_live_slot(self._primary_live_account_id)
        )
        desk_btns.addWidget(self.live_add_slot_btn)
        desk_btns.addWidget(self.live_edit_slot_btn)
        desk_btns.addWidget(self.live_remove_slot_btn)
        desk_btns.addStretch()
        desk_layout.addLayout(desk_btns)
        self.live_desk_table = QTableWidget(0, 8)
        self.live_desk_table.setHorizontalHeaderLabels(
            ["Alert", "Slot", "Symbol", "TF", "Strategy", "Magic", "Lots", "Status"]
        )
        self.live_desk_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.live_desk_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.live_desk_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.live_desk_table.verticalHeader().setVisible(False)
        self.live_desk_table.horizontalHeader().setStretchLastSection(True)
        self.live_desk_table.setMaximumHeight(180)
        self.live_desk_table.itemSelectionChanged.connect(
            lambda: self._on_live_desk_selection_changed(self._primary_live_account_id)
        )
        self.live_desk_table.cellDoubleClicked.connect(
            lambda *_: self._on_edit_live_slot(self._primary_live_account_id)
        )
        desk_layout.addWidget(self.live_desk_table)
        root.addWidget(desk_box)

        self.live_config_summary = self._make_info_icon(
            "Connect MT5, pick a slot, then Start. Hover or click ℹ for live status.",
            label="This tab status",
        )
        root.addWidget(self.live_config_summary)

        strat_box = QGroupBox("Strategy")
        strat_layout = QVBoxLayout(strat_box)
        pat_row = QHBoxLayout()
        pat_row.addWidget(QLabel("Pattern"))
        pat_row.addWidget(self.live_pattern_combo, 1)
        refresh_strat_btn = QPushButton("Refresh")
        refresh_strat_btn.setObjectName("secondaryButton")
        refresh_strat_btn.setFixedWidth(88)
        refresh_strat_btn.clicked.connect(self._refresh_live_strategy_summary)
        pat_row.addWidget(refresh_strat_btn)
        apply_live_btn = QPushButton("Apply to live")
        apply_live_btn.setObjectName("secondaryButton")
        apply_live_btn.setFixedWidth(100)
        apply_live_btn.setToolTip(
            "Push current Parameters to the selected running slot (or all running slots). "
            "Start another slot after changing Parameters if you want a different strategy."
        )
        apply_live_btn.clicked.connect(self._apply_parameters_to_live)
        pat_row.addWidget(apply_live_btn)
        verify_btn = QPushButton("Verify rules")
        verify_btn.setObjectName("secondaryButton")
        verify_btn.setFixedWidth(96)
        verify_btn.setToolTip("Self-test: green bar → Green direction, red bar → Red direction.")
        verify_btn.clicked.connect(self._verify_hammer_direction_rules)
        pat_row.addWidget(verify_btn)
        strat_layout.addLayout(pat_row)
        strat_layout.addWidget(self.live_strategy_summary)
        root.addWidget(strat_box)

        log_box = QGroupBox("Activity log (this account)")
        log_layout = QVBoxLayout(log_box)
        self.live_log_view.setMinimumHeight(120)
        self.live_log_view.setMaximumHeight(200)
        log_layout.addWidget(self.live_log_view)
        root.addWidget(log_box)

        scroll.setWidget(wrap)
        QTimer.singleShot(0, self._refresh_live_desk_tables)
        return scroll

    def _set_status_chip(self, chip: QLabel, text: str, tone: str = "idle") -> None:
        if chip is None or not _qt_widget_valid(chip):
            return
        chip.setText(text)
        chip.setProperty("tone", tone)
        chip.style().unpolish(chip)
        chip.style().polish(chip)

    def _make_account_status_strip(self, account_id: str) -> QFrame:
        bar = QFrame()
        bar.setObjectName("liveControlBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        chips = {}
        for key, tip in (
            ("mt5", "MT5 connection for this Live tab"),
            ("bots", "How many slots are running on this account"),
            ("risk", "Max daily loss ($) for this account"),
            ("flatten", "Clock flatten time (system clock)"),
        ):
            chip = QLabel("—")
            chip.setObjectName("liveStatusChip")
            chip.setToolTip(tip)
            chip.setProperty("tone", "idle")
            layout.addWidget(chip)
            chips[key] = chip
        layout.addStretch()
        self._live_account_status_chips[account_id] = chips
        self._refresh_account_status_strip(account_id)
        return bar

    def _refresh_account_status_strip(self, account_id: str) -> None:
        chips = self._live_account_status_chips.get(account_id) or {}
        if not chips:
            return
        acc = self._live_desk.account_by_id(account_id)
        slots = self._live_desk.slots_for_account(account_id)
        nrun = sum(1 for s in slots if s.id in self._live_workers)
        connected = self._account_connected(account_id)
        if connected:
            self._set_status_chip(chips.get("mt5"), "MT5 · connected", "ok")
        elif self._any_account_worker_connected() or self.mt5_broker.is_connected:
            self._set_status_chip(chips.get("mt5"), "MT5 · other account", "idle")
        else:
            self._set_status_chip(chips.get("mt5"), "MT5 · idle", "idle")
        if nrun:
            self._set_status_chip(
                chips.get("bots"), f"Bots · {nrun}/{len(slots)} running", "run",
            )
        else:
            self._set_status_chip(
                chips.get("bots"), f"Bots · 0/{len(slots)} running", "idle",
            )
        risk = float(getattr(acc, "max_daily_loss_usd", 0) or 0) if acc else 0.0
        self._set_status_chip(
            chips.get("risk"),
            f"Risk · ${risk:g}" if risk > 0 else "Risk · off",
            "ok" if risk > 0 else "warn",
        )
        flatten = (acc.flatten_hhmm if acc else "") or ""
        if flatten.strip():
            self._set_status_chip(chips.get("flatten"), f"Flatten · {flatten}", "warn")
        else:
            self._set_status_chip(chips.get("flatten"), "Flatten · off", "idle")

    def _make_account_ops_bar(
        self,
        account_id: str,
        *,
        connect_btn: QPushButton,
        disconnect_btn: QPushButton,
        start_btn: QPushButton,
        stop_btn: QPushButton,
        start_all_btn: Optional[QPushButton] = None,
    ) -> QFrame:
        """One operator strip: Connect · Start · Start all · Stop · Emergency · Flatten clock."""
        bar = QFrame()
        bar.setObjectName("liveControlBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        layout.addWidget(connect_btn)
        layout.addWidget(disconnect_btn)
        layout.addWidget(start_btn)
        if start_all_btn is not None:
            layout.addWidget(start_all_btn)
        layout.addWidget(stop_btn)

        emerg = QPushButton("Emergency close")
        emerg.setObjectName("secondaryButton")
        emerg.setToolTip(
            "Close every MT5 position tagged with this account’s magic series, then stop its slots."
        )
        emerg.clicked.connect(lambda: self._emergency_flatten_account(account_id))
        layout.addWidget(emerg)

        layout.addWidget(QLabel("Flatten"))
        time_edit = QTimeEdit()
        time_edit.setDisplayFormat("HH:mm")
        acc = self._live_desk.account_by_id(account_id)
        hhmm = (acc.flatten_hhmm if acc else "") or ""
        parsed = QTime(15, 55)
        if hhmm and ":" in hhmm:
            try:
                h, m = hhmm.split(":")[:2]
                parsed = QTime(int(h), int(m))
            except ValueError:
                parsed = QTime(15, 55)
        time_edit.setTime(parsed)
        on = QCheckBox("On")
        on.setToolTip("Enable system-clock flatten for this account")
        on.setChecked(bool(hhmm.strip()))

        def _save_flatten(_=None, acc_id=account_id, te=time_edit, cb=on):
            a = self._live_desk.account_by_id(acc_id)
            if a is None:
                return
            a.flatten_hhmm = te.time().toString("HH:mm") if cb.isChecked() else ""
            self._save_live_desk()
            self._refresh_account_status_strip(acc_id)
            self._refresh_live_manager_if_open()

        time_edit.timeChanged.connect(_save_flatten)
        on.toggled.connect(_save_flatten)
        layout.addWidget(time_edit)
        layout.addWidget(on)
        layout.addStretch()
        return bar

    def _make_account_advanced_box(self, title: str, widgets: list) -> QWidget:
        """Collapsible Advanced row that HIDES (does not disable) children when closed.

        A checkable QGroupBox disables Dry run / Settings when unchecked — that broke Live.
        """
        wrap = QFrame()
        wrap.setObjectName("liveControlBar")
        outer = QVBoxLayout(wrap)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        toggle = QToolButton()
        toggle.setObjectName("liveAdvancedToggle")
        toggle.setCheckable(True)
        toggle.setChecked(True)  # open by default so Dry run / Settings are usable immediately
        toggle.setToolButtonStyle(Qt.ToolButtonTextOnly)
        toggle.setAutoRaise(True)
        toggle.setCursor(Qt.PointingHandCursor)
        toggle.setToolTip("Show or hide Dry run, Settings, and MT5 account tools")

        body = QWidget()
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(8)
        for w in widgets:
            if w is None:
                continue
            w.setEnabled(True)
            row.addWidget(w)
        row.addStretch()

        def _apply(checked: bool, t=toggle, b=body, label=title, kids=widgets):
            b.setVisible(bool(checked))
            t.setText(("▾  " if checked else "▸  ") + label)
            for child in kids:
                if child is not None and _qt_widget_valid(child):
                    child.setEnabled(True)

        toggle.toggled.connect(_apply)
        _apply(True)
        outer.addWidget(toggle)
        outer.addWidget(body)
        return wrap

    def _make_info_icon(self, tip: str, *, label: str = "") -> QWidget:
        """Compact ℹ control — long help lives in the tooltip, not a wall of text."""
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        if label:
            lbl = QLabel(label)
            lbl.setObjectName("sectionHint")
            lay.addWidget(lbl)
        btn = QToolButton()
        btn.setObjectName("infoHintButton")
        btn.setText("ℹ")
        btn.setAutoRaise(True)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(tip)
        btn.setFixedSize(22, 22)
        btn.setToolTipDuration(60000)

        def _show_tip(_checked=False, b=btn):
            text = b.toolTip() or ""
            if not text:
                return
            QToolTip.showText(b.mapToGlobal(b.rect().bottomLeft()), text, b)

        btn.clicked.connect(_show_tip)
        lay.addWidget(btn)
        lay.addStretch(1)
        # Keep a handle so dynamic tips (preview) can update later
        row._info_button = btn  # type: ignore[attr-defined]
        return row

    def _set_info_tip(self, host: QWidget, tip: str) -> None:
        btn = getattr(host, "_info_button", None)
        if btn is not None and _qt_widget_valid(btn):
            btn.setToolTip(tip or "")

    def _set_tolerance_hint(self, tip: str) -> None:
        """Update the ℹ tooltip for Signal Shape / Pattern preview help."""
        host = getattr(self, "tolerance_hint_info", None)
        if host is not None:
            self._set_info_tip(host, tip)
        label = getattr(self, "tolerance_hint_label", None)
        if label is not None and _qt_widget_valid(label):
            label.setText(tip or "")

    def _make_account_kill_bar(self, account_id: str) -> QFrame:
        """Legacy helper — ops bar without connect/start (prefer _make_account_ops_bar)."""
        emerg_only = QFrame()
        emerg_only.setObjectName("liveControlBar")
        layout = QHBoxLayout(emerg_only)
        layout.setContentsMargins(10, 8, 10, 8)
        emerg = QPushButton("Emergency close")
        emerg.setObjectName("secondaryButton")
        emerg.clicked.connect(lambda: self._emergency_flatten_account(account_id))
        layout.addWidget(emerg)
        layout.addStretch()
        return emerg_only

    def _build_extra_live_panel(self, account_id: str) -> QWidget:
        """Per-account Live tab — slots and Connect only. Parameters / Results stay shared."""
        acc = self._live_desk.account_by_id(account_id)
        name = acc.name if acc else "Account"
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        wrap = QWidget()
        root = QVBoxLayout(wrap)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        hero = QFrame()
        hero.setObjectName("liveHero")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(12, 10, 12, 10)
        title = QLabel(f"Live trading · {name}")
        title.setObjectName("liveHeroTitle")
        hero_layout.addWidget(title)
        hero_layout.addWidget(self._make_info_icon(
            "This tab is only this MT5 login.\n"
            "Backtest Parameters and Results stay shared.\n"
            "Each account uses its own worker process — connect several accounts "
            "in parallel (separate MT5 terminal path recommended).",
            label="How this Live tab works",
        ))
        root.addWidget(hero)

        connect_btn = QPushButton("Connect MT5")
        connect_btn.setObjectName("secondaryButton")
        connect_btn.clicked.connect(lambda: self._on_live_connect_account(account_id))
        disconnect_btn = QPushButton("Disconnect")
        disconnect_btn.setObjectName("secondaryButton")
        disconnect_btn.clicked.connect(lambda: self._on_live_disconnect_account(account_id))
        start_btn = QPushButton("Start live")
        start_btn.setObjectName("liveStartButton")
        start_btn.setToolTip("Start the selected slot on this Live tab.")
        start_btn.clicked.connect(lambda: self._on_live_start_account(account_id))
        start_all_btn = QPushButton("Start all")
        start_all_btn.setObjectName("liveStartButton")
        start_all_btn.setToolTip(
            "Start every stopped slot on this Live tab (mirrors Stop live)."
        )
        start_all_btn.clicked.connect(lambda: self._on_live_start_all_for_account(account_id))
        stop_btn = QPushButton("Stop live")
        stop_btn.setObjectName("secondaryButton")
        stop_btn.setEnabled(False)
        stop_btn.clicked.connect(lambda: self._stop_live_slots_for_account(account_id))
        self._live_stop_buttons[account_id] = stop_btn

        root.addWidget(self._make_account_status_strip(account_id))
        root.addWidget(self._make_account_ops_bar(
            account_id,
            connect_btn=connect_btn,
            disconnect_btn=disconnect_btn,
            start_btn=start_btn,
            start_all_btn=start_all_btn,
            stop_btn=stop_btn,
        ))

        status = QLabel("MT5: not connected")
        status.setObjectName("liveStatusBadge")
        status.setVisible(False)
        root.addWidget(status)

        edit_btn = QPushButton("Edit MT5…")
        edit_btn.setObjectName("secondaryButton")
        edit_btn.clicked.connect(lambda: self._on_edit_live_account(account_id))
        settings_btn = QPushButton("Settings…")
        settings_btn.setObjectName("secondaryButton")
        settings_btn.setToolTip("Shared order type and safety — not this account’s password.")
        settings_btn.clicked.connect(self._open_live_settings)
        dry_cb = QCheckBox("Dry run (no orders)")
        dry_cb.setChecked(bool(getattr(acc, "dry_run", True)))
        dry_cb.setToolTip(
            "This account only — turning dry-run off here does not arm other Live tabs."
        )
        dry_cb.toggled.connect(self._on_live_dry_run_checkbox)
        self._live_account_dry[account_id] = dry_cb
        root.addWidget(self._make_account_advanced_box(
            "Advanced (dry run · settings · MT5)",
            [dry_cb, settings_btn, edit_btn],
        ))

        desk_box = QGroupBox("Slots on this account")
        desk_layout = QVBoxLayout(desk_box)
        desk_layout.addWidget(self._make_info_icon(
            "Select a row, then Start live — or Start all for every stopped slot.\n"
            "Edit slot → assign a saved preset.json so Strategy column shows the strategy. "
            "Timeframe is set on the slot.",
            label="How slots work",
        ))
        btns = QHBoxLayout()
        add_slot = QPushButton("Add slot")
        add_slot.setObjectName("secondaryButton")
        add_slot.clicked.connect(lambda: self._on_add_live_slot(account_id))
        edit_slot = QPushButton("Edit slot")
        edit_slot.setObjectName("secondaryButton")
        edit_slot.clicked.connect(lambda: self._on_edit_live_slot(account_id))
        remove_slot = QPushButton("Remove slot")
        remove_slot.setObjectName("secondaryButton")
        remove_slot.clicked.connect(lambda: self._on_remove_live_slot(account_id))
        btns.addWidget(add_slot)
        btns.addWidget(edit_slot)
        btns.addWidget(remove_slot)
        btns.addStretch()
        desk_layout.addLayout(btns)
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels(
            ["Alert", "Slot", "Symbol", "TF", "Strategy", "Magic", "Lots", "Status"]
        )
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(True)
        table.setMaximumHeight(180)
        table.itemSelectionChanged.connect(
            lambda: self._on_live_desk_selection_changed(account_id)
        )
        table.cellDoubleClicked.connect(lambda *_: self._on_edit_live_slot(account_id))
        desk_layout.addWidget(table)
        root.addWidget(desk_box)

        summary = self._make_info_icon(
            "Connect this tab to use this login. Hover or click ℹ for status.",
            label="This tab status",
        )
        root.addWidget(summary)

        strat = QLabel("Strategy: shared Backtest Parameters (open that tab to change pattern / indicators).")
        strat.setWordWrap(True)
        strat.setObjectName("liveSummaryCard")
        strat.setTextFormat(Qt.RichText)
        self._live_strategy_mirrors.append(strat)
        root.addWidget(strat)

        log_box = QGroupBox("Activity log (this account)")
        log_layout = QVBoxLayout(log_box)
        log_view = QPlainTextEdit()
        log_view.setObjectName("liveLogConsole")
        log_view.setReadOnly(True)
        log_view.setMinimumHeight(100)
        log_view.setMaximumHeight(160)
        log_view.setPlaceholderText(
            "This tab’s log only — other Live accounts have their own console.\n"
            f"Also saved under logs/live/accounts/…"
        )
        log_layout.addWidget(log_view)
        root.addWidget(log_box)
        self._register_live_account_log_view(account_id, log_view)

        self._live_account_tables[account_id] = table
        self._live_account_status[account_id] = status
        self._live_account_summaries[account_id] = summary

        scroll.setWidget(wrap)
        return scroll

    def _init_live_trading_widgets(self):
        """Create live widgets once (single parent tree in _build_live_panel)."""
        if getattr(self, "_live_widgets_initialized", False):
            return
        self._live_widgets_initialized = True

        self.live_pattern_combo = QComboBox()
        self.live_pattern_combo.addItems(list(PATTERN_REGISTRY.keys()))
        self.live_pattern_combo.setToolTip(
            "Mirrors Parameters → Pattern. Live reads all shape, entry/exit, RR/SL, and "
            "indicator fields from the Parameters panel when you click Start live."
        )
        self.live_pattern_combo.currentTextChanged.connect(self._on_live_pattern_combo_changed)

        self.live_strategy_summary = QLabel("Loading strategy summary…")
        self.live_strategy_summary.setWordWrap(True)
        self.live_strategy_summary.setObjectName("liveSummaryCard")
        self.live_strategy_summary.setTextFormat(Qt.RichText)

        self.live_mt5_path = QLineEdit()
        self.live_mt5_path.setPlaceholderText("Optional if MT5 is already running")
        self.live_login = QLineEdit()
        self.live_password = QLineEdit()
        self.live_password.setEchoMode(QLineEdit.Password)
        self.live_server = QLineEdit()

        self.live_symbol = QLineEdit("XAUUSD")
        self.live_timeframe = QComboBox()
        self.live_timeframe.addItems(TIMEFRAME_LABELS)
        self.live_volume = QLineEdit("0.01")
        self.live_magic = QLineEdit("88001001")
        self.live_max_positions = QLineEdit("1")
        self.live_poll_sec = QLineEdit("2")

        self.live_demo_only = QCheckBox("Optional: restrict to demo accounts only")
        self.live_demo_only.setChecked(False)
        self.live_max_daily_trades = QLineEdit("10")
        self.live_max_daily_loss = QLineEdit("100")
        self.live_min_minutes_between = QLineEdit("5")
        self.live_max_spread = QLineEdit("50")
        self.live_max_lot_cap = QLineEdit("0.10")
        self.live_max_lot_cap.setToolTip("Hard ceiling on volume sent to MT5.")

        self.live_history_bars = QLineEdit("400")
        self.live_history_bars.setToolTip("Bars fetched from MT5 for signal calculation.")

        self.live_order_mode = QComboBox()
        for mode_id, label in LIVE_ORDER_MODES:
            self.live_order_mode.addItem(label, mode_id)
        self.live_limit_offset = QLineEdit("0")
        self.live_max_entry_deviation = QLineEdit("200")
        self.live_max_entry_deviation.setToolTip(
            "If strategy entry is farther than this many points from bid/ask, "
            "live sends a market order at current price with SL kept on the strategy "
            "stop (buffer intact) and TP rebuilt from the fill RR."
        )
        self.live_limit_offset_from_market = QCheckBox("Limit offset from current bid/ask (not candle entry)")
        self.live_limit_offset_from_market.setChecked(True)
        self.live_limit_offset_from_market.setToolTip(
            "When order type is Limit — entry ± offset, base the limit on live tick price instead of backtest entry."
        )
        self.live_deviation = QLineEdit("20")
        self.live_order_comment = QLineEdit("HammerDashboard")

        self.live_fallback_market = QCheckBox("If limit order fails, try market once")
        self.live_fallback_market.setToolTip(
            "When order type is limit and MT5 rejects the pending order, send one market order instead."
        )
        self.live_warn_tf_mismatch = QCheckBox("Warn if live timeframe is not enabled in backtest")
        self.live_warn_tf_mismatch.setChecked(True)
        self.live_warn_tf_mismatch.setToolTip(
            "On Start live, remind you if the live chart TF is unchecked in Parameters → Timeframes."
        )

        self.live_telegram_enabled = QCheckBox("Send Telegram alerts for all order events")
        self.live_telegram_enabled.setToolTip(
            "Send Telegram messages for real orders, dry run, failed orders, and safety blocks."
        )
        self.live_telegram_token = QLineEdit()
        self.live_telegram_token.setEchoMode(QLineEdit.Password)
        self.live_telegram_token.setPlaceholderText("From @BotFather")
        self.live_telegram_chat_id = QLineEdit()
        self.live_telegram_chat_id.setPlaceholderText("Your numeric chat id")
        self.live_telegram_chat_id.setToolTip(
            "Message @userinfobot on Telegram to get your numeric chat id."
        )
        self.live_telegram_status = QLabel("Off")
        self.live_telegram_status.setObjectName("liveNotifyStatus")
        self.live_telegram_enabled.toggled.connect(
            self._refresh_live_telegram_status, Qt.ConnectionType.UniqueConnection
        )
        # Apply on Save in Notifications dialog — not on every keystroke (avoids UI stalls).

        self.live_settings_strategy_info = QLabel("Strategy summary will appear when you open Settings.")
        self.live_settings_strategy_info.setWordWrap(True)
        self.live_settings_strategy_info.setTextFormat(Qt.RichText)

        self.live_mt5_path.setToolTip("Full path to terminal64.exe — leave empty if MT5 is already running.")
        self.live_login.setToolTip("MT5 account number (optional if terminal is already logged in).")
        self.live_magic.setToolTip("Unique ID on orders — use one magic per strategy/bot.")
        self.live_poll_sec.setToolTip("How often to poll MT5 for new bars (seconds). 1–5 is typical.")
        self.live_max_spread.setToolTip(
            "Block orders when spread exceeds this (in points). "
            "Per Live account — change anytime while that account is live (no Stop needed)."
        )
        self.live_min_minutes_between.setToolTip("Minimum minutes between filled orders. Use 0 while testing.")
        self.live_demo_only.setToolTip("When checked, Start live refuses a real/live MT5 account.")

        host = getattr(self, "_live_settings_host", None)
        if host is not None:
            for w in self._live_settings_field_widgets():
                w.setParent(host)
        notify_host = getattr(self, "_live_notifications_host", None)
        if notify_host is not None:
            for w in self._live_notifications_field_widgets():
                w.setParent(notify_host)

        self.live_connect_btn = QPushButton("Connect MT5")
        self.live_connect_btn.setObjectName("secondaryButton")
        self.live_connect_btn.clicked.connect(
            lambda: self._on_live_connect_account(self._primary_live_account_id)
        )
        self.live_disconnect_btn = QPushButton("Disconnect")
        self.live_disconnect_btn.setObjectName("secondaryButton")
        self.live_disconnect_btn.clicked.connect(self._on_live_disconnect)
        self.live_start_btn = QPushButton("Start live")
        self.live_start_btn.setObjectName("liveStartButton")
        self.live_start_btn.setToolTip(
            "Start the selected slot on this Live tab. "
            "Assign a Strategy preset on Edit slot so you can see which strategy runs."
        )
        self.live_start_btn.clicked.connect(
            lambda: self._on_live_start_account(self._primary_live_account_id)
        )
        self.live_start_all_btn = QPushButton("Start all")
        self.live_start_all_btn.setObjectName("liveStartButton")
        self.live_start_all_btn.setToolTip(
            "Start every stopped slot on this Live tab (same as Stop live stopping all)."
        )
        self.live_start_all_btn.clicked.connect(
            lambda: self._on_live_start_all_for_account(self._primary_live_account_id)
        )
        self.live_stop_btn = QPushButton("Stop live")
        self.live_stop_btn.setObjectName("secondaryButton")
        self.live_stop_btn.setToolTip("Stop all running slots on this Live tab. Disconnect drops the MT5 link.")
        self.live_stop_btn.setEnabled(False)
        self.live_stop_btn.clicked.connect(
            lambda: self._stop_live_slots_for_account(self._primary_live_account_id)
        )

        self.live_status_label = QLabel("MT5: not connected")
        self.live_status_label.setObjectName("liveStatusBadge")

        self.live_log_view = QPlainTextEdit()
        self.live_log_view.setObjectName("liveLogConsole")
        self.live_log_view.setReadOnly(True)
        self.live_log_view.setMinimumHeight(160)
        self.live_log_view.setPlaceholderText(
            "This Live tab’s activity only (other accounts use their own log).\n"
            f"Files: logs/live/app_live.log (all) + logs/live/accounts/…/account.log"
        )

        self.live_symbol.textChanged.connect(lambda: self._refresh_live_strategy_summary())
        self.live_timeframe.currentTextChanged.connect(lambda _t: self._refresh_live_strategy_summary())
        QTimer.singleShot(0, self._sync_live_pattern_from_dashboard)
        QTimer.singleShot(0, self._refresh_live_strategy_summary)
        QTimer.singleShot(0, self._refresh_live_config_summary)

    def _verify_hammer_direction_rules(self):
        if self.pattern_combo.currentText() == "Doji":
            QMessageBox.information(
                self,
                "Verify rules",
                "Switch Pattern to Hammer to run green/red direction self-test, "
                "or backtest Doji with its Direction mode.",
            )
            return
        try:
            cfg = self._build_hammer_strategy_config()
        except Exception as e:
            QMessageBox.critical(self, "Verify rules", _parameter_error_text(e))
            return
        lines = logic.run_hammer_direction_self_test(cfg)
        body = "\n".join(lines)
        failed = any("FAIL" in ln for ln in lines)
        if failed:
            QMessageBox.warning(self, "Direction self-test — fix parameters", body)
        else:
            QMessageBox.information(self, "Direction self-test — OK", body)

    def _apply_parameters_to_live(self):
        targets_local = []
        targets_remote = []
        selected = self._selected_live_slot()
        if selected is not None and selected.id in self._live_workers:
            w = self._live_workers[selected.id]
            if w.get("remote"):
                targets_remote.append(selected)
            elif w.get("engine"):
                targets_local.append((selected, w["engine"]))
        else:
            for sid, w in self._live_workers.items():
                slot = self._live_desk.slot_by_id(sid)
                if slot is None:
                    continue
                if w.get("remote"):
                    targets_remote.append(slot)
                elif w.get("engine"):
                    targets_local.append((slot, w["engine"]))
        if not targets_local and not targets_remote:
            QMessageBox.information(
                self,
                "Apply to live",
                "Start a live slot first, then change Parameters (or the slot’s preset) and click Apply to live.",
            )
            return
        applied = 0
        tf = self._collect_time_filter_kwargs()
        tg_enabled = self.live_telegram_enabled.isChecked() or bool(
            self._notification_manager.list_bots()
        )
        tg_token = self.live_telegram_token.text().strip()
        tg_chat = self.live_telegram_chat_id.text().strip()
        tg_bots = self._notification_manager.to_snapshot()

        for slot, eng in targets_local:
            try:
                pattern, pattern_type, strategy_config, indicator_stack = (
                    self._collect_live_strategy_for_slot(slot)
                )
            except Exception as e:
                QMessageBox.critical(self, "Apply to live", f"{slot.name}: {e}")
                return
            eng.update_runtime_strategy(
                strategy_config, indicator_stack, pattern_type, pattern,
                sessions_enabled=tf["sessions_enabled"],
                session_clock=tf["session_clock"],
                broker_utc_offset_hours=tf["broker_utc_offset_hours"],
                ist_time_filter_enabled=tf["ist_time_filter_enabled"],
                ist_time_start=tf["ist_time_start"],
                ist_time_end=tf["ist_time_end"],
                telegram_enabled=tg_enabled,
                telegram_bot_token=tg_token,
                telegram_chat_id=tg_chat,
                notification_bots=tg_bots,
            )
            applied += 1

        for slot in targets_remote:
            handle = self._account_handles.get(slot.account_id)
            if handle is None or not handle.is_alive() or not handle.connected:
                self._live_log(
                    f"[Apply] Slot '{slot.name}' worker not connected — skipped.",
                    account_id=slot.account_id,
                )
                continue
            try:
                pattern, pattern_type, strategy_config, indicator_stack = (
                    self._collect_live_strategy_for_slot(slot)
                )
            except Exception as e:
                QMessageBox.critical(self, "Apply to live", f"{slot.name}: {e}")
                return
            try:
                handle.send(
                    "update_strategy",
                    slot_id=slot.id,
                    strategy_config=strategy_config,
                    indicator_stack=indicator_stack,
                    pattern_type=pattern_type,
                    pattern_label=pattern,
                    sessions_enabled=tf["sessions_enabled"],
                    session_clock=tf["session_clock"],
                    broker_utc_offset_hours=tf["broker_utc_offset_hours"],
                    ist_time_filter_enabled=tf["ist_time_filter_enabled"],
                    ist_time_start=tf["ist_time_start"],
                    ist_time_end=tf["ist_time_end"],
                    telegram_enabled=tg_enabled,
                    telegram_bot_token=tg_token,
                    telegram_chat_id=tg_chat,
                    notification_bots=tg_bots,
                )
                applied += 1
            except Exception as exc:
                QMessageBox.critical(
                    self, "Apply to live",
                    f"{slot.name}: could not push to worker:\n{exc}",
                )
                return

        self._refresh_live_strategy_summary()
        self._live_log(f"Strategy pushed to {applied} live slot(s) (preset per slot when set).")

    def _open_live_settings(self):
        host = getattr(self, "_live_settings_host", None)
        if host is not None:
            for w in self._live_settings_field_widgets():
                if _qt_widget_valid(w) and w.parent() is not host:
                    w.setParent(host)
        # Prefill Safety from the focused account (spread is per-account).
        self._load_focused_account_safety_into_settings_widgets()
        if self._live_worker_running():
            # Safety (spread, etc.) can hot-reload; Execution/Orders still need restart.
            self._live_log(
                "[SETTINGS] Live is running — Safety changes apply immediately to this account. "
                "Symbol / order-type changes still need Stop → Start."
            )
        dlg = LiveSettingsDialog(self)
        dlg.exec()

    def _open_live_notifications(self):
        dlg = LiveNotificationsDialog(self)
        dlg.exec()

    def _load_notification_manager(self) -> None:
        bots = load_bots(NOTIFICATION_BOTS_PATH)
        # Migrate legacy QSettings single-bot into Live + Dry bots if file empty
        try:
            s = self._settings
            enabled = s.value("live/telegram_enabled", False, type=bool)
            token = s.value("live/telegram_token", "", type=str)
            chat = s.value("live/telegram_chat_id", "", type=str)
            bots = migrate_legacy_single_bot(
                enabled=bool(enabled),
                bot_token=str(token or ""),
                chat_id=str(chat or ""),
                existing=bots,
            )
            if bots and not os.path.isfile(NOTIFICATION_BOTS_PATH):
                save_bots(NOTIFICATION_BOTS_PATH, bots)
        except Exception:
            pass
        self._notification_manager.set_bots(bots)

    def _save_notification_bots(self, rows: List[dict]) -> None:
        bots = [bot_from_dict(r) for r in rows if isinstance(r, dict)]
        self._notification_manager.set_bots(bots)
        save_bots(NOTIFICATION_BOTS_PATH, bots)
        # Keep legacy QSettings in sync with first enabled bot (compat)
        enabled_bots = [b for b in bots if b.enabled and b.bot_token and b.chat_id]
        primary = enabled_bots[0] if enabled_bots else None
        if self._telegram_widgets_valid():
            self.live_telegram_enabled.blockSignals(True)
            self.live_telegram_token.blockSignals(True)
            self.live_telegram_chat_id.blockSignals(True)
            try:
                self.live_telegram_enabled.setChecked(bool(primary))
                self.live_telegram_token.setText(primary.bot_token if primary else "")
                self.live_telegram_chat_id.setText(primary.chat_id if primary else "")
            finally:
                self.live_telegram_enabled.blockSignals(False)
                self.live_telegram_token.blockSignals(False)
                self.live_telegram_chat_id.blockSignals(False)
        self._save_telegram_settings()

    def _telegram_field_values(self) -> tuple[bool, str, str]:
        if not self._telegram_widgets_valid():
            return False, "", ""
        return (
            self.live_telegram_enabled.isChecked(),
            self.live_telegram_token.text().strip(),
            self.live_telegram_chat_id.text().strip(),
        )

    def _telegram_widgets_valid(self) -> bool:
        for w in self._live_notifications_field_widgets():
            if not _qt_widget_valid(w):
                return False
        return True

    def _save_telegram_settings(self) -> None:
        if not self._telegram_widgets_valid():
            return
        enabled, token, chat_id = self._telegram_field_values()
        s = self._settings
        s.setValue("live/telegram_enabled", enabled)
        s.setValue("live/telegram_token", token)
        s.setValue("live/telegram_chat_id", chat_id)

    def _apply_live_telegram_settings(self) -> None:
        bots_snap = self._notification_manager.to_snapshot()
        enabled, token, chat_id = self._telegram_field_values()
        if not bots_snap and enabled and token and chat_id:
            self._notification_manager.update_from_legacy_single(
                enabled=enabled, bot_token=token, chat_id=chat_id,
            )
            bots_snap = self._notification_manager.to_snapshot()
        tg_on = enabled or bool(bots_snap)

        def _push_engine(eng, slot_id: str = "") -> None:
            if eng is None:
                return
            if hasattr(eng, "update_telegram_settings"):
                try:
                    eng.update_telegram_settings(
                        enabled=tg_on,
                        bot_token=token,
                        chat_id=chat_id,
                        notification_bots=bots_snap,
                    )
                except Exception:
                    pass
            slot = self._live_desk.slot_by_id(slot_id) if slot_id else None
            if slot is not None and hasattr(eng, "set_notify_enabled"):
                try:
                    eng.set_notify_enabled(bool(getattr(slot, "notify_enabled", True)))
                except Exception:
                    pass

        if self._live_engine is not None and self._live_worker_running():
            # Legacy primary engine (may also be in _live_workers)
            sid = ""
            for wid, w in (self._live_workers or {}).items():
                if w.get("engine") is self._live_engine:
                    sid = wid
                    break
            _push_engine(self._live_engine, sid)

        # In-process slot engines
        for sid, worker in (self._live_workers or {}).items():
            eng = worker.get("engine")
            if eng is not None and eng is not self._live_engine:
                _push_engine(eng, sid)

        # Remote multi-account workers (no local engine object)
        pushed_accounts: set = set()
        for sid, worker in (self._live_workers or {}).items():
            if not worker.get("remote"):
                continue
            acc_id = str(worker.get("account_id") or "")
            handle = self._account_handles.get(acc_id) if acc_id else None
            if handle is None or not getattr(handle, "connected", False):
                continue
            if acc_id not in pushed_accounts:
                try:
                    handle.send(
                        "update_telegram",
                        enabled=tg_on,
                        bot_token=token,
                        chat_id=chat_id,
                        notification_bots=bots_snap,
                    )
                except Exception:
                    pass
                pushed_accounts.add(acc_id)
            slot = self._live_desk.slot_by_id(sid)
            if slot is None:
                continue
            try:
                handle.send(
                    "set_notify_enabled",
                    slot_id=sid,
                    notify_enabled=bool(getattr(slot, "notify_enabled", True)),
                )
            except Exception:
                pass

    def _live_notifications_field_widgets(self):
        widgets = [
            self.live_telegram_enabled,
            self.live_telegram_token,
            self.live_telegram_chat_id,
            self.live_telegram_status,
        ]
        return widgets

    def _stash_live_notifications_widgets(self):
        host = getattr(self, "_live_notifications_host", None)
        if host is None:
            return
        for w in self._live_notifications_field_widgets():
            w.setParent(host)

    def _live_settings_field_widgets(self):
        widgets = [
            self.live_mt5_path, self.live_login, self.live_password, self.live_server,
            self.live_symbol, self.live_timeframe, self.live_volume, self.live_magic,
            self.live_max_positions, self.live_poll_sec, self.live_history_bars,
            self.live_order_mode, self.live_limit_offset, self.live_deviation,
            self.live_max_entry_deviation, self.live_limit_offset_from_market,
            self.live_order_comment, self.live_demo_only,
            self.live_max_daily_trades, self.live_max_daily_loss,
            self.live_min_minutes_between, self.live_max_spread, self.live_max_lot_cap,
            self.live_fallback_market, self.live_warn_tf_mismatch,
            self.live_settings_strategy_info,
        ]
        if hasattr(self, "live_adv_thread_pool"):
            widgets.append(self.live_adv_thread_pool)
        if hasattr(self, "live_adv_ray"):
            widgets.append(self.live_adv_ray)
        return widgets

    def _stash_live_settings_widgets(self):
        host = getattr(self, "_live_settings_host", None)
        if host is None:
            return
        for w in self._live_settings_field_widgets():
            w.setParent(host)

    def _open_logs_folder(self):
        path = LOGS_DIR
        os.makedirs(path, exist_ok=True)
        self._open_folder(path)
        self._live_log(f"Opened logs folder: {path}")

    def _open_live_journal_folder(self):
        self._open_logs_folder()

    def _focus_backtest_params_dock(self):
        if hasattr(self, "params_dock"):
            self.params_dock.show()
            self.params_dock.raise_()

    def _sync_live_execution_from_backtest(self):
        sym_w = self.field_widgets.get("symbol")
        if isinstance(sym_w, QLineEdit) and sym_w.text().strip():
            self.live_symbol.setText(sym_w.text().strip())
        live_tf = None
        for tf_label in TIMEFRAME_LABELS:
            folder = TIMEFRAME_TO_FOLDER[tf_label]
            cb = self.timeframe_enabled_widgets.get(folder)
            if cb is not None and cb.isChecked():
                live_tf = tf_label
                break
        if live_tf is None:
            for tf_label in TIMEFRAME_LABELS:
                folder = TIMEFRAME_TO_FOLDER[tf_label]
                cb = self.timeframe_enabled_widgets.get(folder)
                if cb is not None:
                    live_tf = tf_label
                    break
        if live_tf and self.live_timeframe.findText(live_tf) >= 0:
            self.live_timeframe.setCurrentText(live_tf)
        self._refresh_live_strategy_summary()
        self._refresh_live_config_summary()
        self._refresh_live_settings_strategy_tab()
        self._live_log(
            f"Synced live execution from backtest: {self.live_symbol.text().strip()} @ "
            f"{self.live_timeframe.currentText()}"
        )

    def _apply_live_demo_testing_limits(self):
        self.live_max_spread.setText("150")
        self.live_min_minutes_between.setText("0")
        self._live_log("Applied relaxed demo testing limits (spread 150, cooldown 0).")
        # If Settings dialog is open while live, push immediately for this account.
        try:
            self._apply_live_safety_to_focused_account()
        except Exception:
            pass

    def _focused_account_id_for_settings(self) -> str:
        return str(
            getattr(self, "_focused_live_account_id", "")
            or getattr(self, "_primary_live_account_id", "")
            or (self._live_desk.active_account_id if hasattr(self, "_live_desk") else "")
            or ""
        )

    def _load_focused_account_safety_into_settings_widgets(self) -> None:
        """Show this account's spread (and related) in Settings before the dialog opens."""
        acc_id = self._focused_account_id_for_settings()
        acc = self._live_desk.account_by_id(acc_id) if acc_id else None
        if acc is None:
            return
        if hasattr(self, "live_max_spread") and _qt_widget_valid(self.live_max_spread):
            spread = float(getattr(acc, "max_spread_points", 0) or 0)
            if spread > 0:
                self.live_max_spread.setText(str(int(spread) if spread == int(spread) else spread))
        if hasattr(self, "live_max_daily_loss") and _qt_widget_valid(self.live_max_daily_loss):
            loss = float(getattr(acc, "max_daily_loss_usd", 0) or 0)
            if loss > 0:
                self.live_max_daily_loss.setText(
                    str(int(loss) if loss == int(loss) else loss)
                )

    def _parse_live_settings_float(self, widget_name: str, default: float) -> float:
        try:
            w = getattr(self, widget_name, None)
            if w is None or not _qt_widget_valid(w):
                return default
            return float(w.text().strip())
        except (ValueError, AttributeError):
            return default

    def _apply_live_safety_to_focused_account(self) -> None:
        """
        Save Safety fields onto the focused Live account and hot-reload running
        slots for that account only (other accounts keep trading).
        """
        acc_id = self._focused_account_id_for_settings()
        acc = self._live_desk.account_by_id(acc_id) if acc_id else None
        if acc is None:
            return

        spread = self._parse_live_settings_float("live_max_spread", 50.0)
        loss = self._parse_live_settings_float("live_max_daily_loss", 100.0)
        cooldown = self._parse_live_settings_float("live_min_minutes_between", 0.0)
        try:
            max_trades = int(self._parse_live_settings_float("live_max_daily_trades", 10))
        except (TypeError, ValueError):
            max_trades = 10
        lot_cap = self._parse_live_settings_float("live_max_lot_cap", 0.10)
        demo_only = False
        if hasattr(self, "live_demo_only") and _qt_widget_valid(self.live_demo_only):
            demo_only = bool(self.live_demo_only.isChecked())

        acc.max_spread_points = float(spread)
        acc.max_daily_loss_usd = float(loss)
        self._save_live_desk()

        payload = {
            "max_spread_points": float(spread),
            "min_minutes_between_trades": float(cooldown),
            "max_daily_trades": int(max_trades),
            "max_daily_loss_usd": float(loss),
            "max_lot_size": float(lot_cap),
            "demo_accounts_only": bool(demo_only),
        }

        applied = 0
        for sid, info in list(getattr(self, "_live_workers", {}).items()):
            slot = self._live_desk.slot_by_id(sid)
            if slot is None or slot.account_id != acc_id:
                continue
            handle = self._account_handles.get(acc_id) if hasattr(self, "_account_handles") else None
            if handle is not None and handle.is_alive():
                try:
                    handle.send("update_safety", slot_id=sid, **payload)
                    applied += 1
                    continue
                except Exception as exc:
                    self._live_log(f"[SAFETY] worker push failed for {sid}: {exc}")
            eng = info.get("engine") if isinstance(info, dict) else None
            if eng is not None and hasattr(eng, "update_runtime_safety"):
                try:
                    eng.update_runtime_safety(**payload)
                    applied += 1
                except Exception as exc:
                    self._live_log(f"[SAFETY] in-process update failed for {sid}: {exc}")

        self._live_log(
            f"[SAFETY] {acc.name}: spread≤{spread:g} pts"
            + (f" — hot-reloaded {applied} running slot(s)" if applied else " — saved (Start live to use)")
        )

    def _refresh_live_settings_strategy_tab(self):
        if not hasattr(self, "live_settings_strategy_info"):
            return
        self._refresh_live_strategy_summary()
        preset_file = ""
        if hasattr(self, "preset_combo"):
            preset_file = self.preset_combo.currentData() or ""
        preset_line = preset_file if preset_file else "<i>none loaded</i>"
        bt_sym = ""
        sym_w = self.field_widgets.get("symbol")
        if isinstance(sym_w, QLineEdit):
            bt_sym = sym_w.text().strip()
        enabled = []
        for tf_label in TIMEFRAME_LABELS:
            folder = TIMEFRAME_TO_FOLDER[tf_label]
            cb = self.timeframe_enabled_widgets.get(folder)
            if cb is not None and cb.isChecked():
                enabled.append(tf_label)
        enabled_txt = ", ".join(enabled) if enabled else "<i>none checked</i>"
        live_sym = self.live_symbol.text().strip() if hasattr(self, "live_symbol") else "?"
        live_tf = self.live_timeframe.currentText() if hasattr(self, "live_timeframe") else "?"
        mismatch = ""
        if live_tf and enabled and live_tf not in enabled:
            mismatch = (
                f"<br><span style='color:#c5221f;'><b>Note:</b> Live TF {live_tf} is not in backtest "
                f"included timeframes ({enabled_txt}).</span>"
            )
        if bt_sym and live_sym and bt_sym.upper() != live_sym.upper():
            mismatch += (
                f"<br><span style='color:#c5221f;'><b>Note:</b> Live symbol {live_sym} ≠ "
                f"backtest symbol {bt_sym}.</span>"
            )
        html = (
            f"{self.live_strategy_summary.text()}<br><br>"
            f"<b>Backtest symbol</b> {bt_sym or '—'} · <b>Included TFs</b> {enabled_txt}<br>"
            f"<b>Live execution</b> {live_sym} @ {live_tf} · <b>Preset</b> {preset_line}"
            f"{mismatch}"
        )
        self.live_settings_strategy_info.setText(html)

    def _live_preflight_notes(self, live_cfg: live_trading.LiveRunConfig) -> List[str]:
        notes: List[str] = []
        if self._live_dry_run_checked():
            notes.append("Dry run is ON — orders will not be sent (signals still logged).")
        else:
            notes.append("Dry run is OFF — orders will be sent when signals fire.")
        notes.append(f"Order type: {live_cfg.order_mode}")
        if live_cfg.order_mode != "market":
            notes.append("Limit orders: ensure prices are valid vs bid/ask or enable market fallback in Settings.")
        if hasattr(self, "live_warn_tf_mismatch") and self.live_warn_tf_mismatch.isChecked():
            live_tf = live_cfg.timeframe_label
            folder = TIMEFRAME_TO_FOLDER.get(live_tf, "")
            cb = self.timeframe_enabled_widgets.get(folder)
            if cb is not None and not cb.isChecked():
                notes.append(
                    f"Live timeframe {live_tf} is NOT checked under Backtest → Timeframes — signals may differ."
                )
        sym_w = self.field_widgets.get("symbol")
        if isinstance(sym_w, QLineEdit):
            bt_sym = sym_w.text().strip()
            if bt_sym and bt_sym.upper() != live_cfg.symbol.upper():
                notes.append(f"Live symbol {live_cfg.symbol} differs from backtest symbol {bt_sym}.")
        notes.append(f"Journal: {session_log_path(live_cfg.journal_dir)}")
        return notes

    def _live_indicator_preflight_lines(self, stack: IndicatorStackConfig) -> List[str]:
        lines: List[str] = []
        enabled = stack.enabled_indicator_ids()
        if not enabled:
            lines.append(
                "⚠ No indicators added (Parameters → Indicators → Add). "
                "SuperTrend / VWAP / Rolling VWAP / RSI / MACD will NOT block trades until you add them and restart live."
            )
            return lines
        if stack.supertrend.enabled:
            filt = "ON" if stack.supertrend.apply_trade_filter else "OFF — will NOT block trades"
            lines.append(
                f"SuperTrend filter {filt} (ATR={stack.supertrend.atr_period}, "
                f"mult={stack.supertrend.multiplier}) on live timeframe only."
            )
        if stack.vwap.enabled:
            filt = "ON" if stack.vwap.apply_trade_filter else "OFF — will NOT block trades"
            lines.append(f"VWAP session filter {filt} on live timeframe only.")
        if stack.rolling_vwap.enabled:
            filt = "ON" if stack.rolling_vwap.apply_trade_filter else "OFF — will NOT block trades"
            lines.append(
                f"Rolling VWAP filter {filt} (period={stack.rolling_vwap.period} bars) "
                "on live timeframe only."
            )
        if stack.rsi.enabled:
            filt = "ON" if stack.rsi.apply_trade_filter else "OFF — will NOT block trades"
            lines.append(
                f"RSI({stack.rsi.period}) filter {filt} "
                f"(BUY if > {stack.rsi.buy_above:g}, SELL if < {stack.rsi.sell_below:g}) "
                "on live timeframe only."
            )
        if stack.macd.enabled:
            m = stack.macd
            filt = "ON" if m.apply_trade_filter else "OFF — will NOT block trades"
            cross = f" within {m.cross_within_bars} candle(s)" if m.rule == macd_ind.RULE_CROSS else ""
            lines.append(
                f"MACD({m.fast_period},{m.slow_period},{m.signal_period}) filter {filt} "
                f"(rule: {m.rule}{cross}; {m.source}) on live timeframe only."
            )
        if len(enabled) >= 2:
            lines.append(f"Combine mode: {stack.combine_mode.value}")
        lines.append(
            "Indicators use MT5 broker bars for the selected live timeframe "
            "(may differ slightly from TradingView feed)."
        )
        return lines

    def _live_order_mode_value(self) -> str:
        if not hasattr(self, "live_order_mode"):
            return "market"
        data = self.live_order_mode.currentData()
        if data:
            return str(data)
        return "market"

    def _refresh_live_config_summary(self):
        if not self._live_account_summaries and not hasattr(self, "live_config_summary"):
            return
        mode_label = self.live_order_mode.currentText() if hasattr(self, "live_order_mode") else "Market"
        dry = "ON" if self._live_dry_run_checked() else "OFF"
        connected_id = self._live_desk.active_account_id if self.mt5_broker.is_connected else ""
        max_trades = (
            self.live_max_daily_trades.text().strip()
            if hasattr(self, "live_max_daily_trades")
            else "?"
        )
        max_loss = (
            self.live_max_daily_loss.text().strip()
            if hasattr(self, "live_max_daily_loss")
            else "?"
        )
        hosts = dict(self._live_account_summaries)
        if hasattr(self, "live_config_summary") and self._primary_live_account_id not in hosts:
            hosts[self._primary_live_account_id] = self.live_config_summary
        for acc_id, host in hosts.items():
            if not _qt_widget_valid(host):
                continue
            acc = self._live_desk.account_by_id(acc_id)
            name = acc.name if acc else "—"
            login = (acc.login if acc else "") or ""
            slot = self._selected_live_slot(acc_id)
            if slot is not None:
                strat = self._slot_strategy_label(slot)
                slot_plain = (
                    f"{slot.name} · {slot.symbol} @ {slot.timeframe} · lots {slot.volume}\n"
                    f"Strategy: {strat}"
                )
            else:
                slot_plain = "no slot selected"
            if connected_id == acc_id:
                conn = "connected on this tab"
            elif connected_id:
                conn = "this window is on another Live tab — Disconnect to switch"
            else:
                conn = "not connected — Connect MT5 on this tab"
            login_bit = f" · login {login}" if login else " · login not set — Edit MT5…"
            tip = (
                f"This Live tab: {name}{login_bit}\n"
                f"MT5: {conn}\n"
                f"Selected slot: {slot_plain}\n"
                f"Order: {mode_label} · dry run {dry} · "
                f"max {max_trades} trades/day · max loss ${max_loss}\n"
                "Settings… is order type and caps — not the MT5 password.\n"
                "Parameters / Results are shared across Live tabs."
            )
            # Info-icon host → tooltip; legacy QLabel → setText (compat)
            if getattr(host, "_info_button", None) is not None:
                self._set_info_tip(host, tip)
            elif isinstance(host, QLabel):
                host.setText(tip.replace("\n", "<br>"))

    def _refresh_live_telegram_status(self) -> None:
        if not hasattr(self, "live_telegram_status") or not _qt_widget_valid(self.live_telegram_status):
            return
        bots = self._notification_manager.list_bots() if hasattr(self, "_notification_manager") else []
        on = [b for b in bots if b.enabled and b.bot_token and b.chat_id]
        badge = self.live_telegram_status
        if not on:
            badge.setText("Notifications: Off — open Notification Manager")
            badge.setProperty("ready", False)
        else:
            live_n = sum(1 for b in on if b.mode in ("live", "both"))
            dry_n = sum(1 for b in on if b.mode in ("dry_run", "both"))
            slots = getattr(self, "_live_desk", None)
            slot_on = 0
            slot_total = 0
            if slots is not None:
                slot_total = len(slots.slots)
                slot_on = sum(1 for s in slots.slots if getattr(s, "notify_enabled", True))
            badge.setText(
                f"Notifications: Live {'on' if live_n else 'off'} · Dry {'on' if dry_n else 'off'}"
                + (f" · slots {slot_on}/{slot_total}" if slot_total else "")
            )
            badge.setProperty("ready", True)
        badge.style().unpolish(badge)
        badge.style().polish(badge)

    def _on_live_telegram_changed(self) -> None:
        """Legacy hook — prefer _save_telegram_settings + _apply_live_telegram_settings."""
        self._save_telegram_settings()
        self._refresh_live_telegram_status()
        self._apply_live_telegram_settings()

    def _on_live_pattern_combo_changed(self, pattern_name: str):
        if not pattern_name or not hasattr(self, "pattern_combo"):
            return
        if self.pattern_combo.currentText() != pattern_name:
            self.pattern_combo.setCurrentText(pattern_name)
        self._refresh_live_strategy_summary()

    def _sync_live_pattern_from_dashboard(self):
        if not hasattr(self, "live_pattern_combo") or not hasattr(self, "pattern_combo"):
            return
        self.live_pattern_combo.blockSignals(True)
        text = self.pattern_combo.currentText()
        if self.live_pattern_combo.findText(text) >= 0:
            self.live_pattern_combo.setCurrentText(text)
        self.live_pattern_combo.blockSignals(False)

    def _html_strategy_kv_table(self, rows: list) -> str:
        """Compact key/value table for Live strategy cards (RichText QLabel)."""
        import html as _html

        if not rows:
            return ""
        parts = [
            '<table cellspacing="0" cellpadding="0" '
            'style="border-collapse:collapse;width:100%;font-size:12px;line-height:140%;">'
        ]
        visible = [(k, v) for k, v in rows if v is not None and str(v).strip() != ""]
        for i, (key, value) in enumerate(visible):
            bg = "#F8F9FA" if i % 2 == 0 else "transparent"
            k = _html.escape(str(key))
            v = str(value)
            if "<" not in v:
                v = _html.escape(v)
            parts.append(
                f'<tr style="background:{bg};">'
                f'<td style="padding:6px 12px 6px 0;color:#5F6368;font-weight:600;'
                f'vertical-align:top;white-space:nowrap;width:26%;">{k}</td>'
                f'<td style="padding:6px 0;color:#202124;vertical-align:top;">{v}</td>'
                f"</tr>"
            )
        parts.append("</table>")
        return "".join(parts)

    def _live_strategy_detail_rows(self, pattern: str) -> list:
        """Structured BUY/SELL / entry rows for the Live strategy table."""
        rows: list = []
        try:
            if pattern == "Doji":
                cfg = self._build_doji_strategy_config()
                style = self._get_field_str("doji_style") or "ANY"
                mode = self._get_field_str("doji_direction_mode") or "WICK_BIAS"
                try:
                    det = doji_logic.describe_doji_detection(cfg)
                except Exception:
                    det = f"Doji {style} · {mode}"
                rows.append(("Detection", det))
                try:
                    rows.append(("Entry / SL", doji_logic.describe_doji_entry_exit(cfg)))
                except Exception:
                    pass
            elif hammer_context_logic.is_context_pattern_label(pattern):
                cfg = self._build_hammer_context_strategy_config()
                n = int(getattr(cfg, "lookback_candles", 0) or 0)
                buy_ctx = (
                    "no prior-candle context"
                    if n <= 0
                    else f"{n} prior close(s) not below hammer low"
                )
                sell_ctx = (
                    "no prior-candle context"
                    if n <= 0
                    else f"{n} prior close(s) not above hammer high"
                )
                if hammer_context_logic.custom.is_custom(cfg):
                    buy_ctx = hammer_context_logic.custom.describe_side(cfg, True)
                    sell_ctx = hammer_context_logic.custom.describe_side(cfg, False)
                if getattr(cfg, "enable_buy", True):
                    if getattr(cfg, "buy_require_wick", True):
                        buy_shape = "classic green hammer"
                    else:
                        buy_hi = hammer_context_logic.body_only_max_pct(cfg.buy_hammer_ratios)
                        buy_shape = (
                            f"body ≤ {buy_hi:g}% (color ignored; prev red → BUY)"
                        )
                    if getattr(cfg, "buy_min_lower_wick_enabled", False):
                        buy_shape += f" + lower wick ≥ {cfg.buy_min_lower_wick_pct:g}%"
                    rows.append(("BUY setup", f"{buy_shape} + {buy_ctx}"))
                if getattr(cfg, "enable_sell", True):
                    if getattr(cfg, "sell_require_wick", True):
                        sell_shape = "inverted red hammer"
                    else:
                        sell_hi = hammer_context_logic.body_only_max_pct(cfg.sell_hammer_ratios)
                        sell_shape = (
                            f"body ≤ {sell_hi:g}% (color ignored; prev green → SELL)"
                        )
                    if getattr(cfg, "sell_min_upper_wick_enabled", False):
                        sell_shape += f" + upper wick ≥ {cfg.sell_min_upper_wick_pct:g}%"
                    rows.append(("SELL setup", f"{sell_shape} + {sell_ctx}"))

                c_rule = logic.coerce_entry_rule(cfg.entry_rule)
                s_rule = logic.coerce_entry_rule(cfg.inverted_entry_rule)

                def _sl_label(mode, fixed, buf):
                    if mode == logic.StopLossMode.FIXED_FROM_ENTRY:
                        return f"fixed ${fixed:g} from entry"
                    return str(getattr(buf, "value", buf))

                rows.append((
                    "BUY entry / SL",
                    f"{c_rule.value} · offset ${float(cfg.entry_offset or 0):g} · "
                    f"SL {_sl_label(cfg.sl_mode, cfg.sl_fixed_distance, cfg.buffer_mode)}",
                ))
                rows.append((
                    "SELL entry / SL",
                    f"{s_rule.value} · offset ${float(cfg.inverted_entry_offset or 0):g} · "
                    f"SL {_sl_label(cfg.inverted_sl_mode, cfg.inverted_sl_fixed_distance, cfg.inverted_buffer_mode)}",
                ))
                pull = float(getattr(cfg, "entry_pullback_pct", 0.0) or 0.0)
                if pull > 0:
                    rows.append((
                        "Pullback",
                        f"{pull:g}% of SL distance toward stop "
                        "(BUY waits for drop; SELL waits for rise); "
                        "TP still from signal entry × RR",
                    ))
            elif pattern == "Hammer":
                cfg = self._build_hammer_strategy_config()
                rows.append(("Direction matrix", logic.describe_hammer_direction_matrix(cfg)))
                try:
                    det = logic.describe_hammer_detection(cfg)
                    if det:
                        rows.append(("Detection", det))
                except Exception:
                    pass
                try:
                    ee = logic.describe_hammer_entry_exit(cfg)
                except Exception:
                    ee = ""
                if ee:
                    # Split classic | inverted into two rows when possible
                    parts = [p.strip() for p in ee.split("|") if p.strip()]
                    if len(parts) == 2:
                        rows.append(("Classic entry / SL", parts[0].replace("Classic ", "", 1)))
                        rows.append(("Inverted entry / SL", parts[1].replace("Inverted ", "", 1)))
                    else:
                        rows.append(("Entry / SL", ee))
        except Exception:
            pass
        return rows

    def _refresh_live_strategy_summary(self):
        if not hasattr(self, "live_strategy_summary"):
            return
        self._sync_live_pattern_from_dashboard()
        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else "Hammer"
        preset_file = ""
        if hasattr(self, "preset_combo"):
            preset_file = self.preset_combo.currentData() or ""
        inds = ", ".join(sorted(self.added_indicator_ids)) or "none"
        combine = "—"
        w = self.field_widgets.get("indicators_combine_mode")
        if isinstance(w, QComboBox):
            combine = w.currentText()
        ind_val = inds
        if inds != "none":
            ind_val = f"{inds} · combine <b>{combine}</b>"

        preset_val = (
            f"<b>{preset_file}</b>"
            if preset_file
            else "none <span style='color:#5F6368'>(parameter tabs)</span>"
        )
        tf = self.live_timeframe.currentText() if hasattr(self, "live_timeframe") else "1h"
        sym = self.live_symbol.text() if hasattr(self, "live_symbol") else "XAUUSD"

        rows = [
            ("Pattern", pattern),
            ("Preset", preset_val),
            ("Indicators", ind_val),
        ]
        rows.extend(self._live_strategy_detail_rows(pattern))
        rows.append(("Chart", f"{sym} @ {tf}"))

        html = self._html_strategy_kv_table(rows)
        self.live_strategy_summary.setText(html)
        for lab in getattr(self, "_live_strategy_mirrors", []) or []:
            if _qt_widget_valid(lab):
                lab.setText(
                    "<div style='margin-bottom:4px;color:#5F6368;font-weight:600;'>"
                    "Shared strategy (Backtest Parameters)</div>"
                    + html
                )

    def _live_broker_credentials(self) -> BrokerCredentials:
        login_raw = self.live_login.text().strip()
        login = int(login_raw) if login_raw.isdigit() else 0
        return BrokerCredentials(
            terminal_path=self.live_mt5_path.text().strip(),
            login=login,
            password=self.live_password.text(),
            server=self.live_server.text().strip(),
        )

    def _save_live_settings(self):
        s = self._settings
        if not _qt_widget_valid(getattr(self, "live_mt5_path", None)):
            return
        s.setValue("live/mt5_path", self.live_mt5_path.text())
        s.setValue("live/login", self.live_login.text())
        s.setValue("live/server", self.live_server.text())
        s.setValue("live/symbol", self.live_symbol.text())
        s.setValue("live/timeframe", self.live_timeframe.currentText())
        s.setValue("live/volume", self.live_volume.text())
        s.setValue("live/magic", self.live_magic.text())
        s.setValue("live/max_positions", self.live_max_positions.text())
        s.setValue("live/poll_sec", self.live_poll_sec.text())
        s.setValue("live/dry_run", self._live_dry_run_checked())
        if hasattr(self, "live_demo_only") and _qt_widget_valid(self.live_demo_only):
            s.setValue("live/demo_only", self.live_demo_only.isChecked())
        s.setValue("live/max_daily_trades", self.live_max_daily_trades.text())
        s.setValue("live/max_daily_loss", self.live_max_daily_loss.text())
        s.setValue("live/min_minutes_between", self.live_min_minutes_between.text())
        s.setValue("live/max_spread", self.live_max_spread.text())
        s.setValue("live/max_lot_cap", self.live_max_lot_cap.text())
        s.setValue("live/use_thread_pool", self._live_thread_pool_checked())
        s.setValue("live/use_ray", self._live_ray_checked())
        s.setValue("live/order_mode", self._live_order_mode_value())
        if hasattr(self, "live_limit_offset") and _qt_widget_valid(self.live_limit_offset):
            s.setValue("live/limit_offset", self.live_limit_offset.text())
        s.setValue("live/max_entry_deviation", self.live_max_entry_deviation.text())
        s.setValue("live/limit_offset_from_market", self.live_limit_offset_from_market.isChecked())
        s.setValue("live/deviation", self.live_deviation.text())
        s.setValue("live/order_comment", self.live_order_comment.text())
        s.setValue("live/history_bars", self.live_history_bars.text())
        s.setValue("live/fallback_market", self.live_fallback_market.isChecked())
        s.setValue("live/warn_tf_mismatch", self.live_warn_tf_mismatch.isChecked())
        if self._telegram_widgets_valid():
            enabled, token, chat_id = self._telegram_field_values()
            s.setValue("live/telegram_enabled", enabled)
            s.setValue("live/telegram_token", token)
            s.setValue("live/telegram_chat_id", chat_id)

    def _restore_live_settings(self):
        if not hasattr(self, "live_mt5_path"):
            return
        s = self._settings
        self.live_mt5_path.setText(s.value("live/mt5_path", "", type=str))
        self.live_login.setText(s.value("live/login", "", type=str))
        self.live_server.setText(s.value("live/server", "", type=str))
        self.live_symbol.setText(s.value("live/symbol", "XAUUSD", type=str))
        tf = s.value("live/timeframe", "1h", type=str)
        if self.live_timeframe.findText(tf) >= 0:
            self.live_timeframe.setCurrentText(tf)
        self.live_volume.setText(s.value("live/volume", "0.01", type=str))
        self.live_magic.setText(s.value("live/magic", "88001001", type=str))
        self.live_max_positions.setText(s.value("live/max_positions", "1", type=str))
        self.live_poll_sec.setText(s.value("live/poll_sec", "2", type=str))
        if hasattr(self, "_live_action_dry_run"):
            self._live_action_dry_run.setChecked(s.value("live/dry_run", True, type=bool))
            self._live_action_thread_pool.setChecked(s.value("live/use_thread_pool", True, type=bool))
            # Packaged exe: never restore Ray — it freezes/crashes the frozen app.
            if getattr(sys, "frozen", False):
                self._live_action_ray.setChecked(False)
                self._live_action_ray.setEnabled(False)
            else:
                self._live_action_ray.setChecked(s.value("live/use_ray", False, type=bool))
        if hasattr(self, "live_demo_only"):
            self.live_demo_only.setChecked(s.value("live/demo_only", False, type=bool))
            self.live_max_daily_trades.setText(s.value("live/max_daily_trades", "10", type=str))
            self.live_max_daily_loss.setText(s.value("live/max_daily_loss", "100", type=str))
            self.live_min_minutes_between.setText(s.value("live/min_minutes_between", "5", type=str))
            self.live_max_spread.setText(s.value("live/max_spread", "50", type=str))
            self.live_max_lot_cap.setText(s.value("live/max_lot_cap", "0.10", type=str))
        if hasattr(self, "live_history_bars"):
            self.live_history_bars.setText(s.value("live/history_bars", "400", type=str))
            self.live_limit_offset.setText(s.value("live/limit_offset", "0", type=str))
            self.live_max_entry_deviation.setText(s.value("live/max_entry_deviation", "200", type=str))
            self.live_limit_offset_from_market.setChecked(
                s.value("live/limit_offset_from_market", True, type=bool)
            )
            self.live_deviation.setText(s.value("live/deviation", "20", type=str))
            self.live_order_comment.setText(s.value("live/order_comment", "HammerDashboard", type=str))
            mode = s.value("live/order_mode", "market", type=str)
            for i in range(self.live_order_mode.count()):
                if self.live_order_mode.itemData(i) == mode:
                    self.live_order_mode.setCurrentIndex(i)
                    break
            self.live_fallback_market.setChecked(s.value("live/fallback_market", False, type=bool))
            self.live_warn_tf_mismatch.setChecked(s.value("live/warn_tf_mismatch", True, type=bool))
        if hasattr(self, "live_telegram_enabled"):
            self.live_telegram_enabled.blockSignals(True)
            self.live_telegram_token.blockSignals(True)
            self.live_telegram_chat_id.blockSignals(True)
            try:
                self.live_telegram_enabled.setChecked(s.value("live/telegram_enabled", False, type=bool))
                self.live_telegram_token.setText(s.value("live/telegram_token", "", type=str))
                self.live_telegram_chat_id.setText(s.value("live/telegram_chat_id", "", type=str))
            finally:
                self.live_telegram_enabled.blockSignals(False)
                self.live_telegram_token.blockSignals(False)
                self.live_telegram_chat_id.blockSignals(False)
        if hasattr(self, "live_dry_run_cb") and hasattr(self, "_live_action_dry_run"):
            # Prefer per-account desk value; fall back to legacy QSettings once
            pri = self._live_desk.account_by_id(self._primary_live_account_id)
            if pri is not None:
                checked = bool(getattr(pri, "dry_run", True))
            else:
                checked = s.value("live/dry_run", True, type=bool)
            self.live_dry_run_cb.blockSignals(True)
            self.live_dry_run_cb.setChecked(checked)
            self.live_dry_run_cb.blockSignals(False)
            self._live_action_dry_run.blockSignals(True)
            self._live_action_dry_run.setChecked(checked)
            self._live_action_dry_run.blockSignals(False)
            if pri is not None:
                pri.dry_run = checked
        self._hydrate_accounts_from_legacy_settings()
        self._apply_account_to_connect_fields(self._active_live_account())
        self._refresh_live_desk_tables()
        self._refresh_live_telegram_status()
        self._refresh_live_perf_hint()

    def _resolve_live_log_account_id(self, account_id: Optional[str] = None) -> str:
        if account_id:
            return str(account_id)
        focused = getattr(self, "_focused_live_account_id", None) or ""
        if focused:
            return str(focused)
        desk = getattr(self, "_live_desk", None)
        if desk is not None and getattr(desk, "active_account_id", None):
            return str(desk.active_account_id)
        return str(getattr(self, "_primary_live_account_id", "") or "")

    def _append_live_log_line(self, account_id: str, line: str):
        """Append one line to that account’s Live tab only (not every console)."""
        views_map = getattr(self, "_live_account_log_views", None) or {}
        view = views_map.get(str(account_id or "")) if account_id else None
        if view is None or not _qt_widget_valid(view):
            view = getattr(self, "live_log_view", None)
        if view is None or not _qt_widget_valid(view):
            return
        view.appendPlainText(line)
        bar = view.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def _live_log(
        self,
        message: str,
        account_id: Optional[str] = None,
        journal_dir: Optional[str] = None,
    ):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        print(line, flush=True)
        file_line = f"{datetime.now().isoformat(timespec='seconds')} {line}"
        # Combined live log (every account) under logs/live/
        append_log_file(APP_LIVE_LOG_PATH, file_line)
        acc_id = self._resolve_live_log_account_id(account_id)
        # Per-account file — always when we know the account
        if acc_id and getattr(self, "_live_desk", None) is not None:
            acc = self._live_desk.account_by_id(str(acc_id))
            if acc is not None:
                from live_journal import account_log_path
                append_log_file(account_log_path(APP_DIR, acc.id, acc.name), file_line)
        # Slot session journal (optional; prefer explicit dir from the running slot)
        journal = (journal_dir or self._active_live_journal_dir or "").strip()
        if journal:
            append_session_log(journal, file_line)
        self._live_log_bridge.line_ready.emit(str(acc_id or ""), line)

    def _ensure_account_handle(self, account_id: str) -> AccountWorkerHandle:
        acc = self._live_desk.account_by_id(account_id)
        name = acc.name if acc else account_id
        handle = self._account_handles.get(account_id)
        if handle is None:
            handle = AccountWorkerHandle(account_id=account_id, account_name=name)
            self._account_handles[account_id] = handle
        else:
            handle.account_name = name
        if not handle.is_alive():
            handle.start()
            self._live_log(
                f"[multi-account] Started worker process for '{name}' "
                "(own MT5 connection + slot threads)."
            )
        return handle

    def _account_connected(self, account_id: str) -> bool:
        handle = self._account_handles.get(account_id)
        if handle is not None and handle.connected and handle.is_alive():
            return True
        # Legacy in-process: only if no multi-account workers are in play for other logins
        if self._any_account_worker_connected():
            return False
        if any(h.is_alive() for aid, h in self._account_handles.items() if aid != account_id):
            return False
        return bool(
            self.mt5_broker.is_connected
            and self._live_desk.active_account_id == account_id
        )

    def _any_account_worker_connected(self) -> bool:
        return any(h.connected for h in self._account_handles.values())

    def _broker_credentials_for_account(self, acc: live_accounts.LiveAccount) -> BrokerCredentials:
        """Prefer saved account fields; fall back to the Live form for the focused tab."""
        pw = self._load_account_password(acc)
        login_raw = (acc.login or "").strip()
        if not login_raw and acc.id == getattr(self, "_focused_live_account_id", ""):
            return self._live_broker_credentials()
        login = int(login_raw) if login_raw.isdigit() else 0
        path = (acc.terminal_path or "").strip()
        server = (acc.server or "").strip()
        if acc.id == getattr(self, "_focused_live_account_id", "") or acc.id == self._live_desk.active_account_id:
            # UI may have fresher edits
            if hasattr(self, "live_mt5_path") and _qt_widget_valid(self.live_mt5_path):
                path = self.live_mt5_path.text().strip() or path
                server = self.live_server.text().strip() or server
                login_ui = self.live_login.text().strip()
                if login_ui.isdigit():
                    login = int(login_ui)
                pw = self.live_password.text() or pw
        return BrokerCredentials(
            terminal_path=path,
            login=login,
            password=pw,
            server=server,
        )

    def _poll_account_worker_events(self) -> None:
        all_handles = list(self._account_handles.items())
        if hasattr(self, "_api_handles"):
            all_handles.extend(list(self._api_handles.items()))
        n_handles = max(1, len(all_handles))
        max_n = max(80, 40 * n_handles)
        for account_id, handle in all_handles:
            if not handle.is_alive():
                had_work = bool(
                    handle.connected
                    or handle.running_slots
                    or any(
                        (w.get("account_id") == account_id and w.get("remote"))
                        for w in self._live_workers.values()
                    )
                )
                if had_work and not str(account_id).startswith("api:"):
                    self._clear_dead_account_worker(account_id, handle)
                elif had_work and str(account_id).startswith("api:"):
                    self._live_log(
                        f"[API] Worker died: {handle.account_name}",
                        account_id="",
                    )
                    if hasattr(self, "_api_handles"):
                        self._api_handles.pop(account_id, None)
            for evt in handle.poll_events(max_n=max_n):
                apply_worker_event(handle, evt)
                kind = evt.get("kind") or ""
                if kind in ("fetch_log", "fetch_done", "fetch_failed"):
                    dlg = getattr(self, "_active_fetch_dialog", None)
                    if (
                        dlg is not None
                        and getattr(dlg, "_fetch_via_worker", False)
                        and str(getattr(dlg, "_fetch_account_id", "") or "") == str(account_id)
                        and hasattr(dlg, "_on_worker_fetch_event")
                    ):
                        try:
                            dlg._on_worker_fetch_event(evt)
                        except Exception:
                            pass
                    continue
                if kind == "log":
                    sid = str(evt.get("slot_id") or "")
                    jd = None
                    if sid:
                        jd = (self._live_workers.get(sid) or {}).get("journal_dir")
                    prefix = "[API] " if str(account_id).startswith("api:") else ""
                    self._live_log(
                        prefix + str(evt.get("message") or ""),
                        account_id="" if str(account_id).startswith("api:") else account_id,
                        journal_dir=jd,
                    )
                elif kind == "connected" and str(account_id).startswith("api:"):
                    self._live_log(
                        f"[API] Connected {handle.account_name}: {evt.get('message') or ''}",
                        account_id="",
                    )
                elif kind == "slot_started" and str(account_id).startswith("api:"):
                    sid = str(evt.get("slot_id") or "")
                    self._live_log(
                        f"[API] Strategy running on {handle.account_name} slot={sid}",
                        account_id="",
                    )
                elif kind == "connected":
                    msg = str(evt.get("message") or "Connected")
                    info = evt.get("account_info") or {}
                    demo = None
                    try:
                        trade_mode = info.get("trade_mode")
                        # 0=demo in many builds; fall back to message text
                        if trade_mode is not None:
                            demo = int(trade_mode) == 0
                    except Exception:
                        demo = None
                    acct_type = "DEMO" if demo else ("LIVE" if demo is False else "account")
                    connected_txt = (
                        f"MT5: connected ({acct_type}) — {info.get('login', '?')} | "
                        f"Balance {float(info.get('balance') or 0):,.2f} {info.get('currency', '')}"
                    )
                    self._set_account_status_text(account_id, connected_txt)
                    self._set_app_status(f"Live: MT5 connected · {handle.account_name}")
                    try:
                        eq = float(info.get("equity") or info.get("balance") or 0)
                        if eq > 0:
                            self._account_session_equity_by_id[account_id] = eq
                    except (TypeError, ValueError):
                        pass
                    self._refresh_live_config_summary()
                elif kind == "disconnected":
                    self._set_account_status_text(account_id, "MT5: disconnected")
                    for sid in list(self._live_workers.keys()):
                        w = self._live_workers.get(sid) or {}
                        if w.get("account_id") == account_id and w.get("remote"):
                            self._live_workers.pop(sid, None)
                            getattr(self, "_live_stopping_slots", set()).discard(sid)
                    self._refresh_live_desk_tables()
                    self._update_live_stop_buttons()
                    self._refresh_live_config_summary()
                elif kind == "slot_started":
                    sid = str(evt.get("slot_id") or "")
                    if sid:
                        getattr(self, "_live_stopping_slots", set()).discard(sid)
                        prev = dict(self._live_workers.get(sid) or {})
                        prev["account_id"] = account_id
                        prev["remote"] = True
                        self._live_workers[sid] = prev
                    self._refresh_live_desk_tables()
                    self._update_live_stop_buttons()
                    self._set_app_status(
                        f"Live: {len(self._live_workers)} slot(s) across "
                        f"{sum(1 for h in self._account_handles.values() if h.connected)} account(s)"
                    )
                elif kind == "slot_stopped":
                    sid = str(evt.get("slot_id") or "")
                    if sid:
                        self._live_workers.pop(sid, None)
                        getattr(self, "_live_stopping_slots", set()).discard(sid)
                    self._refresh_live_desk_tables()
                    self._update_live_stop_buttons()
                    if not self._live_workers:
                        self._live_health_timer.stop()
                        self._set_app_status("Live: idle")
                elif kind == "slot_crashed":
                    sid = str(evt.get("slot_id") or "")
                    self._live_log(
                        f"[CRASH] Slot {sid}: {evt.get('message')}",
                        account_id=account_id,
                    )
                    if sid:
                        self._live_workers.pop(sid, None)
                        getattr(self, "_live_stopping_slots", set()).discard(sid)
                    self._refresh_live_desk_tables()
                elif kind == "error":
                    self._live_log(
                        f"[worker:{handle.account_name}] {evt.get('message')}",
                        account_id=account_id,
                    )
                self._refresh_account_status_strip(account_id)

    def _clear_dead_account_worker(self, account_id: str, handle: AccountWorkerHandle) -> None:
        """Worker process died — clear UI running state so we never trade on a ghost."""
        name = handle.account_name or account_id
        cleared = []
        for sid in list(self._live_workers.keys()):
            w = self._live_workers.get(sid) or {}
            if w.get("account_id") != account_id:
                continue
            if w.get("remote"):
                self._live_workers.pop(sid, None)
                cleared.append(sid)
            getattr(self, "_live_stopping_slots", set()).discard(sid)
        for sid in list(getattr(self, "_live_stopping_slots", set())):
            slot = self._live_desk.slot_by_id(sid) if getattr(self, "_live_desk", None) else None
            if slot is not None and slot.account_id == account_id:
                self._live_stopping_slots.discard(sid)
        handle.connected = False
        handle.running_slots.clear()
        self._set_account_status_text(account_id, "MT5: worker exited")
        self._live_log(
            f"[SAFETY] Worker for '{name}' exited — cleared {len(cleared)} remote slot(s). "
            "Reconnect MT5 on this tab before starting again.",
            account_id=account_id,
        )
        self._refresh_live_desk_tables()
        self._update_live_stop_buttons()
        if not self._live_workers:
            self._live_health_timer.stop()
            self._set_app_status("Live: idle")
        else:
            self._set_app_status(f"Live: {len(self._live_workers)} slot(s) still running")

    def _shutdown_account_worker(self, account_id: str) -> None:
        """Stop slots + terminate the account worker process (safe for delete/disconnect)."""
        try:
            self._stop_live_slots_for_account(account_id)
        except Exception:
            pass
        handle = self._account_handles.pop(account_id, None)
        if handle is None:
            for sid in list(self._live_workers.keys()):
                w = self._live_workers.get(sid) or {}
                if w.get("account_id") == account_id:
                    self._live_workers.pop(sid, None)
                    getattr(self, "_live_stopping_slots", set()).discard(sid)
            return
        try:
            if handle.is_alive():
                try:
                    handle.send("disconnect")
                except Exception:
                    pass
                handle.shutdown(timeout=3.0)
        except Exception as exc:
            self._live_log(f"[WARN] worker shutdown '{account_id}': {exc}", account_id=account_id)
        for sid in list(self._live_workers.keys()):
            w = self._live_workers.get(sid) or {}
            if w.get("account_id") == account_id:
                self._live_workers.pop(sid, None)
                getattr(self, "_live_stopping_slots", set()).discard(sid)

    def _on_live_connect_account(self, account_id: str):
        acc = self._live_desk.account_by_id(account_id) or self._active_live_account()
        if acc is None:
            return
        self._focused_live_account_id = acc.id
        self._live_desk.active_account_id = acc.id
        self._apply_account_to_connect_fields(acc)
        self._save_live_settings()
        creds_probe = self._broker_credentials_for_account(acc)
        path = (creds_probe.terminal_path or "").strip()
        other_connected = any(
            h.connected for aid, h in self._account_handles.items() if aid != acc.id
        )
        multi = len(self._live_desk.accounts) > 1 or other_connected
        if multi and not path:
            QMessageBox.warning(
                self,
                "MT5 terminal path required",
                f"Account '{acc.name}' needs its own MetaTrader 5 terminal path "
                "(Edit MT5…) when using more than one Live account.\n\n"
                "Each login must use a separate portable/copied terminal so workers "
                "do not share one MT5 process.",
            )
            self._set_account_status_text(acc.id, "MT5: set terminal path first")
            return
        if not acc.login and not acc.password and not path:
            self._live_log(
                f"Connecting '{acc.name}' with whatever is already logged in on the MT5 terminal "
                "(Edit MT5… to save login). Use a separate terminal path per account for parallel live."
            )
        self._set_account_status_text(acc.id, "MT5: connecting…")
        self._live_log(f"Connecting to MT5 as '{acc.name}' (dedicated worker process)…")
        self._set_app_status(f"Live: connecting · {acc.name}")
        QApplication.processEvents()
        try:
            handle = self._ensure_account_handle(acc.id)
            creds = self._broker_credentials_for_account(acc)
            handle.send(
                "connect",
                terminal_path=creds.terminal_path,
                login=int(creds.login or 0),
                password=creds.password or "",
                server=creds.server or "",
            )
        except Exception as exc:
            # Fail closed when other accounts already have workers — never attach
            # this login to the shared in-process broker (wrong-account risk).
            if self._any_account_worker_connected() or any(
                h.is_alive() for aid, h in self._account_handles.items() if aid != acc.id
            ):
                self._live_log(
                    f"[multi-account] Worker failed for '{acc.name}': {exc} — "
                    "refusing in-process fallback while other accounts are connected.",
                    account_id=acc.id,
                )
                QMessageBox.warning(
                    self,
                    "MT5",
                    "Could not start this account’s worker process.\n"
                    "Disconnect other Live accounts or restart Hammer, then try again.\n"
                    f"Detail: {exc}",
                )
                self._set_account_status_text(acc.id, "MT5: worker failed")
                return
            self._live_log(f"[multi-account] Worker failed — falling back to in-process MT5: {exc}")
            creds = self._broker_credentials_for_account(acc)
            if self.mt5_broker.is_connected and self._live_desk.active_account_id != acc.id:
                QMessageBox.warning(
                    self,
                    "MT5",
                    "Could not start a parallel account worker, and this window already has "
                    "another login connected. Disconnect first, or fix worker spawn.",
                )
                return
            ok, msg = self.mt5_broker.connect(creds)
            self._live_log(msg)
            if ok:
                info = self.mt5_broker.account_info_dict() or {}
                # Fail closed if the terminal login does not match this account
                expected = (acc.login or "").strip()
                actual = str(info.get("login") or "")
                if expected and actual and expected != actual:
                    self.mt5_broker.disconnect()
                    warn = (
                        f"Connected terminal login {actual} does not match account "
                        f"'{acc.name}' login {expected}. Disconnected to avoid wrong-account trades."
                    )
                    self._live_log(f"[SAFETY] {warn}", account_id=acc.id)
                    QMessageBox.warning(self, "Wrong MT5 login", warn)
                    self._set_account_status_text(acc.id, "MT5: login mismatch")
                    return
                connected_txt = (
                    f"MT5: connected — {info.get('login', '?')} | "
                    f"Balance {info.get('balance', 0):,.2f} {info.get('currency', '')}"
                )
                self._set_account_status_text(acc.id, connected_txt)
                self._set_app_status(f"Live: MT5 connected · {acc.name}")
            else:
                self._set_account_status_text(acc.id, "MT5: connection failed")
                QMessageBox.warning(self, "MT5 Connect", msg)
        self._refresh_live_config_summary()

    def _set_account_status_text(self, acc_id: str, text: str) -> None:
        label = self._live_account_status.get(acc_id)
        if label is None and acc_id == self._primary_live_account_id:
            label = getattr(self, "live_status_label", None)
        if label is not None and _qt_widget_valid(label):
            label.setText(text)
        self._refresh_account_status_strip(str(acc_id))

    def _refresh_mt5_status_labels(self, connected_acc_id: str, connected_txt: str) -> None:
        for acc_id, label in self._live_account_status.items():
            if not _qt_widget_valid(label):
                continue
            if acc_id == connected_acc_id:
                label.setText(connected_txt)
            elif self._account_connected(acc_id):
                continue
            else:
                label.setText("MT5: idle — Connect on this tab (parallel accounts OK)")
        if hasattr(self, "live_status_label") and self._primary_live_account_id not in self._live_account_status:
            self.live_status_label.setText(
                connected_txt if connected_acc_id == self._primary_live_account_id else "MT5: idle"
            )
        for acc_id in list(self._live_account_status_chips.keys()):
            self._refresh_account_status_strip(acc_id)

    def _on_live_disconnect(self):
        acc_id = getattr(self, "_focused_live_account_id", None) or self._live_desk.active_account_id
        self._on_live_disconnect_account(str(acc_id) if acc_id else "")

    def _on_live_disconnect_account(self, account_id: str) -> None:
        if not account_id:
            account_id = self._live_desk.active_account_id
        acc = self._live_desk.account_by_id(account_id)
        name = acc.name if acc else account_id
        self._live_log(f"Disconnecting '{name}'…")
        self._stop_live_slots_for_account(account_id)
        handle = self._account_handles.get(account_id)
        if handle is not None and handle.is_alive():
            try:
                handle.send("disconnect")
            except Exception as exc:
                self._live_log(f"[WARN] disconnect send failed: {exc}")
        # Legacy in-process broker
        if self.mt5_broker.is_connected and self._live_desk.active_account_id == account_id:
            self.mt5_broker.disconnect()
        self._set_account_status_text(account_id, "MT5: disconnected")
        self._live_log(f"Disconnected '{name}'.")
        n_conn = sum(1 for h in self._account_handles.values() if h.connected)
        if n_conn or self.mt5_broker.is_connected:
            self._set_app_status(f"Live: {n_conn} account(s) still connected")
        else:
            self._set_app_status("Live: MT5 disconnected")
        self._refresh_live_config_summary()

    def _build_live_run_config(self) -> live_trading.LiveRunConfig:
        def _f(name: str, default: float) -> float:
            try:
                return float(getattr(self, name).text().strip())
            except (ValueError, AttributeError):
                return default

        def _i(name: str, default: int) -> int:
            try:
                return int(float(getattr(self, name).text().strip()))
            except (ValueError, AttributeError):
                return default

        sym = self.live_symbol.text().strip() or "XAUUSD"
        journal_dir = LIVE_JOURNAL_DIR
        try:
            _fwd_w = self.field_widgets.get("max_forward_candles")
            pending_max_bars = max(0, int(float(_fwd_w.text().strip())))
        except (ValueError, AttributeError):
            pending_max_bars = 5000
        _notify_acc_id = str(
            getattr(self, "_focused_live_account_id", "") or self._live_desk.active_account_id or ""
        )
        _acc = self._live_desk.account_by_id(_notify_acc_id) if _notify_acc_id else None
        _notify_acc_name = _acc.name if _acc is not None else ""

        return live_trading.LiveRunConfig(
            symbol=sym,
            timeframe_label=self.live_timeframe.currentText(),
            volume=_f("live_volume", 0.01),
            magic=_i("live_magic", 88001001),
            max_open_positions=_i("live_max_positions", 1),
            poll_interval_sec=_f("live_poll_sec", 2.0),
            dry_run=self._live_dry_run_checked(),
            history_bars=_i("live_history_bars", 400),
            max_daily_trades=_i("live_max_daily_trades", 10),
            max_daily_loss_usd=_f("live_max_daily_loss", 100.0),
            min_minutes_between_trades=_f("live_min_minutes_between", 0.0),
            max_spread_points=_f("live_max_spread", 50.0),
            demo_accounts_only=self.live_demo_only.isChecked(),
            max_lot_size=_f("live_max_lot_cap", 0.10),
            use_thread_pool_signal_cpu=self._live_thread_pool_checked(),
            use_ray_if_available=self._live_ray_checked(),
            journal_dir=journal_dir,
            order_mode=self._live_order_mode_value(),
            limit_offset_points=_f("live_limit_offset", 0.0),
            price_deviation_points=_i("live_deviation", 20),
            order_comment=(self.live_order_comment.text().strip() or "HammerDashboard")[:31],
            fallback_to_market_on_limit_fail=self.live_fallback_market.isChecked(),
            pending_order_max_bars=pending_max_bars,
            max_entry_deviation_points=_f("live_max_entry_deviation", 200.0),
            limit_offset_from_market=self.live_limit_offset_from_market.isChecked(),
            telegram_enabled=self.live_telegram_enabled.isChecked() or bool(
                self._notification_manager.list_bots()
            ),
            telegram_bot_token=self.live_telegram_token.text().strip(),
            telegram_chat_id=self.live_telegram_chat_id.text().strip(),
            notification_bots=self._notification_manager.to_snapshot(),
            account_id=_notify_acc_id,
            account_name=_notify_acc_name,
            **{k: v for k, v in self._collect_time_filter_kwargs().items() if k != "time_filter_mode"},
        )

    def _cancel_telegram_test_worker(self) -> None:
        worker = getattr(self, "_telegram_test_worker", None)
        if worker is None:
            return
        try:
            if worker.isRunning():
                worker.requestInterruption()
                worker.wait(2000)
        except RuntimeError:
            pass
        self._telegram_test_worker = None

    def _test_telegram_notification(self, test_button: Optional[QPushButton] = None):
        if not self._telegram_widgets_valid():
            QMessageBox.warning(self, "Telegram", "Telegram fields are not available.")
            return
        token = self.live_telegram_token.text().strip()
        chat_id = self.live_telegram_chat_id.text().strip()
        self._test_telegram_notification_to(
            token,
            chat_id,
            text="Hammer Live — test notification.\nIf you see this, Telegram alerts are configured.",
            test_button=test_button,
        )

    def _test_telegram_notification_to(
        self,
        token: str,
        chat_id: str,
        *,
        text: str,
        test_button: Optional[QPushButton] = None,
    ) -> None:
        token = (token or "").strip()
        chat_id = (chat_id or "").strip()
        if not token or not chat_id:
            QMessageBox.warning(
                self,
                "Telegram",
                "Enter bot token and chat ID first.\n\n"
                "Token from @BotFather · chat id from @userinfobot",
            )
            return
        if self._telegram_test_worker is not None and self._telegram_test_worker.isRunning():
            QMessageBox.information(self, "Telegram", "A test is already running — please wait.")
            return

        if test_button is not None:
            test_button.setEnabled(False)
            test_button.setText("Sending test…")

        self._telegram_test_worker = TelegramTestWorker(
            token,
            chat_id,
            text,
            self,
        )
        self._telegram_test_worker.finished_ok.connect(
            lambda _detail: self._on_telegram_test_ok(test_button)
        )
        self._telegram_test_worker.failed.connect(
            lambda detail: self._on_telegram_test_fail(detail, test_button)
        )
        self._telegram_test_worker.finished.connect(self._on_telegram_test_worker_finished)
        self._telegram_test_worker.start()

    def _on_telegram_test_worker_finished(self):
        self._telegram_test_worker = None

    def _reset_telegram_test_button(self, test_button: Optional[QPushButton]) -> None:
        if test_button is not None and _qt_widget_valid(test_button):
            test_button.setEnabled(True)
            test_button.setText("Send test notification")

    def _on_telegram_test_ok(self, test_button: Optional[QPushButton]):
        self._reset_telegram_test_button(test_button)
        QMessageBox.information(self, "Telegram", "Test message sent successfully.")
        self._live_log("[TELEGRAM] Test notification sent.")
        if self._telegram_widgets_valid():
            self.live_telegram_status.setText("Test OK")
            self.live_telegram_status.setProperty("ready", True)
            self.live_telegram_status.style().unpolish(self.live_telegram_status)
            self.live_telegram_status.style().polish(self.live_telegram_status)

    def _on_telegram_test_fail(self, detail: str, test_button: Optional[QPushButton]):
        self._reset_telegram_test_button(test_button)
        QMessageBox.warning(
            self,
            "Telegram",
            f"Could not send test message after retries:\n\n{detail}",
        )
        self._live_log(f"[TELEGRAM] Test failed: {detail}")

    def _save_live_desk(self) -> None:
        try:
            live_accounts.save_desk(LIVE_DESK_PATH, self._live_desk)
        except OSError as e:
            self._live_log(f"[WARN] Could not save live accounts: {e}")

    def _active_live_account(self) -> Optional[live_accounts.LiveAccount]:
        desk = self._live_desk
        desk.ensure_defaults()
        return desk.account_by_id(desk.active_account_id) or (desk.accounts[0] if desk.accounts else None)

    def _account_password_key(self, acc_id: str) -> str:
        return f"live/account_pw/{acc_id}"

    def _load_account_password(self, acc: live_accounts.LiveAccount) -> str:
        return self._settings.value(self._account_password_key(acc.id), "", type=str) or acc.password or ""

    def _store_account_password(self, acc: live_accounts.LiveAccount) -> None:
        self._settings.setValue(self._account_password_key(acc.id), acc.password or "")

    def _hydrate_accounts_from_legacy_settings(self) -> None:
        desk = self._live_desk
        desk.ensure_defaults()
        for acc in desk.accounts:
            acc.password = self._load_account_password(acc)
        acc = self._active_live_account()
        if acc is None:
            return
        if not acc.login and hasattr(self, "live_login"):
            acc.login = self.live_login.text().strip()
            acc.server = self.live_server.text().strip()
            acc.terminal_path = self.live_mt5_path.text().strip()
            self._save_live_desk()

    def _apply_account_to_connect_fields(self, acc: Optional[live_accounts.LiveAccount]) -> None:
        if acc is None:
            return
        if hasattr(self, "live_login"):
            self.live_login.setText(acc.login)
        if hasattr(self, "live_server"):
            self.live_server.setText(acc.server)
        if hasattr(self, "live_mt5_path"):
            self.live_mt5_path.setText(acc.terminal_path)
        if hasattr(self, "live_password"):
            self.live_password.setText(acc.password or self._load_account_password(acc))

    def _refresh_live_account_combo(self) -> None:
        self._refresh_live_account_dock_titles()

    def _refresh_live_account_dock_titles(self) -> None:
        for acc in self._live_desk.accounts:
            dock = self._live_account_docks.get(acc.id)
            if dock is not None:
                dock.setWindowTitle(self._live_dock_title(acc))
            if acc.id == self._primary_live_account_id and hasattr(self, "live_primary_account_label"):
                self.live_primary_account_label.setText(acc.name)

    def _apply_account_dialog_values(self, acc: live_accounts.LiveAccount, vals: dict) -> None:
        acc.name = vals["name"]
        acc.login = vals["login"]
        acc.password = vals["password"]
        acc.server = vals["server"]
        acc.terminal_path = vals["terminal_path"]
        acc.data_folder = str(vals.get("data_folder") or "").strip()
        acc.max_daily_loss_usd = vals["max_daily_loss_usd"]
        acc.flatten_hhmm = live_accounts.normalize_hhmm(str(vals.get("flatten_hhmm") or ""))
        acc.schedule_start_hhmm = live_accounts.normalize_hhmm(
            str(vals.get("schedule_start_hhmm") or "")
        )
        acc.schedule_stop_hhmm = live_accounts.normalize_hhmm(
            str(vals.get("schedule_stop_hhmm") or "")
        )
        self._store_account_password(acc)
        self._focused_live_account_id = acc.id
        if not self.mt5_broker.is_connected:
            self._live_desk.active_account_id = acc.id
        self._apply_account_to_connect_fields(acc)
        self._save_live_desk()
        self._refresh_live_desk_tables()
        self._refresh_live_config_summary()
        dock = self._live_account_docks.get(acc.id)
        if dock is not None:
            dock.setWindowTitle(self._live_dock_title(acc))
            dock.show()
            dock.raise_()

    def _on_edit_live_account(self, account_id: Optional[str] = None) -> None:
        if isinstance(account_id, bool) or not account_id:
            account_id = self._focused_live_account_id or self._primary_live_account_id
        acc = self._live_desk.account_by_id(str(account_id)) or self._active_live_account()
        if acc is None:
            return
        acc.password = self._load_account_password(acc)
        dlg = LiveAccountDialog(self, account=acc)
        if dlg.exec() != QDialog.Accepted:
            return
        self._apply_account_dialog_values(acc, dlg.values())
        self._live_log(f"Updated MT5 login for '{acc.name}'. Connect MT5 on this Live tab to use it.")

    def _on_edit_active_live_account(self) -> None:
        self._on_edit_live_account(self._focused_live_account_id or self._primary_live_account_id)

    def _fill_live_slot_table(self, table: QTableWidget, acc_id: str) -> None:
        prev = self._selected_live_slot_id(acc_id)
        slots = self._live_desk.slots_for_account(acc_id)
        table.blockSignals(True)
        table.setRowCount(0)
        for slot in slots:
            row = table.rowCount()
            table.insertRow(row)
            if slot.id in self._live_workers:
                status = (
                    "stopping"
                    if slot.id in getattr(self, "_live_stopping_slots", set())
                    else "running"
                )
            else:
                status = "stopped"
            alert_item = QTableWidgetItem("On" if getattr(slot, "notify_enabled", True) else "Off")
            alert_item.setData(Qt.UserRole, slot.id)
            table.setItem(row, 0, alert_item)
            values = [
                slot.name, slot.symbol, slot.timeframe,
                self._slot_strategy_label(slot),
                str(slot.magic), str(slot.volume), status,
            ]
            for col, text in enumerate(values, start=1):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, slot.id)
                table.setItem(row, col, item)
        table.blockSignals(False)
        selected = False
        if prev:
            for r in range(table.rowCount()):
                it = table.item(r, 0)
                if it is not None and it.data(Qt.UserRole) == prev:
                    table.selectRow(r)
                    selected = True
                    break
        if not selected and table.rowCount():
            table.selectRow(0)
        table.resizeColumnsToContents()

    def _refresh_live_desk_tables(self) -> None:
        desk = self._live_desk
        desk.ensure_defaults()
        self._refresh_live_account_dock_titles()
        tables = dict(self._live_account_tables)
        if hasattr(self, "live_desk_table") and self._primary_live_account_id not in tables:
            tables[self._primary_live_account_id] = self.live_desk_table
        for acc_id, table in tables.items():
            if table is None or not _qt_widget_valid(table):
                continue
            self._fill_live_slot_table(table, acc_id)
        focus = self._focused_live_account_id or self._primary_live_account_id
        self._on_live_desk_selection_changed(focus)
        self._update_live_stop_buttons()
        self._refresh_live_config_summary()
        for acc_id in list(self._live_account_status_chips.keys()):
            self._refresh_account_status_strip(acc_id)
        self._refresh_live_manager_if_open()
        if hasattr(self, "data_account_combo"):
            try:
                self._refresh_data_account_combo()
            except Exception:
                pass

    def _update_live_stop_buttons(self) -> None:
        for acc_id, btn in self._live_stop_buttons.items():
            if not _qt_widget_valid(btn):
                continue
            running = any(
                s.id in self._live_workers
                for s in self._live_desk.slots_for_account(acc_id)
            )
            btn.setEnabled(running)
        if hasattr(self, "live_stop_btn") and self._primary_live_account_id not in self._live_stop_buttons:
            running = any(
                s.id in self._live_workers
                for s in self._live_desk.slots_for_account(self._primary_live_account_id)
            )
            self.live_stop_btn.setEnabled(running)

    def _selected_live_slot_id(self, account_id: Optional[str] = None) -> Optional[str]:
        acc_id = account_id or self._focused_live_account_id or self._primary_live_account_id
        table = self._live_account_tables.get(acc_id)
        if table is None and acc_id == self._primary_live_account_id:
            table = getattr(self, "live_desk_table", None)
        if table is None or not _qt_widget_valid(table):
            return None
        rows = table.selectionModel().selectedRows() if table.selectionModel() else []
        if not rows:
            return None
        item = table.item(rows[0].row(), 0)
        if item is None:
            return None
        sid = item.data(Qt.UserRole)
        return str(sid) if sid else None

    def _selected_live_slot(self, account_id: Optional[str] = None) -> Optional[live_accounts.LiveSlot]:
        sid = self._selected_live_slot_id(account_id)
        if not sid:
            return None
        return self._live_desk.slot_by_id(sid)

    def _on_live_desk_selection_changed(self, account_id: Optional[str] = None) -> None:
        if isinstance(account_id, bool):
            account_id = None
        if account_id:
            self._focused_live_account_id = str(account_id)
        slot = self._selected_live_slot(account_id)
        if slot is None:
            return
        if hasattr(self, "live_symbol"):
            self.live_symbol.setText(slot.symbol)
        if hasattr(self, "live_timeframe"):
            idx = self.live_timeframe.findText(slot.timeframe)
            if idx >= 0:
                self.live_timeframe.setCurrentIndex(idx)
        if hasattr(self, "live_magic"):
            self.live_magic.setText(str(slot.magic))
        if hasattr(self, "live_volume"):
            self.live_volume.setText(str(slot.volume))
        self._refresh_live_config_summary()

    def _on_add_live_account(self) -> None:
        dlg = LiveAccountDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        vals = dlg.values()
        acc = live_accounts.LiveAccount.new(vals["name"], self._live_desk.next_account_magic_base())
        self._live_desk.accounts.append(acc)
        slot = live_accounts.LiveSlot.new(acc.id, "Slot 1", self._live_desk.next_magic_for_account(acc.id))
        slot.timeframe = self._live_desk.next_slot_timeframe(acc.id)
        self._live_desk.slots.append(slot)
        self._apply_account_dialog_values(acc, vals)
        if acc.id != self._primary_live_account_id and acc.id not in self._live_account_docks:
            self._create_extra_live_dock(acc, raise_dock=True)
        elif acc.id != self._primary_live_account_id and self._live_account_docks.get(acc.id) is self.live_dock:
            self._create_extra_live_dock(acc, raise_dock=True)
        self._refresh_live_desk_tables()
        dock = self._live_account_docks.get(acc.id)
        if dock is not None:
            dock.show()
            dock.raise_()
        self._live_log(
            f"Added live account '{acc.name}' as its own Live tab "
            "(Results and Backtest Parameters stay shared). "
            "Connect MT5 on that tab — parallel multi-account uses a dedicated worker process per login."
        )

    def _on_add_live_slot(self, account_id: Optional[str] = None) -> None:
        if isinstance(account_id, bool) or not account_id:
            account_id = self._focused_live_account_id or self._primary_live_account_id
        desk = self._live_desk
        desk.ensure_defaults()
        acc = desk.account_by_id(str(account_id)) or self._active_live_account()
        if acc is None:
            return
        self._focused_live_account_id = acc.id
        try:
            magic = desk.next_magic_for_account(acc.id)
        except ValueError as exc:
            QMessageBox.warning(self, "Slots", str(exc))
            return
        draft = live_accounts.LiveSlot.new(
            acc.id,
            f"Slot {len(desk.slots_for_account(acc.id)) + 1}",
            magic,
        )
        draft.timeframe = desk.next_slot_timeframe(acc.id)
        if hasattr(self, "live_symbol"):
            draft.symbol = self.live_symbol.text().strip() or "XAUUSD"
        if hasattr(self, "live_volume"):
            draft.volume = self.live_volume.text().strip() or "0.01"
        dlg = LiveSlotDialog(
            self, slot=draft, account_name=acc.name,
            preset_choices=self._list_preset_choices(),
            dashboard=self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        vals = dlg.values()
        used = {int(s.magic) for s in desk.slots}
        try:
            if int(vals["magic"]) in used:
                vals["magic"] = desk.next_magic_for_account(acc.id)
                self._live_log(f"Magic was already used — assigned {vals['magic']} instead.")
            acc_lo, acc_hi = acc.magic_range()
            try:
                mag = int(vals["magic"])
            except (TypeError, ValueError):
                mag = desk.next_magic_for_account(acc.id)
            if mag < acc_lo or mag > acc_hi:
                vals["magic"] = desk.next_magic_for_account(acc.id)
                self._live_log(f"Magic must stay in this account series {acc_lo}–{acc_hi} — assigned {vals['magic']}.")
        except ValueError as exc:
            QMessageBox.warning(self, "Slots", str(exc))
            return
        self._apply_slot_dialog_values(draft, vals)
        desk.slots.append(draft)
        self._save_live_desk()
        self._refresh_live_desk_tables()
        self._select_live_slot_id(draft.id, acc.id)
        self._live_log(
            f"Added slot '{draft.name}' {draft.symbol} {draft.timeframe} magic={draft.magic} on {acc.name}."
        )

    def _on_edit_live_slot(self, account_id: Optional[str] = None) -> None:
        if isinstance(account_id, bool) or not account_id:
            account_id = self._focused_live_account_id or self._primary_live_account_id
        slot = self._selected_live_slot(str(account_id))
        if slot is None:
            return
        if slot.id in self._live_workers:
            QMessageBox.information(
                self, "Slot running",
                "Stop live before editing this slot, then Start again.",
            )
            return
        acc = self._live_desk.account_by_id(slot.account_id)
        dlg = LiveSlotDialog(
            self, slot=slot, account_name=acc.name if acc else "",
            preset_choices=self._list_preset_choices(),
            dashboard=self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        vals = dlg.values()
        used = {int(s.magic) for s in self._live_desk.slots if s.id != slot.id}
        if int(vals["magic"]) in used:
            QMessageBox.warning(
                self, "Duplicate magic",
                f"Magic {vals['magic']} is already used. Pick another number.",
            )
            return
        self._apply_slot_dialog_values(slot, vals)
        self._save_live_desk()
        self._refresh_live_desk_tables()
        self._select_live_slot_id(slot.id, slot.account_id)
        self._live_log(f"Updated slot '{slot.name}' {slot.symbol} {slot.timeframe} magic={slot.magic}.")

    def _apply_slot_dialog_values(self, slot: live_accounts.LiveSlot, vals: dict) -> None:
        slot.name = vals["name"]
        slot.symbol = vals["symbol"]
        slot.timeframe = vals["timeframe"]
        slot.volume = vals["volume"]
        slot.magic = int(vals["magic"])
        slot.preset_file = str(vals.get("preset_file") or "")
        if hasattr(self, "live_symbol"):
            self.live_symbol.setText(slot.symbol)
        if hasattr(self, "live_timeframe"):
            idx = self.live_timeframe.findText(slot.timeframe)
            if idx >= 0:
                self.live_timeframe.setCurrentIndex(idx)
        if hasattr(self, "live_magic"):
            self.live_magic.setText(str(slot.magic))
        if hasattr(self, "live_volume"):
            self.live_volume.setText(str(slot.volume))

    def _select_live_slot_id(self, slot_id: str, account_id: Optional[str] = None) -> None:
        acc_id = account_id or self._focused_live_account_id or self._primary_live_account_id
        table = self._live_account_tables.get(acc_id)
        if table is None:
            table = getattr(self, "live_desk_table", None)
        if table is None:
            return
        for r in range(table.rowCount()):
            it = table.item(r, 0)
            if it is not None and it.data(Qt.UserRole) == slot_id:
                table.selectRow(r)
                return

    def _on_remove_live_slot(self, account_id: Optional[str] = None) -> None:
        if isinstance(account_id, bool) or not account_id:
            account_id = self._focused_live_account_id or self._primary_live_account_id
        slot = self._selected_live_slot(str(account_id))
        if slot is None:
            return
        self._delete_live_slot_by_id(slot.id, confirm=False)

    def _toggle_live_manager(self) -> None:
        """Ctrl+M — show/hide Manager without blocking Live or Backtest."""
        dlg = getattr(self, "_live_manager_dlg", None)
        if dlg is not None and _qt_widget_valid(dlg):
            if dlg.isVisible():
                dlg.hide()
                return
            dlg.refresh()
            dlg.show()
            dlg.raise_()
            return
        dlg = LiveManagerDialog(self)
        self._live_manager_dlg = dlg
        dlg.show()

    def _open_live_manager(self) -> None:
        """Ensure Manager is visible (does not toggle closed)."""
        dlg = getattr(self, "_live_manager_dlg", None)
        if dlg is not None and _qt_widget_valid(dlg) and dlg.isVisible():
            dlg.refresh()
            dlg.raise_()
            return
        self._toggle_live_manager()

    def _open_preset_manager(self) -> None:
        dlg = getattr(self, "_preset_manager_dlg", None)
        if dlg is not None and _qt_widget_valid(dlg):
            dlg.refresh()
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = PresetManagerDialog(self)
        self._preset_manager_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _refresh_live_manager_if_open(self) -> None:
        dlg = getattr(self, "_live_manager_dlg", None)
        if dlg is not None and _qt_widget_valid(dlg) and dlg.isVisible():
            dlg.refresh()

    def _raise_live_account_dock(self, acc_id: str) -> None:
        dock = self._live_account_docks.get(acc_id)
        if dock is None and acc_id == self._primary_live_account_id:
            dock = getattr(self, "live_dock", None)
        if dock is None:
            return
        self._focused_live_account_id = acc_id
        dock.show()
        dock.raise_()

    def _destroy_extra_live_dock(self, acc_id: str) -> None:
        dock = self._live_account_docks.get(acc_id)
        if dock is None or dock is getattr(self, "live_dock", None):
            return
        try:
            action = dock.toggleViewAction()
            menu = getattr(self, "_view_menu", None)
            if menu is not None and action is not None:
                menu.removeAction(action)
            if action in getattr(self, "_dock_toggle_actions", []):
                self._dock_toggle_actions.remove(action)
        except (RuntimeError, ValueError):
            pass
        try:
            self.removeDockWidget(dock)
            dock.hide()
            dock.deleteLater()
        except RuntimeError:
            pass
        self._live_account_docks.pop(acc_id, None)
        self._live_account_tables.pop(acc_id, None)
        self._live_account_status.pop(acc_id, None)
        self._live_account_status_chips.pop(acc_id, None)
        self._live_account_summaries.pop(acc_id, None)
        self._live_stop_buttons.pop(acc_id, None)
        views = getattr(self, "_live_account_log_views", None)
        if isinstance(views, dict):
            views.pop(acc_id, None)

    def _delete_live_slot_by_id(self, slot_id: str, *, confirm: bool = False) -> None:
        slot = self._live_desk.slot_by_id(slot_id)
        if slot is None:
            return
        if slot.id in self._live_workers:
            QMessageBox.warning(self, "Slot running", "Stop this slot before deleting it.")
            return
        if len(self._live_desk.slots_for_account(slot.account_id)) <= 1:
            QMessageBox.information(
                self, "Slots",
                "Keep at least one slot on this account. Delete the account in Manager if you want the Live tab gone.",
            )
            return
        if confirm:
            ans = QMessageBox.question(
                self, "Delete slot",
                f"Delete slot '{slot.name}' ({slot.symbol} {slot.timeframe})?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        if not self._live_desk.remove_slot(slot.id):
            return
        self._save_live_desk()
        self._refresh_live_desk_tables()
        self._live_log(f"Deleted slot '{slot.name}'.")

    def _delete_live_account(self, acc_id: str) -> None:
        acc = self._live_desk.account_by_id(acc_id)
        if acc is None:
            return
        if len(self._live_desk.accounts) <= 1:
            QMessageBox.information(self, "Accounts", "Keep at least one live account.")
            return
        running = [
            s.name for s in self._live_desk.slots_for_account(acc_id) if s.id in self._live_workers
        ]
        if running:
            QMessageBox.warning(
                self, "Account has running slots",
                "Stop live on this account before deleting it:\n" + ", ".join(running),
            )
            return
        ans = QMessageBox.question(
            self, "Delete account",
            f"Delete account '{acc.name}' and all of its slots? The Live tab for it will close.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        # Always kill the worker process — never leave MT5 trading after desk delete
        self._shutdown_account_worker(acc_id)
        was_connected = self.mt5_broker.is_connected and self._live_desk.active_account_id == acc_id
        if acc_id == self._primary_live_account_id:
            other = next((a for a in self._live_desk.accounts if a.id != acc_id), None)
            if other is None:
                return
            self._destroy_extra_live_dock(other.id)
            self._live_account_docks.pop(acc_id, None)
            self._live_account_tables.pop(acc_id, None)
            self._live_account_status.pop(acc_id, None)
            self._live_account_summaries.pop(acc_id, None)
            self._live_stop_buttons.pop(acc_id, None)
            views = getattr(self, "_live_account_log_views", None)
            if isinstance(views, dict):
                views.pop(acc_id, None)
            dry_boxes = getattr(self, "_live_account_dry", None)
            if isinstance(dry_boxes, dict):
                dry_boxes.pop(acc_id, None)
            self._primary_live_account_id = other.id
            self._focused_live_account_id = other.id
            self._register_live_account_ui(
                other.id,
                dock=self.live_dock,
                table=self.live_desk_table,
                status=self.live_status_label,
                summary=self.live_config_summary,
                log_view=getattr(self, "live_log_view", None),
            )
            self._live_stop_buttons[other.id] = self.live_stop_btn
            if hasattr(self, "live_dry_run_cb") and _qt_widget_valid(self.live_dry_run_cb):
                self._live_account_dry[other.id] = self.live_dry_run_cb
                self._set_account_dry_run(other.id, bool(getattr(other, "dry_run", True)))
            self.live_dock.setWindowTitle(self._live_dock_title(other))
            if hasattr(self, "live_primary_account_label"):
                self.live_primary_account_label.setText(other.name)
        else:
            self._destroy_extra_live_dock(acc_id)
            dry_boxes = getattr(self, "_live_account_dry", None)
            if isinstance(dry_boxes, dict):
                dry_boxes.pop(acc_id, None)
        if not self._live_desk.remove_account(acc_id):
            return
        if was_connected:
            self._on_live_disconnect()
        if self._live_desk.active_account_id == acc_id or not self._live_desk.active_account_id:
            self._live_desk.active_account_id = self._live_desk.accounts[0].id
        self._save_live_desk()
        self._refresh_live_desk_tables()
        self._live_log(f"Deleted live account '{acc.name}'.")

    def _sync_selected_slot_from_widgets(self) -> Optional[live_accounts.LiveSlot]:
        slot = self._selected_live_slot()
        if slot is None:
            self._live_desk.ensure_defaults()
            slot = self._live_desk.slots[0]
        slot.symbol = self.live_symbol.text().strip() or slot.symbol
        slot.timeframe = self.live_timeframe.currentText() or slot.timeframe
        try:
            slot.magic = int(self.live_magic.text().strip() or slot.magic)
        except ValueError:
            pass
        slot.volume = self.live_volume.text().strip() or slot.volume
        self._save_live_desk()
        return slot

    def _select_live_slot_row(self, account_id: str, slot_id: str) -> bool:
        """Select a slot row in that account's table so widgets sync before Start."""
        table = self._live_account_tables.get(account_id)
        if table is None and account_id == self._primary_live_account_id:
            table = getattr(self, "live_desk_table", None)
        if table is None or not _qt_widget_valid(table):
            return False
        for r in range(table.rowCount()):
            it = table.item(r, 0)
            if it is not None and it.data(Qt.UserRole) == slot_id:
                table.selectRow(r)
                self._on_live_desk_selection_changed(account_id)
                return True
        return False

    def _on_live_start_account(self, account_id: str) -> None:
        acc = self._live_desk.account_by_id(account_id)
        if acc is None:
            return
        self._focused_live_account_id = acc.id
        self._live_desk.active_account_id = acc.id
        if not self._account_connected(acc.id):
            QMessageBox.warning(
                self,
                "Not connected",
                f"Connect MT5 on the '{acc.name}' Live tab first.\n"
                "Each account uses its own worker process — you can connect several in parallel.",
            )
            return
        self._on_live_desk_selection_changed(acc.id)
        self._on_live_start(confirm=True)

    def _on_live_start_all_for_account(self, account_id: str, *, confirm: bool = True) -> None:
        """Start every stopped slot on this account (mirrors Stop live)."""
        acc = self._live_desk.account_by_id(account_id)
        if acc is None:
            return
        self._focused_live_account_id = acc.id
        self._live_desk.active_account_id = acc.id
        if not self._account_connected(acc.id):
            if confirm:
                QMessageBox.warning(
                    self,
                    "Not connected",
                    f"Connect MT5 on the '{acc.name}' Live tab first.",
                )
            else:
                self._live_log(
                    f"[clock] Start all on '{acc.name}' skipped — Connect MT5 first.",
                    account_id=acc.id,
                )
            return
        candidates = [
            s for s in self._live_desk.slots_for_account(acc.id)
            if s.id not in self._live_workers
            and s.id not in getattr(self, "_live_stopping_slots", set())
        ]
        if not candidates:
            if confirm:
                QMessageBox.information(
                    self,
                    "Start all",
                    "Every slot on this tab is already running (or there are no slots).",
                )
            return
        magics = [int(s.magic) for s in candidates]
        if len(magics) != len(set(magics)):
            if confirm:
                QMessageBox.warning(
                    self,
                    "Duplicate magic",
                    "Two or more stopped slots share the same magic. "
                    "Give each slot a unique magic, then Start all again.",
                )
            else:
                self._live_log(
                    f"[clock] Start all on '{acc.name}' skipped — duplicate magics.",
                    account_id=acc.id,
                )
            return
        running_magics = {
            int(self._live_desk.slot_by_id(sid).magic)
            for sid in self._live_workers
            if self._live_desk.slot_by_id(sid) is not None
        }
        clash = [s for s in candidates if int(s.magic) in running_magics]
        if clash:
            if confirm:
                QMessageBox.warning(
                    self,
                    "Magic in use",
                    "These slots use a magic already running:\n"
                    + "\n".join(f"• {s.name} magic={s.magic}" for s in clash),
                )
            else:
                self._live_log(
                    f"[clock] Start all on '{acc.name}' skipped — magic clash.",
                    account_id=acc.id,
                )
            return

        dry_on = self._account_dry_run_checked(acc.id)
        if confirm:
            lines = []
            for s in candidates:
                lines.append(
                    f"• {s.name} · {s.symbol} @ {s.timeframe} · "
                    f"{self._slot_strategy_label(s)} · magic={s.magic} lots={s.volume}"
                )
            dry = "ON (no orders)" if dry_on else "OFF (real orders)"
            body = (
                f"Start {len(candidates)} slot(s) on '{acc.name}'?\n"
                f"Dry run: {dry}\n\n" + "\n".join(lines)
            )
            ans = QMessageBox.question(
                self,
                "Start all — confirm",
                body,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans != QMessageBox.Yes:
                self._live_log("Start all cancelled.")
                return
            if not dry_on:
                ans2 = QMessageBox.warning(
                    self,
                    "Send real orders?",
                    f"Dry run is OFF — all listed slots will send real MT5 orders.\n\n{body}\n\nContinue?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if ans2 != QMessageBox.Yes:
                    return

        started = 0
        failed = []
        for slot in candidates:
            if not self._select_live_slot_row(acc.id, slot.id):
                failed.append(f"{slot.name}: could not select row")
                continue
            ok = self._on_live_start(confirm=False)
            if ok:
                started += 1
            else:
                failed.append(slot.name)
        prefix = "[clock] " if not confirm else ""
        self._live_log(
            f"{prefix}Start all on '{acc.name}': started {started}/{len(candidates)}.",
            account_id=acc.id,
        )
        if failed and confirm:
            QMessageBox.warning(
                self,
                "Start all",
                f"Started {started} slot(s).\nCould not start:\n"
                + "\n".join(f"• {n}" for n in failed),
            )

    def _on_live_start(self, *, confirm: bool = True) -> bool:
        slot = self._sync_selected_slot_from_widgets()
        if slot is None:
            return False
        acc = self._live_desk.account_by_id(slot.account_id)
        if not self._account_connected(slot.account_id):
            if confirm:
                QMessageBox.warning(
                    self, "Not connected",
                    "Click Connect MT5 on this account's Live tab first.\n"
                    "Live trading requires Windows + MetaTrader5. "
                    "Use a separate MT5 terminal path per account for parallel logins.",
                )
            return False
        if slot.id in self._live_workers:
            if confirm:
                QMessageBox.information(self, "Live", f"Slot '{slot.name}' is already running.")
            return False
        if slot.id in getattr(self, "_live_stopping_slots", set()):
            if confirm:
                QMessageBox.information(
                    self, "Live",
                    f"Slot '{slot.name}' is still stopping — wait a moment, then Start again.",
                )
            else:
                self._live_log(f"[Start] {slot.name}: still stopping — skipped.")
            return False
        handle_probe = self._account_handles.get(slot.account_id)
        if handle_probe is not None and slot.id in handle_probe.running_slots:
            if confirm:
                QMessageBox.information(
                    self, "Live",
                    f"Slot '{slot.name}' is still marked running in the worker. "
                    "Wait for Stop to finish, then try again.",
                )
            return False
        running_magics = {
            int(self._live_desk.slot_by_id(sid).magic)
            for sid in self._live_workers
            if self._live_desk.slot_by_id(sid) is not None
        }
        if int(slot.magic) in running_magics:
            if confirm:
                QMessageBox.warning(
                    self, "Magic in use",
                    f"Magic {slot.magic} is already used by a running slot. Give this slot a unique magic.",
                )
            return False
        if not self._live_desk.magics_unique():
            if confirm:
                QMessageBox.warning(
                    self, "Duplicate magic",
                    "Each slot needs a unique magic number so MT5 positions stay isolated.",
                )
            return False

        try:
            live_cfg = self._build_live_run_config()
            acc = self._live_desk.account_by_id(slot.account_id)
            if acc is not None:
                live_cfg = dataclasses.replace(
                    live_cfg,
                    max_daily_loss_usd=float(acc.max_daily_loss_usd or 0),
                    dry_run=self._account_dry_run_checked(acc.id),
                )
                acc_spread = float(getattr(acc, "max_spread_points", 0) or 0)
                if acc_spread > 0:
                    live_cfg = dataclasses.replace(
                        live_cfg,
                        max_spread_points=acc_spread,
                    )
            live_cfg = dataclasses.replace(
                live_cfg,
                notify_enabled=bool(getattr(slot, "notify_enabled", True)),
                slot_id=str(slot.id),
                slot_name=str(slot.name or ""),
                preset_name=str(getattr(slot, "preset_file", "") or "") or "Parameters panel",
                account_id=str(slot.account_id or getattr(live_cfg, "account_id", "") or ""),
                account_name=(
                    acc.name if acc is not None else getattr(live_cfg, "account_name", "") or ""
                ),
            )
            pattern, pattern_type, strategy_config, indicator_stack = (
                self._collect_live_strategy_for_slot(slot)
            )
            if hammer_context_logic.is_context_pattern_type(pattern_type):
                pull = float(getattr(strategy_config, "entry_pullback_pct", 0.0) or 0.0)
                if hammer_context_logic.is_35_pattern_type(pattern_type):
                    self._live_log(
                        f"[Start] {slot.name}: pullback entry {pull:g}% of SL "
                        f"(BUY waits down / SELL waits up; TP from signal entry × RR)."
                    )
        except Exception as e:
            if confirm:
                QMessageBox.critical(self, "Invalid parameters", f"Could not read strategy settings:\n{e}")
            else:
                self._live_log(f"[Start] {slot.name}: invalid parameters — {e}")
            return False

        if pattern_type == "hammer":
            test_lines = logic.run_hammer_direction_self_test(strategy_config)
            if any("FAIL" in ln for ln in test_lines):
                if confirm:
                    ans = QMessageBox.warning(
                        self,
                        "Direction rules failed self-test",
                        "\n".join(test_lines)
                        + "\n\nStart live anyway? (Not recommended — fix Direction tab first.)",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if ans != QMessageBox.Yes:
                        return False
                else:
                    self._live_log(
                        f"[Start] {slot.name}: direction self-test failed — skipped in Start all."
                    )
                    return False
            else:
                self._live_log("Direction self-test OK: " + test_lines[0])

        live_tf = live_cfg.timeframe_label
        tf_settings = getattr(strategy_config, "timeframe_settings", None) or {}
        if live_tf not in tf_settings:
            if confirm:
                QMessageBox.warning(
                    self,
                    "Timeframe settings missing",
                    f"No RR/SL settings found for live timeframe {live_tf} in Parameters → Timeframes.\n"
                    "Set RR and Max SL for that row, then Start live again.",
                )
            else:
                self._live_log(
                    f"[Start] {slot.name}: missing timeframe settings for {live_tf}."
                )
            return False

        sym_ok, sym_msg, resolved_sym = True, f"Symbol {live_cfg.symbol}", live_cfg.symbol.strip()
        handle = self._account_handles.get(slot.account_id)
        use_remote = handle is not None and handle.connected
        if not use_remote and self.mt5_broker.is_connected:
            sym_ok, sym_msg, resolved_sym = self.mt5_broker.resolve_and_ensure_symbol(live_cfg.symbol)
            if not sym_ok:
                if confirm:
                    QMessageBox.warning(self, "Symbol not ready", sym_msg)
                self._live_log(f"[BLOCKED] {sym_msg}")
                return False
        elif use_remote:
            sym_msg = (
                f"Symbol '{live_cfg.symbol}' will be resolved inside the "
                f"'{handle.account_name}' worker process."
            )
        if resolved_sym != live_cfg.symbol.strip():
            live_cfg = dataclasses.replace(live_cfg, symbol=resolved_sym)
            self.live_symbol.setText(resolved_sym)
        self._live_log(sym_msg)

        self._refresh_live_strategy_summary()
        if use_remote:
            info = handle.account_info or {}
            try:
                is_demo = int(info.get("trade_mode")) == 0 if info.get("trade_mode") is not None else None
            except Exception:
                is_demo = None
        else:
            is_demo = self.mt5_broker.account_is_demo()
        if not live_cfg.sessions_enabled and self._time_filter_mode() == "sessions":
            if confirm:
                QMessageBox.warning(
                    self, "No Sessions Selected",
                    "Select at least one trading session (Asian / London / US), "
                    "or switch to Indian time mode.",
                )
            return False

        real_money = is_demo is False

        if live_cfg.demo_accounts_only and real_money:
            if confirm:
                QMessageBox.warning(self, "Demo-only mode", "Demo-only is on but this is a LIVE account.")
            return False
        risk_err = live_trading.validate_risk_config(live_cfg, real_money=real_money)
        if risk_err and not live_cfg.dry_run:
            if confirm:
                QMessageBox.warning(self, "Set risk limits", risk_err)
            return False

        preflight = self._live_preflight_notes(live_cfg)
        preflight.extend(self._live_indicator_preflight_lines(indicator_stack))
        if getattr(live_cfg, "ist_time_filter_enabled", False):
            preflight.append(
                f"Filter: Indian time {live_cfg.ist_time_start}–{live_cfg.ist_time_end} IST"
            )
        else:
            sess_on = live_cfg.sessions_enabled or list(sessions.SESSION_ORDER)
            if set(sess_on) != set(sessions.SESSION_ORDER):
                preflight.append(f"Filter: sessions {', '.join(sess_on)}")
            else:
                preflight.append("Filter: all sessions (Asian / London / US)")

        entry_rules = []
        for attr in ("entry_rule", "inverted_entry_rule"):
            rule = getattr(strategy_config, attr, None)
            if rule is not None:
                entry_rules.append(str(getattr(rule, "value", rule)))
        if any("CLOSE" in r.upper() for r in entry_rules):
            preflight.append(
                "WARNING: Entry uses NEXT_CANDLE_CLOSE — live evaluates the forming bar "
                "(close not final). Prefer NEXT_CANDLE_OPEN for live/backtest parity."
            )
        offset_warning = live_history.entry_offset_ignored_warning(
            strategy_config,
            pattern_type,
            live_cfg.order_mode,
            bool(getattr(live_cfg, "limit_offset_from_market", True)),
        )
        if offset_warning:
            preflight.insert(0, offset_warning + "\n")
            self._live_log(f"[Start] {slot.name}: {offset_warning}")

        if pattern_type == "hammer":
            preflight.append(f"Direction: {logic.describe_hammer_direction_matrix(strategy_config)}")
            preflight.append(f"Entry/Exit: {logic.describe_hammer_entry_exit(strategy_config)}")
            preflight.append(
                "These Direction + Entry/Exit rows are the same objects used in backtest "
                "(lots/risk caps still come from the Live panel, not Run Settings)."
            )
        elif hammer_context_logic.is_context_pattern_type(pattern_type):
            preflight.append(f"Rules: {hammer_context_logic.describe_hammer_context_rules(strategy_config)}")
            preflight.append(f"Entry/Exit: {hammer_context_logic.describe_hammer_context_entry_exit(strategy_config)}")
        tf_set = tf_settings.get(live_tf)
        if tf_set is not None:
            preflight.append(
                f"Logic params for {live_tf}: RR={tf_set.rr_multiple} max SL=${tf_set.max_sl_usd} "
                f"(from Parameters → Timeframes)."
            )
        strategy_label = self._remember_slot_strategy_label(slot, pattern)
        summary = (
            f"• {strategy_label} on {live_cfg.symbol} @ {live_cfg.timeframe_label} "
            f"magic={live_cfg.magic} lots={live_cfg.volume}"
        )
        pre_body = "\n".join(preflight + [""] + [summary])
        if confirm:
            ans = QMessageBox.question(
                self, "Start live — confirm", f"{pre_body}\n\nStart live?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if ans != QMessageBox.Yes:
                self._live_log("Start live cancelled at pre-flight checklist.")
                return False

            if not live_cfg.dry_run:
                acct = "LIVE / real money" if real_money else "this account"
                ans = QMessageBox.warning(
                    self, "Send real orders?",
                    f"Dry run is OFF — orders will be sent to MT5 ({acct}).\n\n{pre_body}\n\nContinue?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if ans != QMessageBox.Yes:
                    return False

        self._save_live_settings()
        slot_acc = self._live_desk.account_by_id(slot.account_id)
        slot_journal = slot_journal_dir(
            APP_DIR,
            slot.account_id,
            slot_acc.name if slot_acc else "",
            slot.id,
            slot.name,
            slot.timeframe,
        )
        live_cfg = dataclasses.replace(
            live_cfg,
            journal_dir=slot_journal,
            order_comment=f"H-{slot.name[:10]}-{slot.timeframe}"[:31],
        )
        self._active_live_journal_dir = slot_journal
        handle = self._account_handles.get(slot.account_id)
        if handle is not None and handle.connected:
            try:
                handle.send(
                    "start_slot",
                    slot_id=slot.id,
                    live_config=live_cfg,
                    pattern_type=pattern_type,
                    pattern_label=pattern,
                    strategy_config=strategy_config,
                    indicator_stack=indicator_stack,
                )
            except Exception as exc:
                if confirm:
                    QMessageBox.critical(self, "Start live", f"Could not start slot in account worker:\n{exc}")
                else:
                    self._live_log(f"[Start] {slot.name}: worker error — {exc}")
                return False
            self._live_workers[slot.id] = {
                "account_id": slot.account_id,
                "remote": True,
                "strategy_label": strategy_label,
                "pattern_label": pattern,
                "preset_file": (slot.preset_file or "").strip(),
                "journal_dir": slot_journal,
            }
            self._live_log(
                f"Start live sent to worker '{handle.account_name}' "
                f"(slot '{slot.name}', {strategy_label}).",
                account_id=slot.account_id,
                journal_dir=slot_journal,
            )
            if not self._live_health_timer.isActive():
                self._live_health_timer.start()
            self._update_live_stop_buttons()
            self._refresh_live_desk_tables()
            eq0 = self._account_session_equity_by_id.get(slot.account_id)
            if eq0:
                self._account_session_equity = eq0
            return True

        # Fail closed: never use shared in-process MT5 when multi-account workers exist
        other_workers = any(
            h.is_alive() for aid, h in self._account_handles.items() if aid != slot.account_id
        )
        own_handle = self._account_handles.get(slot.account_id)
        if (
            self._any_account_worker_connected()
            or other_workers
            or (own_handle is not None and own_handle.is_alive() and not own_handle.connected)
        ):
            msg = (
                f"Connect MT5 on this account’s Live tab first so slot '{slot.name}' "
                "trades only through its own worker process (prevents wrong-account orders)."
            )
            if confirm:
                QMessageBox.warning(self, "Connect worker first", msg)
            self._live_log(f"[SAFETY] {msg}", account_id=slot.account_id)
            return False

        # Legacy in-process path (single login in this window only)
        if self.mt5_broker.is_connected and acc is not None:
            info = self.mt5_broker.account_info_dict() or {}
            expected = (acc.login or "").strip()
            actual = str(info.get("login") or "")
            if expected and actual and expected != actual:
                msg = (
                    f"Terminal login {actual} ≠ account '{acc.name}' login {expected}. "
                    "Refusing Start to avoid wrong-account trades."
                )
                if confirm:
                    QMessageBox.warning(self, "Wrong MT5 login", msg)
                self._live_log(f"[SAFETY] {msg}", account_id=slot.account_id)
                return False

        _log_aid = str(slot.account_id)
        _log_journal = slot_journal
        engine = live_trading.LiveTradingEngine(
            broker=self.mt5_broker,
            live_config=live_cfg,
            pattern_type=pattern_type,
            pattern_label=pattern,
            strategy_config=strategy_config,
            indicator_stack=indicator_stack,
            log=lambda m, aid=_log_aid, jd=_log_journal: self._live_log(
                m, account_id=aid, journal_dir=jd
            ),
        )
        thread = LiveTradingThread(engine, slot_id=slot.id)
        thread.slot_finished.connect(self._on_live_slot_finished)
        thread.slot_crashed.connect(self._on_live_slot_crashed)
        self._live_workers[slot.id] = {
            "engine": engine,
            "thread": thread,
            "account_id": slot.account_id,
            "strategy_label": strategy_label,
            "pattern_label": pattern,
            "preset_file": (slot.preset_file or "").strip(),
            "journal_dir": slot_journal,
        }
        self._live_engine = engine
        self._live_thread = thread
        thread.start()
        if self._account_session_equity is None:
            info = self.mt5_broker.account_info_dict() or {}
            try:
                self._account_session_equity = float(info.get("equity") or 0)
            except (TypeError, ValueError):
                self._account_session_equity = 0.0
        self._live_log(
            f"Started slot '{slot.name}' | {strategy_label} | {live_cfg.symbol} @ {live_cfg.timeframe_label} | "
            f"lots={live_cfg.volume} magic={live_cfg.magic}",
            account_id=slot.account_id,
            journal_dir=slot_journal,
        )
        self._live_log(
            live_trading.summarize_strategy_params(
                strategy_config, live_cfg.timeframe_label, pattern_type,
            ),
            account_id=slot.account_id,
            journal_dir=slot_journal,
        )

        self._live_health_timer.start()
        self.live_start_btn.setEnabled(True)
        self._update_live_stop_buttons()
        dry = "ON (no orders)" if live_cfg.dry_run else "OFF (orders enabled)"
        nrun = len(self._live_workers)
        self._set_app_status(f"Live: {nrun} slot(s) running, dry run {dry}")
        if live_cfg.telegram_enabled and live_cfg.telegram_bot_token and live_cfg.telegram_chat_id:
            self._live_log("[TELEGRAM] Alerts enabled for all order events.")
        elif live_cfg.telegram_enabled:
            self._live_log("[TELEGRAM] Enabled but token or chat id missing — no alerts will send.")
        self._refresh_live_desk_tables()
        dock = self._live_account_docks.get(
            self._focused_live_account_id, self.live_dock
        )
        if dock is not None:
            dock.show()
            dock.raise_()
        return True

    def _on_live_worker_finished(self):
        if self._live_thread is not None and not self._live_thread.isRunning():
            if not self._live_workers:
                self._live_health_timer.stop()
                self._finalize_live_worker_stopped()

    def _on_live_slot_finished(self, slot_id: str):
        worker = self._live_workers.pop(slot_id, None) or {}
        slot = self._live_desk.slot_by_id(slot_id)
        name = slot.name if slot else slot_id
        aid = str(worker.get("account_id") or (slot.account_id if slot else "") or "")
        self._live_log(
            f"Slot '{name}' stopped.",
            account_id=aid or None,
            journal_dir=str(worker.get("journal_dir") or "") or None,
        )
        self._refresh_live_desk_tables()
        if self._live_workers:
            first = next(iter(self._live_workers.values()))
            self._live_engine = first.get("engine")
            self._live_thread = first.get("thread")
            self._set_app_status(f"Live: {len(self._live_workers)} slot(s) running")
            return
        self._live_health_timer.stop()
        self._finalize_live_worker_stopped()

    def _on_live_slot_crashed(self, slot_id: str, detail: str):
        worker = self._live_workers.get(slot_id) or {}
        slot = self._live_desk.slot_by_id(slot_id)
        aid = str(worker.get("account_id") or (slot.account_id if slot else "") or "")
        self._live_log(
            f"[FATAL] Slot {slot_id} crashed:\n{detail}",
            account_id=aid or None,
            journal_dir=str(worker.get("journal_dir") or "") or None,
        )
        QMessageBox.critical(
            self, "Live slot stopped",
            "A live slot stopped unexpectedly. Check that account’s Activity log.",
        )

    def _on_live_worker_crashed(self, detail: str):
        self._live_log(f"[FATAL] Live worker crashed:\n{detail}")
        self._live_health_timer.stop()
        QMessageBox.critical(
            self, "Live worker stopped",
            "Live trading stopped unexpectedly. Check Live — Log.",
        )
        self._finalize_live_worker_stopped()

    def _finalize_live_worker_stopped(self):
        self._live_workers.clear()
        self._live_engine = None
        self._live_thread = None
        self._active_live_journal_dir = None
        self._account_session_equity = None
        if hasattr(self, "live_start_btn"):
            self.live_start_btn.setEnabled(True)
        self._update_live_stop_buttons()
        self._set_app_status("Live: stopped")
        self._refresh_live_desk_tables()

    def _check_live_worker_health(self):
        import time as _time

        for sid, worker in list(self._live_workers.items()):
            if worker.get("remote"):
                continue
            eng = worker.get("engine")
            if eng is None:
                continue
            stale_sec = _time.monotonic() - eng.last_heartbeat_mono
            if stale_sec > 90:
                self._live_log(f"[WARN] Slot {sid}: no heartbeat for {stale_sec:.0f}s.")
        for account_id, handle in list(self._account_handles.items()):
            if not handle.connected:
                continue
            if handle.last_heartbeat and (_time.monotonic() - handle.last_heartbeat) > 90:
                self._live_log(
                    f"[WARN] Account worker '{handle.account_name}' heartbeat stale."
                )
            # Per-account daily loss using equity from worker heartbeats
            acc = self._live_desk.account_by_id(account_id)
            max_loss = float(getattr(acc, "max_daily_loss_usd", 0) or 0) if acc else 0.0
            if max_loss <= 0:
                continue
            start_eq = self._account_session_equity_by_id.get(account_id)
            try:
                eq = float((handle.account_info or {}).get("equity") or 0)
            except (TypeError, ValueError):
                continue
            if not start_eq or eq <= 0:
                if eq > 0:
                    self._account_session_equity_by_id[account_id] = eq
                continue
            dd = start_eq - eq
            if dd >= max_loss:
                self._live_log(
                    f"[SAFETY] '{handle.account_name}' daily loss ${dd:.2f} "
                    f"reached cap ${max_loss:.2f} — stopping that account's slots."
                )
                self._stop_live_slots_for_account(account_id)
        if not self._live_workers or self._account_session_equity is None:
            return
        if not self.mt5_broker.is_connected:
            return
        acc = self._live_desk.account_by_id(self._live_desk.active_account_id)
        max_loss = float(getattr(acc, "max_daily_loss_usd", 0) or 0) if acc else 0.0
        if max_loss <= 0:
            return
        info = self.mt5_broker.account_info_dict() or {}
        try:
            eq = float(info.get("equity") or 0)
        except (TypeError, ValueError):
            return
        dd = self._account_session_equity - eq
        if dd >= max_loss:
            self._live_log(
                f"[SAFETY] Account daily loss ${dd:.2f} reached cap ${max_loss:.2f} — stopping all slots."
            )
            self._stop_live_trading()

    def _stop_live_slots_for_account(self, account_id: str) -> None:
        ids = {s.id for s in self._live_desk.slots_for_account(account_id)}
        targets = [
            (sid, worker) for sid, worker in list(self._live_workers.items()) if sid in ids
        ]
        if not targets:
            return
        acc = self._live_desk.account_by_id(account_id)
        self._live_log(f"Stop live on '{acc.name if acc else account_id}'…")
        handle = self._account_handles.get(account_id)
        if handle is not None and handle.is_alive():
            try:
                handle.send("stop_all_slots")
            except Exception as exc:
                self._live_log(f"[WARN] stop_all_slots: {exc}")
        for sid, worker in targets:
            if worker.get("remote"):
                # Keep in _live_workers until slot_stopped — blocks Start race
                getattr(self, "_live_stopping_slots", set()).add(sid)
                continue
            eng = worker.get("engine")
            th = worker.get("thread")
            if eng is not None:
                eng.request_stop()
            if th is not None and th.isRunning():
                th.request_stop()
                th.wait(8000)
            self._live_workers.pop(sid, None)
            getattr(self, "_live_stopping_slots", set()).discard(sid)
        if self._live_workers:
            first = next(iter(self._live_workers.values()))
            self._live_engine = first.get("engine")
            self._live_thread = first.get("thread")
            self._update_live_stop_buttons()
            self._refresh_live_desk_tables()
            self._set_app_status(f"Live: {len(self._live_workers)} slot(s) running")
            return
        self._live_health_timer.stop()
        self._finalize_live_worker_stopped()

    def _account_magic_list(self, account_id: str) -> List[int]:
        acc = self._live_desk.account_by_id(account_id)
        magics = [int(s.magic) for s in self._live_desk.slots_for_account(account_id)]
        if acc is not None:
            lo, hi = acc.magic_range()
            magics.extend(range(lo, hi + 1))
        return sorted(set(magics))

    def _emergency_flatten_account(self, account_id: str, reason: str = "emergency") -> None:
        acc = self._live_desk.account_by_id(account_id)
        name = acc.name if acc else account_id
        magics = self._account_magic_list(account_id)
        self._live_log(f"[{reason.upper()}] Flatten '{name}' magics {magics[0] if magics else '?'}…")
        self._stop_live_slots_for_account(account_id)
        handle = self._account_handles.get(account_id)
        if handle is not None and handle.is_alive() and handle.connected:
            try:
                handle.send("emergency_close", magics=magics)
            except Exception as exc:
                self._live_log(f"[{reason}] worker emergency failed: {exc}")
            return
        if not self.mt5_broker.is_connected:
            self._live_log(f"[{reason}] Slots stopped. Connect MT5 to close open positions.")
            return
        closed, failed, detail = self.mt5_broker.close_positions_for_magics(magics)
        self._live_log(f"[{reason}] '{name}': closed {closed}, failed {failed}. {detail}")
        if failed:
            QMessageBox.warning(
                self, "Flatten incomplete",
                f"Closed {closed}, failed {failed} on '{name}'.\n{detail}",
            )

    def _on_flatten_timer_tick(self) -> None:
        try:
            self._check_live_schedule_timers()
        except Exception as exc:
            try:
                self._live_log(f"[clock] timer error: {exc}")
            except Exception:
                pass

    def _schedule_fire_once(self, key: str, today: str, target: str) -> bool:
        """Return True the first time this key fires today at target HH:MM."""
        fired_key = f"{today}:{target}"
        store = getattr(self, "_schedule_fired_on", None)
        if store is None:
            self._schedule_fired_on = {}
            store = self._schedule_fired_on
        if store.get(key) == fired_key:
            return False
        store[key] = fired_key
        return True

    def _check_live_schedule_timers(self) -> None:
        """Local-clock Start all / Stop live / Flatten per account."""
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        hhmm = now.strftime("%H:%M")
        for acc in list(self._live_desk.accounts):
            start_t = live_accounts.normalize_hhmm(
                getattr(acc, "schedule_start_hhmm", "") or ""
            )
            if start_t and start_t == hhmm:
                if self._schedule_fire_once(f"{acc.id}:start", today, start_t):
                    self._live_log(
                        f"[clock] Schedule start {start_t} — '{acc.name}'",
                        account_id=acc.id,
                    )
                    self._on_live_start_all_for_account(acc.id, confirm=False)

            stop_t = live_accounts.normalize_hhmm(
                getattr(acc, "schedule_stop_hhmm", "") or ""
            )
            if stop_t and stop_t == hhmm:
                if self._schedule_fire_once(f"{acc.id}:stop", today, stop_t):
                    self._live_log(
                        f"[clock] Schedule stop {stop_t} — stop slots + close positions "
                        f"on '{acc.name}'",
                        account_id=acc.id,
                    )
                    # Global/schedule stop = end of session: halt bots AND flatten.
                    self._emergency_flatten_account(
                        acc.id, reason=f"schedule stop {stop_t}",
                    )

            raw = (acc.flatten_hhmm or "").strip()
            target = live_accounts.normalize_hhmm(raw)
            if not target:
                continue
            if hhmm != target:
                continue
            # Same minute as schedule stop already flattened — skip duplicate close.
            if stop_t and target == stop_t:
                continue
            # Keep legacy flatten map for compatibility
            fired_key = f"{today}:{target}"
            if self._flatten_fired_on.get(acc.id) == fired_key:
                continue
            self._flatten_fired_on[acc.id] = fired_key
            self._emergency_flatten_account(acc.id, reason=f"clock {target}")

    def _check_flatten_timers(self) -> None:
        """Back-compat alias — schedule + flatten share one tick."""
        self._check_live_schedule_timers()

    def _stop_live_trading(self):
        if self._live_worker_running() or any(
            h.running_slots for h in self._account_handles.values()
        ):
            self._live_log("Stop live requested — shutting down all slots…")
            self._set_app_status("Live: stopping…")
        for account_id, handle in list(self._account_handles.items()):
            if handle.is_alive():
                try:
                    handle.send("stop_all_slots")
                except Exception:
                    pass
        for worker in list(self._live_workers.values()):
            if worker.get("remote"):
                continue
            eng = worker.get("engine")
            th = worker.get("thread")
            if eng is not None:
                eng.request_stop()
            if th is not None and th.isRunning():
                th.request_stop()
                th.wait(8000)
        if self._live_engine is not None:
            self._live_engine.request_stop()
        if self._live_thread is not None and self._live_thread.isRunning():
            self._live_thread.request_stop()
            self._live_thread.wait(8000)
        self._live_workers.clear()
        self._live_health_timer.stop()
        self._finalize_live_worker_stopped()

    def _live_worker_running(self) -> bool:
        if self._live_workers:
            for w in self._live_workers.values():
                if w.get("remote"):
                    return True
                th = w.get("thread")
                if th is not None and th.isRunning():
                    return True
        return self._live_thread is not None and self._live_thread.isRunning()

    def _build_results_panel(self) -> QWidget:
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(8, 14, 14, 14)

        # Above every Results tab, so a screenshot of any of them names the data it came from.
        banner_row = QHBoxLayout()
        self.run_data_banner = QLabel()
        self.run_data_banner.setObjectName("runDataBanner")
        self.run_data_banner.setWordWrap(True)
        self.run_data_banner.setTextFormat(Qt.RichText)
        self.run_data_banner.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
        )
        self.run_data_banner.setOpenExternalLinks(False)
        self.run_data_banner.linkActivated.connect(self._toggle_run_data_banner)
        self.run_data_banner.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.run_data_banner.setMinimumWidth(200)
        banner_row.addWidget(self.run_data_banner, 1)
        self.run_data_details_btn = QPushButton("Data details…")
        self.run_data_details_btn.setObjectName("secondaryButton")
        self.run_data_details_btn.setToolTip(
            "Full data manifest of this run: every file with SHA-256, candle counts, "
            "date range, account/server, preset and build."
        )
        self.run_data_details_btn.clicked.connect(self._show_run_manifest_dialog)
        banner_row.addWidget(self.run_data_details_btn, 0, Qt.AlignTop)
        layout.addLayout(banner_row)
        self._run_manifest: Dict[str, Any] = {}
        self._show_run_manifest("")

        self.results_tabs = QTabWidget()
        self.results_tabs.setObjectName("resultsMainTabs")
        layout.addWidget(self.results_tabs, 1)

        metrics_tab = QWidget()
        metrics_outer = QVBoxLayout(metrics_tab)
        metrics_toolbar = QHBoxLayout()
        arrange_metrics_btn = QPushButton("Arrange metrics…")
        arrange_metrics_btn.setObjectName("secondaryButton")
        arrange_metrics_btn.setToolTip(
            "Choose which metrics and tabs appear, in what order, and which panels show "
            "above the tables. Saved for next launches."
        )
        arrange_metrics_btn.clicked.connect(self._on_arrange_metrics_clicked)
        metrics_toolbar.addWidget(arrange_metrics_btn)
        self.run_params_all_btn = QPushButton("All parameters\u2026")
        self.run_params_all_btn.setObjectName("secondaryButton")
        self.run_params_all_btn.setToolTip("Every parameter this run used, tab by tab.")
        self.run_params_all_btn.clicked.connect(self._show_all_run_parameters_dialog)
        metrics_toolbar.addWidget(self.run_params_all_btn)
        metrics_toolbar.addStretch(1)
        metrics_outer.addLayout(metrics_toolbar)

        self.run_params_box = QGroupBox("Parameters tested")
        params_lay = QVBoxLayout(self.run_params_box)
        params_lay.setContentsMargins(8, 6, 8, 6)
        params_lay.setSpacing(4)
        self.run_params_summary = QLabel()
        self.run_params_summary.setWordWrap(True)
        self.run_params_summary.setTextFormat(Qt.RichText)
        self.run_params_summary.setObjectName("liveSummaryCard")
        self.run_params_summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.run_params_summary.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        summary_scroll = QScrollArea()
        summary_scroll.setWidgetResizable(True)
        summary_scroll.setFrameShape(QFrame.NoFrame)
        summary_scroll.setWidget(self.run_params_summary)
        params_lay.addWidget(summary_scroll, 1)

        metrics_lower = QWidget()
        metrics_layout = QVBoxLayout(metrics_lower)
        metrics_layout.setContentsMargins(0, 0, 0, 0)
        self.metrics_splitter = QSplitter(Qt.Vertical)
        self.metrics_splitter.setChildrenCollapsible(False)
        self.metrics_splitter.addWidget(self.run_params_box)
        self.metrics_splitter.addWidget(metrics_lower)
        self.metrics_splitter.setStretchFactor(0, 0)
        self.metrics_splitter.setStretchFactor(1, 1)
        self.metrics_splitter.setSizes([190, 560])
        metrics_outer.addWidget(self.metrics_splitter, 1)
        self._show_run_parameters(None)

        self.results_color_legend = QLabel(
            'Color key: '
            '<span style="background-color:#D7F5DD; padding:2px 10px; border-radius:4px;">BUY</span> '
            '<span style="background-color:#FADBD8; padding:2px 10px; border-radius:4px;">SELL</span> '
            '<span style="background-color:#D2E3FC; padding:2px 10px; border-radius:4px;">Candle bias</span>'
            '<br>Trade count: <b>Total Trades</b> is WIN + LOSS only. '
            'Overlap skips are <b>Skipped Overlap</b> (not in Total Trades). '
            'Taken setups = Total Trades + Skipped Overlap + Still Open. '
            'By Timeframe lists each TF three times (best / candle-bias / worst) — do not add those rows. '
            '30m often has more skips than 1h because signals are denser while a trade is still open.'
            '<br><b>By Session</b>: Asian 00:00–07:59 · London 08:00–15:59 · US 16:00–23:59 '
            f'({sessions.BROKER_TIME_LABEL} or IST — Timeframes tab). Filter sessions / IST window there. '
            'Breakdown <b>Net PnL / wins / losses</b> sum to Overall. Account-only fields '
            '(starting/ending capital, return, drawdown) appear only for Overall and separate market accounts.'
            + RESULTS_MAX_SL_NOTE
        )
        self.results_color_legend.setTextFormat(Qt.RichText)
        self.results_color_legend.setObjectName("sectionHint")
        metrics_layout.addWidget(self.results_color_legend)

        self.buy_sell_summary = QLabel(
            "BUY vs SELL summary will appear here after a backtest."
        )
        self.buy_sell_summary.setWordWrap(True)
        self.buy_sell_summary.setTextFormat(Qt.RichText)
        self.buy_sell_summary.setObjectName("liveSummaryCard")
        metrics_layout.addWidget(self.buy_sell_summary)

        self.metrics_sub_tabs = QTabWidget()
        metrics_layout.addWidget(self.metrics_sub_tabs)

        self.overall_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.overall_table), "Overall")

        self.by_timeframe_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.by_timeframe_table), "By Timeframe")

        self.by_direction_table = self._make_metrics_table()
        dir_wrap = QWidget()
        dir_layout = QVBoxLayout(dir_wrap)
        dir_layout.setContentsMargins(0, 0, 0, 0)
        self.buy_sell_direction_note = QLabel(
            "Full BUY / SELL breakdown by exit model. See the green summary card above for the quick verdict."
        )
        self.buy_sell_direction_note.setObjectName("sectionHint")
        self.buy_sell_direction_note.setWordWrap(True)
        dir_layout.addWidget(self.buy_sell_direction_note)
        dir_layout.addWidget(self._wrap_table(self.by_direction_table), 1)
        self.metrics_sub_tabs.addTab(dir_wrap, "By Direction")

        self.by_session_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.by_session_table), "By Session")

        self.by_market_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.by_market_table), "By Market")

        self.by_year_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.by_year_table), "By Year")

        self.by_month_table = self._make_metrics_table()
        self.metrics_sub_tabs.addTab(self._wrap_table(self.by_month_table), "By Month")
        self._metric_tab_pages = {
            self.metrics_sub_tabs.tabText(i): self.metrics_sub_tabs.widget(i)
            for i in range(self.metrics_sub_tabs.count())
        }
        self._apply_metrics_layout_widgets()

        self.results_tabs.addTab(metrics_tab, "Metrics")

        trades_tab = QWidget()
        trades_layout = QVBoxLayout(trades_tab)
        trades_hint = QLabel(
            "Individual trades from the last run. "
            "<b>Row background:</b> green = BUY, red = SELL, blue = candle-bias exit model. "
            "<b>Text color:</b> <span style='color:#137333'>green = WIN</span>, "
            "<span style='color:#C5221F'>red = LOSS</span>.<br>"
            "Use <b>Show</b> / <b>Sort</b> to inspect wins, losses, newest (near end date), or oldest "
            "(near start date). <b>Double-click a row</b> (or select + Inspect) for the chart — "
            "then use <b>↑↓</b> to browse trades one by one."
        )
        trades_hint.setTextFormat(Qt.RichText)
        trades_hint.setObjectName("sectionHint")
        trades_hint.setWordWrap(True)
        trades_layout.addWidget(trades_hint)

        trade_filter_row = QHBoxLayout()
        trade_filter_row.addWidget(QLabel("Exit model:"))
        self.trade_exit_model_filter = QComboBox()
        self.trade_exit_model_filter.addItem("Worst case", "worst_case")
        self.trade_exit_model_filter.addItem("Candle bias", "candle_bias")
        self.trade_exit_model_filter.addItem("Best case", "best_case")
        self.trade_exit_model_filter.addItem("All models", "")
        self.trade_exit_model_filter.setToolTip(
            "Filter the trade list. Inspect uses the selected row’s exit model."
        )
        self.trade_exit_model_filter.currentIndexChanged.connect(self._refresh_trade_ledger_view)
        trade_filter_row.addWidget(self.trade_exit_model_filter)

        trade_filter_row.addWidget(QLabel("Show:"))
        self.trade_outcome_filter = QComboBox()
        self.trade_outcome_filter.addItem("All outcomes", "all")
        self.trade_outcome_filter.addItem("Wins only", "WIN")
        self.trade_outcome_filter.addItem("Losses only", "LOSS")
        self.trade_outcome_filter.setToolTip("Keep only winning or losing trades for inspection.")
        self.trade_outcome_filter.currentIndexChanged.connect(self._refresh_trade_ledger_view)
        trade_filter_row.addWidget(self.trade_outcome_filter)

        trade_filter_row.addWidget(QLabel("Sort:"))
        self.trade_sort_filter = QComboBox()
        self.trade_sort_filter.addItem("Newest first (near end date)", "newest")
        self.trade_sort_filter.addItem("Oldest first (near start date)", "oldest")
        self.trade_sort_filter.addItem("Losses first", "losses_first")
        self.trade_sort_filter.addItem("Wins first", "wins_first")
        self.trade_sort_filter.addItem("Biggest loss first", "biggest_loss")
        self.trade_sort_filter.addItem("Biggest win first", "biggest_win")
        self.trade_sort_filter.setToolTip(
            "Order the list before the row cap. Newest = closer to the backtest end date; "
            "Oldest = closer to the start date."
        )
        self.trade_sort_filter.currentIndexChanged.connect(self._refresh_trade_ledger_view)
        trade_filter_row.addWidget(self.trade_sort_filter)

        inspect_btn = QPushButton("Inspect selected trade")
        inspect_btn.setObjectName("secondaryButton")
        inspect_btn.setToolTip("Open candlestick chart for the highlighted trade.")
        inspect_btn.clicked.connect(self._inspect_selected_trade)
        trade_filter_row.addWidget(inspect_btn)
        trade_filter_row.addStretch()
        trades_layout.addLayout(trade_filter_row)

        self.trade_ledger_note = QLabel("Run a backtest to populate the trade list.")
        self.trade_ledger_note.setObjectName("sectionHint")
        trades_layout.addWidget(self.trade_ledger_note)
        self.trade_ledger_table = self._make_metrics_table()
        self.trade_ledger_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.trade_ledger_table.setSelectionMode(QTableWidget.SingleSelection)
        self.trade_ledger_table.cellDoubleClicked.connect(
            lambda _r, _c: self._inspect_selected_trade()
        )
        trades_layout.addWidget(self.trade_ledger_table, 1)
        self.results_tabs.addTab(trades_tab, "Trades")
        self._trade_ledger_display_df = None
        self._trade_ledger_full_df = None
        self.last_backtest_config = None

        # Equity + Price side-by-side for easy visual comparison
        equity_price_tab = QWidget()
        equity_price_layout = QVBoxLayout(equity_price_tab)
        equity_price_hint = QLabel(
            "Equity (left) vs price line (right). Price is close only — no trade markers. "
            "<b>Click a chart to zoom.</b>"
        )
        equity_price_hint.setTextFormat(Qt.RichText)
        equity_price_hint.setObjectName("sectionHint")
        equity_price_hint.setWordWrap(True)
        equity_price_layout.addWidget(equity_price_hint)

        side_by_side = QHBoxLayout()
        side_by_side.setSpacing(12)

        equity_panel = QWidget()
        equity_col = QVBoxLayout(equity_panel)
        equity_col.setContentsMargins(0, 0, 0, 0)
        equity_col_title = QLabel("<b>Equity</b>")
        equity_col_title.setTextFormat(Qt.RichText)
        equity_col.addWidget(equity_col_title)
        self.equity_chart_scroll = QScrollArea()
        self.equity_chart_scroll.setWidgetResizable(True)
        self.equity_chart_inner = QWidget()
        self.equity_chart_layout = QVBoxLayout(self.equity_chart_inner)
        self.equity_chart_layout.addWidget(
            self._empty_state_label("Run a backtest to see the equity curve here.")
        )
        self.equity_chart_layout.addStretch()
        self.equity_chart_scroll.setWidget(self.equity_chart_inner)
        equity_col.addWidget(self.equity_chart_scroll, 1)

        price_panel = QWidget()
        price_col = QVBoxLayout(price_panel)
        price_col.setContentsMargins(0, 0, 0, 0)
        price_col_title = QLabel("<b>Price</b>")
        price_col_title.setTextFormat(Qt.RichText)
        price_col.addWidget(price_col_title)
        self.price_chart_scroll = QScrollArea()
        self.price_chart_scroll.setWidgetResizable(True)
        self.price_chart_inner = QWidget()
        self.price_chart_layout = QVBoxLayout(self.price_chart_inner)
        self.price_chart_layout.addWidget(
            self._empty_state_label("Run a backtest to see the price line here.")
        )
        self.price_chart_layout.addStretch()
        self.price_chart_scroll.setWidget(self.price_chart_inner)
        price_col.addWidget(self.price_chart_scroll, 1)

        side_by_side.addWidget(equity_panel, 1)
        side_by_side.addWidget(price_panel, 1)
        equity_price_layout.addLayout(side_by_side, 1)
        self.results_tabs.addTab(equity_price_tab, "Equity & Price")

        charts_tab = QWidget()
        charts_outer_layout = QVBoxLayout(charts_tab)
        charts_toolbar = QHBoxLayout()
        charts_toolbar.addWidget(self._make_info_icon(
            "All backtest PNGs for the last run.\n"
            "Use Arrange charts… to show/hide charts and set order "
            "(equity first by default).\n"
            "Click a chart to zoom.",
            label="How Charts works",
        ))
        charts_toolbar.addStretch(1)
        arrange_charts_btn = QPushButton("Arrange charts…")
        arrange_charts_btn.setObjectName("secondaryButton")
        arrange_charts_btn.setToolTip(
            "Choose which charts appear here and in what order. Saved for next launches."
        )
        arrange_charts_btn.clicked.connect(self._on_arrange_charts_clicked)
        charts_toolbar.addWidget(arrange_charts_btn)
        self.charts_visible_count_label = QLabel("")
        self.charts_visible_count_label.setObjectName("sectionHint")
        charts_toolbar.addWidget(self.charts_visible_count_label)
        charts_outer_layout.addLayout(charts_toolbar)
        self.charts_scroll = QScrollArea()
        self.charts_scroll.setWidgetResizable(True)
        self.charts_inner = QWidget()
        self.charts_layout = QVBoxLayout(self.charts_inner)
        self.charts_layout.addWidget(self._empty_state_label("Run a backtest to see charts here."))
        self.charts_layout.addStretch()
        self.charts_scroll.setWidget(self.charts_inner)
        charts_outer_layout.addWidget(self.charts_scroll)
        self.results_tabs.addTab(charts_tab, "Charts")

        history_tab = QWidget()
        history_layout = QVBoxLayout(history_tab)

        history_hint = self._make_info_icon(
            "Every backtest is saved here automatically.\n"
            "Identical parameters + data are not duplicated.\n"
            "Use Search / Pattern / Columns to narrow the list.\n"
            "Columns… lists every setting, every metric (worst / bias / best) and every\n"
            "strategy parameter; tick, untick and reorder them (or drag a header).\n"
            "Notes and Name are editable: double-click the cell, type, press Enter.\n"
            "Double-click any other cell to open that run’s output folder.\n"
            "Re-run selected: loads that run’s exact settings onto the tabs and runs it again.\n"
            "If every result matches, the run gets its files (output + plots) back.\n"
            "Free disk space…: deletes run folders but keeps History (metrics + settings);\n"
            "Re-run rebuilds any of them later.",
            label="How History works",
        )
        history_layout.addWidget(history_hint)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        filter_row.addWidget(QLabel("Search"))
        self.history_search_edit = QLineEdit()
        self.history_search_edit.setPlaceholderText(
            "Filter by id, pattern, symbol, session, folder…"
        )
        self.history_search_edit.setClearButtonEnabled(True)
        self.history_search_edit.setMinimumWidth(220)
        self.history_search_edit.textChanged.connect(self._apply_history_table_filter)
        filter_row.addWidget(self.history_search_edit, 1)

        filter_row.addWidget(QLabel("Pattern"))
        self.history_pattern_filter = QComboBox()
        self.history_pattern_filter.setMinimumWidth(160)
        self.history_pattern_filter.addItem("All patterns", "")
        for name in PATTERN_REGISTRY.keys():
            self.history_pattern_filter.addItem(name, name)
        self.history_pattern_filter.currentIndexChanged.connect(
            self._apply_history_table_filter
        )
        filter_row.addWidget(self.history_pattern_filter)

        columns_btn = QPushButton("Columns…")
        columns_btn.setObjectName("secondaryButton")
        columns_btn.setToolTip(
            "Choose and reorder History columns: settings, every metric per exit model, "
            "every strategy parameter."
        )
        columns_btn.clicked.connect(self._on_history_columns_clicked)
        filter_row.addWidget(columns_btn)

        self.history_count_label = QLabel("")
        self.history_count_label.setObjectName("sectionHint")
        filter_row.addWidget(self.history_count_label)
        history_layout.addLayout(filter_row)

        self.history_table = QTableWidget()
        self.history_table.setAlternatingRowColors(True)
        self.history_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.history_table.setSortingEnabled(True)
        self.history_table.horizontalHeader().setSectionsMovable(True)
        self.history_table.horizontalHeader().sectionMoved.connect(self._on_history_section_moved)
        self.history_table.itemDoubleClicked.connect(self._open_history_run_folder)
        self.history_table.itemChanged.connect(self._on_history_item_changed)
        _configure_table_widget_mac(self.history_table)
        history_layout.addWidget(self.history_table, 1)

        history_button_row = QHBoxLayout()
        refresh_history_btn = QPushButton("Refresh")
        refresh_history_btn.setObjectName("secondaryButton")
        refresh_history_btn.clicked.connect(self._refresh_run_history_table)
        export_history_btn = QPushButton("Export to Excel")
        export_history_btn.setObjectName("secondaryButton")
        export_history_btn.clicked.connect(self._export_run_history_to_excel)
        rerun_history_btn = QPushButton("Re-run selected")
        rerun_history_btn.setToolTip(
            "Load the selected run’s exact settings and run it again — rebuilds its output and "
            "plots folders (History keeps the same Strategy ID when the results match)."
        )
        rerun_history_btn.clicked.connect(self._rerun_history_run)
        free_space_btn = QPushButton("Free disk space…")
        free_space_btn.setObjectName("secondaryButton")
        free_space_btn.setToolTip(
            "Delete run folders (output + plots). History rows, metrics and settings stay — "
            "Re-run selected brings any run back."
        )
        free_space_btn.clicked.connect(self._free_history_disk_space)
        history_button_row.addWidget(refresh_history_btn)
        history_button_row.addWidget(export_history_btn)
        history_button_row.addWidget(rerun_history_btn)
        history_button_row.addWidget(free_space_btn)
        history_button_row.addStretch()
        history_layout.addLayout(history_button_row)

        self._history_rows_all: List[dict] = []
        self.results_tabs.addTab(history_tab, "History")

        compare_tab = QWidget()
        compare_layout = QVBoxLayout(compare_tab)
        compare_hint = QLabel(
            "Pick two saved runs from history and press Compare. <b>Metrics…</b> chooses which "
            "values are compared and in what order; <b>Exit model</b> picks worst / bias / best (or all). "
            "B − A shows how much Run B differs from Run A. <b>Parameters</b> lists every setting "
            "of both runs; differences are highlighted."
        )
        compare_hint.setObjectName("sectionHint")
        compare_hint.setWordWrap(True)
        compare_layout.addWidget(compare_hint)
        pick_row = QHBoxLayout()
        pick_row.addWidget(QLabel("Run A:"))
        self.compare_combo_a = QComboBox()
        self.compare_combo_a.setMinimumWidth(200)
        pick_row.addWidget(self.compare_combo_a, 1)
        pick_row.addWidget(QLabel("Run B:"))
        self.compare_combo_b = QComboBox()
        self.compare_combo_b.setMinimumWidth(200)
        pick_row.addWidget(self.compare_combo_b, 1)
        compare_btn = QPushButton("Compare")
        compare_btn.setObjectName("secondaryButton")
        compare_btn.clicked.connect(lambda: self._run_history_compare())
        pick_row.addWidget(compare_btn)
        compare_layout.addLayout(pick_row)

        opts_row = QHBoxLayout()
        opts_row.addWidget(QLabel("Exit model:"))
        self.compare_model_combo = QComboBox()
        for label, model in (("Worst case", "worst_case"), ("Candle bias", "candle_bias"),
                             ("Best case", "best_case"), ("All three", "all")):
            self.compare_model_combo.addItem(label, model)
        saved_model = str(self._settings.value("compare/exit_model", "worst_case") or "worst_case")
        idx = self.compare_model_combo.findData(saved_model)
        self.compare_model_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.compare_model_combo.currentIndexChanged.connect(self._on_compare_options_changed)
        opts_row.addWidget(self.compare_model_combo)
        compare_metrics_btn = QPushButton("Metrics…")
        compare_metrics_btn.setObjectName("secondaryButton")
        compare_metrics_btn.setToolTip("Choose and reorder the values compared (saved).")
        compare_metrics_btn.clicked.connect(self._on_compare_metrics_clicked)
        opts_row.addWidget(compare_metrics_btn)
        self.compare_only_diff_check = QCheckBox("Parameters: only differences")
        self.compare_only_diff_check.toggled.connect(self._on_compare_options_changed)
        opts_row.addWidget(self.compare_only_diff_check)
        opts_row.addStretch(1)
        compare_layout.addLayout(opts_row)

        compare_split = QSplitter(Qt.Vertical)
        compare_split.setChildrenCollapsible(False)
        for title, attr in (("Overall", "compare_results_table"),
                            ("By session", "compare_session_table"),
                            ("Parameters", "compare_params_table")):
            box = QGroupBox(title)
            box_lay = QVBoxLayout(box)
            box_lay.setContentsMargins(6, 6, 6, 6)
            table = self._make_metrics_table()
            setattr(self, attr, table)
            box_lay.addWidget(table)
            setattr(self, attr.replace("_table", "_box"), box)
            compare_split.addWidget(box)
        compare_split.setSizes([320, 200, 300])
        compare_layout.addWidget(compare_split, 1)
        self._compare_last_ids = None
        self.results_tabs.addTab(compare_tab, "Compare")

        button_row = QHBoxLayout()
        button_row.setSpacing(8)
        open_output_btn = QPushButton("Open Output Folder")
        open_output_btn.setObjectName("secondaryButton")
        open_output_btn.setToolTip("Opens the last run's output folder (CSVs, trade ledger).")
        open_output_btn.clicked.connect(self._open_output_folder)
        open_ledger_btn = QPushButton("Open trade_ledger.csv")
        open_ledger_btn.setObjectName("secondaryButton")
        open_ledger_btn.clicked.connect(self._open_trade_ledger_csv)
        export_run_btn = QPushButton("Export Last Run Metrics")
        export_run_btn.setObjectName("secondaryButton")
        export_run_btn.setToolTip("Excel workbook with summary tables from the last backtest.")
        export_run_btn.clicked.connect(self._export_last_run_metrics_excel)
        open_charts_btn = QPushButton("Open Charts Folder")
        open_charts_btn.setObjectName("secondaryButton")
        open_charts_btn.clicked.connect(self._open_plots_folder)
        button_row.addWidget(open_output_btn)
        button_row.addWidget(open_ledger_btn)
        button_row.addWidget(export_run_btn)
        button_row.addWidget(open_charts_btn)
        button_row.addStretch()
        toolbar = QFrame()
        toolbar.setObjectName("resultsToolbar")
        toolbar.setLayout(button_row)
        layout.addWidget(toolbar)

        # Scroll wrapper keeps the panel resizable below its natural width
        # (wide tables/toolbars otherwise lock the dock divider in place).
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(wrap)
        return scroll

    @staticmethod
    def _empty_state_label(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setObjectName("emptyState")
        lab.setWordWrap(True)
        lab.setAlignment(Qt.AlignCenter)
        return lab

    def _make_metrics_table(self) -> QTableWidget:
        table = QTableWidget()
        table.setAlternatingRowColors(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        table.horizontalHeader().setStretchLastSection(False)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        _configure_table_widget_mac(table)
        return table

    def _wrap_table(self, table: QTableWidget) -> QWidget:
        _configure_table_widget_mac(table)
        w = QWidget()
        l = QVBoxLayout(w)
        l.setContentsMargins(8, 8, 8, 8)
        l.addWidget(table)
        return w

    # ------------------------------------------------------------------
    # CONFIG BUILDING FROM FORM VALUES -- same shape as dashboard.py
    # ------------------------------------------------------------------
    def _parse_value(self, raw: str, fallback: Any) -> Any:
        if isinstance(fallback, bool):
            return raw
        if isinstance(fallback, int):
            return int(float(raw))
        if isinstance(fallback, float):
            return float(raw)
        return raw

    def _widget_value(self, widget) -> Any:
        if isinstance(widget, QLineEdit):
            return widget.text()
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QComboBox):
            data = widget.currentData()
            if data is not None:
                return str(data)
            return widget.currentText()
        return None

    def _read_ui_field(self, name: str, default_val: Any, ftype: str) -> Any:
        """Read a Parameters-panel widget when present; otherwise use logic default."""
        widget = self.field_widgets.get(name)
        if widget is None:
            return default_val
        raw = self._widget_value(widget)
        if ftype == FIELD_TYPE_CHECK:
            return bool(raw)
        if ftype == FIELD_TYPE_DROPDOWN:
            enum_cls = type(default_val)
            try:
                return enum_cls(raw)
            except (ValueError, TypeError):
                return default_val
        raw_str = (raw if raw is not None else "")
        if isinstance(raw_str, str) and not raw_str.strip():
            return default_val
        try:
            return self._parse_value(raw_str, default_val)
        except (ValueError, TypeError):
            return default_val

    # ------------------------------------------------------------------
    # TYPED VALUE CHECKS: a wrong value (comma, letter, empty…) turns the field
    # red with a hover warning while typing; Run and Live refuse to start with it.
    # ------------------------------------------------------------------
    _FREE_TEXT_FIELDS = ("data_root", "symbol")
    _POSITIVE_FIELDS = (
        "max_forward_candles", "starting_capital", "indicators_rsi_period",
        "indicators_st_atr_period", "indicators_st_multiplier", "indicators_rolling_vwap_period",
        "indicators_macd_fast", "indicators_macd_slow", "indicators_macd_signal", "indicators_macd_cross_bars",
    )

    def _field_value_check(self, name: str, sources: List[Any]):
        if name in ("start_date", "end_date"):
            return field_checks.date_problem
        if name in self._FREE_TEXT_FIELDS:
            return None
        default = default_value_for_field(name, sources)
        integer = isinstance(default, int) and not isinstance(default, bool)
        allow_negative = "offset" in name
        positive = name in self._POSITIVE_FIELDS
        return lambda text: field_checks.number_problem(
            text, integer=integer, allow_negative=allow_negative, positive=positive,
        )

    def _attach_field_check(self, widget: QLineEdit, check, *, name: str = "", label: str = "",
                            folder: str = "", mode: str = "") -> None:
        if check is None or widget.property("valueCheckWired"):
            return
        widget._value_check = check
        widget.setProperty("valueCheckWired", True)
        widget.setProperty("baseToolTip", widget.toolTip())
        widget.setProperty("checkName", name)
        widget.setProperty("checkLabel", label)
        widget.setProperty("checkFolder", folder)
        widget.setProperty("checkMode", mode)
        widget.textChanged.connect(lambda _t, w=widget: self._show_field_check(w, live=True))
        self._show_field_check(widget)

    def _wire_field_checks(self) -> None:
        sources = [
            logic.HammerRatioConfig(), doji_logic.DojiRatioConfig(), logic.StrategyConfig(),
            doji_logic.DojiStrategyConfig(), hammer_context_logic.HammerContextConfig(),
            backtest.BacktestConfig(),
        ]
        for name, widget in self.field_widgets.items():
            if isinstance(widget, QLineEdit) and _qt_widget_valid(widget):
                self._attach_field_check(widget, self._field_value_check(name, sources), name=name)
        for attr, label in (("ist_time_start_edit", "IST start"), ("ist_time_end_edit", "IST end")):
            widget = getattr(self, attr, None)
            if isinstance(widget, QLineEdit):
                self._attach_field_check(widget, field_checks.hhmm_problem, label=label, mode="ist")

    def _value_checked_widgets(self) -> List[QLineEdit]:
        out = [w for w in self.field_widgets.values() if isinstance(w, QLineEdit)]
        for store in (getattr(self, "timeframe_widgets", {}), getattr(self, "custom_timeframe_widgets", {})):
            for tw in store.values():
                out += [tw[k] for k in ("rr", "sl", "min_sl") if isinstance(tw.get(k), QLineEdit)]
        out += [getattr(self, a) for a in ("ist_time_start_edit", "ist_time_end_edit")
                if isinstance(getattr(self, a, None), QLineEdit)]
        return [w for w in out if _qt_widget_valid(w) and getattr(w, "_value_check", None)]

    def _show_field_check(self, widget: QLineEdit, live: bool = False) -> str:
        check = getattr(widget, "_value_check", None)
        problem = check(widget.text()) if check is not None else ""
        was_bad = bool(widget.property("invalidInput"))
        if bool(problem) != was_bad:
            widget.setProperty("invalidInput", bool(problem))
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        base = str(widget.property("baseToolTip") or "")
        if problem:
            widget.setToolTip(f"\u26a0 {problem}" + (f"\n\n{base}" if base else ""))
            if live and widget.hasFocus():
                QToolTip.showText(widget.mapToGlobal(QPoint(0, widget.height())), f"\u26a0 {problem}", widget)
        elif was_bad:
            widget.setToolTip(base)
            if live:
                QToolTip.hideText()
        return problem

    def _parameter_tab_index_of(self, widget: QWidget) -> int:
        tabs = getattr(self, "parameter_tabs", None)
        if tabs is None:
            return -1
        for i in range(tabs.count()):
            page = tabs.widget(i)
            if page is widget or page.isAncestorOf(widget):
                return i
        return -1

    def _field_is_relevant(self, widget: QLineEdit, *, all_timeframes: bool = False) -> bool:
        if not widget.isEnabled():
            return False
        folder = str(widget.property("checkFolder") or "")
        if folder:
            return all_timeframes or folder in self._selected_timeframe_folders()
        if str(widget.property("checkMode") or "") == "ist":
            return self._time_filter_mode() == "ist"
        tabs = getattr(self, "parameter_tabs", None)
        pages = {id(tabs.widget(i)): i for i in range(tabs.count())} if tabs is not None else {}
        w = widget
        while w is not None:
            if id(w) in pages:
                return tabs.isTabVisible(pages[id(w)])
            if w.isHidden() and w.parentWidget() is not None:
                return False
            w = w.parentWidget()
        return True

    def _field_location(self, widget: QLineEdit) -> str:
        name = str(widget.property("checkName") or "")
        label = str(widget.property("checkLabel") or "")
        if not label and name in self.field_labels:
            label = self.field_labels[name].text()
        label = label or name
        idx = self._parameter_tab_index_of(widget)
        tab = self.parameter_tabs.tabText(idx) if idx >= 0 else ""
        box = widget.parentWidget()
        while box is not None and not isinstance(box, QGroupBox):
            box = box.parentWidget()
        parts = [p for p in (tab, box.title() if isinstance(box, QGroupBox) else "", label) if p]
        return " › ".join(parts)

    def _invalid_parameter_fields(self, *, for_live: bool = False) -> List[dict]:
        """Every relevant field whose text the run would not read as typed."""
        self._wire_field_checks()
        bad = []
        for widget in self._value_checked_widgets():
            problem = self._show_field_check(widget)
            if not problem or not self._field_is_relevant(widget, all_timeframes=for_live):
                continue
            where = self._field_location(widget)
            if for_live and where.startswith("Run Settings"):
                continue
            bad.append({"widget": widget, "where": where, "text": widget.text(), "problem": problem})
        start_w, end_w = self.field_widgets.get("start_date"), self.field_widgets.get("end_date")
        if not for_live and isinstance(start_w, QLineEdit) and isinstance(end_w, QLineEdit):
            order = field_checks.date_order_problem(start_w.text(), end_w.text())
            if order:
                bad.append({"widget": end_w, "where": self._field_location(end_w),
                            "text": end_w.text(), "problem": order})
        return bad

    @staticmethod
    def _invalid_fields_text(bad: List[dict]) -> str:
        lines = [f"• {b['where']}: \"{b['text']}\" — {b['problem']}" for b in bad[:15]]
        if len(bad) > 15:
            lines.append(f"• … and {len(bad) - 15} more")
        return (
            "These fields have a typing mistake, so nothing was started:\n\n"
            + "\n".join(lines)
            + "\n\nFix the red fields (hover a field to see what is wrong), then try again."
        )

    def _reveal_field(self, widget: QWidget) -> None:
        idx = self._parameter_tab_index_of(widget)
        if idx >= 0:
            self.parameter_tabs.setCurrentIndex(idx)
            if hasattr(self, "params_dock") and _qt_widget_valid(self.params_dock):
                self._bring_dock_to_front(self.params_dock)
            page = self.parameter_tabs.widget(idx)
            if isinstance(page, QScrollArea):
                page.ensureWidgetVisible(widget)
        widget.setFocus()
        if isinstance(widget, QLineEdit):
            widget.selectAll()

    def _refuse_invalid_parameters(self, title: str) -> bool:
        bad = self._invalid_parameter_fields()
        if not bad:
            return False
        self._reveal_field(bad[0]["widget"])
        QMessageBox.critical(self, title, self._invalid_fields_text(bad))
        return True

    def _collect_live_strategy_from_parameters(self, *, honor_live_pattern_combo: bool = True):
        """
        Build the same strategy + indicator objects as backtest Run, from the current
        Parameters panel (pattern, shape, entry/exit, risk, timeframe RR/SL, indicators).
        """
        if honor_live_pattern_combo and hasattr(self, "live_pattern_combo") and hasattr(self, "pattern_combo"):
            live_pat = self.live_pattern_combo.currentText()
            if live_pat and self.pattern_combo.findText(live_pat) >= 0:
                if self.pattern_combo.currentText() != live_pat:
                    self.pattern_combo.blockSignals(True)
                    self.pattern_combo.setCurrentText(live_pat)
                    self.pattern_combo.blockSignals(False)
                    self._apply_pattern_field_visibility()
        self._sync_live_pattern_from_dashboard()
        self._apply_pattern_field_visibility()
        bad = self._invalid_parameter_fields(for_live=True)
        if bad:
            raise ValueError(self._invalid_fields_text(bad))

        pattern = self.pattern_combo.currentText()
        pattern_type = PATTERN_REGISTRY.get(pattern, {}).get("pattern_type", "hammer")
        strategy_config = self._build_strategy_config()
        if hammer_context_logic.is_35_pattern_type(pattern_type):
            from strategy import hammer_with_candles_35_logic as _hwc35
            strategy_config = _hwc35.prepare_config(strategy_config)
        elif hammer_context_logic.is_context_pattern_type(pattern_type):
            from strategy import hammer_with_candles_logic as _hwc
            strategy_config = _hwc.prepare_config(strategy_config)
        indicator_stack = self._build_indicator_stack()
        return pattern, pattern_type, strategy_config, indicator_stack

    def _list_preset_choices(self) -> list:
        self._ensure_example_presets()
        os.makedirs(PRESETS_DIR, exist_ok=True)
        choices = []
        try:
            names = sorted(f for f in os.listdir(PRESETS_DIR) if f.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            choices.append((self._preset_display_name(name), name))
        return choices

    def _preset_display_name(self, filename: str) -> str:
        if not filename:
            return "Parameters"
        path = self._preset_path(filename)
        try:
            with open(path, encoding="utf-8") as f:
                meta = json.load(f)
            if isinstance(meta, dict) and meta.get("display_name"):
                return str(meta["display_name"])
        except (OSError, json.JSONDecodeError, TypeError):
            pass
        return filename[:-5].replace("_", " ") if filename.endswith(".json") else filename

    def _slot_strategy_label(self, slot: live_accounts.LiveSlot) -> str:
        """Human label for the Strategy column: assigned preset + running pattern if live."""
        worker = (getattr(self, "_live_workers", {}) or {}).get(slot.id) or {}
        running_label = str(worker.get("strategy_label") or "").strip()
        if running_label:
            return running_label
        base = self._preset_display_name(slot.preset_file)
        if not (slot.preset_file or "").strip():
            return "Parameters (panel)"
        return base

    def _remember_slot_strategy_label(
        self,
        slot: live_accounts.LiveSlot,
        pattern_label: str,
    ) -> str:
        """Build and return the label stored on _live_workers when a slot starts."""
        preset = (slot.preset_file or "").strip()
        if preset:
            label = f"{self._preset_display_name(preset)} · {pattern_label}"
        else:
            label = f"Parameters · {pattern_label}"
        return label

    def _collect_live_strategy_for_slot(self, slot: live_accounts.LiveSlot):
        """Use the slot’s preset.json when set; otherwise the Parameters panel."""
        preset = (slot.preset_file or "").strip()
        if not preset:
            return self._collect_live_strategy_from_parameters()
        path = self._preset_path(preset)
        if not os.path.isfile(path):
            raise FileNotFoundError(
                f"Preset '{preset}' for slot '{slot.name}' was not found in presets/. "
                "Save the strategy as a preset, then Edit slot and pick it."
            )
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Preset '{preset}' is not a valid JSON object.")
        snapshot = self._collect_preset_snapshot()
        try:
            self._apply_preset_snapshot(data)
            result = self._collect_live_strategy_from_parameters(honor_live_pattern_combo=False)
        finally:
            self._apply_preset_snapshot(snapshot)
            self._sync_live_pattern_from_dashboard()
        self._live_log(
            f"Slot '{slot.name}' strategy from {preset} @ {slot.timeframe}."
        )
        return result

    def _build_doji_ratio_config(self) -> doji_logic.DojiRatioConfig:
        defaults = doji_logic.DojiRatioConfig()
        kwargs = {}
        for name, _, ftype, _ in DOJI_SHAPE_FIELDS:
            field_name = name.replace("doji_", "", 1) if name.startswith("doji_") else name
            default_val = getattr(defaults, field_name)
            kwargs[field_name] = self._read_ui_field(name, default_val, ftype)
        return doji_logic.DojiRatioConfig(**kwargs)

    def _build_hammer_ratio_config(self) -> logic.HammerRatioConfig:
        defaults = logic.HammerRatioConfig()
        kwargs = {}
        for name, _, ftype, _ in HAMMER_SHAPE_FIELDS:
            default_val = getattr(defaults, name)
            kwargs[name] = self._read_ui_field(name, default_val, ftype)
        return logic.HammerRatioConfig(**kwargs)

    def _effective_hammer_wick_side_value(self) -> str:
        """Wick side used for hammer detection (matches backtest / live)."""
        defaults = logic.StrategyConfig()
        cg = self._read_ui_field("classic_green", defaults.classic_green, FIELD_TYPE_DROPDOWN)
        cr = self._read_ui_field("classic_red", defaults.classic_red, FIELD_TYPE_DROPDOWN)
        ig = self._read_ui_field("inverted_green", defaults.inverted_green, FIELD_TYPE_DROPDOWN)
        ir = self._read_ui_field("inverted_red", defaults.inverted_red, FIELD_TYPE_DROPDOWN)
        classic = logic.coerce_trade_action(cg) != logic.TradeAction.NO or logic.coerce_trade_action(cr) != logic.TradeAction.NO
        inverted = logic.coerce_trade_action(ig) != logic.TradeAction.NO or logic.coerce_trade_action(ir) != logic.TradeAction.NO
        ui_wick = self._read_ui_field(
            "hammer_wick_side", defaults.hammer_wick_side, FIELD_TYPE_DROPDOWN,
        )
        resolved = logic.resolve_hammer_wick_side(classic, inverted, ui_wick)
        return resolved.value

    def _build_hammer_strategy_config(self) -> logic.StrategyConfig:
        hammer_ratios = self._build_hammer_ratio_config()
        kwargs = {"hammer_ratios": hammer_ratios}
        defaults = logic.StrategyConfig()

        for name, _, ftype, _ in STRATEGY_FIELDS:
            default_val = getattr(defaults, name)
            kwargs[name] = self._read_ui_field(name, default_val, ftype)

        kwargs["timeframe_settings"] = self._collect_timeframe_settings_from_ui()
        cfg = logic.StrategyConfig(**kwargs)
        return cfg

    def _build_indicator_stack(self) -> IndicatorStackConfig:
        def _chk(name, default=False):
            w = self.field_widgets.get(name)
            return w.isChecked() if isinstance(w, QCheckBox) else default

        def _txt(name, default):
            w = self.field_widgets.get(name)
            if not isinstance(w, QLineEdit):
                return default
            try:
                return self._parse_value(w.text(), default)
            except (ValueError, TypeError):
                return default

        from indicators.rolling_vwap import coerce_rolling_period
        from indicators.rsi import coerce_rsi_level, coerce_rsi_period

        def _choice(name, choices, default):
            w = self.field_widgets.get(name)
            text = w.currentText() if isinstance(w, QComboBox) else default
            return macd_ind.coerce_choice(text, choices, default)

        combine_raw = "ALL"
        w = self.field_widgets.get("indicators_combine_mode")
        if isinstance(w, QComboBox):
            combine_raw = w.currentText()

        return IndicatorStackConfig(
            combine_mode=IndicatorCombineMode(combine_raw),
            supertrend=SuperTrendConfig(
                enabled="supertrend" in self.added_indicator_ids,
                atr_period=int(_txt("indicators_st_atr_period", 10)),
                multiplier=float(_txt("indicators_st_multiplier", 3.0)),
                apply_trade_filter=_chk("indicators_st_apply_filter", True),
            ),
            vwap=VWAPConfig(
                enabled="vwap" in self.added_indicator_ids,
                apply_trade_filter=_chk("indicators_vwap_apply_filter", True),
            ),
            rolling_vwap=RollingVWAPConfig(
                enabled="rolling_vwap" in self.added_indicator_ids,
                period=coerce_rolling_period(_txt("indicators_rolling_vwap_period", 20)),
                apply_trade_filter=_chk("indicators_rolling_vwap_apply_filter", True),
            ),
            rsi=RSIConfig(
                enabled="rsi" in self.added_indicator_ids,
                period=coerce_rsi_period(_txt("indicators_rsi_period", 14)),
                buy_above=coerce_rsi_level(_txt("indicators_rsi_buy_above", 50.0), 50.0),
                sell_below=coerce_rsi_level(_txt("indicators_rsi_sell_below", 60.0), 60.0),
                apply_trade_filter=_chk("indicators_rsi_apply_filter", True),
            ),
            macd=MACDConfig(
                enabled="macd" in self.added_indicator_ids,
                fast_period=macd_ind.coerce_macd_period(_txt("indicators_macd_fast", 12), macd_ind.DEFAULT_FAST),
                slow_period=macd_ind.coerce_macd_period(_txt("indicators_macd_slow", 26), macd_ind.DEFAULT_SLOW),
                signal_period=macd_ind.coerce_macd_period(
                    _txt("indicators_macd_signal", 9), macd_ind.DEFAULT_SIGNAL),
                rule=_choice("indicators_macd_rule", macd_ind.RULE_CHOICES, macd_ind.RULE_SIGNAL),
                cross_within_bars=macd_ind.coerce_cross_bars(_txt("indicators_macd_cross_bars", 3)),
                source=_choice("indicators_macd_source", macd_ind.SOURCE_CHOICES, macd_ind.SOURCE_TRADINGVIEW),
                apply_trade_filter=_chk("indicators_macd_apply_filter", True),
            ),
        )

    def _build_doji_strategy_config(self) -> doji_logic.DojiStrategyConfig:
        doji_ratios = self._build_doji_ratio_config()
        kwargs = {"doji_ratios": doji_ratios}
        defaults = doji_logic.DojiStrategyConfig()

        doji_strategy_fields = [
            ("doji_style", "doji_style"),
            ("doji_direction_mode", "doji_direction_mode"),
            ("doji_fallback_direction", "fallback_direction"),
            ("doji_green_direction", "green_direction"),
            ("doji_red_direction", "red_direction"),
            ("doji_allow_green_trades", "allow_green_trades"),
            ("doji_allow_red_trades", "allow_red_trades"),
        ]
        for ui_name, cfg_name in doji_strategy_fields:
            default_val = getattr(defaults, cfg_name)
            ftype = FIELD_TYPE_CHECK if isinstance(default_val, bool) else FIELD_TYPE_DROPDOWN
            kwargs[cfg_name] = self._read_ui_field(ui_name, default_val, ftype)

        for name, _, ftype, _ in DOJI_ENTRY_EXIT_FIELDS + RISK_CONTROL_FIELDS:
            default_val = getattr(defaults, name)
            kwargs[name] = self._read_ui_field(name, default_val, ftype)

        kwargs["timeframe_settings"] = self._collect_timeframe_settings_from_ui()

        return doji_logic.DojiStrategyConfig(**kwargs)

    def _build_strategy_config(self):
        pattern = self.pattern_combo.currentText()
        if pattern == "Doji":
            return self._build_doji_strategy_config()
        if hammer_context_logic.is_context_pattern_label(pattern):
            return self._build_hammer_context_strategy_config()
        return self._build_hammer_strategy_config()

    def _build_context_side_ratio_config(self, side: str) -> logic.HammerRatioConfig:
        prefix = "buy_" if side == "buy" else "sell_"
        defaults = logic.HammerRatioConfig()
        kwargs = {}
        for name in HAMMER_RATIO_FIELD_NAMES:
            default_val = getattr(defaults, name)
            ftype = FIELD_TYPE_CHECK if isinstance(default_val, bool) else FIELD_TYPE_TEXT
            kwargs[name] = self._read_ui_field(f"{prefix}{name}", default_val, ftype)
        return logic.HammerRatioConfig(**kwargs)

    def _build_hammer_context_strategy_config(self) -> hammer_context_logic.HammerContextConfig:
        defaults = hammer_context_logic.HammerContextConfig()
        kwargs = {
            "buy_hammer_ratios": self._build_context_side_ratio_config("buy"),
            "sell_hammer_ratios": self._build_context_side_ratio_config("sell"),
            "buy_require_wick": self._read_ui_field(
                "buy_require_wick", defaults.buy_require_wick, FIELD_TYPE_CHECK,
            ),
            "sell_require_wick": self._read_ui_field(
                "sell_require_wick", defaults.sell_require_wick, FIELD_TYPE_CHECK,
            ),
        }
        for name, _, ftype, _ in BUY_MIN_WICK_FIELDS + SELL_MIN_WICK_FIELDS:
            kwargs[name] = self._read_ui_field(name, getattr(defaults, name), ftype)

        for name, _, ftype, _ in CONTEXT_PATTERN_FIELDS + CONTEXT_CUSTOM_FIELDS:
            attr = CONTEXT_UI_ATTR_OVERRIDES.get(name, name)
            default_val = getattr(defaults, attr)
            kwargs[attr] = self._read_ui_field(name, default_val, ftype)

        pattern = self.pattern_combo.currentText() if hasattr(self, "pattern_combo") else ""
        if hammer_context_logic.is_35_pattern_label(pattern):
            # Read whatever the user typed (20, 40, 100, …). Do NOT write back into
            # the widget here — preview rebuilds on every keystroke and that was
            # forcing the field back to 35 while editing.
            raw_pull = self._read_ui_field(
                "entry_pullback_pct",
                hammer_context_logic.DEFAULT_PULLBACK_PCT_35,
                FIELD_TYPE_TEXT,
            )
            kwargs["entry_pullback_pct"] = hammer_context_logic.resolve_entry_pullback_pct(
                raw_pull, for_35_pattern=True,
            )
        else:
            kwargs["entry_pullback_pct"] = 0.0

        classic_fields = CLASSIC_ENTRY_EXIT_FIELDS + RISK_CONTROL_FIELDS
        for name, _, ftype, _ in classic_fields:
            default_val = getattr(defaults, name)
            kwargs[name] = self._read_ui_field(name, default_val, ftype)

        for name, _, ftype, _ in INVERTED_ENTRY_EXIT_FIELDS:
            default_val = getattr(defaults, name)
            kwargs[name] = self._read_ui_field(name, default_val, ftype)

        kwargs["timeframe_settings"] = self._collect_timeframe_settings_from_ui()
        return hammer_context_logic.HammerContextConfig(**kwargs)

    def _build_backtest_config(self, strategy_config) -> backtest.BacktestConfig:
        defaults = backtest.BacktestConfig()
        pattern = self.pattern_combo.currentText()
        pattern_type = PATTERN_REGISTRY.get(pattern, {}).get("pattern_type", "hammer")
        kwargs = {"strategy_config": strategy_config, "pattern_type": pattern_type}

        for name, _, ftype, _ in BACKTEST_FIELDS:
            widget = self.field_widgets[name]
            default_val = getattr(defaults, name)
            raw = self._widget_value(widget)

            if name in ("start_date", "end_date"):
                kwargs[name] = backtest.parse_date_range_bound(
                    raw, is_end=(name == "end_date"),
                )
                continue

            if ftype == FIELD_TYPE_CHECK:
                kwargs[name] = bool(raw)
            elif ftype == FIELD_TYPE_DROPDOWN:
                if name == "position_sizing_mode":
                    kwargs[name] = backtest.PositionSizingMode(raw)
                elif name == "market_data":
                    raw_m = str(raw or "spot").strip().lower()
                    if raw_m in ("auto", "legacy", "default", ""):
                        raw_m = "spot"
                    try:
                        kwargs[name] = backtest.MarketDataSource(raw_m)
                    except ValueError:
                        kwargs[name] = backtest.MarketDataSource.SPOT
                else:
                    kwargs[name] = raw
            else:
                kwargs[name] = self._parse_value(raw, default_val)

        selected_timeframes = self._selected_timeframe_folders()
        kwargs["timeframes_to_test"] = selected_timeframes
        try:
            from candle_resample import logic_label_for_folder

            kwargs["timeframe_folder_to_logic_label"] = {
                folder: logic_label_for_folder(folder) for folder in selected_timeframes
            }
        except Exception:
            pass
        tf_kwargs = self._collect_time_filter_kwargs()
        kwargs["sessions_enabled"] = tf_kwargs["sessions_enabled"]
        kwargs["session_clock"] = tf_kwargs["session_clock"]
        kwargs["broker_utc_offset_hours"] = tf_kwargs["broker_utc_offset_hours"]
        kwargs["ist_time_filter_enabled"] = tf_kwargs["ist_time_filter_enabled"]
        kwargs["ist_time_start"] = tf_kwargs["ist_time_start"]
        kwargs["ist_time_end"] = tf_kwargs["ist_time_end"]
        kwargs["output_root"] = DEFAULT_OUTPUT_DIR
        kwargs["run_name"] = f"dashboard_run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        kwargs["indicator_stack"] = self._build_indicator_stack()

        # Absolute data_root; market_data picks spot / futures / both.
        raw_root = str(kwargs.get("data_root") or DEFAULT_DATA_DIR)
        resolved_root = backtest.resolve_data_root(raw_root, anchor_dir=APP_DIR)
        raw_sym = str(kwargs.get("symbol") or "XAUUSD").strip()
        market_pref = kwargs.get("market_data", backtest.MarketDataSource.SPOT)

        if market_pref == backtest.MarketDataSource.BOTH:
            # Keep parent data/ so expand_market_targets can see spot + futures
            parent = backtest._data_parent_root(resolved_root)
            kwargs["data_root"] = parent
            kwargs["symbol"] = backtest.resolve_symbol_folder(parent, raw_sym) or raw_sym
            # Prefer on-disk case from first available target
            targets = backtest.expand_market_targets(
                parent, raw_sym, market_pref, anchor_dir=APP_DIR,
            )
            if targets:
                kwargs["symbol"] = targets[0][2]
            eff_root, eff_sym = parent, kwargs["symbol"]
        else:
            eff_root, eff_sym = backtest.resolve_symbol_data_root(
                resolved_root, raw_sym, anchor_dir=APP_DIR, preferred=market_pref,
            )
            kwargs["data_root"] = eff_root
            kwargs["symbol"] = eff_sym

        cfg = backtest.BacktestConfig(**kwargs)
        sizing_err = backtest.validate_position_sizing_config(cfg)
        if sizing_err:
            raise ValueError(sizing_err)

        # Keep the Run Settings fields in sync with what we will actually use.
        root_w = self.field_widgets.get("data_root")
        if isinstance(root_w, QLineEdit) and root_w.text().strip() != eff_root:
            root_w.setText(eff_root)
        sym_w = self.field_widgets.get("symbol")
        if isinstance(sym_w, QLineEdit) and eff_sym != raw_sym:
            sym_w.setText(eff_sym)

        return cfg

    # ------------------------------------------------------------------
    # RUN BUTTON HANDLER (threaded, same pattern as dashboard.py)
    # ------------------------------------------------------------------
    def _on_run_clicked(self):
        self._on_data_account_combo_changed()
        if self._refuse_invalid_parameters("Fix the red fields first"):
            return
        preset_state = self._preset_state_for_run()
        try:
            strategy_config = self._build_strategy_config()
            backtest_config = self._build_backtest_config(strategy_config)
        except Exception as e:
            QMessageBox.critical(self, "Invalid Parameters", _parameter_error_text(e))
            return

        if not backtest_config.timeframes_to_test:
            QMessageBox.warning(self, "No Timeframes Selected", "Select at least one timeframe to test.")
            return

        if not backtest_config.sessions_enabled:
            QMessageBox.warning(
                self, "No Sessions Selected",
                "Select at least one trading session (Asian / London / US), "
                "or switch to Indian time mode.",
            )
            return

        if (
            getattr(backtest_config, "ist_time_filter_enabled", False)
            and self._time_filter_mode() == "ist"
        ):
            # basic HH:MM sanity — parse will clamp; empty already defaulted
            pass

        market_pref = getattr(backtest_config, "market_data", backtest.MarketDataSource.SPOT)
        targets = backtest.expand_market_targets(
            backtest_config.data_root,
            backtest_config.symbol,
            market_pref,
            anchor_dir=APP_DIR,
        )
        data_acc = self._selected_data_account()
        if not targets and data_acc is not None:
            QMessageBox.critical(
                self, "Symbol Not Found",
                f"Account '{data_acc.name}' has no data for '{backtest_config.symbol}'.\n\n"
                + "\n".join(self._account_data_summary_lines(data_acc))
                + f"\n\nPick a fetched symbol under Run Settings → Symbol, or Fetch "
                f"'{backtest_config.symbol}' with account '{data_acc.name}'.",
            )
            return

        if not os.path.isdir(backtest_config.data_root):
            QMessageBox.critical(
                self, "Data Folder Not Found",
                f"Could not find the data folder:\n{backtest_config.data_root}\n\n"
                f"Expected an absolute path next to the app (e.g. {DEFAULT_DATA_DIR}).\n"
                f"Relative paths like 'data' are resolved against the app folder, "
                f"not whatever folder you launched from."
            )
            return

        if not targets:
            available = backtest.find_available_symbols(
                backtest_config.data_root, anchor_dir=APP_DIR,
            )
            available_text = ", ".join(available) if available else "(none found)"
            market_label = (
                market_pref.value if hasattr(market_pref, "value") else str(market_pref)
            )
            QMessageBox.critical(
                self, "Symbol Not Found",
                f"No data found for symbol '{backtest_config.symbol}' "
                f"(Market data = {market_label}).\n\n"
                f"Looked under:\n{backtest_config.data_root}\n\n"
                f"Symbols available: {available_text}\n\n"
                "Spot uses data/spot/SYMBOL or legacy data/SYMBOL.\n"
                "Futures uses data/futures/SYMBOL."
            )
            return

        # Fail early if selected timeframes have no CSVs on any chosen market
        missing_csv = []
        for tf_folder in backtest_config.timeframes_to_test:
            found_any = False
            for _label, eff_root, eff_sym in targets:
                files = backtest.find_csv_files(
                    eff_root, eff_sym, tf_folder, preferred=_label,
                )
                if files:
                    found_any = True
                    break
            if not found_any:
                missing_csv.append(tf_folder)
        if missing_csv:
            market_label = (
                market_pref.value if hasattr(market_pref, "value") else str(market_pref)
            )
            details = []
            for tf_folder in missing_csv:
                for label, eff_root, eff_sym in targets:
                    why = backtest.describe_missing_timeframe(
                        backtest_config.data_root, eff_sym, tf_folder, label, anchor_dir=APP_DIR,
                    )
                    details.append(f"  • {tf_folder} ({label}):\n      {why}")
            QMessageBox.critical(
                self, "CSV data not found",
                f"No price CSV files for symbol '{backtest_config.symbol}' "
                f"(Market data = {market_label}):\n\n"
                + "\n".join(details)
                + "\n\nFetch that timeframe (Fetch → tick it → Start), or for custom "
                "minutes use Fetch → Convert 1min. If the data is in another folder, "
                "pick it under Run Settings → Use data from."
            )
            return

        self.run_button.setEnabled(False)
        self._set_app_status("Running backtest... this may take a moment.")
        self.progress_bar.setVisible(True)
        self._set_run_data_banner(
            f"<b>Running…</b> {html_escape(backtest_config.symbol)} "
            f"{html_escape(', '.join(backtest_config.timeframes_to_test))} from "
            f"<code>{html_escape(backtest_config.data_root)}</code> — the data used appears here when it finishes."
        )

        try:
            self._pending_run_parameters = self._run_parameter_rows(backtest_config)
        except Exception as e:
            print(f"[params] could not snapshot run parameters: {e}")
            self._pending_run_parameters = []
        try:
            self._pending_run_summary = self._run_summary_rows(backtest_config)
        except Exception as e:
            print(f"[params] could not build run summary: {e}")
            self._pending_run_summary = []
        try:
            snap = self._collect_preset_snapshot()
            acc_combo = getattr(self, "data_account_combo", None)
            snap["data_account"] = acc_combo.currentText() if acc_combo is not None else ""
            self._pending_preset_json = json.dumps(snap, default=str)
        except Exception as e:
            print(f"[params] could not snapshot settings for History re-run: {e}")
            self._pending_preset_json = None

        combo = getattr(self, "data_account_combo", None)
        manifest_extra = {
            "preset": preset_state,
            "data_account_choice": combo.currentText() if combo is not None else "",
        }
        self._worker = BacktestWorker(backtest_config, manifest_extra)
        self._worker.finished.connect(self._on_run_complete)
        self._worker.failed.connect(self._on_run_failed)

        self._worker_thread = threading.Thread(target=self._worker.run, daemon=True)
        self._worker_thread.start()

    def _on_run_complete(self, tables, output_dir: str, plots_dir: str):
        self.progress_bar.setVisible(False)
        self.run_button.setEnabled(True)
        self.last_output_dir = output_dir
        self.last_plots_dir = plots_dir
        self.last_tables = tables
        self.last_trade_ledger_path = os.path.join(output_dir, "trade_ledger.csv")
        self.last_backtest_config = getattr(self._worker, "backtest_config", None)

        params_rows = list(getattr(self, "_pending_run_parameters", None) or [])
        summary_rows = list(getattr(self, "_pending_run_summary", None) or [])
        self._pending_run_parameters = []
        self._pending_run_summary = []
        if params_rows or summary_rows:
            try:
                results_views.write_run_parameters(output_dir, params_rows, {"summary": summary_rows})
            except OSError as e:
                print(f"[params] could not write {results_views.PARAMS_FILE}: {e}")
        self._show_run_manifest(output_dir)
        self._show_run_parameters(params_rows, summary_rows)
        self._display_metrics(tables)
        self._display_charts(plots_dir)

        db_summary, db_detail = self._save_run_to_database(tables, output_dir, plots_dir)
        self._set_app_status(
            f"Done. {db_summary}",
            tooltip=f"Output: {output_dir}\n{db_detail}",
        )
        self._show_results_metrics()
        # Again after queued UI work so nothing lands on top of Results → Metrics.
        QTimer.singleShot(0, self._show_results_metrics)
        if self.last_backtest_config is not None:
            session_state.save_run_config(
                session_state.run_config_path(DEFAULT_OUTPUT_DIR), self.last_backtest_config,
            )
        QTimer.singleShot(0, lambda: self._save_session_state(force=True))

    def _set_run_data_banner(self, text: str) -> None:
        label = getattr(self, "run_data_banner", None)
        if label is None or not _qt_widget_valid(label):
            return
        label.setStyleSheet(
            "QLabel#runDataBanner { background: #F1F3F4; border: 1px solid #DADCE0; "
            "border-radius: 6px; padding: 6px 8px; }"
        )
        label.setText(text)

    def _show_run_manifest(self, output_dir: str) -> None:
        """Banner above Results from output_dir/data_manifest.json (what the run was fed)."""
        manifest = run_manifest.load(output_dir) if output_dir else {}
        self._run_manifest = manifest
        self._run_manifest_dir = output_dir or ""
        btn = getattr(self, "run_data_details_btn", None)
        if btn is not None and _qt_widget_valid(btn):
            btn.setEnabled(bool(manifest))
        if not manifest:
            text = (
                "No data manifest for these results (made by an older version) — run the backtest again "
                "to record the exact data files used."
                if output_dir else
                "After a run, the exact data files, candle range, account and preset used appear here."
            )
            self._set_run_data_banner(html_escape(text))
            self.run_data_banner.setToolTip("")
            return
        self.run_data_banner.setToolTip("\n".join(
            f"{i['timeframe']}: {i['symbol_dir']}" for i in manifest.get("inputs", [])
        ))
        try:
            expanded = bool(self._settings.value("results/banner_expanded", False, type=bool))
        except Exception:
            expanded = False
        if expanded:
            lines = [html_escape(line) for line in run_manifest.screen_lines(manifest)]
            body = "<br>".join(lines) + " &nbsp;<a href='toggle'>hide details</a>"
        else:
            body = (html_escape(run_manifest.summary_line(manifest))
                    + " &nbsp;<a href='toggle'>show details</a>")
        self._set_run_data_banner("<b>Data used:</b> " + body)

    def _toggle_run_data_banner(self, _link: str = "") -> None:
        try:
            expanded = bool(self._settings.value("results/banner_expanded", False, type=bool))
            self._settings.setValue("results/banner_expanded", not expanded)
        except Exception:
            pass
        self._show_run_manifest(getattr(self, "_run_manifest_dir", "") or "")

    def _show_run_manifest_dialog(self) -> None:
        manifest = getattr(self, "_run_manifest", None) or {}
        if not manifest:
            QMessageBox.information(self, "Data details", "Run a backtest first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Data manifest — {manifest.get('run_name', '')}")
        dlg.resize(980, 620)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit(run_manifest.to_text(manifest))
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.NoWrap)
        lay.addWidget(view, 1)
        row = QHBoxLayout()
        open_btn = QPushButton("Open output folder")
        open_btn.setObjectName("secondaryButton")
        open_btn.clicked.connect(lambda: self._open_folder(manifest.get("output_dir")))
        close_btn = QPushButton("Close")
        close_btn.setObjectName("secondaryButton")
        close_btn.clicked.connect(dlg.accept)
        row.addWidget(open_btn)
        row.addStretch()
        row.addWidget(close_btn)
        lay.addLayout(row)
        dlg.exec()

    def _show_results_metrics(self) -> None:
        """Results panel in front, Metrics tab selected (numbers before charts)."""
        if hasattr(self, "results_tabs") and _qt_widget_valid(self.results_tabs):
            for i in range(self.results_tabs.count()):
                if self.results_tabs.tabText(i) == "Metrics":
                    self.results_tabs.setCurrentIndex(i)
                    break
            else:
                self.results_tabs.setCurrentIndex(0)
        if hasattr(self, "results_dock") and _qt_widget_valid(self.results_dock):
            self._bring_dock_to_front(self.results_dock)

    def _bring_dock_to_front(self, dock: QDockWidget) -> None:
        """raise_() alone does not switch tabbed docks on every platform — select its tab too."""
        dock.show()
        dock.raise_()
        title = dock.windowTitle()
        for bar in self.findChildren(QTabBar):
            if bar.parent() is not self:
                continue
            for i in range(bar.count()):
                if bar.tabText(i) == title:
                    bar.setCurrentIndex(i)
                    return

    def _save_run_to_database(self, tables, output_dir: str, plots_dir: str):
        """Returns (short_summary_for_status_bar, full_detail_for_tooltip)."""
        if self.run_db is None:
            return "History DB unavailable.", "Run history database could not be opened -- this run was not saved."
        backtest_config = getattr(self._worker, "backtest_config", None)
        if backtest_config is None:
            return "Not saved to history.", "Could not identify this run's parameters -- not saved to history."

        preset_json = getattr(self, "_pending_preset_json", None) or None
        self._pending_preset_json = None
        target = getattr(self, "_rerun_target", None)
        self._rerun_target = None
        rerun_sid = None
        if target is not None:
            try:
                if _param_hash_match(backtest_config, target[1]) is not None:
                    rerun_sid = target[0]
            except Exception:
                rerun_sid = None
        if rerun_sid is not None:
            try:
                self.run_db.fill_preset_json(rerun_sid, preset_json)
                result = self._reattach_history_files(rerun_sid, tables, output_dir, plots_dir, True)
            except Exception as e:
                result = ("History save failed.", f"Could not update run #{rerun_sid}: {e}")
            self._refresh_run_history_table()
            return result
        try:
            strategy_id, was_duplicate, existing = self.run_db.save_run(
                backtest_config, tables, output_dir, plots_dir,
                params_rows=getattr(self, "_run_parameter_rows_shown", None) or None,
                preset_json=preset_json,
            )
        except Exception as e:
            return "History save failed.", f"Could not save to run history: {e}"

        if was_duplicate:
            sid = existing["run_id"]
            try:
                result = self._reattach_history_files(sid, tables, output_dir, plots_dir, False)
            except Exception as e:
                result = (f"Matches StrategyID #{sid} -- not duplicated.",
                          f"Identical parameters already saved as StrategyID #{sid}; "
                          f"could not compare results: {e}")
            self._refresh_run_history_table()
            return result
        self._refresh_run_history_table()
        return f"Saved as StrategyID #{strategy_id}.", f"Saved to run history as StrategyID #{strategy_id}."

    # ------------------------------------------------------------------
    # Results -> History: column catalog, chooser, order, editable text
    # ------------------------------------------------------------------
    def _history_column_catalog(self) -> List[Tuple[str, str]]:
        """Every History column: fixed ones, each metric per exit model, each saved parameter."""
        cols = [(k, h) for k, h, _d in HISTORY_COLUMN_DEFS]
        cols += results_views.history_metric_columns()
        cols += results_views.history_param_columns(
            r.get("_param_rows") or [] for r in (getattr(self, "_history_rows_all", None) or [])
        )
        return cols

    def _history_header_map(self) -> Dict[str, str]:
        return dict(self._history_column_catalog())

    def _history_visible_set(self) -> List[str]:
        saved = self._settings_list("history/visible_columns")
        visible = list(saved) if saved else list(HISTORY_DEFAULT_VISIBLE)
        try:
            upgraded = bool(self._settings.value("history/columns_v2", False, type=bool))
        except Exception:
            upgraded = True
        if saved and not upgraded:
            if "Notes" not in visible:
                visible.append("Notes")
            self._set_settings_list("history/visible_columns", visible)
            try:
                self._settings.setValue("history/columns_v2", True)
            except Exception:
                pass
        return visible

    def _history_visible_column_keys(self) -> List[str]:
        catalog_keys = [k for k, _h in self._history_column_catalog()]
        visible = set(self._history_visible_set()) | {"StrategyID"}
        order = self._settings_list("history/column_order") or HISTORY_COLUMN_KEYS
        keys = [k for k in results_views.ordered_visible(catalog_keys, order) if k in visible]
        return keys or list(HISTORY_DEFAULT_VISIBLE)

    def _save_history_columns(self, order: List[str], visible: List[str]) -> None:
        visible = list(dict.fromkeys(["StrategyID"] + [k for k in visible if k]))
        self._set_settings_list("history/visible_columns", visible)
        self._set_settings_list("history/column_order", order)
        try:
            self._settings.setValue("history/columns_v2", True)
        except Exception:
            pass

    def _save_history_visible_columns(self, keys: List[str]) -> None:
        catalog_keys = [k for k, _h in self._history_column_catalog()]
        order = self._settings_list("history/column_order") or HISTORY_COLUMN_KEYS
        self._save_history_columns(results_views.full_order(catalog_keys, order), keys)

    @staticmethod
    def _history_tf_settings_text(raw) -> str:
        if not raw:
            return ""
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            return str(raw)
        if not isinstance(data, dict):
            return str(raw)
        parts = []
        for tf, st in data.items():
            if isinstance(st, dict):
                rr, sl, min_sl = st.get("rr_multiple"), st.get("max_sl_usd"), st.get("min_sl_usd")
            else:
                m_rr = re.search(r"rr_multiple=([-\d.]+)", str(st))
                m_sl = re.search(r"max_sl_usd=([-\d.]+)", str(st))
                m_min = re.search(r"min_sl_usd=([-\d.]+)", str(st))
                rr = m_rr.group(1) if m_rr else "?"
                sl = m_sl.group(1) if m_sl else "?"
                min_sl = m_min.group(1) if m_min else None
            parts.append(f"{tf} RR {rr} / SL {sl}" + (f" (min {min_sl})" if _positive_number(min_sl) else ""))
        return "; ".join(parts)

    def _history_sort_value(self, key: str, row: dict):
        if key.startswith(results_views.PARAM_COLUMN_PREFIX):
            return results_views.as_number((row.get("_params") or {}).get(key[2:]))
        raw = row.get(key)
        if isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            return float(raw)
        return None

    def _format_history_cell(self, key: str, row: dict) -> str:
        if key.startswith(results_views.PARAM_COLUMN_PREFIX):
            return str((row.get("_params") or {}).get(key[len(results_views.PARAM_COLUMN_PREFIX):], ""))
        val = row.get(key)
        metric, _sep, suffix = key.rpartition("_")
        if suffix in {s for s, _m, _t in results_views.HISTORY_EXIT_MODELS} and metric in results_views.DB_METRIC_LABEL:
            return results_views.format_history_metric(metric, val)
        if key == "TimeframeSettingsJson":
            return self._history_tf_settings_text(val)
        if key == "OutputDir":
            if val and os.path.isdir(str(val)):
                return str(val)
            return f"(files cleared — Re-run to restore) {val or ''}".strip()
        if key == "MarketData":
            return str(val or "spot")
        if key == "AllowOverlappingTrades":
            if val is None:
                return ""
            if isinstance(val, str):
                return "yes" if val.strip().lower() in ("yes", "true", "1") else "no"
            return "yes" if bool(val) else "no"
        if key in ("NetProfitWC", "FixedRiskUsd", "InitialDeposit"):
            if isinstance(val, (int, float)):
                return f"{val:,.2f}"
            return "" if val is None else str(val)
        if key == "WinRateWC":
            if isinstance(val, (int, float)):
                return f"{val:.1f}%"
            return "" if val is None else str(val)
        if key in ("ProfitFactorWC",):
            if isinstance(val, (int, float)):
                return f"{val:.2f}"
            return "" if val is None else str(val)
        if key in ("MaxDrawdownWC", "TotalReturnWC"):
            if isinstance(val, (int, float)):
                return f"{val:.2f}%"
            return "" if val is None else str(val)
        if key in ("BodyPct", "DominantWickPct"):
            if isinstance(val, (int, float)):
                return f"{val:.2f}"
            return "" if val is None else str(val)
        if key == "TotalTradesWC":
            if isinstance(val, (int, float)):
                return str(int(val))
            return "" if val is None else str(val)
        if isinstance(val, float):
            return f"{val:g}"
        return "" if val is None else str(val)

    def _on_history_columns_clicked(self):
        catalog = self._history_column_catalog()
        catalog_keys = [k for k, _h in catalog]
        order = results_views.full_order(
            catalog_keys, self._settings_list("history/column_order") or HISTORY_COLUMN_KEYS
        )
        visible = set(self._history_visible_set()) | {"StrategyID"}
        n_params = sum(1 for k in catalog_keys if k.startswith(results_views.PARAM_COLUMN_PREFIX))
        page = ArrangeList(
            catalog, order, [k for k in order if k in visible],
            default_order=HISTORY_COLUMN_KEYS
            + [k for k in catalog_keys if k not in set(HISTORY_COLUMN_KEYS)],
            default_visible=HISTORY_DEFAULT_VISIBLE, locked=("StrategyID",), searchable=True,
        )
        dlg = ArrangeDialog(
            "History columns",
            f"{len(catalog)} columns: run settings, every metric for Worst case (WC) / Candle bias "
            f"(Bias) / Best case (BC), and {n_params} saved strategy parameters (runs made before "
            "this version have no parameter snapshot, so those cells stay empty). Tick to show, "
            "drag or Move up / down to reorder. You can also drag column headers in the table. "
            "Notes and Name can be edited: double-click the cell.",
            [("Columns", page)], self,
        )
        dlg.resize(620, 680)
        if dlg.exec() != QDialog.Accepted:
            return
        self._save_history_columns(page.order(), page.visible())
        self._populate_history_table(getattr(self, "_history_rows_filtered", None) or self._history_rows_all)

    def _on_history_section_moved(self, _logical: int, _old_visual: int, _new_visual: int) -> None:
        if getattr(self, "_history_populating", False):
            return
        header = self.history_table.horizontalHeader()
        keys = list(getattr(self, "_history_shown_keys", []) or [])
        if len(keys) != self.history_table.columnCount():
            return
        shown_order = [keys[header.logicalIndex(v)] for v in range(len(keys))]
        catalog_keys = [k for k, _h in self._history_column_catalog()]
        full = results_views.full_order(
            catalog_keys, self._settings_list("history/column_order") or HISTORY_COLUMN_KEYS
        )
        slots = iter(shown_order)
        shown = set(shown_order)
        new_order = [next(slots) if k in shown else k for k in full]
        self._save_history_columns(new_order, self._history_visible_set())

    def _history_row_matches_filter(self, row: dict, query: str, pattern: str) -> bool:
        if pattern:
            if str(row.get("PatternType") or "").strip() != pattern:
                return False
        if not query:
            return True
        hay_parts = []
        for key in HISTORY_COLUMN_KEYS:
            hay_parts.append(self._format_history_cell(key, row))
            raw = row.get(key)
            if raw is not None:
                hay_parts.append(str(raw))
        hay_parts.extend(str(v) for v in (row.get("_params") or {}).values())
        hay = " ".join(hay_parts).lower()
        return query in hay

    def _apply_history_table_filter(self, *_args):
        if not hasattr(self, "history_table"):
            return
        rows = getattr(self, "_history_rows_all", None) or []
        query = ""
        if hasattr(self, "history_search_edit") and _qt_widget_valid(self.history_search_edit):
            query = self.history_search_edit.text().strip().lower()
        pattern = ""
        if hasattr(self, "history_pattern_filter") and _qt_widget_valid(self.history_pattern_filter):
            pattern = str(self.history_pattern_filter.currentData() or "")
        filtered = [
            r for r in rows
            if self._history_row_matches_filter(r, query, pattern)
        ]
        self._history_rows_filtered = filtered
        self._populate_history_table(filtered)
        if hasattr(self, "history_count_label") and _qt_widget_valid(self.history_count_label):
            if query or pattern:
                self.history_count_label.setText(f"{len(filtered)} / {len(rows)} run(s)")
            else:
                self.history_count_label.setText(f"{len(rows)} run(s)")

    def _populate_history_table(self, rows: List[dict]) -> None:
        if not hasattr(self, "history_table"):
            return
        keys = self._history_visible_column_keys()
        header_map = self._history_header_map()
        headers = [header_map.get(k, k) for k in keys]
        editable = set(RunDatabase.HISTORY_EDITABLE_COLUMNS)
        table = self.history_table
        self._history_populating = True
        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.blockSignals(True)
        try:
            table.clearContents()
            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            header = table.horizontalHeader()
            for logical in range(len(keys)):
                visual = header.visualIndex(logical)
                if visual != logical:
                    header.moveSection(visual, logical)
            table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                sid = r.get("StrategyID")
                out_dir = r.get("OutputDir")
                for j, key in enumerate(keys):
                    item = _HistoryItem(self._format_history_cell(key, r))
                    sort_value = self._history_sort_value(key, r)
                    if sort_value is not None:
                        item.setData(_HistoryItem.SORT_ROLE, sort_value)
                    item.setData(Qt.UserRole, out_dir)
                    item.setData(_HistoryItem.SID_ROLE, sid)
                    item.setData(_HistoryItem.KEY_ROLE, key)
                    if key in editable:
                        item.setFlags(item.flags() | Qt.ItemIsEditable)
                        item.setToolTip("Double-click to edit (saved to run history).")
                        item.setBackground(QColor("#FFFBEA"))
                    else:
                        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    table.setItem(i, j, item)
            table.resizeColumnsToContents()
            for j in range(len(keys)):
                if table.columnWidth(j) > 360:
                    table.setColumnWidth(j, 360)
        finally:
            table.blockSignals(False)
            table.setSortingEnabled(was_sorting)
            self._history_shown_keys = keys
            self._history_populating = False

    def _on_history_item_changed(self, item: QTableWidgetItem) -> None:
        if getattr(self, "_history_populating", False) or item is None:
            return
        key = item.data(_HistoryItem.KEY_ROLE)
        sid = item.data(_HistoryItem.SID_ROLE)
        if key not in RunDatabase.HISTORY_EDITABLE_COLUMNS or sid is None or self.run_db is None:
            return
        text = item.text().strip()
        try:
            self.run_db.update_strategy_text(int(sid), str(key), text)
        except Exception as e:
            QMessageBox.warning(self, "History", f"Could not save {key} for run #{sid}:\n{e}")
            return
        for r in getattr(self, "_history_rows_all", None) or []:
            if r.get("StrategyID") == sid:
                r[key] = text
        self._set_app_status(f"Saved {HISTORY_HEADER_BY_KEY.get(key, key)} for run #{sid}.")
        if key == "StrategyName":
            self._refresh_compare_combos()

    def _refresh_run_history_table(self):
        if self.run_db is None or not hasattr(self, "history_table"):
            return
        try:
            rows = self.run_db.fetch_run_history()
        except Exception as e:
            print(f"Could not load run history: {e}")
            return
        for r in rows:
            param_rows = results_views.rows_from_json(r.get("ParamsJson"))
            r["_param_rows"] = param_rows
            r["_params"] = {p.get("key"): p.get("value", "") for p in param_rows}
        self._history_rows_all = list(rows)
        # Refresh pattern filter choices with any unseen pattern names from history
        if hasattr(self, "history_pattern_filter") and _qt_widget_valid(self.history_pattern_filter):
            current = str(self.history_pattern_filter.currentData() or "")
            known = {
                str(self.history_pattern_filter.itemData(i) or "")
                for i in range(self.history_pattern_filter.count())
            }
            for r in rows:
                p = str(r.get("PatternType") or "").strip()
                if p and p not in known:
                    self.history_pattern_filter.addItem(p, p)
                    known.add(p)
            if current:
                idx = self.history_pattern_filter.findData(current)
                if idx >= 0:
                    self.history_pattern_filter.setCurrentIndex(idx)
        self._apply_history_table_filter()
        self._refresh_compare_combos()

    def _refresh_compare_combos(self):
        if not hasattr(self, "compare_combo_a"):
            return
        rows = getattr(self, "_history_rows_all", None)
        if not rows and self.run_db is not None:
            try:
                rows = self.run_db.fetch_run_history()
            except Exception as e:
                print(f"Compare combo refresh failed: {e}")
                rows = []
        for combo in (self.compare_combo_a, self.compare_combo_b):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("\u2014 select \u2014", None)
            for r in rows or []:
                sid = r.get("StrategyID")
                name = str(r.get("StrategyName") or "").strip()
                label = (
                    f"#{sid}  {r.get('Symbol') or ''}  "
                    f"{(r.get('CreatedAt') or '')[:16]}"
                    + (f"  {name}" if name else "")
                )
                combo.addItem(label.strip(), sid)
            if current is not None:
                idx = combo.findData(current)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.blockSignals(False)

    def _open_history_run_folder(self, item: QTableWidgetItem):
        if item is None:
            return
        if item.data(_HistoryItem.KEY_ROLE) in RunDatabase.HISTORY_EDITABLE_COLUMNS:
            return
        path = item.data(Qt.UserRole)
        if path and not os.path.isdir(path):
            QMessageBox.information(
                self, "Files cleared",
                f"Run #{item.data(_HistoryItem.SID_ROLE)}'s files are no longer on disk:\n{path}\n\n"
                "Select the run and press Re-run selected to rebuild them.",
            )
            return
        self._open_folder(path)

    # ------------------------------------------------------------------
    # Results -> History: re-run a saved run / free disk space
    # ------------------------------------------------------------------
    def _selected_history_row(self) -> Optional[dict]:
        table = getattr(self, "history_table", None)
        if table is None:
            return None
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        sid = item.data(_HistoryItem.SID_ROLE) if item is not None else None
        if sid is None:
            return None
        return next((r for r in self._history_rows_all if r.get("StrategyID") == sid), None)

    def _history_run_snapshot(self, r: dict) -> Tuple[Optional[dict], str]:
        """(settings snapshot, source) of a History run: the screen saved at Run ("saved"), or
        rebuilt from its parameter list + RR/SL map for runs saved before that ("rebuilt")."""
        raw = r.get("PresetJson")
        if raw:
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            if isinstance(data, dict):
                return data, "saved"
        params = {p.get("key"): str(p.get("value", "")) for p in results_views.rows_from_json(r.get("ParamsJson"))}
        if not params.get("Run|Strategy"):
            return None, ""
        snap = self._collect_preset_snapshot()
        snap["pattern"] = params["Run|Strategy"]
        fields, run_settings = snap["fields"], snap.get("backtest") or {}

        def put(name, value):
            fields[name] = value
            if name in run_settings:
                run_settings[name] = value

        for key, value in params.items():
            if key.startswith("field|"):
                put(key[len("field|"):], value)
        for name, off in (("actual_buffer", False), ("inverted_actual_buffer", False),
                          ("context_mode", "standard")):
            if f"field|{name}" not in params:
                put(name, off)
        for name, key in (("symbol", "Run|Symbol"), ("market_data", "Run|Market data"),
                          ("data_root", "Run|Data folder")):
            if key in params:
                put(name, params[key])
        for name, key in (("start_date", "Run|Start date"), ("end_date", "Run|End date")):
            value = params.get(key, "")
            put(name, "" if value.startswith("(") else value.replace("(included)", "").strip())

        tested = [t.strip() for t in params.get("Run|Timeframes tested", "").split(",") if t.strip()]
        try:
            tf_map = json.loads(r.get("TimeframeSettingsJson") or "{}") or {}
        except ValueError:
            tf_map = {}

        def tf_values(label, folder, current):
            saved = tf_map.get(label) or {}
            out = dict(current)
            for k, attr in (("rr", "rr_multiple"), ("sl", "max_sl_usd"), ("min_sl", "min_sl_usd")):
                value = params.get(f"tf|{folder}|{k}")
                if value is None and saved.get(attr) is not None:
                    value = f"{float(saved[attr]):g}"
                if value is None and k == "min_sl":
                    value = "0"
                if value is not None:
                    out[k] = value
            out["enabled"] = folder in tested
            return out

        standard = set(TIMEFRAME_TO_FOLDER.values())
        for label, cur in list(snap["timeframes"].items()):
            snap["timeframes"][label] = tf_values(label, _folder_for_logic_label(label), cur)
        custom: Dict[str, dict] = {}
        for label, cur in snap["custom_timeframes"].items():
            folder = cur.get("folder") or _folder_for_logic_label(label)
            custom[label] = dict(tf_values(label, folder, cur), folder=folder)
        for label in list(tf_map) + [_logic_label_for_folder(f) for f in tested]:
            folder = _folder_for_logic_label(label)
            if folder not in standard and label not in custom:
                custom[label] = dict(tf_values(label, folder, {}), folder=folder)
        snap["custom_timeframes"] = custom
        snap["tf_list_mode"] = "custom" if any(f not in standard for f in tested) else "standard"

        sess = snap["sessions"]
        if params.get("Run|Time filter", "").startswith("Indian"):
            sess["time_filter_mode"] = "ist"
            start, _sep, end = params.get("Run|IST window", "").partition(" - ")
            if start.strip():
                sess["ist_time_start"] = start.strip()
            if end.strip():
                sess["ist_time_end"] = end.strip()
        elif "Run|Sessions" in params:
            sess["time_filter_mode"] = "sessions"
            chosen = {s.strip() for s in params["Run|Sessions"].split(",")}
            for name in sessions.SESSION_ORDER:
                sess[name] = name in chosen
        added = params.get("Indicators|Indicators added")
        if added is not None:
            snap["indicators_added"] = [] if added in ("", "None") else [
                s.strip() for s in added.split(",") if s.strip()
            ]
        snap["data_account"] = params.get("Run|Data from account", "")
        return snap, "rebuilt"

    def _match_unlisted_indicator_settings(self, r: dict, stored_hash: str) -> Optional[List[str]]:
        """A rebuilt run's switched-off indicators are not in its parameter list, yet their settings
        are part of its fingerprint: try the values those fields had on screen now, in other
        History runs and in saved presets. Same return as _param_hash_match."""
        listed = {p.get("key") for p in results_views.rows_from_json(r.get("ParamsJson"))}
        sources = [other.get("_params") or {} for other in self._history_rows_all]
        if os.path.isdir(PRESETS_DIR):
            for name in sorted(os.listdir(PRESETS_DIR)):
                try:
                    with open(os.path.join(PRESETS_DIR, name), encoding="utf-8") as f:
                        fields = (json.load(f) or {}).get("fields") or {}
                except (OSError, ValueError, AttributeError):
                    continue
                sources.append({f"field|{k}": v for k, v in fields.items()})
        groups = []
        for ind_id, entries in INDICATOR_WIDGET_GROUPS.items():
            if ind_id in self.added_indicator_ids:
                continue
            names = [e[0] for e in entries if e[0] in self.field_widgets and f"field|{e[0]}" not in listed]
            if not names:
                continue
            options = [{n: self._widget_value(self.field_widgets[n]) for n in names}]
            for src in sources:
                vals = {n: src[f"field|{n}"] for n in names if f"field|{n}" in src}
                if len(vals) == len(names) and vals not in options:
                    options.append(vals)
            groups.append(options)
        tried = 0
        for combo in itertools.product(*groups):
            tried += 1
            if tried > 2000:
                break
            for values in combo:
                for n, v in values.items():
                    self._set_field_widget_value(n, v)
            later = _param_hash_match(self._build_backtest_config(self._build_strategy_config()), stored_hash)
            if later is not None:
                return later
        for options in groups:
            for n, v in options[0].items():
                self._set_field_widget_value(n, v)
        return None

    def _apply_history_snapshot(self, snap: dict) -> None:
        combo = getattr(self, "data_account_combo", None)
        account = str(snap.get("data_account") or "")
        if combo is not None and account and combo.findText(account) >= 0:
            combo.setCurrentIndex(combo.findText(account))
        self._apply_preset_snapshot(snap)
        self._on_data_account_combo_changed()

    def _history_param_differences(self, r: dict, backtest_config) -> List[str]:
        saved = {p.get("key"): p for p in results_views.rows_from_json(r.get("ParamsJson"))}
        now = {p.get("key"): p for p in self._run_parameter_rows(backtest_config)}
        out = []
        for key, p in saved.items():
            if key == "Run|App version":
                continue
            n = now.get(key)
            if n is None:
                out.append(f"{p.get('label')}: run had {p.get('value')!r} · not on screen now")
            elif n.get("value") != p.get("value"):
                out.append(f"{p.get('label')}: run had {p.get('value')!r} · now {n.get('value')!r}")
        out += [f"{n.get('label')}: not in the run · now {n.get('value')!r}"
                for key, n in now.items() if key not in saved and key != "Run|App version"]
        return out or ["Every listed parameter matches; a setting outside the list differs "
                       "(for example RR / SL of a timeframe the run did not test)."]

    def _rerun_history_run(self) -> None:
        r = self._selected_history_row()
        if r is None:
            QMessageBox.information(self, "Re-run", "Click a run in the History table first.")
            return
        thread = getattr(self, "_worker_thread", None)
        if thread is not None and thread.is_alive():
            QMessageBox.information(self, "Re-run", "A backtest is already running — wait for it to finish.")
            return
        sid = r.get("StrategyID")
        snap, source = self._history_run_snapshot(r)
        if snap is None:
            QMessageBox.information(
                self, "Re-run",
                f"Run #{sid} was saved by an older version without its settings, so it cannot be re-run.",
            )
            return
        ask = QMessageBox.question(
            self, f"Re-run #{sid}",
            f"Load run #{sid}'s settings onto the parameter tabs and run it again?\n\n"
            "The settings on screen now are replaced (save them as a preset first if you need them).\n"
            f"If every result matches, History #{sid} gets its output and plots folders back.",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Yes,
        )
        if ask != QMessageBox.Yes:
            return
        self._apply_history_snapshot(snap)
        try:
            stored_hash = str(r.get("ParamHash") or "")
            backtest_config = self._build_backtest_config(self._build_strategy_config())
            later = _param_hash_match(backtest_config, stored_hash)
            if later is None and source == "rebuilt":
                later = self._match_unlisted_indicator_settings(r, stored_hash)
                backtest_config = self._build_backtest_config(self._build_strategy_config())
        except Exception as e:
            QMessageBox.critical(self, "Re-run", f"Run #{sid}'s settings could not be built:\n{e}")
            return
        self._rerun_target = None
        if later is None:
            diffs = self._history_param_differences(r, backtest_config)
            more = f"\n… and {len(diffs) - 15} more" if len(diffs) > 15 else ""
            ans = QMessageBox.warning(
                self, f"Re-run #{sid}: settings differ",
                f"Run #{sid}'s settings could not be restored exactly ({source} from History):\n\n"
                + "\n".join(f"• {d}" for d in diffs[:15]) + more
                + "\n\nRun anyway? The result is saved as a new run, not as "
                f"#{sid}.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if ans != QMessageBox.Yes:
                return
        else:
            self._rerun_target = (sid, str(r.get("ParamHash") or ""))
        self._set_app_status(
            f"Re-running #{sid} with its exact settings"
            + (f" ({', '.join(later)} off — added after this run was saved)" if later else "") + "…"
        )
        self._on_run_clicked()

    def _reattach_history_files(self, sid: int, tables, output_dir: str, plots_dir: str,
                                rerun: bool) -> Tuple[str, str]:
        """An identical-settings run of History #sid: give #sid its files back when the results
        match, or keep the new results as its newest when a re-run gives different numbers."""
        saved, old_out, _old_plots = self.run_db.latest_results(sid)
        diffs = _history_results_diff(saved, tables)
        cleared = not (old_out and os.path.isdir(old_out))
        if not diffs and cleared:
            self.run_db.point_results_to(sid, output_dir, plots_dir)
            return (f"Recovered run #{sid} — every result identical, files restored.",
                    f"Same settings as #{sid} and every saved metric matches (all exit models). "
                    f"History #{sid} now opens {output_dir}.")
        if not diffs:
            return (f"Matches StrategyID #{sid} -- not duplicated.",
                    f"Same settings and identical results as #{sid}; its files are still at {old_out}.")
        if rerun:
            self.run_db.add_results(sid, tables, output_dir, plots_dir)
            more = f"\n… and {len(diffs) - 12} more" if len(diffs) > 12 else ""
            QMessageBox.information(
                self, f"Re-run #{sid}: results differ",
                f"Same settings as #{sid}, but the results are not the same as the saved ones:\n\n"
                + "\n".join(f"• {d}" for d in diffs[:12]) + more
                + "\n\nUsually the candle data changed since (new candles fetched, or End date = all data). "
                f"The new results are now #{sid}'s newest (shown in History); the old numbers stay in the database.",
            )
            return (f"Re-ran #{sid}: same settings, different results — saved as its newest result.",
                    "; ".join(diffs[:6]))
        return (f"Matches StrategyID #{sid} -- not duplicated.",
                f"Identical parameters already saved as StrategyID #{sid} -- not duplicated.")

    def _free_history_disk_space(self) -> None:
        if self.run_db is None:
            QMessageBox.information(self, "Free disk space", "The run history database isn't available.")
            return
        rows = {r.get("StrategyID"): r for r in self._history_rows_all}
        keep = {os.path.realpath(p) for p in (getattr(self, "last_output_dir", None),
                                              getattr(self, "last_plots_dir", None)) if p}
        by_sid: Dict[int, set] = {}
        referenced = set()
        for sid, out_dir, plots_dir in self.run_db.result_folders():
            for p in (out_dir, plots_dir):
                if not p:
                    continue
                real = os.path.realpath(p)
                referenced.add(real)
                if real not in keep and _is_run_files_dir(real) and os.path.isdir(real):
                    by_sid.setdefault(sid, set()).add(real)
        recoverable = {sid for sid in by_sid
                       if (rows.get(sid) or {}).get("PresetJson") or (rows.get(sid) or {}).get("ParamsJson")}
        no_settings = sorted(set(by_sid) - recoverable)
        orphans = []
        for root in (DEFAULT_OUTPUT_DIR, DEFAULT_PLOTS_DIR):
            if not os.path.isdir(root):
                continue
            for name in os.listdir(root):
                real = os.path.realpath(os.path.join(root, name))
                if real not in referenced and real not in keep and _is_run_files_dir(real) and os.path.isdir(real):
                    orphans.append(real)
        sizes = {p: _dir_size(p) for s in recoverable for p in by_sid[s]}
        sizes.update({p: _dir_size(p) for p in orphans})
        selected = self._selected_history_row()
        sel_sid = selected.get("StrategyID") if selected else None
        sel_paths = sorted(by_sid.get(sel_sid, set())) if sel_sid in recoverable else []
        all_paths = sorted(p for s in recoverable for p in by_sid[s])

        dlg = QDialog(self)
        dlg.setWindowTitle("Free disk space")
        lay = QVBoxLayout(dlg)
        intro = QLabel(
            "Deletes run folders (output CSVs + plots). History keeps every run’s metrics and settings — "
            "select a run and press <b>Re-run selected</b> to rebuild its files."
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)
        one = QRadioButton(
            f"Selected run #{sel_sid} — {_mb(sum(sizes[p] for p in sel_paths))}" if sel_paths
            else "Selected run — nothing on disk to delete"
        )
        one.setEnabled(bool(sel_paths))
        every = QRadioButton(f"All {len(recoverable)} runs in History that have files — "
                             f"{_mb(sum(sizes[p] for p in all_paths))}")
        every.setEnabled(bool(all_paths))
        (one if sel_paths else every).setChecked(True)
        lay.addWidget(one)
        lay.addWidget(every)
        extra = QCheckBox(f"Also delete {len(orphans)} folders that are not in History — "
                          f"{_mb(sum(sizes[p] for p in orphans))} (duplicate or unsaved runs; "
                          "they cannot be re-run from History)")
        extra.setEnabled(bool(orphans))
        lay.addWidget(extra)
        notes = ["Kept: the run shown in Results now. A re-run reads the candle files again — "
                 "runs with End date = all data also include candles fetched since."]
        if no_settings:
            notes.append(f"Never deleted: runs {', '.join('#' + str(s) for s in no_settings)} "
                         "(saved without settings, so they cannot be re-run).")
        note = QLabel(" ".join(notes))
        note.setObjectName("sectionHint")
        note.setWordWrap(True)
        lay.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        delete_btn = buttons.addButton("Delete", QDialogButtonBox.DestructiveRole)
        delete_btn.setEnabled(bool(all_paths or orphans))
        delete_btn.clicked.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        lay.addWidget(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        targets = list(sel_paths if one.isChecked() else all_paths if every.isChecked() else [])
        if extra.isChecked():
            targets += orphans
        import shutil

        freed, failed = 0, []
        for p in targets:
            if not _is_run_files_dir(p):
                continue
            try:
                shutil.rmtree(p)
                freed += sizes.get(p, 0)
            except OSError as e:
                failed.append(f"{p}: {e}")
        self._refresh_run_history_table()
        self._set_app_status(
            f"Freed {_mb(freed)} ({len(targets) - len(failed)} folders). Re-run selected restores any History run.",
            tooltip="\n".join(failed) if failed else None,
        )
        if failed:
            QMessageBox.warning(self, "Free disk space", "Some folders could not be deleted:\n" + "\n".join(failed[:10]))

    def _export_run_history_to_excel(self):
        if self.run_db is None:
            QMessageBox.information(self, "Not Available", "The run history database isn't available.")
            return

        try:
            os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
            filename = f"run_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            path = os.path.join(DEFAULT_OUTPUT_DIR, filename)
            self.run_db.export_to_excel(path)
        except ImportError:
            QMessageBox.critical(
                self, "Missing Package",
                "Exporting to Excel needs the 'openpyxl' package.\n\nInstall it with:\npip install openpyxl"
            )
            return
        except Exception as e:
            QMessageBox.critical(self, "Export Failed", f"Could not export run history:\n{e}")
            return

        self._set_app_status(f"Run history exported: {path}")
        QMessageBox.information(self, "Export Complete", f"Run history saved to:\n{path}")

    def _on_run_failed(self, error_msg: str, traceback_str: str):
        self.progress_bar.setVisible(False)
        self.run_button.setEnabled(True)
        self._set_app_status("Backtest failed. See error details.")
        self._show_run_manifest(self.last_output_dir or "")
        print(traceback_str)
        QMessageBox.critical(self, "Backtest Failed",
                              f"{error_msg}\n\n(Full details printed to console.)")

    # ------------------------------------------------------------------
    # DISPLAY RESULTS
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Results -> Metrics: arrange (show / hide / order) metrics, tabs, panels
    # ------------------------------------------------------------------
    def _settings_list(self, key: str) -> Optional[List[str]]:
        """Saved comma list, or None when never saved."""
        try:
            raw = self._settings.value(key, None)
        except Exception:
            return None
        if raw is None:
            return None
        return results_views.split_setting(raw)

    def _set_settings_list(self, key: str, values: List[str]) -> None:
        try:
            self._settings.setValue(key, ",".join(values))
        except Exception:
            pass

    def _visible_metric_columns(self, columns: List[str]) -> List[str]:
        return results_views.ordered_visible(
            columns,
            self._settings_list("metrics/order") or results_views.METRIC_KEYS,
            self._settings_list("metrics/hidden") or (),
        )

    def _apply_metrics_layout_widgets(self) -> None:
        """Tab order / hidden tabs and hidden panels from settings."""
        pages = getattr(self, "_metric_tab_pages", None) or {}
        tabs = getattr(self, "metrics_sub_tabs", None)
        if tabs is not None and pages:
            names = list(pages)
            shown = results_views.ordered_visible(
                names,
                self._settings_list("metrics/tab_order") or names,
                self._settings_list("metrics/tabs_hidden") or (),
            ) or names[:1]
            current = tabs.currentWidget()
            tabs.blockSignals(True)
            while tabs.count():
                tabs.removeTab(0)
            for name in shown:
                tabs.addTab(pages[name], name)
            if current is not None and tabs.indexOf(current) >= 0:
                tabs.setCurrentWidget(current)
            tabs.blockSignals(False)
        hidden_panels = set(self._settings_list("metrics/panels_hidden") or ())
        for key, widget in (
            ("params", getattr(self, "run_params_box", None)),
            ("color_key", getattr(self, "results_color_legend", None)),
            ("buy_sell", getattr(self, "buy_sell_summary", None)),
        ):
            if widget is None or not _qt_widget_valid(widget):
                continue
            widget.setVisible(key not in hidden_panels)

    def _fill_metric_tables(self, tables) -> None:
        tables = tables or {}
        self._fill_overall_vertical(tables.get("overall"))
        self._fill_table(self.by_timeframe_table, tables.get("by_timeframe"))
        self._fill_table(self.by_direction_table, tables.get("by_direction"))
        self._fill_table(self.by_session_table, tables.get("by_session"))
        self._fill_table(self.by_market_table, tables.get("by_market"))
        self._fill_table(self.by_year_table, tables.get("by_year"))
        self._fill_table(self.by_month_table, tables.get("by_month"))

    def _on_arrange_metrics_clicked(self) -> None:
        metric_items = [(k, results_views.metric_label(k)) for k in results_views.METRIC_KEYS]
        hidden = set(self._settings_list("metrics/hidden") or ())
        metric_order = results_views.full_order(
            results_views.METRIC_KEYS, self._settings_list("metrics/order") or ()
        )
        metrics_page = ArrangeList(
            metric_items, metric_order, [k for k in metric_order if k not in hidden],
            default_order=results_views.METRIC_KEYS, searchable=True,
        )
        tab_names = list(getattr(self, "_metric_tab_pages", {}) or results_views.METRIC_TAB_NAMES)
        tabs_hidden = set(self._settings_list("metrics/tabs_hidden") or ())
        tab_order = results_views.full_order(tab_names, self._settings_list("metrics/tab_order") or ())
        tabs_page = ArrangeList(
            [(n, n) for n in tab_names], tab_order, [n for n in tab_order if n not in tabs_hidden],
            default_order=tab_names,
        )
        panel_keys = [k for k, _ in results_views.METRIC_PANELS]
        panels_hidden = set(self._settings_list("metrics/panels_hidden") or ())
        panels_page = ArrangeList(
            results_views.METRIC_PANELS, panel_keys,
            [k for k in panel_keys if k not in panels_hidden], default_order=panel_keys,
        )
        dlg = ArrangeDialog(
            "Arrange metrics",
            "Tick what to show, untick to hide. Drag (or Move up / down) to change the order. "
            "Metrics = rows of Overall and columns of the By\u2026 tables. Saved for next launches; "
            "Reset puts everything back.",
            [("Metrics", metrics_page), ("Tabs", tabs_page), ("Panels", panels_page)],
            self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        visible_tabs = tabs_page.visible()
        if not visible_tabs:
            QMessageBox.warning(self, "Arrange metrics", "Keep at least one metrics tab shown.")
            return
        if not metrics_page.visible():
            QMessageBox.warning(self, "Arrange metrics", "Keep at least one metric shown.")
            return
        self._set_settings_list("metrics/order", metrics_page.order())
        self._set_settings_list(
            "metrics/hidden", [k for k in metrics_page.order() if k not in set(metrics_page.visible())]
        )
        self._set_settings_list("metrics/tab_order", tabs_page.order())
        self._set_settings_list(
            "metrics/tabs_hidden", [n for n in tabs_page.order() if n not in set(visible_tabs)]
        )
        self._set_settings_list(
            "metrics/panels_hidden", [k for k in panel_keys if k not in set(panels_page.visible())]
        )
        self._apply_metrics_layout_widgets()
        if getattr(self, "last_tables", None):
            self._fill_metric_tables(self.last_tables)

    # ------------------------------------------------------------------
    # Results -> Metrics: run details & strategy parameters snapshot
    # ------------------------------------------------------------------
    def _run_parameter_rows(self, backtest_config) -> List[Dict[str, str]]:
        """Everything the run used, grouped by section, taken at Run click."""
        row = results_views.param_row
        rows: List[Dict[str, str]] = []
        cfg = backtest_config
        run = "Run"
        rows.append(row(run, "Strategy", self.pattern_combo.currentText()))
        rows.append(row(run, "Symbol", getattr(cfg, "symbol", "")))
        rows.append(row(run, "Market data", getattr(cfg, "market_data", "")))
        acc_combo = getattr(self, "data_account_combo", None)
        if acc_combo is not None and _qt_widget_valid(acc_combo):
            rows.append(row(run, "Data from account", acc_combo.currentText()))
        rows.append(row(run, "Data folder", getattr(cfg, "data_root", "")))
        tfs = list(getattr(cfg, "timeframes_to_test", []) or [])
        rows.append(row(run, "Timeframes tested", tfs))
        for name, label in (("start_date", "Start date"), ("end_date", "End date")):
            widget = self.field_widgets.get(name)
            text = widget.text().strip() if isinstance(widget, QLineEdit) else ""
            rows.append(row(run, label, f"{text} (included)" if text else "(all data)"))
        if self._time_filter_mode() == "ist":
            rows.append(row(run, "Time filter", "Indian time (IST) window"))
            rows.append(row(run, "IST window", f"{self.ist_time_start_edit.text().strip()} - "
                                                f"{self.ist_time_end_edit.text().strip()}"))
        else:
            sessions = getattr(cfg, "sessions_enabled", None) or []
            rows.append(row(run, "Time filter", "Trading sessions"))
            rows.append(row(run, "Sessions", [results_views.format_value(s) for s in sessions]))
        try:
            from version import __version__ as app_version
        except Exception:
            app_version = ""
        rows.append(row(run, "App version", app_version))

        selected = set(tfs)
        for store in (self.timeframe_widgets, self.custom_timeframe_widgets):
            for tf, tw in store.items():
                rr_edit, sl_edit = tw.get("rr"), tw.get("sl")
                if rr_edit is None or sl_edit is None or not _qt_widget_valid(rr_edit):
                    continue
                folder = str(rr_edit.property("checkFolder") or "")
                if folder not in selected:
                    continue
                rows.append(row("Timeframes", f"{tf} RR multiple", rr_edit.text().strip(), key=f"tf|{folder}|rr"))
                rows.append(row("Timeframes", f"{tf} Max SL ($)", sl_edit.text().strip(), key=f"tf|{folder}|sl"))
                min_edit = tw.get("min_sl")
                if min_edit is not None:
                    rows.append(row("Timeframes", f"{tf} Min SL ($)", min_edit.text().strip(),
                                    key=f"tf|{folder}|min_sl"))

        enabled_ind = set()
        try:
            stack = getattr(cfg, "indicator_stack", None)
            if stack is not None:
                enabled_ind = set(stack.enabled_indicator_ids())
        except Exception:
            enabled_ind = set()
        ind_fields: Dict[str, str] = {}
        ind_labels: Dict[str, str] = {}
        for ind_id, fields in INDICATOR_WIDGET_GROUPS.items():
            for entry in fields:
                name = entry[0] if isinstance(entry, (tuple, list)) else entry
                ind_fields[name] = ind_id
                if isinstance(entry, (tuple, list)) and len(entry) > 1:
                    ind_labels[name] = str(entry[1])
        if ind_fields:
            rows.append(row("Indicators", "Indicators added",
                            sorted(enabled_ind) if enabled_ind else "None"))

        skip = {"symbol", "data_root", "market_data", "start_date", "end_date"}
        tabs = getattr(self, "parameter_tabs", None)
        for name, widget in self.field_widgets.items():
            if name in skip or widget is None or not _qt_widget_valid(widget):
                continue
            if name in ind_fields and ind_fields[name] not in enabled_ind:
                continue
            if not self._field_is_relevant(widget):
                continue
            label_w = self.field_labels.get(name)
            label = label_w.text() if label_w is not None and _qt_widget_valid(label_w) else ""
            label = (label or ind_labels.get(name) or name.replace("_", " ").title()).rstrip(":").strip()
            section = "Parameters"
            idx = self._parameter_tab_index_of(widget)
            if tabs is not None and idx >= 0:
                section = tabs.tabText(idx)
            box = widget.parentWidget()
            while box is not None and not isinstance(box, QGroupBox):
                box = box.parentWidget()
            if box is not None and box.title() and box.title() != section:
                section = f"{section} \u203a {box.title()}"
            if isinstance(widget, QCheckBox):
                value = widget.isChecked()
                if not label or label == name.replace("_", " ").title():
                    label = widget.text() or label
            elif isinstance(widget, QComboBox):
                value = widget.currentText()
            elif isinstance(widget, QLineEdit):
                value = widget.text().strip()
            else:
                continue
            rows.append(row(section, label, value, key=f"field|{name}"))
        return rows

    def _run_summary_rows(self, backtest_config) -> List[List[str]]:
        """Short Live-style summary of what this run tested (shown above the metrics)."""
        cfg = backtest_config
        pattern = self.pattern_combo.currentText()
        preset = ""
        if hasattr(self, "preset_combo"):
            preset = str(self.preset_combo.currentData() or "")
        rows: List[List[str]] = [["Pattern", pattern],
                                 ["Preset", preset or "none (parameter tabs)"]]
        market = results_views.format_value(getattr(cfg, "market_data", ""))
        data = f"{getattr(cfg, 'symbol', '')} \u00b7 {market}"
        acc_combo = getattr(self, "data_account_combo", None)
        if acc_combo is not None and _qt_widget_valid(acc_combo) and acc_combo.currentText():
            data += f" \u00b7 {acc_combo.currentText()}"
        rows.append(["Data", data])
        start = self.field_widgets["start_date"].text().strip()
        end = self.field_widgets["end_date"].text().strip()
        if start or end:
            dates = f"{start or 'first candle'} \u2192 {end or 'last candle'} (both days included)"
        else:
            dates = "all data"
        rows.append(["Dates", dates])
        selected = set(getattr(cfg, "timeframes_to_test", []) or [])
        tf_parts = []
        for store in (self.timeframe_widgets, self.custom_timeframe_widgets):
            for tf, tw in store.items():
                rr_edit, sl_edit = tw.get("rr"), tw.get("sl")
                if rr_edit is None or sl_edit is None or not _qt_widget_valid(rr_edit):
                    continue
                if str(rr_edit.property("checkFolder") or "") in selected:
                    part = f"{tf} RR {rr_edit.text().strip()} / SL ${sl_edit.text().strip()}"
                    min_text = tw["min_sl"].text().strip() if tw.get("min_sl") is not None else ""
                    if _positive_number(min_text):
                        part += f" (min ${min_text})"
                    tf_parts.append(part)
        rows.append(["Timeframes", " \u00b7 ".join(tf_parts) or ", ".join(sorted(selected))])
        if self._time_filter_mode() == "ist":
            rows.append(["Time filter", f"IST {self.ist_time_start_edit.text().strip()}"
                                        f"\u2013{self.ist_time_end_edit.text().strip()}"])
        else:
            sess = [results_views.format_value(s) for s in (getattr(cfg, "sessions_enabled", None) or [])]
            rows.append(["Time filter", "Sessions: " + (", ".join(sess) or "none")])
        inds = ", ".join(sorted(self.added_indicator_ids)) or "none"
        combine = self.field_widgets.get("indicators_combine_mode")
        if inds != "none" and isinstance(combine, QComboBox):
            inds += f" \u00b7 combine {combine.currentText()}"
        rows.append(["Indicators", inds])
        for key, value in self._live_strategy_detail_rows(pattern):
            rows.append([str(key), re.sub(r"<[^>]+>", "", str(value))])
        mode = getattr(cfg, "position_sizing_mode", None)
        mode_v = getattr(mode, "value", str(mode or ""))
        if mode_v == "FIXED_RISK_USD":
            sizing = f"fixed risk ${float(getattr(cfg, 'fixed_risk_usd', 0) or 0):g} per trade"
        elif mode_v == "PERCENT_OF_EQUITY":
            sizing = f"{float(getattr(cfg, 'risk_pct_of_equity', 0) or 0):g}% of equity per trade"
        else:
            sizing = f"{float(getattr(cfg, 'position_size', 0) or 0):g} units per trade"
        capital = float(getattr(cfg, "starting_capital", 0) or 0)
        overlap = "yes" if getattr(cfg, "allow_overlapping_trades", False) else "no"
        rows.append(["Sizing", f"{sizing} \u00b7 capital ${capital:,.0f} \u00b7 overlapping trades {overlap}"])
        return rows

    @staticmethod
    def _summary_from_param_rows(rows: List[Dict[str, str]]) -> List[List[str]]:
        """Summary for runs saved without one: the Run section plus RR / SL per timeframe."""
        out = [[r.get("label", ""), r.get("value", "")] for r in rows if r.get("section") == "Run"]
        tf = [f"{r.get('label', '')} {r.get('value', '')}" for r in rows if r.get("section") == "Timeframes"]
        if tf:
            out.append(["Timeframes RR / SL", " \u00b7 ".join(tf)])
        return out

    def _show_run_parameters(self, rows: Optional[List[Dict[str, str]]],
                             summary: Optional[List[List[str]]] = None) -> None:
        label = getattr(self, "run_params_summary", None)
        if label is None or not _qt_widget_valid(label):
            return
        self._run_parameter_rows_shown = list(rows or [])
        summary = list(summary or []) or self._summary_from_param_rows(self._run_parameter_rows_shown)
        self._run_summary_shown = summary
        self.run_params_all_btn.setEnabled(bool(self._run_parameter_rows_shown))
        if not summary:
            msg = (
                "No parameter summary for these results (made by an older version) \u2014 "
                "run the backtest again to record the parameters tested."
                if getattr(self, "last_output_dir", None) else
                "After a run, a summary of the parameters tested appears here "
                "(same style as the Live strategy card)."
            )
            label.setText(f"<span style='color:#5F6368'>{html_escape(msg)}</span>")
            return
        label.setText(self._html_summary_two_columns(summary))
        QTimer.singleShot(0, self._fit_run_params_box)

    @staticmethod
    def _html_summary_two_columns(summary: List[List[str]]) -> str:
        """Live-card look, two label/value pairs per row; long values take a full row."""
        cells = []
        pending = []
        for key, value in summary:
            if not str(value).strip():
                continue
            item = (html_escape(str(key)), html_escape(str(value)))
            if len(str(value)) > 60:
                if pending:
                    cells.append(pending)
                    pending = []
                cells.append([item, None])
                continue
            pending.append(item)
            if len(pending) == 2:
                cells.append(pending)
                pending = []
        if pending:
            cells.append(pending)
        key_style = ("padding:4px 10px 4px 0;color:#5F6368;font-weight:600;"
                     "vertical-align:top;white-space:nowrap;")
        val_style = "padding:4px 18px 4px 0;color:#202124;vertical-align:top;"
        parts = ['<table cellspacing="0" cellpadding="0" '
                 'style="border-collapse:collapse;width:100%;font-size:12px;">']
        for i, row in enumerate(cells):
            bg = "#F8F9FA" if i % 2 == 0 else "transparent"
            parts.append(f'<tr style="background:{bg};">')
            if len(row) == 2 and row[1] is None:
                k, v = row[0]
                parts.append(f'<td style="{key_style}">{k}</td><td colspan="3" style="{val_style}">{v}</td>')
            else:
                for k, v in row:
                    parts.append(f'<td style="{key_style}">{k}</td><td style="{val_style}">{v}</td>')
                if len(row) == 1:
                    parts.append("<td></td><td></td>")
            parts.append("</tr>")
        parts.append("</table>")
        return "".join(parts)

    def _fit_run_params_box(self) -> None:
        """Open the summary card to its full height (up to 45% of the Metrics tab)."""
        splitter = getattr(self, "metrics_splitter", None)
        label = getattr(self, "run_params_summary", None)
        if splitter is None or label is None or not _qt_widget_valid(splitter):
            return
        total = sum(splitter.sizes())
        if total <= 0:
            return
        width = max(label.width(), 400)
        want = label.heightForWidth(width)
        if want <= 0:
            want = label.sizeHint().height()
        want += 48  # group box title + margins
        top = min(want, int(total * 0.45))
        splitter.setSizes([top, max(total - top, 100)])

    def _fill_run_parameters_table(self, table: QTableWidget, rows: List[Dict[str, str]]) -> None:
        table.clearSpans()
        table.setRowCount(0)
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(["Parameter", "Value", "Parameter", "Value"])
        header_bg = QColor("#E8F0FE")
        r = 0
        for section, items in results_views.group_by_section(rows):
            table.insertRow(r)
            head = QTableWidgetItem(section)
            section_font = head.font()
            section_font.setBold(True)
            head.setFont(section_font)
            head.setBackground(header_bg)
            table.setItem(r, 0, head)
            table.setSpan(r, 0, 1, 4)
            r += 1
            for i in range(0, len(items), 2):
                table.insertRow(r)
                for j, it in enumerate(items[i:i + 2]):
                    name_item = QTableWidgetItem(it.get("label", ""))
                    name_item.setForeground(QColor("#5F6368"))
                    value_item = QTableWidgetItem(it.get("value", ""))
                    value_item.setToolTip(f"{section}: {it.get('label', '')} = {it.get('value', '')}")
                    table.setItem(r, j * 2, name_item)
                    table.setItem(r, j * 2 + 1, value_item)
                r += 1
        table.resizeColumnsToContents()
        for c in range(4):
            if table.columnWidth(c) > 320:
                table.setColumnWidth(c, 320)

    def _show_all_run_parameters_dialog(self) -> None:
        rows = getattr(self, "_run_parameter_rows_shown", None) or []
        if not rows:
            QMessageBox.information(self, "All parameters", "Run a backtest first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("All parameters of this run")
        dlg.resize(980, 640)
        lay = QVBoxLayout(dlg)
        table = QTableWidget(0, 4)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(22)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.ContiguousSelection)
        table.horizontalHeader().setStretchLastSection(True)
        _configure_table_widget_mac(table)
        self._fill_run_parameters_table(table, rows)
        lay.addWidget(table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dlg.reject)
        lay.addWidget(buttons)
        self._run_params_dialog_table = table
        dlg.exec()

    def _fill_table(self, table: QTableWidget, df, color_rows: bool = True) -> None:
        if df is None or df.height == 0:
            table.setRowCount(1)
            table.setColumnCount(1)
            table.setHorizontalHeaderLabels([""])
            table.setItem(0, 0, QTableWidgetItem("No data for this table."))
            return

        metric_set = set(results_views.METRIC_KEYS)
        columns = [c for c in df.columns if c not in metric_set] + self._visible_metric_columns(
            [c for c in df.columns if c in metric_set]
        )
        table.setColumnCount(len(columns))
        table.setHorizontalHeaderLabels([c.replace("_", " ").title() for c in columns])
        table.setRowCount(df.height)

        for i, row in enumerate(df.iter_rows(named=True)):
            row_bg = result_tint_for_row(row) if color_rows else None
            for j, col in enumerate(columns):
                val = row.get(col)
                if isinstance(val, float):
                    text = f"{val:,.3f}" if abs(val) < 1000 else f"{val:,.2f}"
                elif val is None:
                    text = ""
                else:
                    text = str(val)
                table.setItem(i, j, _table_item(text, row_bg))

        table.resizeColumnsToContents()

    def _fill_trade_ledger_table(self, df) -> None:
        self._trade_ledger_full_df = df
        self._refresh_trade_ledger_view()

    @staticmethod
    def _trade_ledger_time_col(df) -> Optional[str]:
        for col in ("exit_time", "entry_time", "exit_time_ist", "entry_time_ist"):
            if col in df.columns:
                return col
        return None

    def _apply_trade_ledger_sort(self, view, sort_key: str):
        """Sort trades for inspection; applied before the display row cap."""
        if view is None or getattr(view, "height", 0) == 0:
            return view
        time_col = self._trade_ledger_time_col(view)
        has_outcome = "outcome" in view.columns
        has_pnl = "pnl_usd" in view.columns

        if sort_key == "oldest" and time_col:
            return view.sort(time_col, descending=False, nulls_last=True)
        if sort_key == "newest" and time_col:
            return view.sort(time_col, descending=True, nulls_last=True)
        if sort_key == "losses_first" and has_outcome:
            import polars as pl
            ranked = view.with_columns(
                pl.when(pl.col("outcome") == "LOSS").then(0)
                .when(pl.col("outcome") == "WIN").then(1)
                .otherwise(2)
                .alias("_sort_rank")
            )
            sort_cols = ["_sort_rank"] + ([time_col] if time_col else [])
            descending = [False] + ([True] if time_col else [])
            ranked = ranked.sort(sort_cols, descending=descending, nulls_last=True)
            return ranked.drop("_sort_rank")
        if sort_key == "wins_first" and has_outcome:
            import polars as pl
            ranked = view.with_columns(
                pl.when(pl.col("outcome") == "WIN").then(0)
                .when(pl.col("outcome") == "LOSS").then(1)
                .otherwise(2)
                .alias("_sort_rank")
            )
            sort_cols = ["_sort_rank"] + ([time_col] if time_col else [])
            descending = [False] + ([True] if time_col else [])
            ranked = ranked.sort(sort_cols, descending=descending, nulls_last=True)
            return ranked.drop("_sort_rank")
        if sort_key == "biggest_loss" and has_pnl:
            return view.sort("pnl_usd", descending=False, nulls_last=True)
        if sort_key == "biggest_win" and has_pnl:
            return view.sort("pnl_usd", descending=True, nulls_last=True)
        if time_col:
            return view.sort(time_col, descending=True, nulls_last=True)
        return view

    def _refresh_trade_ledger_view(self) -> None:
        table = self.trade_ledger_table
        df = self._trade_ledger_full_df
        if df is None or getattr(df, "height", 0) == 0:
            self._trade_ledger_display_df = None
            table.setRowCount(1)
            table.setColumnCount(1)
            table.setHorizontalHeaderLabels([""])
            table.setItem(0, 0, QTableWidgetItem("No trades in this run."))
            if hasattr(self, "trade_ledger_note"):
                self.trade_ledger_note.setText("No trades were generated.")
            return

        model_filter = ""
        if hasattr(self, "trade_exit_model_filter"):
            model_filter = self.trade_exit_model_filter.currentData() or ""
        outcome_filter = "all"
        if hasattr(self, "trade_outcome_filter"):
            outcome_filter = self.trade_outcome_filter.currentData() or "all"
        sort_key = "newest"
        if hasattr(self, "trade_sort_filter"):
            sort_key = self.trade_sort_filter.currentData() or "newest"

        view = df
        if model_filter and "exit_model" in df.columns:
            import polars as pl
            view = view.filter(pl.col("exit_model") == model_filter)
        if outcome_filter in ("WIN", "LOSS") and "outcome" in view.columns:
            import polars as pl
            view = view.filter(pl.col("outcome") == outcome_filter)

        view = self._apply_trade_ledger_sort(view, sort_key)

        total = view.height
        shown = total
        if total > TRADE_LEDGER_DISPLAY_MAX_ROWS:
            view = view.head(TRADE_LEDGER_DISPLAY_MAX_ROWS)
            shown = TRADE_LEDGER_DISPLAY_MAX_ROWS

        filter_bits = []
        if model_filter:
            filter_bits.append(model_filter)
        else:
            filter_bits.append("all exit models")
        if outcome_filter in ("WIN", "LOSS"):
            filter_bits.append(f"{outcome_filter.lower()}s only")
        sort_label = {
            "newest": "newest first",
            "oldest": "oldest first",
            "losses_first": "losses first",
            "wins_first": "wins first",
            "biggest_loss": "biggest loss first",
            "biggest_win": "biggest win first",
        }.get(sort_key, sort_key)
        filter_bits.append(sort_label)

        if shown < total:
            note = (
                f"Showing {shown:,} of {total:,} rows ({', '.join(filter_bits)}). "
                f"Double-click a row to inspect candlesticks."
            )
        else:
            note = (
                f"{total:,} trade rows ({', '.join(filter_bits)}). "
                f"Double-click a row to inspect candlesticks."
            )
        if hasattr(self, "trade_ledger_note"):
            cfg = getattr(self, "last_backtest_config", None)
            if cfg is not None and getattr(cfg, "ist_time_filter_enabled", False):
                clock_note = (
                    f" Filtered by Indian time "
                    f"{getattr(cfg, 'ist_time_start', '')}–{getattr(cfg, 'ist_time_end', '')} IST."
                )
            else:
                clock_note = " Entry Time Ist / Exit Time Ist are Indian clock."
            manifest = getattr(self, "_run_manifest", None) or {}
            data_note = (
                f" Data fingerprint {str(manifest.get('data_fingerprint', ''))[:12]} "
                f"(run {manifest.get('run_name', '')})."
                if manifest else ""
            )
            self.trade_ledger_note.setText(note + clock_note + data_note)

        self._trade_ledger_display_df = view
        prefer = [
            "market", "entry_time_ist", "entry_time", "timeframe", "direction", "session", "outcome", "exit_model",
            "exit_reason", "models_disagree", "signal_time", "entry_order_type", "filled_mid_bar",
            "entry_price", "signal_entry_price", "entry_pullback_pct", "await_limit_fill",
            "stop_loss", "target", "exit_price", "exit_time_ist", "exit_time",
            "bars_held", "pnl_usd", "pattern_variant", "risk_usd", "session_clock",
        ]
        cols = [c for c in prefer if c in view.columns]
        cols += [c for c in view.columns if c not in cols]
        view = view.select(cols)

        table.setColumnCount(len(cols))
        table.setHorizontalHeaderLabels([c.replace("_", " ").title() for c in cols])
        table.setRowCount(view.height)
        for i, row in enumerate(view.iter_rows(named=True)):
            row_bg = result_tint_for_row(row)
            row_fg = result_fg_for_outcome(row)
            for j, col in enumerate(cols):
                val = row.get(col)
                if isinstance(val, float):
                    text = f"{val:,.3f}" if abs(val) < 1000 else f"{val:,.2f}"
                elif val is None:
                    text = ""
                else:
                    text = str(val)
                item = _table_item(text, row_bg, row_fg)
                if j == 0:
                    item.setData(Qt.UserRole, dict(row))
                table.setItem(i, j, item)
        table.resizeColumnsToContents()

    def _inspect_selected_trade(self) -> None:
        table = getattr(self, "trade_ledger_table", None)
        if table is None:
            return
        row = table.currentRow()
        if row < 0:
            QMessageBox.information(
                self, "Select a trade",
                "Click a trade row first, then Inspect — or double-click the row.",
            )
            return
        item = table.item(row, 0)
        trade = item.data(Qt.UserRole) if item is not None else None
        if not isinstance(trade, dict):
            QMessageBox.information(self, "No trade data", "That row has no trade details.")
            return
        cfg = self.last_backtest_config
        if cfg is None:
            QMessageBox.warning(
                self, "No run context",
                "Run a backtest in this session first so the inspector knows the data folder.",
            )
            return
        try:
            # Prefer indicators from the run; if none were saved/enabled, use
            # whatever is currently added on the Indicators tab so overlays still show.
            stack = getattr(cfg, "indicator_stack", None)
            if stack is None or not stack.enabled_indicator_ids():
                stack = self._build_indicator_stack()
            trades_list: List[dict] = []
            for r in range(table.rowCount()):
                cell = table.item(r, 0)
                if cell is None:
                    continue
                payload = cell.data(Qt.UserRole)
                if isinstance(payload, dict):
                    trades_list.append(payload)
            start_idx = 0
            if trades_list:
                for i, t in enumerate(trades_list):
                    if t is trade or t == trade:
                        start_idx = i
                        break
                else:
                    # Fallback: match by current table row among dict rows
                    start_idx = min(max(row, 0), len(trades_list) - 1)
            else:
                trades_list = [trade]
            dialog = TradeInspectDialog(
                self, trade, cfg,
                indicator_stack=stack,
                trades=trades_list,
                trade_index=start_idx,
                ledger_df=getattr(self, "_trade_ledger_full_df", None),
            )
            dialog.exec()
            # Keep table selection in sync with last viewed trade
            last_idx = getattr(dialog, "_trade_index", start_idx)
            if 0 <= last_idx < table.rowCount():
                table.selectRow(last_idx)
                table.setCurrentCell(last_idx, 0)
        except Exception as e:
            QMessageBox.critical(self, "Inspect failed", str(e))
            traceback.print_exc()

    def _fill_overall_vertical(self, df) -> None:
        """Same transpose logic as dashboard.py: metric=row, exit_model=column."""
        table = self.overall_table
        if df is None or df.height == 0:
            table.setRowCount(1)
            table.setColumnCount(1)
            table.setHorizontalHeaderLabels([""])
            table.setItem(0, 0, QTableWidgetItem("No data for this table."))
            return

        exit_models = df["exit_model"].to_list()
        metric_cols = self._visible_metric_columns(
            [c for c in df.columns if c not in results_views.TABLE_ID_COLUMNS]
        )

        table.setColumnCount(1 + len(exit_models))
        table.setHorizontalHeaderLabels(["Metric"] + [m.replace("_", " ").title() for m in exit_models])
        metric_header = QTableWidgetItem("Metric")
        metric_header.setFlags(metric_header.flags() & ~Qt.ItemIsEditable)
        table.setHorizontalHeaderItem(0, metric_header)
        for j, model in enumerate(exit_models):
            col_bg = result_tint_for_exit_model_column(model)
            hdr = QTableWidgetItem(model.replace("_", " ").title())
            hdr.setFlags(hdr.flags() & ~Qt.ItemIsEditable)
            if col_bg is not None:
                hdr.setBackground(col_bg)
            table.setHorizontalHeaderItem(j + 1, hdr)

        table.setRowCount(len(metric_cols))

        rows_by_model = {row["exit_model"]: row for row in df.iter_rows(named=True)}

        for i, metric in enumerate(metric_cols):
            table.setItem(i, 0, _table_item(metric.replace("_", " ").title()))
            for j, model in enumerate(exit_models):
                val = rows_by_model[model].get(metric)
                if isinstance(val, float):
                    text = f"{val:,.3f}" if abs(val) < 1000 else f"{val:,.2f}"
                elif val is None:
                    text = ""
                else:
                    text = str(val)
                col_bg = result_tint_for_exit_model_column(model)
                table.setItem(i, j + 1, _table_item(text, col_bg))

        table.resizeColumnsToContents()

    def _display_metrics(self, tables):
        self._fill_metric_tables(tables)
        self._fill_trade_ledger_table(tables.get("ledger"))
        self._refresh_session_results_legend()
        self._refresh_buy_sell_summary(tables.get("by_direction"))

    def _direction_side_key(self, row: Dict[str, Any]) -> str:
        side = _normalize_result_label(row.get("direction") or row.get("group"))
        return side if side in ("BUY", "SELL") else ""

    def _refresh_buy_sell_summary(self, by_direction_df) -> None:
        """Plain-English verdict: is BUY or SELL driving the wins?"""
        if not hasattr(self, "buy_sell_summary"):
            return
        if by_direction_df is None or getattr(by_direction_df, "height", 0) == 0:
            self.buy_sell_summary.setText(
                "<b>BUY vs SELL:</b> no direction breakdown for this run."
            )
            return

        # Prefer worst_case (live-relevant); fall back to whatever is present
        models = []
        if "exit_model" in by_direction_df.columns:
            models = by_direction_df["exit_model"].unique().to_list()
        prefer = ["worst_case", "candle_bias", "best_case"]
        model = next((m for m in prefer if m in models), models[0] if models else None)

        rows = [
            r for r in by_direction_df.iter_rows(named=True)
            if (model is None or r.get("exit_model") == model)
            and self._direction_side_key(r) in ("BUY", "SELL")
        ]
        by_side = {self._direction_side_key(r): r for r in rows}
        buy = by_side.get("BUY")
        sell = by_side.get("SELL")

        def _f(row, key, default=0.0):
            if not row:
                return default
            v = row.get(key)
            return float(v) if v is not None else default

        def _i(row, key, default=0):
            if not row:
                return default
            v = row.get(key)
            try:
                return int(v)
            except (TypeError, ValueError):
                return default

        buy_pnl = _f(buy, "net_pnl")
        sell_pnl = _f(sell, "net_pnl")
        buy_wr = _f(buy, "win_rate_pct")
        sell_wr = _f(sell, "win_rate_pct")
        buy_n = _i(buy, "total_trades")
        sell_n = _i(sell, "total_trades")
        buy_wins = _i(buy, "wins")
        sell_wins = _i(sell, "wins")
        buy_pf = _f(buy, "profit_factor")
        sell_pf = _f(sell, "profit_factor")

        # Who is driving performance?
        if buy is None and sell is None:
            self.buy_sell_summary.setText("<b>BUY vs SELL:</b> no BUY/SELL rows found.")
            return
        if buy is None:
            verdict = "Only <b>SELL</b> trades in this run."
            winner = "SELL"
        elif sell is None:
            verdict = "Only <b>BUY</b> trades in this run."
            winner = "BUY"
        elif abs(buy_pnl - sell_pnl) < 1e-9:
            verdict = "BUY and SELL contributed about the <b>same Net PnL</b>."
            winner = "TIE"
        elif buy_pnl > sell_pnl:
            gap = buy_pnl - sell_pnl
            verdict = (
                f"<b>BUY is driving the results</b> — higher Net PnL by "
                f"<b>${gap:,.2f}</b> vs SELL."
            )
            winner = "BUY"
        else:
            gap = sell_pnl - buy_pnl
            verdict = (
                f"<b>SELL is driving the results</b> — higher Net PnL by "
                f"<b>${gap:,.2f}</b> vs BUY."
            )
            winner = "SELL"

        wr_note = ""
        if buy is not None and sell is not None and abs(buy_wr - sell_wr) >= 0.5:
            better_wr = "BUY" if buy_wr > sell_wr else "SELL"
            wr_note = (
                f" Win rate edge: <b>{better_wr}</b> "
                f"({max(buy_wr, sell_wr):.1f}% vs {min(buy_wr, sell_wr):.1f}%)."
            )

        model_label = (model or "all").replace("_", " ")
        html = (
            f"<b>BUY vs SELL summary</b> "
            f"<span style='color:#5f6368;'>({model_label})</span><br>"
            f"{verdict}{wr_note}<br><br>"
            f"<span style='background-color:#D7F5DD; padding:4px 10px; border-radius:4px;'>"
            f"<b>BUY</b> — {buy_n} trades · {buy_wins} wins · WR {buy_wr:.1f}% · "
            f"Net ${buy_pnl:,.2f} · PF {buy_pf:.2f}</span>"
            f"&nbsp;&nbsp;"
            f"<span style='background-color:#FADBD8; padding:4px 10px; border-radius:4px;'>"
            f"<b>SELL</b> — {sell_n} trades · {sell_wins} wins · WR {sell_wr:.1f}% · "
            f"Net ${sell_pnl:,.2f} · PF {sell_pf:.2f}</span>"
        )
        self.buy_sell_summary.setText(html)

        if hasattr(self, "buy_sell_direction_note"):
            if winner == "BUY":
                tip = "Quick read: <b>BUY</b> side is the stronger contributor on Net PnL."
            elif winner == "SELL":
                tip = "Quick read: <b>SELL</b> side is the stronger contributor on Net PnL."
            elif winner == "TIE":
                tip = "Quick read: BUY and SELL are roughly even on Net PnL."
            else:
                tip = "Full BUY / SELL breakdown by exit model below."
            self.buy_sell_direction_note.setText(
                tip + " Open this tab for every metric row."
            )

    def _refresh_session_results_legend(self) -> None:
        if not hasattr(self, "results_color_legend"):
            return
        cfg = getattr(self, "last_backtest_config", None)
        ist_on = bool(getattr(cfg, "ist_time_filter_enabled", False)) if cfg else False
        if ist_on and cfg is not None:
            filter_txt = (
                f"<b>Filter:</b> Indian time "
                f"{getattr(cfg, 'ist_time_start', '?')}–{getattr(cfg, 'ist_time_end', '?')} IST. "
                "By Session below is still Asian/London/US on broker clock for breakdown."
            )
        else:
            enabled = getattr(cfg, "sessions_enabled", None) if cfg else None
            if enabled and set(enabled) != set(sessions.SESSION_ORDER):
                filter_txt = f"<b>Filter:</b> sessions {', '.join(enabled)} (broker clock)."
            else:
                filter_txt = "<b>Filter:</b> all sessions (broker clock)."
        self.results_color_legend.setText(
            'Color key: '
            '<span style="background-color:#D7F5DD; padding:2px 10px; border-radius:4px;">BUY</span> '
            '<span style="background-color:#FADBD8; padding:2px 10px; border-radius:4px;">SELL</span> '
            '<span style="background-color:#D2E3FC; padding:2px 10px; border-radius:4px;">Candle bias</span>'
            '<br>Trade count: <b>Total Trades</b> is WIN + LOSS only. '
            'Overlap skips are <b>Skipped Overlap</b> (not in Total Trades). '
            'Taken setups = Total Trades + Skipped Overlap + Still Open. '
            'By Timeframe lists each TF three times (best / candle-bias / worst) — do not add those rows. '
            '30m often has more skips than 1h because signals are denser while a trade is still open.'
            f'<br>{filter_txt} '
            'Trades tab shows <b>Entry Time Ist</b> / <b>Exit Time Ist</b>. '
            'Session <b>Net PnL / wins / losses</b> sum to Overall; session Max DD and Return % are '
            '<b>as if that session alone</b> (not additive across sessions).'
            + RESULTS_MAX_SL_NOTE
        )

    def _clear_vbox(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    def _add_chart_card(self, layout: QVBoxLayout, path: str, title: str, width: int = 720) -> None:
        card = QFrame()
        card.setObjectName("candleCard")
        card_layout = QVBoxLayout(card)
        name_label = QLabel(f"{title}  (click image to zoom)")
        name_label.setStyleSheet("font-weight: 600;")
        card_layout.addWidget(name_label)
        pixmap = QPixmap(path)
        if not pixmap.isNull():
            scaled = pixmap.scaledToWidth(max(280, int(width)), Qt.SmoothTransformation)
            img_label = ClickableImageLabel(path, title, self)
            img_label.setPixmap(scaled)
            img_label.setCursor(Qt.PointingHandCursor)
            img_label.setToolTip("Click to open full-size zoom window")
            img_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            card_layout.addWidget(img_label)
        else:
            card_layout.addWidget(QLabel(f"(could not load {os.path.basename(path)})"))
        layout.addWidget(card)

    def _chart_gallery_title(self, fname: str) -> str:
        if fname in CHART_GALLERY_TITLE:
            return CHART_GALLERY_TITLE[fname]
        return fname.replace("_", " ").replace(".png", "")

    def _load_chart_gallery_prefs(self) -> Tuple[List[str], Set[str]]:
        """Return (ordered filenames, hidden set)."""
        order: List[str] = []
        hidden: Set[str] = set()
        try:
            raw_order = str(self._settings.value("charts/gallery_order", "") or "").strip()
            raw_hidden = str(self._settings.value("charts/gallery_hidden", "") or "").strip()
        except Exception:
            raw_order, raw_hidden = "", ""
        if raw_order:
            order = [p.strip() for p in raw_order.split(",") if p.strip().endswith(".png")]
        if raw_hidden:
            hidden = {p.strip() for p in raw_hidden.split(",") if p.strip().endswith(".png")}
        # Seed with known defaults if nothing saved
        if not order:
            order = list(CHART_GALLERY_KEYS)
            hidden = set(CHART_GALLERY_KEYS) - set(CHART_GALLERY_DEFAULT_VISIBLE)
        else:
            # Append any new known charts not in saved order
            for key in CHART_GALLERY_KEYS:
                if key not in order:
                    order.append(key)
        return order, hidden

    def _save_chart_gallery_prefs(self, order: List[str], hidden: Set[str]) -> None:
        clean_order = [f for f in order if f.endswith(".png")]
        # Dedupe preserve order
        seen = set()
        deduped = []
        for f in clean_order:
            if f not in seen:
                seen.add(f)
                deduped.append(f)
        try:
            self._settings.setValue("charts/gallery_order", ",".join(deduped))
            self._settings.setValue(
                "charts/gallery_hidden",
                ",".join(sorted(h for h in hidden if h.endswith(".png"))),
            )
        except Exception:
            pass

    def _ordered_visible_chart_files(self, png_files: List[str]) -> List[str]:
        available = set(png_files)
        order, hidden = self._load_chart_gallery_prefs()
        # Prefer saved order for files that exist
        ordered = [f for f in order if f in available and f not in hidden]
        # New/unknown PNGs (not in catalog) appear at end, visible by default
        extras = sorted(f for f in png_files if f not in order and f not in hidden)
        # Known files in catalog but not yet in order list already handled;
        # files that are in order but were skipped as hidden stay hidden.
        # Also include available files that are known, not hidden, but somehow missed:
        for f in png_files:
            if f not in ordered and f not in hidden and f not in extras:
                # Was in available, in order but filtered? Already handled.
                # Was not in order and not in extras because... shouldn't happen
                if f not in order:
                    extras.append(f)
        return ordered + extras

    def _on_arrange_charts_clicked(self):
        order, hidden = self._load_chart_gallery_prefs()
        # Merge any PNGs from last run so client can toggle them too
        plot_files: List[str] = []
        plots_dir = getattr(self, "last_plots_dir", None)
        if plots_dir and os.path.isdir(plots_dir):
            try:
                plot_files = sorted(f for f in os.listdir(plots_dir) if f.endswith(".png"))
            except OSError:
                plot_files = []
        for f in plot_files:
            if f not in order:
                order.append(f)

        dlg = QDialog(self)
        dlg.setWindowTitle("Arrange charts")
        dlg.setMinimumSize(420, 480)
        layout = QVBoxLayout(dlg)
        tip = QLabel(
            "Check charts to show. Use ↑ ↓ to set order "
            "(equity charts first is recommended). Saved across launches."
        )
        tip.setWordWrap(True)
        tip.setObjectName("sectionHint")
        layout.addWidget(tip)
        list_w = QListWidget()
        for fname in order:
            title = self._chart_gallery_title(fname)
            item = QListWidgetItem(f"{title}  ({fname})")
            item.setData(Qt.UserRole, fname)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            item.setCheckState(Qt.Unchecked if fname in hidden else Qt.Checked)
            list_w.addItem(item)
        layout.addWidget(list_w, 1)

        move_row = QHBoxLayout()
        up_btn = QPushButton("↑ Move up")
        up_btn.setObjectName("secondaryButton")
        down_btn = QPushButton("↓ Move down")
        down_btn.setObjectName("secondaryButton")
        reset_btn = QPushButton("Reset defaults")
        reset_btn.setObjectName("secondaryButton")

        def _move(delta: int):
            row = list_w.currentRow()
            if row < 0:
                return
            new_row = row + delta
            if new_row < 0 or new_row >= list_w.count():
                return
            item = list_w.takeItem(row)
            list_w.insertItem(new_row, item)
            list_w.setCurrentRow(new_row)

        def _reset():
            list_w.clear()
            defaults_hidden = set(CHART_GALLERY_KEYS) - set(CHART_GALLERY_DEFAULT_VISIBLE)
            for fname in CHART_GALLERY_KEYS:
                title = self._chart_gallery_title(fname)
                item = QListWidgetItem(f"{title}  ({fname})")
                item.setData(Qt.UserRole, fname)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
                item.setCheckState(
                    Qt.Unchecked if fname in defaults_hidden else Qt.Checked
                )
                list_w.addItem(item)
            for fname in plot_files:
                if fname in CHART_GALLERY_KEYS:
                    continue
                title = self._chart_gallery_title(fname)
                item = QListWidgetItem(f"{title}  ({fname})")
                item.setData(Qt.UserRole, fname)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
                item.setCheckState(Qt.Checked)
                list_w.addItem(item)

        up_btn.clicked.connect(lambda: _move(-1))
        down_btn.clicked.connect(lambda: _move(1))
        reset_btn.clicked.connect(_reset)
        move_row.addWidget(up_btn)
        move_row.addWidget(down_btn)
        move_row.addWidget(reset_btn)
        move_row.addStretch()
        layout.addLayout(move_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        if dlg.exec() != QDialog.Accepted:
            return

        new_order: List[str] = []
        new_hidden: set = set()
        for i in range(list_w.count()):
            it = list_w.item(i)
            fname = str(it.data(Qt.UserRole) or "")
            if not fname:
                continue
            new_order.append(fname)
            if it.checkState() != Qt.Checked:
                new_hidden.add(fname)
        self._save_chart_gallery_prefs(new_order, new_hidden)
        if self.last_plots_dir:
            self._display_charts(self.last_plots_dir)

    def _display_charts(self, plots_dir: str):
        self._clear_vbox(self.charts_layout)
        if hasattr(self, "equity_chart_layout"):
            self._clear_vbox(self.equity_chart_layout)
        if hasattr(self, "price_chart_layout"):
            self._clear_vbox(self.price_chart_layout)

        if not os.path.isdir(plots_dir):
            msg = QLabel("No charts were generated.")
            self.charts_layout.addWidget(msg)
            if hasattr(self, "equity_chart_layout"):
                self.equity_chart_layout.addWidget(QLabel("No equity chart yet — run a backtest."))
                self.equity_chart_layout.addStretch()
            if hasattr(self, "price_chart_layout"):
                self.price_chart_layout.addWidget(QLabel("No price chart yet — run a backtest."))
                self.price_chart_layout.addStretch()
            if hasattr(self, "charts_visible_count_label"):
                self.charts_visible_count_label.setText("")
            return

        png_files = sorted(f for f in os.listdir(plots_dir) if f.endswith(".png"))
        if not png_files:
            self.charts_layout.addWidget(QLabel("No charts were generated."))
            if hasattr(self, "equity_chart_layout"):
                self.equity_chart_layout.addWidget(
                    QLabel("Equity charts missing — re-run the backtest.")
                )
                self.equity_chart_layout.addStretch()
            if hasattr(self, "price_chart_layout"):
                self.price_chart_layout.addWidget(
                    QLabel("Price chart missing — re-run the backtest.")
                )
                self.price_chart_layout.addStretch()
            if hasattr(self, "charts_visible_count_label"):
                self.charts_visible_count_label.setText("0 charts")
            return

        # Side-by-side: main equity curve + clean price line (dedicated tab)
        equity_names = (
            "equity_curves_all_models.png",
            "equity_with_regression.png",
        )
        price_names = ("price_line_with_trades.png",)
        col_width = 560

        for fname in equity_names:
            path = os.path.join(plots_dir, fname)
            if os.path.isfile(path) and hasattr(self, "equity_chart_layout"):
                self._add_chart_card(
                    self.equity_chart_layout, path,
                    self._chart_gallery_title(fname),
                    width=col_width,
                )
        if hasattr(self, "equity_chart_layout"):
            if self.equity_chart_layout.count() == 0:
                self.equity_chart_layout.addWidget(
                    QLabel("Equity charts missing — re-run the backtest.")
                )
            self.equity_chart_layout.addStretch()

        for fname in price_names:
            path = os.path.join(plots_dir, fname)
            if os.path.isfile(path) and hasattr(self, "price_chart_layout"):
                self._add_chart_card(
                    self.price_chart_layout, path,
                    self._chart_gallery_title(fname),
                    width=col_width,
                )
        if hasattr(self, "price_chart_layout"):
            if self.price_chart_layout.count() == 0:
                self.price_chart_layout.addWidget(
                    QLabel("Price chart missing — re-run the backtest.")
                )
            self.price_chart_layout.addStretch()

        # Gallery: user order + visibility (equity first by default)
        ordered = self._ordered_visible_chart_files(png_files)
        for fname in ordered:
            path = os.path.join(plots_dir, fname)
            self._add_chart_card(
                self.charts_layout, path, self._chart_gallery_title(fname),
            )

        if not ordered:
            self.charts_layout.addWidget(
                QLabel("All charts are hidden — click Arrange charts… to show some.")
            )
        self.charts_layout.addStretch()
        if hasattr(self, "charts_visible_count_label") and _qt_widget_valid(
            self.charts_visible_count_label
        ):
            self.charts_visible_count_label.setText(
                f"{len(ordered)} / {len(png_files)} shown"
            )

    def open_zoomed_chart(self, path: str, title: str):
        if not path or not os.path.isfile(path):
            QMessageBox.information(self, "Chart missing", f"Could not find:\n{path}")
            return
        pixmap = QPixmap(path)
        if pixmap.isNull():
            QMessageBox.information(self, "Chart missing", f"Could not load image:\n{path}")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(title or "Chart zoom")
        dialog.setModal(True)
        layout = QVBoxLayout(dialog)

        hint = QLabel("Scroll to pan. Close when done.")
        hint.setObjectName("sectionHint")
        layout.addWidget(hint)

        scroll = QScrollArea()
        # False = keep full image size so scrollbars actually pan/zoom-pan
        scroll.setWidgetResizable(False)
        label = QLabel()
        screen = QApplication.primaryScreen().availableGeometry()
        max_w = int(screen.width() * 1.6)
        max_h = int(screen.height() * 1.6)
        if pixmap.width() > max_w or pixmap.height() > max_h:
            pixmap = pixmap.scaled(max_w, max_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        label.setPixmap(pixmap)
        label.setAlignment(Qt.AlignCenter)
        label.setMinimumSize(pixmap.size())
        scroll.setWidget(label)
        layout.addWidget(scroll, 1)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.accept)
        layout.addWidget(close_btn)

        dialog.resize(
            min(max(pixmap.width() + 80, 720), int(screen.width() * 0.92)),
            min(max(pixmap.height() + 120, 480), int(screen.height() * 0.92)),
        )
        dialog.exec()

    # ------------------------------------------------------------------
    # FOLDER SHORTCUTS + PRESETS + RUN EXPORT / COMPARE
    # ------------------------------------------------------------------
    def _open_output_folder(self):
        self._open_folder(self.last_output_dir)

    def _open_plots_folder(self):
        self._open_folder(self.last_plots_dir)

    def _open_trade_ledger_csv(self):
        path = self.last_trade_ledger_path
        if not path or not os.path.isfile(path):
            QMessageBox.information(
                self, "No Ledger Yet",
                "Run a backtest first, or open the output folder and find trade_ledger.csv.",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _export_last_run_metrics_excel(self):
        if not self.last_tables:
            QMessageBox.information(self, "No Run Yet", "Run a backtest first.")
            return
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill
        except ImportError:
            QMessageBox.critical(
                self, "Missing Package",
                "Install openpyxl: pip install openpyxl",
            )
            return

        os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(DEFAULT_OUTPUT_DIR, f"last_run_metrics_{stamp}.xlsx")
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="34A853")

        def write_polars_sheet(title: str, df):
            sheet = wb.create_sheet(title[:31])
            if df is None or getattr(df, "height", 0) == 0:
                sheet["A1"] = "(no data)"
                return
            headers = list(df.columns)
            sheet.append(headers)
            for cell in sheet[1]:
                cell.font = header_font
                cell.fill = header_fill
            for row in df.iter_rows():
                sheet.append(list(row))

        params_rows = getattr(self, "_run_parameter_rows_shown", None) or []
        if params_rows:
            sheet = wb.create_sheet("parameters")
            sheet.append(["Section", "Parameter", "Value"])
            for cell in sheet[1]:
                cell.font = header_font
                cell.fill = header_fill
            for key, value in getattr(self, "_run_summary_shown", None) or []:
                sheet.append(["Summary", key, value])
            for r in params_rows:
                sheet.append([r.get("section", ""), r.get("label", ""), r.get("value", "")])
        write_polars_sheet("overall", self.last_tables.get("overall"))
        write_polars_sheet("by_timeframe", self.last_tables.get("by_timeframe"))
        write_polars_sheet("by_direction", self.last_tables.get("by_direction"))
        write_polars_sheet("by_session", self.last_tables.get("by_session"))
        write_polars_sheet("by_year", self.last_tables.get("by_year"))
        write_polars_sheet("by_month", self.last_tables.get("by_month"))
        ledger = self.last_tables.get("ledger")
        if ledger is not None and ledger.height > 0:
            cap = min(ledger.height, TRADE_LEDGER_DISPLAY_MAX_ROWS)
            write_polars_sheet("trades_sample", ledger.head(cap))

        if not wb.sheetnames:
            wb.create_sheet("empty")

        try:
            wb.save(path)
        except OSError as e:
            QMessageBox.critical(self, "Export Failed", str(e))
            return
        self._set_app_status(f"Metrics exported: {path}")
        QMessageBox.information(self, "Export Complete", f"Saved to:\n{path}")

    # ------------------------------------------------------------------
    # Results -> Compare: chosen metrics, exit model(s), parameter differences
    # ------------------------------------------------------------------
    def _compare_metric_keys(self) -> List[str]:
        all_keys = results_views.DB_METRIC_KEYS
        order = self._settings_list("compare/metric_order") or results_views.COMPARE_DEFAULT_METRICS
        shown = self._settings_list("compare/metrics") or results_views.COMPARE_DEFAULT_METRICS
        keys = [k for k in results_views.ordered_visible(all_keys, order) if k in set(shown)]
        return keys or list(results_views.COMPARE_DEFAULT_METRICS)

    def _on_compare_metrics_clicked(self) -> None:
        all_keys = results_views.DB_METRIC_KEYS
        order = results_views.full_order(
            all_keys, self._settings_list("compare/metric_order") or results_views.COMPARE_DEFAULT_METRICS
        )
        page = ArrangeList(
            results_views.DB_METRIC_LABELS, order, self._compare_metric_keys(),
            default_order=results_views.full_order(all_keys, results_views.COMPARE_DEFAULT_METRICS),
            default_visible=results_views.COMPARE_DEFAULT_METRICS, searchable=True,
        )
        dlg = ArrangeDialog(
            "Compare metrics",
            "Tick the values to compare, drag (or Move up / down) to set their order. "
            "Used by the Overall and By session tables. Saved for next launches.",
            [("Metrics", page)], self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        if not page.visible():
            QMessageBox.warning(self, "Compare metrics", "Keep at least one metric ticked.")
            return
        self._set_settings_list("compare/metric_order", page.order())
        self._set_settings_list("compare/metrics", page.visible())
        self._on_compare_options_changed()

    def _on_compare_options_changed(self, *_args) -> None:
        combo = getattr(self, "compare_model_combo", None)
        if combo is not None:
            try:
                self._settings.setValue("compare/exit_model", combo.currentData())
            except Exception:
                pass
        if getattr(self, "_compare_last_ids", None):
            self._run_history_compare(silent=True)

    def _compare_param_rows(self, sid: int, *, saved_settings_only: bool = False) -> List[Dict[str, str]]:
        """Saved parameter snapshot, or the saved History settings for runs made before it."""
        row = next((r for r in (getattr(self, "_history_rows_all", None) or [])
                    if r.get("StrategyID") == sid), None)
        if row is None and self.run_db is not None:
            row = next((r for r in self.run_db.fetch_run_history() if r.get("StrategyID") == sid), None)
        if row is None:
            return []
        params = [] if saved_settings_only else results_views.rows_from_json(row.get("ParamsJson"))
        if params:
            return params
        metric_keys = {"NetProfitWC", "WinRateWC", "ProfitFactorWC", "TotalTradesWC",
                       "MaxDrawdownWC", "TotalReturnWC", "BestSessionWC", "OutputDir", "Notes",
                       "StrategyID", "CreatedAt"}
        return [
            results_views.param_row("Saved settings", header,
                                    self._format_history_cell(key, row), key=f"master|{key}")
            for key, header, _d in HISTORY_COLUMN_DEFS if key not in metric_keys
        ]

    def _run_history_compare(self, *_args, silent: bool = False):
        if self.run_db is None:
            if not silent:
                QMessageBox.information(self, "Not Available", "Run history database is not open.")
            return
        id_a = self.compare_combo_a.currentData()
        id_b = self.compare_combo_b.currentData()
        if silent and getattr(self, "_compare_last_ids", None):
            id_a, id_b = self._compare_last_ids
        if not id_a or not id_b:
            if not silent:
                QMessageBox.warning(self, "Select Runs", "Choose Run A and Run B from the dropdowns.")
            return
        if id_a == id_b:
            if not silent:
                QMessageBox.warning(self, "Same Run", "Pick two different strategy IDs to compare.")
            return
        try:
            rows_a = {r["ExitModel"]: r for r in self.run_db.fetch_backtest_results(int(id_a))}
            rows_b = {r["ExitModel"]: r for r in self.run_db.fetch_backtest_results(int(id_b))}
        except Exception as e:
            if not silent:
                QMessageBox.critical(self, "Compare Failed", str(e))
            return
        if not rows_a and not rows_b:
            if not silent:
                QMessageBox.information(self, "No Data", "No stored results for those strategy IDs.")
            return
        self._compare_last_ids = (id_a, id_b)

        metrics = self._compare_metric_keys()
        choice = str(self.compare_model_combo.currentData() or "worst_case")
        model_names = {"worst_case": "Worst", "candle_bias": "Bias", "best_case": "Best"}
        models = ["worst_case", "candle_bias", "best_case"] if choice == "all" else [choice]

        table = self.compare_results_table
        headers = ["Metric"]
        for m in models:
            tag = f" ({model_names.get(m, m)})" if len(models) > 1 else ""
            headers += [f"Run A #{id_a}{tag}", f"Run B #{id_b}{tag}", f"B \u2212 A{tag}"]
        table.clearSpans()
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setRowCount(len(metrics))
        diff_bg = QColor("#F1F3F4")
        for i, key in enumerate(metrics):
            table.setItem(i, 0, _table_item(results_views.DB_METRIC_LABEL.get(key, key)))
            for n, m in enumerate(models):
                ra, rb = rows_a.get(m, {}), rows_b.get(m, {})
                row_bg = result_tint_for_row({"exit_model": m})
                col = 1 + n * 3
                a_value = (results_views.format_metric(key, ra.get(key)) if m in rows_a else "Unavailable")
                b_value = (results_views.format_metric(key, rb.get(key)) if m in rows_b else "Unavailable")
                table.setItem(i, col, _table_item(a_value, row_bg))
                table.setItem(i, col + 1, _table_item(b_value, row_bg))
                table.setItem(i, col + 2, _table_item(
                    results_views.difference(key, ra.get(key), rb.get(key)), diff_bg))
        table.resizeColumnsToContents()
        self.compare_results_box.setTitle(
            f"Overall \u2014 {', '.join(model_names.get(m, m) for m in models)} case"
            + ("s" if len(models) > 1 else "")
        )

        session_model = models[0]
        try:
            sess_a = {r["GroupName"]: r
                      for r in self.run_db.fetch_metrics_breakdown(int(id_a), "session", session_model)}
            sess_b = {r["GroupName"]: r
                      for r in self.run_db.fetch_metrics_breakdown(int(id_b), "session", session_model)}
        except Exception:
            sess_a, sess_b = {}, {}
        sess_rows = [s for s in sessions.SESSION_ORDER if s in sess_a or s in sess_b]
        sess_rows += sorted(s for s in set(sess_a) | set(sess_b) if s not in sess_rows)
        if not sess_rows:
            sess_rows = list(sessions.SESSION_ORDER)
        stable = self.compare_session_table
        sess_headers = ["Session"]
        for key in metrics:
            label = results_views.DB_METRIC_LABEL.get(key, key)
            sess_headers += [f"{label} A", f"{label} B"]
        stable.setColumnCount(len(sess_headers))
        stable.setHorizontalHeaderLabels(sess_headers)
        stable.setRowCount(len(sess_rows))
        for i, sess in enumerate(sess_rows):
            ra, rb = sess_a.get(sess, {}), sess_b.get(sess, {})
            stable.setItem(i, 0, _table_item(sess))
            for n, key in enumerate(metrics):
                a_value = results_views.format_metric(key, ra.get(key)) if sess in sess_a else "Unavailable"
                b_value = results_views.format_metric(key, rb.get(key)) if sess in sess_b else "Unavailable"
                stable.setItem(i, 1 + n * 2, _table_item(a_value))
                stable.setItem(i, 2 + n * 2, _table_item(b_value))
        stable.resizeColumnsToContents()
        self.compare_session_box.setTitle(
            f"By session \u2014 {model_names.get(session_model, session_model)} case"
        )

        self._fill_compare_params(int(id_a), int(id_b))

        if hasattr(self, "results_tabs") and not silent:
            for idx in range(self.results_tabs.count()):
                if self.results_tabs.tabText(idx) == "Compare":
                    self.results_tabs.setCurrentIndex(idx)
                    break

    def _fill_compare_params(self, id_a: int, id_b: int) -> None:
        table = self.compare_params_table
        try:
            rows_a, rows_b = self._compare_param_rows(id_a), self._compare_param_rows(id_b)
            master_a = all(r.get("key", "").startswith("master|") for r in rows_a)
            master_b = all(r.get("key", "").startswith("master|") for r in rows_b)
            note = ""
            if master_a or master_b:
                older = [f"#{i}" for i, m in ((id_a, master_a), (id_b, master_b)) if m]
                note = (f" (run {' and '.join(older)} was made before full parameter snapshots; "
                        "comparing the settings saved in history)")
            if master_a != master_b:
                rows_a = self._compare_param_rows(id_a, saved_settings_only=True)
                rows_b = self._compare_param_rows(id_b, saved_settings_only=True)
            diff = results_views.parameter_diff_rows(rows_a, rows_b)
        except Exception as e:
            print(f"Compare parameters failed: {e}")
            diff, note = [], ""
        only_diff = self.compare_only_diff_check.isChecked()
        shown = [d for d in diff if d["differs"] or not only_diff]
        n_diff = sum(1 for d in diff if d["differs"])
        self.compare_params_box.setTitle(
            (f"Parameters \u2014 {n_diff} of {len(diff)} differ" + note) if diff else "Parameters"
        )
        table.clearSpans()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(["Section", "Parameter", f"Run A #{id_a}", f"Run B #{id_b}"])
        table.setRowCount(len(shown))
        highlight = QColor("#FEF7E0")
        for i, d in enumerate(shown):
            bg = highlight if d["differs"] else None
            for j, text in enumerate((d["section"], d["label"], d["a"], d["b"])):
                item = _table_item(text, bg)
                if d["differs"]:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                table.setItem(i, j, item)
        table.resizeColumnsToContents()

    def _preset_path(self, filename: str) -> str:
        return os.path.join(PRESETS_DIR, filename)

    def _ensure_example_presets(self) -> None:
        """Copy template example presets into presets/ if missing (client-ready)."""
        os.makedirs(PRESETS_DIR, exist_ok=True)
        template_dir = os.path.join(APP_DIR, "template")
        examples = (
            "preset_example_hammer_green_buy_red_sell.json",
            "preset_example_hammer_with_candles.json",
            "preset_example_hammer_with_candle_35.json",
        )
        for name in examples:
            src = os.path.join(template_dir, name)
            dst = os.path.join(PRESETS_DIR, name)
            if os.path.isfile(src) and not os.path.isfile(dst):
                try:
                    import shutil
                    shutil.copy2(src, dst)
                except OSError:
                    pass

    def _refresh_preset_combo(self, keep_selection: bool = False):
        if not hasattr(self, "preset_combo"):
            return
        self._ensure_example_presets()
        os.makedirs(PRESETS_DIR, exist_ok=True)
        current = self.preset_combo.currentData() if keep_selection else ""
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem("Not using a saved preset", "")
        for name in sorted(f for f in os.listdir(PRESETS_DIR) if f.endswith(".json")):
            label = name[:-5].replace("_", " ")
            # Prefer display_name from JSON when present
            path = self._preset_path(name)
            try:
                with open(path, encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict) and meta.get("display_name"):
                    label = str(meta["display_name"])
            except (OSError, json.JSONDecodeError, TypeError):
                pass
            self.preset_combo.addItem(label, name)
        if keep_selection and current:
            idx = self.preset_combo.findData(current)
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
            else:
                self.preset_combo.setCurrentIndex(0)
        else:
            self.preset_combo.setCurrentIndex(0)
        self.preset_combo.blockSignals(False)

    def _collect_preset_trade_rules(self, pattern: str) -> Dict[str, Any]:
        """Human-readable rules stored in every preset JSON for client review."""
        if pattern == "Doji":
            cfg = self._build_doji_strategy_config()
            return {
                "pattern": "Doji",
                "direction_mode": getattr(cfg.doji_direction_mode, "value", str(cfg.doji_direction_mode)),
                "doji_style": getattr(cfg.doji_style, "value", str(cfg.doji_style)),
                "green_doji": getattr(cfg.green_direction, "value", "BUY"),
                "red_doji": getattr(cfg.red_direction, "value", "SELL"),
                "note": "Doji uses doji_direction_mode — not hammer green/red tabs unless mode is CANDLE_COLOR.",
            }
        if hammer_context_logic.is_context_pattern_label(pattern):
            cfg = self._build_hammer_context_strategy_config()
            buy = cfg.buy_hammer_ratios
            sell = cfg.sell_hammer_ratios
            stack = self._build_indicator_stack()
            inds = stack.enabled_indicator_ids()
            return {
                "pattern": pattern,
                "lookback_candles": cfg.lookback_candles,
                "enable_buy": cfg.enable_buy,
                "enable_sell": cfg.enable_sell,
                "buy_require_wick": cfg.buy_require_wick,
                "sell_require_wick": cfg.sell_require_wick,
                "buy_min_lower_wick_enabled": cfg.buy_min_lower_wick_enabled,
                "buy_min_lower_wick_pct": cfg.buy_min_lower_wick_pct,
                "sell_min_upper_wick_enabled": cfg.sell_min_upper_wick_enabled,
                "sell_min_upper_wick_pct": cfg.sell_min_upper_wick_pct,
                "entry_pullback_pct": cfg.entry_pullback_pct,
                "context": hammer_context_logic.custom.manifest_label(
                    hammer_context_logic.custom.manifest_block(cfg)
                ),
                "buy_body_pct": buy.body_pct,
                "buy_dominant_wick_pct": buy.dominant_wick_pct,
                "sell_body_pct": sell.body_pct,
                "sell_dominant_wick_pct": sell.dominant_wick_pct,
                "entry_rule": getattr(cfg.entry_rule, "value", str(cfg.entry_rule)),
                "inverted_entry_rule": getattr(cfg.inverted_entry_rule, "value", str(cfg.inverted_entry_rule)),
                "indicators_added": inds,
                "plain_english": (
                    f"{hammer_context_logic.describe_hammer_context_rules(cfg)}. "
                    f"{hammer_context_logic.describe_hammer_context_entry_exit(cfg)}. "
                    "BUY and SELL each have separate Body/Wicks on the Parameters tabs."
                ),
            }
        cfg = self._build_hammer_strategy_config()
        stack = self._build_indicator_stack()
        inds = stack.enabled_indicator_ids()
        return {
            "pattern": "Hammer",
            "classic_green": cfg.classic_green.value,
            "classic_red": cfg.classic_red.value,
            "inverted_green": cfg.inverted_green.value,
            "inverted_red": cfg.inverted_red.value,
            "classic_hammer_enabled": cfg.enable_classic_hammer,
            "inverted_hammer_enabled": cfg.enable_inverted_hammer,
            "resolved_wick_mode": getattr(cfg.hammer_wick_side, "value", str(cfg.hammer_wick_side)),
            "entry_rule": getattr(cfg.entry_rule, "value", str(cfg.entry_rule)),
            "inverted_entry_rule": getattr(cfg.inverted_entry_rule, "value", str(cfg.inverted_entry_rule)),
            "indicators_added": inds,
            "supertrend_filter": (
                stack.supertrend.apply_trade_filter if "supertrend" in inds else None
            ),
            "vwap_filter": (
                stack.vwap.apply_trade_filter if "vwap" in inds else None
            ),
            "rolling_vwap_filter": (
                stack.rolling_vwap.apply_trade_filter if "rolling_vwap" in inds else None
            ),
            "rsi_filter": (
                stack.rsi.apply_trade_filter if "rsi" in inds else None
            ),
            "macd_filter": (
                stack.macd.apply_trade_filter if "macd" in inds else None
            ),
            "plain_english": (
                f"{logic.describe_hammer_direction_matrix(cfg)}. "
                f"{logic.describe_hammer_entry_exit(cfg)}. "
                "Entry is on the NEXT bar after the signal bar closes."
            ),
        }

    def _collect_preset_snapshot(self) -> dict:
        fields: Dict[str, Any] = {}
        for name, widget in self.field_widgets.items():
            val = self._widget_value(widget)
            if isinstance(val, bool):
                fields[name] = val
            else:
                fields[name] = "" if val is None else str(val)
        timeframes = {}
        for tf, edits in self.timeframe_widgets.items():
            folder = _folder_for_logic_label(tf)
            cb = self.timeframe_enabled_widgets.get(folder)
            timeframes[tf] = {
                "rr": edits["rr"].text(),
                "sl": edits["sl"].text(),
                "min_sl": edits["min_sl"].text(),
                "enabled": cb.isChecked() if cb else True,
            }
        custom_timeframes = {}
        for tf, edits in self.custom_timeframe_widgets.items():
            folder = _folder_for_logic_label(tf)
            cb = self.custom_timeframe_enabled_widgets.get(folder)
            custom_timeframes[tf] = {
                "rr": edits["rr"].text(),
                "sl": edits["sl"].text(),
                "min_sl": edits["min_sl"].text(),
                "enabled": cb.isChecked() if cb else True,
                "folder": folder,
            }
        sessions_preset = {
            name: (self.session_enabled_widgets[name].isChecked()
                   if name in self.session_enabled_widgets else True)
            for name in sessions.SESSION_ORDER
        }
        tf = self._collect_time_filter_kwargs()
        sessions_preset["time_filter_mode"] = tf["time_filter_mode"]
        sessions_preset["ist_time_start"] = tf["ist_time_start"]
        sessions_preset["ist_time_end"] = tf["ist_time_end"]
        sessions_preset["session_clock"] = tf["session_clock"]
        sessions_preset["ist_time_filter_enabled"] = tf["ist_time_filter_enabled"]

        pattern = self.pattern_combo.currentText()
        stack = self._build_indicator_stack()
        return {
            "version": 2,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "pattern": pattern,
            "trade_rules": self._collect_preset_trade_rules(pattern),
            "backtest": self._collect_preset_backtest_settings(),
            "fields": fields,
            "timeframes": timeframes,
            "custom_timeframes": custom_timeframes,
            "tf_list_mode": getattr(self, "_tf_list_mode", "standard"),
            "sessions": sessions_preset,
            "indicators_added": sorted(self.added_indicator_ids),
            "indicators": {
                "combine_mode": stack.combine_mode.value,
                "supertrend": {
                    "enabled": "supertrend" in self.added_indicator_ids,
                    "atr_period": fields.get("indicators_st_atr_period", "10"),
                    "multiplier": fields.get("indicators_st_multiplier", "3.0"),
                    "apply_trade_filter": fields.get("indicators_st_apply_filter", True),
                },
                "vwap": {
                    "enabled": "vwap" in self.added_indicator_ids,
                    "apply_trade_filter": fields.get("indicators_vwap_apply_filter", True),
                },
                "rolling_vwap": {
                    "enabled": "rolling_vwap" in self.added_indicator_ids,
                    "period": fields.get("indicators_rolling_vwap_period", "20"),
                    "apply_trade_filter": fields.get("indicators_rolling_vwap_apply_filter", True),
                },
                "rsi": {
                    "enabled": "rsi" in self.added_indicator_ids,
                    "period": fields.get("indicators_rsi_period", "14"),
                    "buy_above": fields.get("indicators_rsi_buy_above", "50"),
                    "sell_below": fields.get("indicators_rsi_sell_below", "60"),
                    "apply_trade_filter": fields.get("indicators_rsi_apply_filter", True),
                },
                "macd": {
                    "enabled": "macd" in self.added_indicator_ids,
                    "fast_period": fields.get("indicators_macd_fast", "12"),
                    "slow_period": fields.get("indicators_macd_slow", "26"),
                    "signal_period": fields.get("indicators_macd_signal", "9"),
                    "rule": fields.get("indicators_macd_rule", macd_ind.RULE_SIGNAL),
                    "cross_within_bars": fields.get("indicators_macd_cross_bars", "3"),
                    "source": fields.get("indicators_macd_source", macd_ind.SOURCE_TRADINGVIEW),
                    "apply_trade_filter": fields.get("indicators_macd_apply_filter", True),
                },
            },
        }

    def _set_field_widget_value(self, name: str, value: Any):
        widget = self.field_widgets.get(name)
        if widget is None:
            return
        if isinstance(widget, QLineEdit):
            widget.setText("" if value is None else str(value))
        elif isinstance(widget, QCheckBox):
            if isinstance(value, str):
                widget.setChecked(value.strip().lower() in ("1", "true", "yes", "on"))
            else:
                widget.setChecked(bool(value))
        elif isinstance(widget, QComboBox):
            text = "" if value is None else str(value)
            idx = widget.findData(text)
            if idx >= 0:
                widget.setCurrentIndex(idx)
            elif widget.findText(text) >= 0:
                widget.setCurrentText(text)

    def _migrate_preset_fields_for_pattern(self, pattern: str, fields: dict) -> dict:
        """Fill Hammer-with-candles BUY/SELL fields from plain hammer fields when missing."""
        if not hammer_context_logic.is_context_pattern_label(pattern):
            return fields
        for side in ("buy", "sell"):
            for name in HAMMER_RATIO_FIELD_NAMES:
                key = f"{side}_{name}"
                if key not in fields and name in fields:
                    fields[key] = fields[name]
        return fields

    def _apply_preset_snapshot(self, data: dict):
        pattern = data.get("pattern", "Hammer")
        if self.pattern_combo.findText(pattern) >= 0:
            self.pattern_combo.setCurrentText(pattern)
        self._apply_pattern_field_visibility()
        fields = dict(data.get("fields") or {})
        fields = self._migrate_preset_fields_for_pattern(pattern, fields)
        if "classic_green" not in fields:
            migrated = logic.direction_matrix_from_legacy_fields(
                green_direction=fields.get("green_direction", "BUY"),
                red_direction=fields.get("red_direction", "SELL"),
                enable_classic=fields.get("enable_classic_hammer", True),
                enable_inverted=fields.get("enable_inverted_hammer", True),
                classic_allow_buy=fields.get("classic_hammer_allow_buy", True),
                classic_allow_sell=fields.get("classic_hammer_allow_sell", True),
                inverted_allow_buy=fields.get("inverted_hammer_allow_buy", True),
                inverted_allow_sell=fields.get("inverted_hammer_allow_sell", True),
            )
            fields.update(migrated)
        if "inverted_entry_rule" not in fields and "entry_rule" in fields:
            fields["inverted_entry_rule"] = fields.get("entry_rule")
            fields["inverted_entry_offset"] = fields.get("entry_offset", "0")
            fields["inverted_buffer_mode"] = fields.get("buffer_mode")
            fields["inverted_sl_buffer_pct"] = fields.get("sl_buffer_pct")
            fields["inverted_sl_buffer_flat"] = fields.get("sl_buffer_flat")
        fields.setdefault("actual_buffer", False)
        fields.setdefault("inverted_actual_buffer", False)
        for key, value in CONTEXT_CUSTOM_PRESET_DEFAULTS.items():
            fields.setdefault(key, value)
        for name, value in fields.items():
            self._set_field_widget_value(name, value)
        # Only fill blank/0 after an old preset — never overwrite a real % the user saved.
        if hammer_context_logic.is_35_pattern_label(pattern):
            self._ensure_pullback_pct_default_if_empty()
        for tf, cfg in (data.get("timeframes") or {}).items():
            edits = self.timeframe_widgets.get(tf)
            if not edits:
                continue
            if "rr" in cfg:
                edits["rr"].setText(str(cfg["rr"]))
            if "sl" in cfg:
                edits["sl"].setText(str(cfg["sl"]))
            edits["min_sl"].setText(str(cfg.get("min_sl") or "0"))
            folder = TIMEFRAME_TO_FOLDER.get(tf) or _folder_for_logic_label(tf)
            if folder and folder in self.timeframe_enabled_widgets and "enabled" in cfg:
                self.timeframe_enabled_widgets[folder].setChecked(bool(cfg["enabled"]))
        for tf, cfg in (data.get("custom_timeframes") or {}).items():
            folder = cfg.get("folder") or _folder_for_logic_label(tf)
            if folder not in self.custom_timeframe_enabled_widgets:
                try:
                    from candle_resample import minutes_from_folder

                    mins = minutes_from_folder(folder)
                except Exception:
                    mins = None
                if mins and mins >= 2 and hasattr(self, "custom_tf_table"):
                    rr = sl = None
                    try:
                        if cfg.get("rr") not in (None, ""):
                            rr = float(cfg["rr"])
                        if cfg.get("sl") not in (None, ""):
                            sl = float(cfg["sl"])
                    except (TypeError, ValueError):
                        rr = sl = None
                    self._append_custom_timeframe_row(
                        self.custom_tf_table,
                        mins,
                        checked=bool(cfg.get("enabled", True)),
                        rr=rr,
                        sl=sl,
                    )
            edits = self.custom_timeframe_widgets.get(tf)
            if edits:
                if "rr" in cfg:
                    edits["rr"].setText(str(cfg["rr"]))
                if "sl" in cfg:
                    edits["sl"].setText(str(cfg["sl"]))
                edits["min_sl"].setText(str(cfg.get("min_sl") or "0"))
            cb = self.custom_timeframe_enabled_widgets.get(folder)
            if cb is not None and "enabled" in cfg:
                cb.setChecked(bool(cfg["enabled"]))
        mode = data.get("tf_list_mode") or "standard"
        self._set_tf_list_mode(mode)
        sess_data = data.get("sessions") or {}
        for sess_name in sessions.SESSION_ORDER:
            if sess_name not in sess_data:
                continue
            cb = self.session_enabled_widgets.get(sess_name)
            if cb is not None:
                cb.setChecked(bool(sess_data[sess_name]))
        mode = sess_data.get("time_filter_mode")
        if mode is None:
            # Migrate old presets: IST window checkbox → ist mode
            if sess_data.get("ist_time_filter_enabled"):
                mode = "ist"
            elif sess_data.get("session_clock") == sessions.CLOCK_IST:
                mode = "ist"
            else:
                mode = "sessions"
        if hasattr(self, "time_filter_mode_ist") and hasattr(self, "time_filter_mode_sessions"):
            if mode == "ist":
                self.time_filter_mode_ist.setChecked(True)
            else:
                self.time_filter_mode_sessions.setChecked(True)
        if hasattr(self, "ist_time_start_edit") and sess_data.get("ist_time_start"):
            self.ist_time_start_edit.setText(str(sess_data["ist_time_start"]))
        if hasattr(self, "ist_time_end_edit") and sess_data.get("ist_time_end"):
            self.ist_time_end_edit.setText(str(sess_data["ist_time_end"]))
        self._sync_time_filter_mode_ui()
        for ind_id in list(self.added_indicator_ids):
            self._remove_indicator(ind_id)
        for ind_id in data.get("indicators_added") or []:
            self._add_indicator(ind_id)
        for name, value in (data.get("backtest") or {}).items():
            if name in ("plain_english", "applies_to"):
                continue
            self._set_field_widget_value(name, value)
        # Strict defaults for older presets missing newer Run Settings keys
        if not (data.get("backtest") or {}).get("market_data") and "market_data" not in (data.get("fields") or {}):
            self._set_field_widget_value("market_data", "spot")
        if pattern == "Doji":
            self._fill_empty_doji_widget_defaults()
        self._wire_symmetric_tolerance_fields()
        self._wire_wick_requirement_fields()
        self._wire_sl_mode_fields()
        self._wire_context_mode_fields()
        self._redraw_candle_preview()
        self._refresh_sizing_field_highlights()
        self._refresh_live_strategy_summary()

    def _setting_label(self, name: str) -> str:
        label = self.field_labels.get(name) if hasattr(self, "field_labels") else None
        text = label.text().strip().rstrip(":") if label is not None else ""
        return f"{text} ({name})" if text else name

    def _preset_snapshot_differences(self, saved: dict, now: dict) -> List[str]:
        """Settings that differ between a saved preset snapshot and the form, in words."""
        pattern = str(now.get("pattern") or "")
        out: List[str] = []
        if str(saved.get("pattern") or "") != pattern:
            out.append(f"Pattern: preset {saved.get('pattern')!r} · screen {pattern!r}")
        sf, nf = saved.get("fields") or {}, now.get("fields") or {}
        for name in sorted(set(sf) & set(nf)):
            if name in PRESET_COMPARE_SKIP_FIELDS or not _field_visible_for_pattern(name, pattern):
                continue
            if not _same_setting(sf[name], nf[name]):
                out.append(f"{self._setting_label(name)}: preset {sf[name]!r} · screen {nf[name]!r}")
        for section, title in (("timeframes", "Timeframe"), ("custom_timeframes", "Custom timeframe")):
            st, nt = saved.get(section) or {}, now.get(section) or {}
            for tf in sorted(set(st) & set(nt)):
                a, b = st[tf] or {}, nt[tf] or {}
                if "enabled" in a and "enabled" in b and bool(a["enabled"]) != bool(b["enabled"]):
                    out.append(f"{title} {tf}: preset {'on' if a['enabled'] else 'off'} · "
                               f"screen {'on' if b['enabled'] else 'off'}")
                if not (a.get("enabled", True) or b.get("enabled", True)):
                    continue
                for key in ("rr", "sl"):
                    if key in a and key in b and not _same_setting(a[key], b[key]):
                        out.append(f"{title} {tf} {key.upper()}: preset {a[key]!r} · screen {b[key]!r}")
            for tf in sorted(set(st) - set(nt)):
                if (st[tf] or {}).get("enabled"):
                    out.append(f"{title} {tf}: on in preset, missing on screen")
        ss, ns = saved.get("sessions") or {}, now.get("sessions") or {}
        for key in sorted(set(ss) & set(ns)):
            if not _same_setting(ss[key], ns[key]):
                out.append(f"Session / time filter {key}: preset {ss[key]!r} · screen {ns[key]!r}")
        si, ni = sorted(saved.get("indicators_added") or []), sorted(now.get("indicators_added") or [])
        if "indicators_added" in saved and si != ni:
            out.append(f"Indicators: preset {', '.join(si) or 'none'} · screen {', '.join(ni) or 'none'}")
        return out

    def _preset_state_for_run(self) -> Dict[str, Any]:
        """
        Selected preset vs the settings on screen. Compared with the form as it was right
        after that file was loaded/saved here; otherwise (e.g. restored from last session)
        with the file itself.
        """
        combo = getattr(self, "preset_combo", None)
        filename = str(combo.currentData() or "") if combo is not None else ""
        if not filename:
            return {"file": ""}
        path = self._preset_path(filename)
        try:
            with open(path, "rb") as f:
                blob = f.read()
            saved = json.loads(blob.decode("utf-8"))
        except (OSError, ValueError) as e:
            return {"file": filename, "path": path, "sha256": "",
                    "differences": [f"Preset file could not be read: {e}"]}
        sha = hashlib.sha256(blob).hexdigest()
        now = self._collect_preset_snapshot()
        base = getattr(self, "_preset_baseline", None)
        if base and base[0] == filename and base[1] == sha:
            diffs = self._preset_snapshot_differences(base[2], now)
            compared = "form right after this preset was loaded/saved"
        else:
            diffs = self._preset_snapshot_differences(saved if isinstance(saved, dict) else {}, now)
            compared = ("preset file (it changed on disk after it was loaded)" if base and base[0] == filename
                        else "preset file (not loaded in this session — settings came from the last session)")
        return {
            "file": filename,
            "path": path,
            "sha256": sha,
            "saved_at": str((saved or {}).get("saved_at", "")) if isinstance(saved, dict) else "",
            "compared_with": compared,
            "differences": diffs,
        }

    def _remember_preset_baseline(self, filename: str) -> None:
        try:
            with open(self._preset_path(filename), "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            self._preset_baseline = None
            return
        self._preset_baseline = (filename, sha, self._collect_preset_snapshot())

    def _save_preset_dialog(self):
        name, ok = QInputDialog.getText(
            self,
            "Save current settings (optional)",
            "Name this parameter set (for reload later / live use):",
        )
        if not ok or not name.strip():
            return
        safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in name.strip())
        safe = safe.replace(" ", "_").lower() or "preset"
        filename = f"{safe}.json"
        os.makedirs(PRESETS_DIR, exist_ok=True)
        path = self._preset_path(filename)
        if os.path.isfile(path):
            ans = QMessageBox.question(
                self, "Overwrite?",
                f"'{filename}' already exists. Overwrite?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        self._write_preset_file(filename, name.strip())

    def _quick_save_preset(self):
        """Save into the selected preset without asking for a name (Save / Ctrl+S)."""
        if not hasattr(self, "preset_combo"):
            return
        filename = str(self.preset_combo.currentData() or "")
        if not filename:
            self._save_preset_dialog()
            return
        path = self._preset_path(filename)
        display_name = filename[:-5].replace("_", " ")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict) and meta.get("display_name"):
                    display_name = str(meta["display_name"])
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        active = getattr(self, "_active_preset_file", "")
        if filename != active:
            # Picked in the list but never loaded: the form may hold another preset's settings.
            note = f"You are working on '{active}'. " if active else ""
            ans = QMessageBox.question(
                self, "Save into this preset?",
                f"{note}Overwrite '{display_name}' with the settings on screen?\n\n"
                "Tip: click Load preset first to edit a preset, or use Save as new… to keep both.",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        self._write_preset_file(filename, display_name)

    def _write_preset_file(self, filename: str, display_name: str) -> bool:
        os.makedirs(PRESETS_DIR, exist_ok=True)
        path = self._preset_path(filename)
        payload = self._collect_preset_snapshot()
        if not hammer_context_logic.is_35_pattern_label(payload.get("pattern", "")):
            # The pullback box is hidden and forced to 0 outside Hammer with candle 35%;
            # its leftover text must not be saved next to trade_rules' real value.
            for name in ENTRY_PULLBACK_FIELD_NAMES:
                payload.get("fields", {}).pop(name, None)
        payload["display_name"] = display_name
        try:
            from API.preset_meta import stamp_preset_meta

            payload = stamp_preset_meta(payload)
        except Exception:
            payload["saved_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except OSError as e:
            QMessageBox.critical(self, "Save Failed", str(e))
            return False
        self._active_preset_file = filename
        self._remember_preset_baseline(filename)
        self._refresh_preset_combo(keep_selection=True)
        idx = self.preset_combo.findData(filename)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        tfs = payload.get("enabled_timeframes") or []
        tf_note = f" · TFs: {', '.join(tfs)}" if tfs else ""
        self._set_app_status(
            f"Saved {display_name} ({filename}) at {payload.get('saved_at', '')}{tf_note}"
        )
        return True

    def _load_selected_preset(self):
        filename = self.preset_combo.currentData()
        if not filename:
            QMessageBox.information(
                self,
                "Optional presets",
                "Nothing to load — choose a saved file from the list, or keep tuning parameters "
                "and run backtests without any preset.",
            )
            return
        self._load_preset_file(str(filename))

    def _load_preset_file(self, filename: str) -> bool:
        path = self._preset_path(filename)
        if not os.path.isfile(path):
            QMessageBox.warning(self, "Missing File", f"Could not find:\n{path}")
            self._refresh_preset_combo()
            return False
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            QMessageBox.critical(self, "Load Failed", str(e))
            return False
        self._apply_preset_snapshot(data)
        self._on_data_account_combo_changed()
        self._active_preset_file = filename
        self._remember_preset_baseline(filename)
        self._set_app_status(f"Loaded saved settings from {filename}.")
        self._refresh_live_strategy_summary()
        return True

    def _delete_selected_preset(self):
        filename = self.preset_combo.currentData()
        if not filename:
            QMessageBox.information(
                self, "Optional presets",
                "Select a saved file to delete, or leave on “Not using a saved preset”.",
            )
            return
        ans = QMessageBox.question(
            self, "Delete Preset",
            f"Delete preset file '{filename}'?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        path = self._preset_path(filename)
        try:
            os.remove(path)
        except OSError as e:
            QMessageBox.critical(self, "Delete Failed", str(e))
            return
        if getattr(self, "_active_preset_file", "") == filename:
            self._active_preset_file = ""
        self._refresh_preset_combo(keep_selection=False)
        self._set_app_status(f"Deleted {filename}. Current form values unchanged.")

    def _open_folder(self, path: Optional[str]):
        if not path or not os.path.isdir(path):
            QMessageBox.information(self, "No Output Yet", "Run a backtest first.")
            return
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            os.system(f'open "{path}"')
        else:
            os.system(f'xdg-open "{path}"')


class TradeInspectDialog(QDialog):
    """Candlestick chart for one backtest trade: prior bars + entry/SL/TP/exit."""

    BARS_BEFORE = 40
    BARS_AFTER = 25
    DRAW_PALETTE = (
        "#F9AB00",  # amber
        "#1A73E8",  # blue
        "#34A853",  # green
        "#EA4335",  # red
        "#A142F4",  # purple
        "#E37400",  # orange
        "#00ACC1",  # cyan
        "#5F6368",  # gray
        "#000000",  # black
        "#FFFFFF",  # white
    )

    def __init__(
        self,
        parent,
        trade: dict,
        backtest_config,
        indicator_stack=None,
        trades: Optional[List[dict]] = None,
        trade_index: int = 0,
        ledger_df=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Inspect trade — candlesticks")
        self.resize(1440, 900)
        self.setMinimumSize(960, 640)
        self.setFocusPolicy(Qt.StrongFocus)
        self._cfg = backtest_config
        self._candles_df = None
        self._details_text = ""
        self._ledger_rows: List[dict] = []
        if ledger_df is not None and getattr(ledger_df, "height", 0):
            self._ledger_rows = list(ledger_df.iter_rows(named=True))
        self._trades: List[dict] = list(trades) if trades else [trade]
        if not self._trades:
            self._trades = [trade]
        self._trade_index = max(0, min(int(trade_index), len(self._trades) - 1))
        trade = self._trades[self._trade_index]

        self._indicator_stack = indicator_stack
        if self._indicator_stack is None:
            self._indicator_stack = getattr(backtest_config, "indicator_stack", None)
        # If the saved run had no indicators, fall back to the live UI stack.
        if (
            self._indicator_stack is None
            or not getattr(self._indicator_stack, "enabled_indicator_ids", lambda: [])()
        ):
            parent_dash = parent
            if parent_dash is not None and hasattr(parent_dash, "_build_indicator_stack"):
                ui_stack = parent_dash._build_indicator_stack()
                if ui_stack.enabled_indicator_ids():
                    self._indicator_stack = ui_stack

        layout = QVBoxLayout(self)

        nav = QHBoxLayout()
        self._prev_btn = QPushButton("▲ Prev")
        self._prev_btn.setToolTip("Previous trade (↑ or ←)")
        self._prev_btn.clicked.connect(lambda: self._navigate(-1))
        self._next_btn = QPushButton("▼ Next")
        self._next_btn.setToolTip("Next trade (↓ or →)")
        self._next_btn.clicked.connect(lambda: self._navigate(1))
        self._nav_label = QLabel("")
        self._nav_label.setObjectName("sectionHint")
        nav.addWidget(self._prev_btn)
        nav.addWidget(self._next_btn)
        nav.addWidget(self._nav_label, 1)
        nav_hint = QLabel("↑↓ / ←→ browse trades like a photo preview")
        nav_hint.setObjectName("sectionHint")
        nav.addWidget(nav_hint)
        copy_btn = QPushButton("Copy trade details")
        copy_btn.setToolTip("Copy the full breakdown (why, math checks, candle by candle) as text")
        copy_btn.clicked.connect(self._copy_details)
        nav.addWidget(copy_btn)
        layout.addLayout(nav)
        self._refresh_nav_controls()

        self._summary_label = QLabel(
            self._summary_html(trade, backtest_config, self._indicator_stack)
        )
        self._summary_label.setTextFormat(Qt.RichText)
        self._summary_label.setWordWrap(True)
        self._summary_label.setObjectName("sectionHint")
        layout.addWidget(self._summary_label)

        stack = self._indicator_stack
        ind_bits = []
        if stack is not None:
            if getattr(stack.supertrend, "enabled", False):
                ind_bits.append(
                    f"<span style='color:#34A853'>━</span>/<span style='color:#EA4335'>━</span> "
                    f"SuperTrend (ATR {stack.supertrend.atr_period}, ×{stack.supertrend.multiplier:g})"
                )
            if getattr(stack.vwap, "enabled", False):
                ind_bits.append("<span style='color:#1A73E8'>- -</span> VWAP")
            if getattr(stack.rolling_vwap, "enabled", False):
                ind_bits.append(
                    f"<span style='color:#9334E6'>··</span> Rolling VWAP "
                    f"({int(stack.rolling_vwap.period)} bars)"
                )
            if getattr(stack.rsi, "enabled", False):
                ind_bits.append(
                    f"<span style='color:#E37400'>RSI</span> "
                    f"({int(stack.rsi.period)}; BUY&gt;{stack.rsi.buy_above:g} "
                    f"SELL&lt;{stack.rsi.sell_below:g})"
                )
        context_legend = (
            f"<span style='background:{trade_explain.CONTEXT_BG}; padding:1px 6px;'>context candles</span> "
            f"(<span style='color:#188038'>●</span>/<span style='color:#D93025'>●</span> close passes/fails, "
            f"<span style='color:#7E57C2'>- -</span> rule line) &nbsp; "
            if self._context_lookback() else ""
        )
        legend = QLabel(
            "<span style='color:#188038'>■</span> BUY / green &nbsp; "
            "<span style='color:#D93025'>■</span> SELL / red &nbsp; "
            + context_legend +
            "<span style='background:#FFF2A8; padding:1px 6px;'>signal bar</span> &nbsp; "
            "<span style='background:#D2E3FC; padding:1px 6px;'>fill bar</span> &nbsp; "
            "<span style='color:#E37400'>- - Signal entry</span> (pre-pullback) &nbsp; "
            "<span style='color:#1967D2'>— Fill entry</span> (actual) &nbsp; "
            "<span style='color:#188038'>— TP</span> &nbsp; "
            "<span style='color:#D93025'>— SL</span> &nbsp; "
            "<span style='color:#5F6368'>× exit</span>"
            + ((" &nbsp; · &nbsp; " + " &nbsp; ".join(ind_bits)) if ind_bits else
               " &nbsp; · &nbsp; <i>No indicators — add SuperTrend / VWAP / Rolling VWAP / RSI on Indicators tab, then Inspect again</i>")
        )
        legend.setTextFormat(Qt.RichText)
        legend.setObjectName("sectionHint")
        layout.addWidget(legend)

        try:
            from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
            from matplotlib.figure import Figure
        except ImportError:
            layout.addWidget(QLabel("matplotlib Qt backend is required to draw the chart."))
            close = QPushButton("Close")
            close.clicked.connect(self.accept)
            layout.addWidget(close)
            return

        self._ax = None
        self._canvas = None
        self._fig = None
        self._draw_mode = "cursor"
        self._draw_color = "#F9AB00"
        self._pending_point = None
        self._preview_artists = []
        self._user_drawings = []  # each item: list of matplotlib artists
        self._crosshair_h = None
        self._crosshair_v = None
        self._crosshair_txt = None
        self._cid_click = self._cid_move = self._cid_key = None

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self._draw_hint = QLabel("Tools: pick a draw mode, then click the chart. Esc cancels. ⌫ undoes.")
        self._draw_hint.setObjectName("sectionHint")
        tools.addWidget(self._draw_hint, 1)

        self._draw_btn_group = QButtonGroup(self)
        self._draw_btn_group.setExclusive(True)
        mode_specs = [
            ("cursor", "Cursor"),
            ("hline", "H-Line"),
            ("vline", "V-Line"),
            ("trend", "Trendline"),
            ("ray", "Ray"),
        ]
        self._draw_mode_buttons = {}
        for mode_id, label in mode_specs:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(mode_id == "cursor")
            btn.setToolTip({
                "cursor": "Pan/zoom with toolbar below; hover shows price",
                "hline": "Click once to place a horizontal price line",
                "vline": "Click once to place a vertical time line",
                "trend": "Click two points for a trendline",
                "ray": "Click two points; line extends across the chart",
            }[mode_id])
            self._draw_btn_group.addButton(btn)
            self._draw_mode_buttons[mode_id] = btn
            btn.clicked.connect(lambda checked=False, m=mode_id: self._set_draw_mode(m))
            tools.addWidget(btn)

        undo_btn = QPushButton("Undo")
        undo_btn.setToolTip("Remove last drawing (Backspace / Delete)")
        undo_btn.clicked.connect(self._undo_drawing)
        tools.addWidget(undo_btn)
        clear_btn = QPushButton("Clear drawings")
        clear_btn.setToolTip("Remove all user drawings")
        clear_btn.clicked.connect(self._clear_drawings)
        tools.addWidget(clear_btn)
        layout.addLayout(tools)

        # Color palette for new drawings (TradingView-style swatches + custom)
        color_row = QHBoxLayout()
        color_row.setSpacing(4)
        color_lbl = QLabel("Color:")
        color_lbl.setObjectName("sectionHint")
        color_row.addWidget(color_lbl)
        self._color_btn_group = QButtonGroup(self)
        self._color_btn_group.setExclusive(True)
        self._color_swatch_buttons = {}
        for hex_color in self.DRAW_PALETTE:
            sw = QPushButton()
            sw.setCheckable(True)
            sw.setFixedSize(22, 22)
            sw.setCursor(Qt.PointingHandCursor)
            sw.setToolTip(hex_color)
            sw.setStyleSheet(
                f"QPushButton {{ background-color: {hex_color}; border: 1px solid #5F6368; "
                f"border-radius: 3px; }}"
                f"QPushButton:checked {{ border: 2px solid #202124; }}"
            )
            sw.setChecked(hex_color.upper() == self._draw_color.upper())
            self._color_btn_group.addButton(sw)
            self._color_swatch_buttons[hex_color] = sw
            sw.clicked.connect(lambda checked=False, c=hex_color: self._set_draw_color(c))
            color_row.addWidget(sw)

        self._color_preview = QPushButton()
        self._color_preview.setFixedSize(28, 22)
        self._color_preview.setToolTip("Current draw color — click for full palette")
        self._color_preview.setCursor(Qt.PointingHandCursor)
        self._color_preview.clicked.connect(self._pick_custom_color)
        color_row.addWidget(self._color_preview)
        custom_btn = QPushButton("Custom…")
        custom_btn.setToolTip("Open full color picker")
        custom_btn.clicked.connect(self._pick_custom_color)
        color_row.addWidget(custom_btn)
        color_row.addStretch(1)
        layout.addLayout(color_row)
        self._refresh_color_preview()

        self._coord_label = QLabel("—")
        self._coord_label.setObjectName("sectionHint")
        layout.addWidget(self._coord_label)

        fig = Figure(figsize=(11.0, 7.4), dpi=110)
        canvas = FigureCanvasQTAgg(fig)
        canvas.setFocusPolicy(Qt.StrongFocus)
        self._fig = fig
        self._canvas = canvas

        chart_row = QHBoxLayout()
        chart_row.setSpacing(10)
        chart_row.addWidget(canvas, 1)

        panel_css = (
            "QTextBrowser { background-color: #FFFFFF; border: 1px solid #DDE1E6; "
            "border-radius: 8px; padding: 8px; color: #202124; font-size: 12.5px; }"
        )
        self._details_panel = QTextBrowser()
        self._details_panel.setOpenExternalLinks(False)
        self._details_panel.setStyleSheet(panel_css)
        self._ind_panel = QTextBrowser()
        self._ind_panel.setOpenExternalLinks(False)
        self._ind_panel.setStyleSheet(panel_css)
        self._ind_panel.setHtml(self._empty_indicator_panel_html())
        side_tabs = QTabWidget()
        side_tabs.setMinimumWidth(420)
        side_tabs.setMaximumWidth(620)
        side_tabs.addTab(self._details_panel, "Trade details")
        side_tabs.addTab(self._ind_panel, "Indicators")
        chart_row.addWidget(side_tabs)
        layout.addLayout(chart_row, 1)

        self._nav = NavigationToolbar2QT(canvas, self)
        layout.addWidget(self._nav)
        self._draw_chart(fig, trade, backtest_config)
        canvas.draw()
        self._install_draw_events()
        self._refresh_details(trade)

        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        layout.addWidget(close)

    def _refresh_nav_controls(self) -> None:
        n = len(getattr(self, "_trades", []) or [])
        i = getattr(self, "_trade_index", 0)
        if hasattr(self, "_nav_label"):
            self._nav_label.setText(f"Trade <b>{i + 1}</b> of <b>{n}</b>" if n else "No trades")
            self._nav_label.setTextFormat(Qt.RichText)
        if hasattr(self, "_prev_btn"):
            self._prev_btn.setEnabled(n > 1 and i > 0)
        if hasattr(self, "_next_btn"):
            self._next_btn.setEnabled(n > 1 and i < n - 1)
        trade = self._trades[i] if n and 0 <= i < n else {}
        side = str(trade.get("direction") or trade.get("outcome") or "trade")
        self.setWindowTitle(f"Inspect trade — {i + 1}/{n} · {side}")

    def _navigate(self, delta: int) -> None:
        trades = getattr(self, "_trades", None) or []
        if len(trades) <= 1:
            return
        new_idx = getattr(self, "_trade_index", 0) + int(delta)
        if new_idx < 0 or new_idx >= len(trades):
            return
        self._show_trade_at(new_idx)

    def _show_trade_at(self, index: int) -> None:
        trades = getattr(self, "_trades", None) or []
        if not trades:
            return
        index = max(0, min(int(index), len(trades) - 1))
        self._trade_index = index
        trade = trades[index]
        self._refresh_nav_controls()
        if hasattr(self, "_summary_label"):
            self._summary_label.setText(
                self._summary_html(trade, self._cfg, self._indicator_stack)
            )
        if self._fig is None or self._canvas is None:
            return
        self._disconnect_draw_events()
        self._pending_point = None
        self._preview_artists = []
        self._user_drawings = []
        self._crosshair_h = self._crosshair_v = self._crosshair_txt = None
        self._fig.clear()
        self._ax = None
        try:
            self._draw_chart(self._fig, trade, self._cfg)
            self._canvas.draw()
            self._install_draw_events()
        except Exception as e:
            self._fig.clear()
            ax = self._fig.add_subplot(111)
            ax.text(0.5, 0.5, f"Could not draw trade:\n{e}", ha="center", va="center")
            ax.axis("off")
            self._ax = ax
            self._canvas.draw()
            self._set_indicator_panel_html(self._empty_indicator_panel_html())
        self._refresh_details(trade)
        # Sync parent trades table selection
        parent = self.parent()
        table = getattr(parent, "trade_ledger_table", None) if parent is not None else None
        if table is not None and 0 <= index < table.rowCount():
            table.selectRow(index)
            table.setCurrentCell(index, 0)

    def _context_lookback(self) -> int:
        """Prior candles the Hammer with candles rule checked; 0 for other patterns."""
        if not hammer_context_logic.is_context_pattern_type(getattr(self._cfg, "pattern_type", "")):
            return 0
        try:
            return max(0, int(getattr(self._cfg.strategy_config, "lookback_candles", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _max_sl_for(self, timeframe, attr: str = "max_sl_usd") -> Optional[float]:
        settings = getattr(getattr(self._cfg, "strategy_config", None), "timeframe_settings", None) or {}
        if not timeframe or not settings:
            return None
        key = str(timeframe)
        try:
            from candle_resample import logic_label_for_folder
            key = logic_label_for_folder(key)
        except Exception:
            pass
        tf_setting = settings.get(key) or settings.get(str(timeframe))
        value = getattr(tf_setting, attr, None)
        return float(value) if value is not None else None

    def _refresh_details(self, trade: dict) -> None:
        panel = getattr(self, "_details_panel", None)
        if panel is None:
            return
        try:
            import trade_explain

            explanation = trade_explain.explain_trade(
                trade, self._candles_df,
                ledger_rows=self._ledger_rows,
                max_sl=self._max_sl_for(trade.get("timeframe")),
                min_sl=self._max_sl_for(trade.get("timeframe"), "min_sl_usd"),
                commission_per_trade=float(getattr(self._cfg, "commission_per_trade", 0.0) or 0.0),
                slippage_usd=float(getattr(self._cfg, "slippage_usd", 0.0) or 0.0),
                context_lookback=self._context_lookback(),
                context_config=getattr(self._cfg, "strategy_config", None),
            )
            self._details_text = explanation.to_text()
            panel.setHtml(explanation.to_html())
        except Exception as e:
            self._details_text = ""
            panel.setHtml(f"<b>Could not build trade details:</b> {e}")
            traceback.print_exc()

    def _copy_details(self) -> None:
        text = getattr(self, "_details_text", "")
        if not text:
            return
        QApplication.clipboard().setText(text)
        QToolTip.showText(self.mapToGlobal(self.rect().center()), "Trade details copied")

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key_Up, Qt.Key_Left):
            self._navigate(-1)
            event.accept()
            return
        if key in (Qt.Key_Down, Qt.Key_Right):
            self._navigate(1)
            event.accept()
            return
        super().keyPressEvent(event)

    @staticmethod
    def _empty_indicator_panel_html() -> str:
        return (
            "<b>Indicator values</b><br>"
            "<span style='color:#5F6368'>Enable SuperTrend / VWAP / Rolling VWAP / RSI "
            "on the Indicators tab, then Inspect again. Values at the "
            "<b>signal</b> and <b>entry</b> bars appear here so you can verify the trade.</span>"
        )

    @staticmethod
    def _fmt_ind_num(v) -> str:
        try:
            import math
            f = float(v)
            if math.isnan(f) or math.isinf(f):
                return "—"
            if abs(f) >= 100:
                return f"{f:.2f}"
            return f"{f:.4g}"
        except (TypeError, ValueError):
            return "—"

    def _set_indicator_panel_html(self, html: str) -> None:
        panel = getattr(self, "_ind_panel", None)
        if panel is None:
            return
        try:
            panel.setHtml(html or self._empty_indicator_panel_html())
        except Exception:
            pass

    def _build_indicator_panel_html(
        self,
        trade: dict,
        stack,
        *,
        close_sig,
        close_ent,
        signal_ts,
        entry_ts,
        st_sig=None,
        st_ent=None,
        dir_sig=None,
        dir_ent=None,
        vwap_sig=None,
        vwap_ent=None,
        rolling_sig=None,
        rolling_ent=None,
        rsi_sig=None,
        rsi_ent=None,
    ) -> str:
        """HTML side panel: every enabled indicator at signal + entry bars."""
        if stack is None or not getattr(stack, "enabled_indicator_ids", lambda: [])():
            return self._empty_indicator_panel_html()

        direction = str(trade.get("direction") or "").upper()
        is_buy = direction == "BUY"

        def _ts(ts) -> str:
            if ts is None:
                return "—"
            if hasattr(ts, "strftime"):
                return ts.strftime("%Y-%m-%d %H:%M")
            return str(ts)

        def _pass_fail(ok: Optional[bool]) -> str:
            if ok is None:
                return ""
            if ok:
                return " <span style='color:#188038;font-weight:700'>PASS</span>"
            return " <span style='color:#D93025;font-weight:700'>FAIL</span>"

        def _side_vs(close_v, line_v) -> str:
            try:
                c, lv = float(close_v), float(line_v)
                import math
                if math.isnan(c) or math.isnan(lv):
                    return "—"
                return "above" if c > lv else ("below" if c < lv else "at")
            except (TypeError, ValueError):
                return "—"

        rows = [
            "<b>Indicator check</b>",
            f"<span style='color:#5F6368'>Direction <b>{direction or '—'}</b></span>",
            "<hr style='border:none;border-top:1px solid #E8EAED;margin:8px 0;'>",
            f"<b style='background:#FFF2A8;padding:1px 4px;'>Signal bar</b><br>"
            f"<span style='color:#5F6368'>{_ts(signal_ts)}</span><br>"
            f"Close <b>{self._fmt_ind_num(close_sig)}</b>",
            "<br><br>",
            f"<b style='background:#D2E3FC;padding:1px 4px;'>Entry bar</b><br>"
            f"<span style='color:#5F6368'>{_ts(entry_ts)}</span><br>"
            f"Close <b>{self._fmt_ind_num(close_ent)}</b>",
            "<hr style='border:none;border-top:1px solid #E8EAED;margin:8px 0;'>",
        ]

        any_ind = False

        if getattr(stack.supertrend, "enabled", False):
            any_ind = True
            filt = "filter ON" if stack.supertrend.apply_trade_filter else "filter OFF"
            rows.append(
                f"<b style='color:#34A853'>SuperTrend</b> "
                f"<span style='color:#5F6368'>(ATR {stack.supertrend.atr_period}, "
                f"×{stack.supertrend.multiplier:g}, {filt})</span><br>"
            )
            for label, st_v, d_v, c_v in (
                ("Signal", st_sig, dir_sig, close_sig),
                ("Entry", st_ent, dir_ent, close_ent),
            ):
                try:
                    import math
                    st_f = float(st_v) if st_v is not None else float("nan")
                    d_i = None
                    if d_v is not None:
                        try:
                            d_i = int(d_v)
                        except (TypeError, ValueError):
                            d_i = None
                    state = "—"
                    ok = None
                    if d_i is not None and not math.isnan(st_f):
                        state = "GREEN (bullish)" if d_i >= 0 else "RED (bearish)"
                        if stack.supertrend.apply_trade_filter:
                            ok = (d_i >= 0) if is_buy else (d_i < 0)
                    rows.append(
                        f"· {label}: {state}<br>"
                        f"&nbsp;&nbsp;line {self._fmt_ind_num(st_f)} · "
                        f"close {_side_vs(c_v, st_f)}"
                        f"{_pass_fail(ok)}<br>"
                    )
                except (TypeError, ValueError):
                    rows.append(f"· {label}: —<br>")
            rows.append("<br>")

        if getattr(stack.vwap, "enabled", False):
            any_ind = True
            filt = "filter ON" if stack.vwap.apply_trade_filter else "filter OFF"
            rows.append(f"<b style='color:#1A73E8'>VWAP</b> <span style='color:#5F6368'>({filt})</span><br>")
            for label, vv, c_v in (
                ("Signal", vwap_sig, close_sig),
                ("Entry", vwap_ent, close_ent),
            ):
                side = _side_vs(c_v, vv)
                ok = None
                if stack.vwap.apply_trade_filter and side in ("above", "below"):
                    ok = (side == "above") if is_buy else (side == "below")
                rows.append(
                    f"· {label}: {self._fmt_ind_num(vv)} · close {side}"
                    f"{_pass_fail(ok)}<br>"
                )
            rows.append("<br>")

        if getattr(stack.rolling_vwap, "enabled", False):
            any_ind = True
            period = int(stack.rolling_vwap.period)
            filt = "filter ON" if stack.rolling_vwap.apply_trade_filter else "filter OFF"
            rows.append(
                f"<b style='color:#9334E6'>Rolling VWAP</b> "
                f"<span style='color:#5F6368'>({period} bars, {filt})</span><br>"
            )
            for label, vv, c_v in (
                ("Signal", rolling_sig, close_sig),
                ("Entry", rolling_ent, close_ent),
            ):
                side = _side_vs(c_v, vv)
                ok = None
                if stack.rolling_vwap.apply_trade_filter and side in ("above", "below"):
                    ok = (side == "above") if is_buy else (side == "below")
                rows.append(
                    f"· {label}: {self._fmt_ind_num(vv)} · close {side}"
                    f"{_pass_fail(ok)}<br>"
                )
            rows.append("<br>")

        if getattr(stack.rsi, "enabled", False):
            any_ind = True
            period = int(stack.rsi.period)
            buy_lv = float(stack.rsi.buy_above)
            sell_lv = float(stack.rsi.sell_below)
            filt = "filter ON" if stack.rsi.apply_trade_filter else "filter OFF"
            rows.append(
                f"<b style='color:#E37400'>RSI</b> "
                f"<span style='color:#5F6368'>({period}; BUY&gt;{buy_lv:g} "
                f"SELL&lt;{sell_lv:g}, {filt})</span><br>"
            )
            for label, rv in (("Signal", rsi_sig), ("Entry", rsi_ent)):
                ok = None
                try:
                    import math
                    r = float(rv) if rv is not None else float("nan")
                    if not math.isnan(r) and stack.rsi.apply_trade_filter:
                        ok = (r > buy_lv) if is_buy else (r < sell_lv)
                except (TypeError, ValueError):
                    r = float("nan")
                rows.append(
                    f"· {label}: <b>{self._fmt_ind_num(rv)}</b>{_pass_fail(ok)}<br>"
                )

        if not any_ind:
            return self._empty_indicator_panel_html()

        rows.append(
            "<hr style='border:none;border-top:1px solid #E8EAED;margin:8px 0;'>"
            "<span style='color:#5F6368;font-size:11px'>"
            "PASS/FAIL uses the same filter rules as the backtest "
            "(only when filter is ON). Values match the chart overlays."
            "</span>"
        )
        return "".join(rows)

    @staticmethod
    def _draw_floating_price_tags(
        ax,
        *,
        trade: dict,
        x_right: float,
        signal_e,
        fill_e,
        sl_e,
        tp_e,
        pull_pct,
        is_pullback: bool,
    ) -> None:
        """Draw readable floating labels at each key price on the right edge."""
        side = str(trade.get("direction") or "").upper()
        tags = []
        if is_pullback and signal_e is not None:
            tags.append((float(signal_e), f"SIGNAL  {float(signal_e):,.2f}", "#E37400", "#FFF8E1"))
        if fill_e is not None:
            if is_pullback and pull_pct is not None:
                arrow = "↓" if side == "BUY" else "↑"
                fill_txt = f"FILL {arrow}{pull_pct:g}%  {float(fill_e):,.2f}"
            elif is_pullback:
                fill_txt = f"FILL  {float(fill_e):,.2f}"
            else:
                fill_txt = f"ENTRY  {float(fill_e):,.2f}"
            tags.append((float(fill_e), fill_txt, "#1967D2", "#E8F0FE"))
        if sl_e is not None:
            tags.append((float(sl_e), f"SL  {float(sl_e):,.2f}", "#D93025", "#FCE8E6"))
        if tp_e is not None:
            tp_note = " (from signal×RR)" if is_pullback else ""
            tags.append((float(tp_e), f"TP{tp_note}  {float(tp_e):,.2f}", "#188038", "#E6F4EA"))

        # Stack labels that would overlap
        tags.sort(key=lambda t: t[0], reverse=True)
        last_y = None
        min_gap = None
        if tags:
            ys = [t[0] for t in tags]
            span = max(ys) - min(ys)
            min_gap = max(span * 0.04, 1e-6) if span > 0 else 1.0
        for y, text, color, face in tags:
            draw_y = y
            if last_y is not None and min_gap is not None and abs(last_y - draw_y) < min_gap:
                draw_y = last_y - min_gap
            last_y = draw_y
            ax.annotate(
                text,
                xy=(x_right, y),
                xytext=(8, 0),
                textcoords="offset points",
                ha="left",
                va="center",
                fontsize=8,
                fontweight="bold",
                color=color,
                bbox=dict(
                    boxstyle="round,pad=0.25",
                    facecolor=face,
                    edgecolor=color,
                    linewidth=1.0,
                    alpha=0.95,
                ),
                arrowprops=dict(
                    arrowstyle="-",
                    color=color,
                    lw=0.8,
                    shrinkA=0,
                    shrinkB=0,
                ),
                zorder=12,
                clip_on=False,
            )

        if is_pullback and signal_e is not None and fill_e is not None:
            side_note = "BUY waits DOWN toward SL" if side == "BUY" else "SELL waits UP toward SL"
            pct_note = f"{pull_pct:g}%" if pull_pct is not None else "?"
            banner = (
                f"Pullback {pct_note}: signal {float(signal_e):,.2f} → fill {float(fill_e):,.2f}  ·  {side_note}"
            )
            ax.text(
                0.01,
                0.98,
                banner,
                transform=ax.transAxes,
                ha="left",
                va="top",
                fontsize=9,
                fontweight="bold",
                color="#202124",
                bbox=dict(
                    boxstyle="round,pad=0.35",
                    facecolor="#FFF8E1",
                    edgecolor="#E37400",
                    linewidth=1.2,
                    alpha=0.95,
                ),
                zorder=15,
            )

    @staticmethod
    def _pullback_levels(trade: dict):
        """
        Return (signal_entry, fill_entry, sl, tp, pull_pct, is_pullback).

        Fill entry is the ledger entry_price (actual / limit fill).
        Signal entry is the pre-pullback level used for RR/TP when present.
        """
        fill = trade.get("entry_price")
        sl = trade.get("stop_loss")
        tp = trade.get("target")
        signal = trade.get("signal_entry_price")
        await_limit = bool(trade.get("await_limit_fill"))
        pull_pct = trade.get("entry_pullback_pct")
        try:
            fill_f = float(fill) if fill is not None else None
        except (TypeError, ValueError):
            fill_f = None
        try:
            sl_f = float(sl) if sl is not None else None
        except (TypeError, ValueError):
            sl_f = None
        try:
            tp_f = float(tp) if tp is not None else None
        except (TypeError, ValueError):
            tp_f = None
        try:
            signal_f = float(signal) if signal is not None else None
        except (TypeError, ValueError):
            signal_f = None
        try:
            pct_f = float(pull_pct) if pull_pct is not None else None
        except (TypeError, ValueError):
            pct_f = None

        is_pullback = bool(
            await_limit
            or (signal_f is not None and fill_f is not None and abs(signal_f - fill_f) > 1e-9)
        )
        if is_pullback and signal_f is None:
            signal_f = fill_f
        if is_pullback and pct_f is None and signal_f is not None and fill_f is not None and sl_f is not None:
            dist = abs(signal_f - sl_f)
            if dist > 1e-12:
                pct_f = abs(signal_f - fill_f) / dist * 100.0
        return signal_f, fill_f, sl_f, tp_f, pct_f, is_pullback

    @staticmethod
    def _summary_html(trade: dict, cfg=None, stack=None) -> str:
        def fmt(v, money=False):
            if v is None:
                return "—"
            if money and isinstance(v, (int, float)):
                return f"{float(v):,.2f}"
            return str(v)

        ind_note = ""
        if stack is None and cfg is not None:
            stack = getattr(cfg, "indicator_stack", None)
        if stack is not None:
            parts = []
            if getattr(stack.supertrend, "enabled", False):
                filt = "filter ON" if stack.supertrend.apply_trade_filter else "filter OFF"
                parts.append(f"SuperTrend ({filt})")
            if getattr(stack.vwap, "enabled", False):
                filt = "filter ON" if stack.vwap.apply_trade_filter else "filter OFF"
                parts.append(f"VWAP ({filt})")
            if getattr(stack.rolling_vwap, "enabled", False):
                filt = "filter ON" if stack.rolling_vwap.apply_trade_filter else "filter OFF"
                parts.append(f"Rolling VWAP {int(stack.rolling_vwap.period)} ({filt})")
            if getattr(stack.rsi, "enabled", False):
                filt = "filter ON" if stack.rsi.apply_trade_filter else "filter OFF"
                parts.append(
                    f"RSI {int(stack.rsi.period)} BUY&gt;{stack.rsi.buy_above:g} "
                    f"SELL&lt;{stack.rsi.sell_below:g} ({filt})"
                )
            if parts:
                ind_note = " · indicators: " + ", ".join(parts)

        signal_e, fill_e, sl_e, tp_e, pull_pct, is_pullback = TradeInspectDialog._pullback_levels(trade)
        if is_pullback and signal_e is not None and fill_e is not None:
            pct_txt = f"{pull_pct:g}%" if pull_pct is not None else "?"
            entry_line = (
                f"Signal entry {fmt(signal_e, True)} → "
                f"<b>fill {fmt(fill_e, True)}</b> "
                f"(pullback {pct_txt} of SL distance) · "
                f"SL {fmt(sl_e, True)} · TP {fmt(tp_e, True)} "
                f"<i>(TP from signal entry × RR)</i>"
            )
        else:
            entry_line = (
                f"Entry {fmt(trade.get('entry_time'))} @ {fmt(fill_e if fill_e is not None else trade.get('entry_price'), True)} · "
                f"SL {fmt(sl_e if sl_e is not None else trade.get('stop_loss'), True)} · "
                f"TP {fmt(tp_e if tp_e is not None else trade.get('target'), True)}"
            )

        return (
            f"<b>{fmt(trade.get('direction'))}</b> · {fmt(trade.get('timeframe'))} · "
            f"session <b>{fmt(trade.get('session'))}</b> · "
            f"{fmt(trade.get('exit_model'))} · outcome <b>{fmt(trade.get('outcome'))}</b>"
            f"{ind_note}<br>"
            f"{entry_line}<br>"
            f"Exit {fmt(trade.get('exit_time'))} @ {fmt(trade.get('exit_price'), True)} · "
            f"PnL {fmt(trade.get('pnl_usd'), True)} · bars {fmt(trade.get('bars_held'))} · "
            f"variant {fmt(trade.get('pattern_variant'))}"
        )

    def _draw_chart(self, fig, trade: dict, cfg) -> None:
        import numpy as np
        from matplotlib.patches import Rectangle
        from indicators.supertrend import compute_supertrend
        from indicators.vwap import compute_vwap
        from indicators.rolling_vwap import coerce_rolling_period, compute_rolling_vwap
        from indicators.rsi import coerce_rsi_period, compute_rsi

        ax = fig.add_subplot(111)
        self._ax = ax
        self._candles_df = None
        tf_folder = self._resolve_timeframe_folder(trade.get("timeframe"))
        entry_time = trade.get("entry_time")
        if entry_time is None:
            ax.text(0.5, 0.5, "No entry_time on this trade.", ha="center", va="center")
            ax.axis("off")
            self._set_indicator_panel_html(self._empty_indicator_panel_html())
            return
        if isinstance(entry_time, str):
            entry_time = datetime.fromisoformat(entry_time.replace("Z", ""))

        df, _ = backtest.load_candles_with_warmup(cfg, tf_folder)
        self._candles_df = df
        if df.height == 0:
            ax.text(0.5, 0.5, f"No candles for {cfg.symbol}/{tf_folder}", ha="center", va="center")
            ax.axis("off")
            self._set_indicator_panel_html(self._empty_indicator_panel_html())
            return

        times = df["datetime"].to_list()
        # Find entry bar index (nearest at/after entry_time)
        entry_idx = None
        for i, ts in enumerate(times):
            if ts == entry_time or (ts is not None and ts >= entry_time):
                entry_idx = i
                break
        if entry_idx is None:
            entry_idx = len(times) - 1

        signal_idx = max(0, entry_idx - 1)
        signal_time = trade_explain._dt(trade.get("signal_time"))
        if signal_time is not None:
            for i in range(entry_idx, -1, -1):
                if times[i] == signal_time:
                    signal_idx = i
                    break
        lookback = self._context_lookback()
        bars_held = trade.get("bars_held") or 0
        try:
            bars_held = int(bars_held)
        except (TypeError, ValueError):
            bars_held = 0
        start = max(0, signal_idx - max(self.BARS_BEFORE, lookback + 3))
        end = min(len(times), entry_idx + max(self.BARS_AFTER, bars_held + 3) + 1)
        window = df.slice(start, end - start)
        if window.height == 0:
            ax.text(0.5, 0.5, "Empty candle window.", ha="center", va="center")
            ax.axis("off")
            self._set_indicator_panel_html(self._empty_indicator_panel_html())
            return

        # Compute indicators on the FULL series (ATR / session VWAP need history),
        # then slice to the visible window so lines match the backtest filters.
        stack = self._indicator_stack
        show_st = bool(stack and getattr(stack.supertrend, "enabled", False))
        show_vwap = bool(stack and getattr(stack.vwap, "enabled", False))
        show_rolling_vwap = bool(stack and getattr(stack.rolling_vwap, "enabled", False))
        show_rsi = bool(stack and getattr(stack.rsi, "enabled", False))
        st_win = dir_win = vwap_win = rolling_win = rsi_win = None
        if show_st or show_vwap or show_rolling_vwap or show_rsi:
            high_all = df["high"].to_numpy()
            low_all = df["low"].to_numpy()
            close_all = df["close"].to_numpy()
            vol_all = df["volume"].to_numpy() if "volume" in df.columns else None
            if show_st:
                st_line, st_dir = compute_supertrend(
                    high_all, low_all, close_all,
                    atr_period=int(stack.supertrend.atr_period),
                    multiplier=float(stack.supertrend.multiplier),
                )
                st_win = st_line[start:end]
                dir_win = st_dir[start:end]
            if show_vwap:
                vwap_all = compute_vwap(high_all, low_all, close_all, vol_all, timestamps=times)
                vwap_win = vwap_all[start:end]
            if show_rolling_vwap:
                rolling_all = compute_rolling_vwap(
                    high_all, low_all, close_all, vol_all,
                    period=coerce_rolling_period(stack.rolling_vwap.period),
                )
                rolling_win = rolling_all[start:end]
            if show_rsi:
                rsi_all = compute_rsi(
                    close_all, period=coerce_rsi_period(stack.rsi.period),
                )
                rsi_win = rsi_all[start:end]

        w_times = window["datetime"].to_list()
        opens = window["open"].to_list()
        highs = window["high"].to_list()
        lows = window["low"].to_list()
        closes = window["close"].to_list()
        x = list(range(len(w_times)))

        local_signal = signal_idx - start
        local_entry = entry_idx - start

        ax_rsi = None
        if show_rsi:
            fig.clear()
            gs = fig.add_gridspec(2, 1, height_ratios=[3.2, 1.15], hspace=0.07)
            ax = fig.add_subplot(gs[0])
            ax_rsi = fig.add_subplot(gs[1], sharex=ax)
            self._ax = ax
            fig.set_size_inches(12.2, 7.8, forward=True)

        for i in x:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            up = c >= o
            color = "#188038" if up else "#D93025"
            ax.vlines(i, l, h, color=color, linewidth=1.0, zorder=2)
            body_bottom = min(o, c)
            body_h = max(abs(c - o), (max(highs) - min(lows)) * 0.001)
            face = "#188038" if up else "#D93025"
            ax.add_patch(Rectangle(
                (i - 0.35, body_bottom), 0.7, body_h,
                facecolor=face, edgecolor=face, linewidth=0.6, zorder=3,
            ))

        # SuperTrend: green = bullish, red = bearish (same as filter engine)
        st_plotted = False
        if st_win is not None and len(st_win) == len(x):
            st_label_used = False
            for i in range(len(x) - 1):
                a, b = st_win[i], st_win[i + 1]
                if a != a or b != b:  # NaN
                    continue
                bull = int(dir_win[i]) >= 0 if dir_win is not None else True
                col = "#34A853" if bull else "#EA4335"
                lbl = None
                if not st_label_used:
                    lbl = "SuperTrend"
                    st_label_used = True
                ax.plot([i, i + 1], [a, b], color=col, linewidth=2.2, zorder=6, label=lbl)
                st_plotted = True

        vwap_plotted = False
        if vwap_win is not None and len(vwap_win) == len(x):
            ys = [float(v) if v == v else np.nan for v in vwap_win]
            if any(v == v for v in ys):
                ax.plot(x, ys, color="#1A73E8", linewidth=2.0, linestyle="--", zorder=6, label="VWAP")
                vwap_plotted = True

        rolling_plotted = False
        if rolling_win is not None and len(rolling_win) == len(x):
            ys = [float(v) if v == v else np.nan for v in rolling_win]
            if any(v == v for v in ys):
                ax.plot(
                    x, ys, color="#9334E6", linewidth=2.0, linestyle=":",
                    zorder=6, label="Rolling VWAP",
                )
                rolling_plotted = True

        # Highlight signal (pattern) bar and entry bar
        y_vals = list(lows) + list(highs)
        if st_win is not None:
            y_vals.extend([float(v) for v in st_win if v == v])
        if vwap_win is not None:
            y_vals.extend([float(v) for v in vwap_win if v == v])
        if rolling_win is not None:
            y_vals.extend([float(v) for v in rolling_win if v == v])

        signal_e, fill_e, sl_e, tp_e, pull_pct, is_pullback = self._pullback_levels(trade)
        for px in (signal_e, fill_e, sl_e, tp_e):
            if px is not None:
                y_vals.append(float(px))

        y0, y1 = min(y_vals), max(y_vals)
        pad = (y1 - y0) * 0.04 if y1 > y0 else 1.0
        if 0 <= local_signal < len(x):
            ax.axvspan(local_signal - 0.45, local_signal + 0.45, color="#FFF2A8", alpha=0.55, zorder=1)
            ax.text(local_signal, y1 + pad * 0.2, "signal", ha="center", fontsize=8, color="#B06000")
        if 0 <= local_entry < len(x):
            ax.axvspan(local_entry - 0.45, local_entry + 0.45, color="#D2E3FC", alpha=0.55, zorder=1)
            ax.text(local_entry, y1 + pad * 0.55, "fill", ha="center", fontsize=8, color="#1967D2")
        ctx_rows = [{"datetime": t, "open": o, "high": h, "low": lo, "close": c}
                    for t, o, h, lo, c in zip(w_times, opens, highs, lows, closes)]
        ctx_is_buy = str(trade.get("direction") or "").upper() == "BUY"
        ctx_cfg = getattr(self._cfg, "strategy_config", None)
        ctx_rule, ctx = trade_explain.context_candles(ctx_rows, local_signal, lookback, ctx_is_buy, ctx_cfg)
        for cc in ctx:
            i = cc["index"]
            ax.axvspan(i - 0.45, i + 0.45, color=trade_explain.CONTEXT_BG, alpha=0.8, zorder=1)
            ax.text(i, cc["low"] - pad * 0.3, str(cc["offset"]), ha="center", va="top", fontsize=8,
                    fontweight="bold", color="#5E35B1", zorder=9)
            ax.scatter([i], [cc["price"]], s=26, zorder=8, edgecolors="white", linewidths=0.8,
                       color="#E37400" if cc.get("allowed") else "#188038" if cc["ok"] else "#D93025")
        if ctx:
            custom_rule = hammer_context_logic.custom.side_rule(ctx_cfg, ctx_is_buy) if ctx[0]["custom"] else None
            if custom_rule is None:
                ax.hlines(ctx[0]["level"], ctx[0]["index"] - 0.45, local_signal + 0.45, colors="#7E57C2",
                          linestyles="--", linewidth=1.3, zorder=7, label=f"Context: {ctx_rule}")
            else:
                if custom_rule.hammer_check:
                    ax.hlines(ctx[0]["level"], ctx[0]["index"] - 0.45, local_signal + 0.45, colors="#7E57C2",
                              linestyles="--", linewidth=1.3, zorder=7,
                              label=f"Custom: {custom_rule.source} {'≥ signal low' if ctx_is_buy else '≤ signal high'} "
                                    f"{ctx[0]['level']:,.2f}")
                if custom_rule.chain:
                    ax.plot([c["index"] for c in ctx], [c["price"] for c in ctx], color="#7E57C2",
                            linewidth=1.4, zorder=7,
                            label=f"Custom chain ({custom_rule.source}, "
                                  f"{'lower and lower' if ctx_is_buy else 'higher and higher'})")
                    for a, b in zip(ctx, ctx[1:]):
                        if b.get("step_ok") is False:
                            ax.plot([a["index"], b["index"]], [a["price"], b["price"]], zorder=7.5,
                                    color="#E37400" if b.get("allowed") else "#D93025", linewidth=2.2)
            ctx_ok, ctx_check = trade_explain.context_check(ctx_rows, local_signal, lookback, ctx_is_buy, ctx_cfg)
            if ctx_check:
                ax.plot([], [], " ", label=f"Context result: {ctx_check[-1][1].split(' — ')[0]}")

        if is_pullback and signal_e is not None and abs(signal_e - (fill_e or signal_e)) > 1e-9:
            ax.axhline(
                float(signal_e), color="#E37400", linewidth=1.2, linestyle="--",
                label=f"Signal entry {float(signal_e):,.2f}", zorder=5,
            )
            fill_label = "Fill entry"
            side_u = str(trade.get("direction", "")).upper()
            if pull_pct is not None:
                fill_label = (
                    f"Fill entry (−{pull_pct:g}% SL)"
                    if side_u == "BUY"
                    else f"Fill entry (+{pull_pct:g}% SL)"
                )
            if fill_e is not None:
                ax.axhline(
                    float(fill_e), color="#1967D2", linewidth=1.4, linestyle="-",
                    label=f"{fill_label} {float(fill_e):,.2f}", zorder=6,
                )
            # Bracket between signal entry and fill toward SL
            if fill_e is not None and 0 <= local_entry < len(x):
                x_br = local_entry + 0.55
                ax.annotate(
                    "",
                    xy=(x_br, float(fill_e)),
                    xytext=(x_br, float(signal_e)),
                    arrowprops=dict(arrowstyle="<->", color="#E37400", lw=1.2),
                    zorder=8,
                )
                mid = (float(signal_e) + float(fill_e)) / 2.0
                pct_lbl = f"{pull_pct:g}%→SL" if pull_pct is not None else "pullback"
                ax.text(
                    x_br + 0.15, mid, pct_lbl,
                    color="#E37400", fontsize=8, fontweight="bold", va="center", zorder=8,
                )
        elif fill_e is not None:
            ax.axhline(
                float(fill_e), color="#1967D2", linewidth=1.1, linestyle="--",
                label=f"Entry {float(fill_e):,.2f}", zorder=5,
            )
        if sl_e is not None:
            ax.axhline(
                float(sl_e), color="#D93025", linewidth=1.2, linestyle="-",
                label=f"SL {float(sl_e):,.2f}", zorder=5,
            )
        if tp_e is not None:
            ax.axhline(
                float(tp_e), color="#188038", linewidth=1.2, linestyle="-",
                label=f"TP {float(tp_e):,.2f}", zorder=5,
            )

        # Floating price tags on the right — easy to read on the chart
        self._draw_floating_price_tags(
            ax,
            trade=trade,
            x_right=len(x) - 0.2 if x else 0.0,
            signal_e=signal_e,
            fill_e=fill_e,
            sl_e=sl_e,
            tp_e=tp_e,
            pull_pct=pull_pct,
            is_pullback=is_pullback,
        )

        exit_time = trade.get("exit_time")
        exit_price = trade.get("exit_price")
        if exit_time is not None and exit_price is not None:
            if isinstance(exit_time, str):
                try:
                    exit_time = datetime.fromisoformat(exit_time.replace("Z", ""))
                except ValueError:
                    exit_time = None
            if exit_time is not None:
                for i, ts in enumerate(w_times):
                    if ts == exit_time or (ts is not None and ts >= exit_time):
                        ax.scatter([i], [float(exit_price)], marker="X", s=80, color="#5F6368",
                                   zorder=7, label="Exit")
                        break

        # Tick labels: sparse timestamps
        step = max(1, len(x) // 8)
        tick_x = x[::step]
        tick_lbl = [
            ts.strftime("%m-%d %H:%M") if hasattr(ts, "strftime") else str(ts)
            for ts in w_times[::step]
        ]
        ax.set_xlim(-1, len(x))
        ax.set_ylim(y0 - pad, y1 + pad * 1.8)
        ax.set_ylabel("Price")
        ax.grid(True, alpha=0.25)
        ax.legend(loc="upper left", fontsize=8, framealpha=0.9)

        rsi_plotted = False
        if ax_rsi is not None and rsi_win is not None and len(rsi_win) == len(x):
            rsi_ys = [float(v) if v == v else np.nan for v in rsi_win]
            period = coerce_rsi_period(stack.rsi.period)
            buy_lv = float(stack.rsi.buy_above)
            sell_lv = float(stack.rsi.sell_below)
            ax_rsi.plot(x, rsi_ys, color="#E37400", linewidth=1.8, zorder=4, label=f"RSI {period}")
            ax_rsi.axhline(
                buy_lv, color="#188038", linestyle="--", linewidth=1.1, zorder=3,
                label=f"BUY if > {buy_lv:g}",
            )
            ax_rsi.axhline(
                sell_lv, color="#D93025", linestyle="--", linewidth=1.1, zorder=3,
                label=f"SELL if < {sell_lv:g}",
            )
            ax_rsi.axhline(50.0, color="#9AA0A6", linestyle=":", linewidth=0.8, zorder=2)
            if 0 <= local_signal < len(x):
                ax_rsi.axvspan(
                    local_signal - 0.45, local_signal + 0.45,
                    color="#FFF2A8", alpha=0.55, zorder=1,
                )
                rv = rsi_ys[local_signal]
                if rv == rv:
                    ax_rsi.scatter(
                        [local_signal], [rv], color="#E37400", s=36, zorder=6,
                    )
                    ax_rsi.annotate(
                        f"{rv:.1f}",
                        (local_signal, rv),
                        textcoords="offset points", xytext=(6, 6),
                        fontsize=8, color="#B06000", fontweight="bold",
                    )
                    rsi_plotted = True
            if 0 <= local_entry < len(x):
                ax_rsi.axvspan(
                    local_entry - 0.45, local_entry + 0.45,
                    color="#D2E3FC", alpha=0.45, zorder=1,
                )
            ax_rsi.set_ylim(-2, 102)
            ax_rsi.set_ylabel("RSI")
            ax_rsi.set_xlim(-1, len(x))
            ax_rsi.set_yticks([0, 30, 50, 70, 100])
            ax_rsi.grid(True, alpha=0.25)
            ax_rsi.legend(loc="upper left", fontsize=7, framealpha=0.9, ncol=3)
            ax.tick_params(labelbottom=False)
            ax_rsi.set_xticks(tick_x)
            ax_rsi.set_xticklabels(tick_lbl, rotation=25, ha="right", fontsize=8)
        else:
            ax.set_xticks(tick_x)
            ax.set_xticklabels(tick_lbl, rotation=25, ha="right", fontsize=8)

        direction = trade.get("direction") or ""
        ind_title = []
        if show_st:
            ind_title.append("ST" + ("✓" if st_plotted else "?"))
        if show_vwap:
            ind_title.append("VWAP" + ("✓" if vwap_plotted else "?"))
        if show_rolling_vwap:
            ind_title.append("RVWAP" + ("✓" if rolling_plotted else "?"))
        if show_rsi:
            ind_title.append("RSI" + ("✓" if rsi_plotted else "?"))
        ind_sfx = (" + " + "/".join(ind_title)) if ind_title else ""
        ax.set_title(
            f"{cfg.symbol} {tf_folder} — {direction} — prior + signal + exit{ind_sfx}",
            fontsize=11,
        )
        if ax_rsi is None:
            fig.tight_layout()
        else:
            fig.subplots_adjust(left=0.07, right=0.985, top=0.93, bottom=0.11, hspace=0.08)

        # Side panel: numeric indicator values at signal + entry bars
        def _at(arr, idx):
            if arr is None or idx is None or idx < 0 or idx >= len(arr):
                return None
            try:
                v = arr[idx]
                return float(v) if v == v else None
            except (TypeError, ValueError, IndexError):
                return None

        def _dir_at(arr, idx):
            if arr is None or idx is None or idx < 0 or idx >= len(arr):
                return None
            try:
                return int(arr[idx])
            except (TypeError, ValueError, IndexError):
                return None

        self._set_indicator_panel_html(
            self._build_indicator_panel_html(
                trade,
                stack,
                close_sig=_at(closes, local_signal),
                close_ent=_at(closes, local_entry),
                signal_ts=w_times[local_signal] if 0 <= local_signal < len(w_times) else None,
                entry_ts=w_times[local_entry] if 0 <= local_entry < len(w_times) else None,
                st_sig=_at(st_win, local_signal),
                st_ent=_at(st_win, local_entry),
                dir_sig=_dir_at(dir_win, local_signal),
                dir_ent=_dir_at(dir_win, local_entry),
                vwap_sig=_at(vwap_win, local_signal),
                vwap_ent=_at(vwap_win, local_entry),
                rolling_sig=_at(rolling_win, local_signal),
                rolling_ent=_at(rolling_win, local_entry),
                rsi_sig=_at(rsi_win, local_signal),
                rsi_ent=_at(rsi_win, local_entry),
            )
        )

    def _draw_pen_color(self) -> str:
        return getattr(self, "_draw_color", "#F9AB00") or "#F9AB00"

    def _refresh_color_preview(self) -> None:
        c = self._draw_pen_color()
        if hasattr(self, "_color_preview"):
            border = "#5F6368" if c.upper() in ("#FFFFFF", "#FFF") else "#202124"
            self._color_preview.setStyleSheet(
                f"QPushButton {{ background-color: {c}; border: 2px solid {border}; "
                f"border-radius: 3px; }}"
            )
            self._color_preview.setToolTip(f"Current color {c} — click for full palette")

    def _set_draw_color(self, hex_color: str) -> None:
        if not hex_color:
            return
        if not str(hex_color).startswith("#"):
            hex_color = "#" + str(hex_color)
        self._draw_color = str(hex_color).upper()
        # Sync swatch checked state (custom colors may not be in palette)
        matched = False
        for c, btn in getattr(self, "_color_swatch_buttons", {}).items():
            on = c.upper() == self._draw_color
            btn.setChecked(on)
            matched = matched or on
        if not matched:
            for btn in getattr(self, "_color_swatch_buttons", {}).values():
                btn.setChecked(False)
        self._refresh_color_preview()

    def _pick_custom_color(self) -> None:
        initial = QColor(self._draw_pen_color())
        chosen = QColorDialog.getColor(initial, self, "Drawing color")
        if chosen.isValid():
            self._set_draw_color(chosen.name())

    def _set_draw_mode(self, mode: str) -> None:
        self._draw_mode = mode
        self._cancel_pending()
        hints = {
            "cursor": "Cursor: hover for price · use toolbar to pan/zoom",
            "hline": "H-Line: click once on the chart to place a horizontal line",
            "vline": "V-Line: click once to place a vertical line",
            "trend": "Trendline: click start point, then end point",
            "ray": "Ray: click start, then direction — extends across the chart",
        }
        if hasattr(self, "_draw_hint"):
            self._draw_hint.setText(hints.get(mode, ""))
        if self._canvas is not None:
            self._canvas.setCursor(Qt.CrossCursor if mode != "cursor" else Qt.ArrowCursor)
            self._canvas.setFocus()

    def _install_draw_events(self) -> None:
        if self._canvas is None or self._ax is None:
            return
        self._disconnect_draw_events()
        self._cid_click = self._canvas.mpl_connect("button_press_event", self._on_draw_click)
        self._cid_move = self._canvas.mpl_connect("motion_notify_event", self._on_draw_move)
        self._cid_key = self._canvas.mpl_connect("key_press_event", self._on_draw_key)
        self._canvas.setFocus()

    def _disconnect_draw_events(self) -> None:
        if self._canvas is None:
            return
        for attr in ("_cid_click", "_cid_move", "_cid_key"):
            cid = getattr(self, attr, None)
            if cid is not None:
                try:
                    self._canvas.mpl_disconnect(cid)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _data_xy(self, event):
        if event is None or event.inaxes is not self._ax:
            return None
        if event.xdata is None or event.ydata is None:
            return None
        return float(event.xdata), float(event.ydata)

    def _clear_preview(self) -> None:
        for art in self._preview_artists:
            try:
                art.remove()
            except Exception:
                pass
        self._preview_artists = []

    def _cancel_pending(self) -> None:
        self._pending_point = None
        self._clear_preview()
        if self._canvas is not None:
            self._canvas.draw_idle()

    def _on_draw_key(self, event) -> None:
        key = (event.key or "").lower()
        if key == "escape":
            self._cancel_pending()
            if "cursor" in self._draw_mode_buttons:
                self._draw_mode_buttons["cursor"].setChecked(True)
            self._set_draw_mode("cursor")
        elif key in ("backspace", "delete"):
            self._undo_drawing()
        elif key in ("up", "left"):
            self._navigate(-1)
        elif key in ("down", "right"):
            self._navigate(1)

    def _on_draw_move(self, event) -> None:
        xy = self._data_xy(event)
        if xy is None:
            return
        x, y = xy
        if hasattr(self, "_coord_label"):
            self._coord_label.setText(f"Bar ≈ {x:.1f}   Price {y:,.2f}")

        # Crosshair
        if self._ax is not None:
            if self._crosshair_h is None:
                self._crosshair_h = self._ax.axhline(
                    y, color="#9AA0A6", linewidth=0.7, linestyle=":", alpha=0.85, zorder=20,
                )
                self._crosshair_v = self._ax.axvline(
                    x, color="#9AA0A6", linewidth=0.7, linestyle=":", alpha=0.85, zorder=20,
                )
            else:
                self._crosshair_h.set_ydata([y, y])
                self._crosshair_v.set_xdata([x, x])

        # Live preview for 2-click tools
        pen = self._draw_pen_color()
        if self._pending_point is not None and self._draw_mode in ("trend", "ray"):
            self._clear_preview()
            x0, y0 = self._pending_point
            if self._draw_mode == "trend":
                (ln,) = self._ax.plot(
                    [x0, x], [y0, y], color=pen, linewidth=1.4, linestyle="--",
                    alpha=0.8, zorder=19,
                )
                self._preview_artists.append(ln)
            else:
                xs, ys = self._extend_ray(x0, y0, x, y)
                (ln,) = self._ax.plot(
                    xs, ys, color=pen, linewidth=1.4, linestyle="--",
                    alpha=0.8, zorder=19,
                )
                self._preview_artists.append(ln)
        if self._canvas is not None:
            self._canvas.draw_idle()

    def _on_draw_click(self, event) -> None:
        if event.button != 1:
            return
        # Don't draw while using nav pan/zoom tools
        if getattr(self, "_nav", None) is not None:
            mode = getattr(self._nav, "mode", "")
            if mode:
                return
        if self._draw_mode == "cursor":
            return
        xy = self._data_xy(event)
        if xy is None:
            return
        x, y = xy
        pen = self._draw_pen_color()

        if self._draw_mode == "hline":
            self._add_hline(y)
            return
        if self._draw_mode == "vline":
            self._add_vline(x)
            return
        if self._draw_mode in ("trend", "ray"):
            if self._pending_point is None:
                self._pending_point = (x, y)
                (mk,) = self._ax.plot(
                    [x], [y], marker="o", markersize=5, color=pen, zorder=19,
                )
                self._preview_artists.append(mk)
                self._canvas.draw_idle()
                if hasattr(self, "_draw_hint"):
                    self._draw_hint.setText("Click the second point… (Esc to cancel)")
            else:
                x0, y0 = self._pending_point
                if self._draw_mode == "trend":
                    self._add_trendline(x0, y0, x, y)
                else:
                    self._add_ray(x0, y0, x, y)
                self._cancel_pending()
                if hasattr(self, "_draw_hint"):
                    self._draw_hint.setText(
                        "Trendline: click start, then end"
                        if self._draw_mode == "trend"
                        else "Ray: click start, then direction — extends across the chart"
                    )

    def _extend_ray(self, x0, y0, x1, y1):
        """Extend segment through axes limits (TradingView-style ray both ways)."""
        xlim = self._ax.get_xlim()
        ylim = self._ax.get_ylim()
        dx = x1 - x0
        dy = y1 - y0
        if abs(dx) < 1e-12 and abs(dy) < 1e-12:
            return [x0, x1], [y0, y1]
        if abs(dx) < 1e-12:
            return [x0, x0], [ylim[0], ylim[1]]
        m = dy / dx
        b = y0 - m * x0
        xs = [xlim[0], xlim[1]]
        ys = [m * xs[0] + b, m * xs[1] + b]
        return xs, ys

    def _commit_artists(self, artists, note: str = "") -> None:
        self._user_drawings.append(artists)
        if self._canvas is not None:
            self._canvas.draw_idle()
        if note and hasattr(self, "_coord_label"):
            self._coord_label.setText(note)

    def _add_hline(self, y: float) -> None:
        pen = self._draw_pen_color()
        ln = self._ax.axhline(y, color=pen, linewidth=1.5, linestyle="-", zorder=18)
        txt = self._ax.text(
            self._ax.get_xlim()[1], y, f"  {y:,.2f}",
            color=pen, fontsize=8, va="center", ha="left", zorder=18,
            clip_on=False,
        )
        self._commit_artists([ln, txt], f"H-Line @ {y:,.2f}")

    def _add_vline(self, x: float) -> None:
        pen = self._draw_pen_color()
        ln = self._ax.axvline(x, color=pen, linewidth=1.3, linestyle="--", zorder=18)
        self._commit_artists([ln], f"V-Line @ bar {x:.1f}")

    def _add_trendline(self, x0, y0, x1, y1) -> None:
        pen = self._draw_pen_color()
        (ln,) = self._ax.plot(
            [x0, x1], [y0, y1], color=pen, linewidth=1.8, zorder=18,
        )
        (a,) = self._ax.plot([x0], [y0], marker="o", markersize=4, color=pen, zorder=18)
        (b,) = self._ax.plot([x1], [y1], marker="o", markersize=4, color=pen, zorder=18)
        self._commit_artists([ln, a, b], f"Trendline {y0:,.2f} → {y1:,.2f}")

    def _add_ray(self, x0, y0, x1, y1) -> None:
        pen = self._draw_pen_color()
        xs, ys = self._extend_ray(x0, y0, x1, y1)
        (ln,) = self._ax.plot(xs, ys, color=pen, linewidth=1.6, zorder=18)
        (a,) = self._ax.plot([x0], [y0], marker="o", markersize=4, color=pen, zorder=18)
        (b,) = self._ax.plot([x1], [y1], marker="o", markersize=4, color=pen, zorder=18)
        self._commit_artists([ln, a, b], f"Ray {y0:,.2f} → {y1:,.2f}")

    def _undo_drawing(self) -> None:
        if not self._user_drawings:
            return
        arts = self._user_drawings.pop()
        for art in arts:
            try:
                art.remove()
            except Exception:
                pass
        if self._canvas is not None:
            self._canvas.draw_idle()

    def _clear_drawings(self) -> None:
        self._cancel_pending()
        while self._user_drawings:
            self._undo_drawing()

    @staticmethod
    def _resolve_timeframe_folder(raw) -> str:
        if not raw:
            return "1hour"
        s = str(raw)
        reverse = {v: v for v in TIMEFRAME_TO_FOLDER.values()}
        reverse.update(TIMEFRAME_TO_FOLDER)
        return reverse.get(s, s)


class ClickableImageLabel(QLabel):
    """A QLabel that opens the full-resolution chart when clicked."""

    def __init__(self, path: str, title: str, dashboard: "BacktestDashboard"):
        super().__init__()
        self.path = path
        self.title = title
        self.dashboard = dashboard
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.dashboard is not None:
            self.dashboard.open_zoomed_chart(self.path, self.title)
            event.accept()
            return
        super().mousePressEvent(event)


# ============================================================================
# CHECKBOX TICK-MARK ICON
# ----------------------------------------------------------------------------
# A Qt stylesheet checkbox indicator can only be given a flat colour on
# its own, which reads as an empty coloured square rather than an
# obviously "checked" box. This draws a small white tick-mark PNG at
# startup and registers it under the "checkicon:" search prefix used by
# QCheckBox::indicator:checked in STYLESHEET above. Purely cosmetic --
# no effect on any field value or behaviour.
# ============================================================================
def _generate_checkmark_icon() -> str:
    icon_dir = os.path.join(tempfile.gettempdir(), "hammer_dashboard_assets")
    os.makedirs(icon_dir, exist_ok=True)
    icon_path = os.path.join(icon_dir, "checkmark.png")

    size = 32
    image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor("#FFFFFF"))
    pen.setWidth(4)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    tick = QPolygonF([QPointF(7, 17), QPointF(13, 23), QPointF(25, 9)])
    painter.drawPolyline(tick)
    painter.end()

    image.save(icon_path, "PNG")
    return icon_dir


# ============================================================================
# ENTRY POINT
# ============================================================================
def launch(app=None) -> None:
    """Start the Qt dashboard. Used by python dashboard.py and by frozen main.py."""
    from hammer_boot import boot_log, write_crash

    boot_log("launch: start")
    # Never inherit offscreen/minimal platform from CI smoke or parent env
    os.environ.pop("QT_QPA_PLATFORM", None)

    if sys.platform == "darwin":
        # Discard any legacy dock layout before Qt reads it (prevents off-screen float restore).
        _early_settings = QSettings("HammerDashboard", "BacktestDashboard")
        _early_settings.remove("window/dockState")
        del _early_settings

    try:
        if app is None:
            if getattr(sys, "frozen", False):
                from PySide6.QtGui import QGuiApplication

                _soft_gl = (os.environ.get("HAMMER_SOFTWARE_OPENGL") or "").strip().lower()
                if _soft_gl in ("1", "true", "yes", "on"):
                    QGuiApplication.setAttribute(Qt.ApplicationAttribute.AA_UseSoftwareOpenGL, True)
                    boot_log("launch: AA_UseSoftwareOpenGL set (HAMMER_SOFTWARE_OPENGL)")
                else:
                    boot_log("launch: hardware OpenGL (default)")
            boot_log("launch: QApplication() ...")
            app = QApplication.instance() or QApplication(sys.argv)
            boot_log("launch: QApplication OK")
            # Fusion avoids black/blank chrome on some Windows + Qt6 GPU paths
            if sys.platform.startswith("win"):
                try:
                    app.setStyle("Fusion")
                    boot_log("launch: Fusion style")
                except Exception as style_exc:
                    boot_log(f"launch: Fusion style skipped: {style_exc}")
        else:
            boot_log("launch: using existing QApplication")
            if sys.platform.startswith("win"):
                try:
                    app.setStyle("Fusion")
                except Exception:
                    pass
    except Exception as exc:
        boot_log(f"launch: QApplication FAILED: {exc}")
        write_crash(exc)
        raise

    QDir.addSearchPath("checkicon", _generate_checkmark_icon())
    app.setStyleSheet(STYLESHEET)

    # Custom app icon: logo.ico or app_icon.ico next to the app / bundled via PyInstaller datas.
    for icon_filename in ("logo.ico", "app_icon.ico", "app_icon.png", "logo.png"):
        icon_path = get_asset_path(icon_filename)
        if os.path.exists(icon_path):
            app_icon = QIcon(icon_path)
            app.setWindowIcon(app_icon)
            break

    try:
        boot_log("launch: BacktestDashboard() ...")
        window = BacktestDashboard()
        boot_log("launch: BacktestDashboard OK")
    except Exception as exc:
        boot_log(f"launch: BacktestDashboard FAILED: {exc}")
        write_crash(exc)
        raise

    if not app.windowIcon().isNull():
        window.setWindowIcon(app.windowIcon())
    boot_log("launch: window.show() ...")
    window.show()
    boot_log("launch: app.exec() ...")
    sys.exit(app.exec())


if __name__ == "__main__":
    launch()
