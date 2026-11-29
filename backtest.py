"""
backtest.py
===========
Advanced Hammer-Candle Strategy Backtest Engine -- POLARS + VECTORIZED VERSION.

WHAT CHANGED FROM THE PREVIOUS VERSION
----------------------------------------
1. Data loading now uses Polars (pl.read_csv / pl.concat) instead of the
   Python `csv` module -- reading, deduplicating, sorting, and filtering
   hundreds of thousands of rows is done with Polars' native (Rust-backed)
   engine instead of Python-level row loops. This is dramatically faster
   on large multi-year datasets.

2. The forward-walk exit simulation (the single most expensive part of
   any backtest -- "did SL or Target get hit first?") is now done with
   NumPy array operations (cummin/cummax + argmax) per trade, instead of
   a candle-by-candle Python for-loop. This replaces an O(n) Python loop
   per trade with an O(n) NumPy C-loop per trade -- typically 20-100x
   faster in practice, since NumPy's vectorized comparisons and
   accumulate functions run in compiled code, not the Python interpreter.

   HONEST NOTE ON "FULL" VECTORIZATION: true single-shot vectorization
   across ALL trades simultaneously (one array operation covering every
   trade at once) is not meaningfully possible here without padding every
   trade's forward-scan window to a fixed-size matrix (trades x max_scan),
   which would use enormous memory for large datasets and produce no real
   speed benefit over the per-trade NumPy approach used here. What IS
   vectorized: every per-candle comparison and every metric aggregation
   -- nothing loops candle-by-candle in pure Python anymore.

3. ALL metrics computation (win rate, profit factor, drawdown, Sharpe,
   Sortino, streaks, and every by-year/by-month/by-timeframe/by-direction
   breakdown) is now done with Polars group_by().agg() expressions
   instead of manual Python loops summing lists.

4. Skipped-trade handling is now explicit and reported everywhere: every
   signal logic.py rejected (ignored_signals), every signal skipped due
   to trade overlap (SKIPPED_OVERLAP), and every trade that ran out of
   future data before resolving (STILL_OPEN) are all counted, exported,
   and included in every metrics table's totals so nothing silently
   disappears from your record.

WHAT DID NOT CHANGE
----------------------
This is still a PURE EXECUTOR of logic.py's rules. Hammer detection,
entry price, stop loss, and target calculation are 100% logic.py's
job, imported and called unchanged. This file only simulates what
happens AFTER a signal is generated, and computes metrics from the
result. The three exit-ambiguity models (worst_case / best_case /
candle_bias) and the overlap / position-sizing config switches all work
exactly as before -- only the internal implementation is now Polars +
NumPy instead of pure Python.

--------------------------------------------------------------------------
OUTPUT FILES (all CSV, ready for Excel/Numbers import)
--------------------------------------------------------------------------
    output/<run_name>/trade_ledger.csv          -- every trade, every field
    output/<run_name>/ignored_signals.csv        -- every signal logic.py
                                                     rejected + why
    output/<run_name>/skipped_overlap.csv        -- every signal skipped
                                                     due to an already-open
                                                     trade (per exit model)
    output/<run_name>/still_open.csv             -- every trade that never
                                                     resolved within the
                                                     scan window
    output/<run_name>/summary_overall.csv        -- one row per exit model
    output/<run_name>/summary_by_year.csv        -- year x exit model
    output/<run_name>/summary_by_month.csv       -- year-month x exit model
    output/<run_name>/summary_by_timeframe.csv   -- timeframe x exit model
    output/<run_name>/summary_by_direction.csv   -- BUY/SELL x exit model
    output/<run_name>/summary_by_session.csv     -- Asian/London/US x exit model (IC Markets server time)
"""

import collections
import contextvars
import hashlib
import os
import sys
import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import List, Dict, Optional, Tuple, Any

import numpy as np
import polars as pl

import logic  # hammer pattern rules
import doji_logic
import hammer_context_logic
from strategy import engulfing as engulfing_logic
from strategy import hammer_with_candles_35_logic as hwc35_logic
from strategy import hammer_with_candles_logic as hwc_logic
from strategy import marubozu_candle as marubozu_logic
import data_paths
import run_manifest
import sessions
import version
from indicators.config import IndicatorStackConfig
from indicators.filter import apply_indicator_filters


# ============================================================================
# SECTION 1: BACKTEST CONFIG -- everything you'd want to change is here
# ============================================================================

class PositionSizingMode(Enum):
    FIXED_UNITS = "FIXED_UNITS"
    FIXED_RISK_USD = "FIXED_RISK_USD"
    PERCENT_OF_EQUITY = "PERCENT_OF_EQUITY"


class ExitModel(Enum):
    WORST_CASE = "worst_case"     # SL assumed hit first when both in range
    BEST_CASE = "best_case"       # Target assumed hit first when both in range
    CANDLE_BIAS = "candle_bias"   # tiebreak using the exit candle's own color


class MarketDataSource(Enum):
    """Which on-disk tree to backtest."""
    SPOT = "spot"         # data/spot/<symbol> (falls back to legacy data/<symbol>)
    FUTURES = "futures"   # data/futures/<symbol>
    BOTH = "both"         # run spot and futures (whichever exist)


ALL_EXIT_MODELS = [ExitModel.WORST_CASE, ExitModel.BEST_CASE, ExitModel.CANDLE_BIAS]


@dataclass
class BacktestConfig:
    # ---- pattern selection ----
    # "hammer" -> logic.py | "doji" -> doji_logic.py | "engulfing" -> strategy/engulfing.py
    pattern_type: str = "hammer"

    # ---- data location ----
    data_root: str = "data"          # matches fetcher.py's OUTPUT_ROOT
    symbol: str = "XAUUSD"
    # When spot and futures both exist, pick which to backtest (default: spot).
    market_data: MarketDataSource = MarketDataSource.SPOT

    # ---- fetcher.py label -> logic.py label mapping ----
    # fetcher.py folders are named "3min","5min","10min","15min","30min","1hour"
    # logic.py's timeframe_settings dict uses "3m","5m","10m","15m","30m","1h"
    # This bridges the two WITHOUT modifying either file.
    timeframe_folder_to_logic_label: Dict[str, str] = field(default_factory=lambda: {
        "1min": "1m", "3min": "3m", "5min": "5m", "10min": "10m",
        "15min": "15m", "30min": "30m", "1hour": "1h",
    })

    # ---- which timeframes to backtest (folder names, matching fetcher.py) ----
    timeframes_to_test: List[str] = field(default_factory=lambda: [
        "1min", "3min", "5min", "10min", "15min", "30min", "1hour"
    ])

    # ---- date range filter (None = use everything available) ----
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None

    # ---- strategy config (logic.StrategyConfig for hammer,
    #      doji_logic.DojiStrategyConfig for Doji, or
    #      engulfing_logic.EngulfingConfig for Engulfing) ----
    strategy_config: object = field(default_factory=lambda: logic.StrategyConfig())

    # ---- optional indicator filters (SuperTrend, VWAP, …) ----
    indicator_stack: IndicatorStackConfig = field(default_factory=IndicatorStackConfig)

    # ---- forward-walk limit ----
    # Maximum number of FUTURE candles to scan looking for SL/Target hit
    # before giving up and marking the trade "STILL_OPEN". Prevents
    # runaway scans on trades that never resolve. Set high (e.g. 5000)
    # for higher timeframes, since a stale 1h trade could take weeks.
    max_forward_candles: int = 5000
    # Optional RR-based stop management, shared by every pattern.
    trailing_stop_enabled: bool = False
    trailing_break_even_rr: float = 1.0
    trailing_lock_rr: float = 0.0
    trailing_distance_rr: float = 1.0
    break_even_stop_enabled: bool = False
    break_even_trigger_rr: float = 1.0

    # ---- position sizing ----
    position_sizing_mode: PositionSizingMode = PositionSizingMode.FIXED_RISK_USD
    position_size: float = 1.0              # used when mode = FIXED_UNITS
    fixed_risk_usd: float = 100.0            # used when mode = FIXED_RISK_USD
    risk_pct_of_equity: float = 1.0          # used when mode = PERCENT_OF_EQUITY (percent, e.g. 1.0 = 1%)
    starting_capital: float = 10000.0
    # Dollar P/L for a one-price-unit move of one position unit. Set this
    # from the broker's contract specification (for example, XAUUSD lots are
    # commonly 100, but broker contracts vary).
    usd_per_price_unit: float = 1.0

    # ---- SAFETY CAPS for PERCENT_OF_EQUITY sizing ----
    # PERCENT_OF_EQUITY compounds every trade's position size off the
    # CURRENT running equity. With a large number of signals (tens of
    # thousands, realistic for 3m/5m data across years) and ANY sustained
    # positive edge, compounding across that many trades is mathematically
    # guaranteed to produce astronomical numbers -- e.g. a modest 0.13R
    # average edge per trade compounded 65,000 times produces a growth
    # factor of ~10^36. This is correct arithmetic, not a bug -- but it is
    # NOT a realistic simulation of real trading, since no real account
    # can compound uninterrupted through tens of thousands of trades
    # without hitting margin limits, liquidity limits, broker position
    # caps, or slippage that erodes the edge (none of which a backtest
    # naturally models). Two safeguards are applied so results stay in a
    # realistic, readable range instead of overflowing:
    #   1. equity_floor_usd: if running equity drops to/below this, all
    #      further trades in that exit-model's simulation are sized at
    #      ZERO (treated as blown/halted).
    #   2. max_equity_multiple: running equity is HARD-CAPPED at this
    #      multiple of starting_capital (e.g. 50 = equity can never be
    #      simulated above 50x your starting capital, gains beyond that
    #      are not compounded further). This keeps PERCENT_OF_EQUITY
    #      results bounded and interpretable at high trade counts. If you
    #      deliberately want to see uncapped theoretical compounding,
    #      raise this very high (e.g. 1e12) -- but treat any result that
    #      large as a mathematical artifact of trade COUNT, not a
    #      realistic account projection. FIXED_RISK_USD sizing is
    #      immune to this issue entirely (no compounding), and is the
    #      more realistic default for very high trade count backtests.
    equity_floor_usd: float = 0.0
    max_equity_multiple: float = 50.0

    # ---- overlap handling ----
    allow_overlapping_trades: bool = False

    # ---- session / time-of-day filter ----
    # Subset of sessions.SESSION_ORDER; default all three = no session filter.
    sessions_enabled: List[str] = field(default_factory=lambda: [
        "Asian", "London", "US",
    ])
    # Clock for Asian/London/US buckets: "broker" (CSV/MT5) or "ist" (India).
    session_clock: str = "broker"
    # IC Markets UTC offset for IST conversion; None = auto from bar date (US DST).
    broker_utc_offset_hours: Optional[float] = None
    # Optional allow-list of IST clock times (independent of session checkboxes).
    ist_time_filter_enabled: bool = False
    ist_time_start: str = "00:00"
    ist_time_end: str = "23:59"

    # ---- costs (set to 0 to ignore, fully optional) ----
    commission_per_trade: float = 0.0        # flat $ per trade (round turn)
    slippage_usd: float = 0.0                # flat $ added to unfavorable side of entry/exit
    spread_price_units: float = 0.0          # bid/ask spread in price units (round turn)

    # ---- output ----
    output_root: str = "output"
    run_name: str = "backtest_run"


# ============================================================================
# SECTION 2: DATA LOADING (Polars -- reads fetcher.py's CSV output structure)
# ============================================================================

# Spot / futures live under data/spot/<symbol> and data/futures/<symbol>.
# Legacy client layout is data/<symbol>. All loaders accept either.
_MARKET_SUBFOLDERS = ("spot", "futures")


def _default_data_anchor() -> str:
    """Install root (stub folder) — same idea as dashboard.get_app_dir()."""
    try:
        from update.paths import install_root

        return install_root()
    except Exception:
        if getattr(sys, "frozen", False):
            return os.path.dirname(sys.executable)
        return os.path.dirname(os.path.abspath(__file__))


def resolve_data_root(data_root: str, anchor_dir: Optional[str] = None) -> str:
    """
    Make data_root absolute and stable across launch cwd.

    Relative paths (e.g. "data") are resolved against the app/package
    directory first, then the process cwd. This fixes the common failure
    where CSVs "aren't detected" until restart when the dashboard was
    launched from a different working directory.
    """
    raw = (data_root or "").strip() or "data"
    raw = os.path.expanduser(raw)
    if os.path.isabs(raw):
        return os.path.normpath(raw)

    anchor = anchor_dir or _default_data_anchor()
    candidate_app = os.path.normpath(os.path.join(anchor, raw))
    candidate_cwd = os.path.normpath(os.path.abspath(raw))
    if os.path.isdir(candidate_app):
        return candidate_app
    if os.path.isdir(candidate_cwd):
        return candidate_cwd
    return candidate_app


def resolve_symbol_folder(data_root: str, symbol: str) -> str:
    """
    Return the on-disk symbol folder name: exact name in any case, else the same
    symbol with a broker suffix (XAUUSD ↔ XAUUSD.r / XAUUSDm). The real directory
    name from listdir is returned, so path joins work on case-sensitive disks too.
    """
    sym = (symbol or "").strip()
    if not sym:
        return sym
    return data_paths.find_symbol_folder(data_root, [sym]) or sym


def _data_parent_root(data_root: str) -> str:
    """
    If data_root is …/spot or …/futures, return the parent so we can switch
    markets without the user re-picking the folder.
    """
    root = os.path.normpath(data_root)
    if os.path.basename(root).lower() in _MARKET_SUBFOLDERS:
        parent = os.path.dirname(root)
        return parent or root
    return root


def resolve_symbol_data_root(
    data_root: str,
    symbol: str,
    *,
    anchor_dir: Optional[str] = None,
    preferred: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Locate the folder that actually contains <symbol>/<timeframe>/ CSVs.

    Supports:
      data_root/<symbol>/…                 (legacy — treated as spot)
      data_root/spot/<symbol>/…            (Fetch spot)
      data_root/futures/<symbol>/…         (Fetch futures)

    preferred: "spot" | "futures" | "both" (or MarketDataSource).
    "both" resolves like spot for a single path (use expand_market_targets
    to run both). If data_root already points at spot/ or futures/, the
    parent is used as the search base so switching still works.

    Returns (effective_data_root, on_disk_symbol).
    """
    root = resolve_data_root(data_root, anchor_dir=anchor_dir)
    sym = (symbol or "").strip()
    if not sym:
        return root, sym

    if isinstance(preferred, MarketDataSource):
        pref = preferred.value
    else:
        pref = (preferred or MarketDataSource.SPOT.value).strip().lower()
    # Compat with older presets / labels
    if pref in ("", "none", "default", "auto", "legacy"):
        pref = MarketDataSource.SPOT.value
    if pref == MarketDataSource.BOTH.value:
        pref = MarketDataSource.SPOT.value

    parent = _data_parent_root(root)

    def _from_market(market: str) -> Optional[Tuple[str, str]]:
        market_root = os.path.join(parent, market)
        if not os.path.isdir(market_root):
            return None
        nested_sym = resolve_symbol_folder(market_root, sym)
        if os.path.isdir(os.path.join(market_root, nested_sym)):
            return market_root, nested_sym
        return None

    def _from_legacy() -> Optional[Tuple[str, str]]:
        direct_sym = resolve_symbol_folder(parent, sym)
        if os.path.isdir(os.path.join(parent, direct_sym)):
            return parent, direct_sym
        return None

    if pref == MarketDataSource.FUTURES.value:
        hit = _from_market("futures")
        if hit:
            return hit
        fut_root = os.path.join(parent, "futures")
        return fut_root, resolve_symbol_folder(
            fut_root if os.path.isdir(fut_root) else parent, sym,
        )

    # SPOT (default): prefer data/spot/<symbol>, else legacy data/<symbol>
    hit = _from_market("spot")
    if hit:
        return hit
    hit = _from_legacy()
    if hit:
        return hit
    spot_root = os.path.join(parent, "spot")
    return spot_root, resolve_symbol_folder(
        spot_root if os.path.isdir(spot_root) else parent, sym,
    )


def expand_market_targets(
    data_root: str,
    symbol: str,
    market_data: Optional[Any] = None,
    *,
    anchor_dir: Optional[str] = None,
) -> List[Tuple[str, str, str]]:
    """
    Markets to backtest: [(label, effective_root, symbol), …].

    Spot includes legacy data/<symbol>. Futures is data/futures/<symbol>.
    Both returns every market that actually has a symbol folder on disk.
    """
    if isinstance(market_data, MarketDataSource):
        pref = market_data.value
    else:
        pref = (str(market_data or MarketDataSource.SPOT.value)).strip().lower()
    if pref in ("", "auto", "legacy", "default"):
        pref = MarketDataSource.SPOT.value

    if pref == MarketDataSource.BOTH.value:
        labels = ["spot", "futures"]
    elif pref == MarketDataSource.FUTURES.value:
        labels = ["futures"]
    else:
        labels = ["spot"]

    out: List[Tuple[str, str, str]] = []
    for label in labels:
        eff_root, eff_sym = resolve_symbol_data_root(
            data_root, symbol, anchor_dir=anchor_dir, preferred=label,
        )
        if eff_sym and os.path.isdir(os.path.join(eff_root, eff_sym)):
            out.append((label, eff_root, eff_sym))
    return out


def find_available_symbols(
    data_root: str,
    *,
    anchor_dir: Optional[str] = None,
) -> List[str]:
    """Labels for error dialogs: XAUUSD, spot/XAUUSD, futures/GCZ5, …"""
    root = resolve_data_root(data_root, anchor_dir=anchor_dir)
    # Always inventory from the parent so spot+futures both show up
    root = _data_parent_root(root)
    found: List[str] = []
    if not os.path.isdir(root):
        return found

    try:
        names = sorted(os.listdir(root))
    except OSError:
        return found

    for name in names:
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        if name.lower() in _MARKET_SUBFOLDERS:
            try:
                nested = sorted(os.listdir(path))
            except OSError:
                continue
            for child in nested:
                if os.path.isdir(os.path.join(path, child)):
                    found.append(f"{name}/{child}")
        else:
            found.append(name)
    return found


def find_csv_files(
    data_root: str,
    symbol: str,
    timeframe_folder: str,
    *,
    preferred: Optional[str] = None,
) -> List[str]:
    """
    Finds every monthly CSV file for one symbol+timeframe under
    fetcher.py's folder structure:
        data_root/<symbol>/<timeframe_folder>/<year>/<symbol>_<tf>_<year>-<month>.csv
    Also accepts data_root/spot|futures/<symbol>/… and loose *_FULL.csv
    files in the timeframe folder. Returns paths sorted chronologically.

    Spot looks in data/spot/<symbol> first, then legacy data/<symbol>, per
    timeframe — a spot folder holding only some timeframes does not hide the
    others kept in the legacy folder.
    """
    for symbol_dir in market_symbol_dirs(data_root, symbol, preferred):
        files = data_paths.csv_files_for_timeframe(symbol_dir, timeframe_folder)
        if files:
            return files
    return []


def market_symbol_dirs(
    data_root: str,
    symbol: str,
    preferred: Optional[Any] = None,
    *,
    anchor_dir: Optional[str] = None,
) -> List[str]:
    """Existing symbol folders for one market, in lookup order (futures: futures/; spot: spot/, legacy)."""
    if isinstance(preferred, MarketDataSource):
        pref = preferred.value
    else:
        pref = (str(preferred or MarketDataSource.SPOT.value)).strip().lower()
    parent = _data_parent_root(resolve_data_root(data_root, anchor_dir=anchor_dir))
    roots = ([os.path.join(parent, "futures")] if pref == MarketDataSource.FUTURES.value
             else [os.path.join(parent, "spot"), parent])
    out = []
    for root in roots:
        name = data_paths.find_symbol_folder(root, [symbol])
        if name:
            out.append(os.path.join(root, name))
    return out


def describe_missing_timeframe(
    data_root: str,
    symbol: str,
    timeframe_folder: str,
    preferred: Optional[Any] = None,
    *,
    anchor_dir: Optional[str] = None,
) -> str:
    """Why no CSV was found for one timeframe: folders checked, timeframes they do have,
    and other data folders (Live accounts, other market) that hold this timeframe."""
    dirs = market_symbol_dirs(data_root, symbol, preferred, anchor_dir=anchor_dir)
    lines = []
    if not dirs:
        lines.append(f"no '{symbol}' folder for this market under {data_root}")
    for d in dirs:
        have = data_paths.timeframes_with_data(d)
        lines.append(f"{d} has: {', '.join(have) or 'no CSV files'}")
    parent = _data_parent_root(resolve_data_root(data_root, anchor_dir=anchor_dir))
    elsewhere = []
    for top in dict.fromkeys([parent, os.path.dirname(parent)]):
        for child in [""] + data_paths._subdirs(top):
            for market in ("", "spot", "futures"):
                root = os.path.normpath(os.path.join(top, child, market))
                name = data_paths.find_symbol_folder(root, [symbol])
                if not name:
                    continue
                d = os.path.join(root, name)
                if d not in dirs and d not in elsewhere and \
                        data_paths.csv_files_for_timeframe(d, timeframe_folder):
                    elsewhere.append(d)
    if elsewhere:
        lines.append(f"{timeframe_folder} data exists in: " + "; ".join(elsewhere[:5]))
    return "\n      ".join(lines)


def parse_date_range_bound(text: Optional[str], *, is_end: bool) -> Optional[datetime]:
    """
    Parse a Run Settings YYYY-MM-DD field (blank = None).

    End Date is inclusive of the whole day: load_candles_df keeps rows
    <= end_date, so midnight would drop every bar after 00:00 on that day.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    day = datetime.strptime(raw, "%Y-%m-%d")
    if is_end:
        return day.replace(hour=23, minute=59, second=59, microsecond=999999)
    return day


def apply_csv_source_clock(config):
    offsets = set()
    native = False
    for tf in config.timeframes_to_test:
        for path in find_csv_files(config.data_root, config.symbol, tf, preferred=market_preferred_for_config(config)):
            info = data_paths.csv_source_info(path)
            if info["utc_offset_hours"] is not None:
                offsets.add(info["utc_offset_hours"])
            else:
                native = True
    if len(offsets) > 1 or (offsets and native):
        raise ValueError("CSV timezones differ within this dataset; use one consistent timestamp clock per symbol.")
    # Batch jobs copy the current config. Do not carry an automatically detected
    # NIFTY/IST clock into a separate broker dataset (or lose a manual broker offset).
    current = getattr(config, "broker_utc_offset_hours", None)
    previous = getattr(config, "_csv_clock_detection", None)
    original = previous[0] if previous and current == previous[1] else current
    detected = offsets.pop() if offsets else original
    config.broker_utc_offset_hours = detected
    config._csv_clock_detection = (original, detected)
    return config


def load_candles_df(
    data_root: str,
    symbol: str,
    timeframe_folder: str,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    *,
    preferred: Optional[str] = None,
) -> pl.DataFrame:
    """
    Loads all CSV files for one symbol+timeframe into a single Polars
    DataFrame: columns [datetime, open, high, low, close, volume(optional)].
    Uses Polars' native CSV reader (Rust-backed, reads/parses/concats in
    one pass) instead of Python's csv module row-by-row.

    Deduplicates by datetime, sorts chronologically, and applies the
    optional date range filter -- all as vectorized Polars expressions,
    not Python loops.
    """
    data_root, symbol = resolve_symbol_data_root(
        data_root, symbol, preferred=preferred,
    )
    files = find_csv_files(
        data_root, symbol, timeframe_folder, preferred=preferred,
    )
    if not files:
        return pl.DataFrame(schema={
            "datetime": pl.Datetime, "open": pl.Float64, "high": pl.Float64,
            "low": pl.Float64, "close": pl.Float64,
        })

    frames = []
    for filepath in files:
        info = {}
        try:
            info = data_paths.csv_source_info(filepath)
            df = data_paths.read_candles_csv(filepath, info)
            frames.append(df)
        except Exception as e:
            if info.get("tradingview") or info.get("utc_offset_hours") is not None or data_paths.tradingview_timeframe(os.path.basename(filepath)):
                raise ValueError(f"Could not read local CSV {filepath}: {e}") from e
            print(f"    [WARN] Could not read {filepath}: {e}")
            continue

    if not frames:
        return pl.DataFrame(schema={
            "datetime": pl.Datetime, "open": pl.Float64, "high": pl.Float64,
            "low": pl.Float64, "close": pl.Float64,
        })

    combined = pl.concat(frames, how="diagonal_relaxed")
    if "volume" in combined.columns:
        # A newer export may contain Volume while an older disjoint export does not.
        # Zero retains the existing indicator convention: missing volume uses weight 1.
        combined = combined.with_columns(pl.col("volume").fill_null(0.0))

    valid_ohlc = (
        pl.col("datetime").is_not_null()
        & pl.all_horizontal(
            pl.col("open").is_finite(), pl.col("high").is_finite(),
            pl.col("low").is_finite(), pl.col("close").is_finite(),
        )
        & (pl.col("high") >= pl.max_horizontal("open", "low", "close"))
        & (pl.col("low") <= pl.min_horizontal("open", "high", "close"))
    )
    invalid_count = combined.filter(~valid_ohlc).height
    if invalid_count:
        print(f"    [WARN] Ignored {invalid_count} invalid OHLC row(s) (non-finite or inconsistent high/low).")
    combined = combined.filter(valid_ohlc).unique(subset=["datetime"], keep="first").sort("datetime")

    if start_date is not None:
        combined = combined.filter(pl.col("datetime") >= start_date)
    if end_date is not None:
        combined = combined.filter(pl.col("datetime") <= end_date)

    return combined


WARMUP_MIN_BARS = 1000


def warmup_bars_for(config: "BacktestConfig") -> int:
    """
    Candles loaded before start_date. Pattern look-back and indicators are then fully
    formed on the first bar of the range, so a date's signals never depend on how much
    earlier history the run starts with. Wilder smoothing (RSI, SuperTrend ATR) forgets
    its seed below float precision after ~40x its period.
    """
    stack = getattr(config, "indicator_stack", None)
    n = WARMUP_MIN_BARS
    try:
        if stack.rsi.enabled:
            n = max(n, 60 * int(stack.rsi.period))
        if stack.supertrend.enabled:
            n = max(n, 60 * int(stack.supertrend.atr_period))
        if stack.rolling_vwap.enabled:
            n = max(n, WARMUP_MIN_BARS + int(stack.rolling_vwap.period))
        if stack.macd.enabled:
            n = max(n, 40 * (int(stack.macd.slow_period) + int(stack.macd.signal_period)))
        if stack.ema.enabled:
            from indicators.EMA import warmup_bars
            n = max(n, warmup_bars(stack.ema))
        if stack.stochastic.enabled:
            from indicators.stochastic import coerce_period
            s = stack.stochastic
            n = max(n, coerce_period(s.k_period) + coerce_period(s.smooth_k, 3) + coerce_period(s.d_period, 3) - 3)
        if stack.adx.enabled:
            n = max(n, 2 * 60 * int(stack.adx.period))
    except (AttributeError, TypeError, ValueError):
        pass
    return n


def load_candles_with_warmup(config: "BacktestConfig", timeframe_folder: str) -> Tuple[pl.DataFrame, int]:
    """Run candles plus warmup_bars_for(config) bars before start_date.
    Returns (df, index of the first bar at/after start_date)."""
    apply_csv_source_clock(config)
    df = load_candles_df(
        config.data_root, config.symbol, timeframe_folder, None, config.end_date,
        preferred=market_preferred_for_config(config),
    )
    if config.start_date is None or df.height == 0:
        _record_load(config, timeframe_folder, df, 0)
        return df, 0
    first = int(df["datetime"].search_sorted(config.start_date, side="left"))
    cut = max(0, first - warmup_bars_for(config))
    df = df.slice(cut)
    _record_load(config, timeframe_folder, df, first - cut)
    return df, first - cut


# Set by run_backtest_and_export: every candle load of the run is recorded for the manifest.
_LOAD_LOG: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("backtest_load_log", default=None)


def candles_sha256(df: pl.DataFrame) -> str:
    """Hash of exactly the candles a run used (time + OHLC as text), independent of file layout."""
    cols = [c for c in ("datetime", "open", "high", "low", "close") if c in df.columns]
    return hashlib.sha256(df.select(cols).write_csv().encode("utf-8")).hexdigest()


def _record_load(config: "BacktestConfig", timeframe_folder: str, df: pl.DataFrame, first_idx: int) -> None:
    log = _LOAD_LOG.get()
    if log is None:
        return
    pref = market_preferred_for_config(config)
    root, sym = resolve_symbol_data_root(config.data_root, config.symbol, preferred=pref)
    times = df["datetime"] if df.height else None
    log.append({
        "market": pref,
        "source_utc_offset_hours": getattr(config, "broker_utc_offset_hours", None),
        "timeframe": timeframe_folder,
        "files": find_csv_files(root, sym, timeframe_folder, preferred=pref),
        "candles_loaded": df.height,
        "warmup_candles": first_idx,
        "first_loaded": times[0] if times is not None else None,
        "first_in_range": times[first_idx] if times is not None and first_idx < df.height else None,
        "last": times[-1] if times is not None else None,
        "candles_sha256": candles_sha256(df),
        "requested_start": config.start_date,
        "requested_end": config.end_date,
    })


def df_to_candles(df: pl.DataFrame) -> List["logic.Candle"]:
    """
    Converts a Polars DataFrame into the list[logic.Candle] that
    logic.run_strategy() expects. logic.py's hammer-detection loop is
    row-by-row by design (it's your rule engine, not something this file
    silently rewrites) -- this is the one necessary hand-off point
    between Polars-land and logic.py-land.
    """
    if df.is_empty():
        return []

    ts = df["datetime"].to_list()
    o = df["open"].to_list()
    h = df["high"].to_list()
    l = df["low"].to_list()
    c = df["close"].to_list()

    return [
        logic.Candle(timestamp=ts[i], open=o[i], high=h[i], low=l[i], close=c[i])
        for i in range(len(ts))
    ]


# ============================================================================
# SECTION 3: TRADE OUTCOME STRUCTURE
# ============================================================================

class TradeOutcome(Enum):
    WIN = "WIN"
    LOSS = "LOSS"
    STILL_OPEN = "STILL_OPEN"          # ran out of forward data / hit max scan limit
    SKIPPED_OVERLAP = "SKIPPED_OVERLAP"  # another trade was open, this signal was skipped


@dataclass
class SimulatedTrade:
    """
    One row of the final trade ledger. Holds the original TradeSignal
    from logic.py PLUS the simulated outcome under each exit model, PLUS
    P&L and metadata needed for the metrics tables.

    position_size / risk_usd are per exit model because overlap filtering
    and PERCENT_OF_EQUITY compounding follow a different equity path in
    each model.
    """
    signal: "logic.TradeSignal"
    timeframe_folder: str
    entry_time: datetime
    outcomes: Dict[ExitModel, Tuple[TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]
    position_size: Dict[ExitModel, float] = field(default_factory=dict)
    risk_usd: Dict[ExitModel, float] = field(default_factory=dict)
    pnl: Dict[ExitModel, float] = field(default_factory=dict)
    equity_after: Dict[ExitModel, float] = field(default_factory=dict)
    # The order in which this model's realised P/L was applied to equity.
    # A timestamp alone cannot order two exits inside the same candle.
    settlement_sequence: Dict[ExitModel, int] = field(default_factory=dict)


# ============================================================================
# SECTION 4: VECTORIZED FORWARD-WALK SIMULATION
# ============================================================================
#
# For each trade, this uses NumPy's cummin/cummax + argmax to find the
# FIRST future candle where SL is touched and the FIRST future candle
# where Target is touched, as single vectorized array operations rather
# than a Python for-loop over candles. Whichever happens at the earlier
# index wins; if both happen at the SAME index, that candle is genuinely
# ambiguous from OHLC data alone, and is resolved per the exit_model
# (see module docstring for the reasoning behind each model).

def resolve_all_exit_models_for_trade(
    direction: "logic.TradeDirection",
    sl: float,
    target: float,
    future_high: np.ndarray,
    future_low: np.ndarray,
    future_open: np.ndarray,
    future_close: np.ndarray,
    future_timestamps: List[datetime],
    max_scan: int,
    prefill_first_bar: bool = False,
    stop_fill_first_bar: bool = False,
) -> Dict[ExitModel, Tuple[TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]:
    """
    Computes the outcome under ALL THREE exit models for one trade in a
    single vectorized pass (the cummin/cummax/argmax work is shared;
    only the final ambiguous-candle tiebreak differs per model).

    Bar 0 must be the first bar on which the position is live.
    - A bar that OPENS beyond SL (or target) exits at that open — the level
      itself never traded, so it cannot be the fill price.
    - prefill_first_bar: bar 0 is a limit fill that happened mid-bar (open was
      on the far side of the limit). Its open predates the fill; a target touch
      on bar 0 counts (see _resolve_after_mid_bar_limit_fill).
    - stop_fill_first_bar: bar 0 is a stop (breakout) fill mid-bar. Its open
      predates the fill; the target lies beyond the entry so any touch comes
      after it, and an SL touch is counted (conservative — it may predate it).

    PERFORMANCE NOTE: NumPy's vectorized boolean masking + argmax has
    real per-call overhead (allocating temporary arrays) that only pays
    off once the scan window is long enough. Benchmarked crossover on
    this machine: NumPy wins decisively (13x-100x+) once a trade's
    forward scan runs into the hundreds-to-thousands of candles, which
    is the realistic case for max_forward_candles defaults on higher
    timeframes or trades that take a while to resolve. For very short
    windows (a handful of candles), a plain Python loop is actually
    faster since there's no array-allocation overhead to pay. This
    function auto-selects: short windows use the plain-loop fast path,
    long windows use the full NumPy path -- so you get the best of both
    without having to choose.
    """
    n = min(len(future_high), max_scan)

    if n == 0:
        still_open = (TradeOutcome.STILL_OPEN, None, None, None)
        return {m: still_open for m in ALL_EXIT_MODELS}

    if prefill_first_bar:
        return _resolve_after_mid_bar_limit_fill(
            direction, sl, target, future_high, future_low, future_open,
            future_close, future_timestamps, n,
        )

    # ---- FAST PATH: short scan windows -- plain loop beats NumPy here ----
    SHORT_SCAN_THRESHOLD = 64  # benchmarked crossover point, adjust if needed

    if n <= SHORT_SCAN_THRESHOLD:
        return _resolve_short_scan(direction, sl, target, future_high, future_low,
                                    future_open, future_close, future_timestamps, n,
                                    stop_fill_first_bar=stop_fill_first_bar)

    # ---- VECTORIZED PATH: long scan windows -- NumPy wins here ----
    high = future_high[:n]
    low = future_low[:n]
    op = future_open[:n]

    if direction == logic.TradeDirection.BUY:
        sl_mask = low <= sl
        target_mask = high >= target
    else:
        sl_mask = high >= sl
        target_mask = low <= target

    event_mask = sl_mask | target_mask
    if not bool(event_mask.any()):
        result = (TradeOutcome.STILL_OPEN, None, None, None)
        return {m: result for m in ALL_EXIT_MODELS}

    i = int(np.argmax(event_mask))
    return _decide_exit_bar(
        direction, sl, target,
        float(op[i]), float(future_close[i]),
        bool(sl_mask[i]), bool(target_mask[i]),
        future_timestamps[i], i,
        open_is_live=not (stop_fill_first_bar and i == 0),
    )


def resolve_rr_trailing_exit(direction, sl, target, entry, risk, high, low, timestamps, config,
                             *, open_prices=None, close_prices=None, skip_first_open_check=False, trace=None):
    """Optional RR trailing and independent break-even stop, effective next bar.

    Existing stops are checked before a bar improves the next bar's stop. Gap stops
    fill at that bar's open, not a stop price the market has already jumped past.
    ``trace`` receives the exact stop path used by the simulation and inspector.
    """
    trailing = bool(getattr(config, "trailing_stop_enabled", False))
    break_even = bool(getattr(config, "break_even_stop_enabled", False))
    if not (trailing or break_even) or risk <= 0:
        return None
    error = logic.validate_stop_management_settings(config)
    if error:
        raise ValueError(error)
    is_buy = direction == logic.TradeDirection.BUY
    sign = 1 if is_buy else -1
    trigger = float(entry) + sign * float(risk) * max(0.0, float(config.trailing_break_even_rr))
    be_trigger = float(entry) + sign * float(risk) * max(0.0, float(getattr(config, "break_even_trigger_rr", 1.0)))
    lock = float(entry) + sign * float(risk) * float(config.trailing_lock_rr)
    distance = max(0.0, float(config.trailing_distance_rr)) * float(risk)
    current_sl, active = float(sl), False
    for i, (h, l) in enumerate(zip(high, low)):
        h, l = float(h), float(l)
        if trace is not None:
            trace.append({"time": timestamps[i], "stop": current_sl, "active": active})
        opened = float(open_prices[i]) if open_prices is not None and not (i == 0 and skip_first_open_check) else None
        gap_sl = opened is not None and (opened <= current_sl if is_buy else opened >= current_sl)
        gap_tp = opened is not None and (opened >= target if is_buy else opened <= target)
        hit_sl = l <= current_sl if is_buy else h >= current_sl
        hit_tp = h >= target if is_buy else l <= target
        if gap_sl or gap_tp or hit_sl or hit_tp:
            # Management changes the active stop, not the chosen OHLC exit model.
            # Every model still exits on this first event bar; the tie decides price.
            bias_target = False
            if close_prices is not None and opened is not None:
                bias_target = candle_closes_in_trade_direction(is_buy, opened, float(close_prices[i]))
            elif close_prices is not None and open_prices is not None:
                bias_target = candle_closes_in_trade_direction(is_buy, float(open_prices[i]), float(close_prices[i]))
            results = {}
            for model in ALL_EXIT_MODELS:
                if gap_sl:
                    exit_price = opened
                elif gap_tp:
                    exit_price = target  # Same conservative TP gap cap as fixed stops.
                elif hit_sl and hit_tp:
                    target_first = model == ExitModel.BEST_CASE or (model == ExitModel.CANDLE_BIAS and bias_target)
                    exit_price = target if target_first else current_sl
                else:
                    exit_price = target if hit_tp else current_sl
                profitable = exit_price >= entry if is_buy else exit_price <= entry
                results[model] = (TradeOutcome.WIN if profitable else TradeOutcome.LOSS,
                                  exit_price, timestamps[i], i + 1)
            return results
        favourable = h if is_buy else l
        if break_even and (favourable >= be_trigger if is_buy else favourable <= be_trigger):
            current_sl = max(current_sl, entry) if is_buy else min(current_sl, entry)
        if trailing and (favourable >= trigger if is_buy else favourable <= trigger):
            active = True
        if trailing and active:
            candidate = favourable - distance if is_buy else favourable + distance
            current_sl = max(current_sl, lock, candidate) if is_buy else min(current_sl, lock, candidate)
    result = (TradeOutcome.STILL_OPEN, None, None, None)
    return {m: result for m in ALL_EXIT_MODELS}


def candle_closes_in_trade_direction(is_buy: bool, o: float, c: float) -> bool:
    """Candle-bias tiebreak: green favours a BUY target, red a SELL target; a doji favours neither."""
    return bool(c > o) if is_buy else bool(c < o)


def _resolve_after_mid_bar_limit_fill(
    direction: "logic.TradeDirection",
    sl: float,
    target: float,
    future_high: np.ndarray,
    future_low: np.ndarray,
    future_open: np.ndarray,
    future_close: np.ndarray,
    future_timestamps: List[datetime],
    n: int,
) -> Dict[ExitModel, Tuple[TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]:
    """
    Bar 0 is a limit fill that happened mid-bar: price travelled from the open
    to the limit. A target touch on that bar can only have come after the fill —
    had the target traded first, the pending limit is cancelled (find_entry_fill /
    find_limit_fill_index) and there is no trade at all. So a target touch with
    no SL touch is a win on the fill bar in every exit model.

    - worst_case: SL and target both on bar 0 → the SL (fill → stop).
    - best_case: fill first, then target; the target wins any tie with the SL.
    - candle_bias: a candle closing in the trade's direction favours the target
      (as best_case); otherwise as worst_case.

    Models still open after bar 0 continue with the normal scan from bar 1.
    """
    is_buy = direction == logic.TradeDirection.BUY
    h, l = float(future_high[0]), float(future_low[0])
    o, c = float(future_open[0]), float(future_close[0])
    hit_sl = (l <= sl) if is_buy else (h >= sl)
    hit_target = (h >= target) if is_buy else (l <= target)

    ts = future_timestamps[0]
    loss = (TradeOutcome.LOSS, sl, ts, 1)
    win = (TradeOutcome.WIN, target, ts, 1)
    target_first = win if hit_target else (loss if hit_sl else None)
    fill_first = loss if hit_sl else (win if hit_target else None)
    bias_target = candle_closes_in_trade_direction(is_buy, o, c)
    first_bar: Dict[ExitModel, Optional[Tuple]] = {
        ExitModel.WORST_CASE: fill_first,
        ExitModel.BEST_CASE: target_first,
        ExitModel.CANDLE_BIAS: target_first if bias_target else fill_first,
    }
    if all(v is not None for v in first_bar.values()):
        return first_bar

    rest = resolve_all_exit_models_for_trade(
        direction, sl, target,
        future_high[1:], future_low[1:], future_open[1:], future_close[1:],
        future_timestamps[1:], n - 1,
    )
    out = {}
    for m in ALL_EXIT_MODELS:
        if first_bar[m] is not None:
            out[m] = first_bar[m]
        else:
            outcome, price, exit_ts, bars = rest[m]
            out[m] = (outcome, price, exit_ts, None if bars is None else bars + 1)
    return out


def _decide_exit_bar(
    direction: "logic.TradeDirection",
    sl: float,
    target: float,
    o: float,
    c: float,
    hit_sl: bool,
    hit_target: bool,
    ts,
    i: int,
    *,
    open_is_live: bool,
) -> Dict[ExitModel, Tuple[TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]:
    """Outcome on the first bar that touches SL and/or target (all exit models)."""
    is_buy = direction == logic.TradeDirection.BUY
    if open_is_live:
        opened_past_sl = (o <= sl) if is_buy else (o >= sl)
        opened_past_target = (o >= target) if is_buy else (o <= target)
        if opened_past_sl:
            result = (TradeOutcome.LOSS, o, ts, i + 1)
            return {m: result for m in ALL_EXIT_MODELS}
        if opened_past_target:
            # A gap through TP is credited at TP: never book more than the planned RR.
            result = (TradeOutcome.WIN, target, ts, i + 1)
            return {m: result for m in ALL_EXIT_MODELS}

    loss = (TradeOutcome.LOSS, sl, ts, i + 1)
    win = (TradeOutcome.WIN, target, ts, i + 1)
    if hit_sl and hit_target:
        bias_win = candle_closes_in_trade_direction(is_buy, o, c)
        return {
            ExitModel.WORST_CASE: loss,
            ExitModel.BEST_CASE: win,
            ExitModel.CANDLE_BIAS: win if bias_win else loss,
        }
    if hit_sl:
        return {m: loss for m in ALL_EXIT_MODELS}
    return {m: win for m in ALL_EXIT_MODELS}


def _resolve_short_scan(
    direction: "logic.TradeDirection",
    sl: float,
    target: float,
    future_high: np.ndarray,
    future_low: np.ndarray,
    future_open: np.ndarray,
    future_close: np.ndarray,
    future_timestamps: List[datetime],
    n: int,
    *,
    stop_fill_first_bar: bool = False,
) -> Dict[ExitModel, Tuple[TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]:
    """
    Plain-loop fast path for short scan windows (see SHORT_SCAN_THRESHOLD
    in resolve_all_exit_models_for_trade). Produces IDENTICAL results to
    the vectorized path -- this is purely a performance optimization for
    small n, not a different algorithm. Verified against the vectorized
    path in tests.
    """
    is_buy = direction == logic.TradeDirection.BUY
    for i in range(n):
        h, l = float(future_high[i]), float(future_low[i])
        hit_sl = (l <= sl) if is_buy else (h >= sl)
        hit_target = (h >= target) if is_buy else (l <= target)
        if hit_sl or hit_target:
            return _decide_exit_bar(
                direction, sl, target,
                float(future_open[i]), float(future_close[i]),
                hit_sl, hit_target, future_timestamps[i], i,
                open_is_live=not (stop_fill_first_bar and i == 0),
            )

    result = (TradeOutcome.STILL_OPEN, None, None, None)
    return {m: result for m in ALL_EXIT_MODELS}


# ============================================================================
# SECTION 5: POSITION SIZING
# ============================================================================

def _sizing_mode(config: BacktestConfig) -> PositionSizingMode:
    mode = config.position_sizing_mode
    if isinstance(mode, PositionSizingMode):
        return mode
    return PositionSizingMode(str(mode))


def validate_position_sizing_config(config: BacktestConfig) -> Optional[str]:
    """Human-readable error if Run Settings cannot size trades correctly."""
    stop_error = logic.validate_stop_management_settings(config)
    if stop_error:
        return stop_error
    try:
        mode = _sizing_mode(config)
    except ValueError:
        return f"Unknown position sizing mode: {config.position_sizing_mode!r}"

    if config.starting_capital <= 0:
        return "Starting Capital must be greater than 0."
    if config.commission_per_trade < 0:
        return "Commission per Trade cannot be negative."
    if config.slippage_usd < 0:
        return "Slippage cannot be negative."
    if config.spread_price_units < 0 or not math.isfinite(config.spread_price_units):
        return "Spread cannot be negative."
    if config.usd_per_price_unit <= 0 or not math.isfinite(config.usd_per_price_unit):
        return "USD per Price Unit must be greater than 0."

    if mode == PositionSizingMode.FIXED_UNITS:
        if config.position_size <= 0 or not math.isfinite(config.position_size):
            return "Fixed Units mode needs Position Size > 0."
    elif mode == PositionSizingMode.FIXED_RISK_USD:
        if config.fixed_risk_usd <= 0 or not math.isfinite(config.fixed_risk_usd):
            return "Fixed Risk ($) mode needs Fixed Risk per Trade > 0."
    elif mode == PositionSizingMode.PERCENT_OF_EQUITY:
        if config.risk_pct_of_equity <= 0 or not math.isfinite(config.risk_pct_of_equity):
            return "Percent of Equity mode needs Risk per Trade (%) > 0."
        if config.risk_pct_of_equity > 100:
            return "Risk per Trade (%) cannot exceed 100."
        if config.max_equity_multiple <= 0:
            return "Max Equity Multiple must be greater than 0 (try 50)."
    return None


def calculate_position_size(
    trade_signal: "logic.TradeSignal",
    config: BacktestConfig,
    current_equity: float,
) -> Tuple[float, float]:
    """
    Returns (position_size, risk_usd_for_this_trade).

    FIXED_UNITS: constant lots/units. Running equity never changes size.
    FIXED_RISK_USD: constant $ risk. Size = risk_usd / (entry-to-SL distance).
        Running equity is a scoreboard only — it does not compound size.
    PERCENT_OF_EQUITY: risk_usd = current equity * risk%. Size grows/shrinks
        with the account. Halted at equity_floor_usd. Sizing equity is capped
        at starting_capital * max_equity_multiple so high trade counts cannot
        explode into astronomical lots.
    """
    price_risk_per_unit = float(trade_signal.risk)
    multiplier = float(config.usd_per_price_unit)
    risk_per_unit = price_risk_per_unit * multiplier
    if not math.isfinite(risk_per_unit) or risk_per_unit <= 0:
        return 0.0, 0.0

    mode = _sizing_mode(config)

    if mode == PositionSizingMode.FIXED_UNITS:
        size = float(config.position_size)
        if not math.isfinite(size) or size <= 0:
            return 0.0, 0.0
        return size, size * risk_per_unit

    if mode == PositionSizingMode.FIXED_RISK_USD:
        risk_usd = float(config.fixed_risk_usd)
        if not math.isfinite(risk_usd) or risk_usd <= 0:
            return 0.0, 0.0
        return risk_usd / risk_per_unit, risk_usd

    if mode == PositionSizingMode.PERCENT_OF_EQUITY:
        if current_equity <= config.equity_floor_usd or current_equity <= 0:
            return 0.0, 0.0
        multiple = float(config.max_equity_multiple)
        if not math.isfinite(multiple) or multiple <= 0:
            multiple = 50.0
        equity_cap = config.starting_capital * multiple
        sizing_equity = min(float(current_equity), equity_cap)
        pct = float(config.risk_pct_of_equity)
        if not math.isfinite(pct) or pct <= 0:
            return 0.0, 0.0
        risk_usd = sizing_equity * (pct / 100.0)
        return risk_usd / risk_per_unit, risk_usd

    raise ValueError(f"Unknown position_sizing_mode: {config.position_sizing_mode}")


def calculate_pnl(
    trade_signal: "logic.TradeSignal",
    outcome: TradeOutcome,
    exit_price: Optional[float],
    position_size: float,
    config: BacktestConfig,
) -> float:
    """Computes $ P&L for one trade under one exit outcome."""
    if outcome == TradeOutcome.STILL_OPEN or exit_price is None:
        return 0.0
    # Size 0 (equity floor halt, zero risk) means no order was placed: no commission.
    if not position_size or position_size <= 0:
        return 0.0

    direction = trade_signal.direction
    entry = trade_signal.entry_price

    side_cost = config.slippage_usd + (config.spread_price_units / 2.0)
    entry_adj = entry + side_cost if direction == logic.TradeDirection.BUY else entry - side_cost
    exit_adj = exit_price - side_cost if direction == logic.TradeDirection.BUY else exit_price + side_cost

    if direction == logic.TradeDirection.BUY:
        gross_pnl = (exit_adj - entry_adj) * position_size * config.usd_per_price_unit
    else:
        gross_pnl = (entry_adj - exit_adj) * position_size * config.usd_per_price_unit

    return gross_pnl - config.commission_per_trade


# ============================================================================
# SECTION 6: MAIN BACKTEST LOOP (per timeframe)
# ============================================================================

def market_preferred_for_config(config: "BacktestConfig") -> str:
    """spot | futures — never 'both' (use sub-config per market for BOTH runs)."""
    md = getattr(config, "market_data", MarketDataSource.SPOT)
    if isinstance(md, MarketDataSource):
        pref = md.value
    else:
        pref = str(md or MarketDataSource.SPOT.value).strip().lower()
    if pref in ("", "auto", "legacy", "default", "both"):
        return MarketDataSource.SPOT.value
    return pref


def _fill_order_key(item) -> Tuple[datetime, bool, float]:
    """
    Sort key for (sig, raw_outcomes, enters_at_bar_close): fill bar first, entries
    at that bar's close after everything inside it. Within one bar price starts at
    the open, so a fill nearer the open happened first (two BUY limits below the
    open: the higher one must trade before the lower one).
    """
    sig, _outcomes, enters_at_bar_close = item
    candle = sig.entry_candle
    return (
        candle.timestamp,
        bool(enters_at_bar_close),
        abs(float(sig.entry_price) - float(candle.open)),
    )


def _exit_trades_before_fill(prev_exit_px: Optional[float], sig) -> bool:
    """
    The previous trade exits on the bar this order fills on. A mid-bar fill is
    reached by travelling from the bar's open to the fill price, so an exit priced
    between the open and the fill traded first — the slot was already free.
    """
    if prev_exit_px is None or not getattr(sig, "filled_mid_bar", False):
        return False
    bar_open = float(sig.entry_candle.open)
    fill = float(sig.entry_price)
    return min(bar_open, fill) <= float(prev_exit_px) <= max(bar_open, fill)


def _exit_scan_start_index(sig, fill_idx: int) -> int:
    """
    First bar on which the position is live, i.e. where SL/TP scanning begins.

    - Limit fills (await_limit_fill): the fill bar.
    - NEXT_CANDLE_CLOSE: entry happens at the entry bar's close → next bar.
    - Every other rule (next open, signal close/high/low): the entry bar —
      its whole range trades after entry.
    """
    if getattr(sig, "await_limit_fill", False):
        return fill_idx
    if getattr(sig, "entry_rule", None) == logic.EntryRule.NEXT_CANDLE_CLOSE.value:
        return fill_idx + 1
    return fill_idx


ENTRY_FILL_LIMIT = "limit"
ENTRY_FILL_STOP = "stop"
_ENTRY_PRICE_EPS = 1e-9


def _max_sl_for(config: "BacktestConfig", logic_label: str) -> Optional[float]:
    """Per-timeframe max SL distance when the strategy's risk limit is on, else None."""
    strat = config.strategy_config
    if strat is None or not getattr(strat, "enable_risk_limit", False):
        return None
    settings = getattr(strat, "timeframe_settings", None)
    if not settings:
        return None
    try:
        max_sl = float(logic.resolve_timeframe_setting(settings, logic_label).max_sl_usd)
    except Exception:
        return None
    return max_sl if math.isfinite(max_sl) else None


def _min_sl_for(config: "BacktestConfig", logic_label: str) -> Optional[float]:
    """Per-timeframe min SL distance when the risk limit is on and Min SL > 0, else None."""
    strat = config.strategy_config
    if strat is None or not getattr(strat, "enable_risk_limit", False):
        return None
    settings = getattr(strat, "timeframe_settings", None)
    if not settings:
        return None
    try:
        min_sl = logic.min_sl_of(logic.resolve_timeframe_setting(settings, logic_label))
    except Exception:
        return None
    return min_sl or None


def entry_order_reference(sig, entry_idx: int, opens, closes) -> Tuple[float, int]:
    """
    (market price when the entry order goes in, first bar it can fill on).

    NEXT_CANDLE_CLOSE decides at the entry bar's close; every other rule
    decides when the signal bar closes, i.e. at the entry bar's open.
    """
    if getattr(sig, "entry_rule", None) == logic.EntryRule.NEXT_CANDLE_CLOSE.value:
        return float(closes[entry_idx]), entry_idx + 1
    return float(opens[entry_idx]), entry_idx


def find_entry_fill(
    direction: "logic.TradeDirection",
    entry_price: float,
    stop_loss: float,
    target: float,
    reference_price: float,
    highs,
    lows,
    opens,
    start_idx: int,
    max_bars: int,
) -> Optional[Tuple[int, float, str, bool]]:
    """
    Fill for an entry priced away from the market when the order goes in.
    Returns (fill_idx, fill_price, ENTRY_FILL_LIMIT | ENTRY_FILL_STOP, filled_mid_bar),
    or None when the order never fills.

    - BUY below / SELL above the market is a limit: fills when price trades back
      to it; a bar opening through it fills at that (better) open. Abandoned if a
      bar opens beyond the stop first, and cancelled once the target trades
      before the fill (a bar opening at/through it, or touching it unfilled).
    - BUY above / SELL below the market is a stop (breakout): fills when price
      trades up/down to it; a bar opening through it fills at that (worse) open.
      Cancelled if the stop loss trades first, or a bar opens at/through the target.

    SL and target stay where the signal put them (pending-order semantics).
    """
    is_buy = direction == logic.TradeDirection.BUY
    px, sl, tp = float(entry_price), float(stop_loss), float(target)
    is_limit = px < reference_price if is_buy else px > reference_price
    end = min(start_idx + max(1, int(max_bars)), len(highs))
    for i in range(start_idx, end):
        o, h, l = float(opens[i]), float(highs[i]), float(lows[i])
        if is_limit:
            if (o <= sl and o < px) if is_buy else (o >= sl and o > px):
                return None
            if (o >= tp) if is_buy else (o <= tp):
                return None
            if (o <= px) if is_buy else (o >= px):
                return i, o, ENTRY_FILL_LIMIT, False
            if (l <= px) if is_buy else (h >= px):
                return i, px, ENTRY_FILL_LIMIT, True
            if (h >= tp) if is_buy else (l <= tp):
                return None
            continue
        if (o >= px) if is_buy else (o <= px):
            if (o >= tp) if is_buy else (o <= tp):
                return None
            return i, o, ENTRY_FILL_STOP, False
        if (o <= sl) if is_buy else (o >= sl):
            return None
        if (h >= px) if is_buy else (l <= px):
            return i, px, ENTRY_FILL_STOP, True
        if (l <= sl) if is_buy else (h >= sl):
            return None
    return None


def simulate_timeframe_outcomes(
    timeframe_folder: str,
    config: BacktestConfig,
) -> Tuple[Dict[ExitModel, List[Tuple]], List["logic.TradeSignal"]]:
    """
    Load candles, generate signals, resolve SL/TP under all exit models,
    and apply per-timeframe overlap. Does not size positions.
    """
    logic_label = config.timeframe_folder_to_logic_label.get(timeframe_folder)
    if not logic_label:
        try:
            from candle_resample import logic_label_for_folder

            logic_label = logic_label_for_folder(timeframe_folder)
        except Exception:
            logic_label = timeframe_folder
    # Warm-up bars before start_date feed pattern look-back and indicators only;
    # signals whose signal candle is before start_date are dropped below.
    df, first_idx = load_candles_with_warmup(config, timeframe_folder)

    if df.height - first_idx < 3:
        print(f"[SKIP] {timeframe_folder}: not enough candle data "
              f"({df.height - first_idx} candles found).")
        empty = {m: [] for m in ALL_EXIT_MODELS}
        return empty, []

    candles = df_to_candles(df)

    # Precompute NumPy arrays ONCE for the whole timeframe (shared across
    # every trade's forward-walk -- avoids re-extracting arrays per trade)
    all_high = df["high"].to_numpy()
    all_low = df["low"].to_numpy()
    all_open = df["open"].to_numpy()
    all_close = df["close"].to_numpy()
    all_timestamps = df["datetime"].to_list()

    if config.pattern_type == "doji":
        all_signals = doji_logic.run_strategy(
            candles, timeframe=logic_label, config=config.strategy_config,
        )
    elif config.pattern_type == "engulfing":
        all_signals = engulfing_logic.run_strategy(
            candles, timeframe=logic_label, config=config.strategy_config,
        )
    elif config.pattern_type == "marubozu":
        all_signals = marubozu_logic.run_strategy(candles, timeframe=logic_label, config=config.strategy_config)
    elif hwc35_logic.is_pattern_type(config.pattern_type):
        # Separate strategy: pullback limit entry (default 35%) — not plain HWC.
        strat = hwc35_logic.prepare_config(config.strategy_config)
        all_signals = hwc35_logic.run_strategy(
            candles, timeframe=logic_label, config=strat,
        )
        print(
            f"    Pattern: Hammer with candle 35% | lookback={strat.lookback_candles} "
            f"| pullback={float(strat.entry_pullback_pct or 0):g}%"
        )
        if hammer_context_logic.custom.is_custom(strat):
            print(f"    {hammer_context_logic.custom.manifest_label(hammer_context_logic.custom.manifest_block(strat))}")
    elif hwc_logic.is_pattern_type(config.pattern_type):
        # Plain Hammer with candles: market entry at rule price (pullback forced off).
        strat = hwc_logic.prepare_config(config.strategy_config)
        all_signals = hwc_logic.run_strategy(
            candles, timeframe=logic_label, config=strat,
        )
        print(
            f"    Pattern: Hammer with candles | lookback={strat.lookback_candles} "
            f"prior close(s) vs signal low/high"
        )
        if hammer_context_logic.custom.is_custom(strat):
            print(f"    {hammer_context_logic.custom.manifest_label(hammer_context_logic.custom.manifest_block(strat))}")
    else:
        all_signals = logic.run_strategy(
            candles, timeframe=logic_label, config=config.strategy_config,
        )
    if config.start_date is not None:
        all_signals = [s for s in all_signals if s.hammer_candle.timestamp >= config.start_date]

    if config.indicator_stack.enabled_indicator_ids():
        all_signals = apply_indicator_filters(all_signals, df, config.indicator_stack)

    enabled_sessions = set(config.sessions_enabled or sessions.SESSION_ORDER)
    session_skipped, ist_skipped = sessions.apply_session_and_time_filters(
        all_signals,
        sessions_enabled=list(enabled_sessions),
        session_clock=getattr(config, "session_clock", sessions.CLOCK_BROKER),
        broker_utc_offset_hours=getattr(config, "broker_utc_offset_hours", None),
        ist_time_filter_enabled=bool(getattr(config, "ist_time_filter_enabled", False)),
        ist_time_start=getattr(config, "ist_time_start", "00:00"),
        ist_time_end=getattr(config, "ist_time_end", "23:59"),
    )
    if session_skipped or ist_skipped:
        clock = getattr(config, "session_clock", sessions.CLOCK_BROKER)
        enabled_names = [s for s in sessions.SESSION_ORDER if s in enabled_sessions]
        bits = []
        if session_skipped:
            bits.append(
                f"session skipped {session_skipped} ({', '.join(enabled_names) or 'none'}; clock={clock})"
            )
        if ist_skipped:
            bits.append(
                f"IST time skipped {ist_skipped} "
                f"({getattr(config, 'ist_time_start', '00:00')}–{getattr(config, 'ist_time_end', '23:59')} IST)"
            )
        print(f"    [{timeframe_folder}] Filter: " + "; ".join(bits))

    taken_signals = [s for s in all_signals if not s.ignored]
    ignored_signals = [s for s in all_signals if s.ignored]

    timestamp_to_index = {ts: i for i, ts in enumerate(all_timestamps)}

    open_until: Dict[ExitModel, Optional[datetime]] = {m: None for m in ALL_EXIT_MODELS}

    taken_signals.sort(key=lambda s: s.entry_candle.timestamp)

    # ---- PASS 1: resolve every trade's raw outcome (SL/Target hit, when,
    #      at what price) under all 3 exit models. This does NOT depend on
    #      position sizing or equity at all, so it's safe to do up front
    #      for every trade regardless of overlap settings. ----
    raw_results: List[Tuple["logic.TradeSignal", Dict, bool]] = []
    for sig in taken_signals:
        entry_idx = timestamp_to_index.get(sig.entry_candle.timestamp)
        if entry_idx is None:
            sig.ignored = True
            sig.ignore_reason = (
                f"Entry bar {sig.entry_candle.timestamp} not found in the {timeframe_folder} "
                f"candle data"
            )
            ignored_signals.append(sig)
            continue
        sig.order_time = sig.entry_candle.timestamp

        fill_idx = entry_idx
        fill_intrabar = False
        if getattr(sig, "await_limit_fill", False):
            # The limit is priced off the rule entry; for next-candle-close that price
            # is only known once the entry bar closes, so the order rests from the bar after.
            _ref_px, limit_first_idx = entry_order_reference(sig, entry_idx, all_open, all_close)
            found = hammer_context_logic.find_limit_fill_index(
                sig.direction,
                float(sig.entry_price),
                float(sig.stop_loss),
                all_high,
                all_low,
                all_open,
                limit_first_idx,
                config.max_forward_candles,
                target=float(sig.target),
            )
            if found is None:
                # Limit never filled — keep in ignored export (not a silent drop)
                sig.ignored = True
                sig.ignore_reason = (
                    "Pullback limit not filled (target traded first, stop gapped, "
                    "or not reached within scan window)"
                )
                ignored_signals.append(sig)
                continue
            fill_idx = found
            fill_open = float(all_open[fill_idx])
            limit_px = float(sig.entry_price)
            sl_px = float(sig.stop_loss)
            # Gap into the limit: fill at open when it is a better price still above SL.
            # Keep target fixed (RR from signal entry) — pullback must not move TP.
            if sig.direction == logic.TradeDirection.BUY:
                if fill_open <= limit_px and fill_open > sl_px:
                    sig.entry_price = fill_open
                fill_intrabar = fill_open > limit_px
                sig.risk = float(sig.entry_price) - sl_px
            else:
                if fill_open >= limit_px and fill_open < sl_px:
                    sig.entry_price = fill_open
                fill_intrabar = fill_open < limit_px
                sig.risk = sl_px - float(sig.entry_price)
            # Align overlap / event timing to the actual fill bar
            try:
                sig.entry_candle = logic.Candle(
                    all_timestamps[fill_idx],
                    fill_open,
                    float(all_high[fill_idx]),
                    float(all_low[fill_idx]),
                    float(all_close[fill_idx]),
                )
            except Exception:
                pass

        resting_fill = None
        if not getattr(sig, "await_limit_fill", False):
            ref_px, first_fill_idx = entry_order_reference(sig, entry_idx, all_open, all_close)
            if abs(float(sig.entry_price) - ref_px) > _ENTRY_PRICE_EPS:
                found_fill = find_entry_fill(
                    sig.direction,
                    float(sig.entry_price),
                    float(sig.stop_loss),
                    float(sig.target),
                    ref_px,
                    all_high,
                    all_low,
                    all_open,
                    first_fill_idx,
                    config.max_forward_candles,
                )
                if found_fill is None:
                    sig.ignored = True
                    sig.ignore_reason = (
                        "Entry price never traded (not reached within scan window, "
                        "or stop loss / target traded first)"
                    )
                    ignored_signals.append(sig)
                    continue
                fill_idx, fill_px, resting_fill, fill_intrabar = found_fill
                gap_risk = (fill_px - float(sig.stop_loss)) if sig.direction == logic.TradeDirection.BUY \
                    else (float(sig.stop_loss) - fill_px)
                breach = logic.sl_limit_breach(
                    gap_risk, _min_sl_for(config, logic_label), _max_sl_for(config, logic_label),
                )
                if breach:
                    sig.ignored = True
                    sig.ignore_reason = (
                        f"Fill {fill_px:.2f} (gap past the entry) makes SL distance "
                        f"{gap_risk:.2f} — {breach}"
                    )
                    ignored_signals.append(sig)
                    continue
                sig.entry_price = fill_px
                if sig.direction == logic.TradeDirection.BUY:
                    sig.risk = fill_px - float(sig.stop_loss)
                else:
                    sig.risk = float(sig.stop_loss) - fill_px
                sig.entry_candle = logic.Candle(
                    all_timestamps[fill_idx],
                    float(all_open[fill_idx]),
                    float(all_high[fill_idx]),
                    float(all_low[fill_idx]),
                    float(all_close[fill_idx]),
                )

        # Exit scan start — resting fills go live on their fill bar; otherwise
        # see _exit_scan_start_index.
        if resting_fill is not None:
            start = fill_idx
        else:
            start = _exit_scan_start_index(sig, fill_idx)
        end = min(start + config.max_forward_candles, len(all_high))
        if start >= len(all_high):
            # Entry on the last bar with nowhere to scan — empty window
            # (same as when fill_idx + 1 ran off the end pre-1.0.29).
            start = len(all_high)
            end = start

        management_trace = []
        raw_outcomes = resolve_rr_trailing_exit(
            sig.direction, sig.stop_loss, sig.target, sig.entry_price, sig.risk,
            all_high[start:end], all_low[start:end], all_timestamps[start:end], config,
            open_prices=all_open[start:end], close_prices=all_close[start:end], skip_first_open_check=fill_intrabar and start == fill_idx,
            trace=management_trace,
        ) or resolve_all_exit_models_for_trade(
            direction=sig.direction, sl=sig.stop_loss, target=sig.target,
            future_high=all_high[start:end], future_low=all_low[start:end],
            future_open=all_open[start:end], future_close=all_close[start:end],
            future_timestamps=all_timestamps[start:end],
            max_scan=config.max_forward_candles,
            prefill_first_bar=(
                fill_intrabar and start == fill_idx and resting_fill != ENTRY_FILL_STOP
            ),
            stop_fill_first_bar=fill_intrabar and resting_fill == ENTRY_FILL_STOP,
        )
        if management_trace:
            sig.managed_exit_stop = management_trace[-1]["stop"]
        if getattr(sig, "await_limit_fill", False):
            sig.entry_order_type = "PULLBACK_LIMIT"
        elif resting_fill is not None:
            sig.entry_order_type = resting_fill.upper()
        else:
            sig.entry_order_type = "MARKET"
        sig.filled_mid_bar = bool(fill_intrabar)
        # Entry at the entry bar's close (NEXT_CANDLE_CLOSE) comes after anything
        # that happened inside that bar; every other entry is at its open / mid-bar.
        enters_at_bar_close = start > fill_idx
        sig.enters_at_bar_close = bool(enters_at_bar_close)
        raw_results.append((sig, raw_outcomes, enters_at_bar_close))

    # Pullback limits and resting entries fill later than their signal bar: check
    # overlap in real fill order, or a late fill blocks trades that filled (and
    # closed) before it. Stable sort — a no-op when every trade filled on its entry bar.
    raw_results.sort(key=_fill_order_key)

    # ---- overlap filtering: mark SKIPPED_OVERLAP where a prior trade is
    #      still open at this signal's entry time (per exit model) ----
    filtered_outcomes: Dict[ExitModel, List[Tuple["logic.TradeSignal", TradeOutcome, Optional[float], Optional[datetime], Optional[int]]]] = {
        m: [] for m in ALL_EXIT_MODELS
    }
    data_end = all_timestamps[-1] if all_timestamps else None
    open_exit_px: Dict[ExitModel, Optional[float]] = {m: None for m in ALL_EXIT_MODELS}
    open_unresolved: Dict[ExitModel, bool] = {m: False for m in ALL_EXIT_MODELS}
    for sig, raw_outcomes, enters_at_bar_close in raw_results:
        entry_ts = sig.entry_candle.timestamp
        for exit_model in ALL_EXIT_MODELS:
            if not config.allow_overlapping_trades:
                busy_until = open_until[exit_model]
                # The previous trade exits somewhere inside its exit bar, so it is
                # still open at that bar's open: a new entry on that bar overlaps it,
                # unless the entry is at the bar's close or provably after that exit.
                # A trade still open when the data ends never frees the slot.
                still_open_blocking = busy_until is not None and (
                    entry_ts < busy_until
                    or (
                        entry_ts == busy_until
                        and (
                            open_unresolved[exit_model]
                            or (
                                not enters_at_bar_close
                                and not _exit_trades_before_fill(open_exit_px[exit_model], sig)
                            )
                        )
                    )
                )
                if still_open_blocking:
                    filtered_outcomes[exit_model].append((sig, TradeOutcome.SKIPPED_OVERLAP, None, None, None))
                    continue

            outcome, exit_price, exit_time, bars_held = raw_outcomes[exit_model]
            filtered_outcomes[exit_model].append((sig, outcome, exit_price, exit_time, bars_held))

            if not config.allow_overlapping_trades:
                open_exit_px[exit_model] = exit_price
                open_unresolved[exit_model] = False
                if exit_time is not None:
                    open_until[exit_model] = exit_time
                elif outcome == TradeOutcome.STILL_OPEN and data_end is not None:
                    # Unresolved trades still occupy the slot until data ends
                    open_until[exit_model] = data_end
                    open_unresolved[exit_model] = True

    return filtered_outcomes, ignored_signals


def settle_position_sizing(
    per_tf_filtered: List[Tuple[str, Dict[ExitModel, List[Tuple]]]],
    config: BacktestConfig,
) -> List[SimulatedTrade]:
    """
    Apply position sizing + P&L on ONE shared account across all timeframes.

    Each timeframe still applies its own overlap filter (a 3m trade does not
    block a 1h trade). Equity and compounding then run in true chronological
    order across every taken trade so PERCENT_OF_EQUITY cannot compound the
    same starting capital once per timeframe.
    """
    per_model_rows: Dict[ExitModel, List[Tuple]] = {m: [] for m in ALL_EXIT_MODELS}
    for tf_folder, filtered_outcomes in per_tf_filtered:
        for exit_model in ALL_EXIT_MODELS:
            for sig, outcome, exit_price, exit_time, bars_held in filtered_outcomes[exit_model]:
                per_model_rows[exit_model].append(
                    (tf_folder, sig, outcome, exit_price, exit_time, bars_held)
                )

    merged: Dict[int, SimulatedTrade] = {}

    for exit_model in ALL_EXIT_MODELS:
        rows = per_model_rows[exit_model]
        # Same-timestamp order: entries at the bar's open, then exits inside that bar,
        # then entries reached after the open (mid-bar fills, bar-close entries) so they
        # are sized on equity that already includes those exits. A late entry's own
        # exit on the same bar comes after it.
        events = []
        for i, (tf_folder, sig, outcome, exit_price, exit_time, bars_held) in enumerate(rows):
            entry_ts = sig.entry_candle.timestamp
            late_entry = bool(getattr(sig, "filled_mid_bar", False)
                              or getattr(sig, "enters_at_bar_close", False))
            events.append((entry_ts, 2 if late_entry else 0, i, "entry", tf_folder or ""))
            if outcome in (TradeOutcome.WIN, TradeOutcome.LOSS) and exit_time is not None:
                own_bar_after_late_entry = late_entry and exit_time == entry_ts
                events.append((exit_time, 3 if own_bar_after_late_entry else 1, i, "exit", tf_folder or ""))
        events.sort(key=lambda e: (e[0], e[1], e[4], e[2]))

        equity = config.starting_capital
        sized: Dict[int, Tuple[float, float]] = {}
        # Closed trades: equity right after their exit. Skipped / still-open rows
        # never change equity, so they keep the equity at their entry time.
        equity_after_by_idx: Dict[int, float] = {}
        settlement_sequence_by_idx: Dict[int, int] = {}
        settlement_sequence = 0

        for _, _, i, kind, _tf in events:
            tf_folder, sig, outcome, exit_price, exit_time, bars_held = rows[i]

            if kind == "entry":
                equity_after_by_idx[i] = equity
                if outcome == TradeOutcome.SKIPPED_OVERLAP:
                    sized[i] = (0.0, 0.0)
                    continue
                sized[i] = calculate_position_size(sig, config, equity)
            else:
                pos_size, _risk_usd = sized.get(i, (0.0, 0.0))
                equity += calculate_pnl(sig, outcome, exit_price, pos_size, config)
                equity_after_by_idx[i] = equity
                settlement_sequence_by_idx[i] = settlement_sequence
                settlement_sequence += 1

        for i, (tf_folder, sig, outcome, exit_price, exit_time, bars_held) in enumerate(rows):
            pos_size, risk_usd = sized.get(i, (0.0, 0.0))
            trade_pnl = (
                calculate_pnl(sig, outcome, exit_price, pos_size, config)
                if outcome in (TradeOutcome.WIN, TradeOutcome.LOSS) else 0.0
            )
            eq_after = equity_after_by_idx.get(i, config.starting_capital)
            key = id(sig)
            if key not in merged:
                merged[key] = SimulatedTrade(
                    signal=sig,
                    timeframe_folder=tf_folder,
                    entry_time=sig.entry_candle.timestamp,
                    outcomes={},
                    position_size={},
                    risk_usd={},
                    pnl={},
                    equity_after={},
                )
            merged[key].outcomes[exit_model] = (outcome, exit_price, exit_time, bars_held)
            merged[key].position_size[exit_model] = pos_size
            merged[key].risk_usd[exit_model] = risk_usd
            merged[key].pnl[exit_model] = trade_pnl
            merged[key].equity_after[exit_model] = eq_after
            if i in settlement_sequence_by_idx:
                merged[key].settlement_sequence[exit_model] = settlement_sequence_by_idx[i]

    return sorted(merged.values(), key=lambda t: (t.entry_time, t.timeframe_folder))


def backtest_single_timeframe(
    timeframe_folder: str,
    config: BacktestConfig,
) -> Tuple[List[SimulatedTrade], List["logic.TradeSignal"]]:
    """
    Runs the full pipeline for ONE timeframe:
        load candles -> signals -> forward exits -> size on that TF alone.
    Prefer run_full_backtest() so sizing uses one shared account.
    """
    filtered, ignored = simulate_timeframe_outcomes(timeframe_folder, config)
    ledger = settle_position_sizing([(timeframe_folder, filtered)], config)
    return ledger, ignored


def _equity_chain(group: List[SimulatedTrade], eq: float, m: "ExitModel",
                  _seen: Optional[set] = None) -> Optional[float]:
    """
    Trades exiting on the same timestamp (several timeframes / overlap on): find an order
    where each equity_after = previous equity + pnl. Returns the equity after the group,
    or None when no order works.
    """
    if not group:
        return eq
    seen = set() if _seen is None else _seen
    state = (tuple(sorted(id(t) for t in group)), round(eq, 6))
    if state in seen:
        return None
    seen.add(state)
    tol = 1e-6 * max(1.0, abs(eq))
    for k, t in enumerate(group):
        if abs(eq + float(t.pnl[m]) - float(t.equity_after[m])) <= tol:
            rest = _equity_chain(group[:k] + group[k + 1:], float(t.equity_after[m]), m, seen)
            if rest is not None:
                return rest
    return None


def check_ledger_invariants(trades: List[SimulatedTrade], config: BacktestConfig) -> List[str]:
    """
    End-of-run invariants for every pattern (one shared engine). Returns one line per
    violation (empty = all hold):
      - exit_time is never before entry_time
      - no two taken trades overlap within one exit model + timeframe (overlap off)
      - fixed exits are at TP/SL (or beyond SL on a gap); RR trailing exits have
        a price on the profitable/loss side of entry
      - every signal has a row in all 3 exit models (same total_signals per model);
        rows = wins + losses + skipped_overlap + still_open
      - pnl = (exit − entry) × size (sign flipped for SELL, slippage and commission applied)
      - equity_after = previous equity + pnl, in exit order, from starting capital
    """
    eps = 1e-6
    out: List[str] = []

    def tag(t):
        s = t.signal
        return (f"{t.timeframe_folder} signal {s.hammer_candle.timestamp:%Y-%m-%d %H:%M} "
                f"{s.direction.value} entry {float(s.entry_price):.2f} SL {float(s.stop_loss):.2f} "
                f"TP {float(s.target):.2f}")

    for t in trades:
        missing = [m.value for m in ALL_EXIT_MODELS if m not in t.outcomes]
        if missing:
            out.append(f"{tag(t)}: no row for exit model(s) {missing}")
    for m in ALL_EXIT_MODELS:
        counts = collections.Counter(t.outcomes[m][0] for t in trades if m in t.outcomes)
        if sum(counts.values()) != len(trades):
            out.append(f"[{m.value}] rows {sum(counts.values())} != signals {len(trades)}")
        for t in trades:
            if m not in t.outcomes:
                continue
            outcome, px, xt, _bars = t.outcomes[m]
            s = t.signal
            is_buy = s.direction == logic.TradeDirection.BUY
            if outcome in (TradeOutcome.WIN, TradeOutcome.LOSS):
                if xt is None or xt < t.entry_time:
                    out.append(f"{tag(t)} [{m.value}]: exit_time {xt} before entry_time {t.entry_time}")
                trailing = bool(getattr(config, "trailing_stop_enabled", False) or getattr(config, "break_even_stop_enabled", False))
                profitable = float(px) >= float(s.entry_price) - eps if is_buy else float(px) <= float(s.entry_price) + eps
                if outcome == TradeOutcome.WIN and not trailing and abs(float(px) - float(s.target)) > eps:
                    out.append(f"{tag(t)} [{m.value}]: WIN exit {px} != TP {s.target}")
                if outcome == TradeOutcome.WIN and trailing and not profitable:
                    out.append(f"{tag(t)} [{m.value}]: trailing WIN exit {px} is below entry")
                if outcome == TradeOutcome.LOSS and not trailing:
                    sl = float(s.stop_loss)
                    beyond = (float(px) <= sl + eps) if is_buy else (float(px) >= sl - eps)
                    if not beyond:
                        out.append(f"{tag(t)} [{m.value}]: LOSS exit {px} is not at/beyond SL {sl}")
                if outcome == TradeOutcome.LOSS and trailing and profitable:
                    out.append(f"{tag(t)} [{m.value}]: trailing LOSS exit {px} is on the profitable side of entry")
            size = t.position_size.get(m, 0.0)
            want = calculate_pnl(s, outcome, px, size, config)
            if abs(float(t.pnl.get(m, 0.0)) - want) > 1e-6 * max(1.0, abs(want)):
                out.append(f"{tag(t)} [{m.value}]: pnl {t.pnl.get(m)} != {want}")

        if not config.allow_overlapping_trades:
            by_tf: Dict[str, List[SimulatedTrade]] = collections.defaultdict(list)
            for t in trades:
                if m in t.outcomes and t.outcomes[m][0] != TradeOutcome.SKIPPED_OVERLAP:
                    by_tf[t.timeframe_folder].append(t)
            for tf, rows in by_tf.items():
                rows.sort(key=lambda t: (t.entry_time, bool(getattr(t.signal, "filled_mid_bar", False)
                                                              or getattr(t.signal, "enters_at_bar_close", False))))
                for prev, nxt in zip(rows, rows[1:]):
                    p_out, p_px, p_xt, _ = prev.outcomes[m]
                    if p_out == TradeOutcome.STILL_OPEN or p_xt is None:
                        out.append(f"{tag(nxt)} [{m.value}]: taken while {tag(prev)} is still open at data end")
                        continue
                    ets = nxt.entry_time
                    late = bool(getattr(nxt.signal, "enters_at_bar_close", False))
                    if ets < p_xt or (ets == p_xt and not late
                                      and not _exit_trades_before_fill(p_px, nxt.signal)):
                        out.append(f"{tag(nxt)} [{m.value}]: overlaps {tag(prev)} (open until {p_xt})")

        closed = [t for t in trades if m in t.outcomes
                  and t.outcomes[m][0] in (TradeOutcome.WIN, TradeOutcome.LOSS)]
        closed.sort(key=lambda t: t.outcomes[m][2])
        eq = float(config.starting_capital)
        i = 0
        while i < len(closed):
            j = i
            while j < len(closed) and closed[j].outcomes[m][2] == closed[i].outcomes[m][2]:
                j += 1
            group = closed[i:j]
            chain = _equity_chain(group, eq, m)
            if chain is None:
                out.append(
                    f"[{m.value}] exits at {closed[i].outcomes[m][2]}: no order of these trades gives "
                    f"equity_after = previous equity + pnl from {eq}: "
                    + "; ".join(f"{tag(t)} pnl {t.pnl[m]:.4f} equity_after {t.equity_after[m]:.4f}" for t in group)
                )
                eq = float(config.starting_capital) + sum(float(t.pnl[m]) for t in closed[:j])
            else:
                eq = chain
            i = j
    return out


def run_full_backtest(config: BacktestConfig) -> Tuple[List[SimulatedTrade], List["logic.TradeSignal"]]:
    """Run every timeframe, then size all trades on one shared account."""
    print(version.build_line())
    sizing_err = validate_position_sizing_config(config)
    if sizing_err:
        raise ValueError(sizing_err)

    per_tf_filtered: List[Tuple[str, Dict[ExitModel, List[Tuple]]]] = []
    full_ignored: List["logic.TradeSignal"] = []

    for tf_folder in config.timeframes_to_test:
        print(f"\n--- Backtesting {config.symbol} [{tf_folder}] ---")
        filtered, ignored = simulate_timeframe_outcomes(tf_folder, config)
        worst = filtered[ExitModel.WORST_CASE]
        skipped_count = sum(1 for row in worst if row[1] == TradeOutcome.SKIPPED_OVERLAP)
        open_count = sum(1 for row in worst if row[1] == TradeOutcome.STILL_OPEN)
        win_loss = sum(
            1 for row in worst
            if row[1] in (TradeOutcome.WIN, TradeOutcome.LOSS)
        )
        print(f"    Signals: {len(worst)} | Ignored (by logic.py): {len(ignored)} | "
              f"Skipped (overlap, worst_case view): {skipped_count} | "
              f"Still open (worst_case view): {open_count} | "
              f"Results Total Trades (WIN+LOSS): {win_loss}")
        per_tf_filtered.append((tf_folder, filtered))
        full_ignored.extend(ignored)

    ledger = settle_position_sizing(per_tf_filtered, config)
    problems = check_ledger_invariants(ledger, config)
    if problems:
        print(f"[INVARIANT FAIL] {len(problems)} ledger invariant violation(s):")
        for line in problems[:50]:
            print(f"    {line}")
    return ledger, full_ignored


# ============================================================================
# SECTION 7: LEDGER -> POLARS DATAFRAME (bridge into vectorized metrics)
# ============================================================================

EXIT_REASON_TP = "TP"
EXIT_REASON_SL = "SL"
EXIT_REASON_GAP_SL = "Gap past SL"


def exit_reason_for(
    direction: "logic.TradeDirection",
    outcome: TradeOutcome,
    exit_price: Optional[float],
    stop_loss: float,
    *, managed_stop: Optional[float] = None, target: Optional[float] = None, entry: Optional[float] = None,
) -> str:
    """
    Why the trade closed. "Gap past SL": the bar opened beyond the stop
    (weekend / news gap), so the exit is that open — the loss is larger
    than stop distance × size, exactly like an MT5 stop filled at the gap.
    """
    if managed_stop is not None and exit_price is not None and outcome in (TradeOutcome.WIN, TradeOutcome.LOSS):
        if target is not None and abs(float(exit_price)-float(target)) <= 1e-8:
            return EXIT_REASON_TP
        if abs(float(exit_price)-float(managed_stop)) > 1e-8:
            return "Gap past managed SL"
        if entry is not None and abs(float(managed_stop)-float(entry)) <= 1e-8:
            return "Break-even SL"
        return "Trailing SL" if abs(float(managed_stop)-float(stop_loss)) > 1e-8 else EXIT_REASON_SL
    if outcome == TradeOutcome.WIN:
        return EXIT_REASON_TP
    if outcome == TradeOutcome.LOSS:
        if exit_price is not None:
            px, sl = float(exit_price), float(stop_loss)
            is_buy = direction == logic.TradeDirection.BUY
            if (px < sl - 1e-9) if is_buy else (px > sl + 1e-9):
                return EXIT_REASON_GAP_SL
        return EXIT_REASON_SL
    if outcome == TradeOutcome.SKIPPED_OVERLAP:
        return "Skipped (overlap)"
    return "Still open"

def ledger_to_polars(
    trades: List[SimulatedTrade],
    *,
    session_clock: str = "broker",
    broker_utc_offset_hours: Optional[float] = None,
) -> pl.DataFrame:
    """
    Flattens the SimulatedTrade list into a long-format Polars DataFrame
    with ONE ROW PER (trade, exit_model) -- this shape is what makes all
    downstream metrics computable with a single group_by().agg() call
    per breakdown, instead of separate Python loops per exit model.
    """
    if not trades:
        return pl.DataFrame(schema={
            "timeframe": pl.Utf8, "direction": pl.Utf8, "hammer_color": pl.Utf8,
            "pattern_variant": pl.Utf8,
            "entry_time": pl.Datetime, "entry_time_ist": pl.Datetime,
            "entry_price": pl.Float64,
            "signal_entry_price": pl.Float64,
            "await_limit_fill": pl.Boolean,
            "entry_pullback_pct": pl.Float64,
            "stop_loss": pl.Float64, "target": pl.Float64,
            "risk_price_distance": pl.Float64, "rr_multiple_target": pl.Float64,
            "rr_actual": pl.Float64, "tp_buffer": pl.Float64,
            "signal_time": pl.Datetime, "order_time": pl.Datetime,
            "signal_open": pl.Float64, "signal_high": pl.Float64,
            "signal_low": pl.Float64, "signal_close": pl.Float64,
            "entry_rule": pl.Utf8, "entry_order_type": pl.Utf8, "filled_mid_bar": pl.Boolean,
            "models_disagree": pl.Boolean,
            "position_size": pl.Float64, "risk_usd": pl.Float64,
            "exit_model": pl.Utf8, "outcome": pl.Utf8, "exit_reason": pl.Utf8,
            "exit_price": pl.Float64, "exit_time": pl.Datetime, "exit_time_ist": pl.Datetime,
            "settlement_sequence": pl.Int64,
            "bars_held": pl.Int64, "pnl_usd": pl.Float64, "equity_after": pl.Float64,
            "year": pl.Int32, "month_key": pl.Utf8, "session": pl.Utf8,
            "session_clock": pl.Utf8,
        })

    rows = []
    for t in trades:
        sig = t.signal
        entry_ist = sessions.broker_to_ist(t.entry_time, broker_utc_offset_hours)
        signal_entry = getattr(sig, "signal_entry_price", None)
        await_limit = bool(getattr(sig, "await_limit_fill", False))
        pull_pct = getattr(sig, "entry_pullback_pct", None)
        best = t.outcomes[ExitModel.BEST_CASE]
        worst = t.outcomes[ExitModel.WORST_CASE]
        # Only a candle touching both SL and TP (or the limit fill and TP) can
        # split the models; overlap skips are a different reason.
        models_disagree = (
            TradeOutcome.SKIPPED_OVERLAP not in (best[0], worst[0])
            and (best[0] != worst[0] or best[1] != worst[1] or best[2] != worst[2])
        )
        # Pullback / resting fills keep the signal's TP, so the reward:risk
        # actually traded differs from the configured multiple.
        risk_px = float(sig.risk) if sig.risk is not None else 0.0
        rr_actual = (
            abs(float(sig.target) - float(sig.entry_price)) / risk_px
            if risk_px > 0 else None
        )
        order_time = getattr(sig, "order_time", None) or t.entry_time
        base = {
            "timeframe": t.timeframe_folder,
            "direction": sig.direction.value,
            "hammer_color": "GREEN" if sig.hammer_candle.is_green else (
                "RED" if sig.hammer_candle.is_red else "DOJI"),
            "pattern_variant": getattr(sig, "pattern_variant", None) or "",
            "entry_time": t.entry_time,
            "entry_time_ist": entry_ist,
            "entry_price": sig.entry_price,
            "signal_entry_price": float(signal_entry) if signal_entry is not None else None,
            "await_limit_fill": await_limit,
            "entry_pullback_pct": float(pull_pct) if pull_pct is not None else None,
            "stop_loss": sig.stop_loss,
            "target": sig.target,
            "risk_price_distance": sig.risk,
            "rr_multiple_target": sig.rr_multiple,
            "rr_actual": rr_actual,
            "tp_buffer": float(getattr(sig, "tp_buffer", 0.0) or 0.0),
            "signal_time": sig.hammer_candle.timestamp,
            "order_time": order_time,
            "signal_open": sig.hammer_candle.open,
            "signal_high": sig.hammer_candle.high,
            "signal_low": sig.hammer_candle.low,
            "signal_close": sig.hammer_candle.close,
            "entry_rule": getattr(sig, "entry_rule", None) or "",
            "entry_order_type": getattr(sig, "entry_order_type", None) or "MARKET",
            "filled_mid_bar": bool(getattr(sig, "filled_mid_bar", False)),
            "models_disagree": bool(models_disagree),
            "year": t.entry_time.year,
            "month_key": f"{t.entry_time.year:04d}-{t.entry_time.month:02d}",
            "session_clock": session_clock,
        }
        for exit_model in ALL_EXIT_MODELS:
            outcome, exit_price, exit_time, bars_held = t.outcomes[exit_model]
            pos_size = t.position_size.get(exit_model, 0.0) if isinstance(t.position_size, dict) else t.position_size
            risk_usd = t.risk_usd.get(exit_model, 0.0) if isinstance(t.risk_usd, dict) else t.risk_usd
            row = dict(base)
            row["position_size"] = pos_size
            row["risk_usd"] = risk_usd
            row["exit_model"] = exit_model.value
            row["outcome"] = outcome.value
            row["exit_reason"] = exit_reason_for(sig.direction, outcome, exit_price, sig.stop_loss,
                managed_stop=getattr(sig,"managed_exit_stop",None), target=sig.target, entry=sig.entry_price)
            row["exit_price"] = exit_price
            row["exit_time"] = exit_time
            row["exit_time_ist"] = sessions.broker_to_ist(exit_time, broker_utc_offset_hours)
            row["settlement_sequence"] = (
                t.settlement_sequence.get(exit_model)
                if isinstance(t.settlement_sequence, dict) else None
            )
            row["bars_held"] = bars_held
            row["pnl_usd"] = t.pnl[exit_model]
            row["equity_after"] = t.equity_after[exit_model]
            rows.append(row)

    df = pl.DataFrame(rows)
    return sessions.add_session_column(
        df,
        entry_col="order_time",
        clock=session_clock,
        broker_utc_offset_hours=broker_utc_offset_hours,
    )


# ============================================================================
# SECTION 8: VECTORIZED METRICS ENGINE (Polars group_by + agg expressions)
# ============================================================================

def _add_helper_columns(df: pl.DataFrame) -> pl.DataFrame:
    """Adds boolean/derived columns used repeatedly by the metrics
    expressions below, computed once as vectorized Polars expressions."""
    if "exit_reason" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Utf8).alias("exit_reason"))
    if "models_disagree" not in df.columns:
        df = df.with_columns(pl.lit(False).alias("models_disagree"))
    resolved = pl.col("outcome").is_in(["WIN", "LOSS"])
    net_win = resolved & ((pl.col("pnl_usd") > 0) | ((pl.col("pnl_usd") == 0) & (pl.col("outcome") == "WIN")))
    net_loss = resolved & ((pl.col("pnl_usd") < 0) | ((pl.col("pnl_usd") == 0) & (pl.col("outcome") == "LOSS")))
    return df.with_columns([
        net_win.alias("is_win"),
        (pl.col("exit_reason") == EXIT_REASON_GAP_SL).fill_null(False).alias("is_gap_sl"),
        net_loss.alias("is_loss"),
        (pl.col("outcome") == "STILL_OPEN").alias("is_still_open"),
        (pl.col("outcome") == "SKIPPED_OVERLAP").alias("is_skipped"),
        pl.when(net_win).then(pl.col("pnl_usd")).otherwise(None).alias("win_pnl"),
        pl.when(net_loss).then(pl.col("pnl_usd")).otherwise(None).alias("loss_pnl"),
        pl.when(net_win).then(pl.col("bars_held")).otherwise(None).alias("win_bars"),
        pl.when(net_loss).then(pl.col("bars_held")).otherwise(None).alias("loss_bars"),
        pl.when(pl.col("risk_usd") > 0)
          .then(pl.col("pnl_usd") / pl.col("risk_usd"))
          .otherwise(None).alias("r_multiple"),
    ])


def _streaks_and_drawdown(sub: pl.DataFrame, starting_capital: float) -> Dict[str, float]:
    """
    Streaks and drawdown are inherently sequential (each step depends on
    the running state from the previous one), so unlike the other metrics
    they can't be a single stateless Polars expression. This function
    still uses vectorized NumPy array ops (not a manual Python loop with
    per-element branching) to compute both in one pass.
    """
    if sub.height == 0:
        return {
            "max_drawdown_usd": 0.0, "max_drawdown_pct": 0.0,
            "max_consecutive_wins": 0, "max_consecutive_losses": 0,
            "ending_capital": starting_capital,
        }

    # Equity only changes when a trade closes — order by exit so overlapping
    # trades (multi-timeframe / overlap allowed) build the true equity path.
    if "settlement_sequence" in sub.columns:
        # Keep the exact order recorded by the sizing engine when several
        # exits share one candle timestamp.
        ordered = sub.sort("settlement_sequence", nulls_last=True)
    elif "exit_time" in sub.columns:
        ordered = sub.sort(["exit_time", "entry_time"], nulls_last=True)
    else:
        ordered = sub.sort("entry_time")
    outcomes = ordered["outcome"].to_numpy()
    pnls = ordered["pnl_usd"].to_numpy()

    # keep only resolved trades (WIN/LOSS) for equity curve + drawdown
    resolved_mask = np.isin(outcomes, ["WIN", "LOSS"])
    resolved_pnls = pnls[resolved_mask]

    equity_curve = np.concatenate(([starting_capital], starting_capital + np.cumsum(resolved_pnls)))
    running_peak = np.maximum.accumulate(equity_curve)
    drawdown_usd = running_peak - equity_curve
    drawdown_pct = np.where(running_peak > 0, drawdown_usd / running_peak * 100.0, 0.0)

    max_dd_usd = float(drawdown_usd.max()) if len(drawdown_usd) else 0.0
    max_dd_pct = float(drawdown_pct.max()) if len(drawdown_pct) else 0.0
    ending_capital = float(equity_curve[-1]) if len(equity_curve) else starting_capital

    # streaks via vectorized run-length encoding on the resolved outcomes only
    resolved_outcomes = outcomes[resolved_mask]
    is_win = ((resolved_pnls > 0) | ((resolved_pnls == 0) & (resolved_outcomes == "WIN"))).astype(np.int8)
    is_loss = ((resolved_pnls < 0) | ((resolved_pnls == 0) & (resolved_outcomes == "LOSS"))).astype(np.int8)

    def _max_streak(binary_arr: np.ndarray) -> int:
        if binary_arr.size == 0:
            return 0
        # run-length via diff on a padded array (fully vectorized)
        padded = np.concatenate(([0], binary_arr, [0]))
        diffs = np.diff(padded)
        run_starts = np.where(diffs == 1)[0]
        run_ends = np.where(diffs == -1)[0]
        if run_starts.size == 0:
            return 0
        return int((run_ends - run_starts).max())

    return {
        "max_drawdown_usd": max_dd_usd,
        "max_drawdown_pct": max_dd_pct,
        "max_consecutive_wins": _max_streak(is_win),
        "max_consecutive_losses": _max_streak(is_loss),
        "ending_capital": ending_capital,
    }


def compute_metrics_grouped(
    df: pl.DataFrame,
    group_cols: List[str],
    starting_capital: float,
    total_signals_by_group: Optional[Dict] = None,
    include_account_metrics: Optional[bool] = None,
) -> pl.DataFrame:
    """
    Computes the FULL metrics table for every (exit_model, *group_cols)
    combination using Polars group_by().agg() -- a single vectorized
    aggregation pass instead of looping through groups in Python.

    group_cols examples: [] for overall, ["year"], ["month_key"],
    ["timeframe"], ["direction"].

    Account-level fields are only valid for the complete account ledger.
    For a trade subset such as a session or direction, they are null unless
    the caller explicitly establishes a separate account. Streaks/drawdown
    are appended afterward per-group (see
    _streaks_and_drawdown) since those are sequential by nature.
    """
    if df.height == 0:
        return pl.DataFrame()

    if include_account_metrics is None:
        include_account_metrics = not group_cols

    df = _add_helper_columns(df)
    keys = ["exit_model"] + group_cols

    agg_df = df.group_by(keys).agg([
        pl.len().alias("total_rows"),
        pl.col("is_win").sum().alias("wins"),
        pl.col("is_loss").sum().alias("losses"),
        pl.col("is_still_open").sum().alias("still_open"),
        pl.col("is_skipped").sum().alias("skipped_overlap"),
        pl.col("win_pnl").sum().alias("gross_profit"),
        pl.col("loss_pnl").sum().alias("gross_loss"),
        pl.col("win_pnl").max().alias("largest_win_usd"),
        pl.col("loss_pnl").min().alias("largest_loss_usd"),
        pl.col("is_gap_sl").sum().alias("gap_past_sl_losses"),
        (pl.col("models_disagree").fill_null(False) & pl.col("outcome").is_in(["WIN", "LOSS"]))
          .sum().alias("trades_where_models_differ"),
        pl.col("win_bars").mean().alias("avg_bars_held_win"),
        pl.col("loss_bars").mean().alias("avg_bars_held_loss"),
        pl.col("r_multiple").filter(pl.col("outcome").is_in(["WIN", "LOSS"])).mean().alias("avg_rr_achieved"),
        pl.when(pl.col("outcome").is_in(["WIN", "LOSS"]))
          .then(pl.col("pnl_usd")).otherwise(None).mean().alias("avg_trade_usd"),
        pl.when(pl.col("outcome").is_in(["WIN", "LOSS"]))
          .then(pl.col("pnl_usd")).otherwise(None).std().alias("pnl_std"),
        # Sortino downside deviation: RMS of min(pnl, 0) over every resolved trade
        # (target return 0), not the spread of the losing trades alone.
        pl.when(pl.col("outcome").is_in(["WIN", "LOSS"]))
          .then(pl.min_horizontal(pl.col("pnl_usd"), pl.lit(0.0)) ** 2)
          .otherwise(None).mean().sqrt().alias("downside_dev"),
    ])

    agg_df = agg_df.with_columns([
        (pl.col("wins") + pl.col("losses")).alias("total_trades"),
        pl.col("gross_profit").fill_null(0.0),
        pl.col("gross_loss").fill_null(0.0),
    ])

    agg_df = agg_df.with_columns([
        pl.when(pl.col("wins") > 0)
          .then(pl.col("gross_profit") / pl.col("wins"))
          .otherwise(None).alias("avg_win_usd"),
        pl.when(pl.col("losses") > 0)
          .then(pl.col("gross_loss") / pl.col("losses"))
          .otherwise(None).alias("avg_loss_usd"),
    ])

    agg_df = agg_df.with_columns([
        (pl.col("gross_profit") + pl.col("gross_loss")).alias("net_pnl"),
        pl.when(pl.col("total_trades") > 0)
          .then(pl.col("wins") / pl.col("total_trades") * 100.0)
          .otherwise(0.0).alias("win_rate_pct"),
        pl.when(pl.col("gross_loss") != 0)
          .then(pl.col("gross_profit") / pl.col("gross_loss").abs())
          .otherwise(None).alias("profit_factor"),
        pl.when(pl.col("avg_loss_usd") != 0)
          .then(pl.col("avg_win_usd") / pl.col("avg_loss_usd").abs())
          .otherwise(None).alias("payoff_ratio"),
    ])

    agg_df = agg_df.with_columns([
        pl.col("avg_trade_usd").fill_null(0.0).alias("expectancy_usd"),
        # ---- GUARD against near-zero std blowing up Sharpe/Sortino ----
        # With FIXED_RISK_USD or FIXED_UNITS sizing, every losing trade
        # can be numerically identical (e.g. always exactly -100.0), so
        # the true standard deviation is legitimately 0 -- but floating
        # point arithmetic over large trade counts leaves tiny non-zero
        # noise (~1e-15) instead of an exact 0. Dividing by that noise
        # produces meaningless numbers in the quadrillions. A relative
        # epsilon (scaled to the actual size of avg_trade_usd, not a
        # fixed absolute constant) correctly treats "effectively zero
        # variance" as "ratio undefined" and reports null instead of a
        # nonsense figure -- the mathematically honest outcome, since
        # Sharpe/Sortino are genuinely undefined when volatility is zero.
        pl.when(pl.col("pnl_std") > (pl.col("avg_trade_usd").abs().clip(lower_bound=1.0) * 1e-9))
          .then(pl.col("avg_trade_usd") / pl.col("pnl_std"))
          .otherwise(None).alias("sharpe_ratio"),
        # No losing trades → downside deviation 0 → Sortino undefined (null).
        pl.when(pl.col("downside_dev") > (pl.col("avg_trade_usd").abs().clip(lower_bound=1.0) * 1e-9))
          .then(pl.col("avg_trade_usd") / pl.col("downside_dev"))
          .otherwise(None).alias("sortino_ratio"),
    ])

    # ---- sequential metrics: drawdown + streaks, appended per group ----
    extra_rows = []
    key_combos = agg_df.select(keys).unique().rows(named=True)
    for combo in key_combos:
        filt = df
        for k, v in combo.items():
            filt = filt.filter(pl.col(k) == v)
        stats = _streaks_and_drawdown(filt, starting_capital)
        row = dict(combo)
        row.update(stats)
        extra_rows.append(row)

    extra_df = pl.DataFrame(extra_rows)
    result = agg_df.join(extra_df, on=keys, how="left")

    result = result.with_columns([
        pl.lit(starting_capital).alias("starting_capital"),
        pl.when(starting_capital > 0)
          .then((pl.col("ending_capital") - starting_capital) / starting_capital * 100.0)
          .otherwise(0.0).alias("total_return_pct"),
    ])

    if not include_account_metrics:
        result = result.with_columns([
            pl.lit(None, dtype=pl.Float64).alias("starting_capital"),
            pl.lit(None, dtype=pl.Float64).alias("ending_capital"),
            pl.lit(None, dtype=pl.Float64).alias("total_return_pct"),
            pl.lit(None, dtype=pl.Float64).alias("max_drawdown_usd"),
            pl.lit(None, dtype=pl.Float64).alias("max_drawdown_pct"),
        ])

    if total_signals_by_group is not None:
        sig_counts = []
        for combo in key_combos:
            group_key = tuple(combo.get(c) for c in group_cols) if group_cols else ()
            sig_counts.append({**combo, "total_signals": total_signals_by_group.get(group_key, combo.get("total_trades", 0) + combo.get("skipped_overlap", 0) + combo.get("still_open", 0))})
        sig_df = pl.DataFrame(sig_counts)
        result = result.join(sig_df, on=keys, how="left")
    else:
        result = result.with_columns(
            (pl.col("total_trades") + pl.col("skipped_overlap") + pl.col("still_open")).alias("total_signals")
        )

    group_label_expr = pl.lit("ALL") if not group_cols else pl.concat_str(
        [pl.col(c).cast(pl.Utf8) for c in group_cols], separator="_"
    )
    result = result.with_columns(group_label_expr.alias("group"))

    final_cols = [
        "group", "exit_model", "total_signals", "total_trades", "skipped_overlap",
        "still_open", "wins", "losses", "win_rate_pct", "gross_profit", "gross_loss",
        "net_pnl", "avg_win_usd", "avg_loss_usd", "avg_trade_usd", "largest_win_usd",
        "largest_loss_usd", "gap_past_sl_losses", "trades_where_models_differ",
        "profit_factor", "expectancy_usd", "payoff_ratio",
        "avg_rr_achieved", "avg_bars_held_win", "avg_bars_held_loss",
        "max_drawdown_usd", "max_drawdown_pct", "max_consecutive_wins",
        "max_consecutive_losses", "sharpe_ratio", "sortino_ratio",
        "starting_capital", "ending_capital", "total_return_pct",
    ]
    for c in final_cols:
        if c not in result.columns:
            result = result.with_columns(pl.lit(None).alias(c))

    result = result.select(final_cols).sort(["exit_model", "group"])
    if group_cols == ["timeframe"] and "group" in result.columns:
        try:
            from candle_resample import logic_label_for_folder

            folders = result["group"].unique().to_list()
            mapping = {f: logic_label_for_folder(str(f)) for f in folders if f is not None}
        except Exception:
            mapping = {
                "1min": "1m", "3min": "3m", "5min": "5m", "10min": "10m",
                "15min": "15m", "30min": "30m", "1hour": "1h",
            }
        result = result.with_columns(
            pl.col("group").replace(mapping).alias("group")
        )
    if group_cols == ["session"] and "group" in result.columns:
        order = {name: i for i, name in enumerate(sessions.SESSION_ORDER)}
        result = result.with_columns(
            pl.col("group").replace(order).cast(pl.Int32).alias("_session_ord")
        ).sort(["exit_model", "_session_ord"]).drop("_session_ord")
    return result


# ============================================================================
# SECTION 9: EXPORT HELPERS
# ============================================================================

def export_trade_ledger(df: pl.DataFrame, filepath: str) -> None:
    df.write_csv(filepath)


def export_ignored_signals(ignored: List["logic.TradeSignal"], filepath: str) -> None:
    if not ignored:
        pl.DataFrame(schema={
            "timeframe": pl.Utf8, "direction": pl.Utf8, "hammer_color": pl.Utf8,
            "pattern_variant": pl.Utf8,
            "hammer_time": pl.Utf8, "ignore_reason": pl.Utf8,
        }).write_csv(filepath)
        return

    rows = [{
        "timeframe": sig.timeframe,
        "direction": sig.direction.value if sig.direction else "",
        "hammer_color": "GREEN" if sig.hammer_candle.is_green else (
            "RED" if sig.hammer_candle.is_red else "DOJI"),
        "pattern_variant": getattr(sig, "pattern_variant", None) or "",
        "hammer_time": str(sig.hammer_candle.timestamp),
        "ignore_reason": sig.ignore_reason or "",
    } for sig in ignored]
    pl.DataFrame(rows).write_csv(filepath)


def export_skipped_and_open(df: pl.DataFrame, out_dir: str) -> None:
    """
    Exports every SKIPPED_OVERLAP row and every STILL_OPEN row separately,
    per exit model, so nothing that got excluded from the win/loss
    metrics is silently lost -- you can inspect exactly what was skipped
    and why.
    """
    if df.height == 0:
        df.write_csv(os.path.join(out_dir, "skipped_overlap.csv"))
        df.write_csv(os.path.join(out_dir, "still_open.csv"))
        return

    skipped = df.filter(pl.col("outcome") == "SKIPPED_OVERLAP")
    still_open = df.filter(pl.col("outcome") == "STILL_OPEN")
    skipped.write_csv(os.path.join(out_dir, "skipped_overlap.csv"))
    still_open.write_csv(os.path.join(out_dir, "still_open.csv"))


# ============================================================================
# SECTION 10: TOP-LEVEL RUNNER
# ============================================================================

def run_backtest_and_export(
    config: BacktestConfig, manifest_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, pl.DataFrame]:
    """
    Full pipeline: run_full_backtest() -> ledger_to_polars() ->
    compute_metrics_grouped() for every breakdown -> export everything
    to CSV under output/<run_name>/, plus data_manifest.json/.txt naming
    the exact candles used (manifest_extra: preset / UI facts to add).
    Returns the metrics tables as Polars DataFrames.

    When market_data is BOTH, runs spot and futures separately (whichever
    exist), tags each trade with a market column, and merges results.
    """
    print("=" * 70)
    print(f"BACKTEST: {config.symbol} | Pattern: {config.pattern_type} | "
          f"Timeframes: {config.timeframes_to_test}")
    market_setting = getattr(config, "market_data", MarketDataSource.SPOT)
    market_label = (
        market_setting.value if isinstance(market_setting, MarketDataSource)
        else str(market_setting)
    )
    print(f"Market data: {market_label}")
    if hammer_context_logic.is_context_pattern_type(config.pattern_type):
        try:
            if hwc35_logic.is_pattern_type(config.pattern_type):
                print(hwc35_logic.describe_rules(config.strategy_config))
                print(hwc35_logic.describe_entry_exit(config.strategy_config))
            else:
                print(hwc_logic.describe_rules(config.strategy_config))
                print(hwc_logic.describe_entry_exit(config.strategy_config))
        except Exception as e:
            print(f"[WARN] Could not print Hammer-with-candles rules: {e}")
    print(f"Overlap allowed: {config.allow_overlapping_trades} | "
          f"Sizing: {_sizing_mode(config).value}")
    print(sessions.describe_sessions(
        clock=getattr(config, "session_clock", "broker"),
        broker_utc_offset_hours=getattr(config, "broker_utc_offset_hours", None),
    ))
    if getattr(config, "ist_time_filter_enabled", False):
        print(
            f"IST time filter: {config.ist_time_start}–{config.ist_time_end} IST "
            f"(CSV/source offset when supplied; otherwise IC Markets GMT+2/GMT+3 by bar date)"
        )
    print("=" * 70)

    targets = expand_market_targets(
        config.data_root, config.symbol, market_setting,
    )
    if not targets:
        # Fall back to whatever resolve returns so empty-run messaging still works
        eff_root, eff_sym = resolve_symbol_data_root(
            config.data_root, config.symbol, preferred=market_setting,
        )
        targets = [(market_label if market_label != "both" else "spot", eff_root, eff_sym)]

    frames: List[pl.DataFrame] = []
    all_ignored: List = []
    load_log: List[dict] = []
    for label, eff_root, eff_sym in targets:
        print(f"\n--- Market: {label} → {eff_root}/{eff_sym} ---")
        sub = replace(
            config,
            data_root=eff_root,
            symbol=eff_sym,
            market_data=(
                MarketDataSource.FUTURES if label == "futures"
                else MarketDataSource.SPOT
            ),
        )
        token = _LOAD_LOG.set(load_log)
        try:
            ledger, ignored = run_full_backtest(sub)
        finally:
            _LOAD_LOG.reset(token)
        all_ignored.extend(ignored)
        config.broker_utc_offset_hours = sub.broker_utc_offset_hours
        part = ledger_to_polars(
            ledger,
            session_clock=getattr(sub, "session_clock", "broker"),
            broker_utc_offset_hours=getattr(sub, "broker_utc_offset_hours", None),
        )
        if part.height == 0:
            print(f"[WARN] No trades for market={label}.")
            continue
        part = part.with_columns(pl.lit(label).alias("market"))
        frames.append(part)

    if frames:
        df = pl.concat(frames, how="diagonal_relaxed")
    else:
        df = ledger_to_polars(
            [],
            session_clock=getattr(config, "session_clock", "broker"),
            broker_utc_offset_hours=getattr(config, "broker_utc_offset_hours", None),
        )
        if "market" not in df.columns:
            df = df.with_columns(pl.lit(None).cast(pl.Utf8).alias("market"))

    if df.height == 0:
        print("\n[WARN] No trades were generated. Check your data folder, "
              "symbol name, and date range.")

    out_dir = os.path.join(config.output_root, config.run_name)
    os.makedirs(out_dir, exist_ok=True)

    export_trade_ledger(df, os.path.join(out_dir, "trade_ledger.csv"))
    export_ignored_signals(all_ignored, os.path.join(out_dir, "ignored_signals.csv"))
    export_skipped_and_open(df, out_dir)
    manifest = run_manifest.write(out_dir, config, load_log, extra=manifest_extra)
    print("\n" + run_manifest.to_text(manifest))

    # Each market runs its own account from starting_capital (sizing/compounding are
    # per market), so combined breakdowns start from the capital of all of them.
    accounts = max(1, len(frames))
    combined_capital = config.starting_capital * accounts
    tables: Dict[str, pl.DataFrame] = {
        "overall": compute_metrics_grouped(df, [], combined_capital),
        "by_year": compute_metrics_grouped(df, ["year"], combined_capital),
        "by_month": compute_metrics_grouped(df, ["month_key"], combined_capital),
        "by_timeframe": compute_metrics_grouped(df, ["timeframe"], combined_capital),
        "by_direction": compute_metrics_grouped(df, ["direction"], combined_capital),
        "by_session": compute_metrics_grouped(df, ["session"], combined_capital),
    }
    if "market" in df.columns and df.height and df["market"].n_unique() > 1:
        tables["by_market"] = compute_metrics_grouped(
            df, ["market"], config.starting_capital, include_account_metrics=True,
        )

    for name, table in tables.items():
        exported = table if table.columns else pl.DataFrame(schema={"exit_model": pl.Utf8, "group": pl.Utf8})
        exported.write_csv(os.path.join(out_dir, f"summary_{name}.csv"))

    print(f"\n[OK] Exported to: {out_dir}/")
    print("    trade_ledger.csv, ignored_signals.csv, skipped_overlap.csv, still_open.csv,")
    print("    summary_overall.csv, summary_by_year.csv, summary_by_month.csv,")
    print("    summary_by_timeframe.csv, summary_by_direction.csv, summary_by_session.csv,")
    print("    data_manifest.json, data_manifest.txt")
    if "by_market" in tables:
        print("    summary_by_market.csv")

    if tables["overall"].height:
        print("\n--- QUICK OVERALL SUMMARY (all 3 exit models) ---")
        for row in tables["overall"].rows(named=True):
            pf = f"{row['profit_factor']:.2f}" if row["profit_factor"] is not None else "N/A"
            print(f"  [{row['exit_model']:12}] Trades={row['total_trades']:>5} | "
                  f"WinRate={row['win_rate_pct']:5.1f}% | NetPnL=${row['net_pnl']:>10.2f} | "
                  f"PF={pf:>5} | MaxDD=${row['max_drawdown_usd']:>9.2f} | "
                  f"Return={row['total_return_pct']:6.2f}%")

        sess = tables.get("by_session")
        if sess is not None and sess.height:
            print(f"\n--- BY SESSION ({sessions.DATA_SOURCE_NOTE}) ---")
            wc = sess.filter(pl.col("exit_model") == "worst_case").sort("group")
            for row in wc.iter_rows(named=True):
                pf = f"{row['profit_factor']:.2f}" if row.get("profit_factor") is not None else "N/A"
                print(
                    f"  [{row['group']:6}] Trades={row['total_trades']:>5} | "
                    f"WinRate={row['win_rate_pct']:5.1f}% | NetPnL=${row['net_pnl']:>10.2f} | PF={pf}"
                )

        by_m = tables.get("by_market")
        if by_m is not None and by_m.height:
            print("\n--- BY MARKET ---")
            wc = by_m.filter(pl.col("exit_model") == "worst_case").sort("group")
            for row in wc.iter_rows(named=True):
                pf = f"{row['profit_factor']:.2f}" if row.get("profit_factor") is not None else "N/A"
                print(
                    f"  [{row['group']:8}] Trades={row['total_trades']:>5} | "
                    f"WinRate={row['win_rate_pct']:5.1f}% | NetPnL=${row['net_pnl']:>10.2f} | PF={pf}"
                )

    tables["ledger"] = df
    return tables


# ============================================================================
# SECTION 11: DEMO / EXAMPLE USAGE
# ============================================================================

if __name__ == "__main__":
    # ------------------------------------------------------------------
    # RUN 1: no overlap, fixed $ risk per trade
    # ------------------------------------------------------------------
    config_no_overlap = BacktestConfig(
        symbol="XAUUSD",
        timeframes_to_test=["3min", "5min", "1hour"],
        position_sizing_mode=PositionSizingMode.FIXED_RISK_USD,
        fixed_risk_usd=100.0,
        starting_capital=10000.0,
        allow_overlapping_trades=False,
        run_name="run_no_overlap",
    )
    run_backtest_and_export(config_no_overlap)

    print("\n\n")

    # ------------------------------------------------------------------
    # RUN 2: overlapping trades allowed, percent-of-equity sizing
    #        (compounding) -- compare against Run 1
    # ------------------------------------------------------------------
    # NOTE: PERCENT_OF_EQUITY + allow_overlapping_trades=True is the
    # highest-trade-count, highest-compounding combination. With very
    # large trade counts (tens of thousands, realistic on 3m/5m data
    # across years), any sustained edge compounds into very large numbers
    # very quickly -- this is correct math, not unrealistic simulation
    # bugs, but it stops being a meaningful "account projection" past a
    # certain point. max_equity_multiple (default 50x starting_capital)
    # keeps this bounded and readable. Raise/lower it in BacktestConfig
    # if you want a different ceiling, or switch to FIXED_RISK_USD for a
    # sizing mode that's immune to compounding blowup entirely.
    config_overlap = BacktestConfig(
        symbol="XAUUSD",
        timeframes_to_test=["3min", "5min", "1hour"],
        position_sizing_mode=PositionSizingMode.PERCENT_OF_EQUITY,
        risk_pct_of_equity=1.0,
        starting_capital=10000.0,
        max_equity_multiple=50.0,
        allow_overlapping_trades=True,
        run_name="run_with_overlap",
    )
    run_backtest_and_export(config_overlap)
