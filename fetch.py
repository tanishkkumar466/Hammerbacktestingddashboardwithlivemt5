"""
fetcher.py -- uploaded version, saved here for review/testing
"""

import os
import sys
import time
import argparse
from dataclasses import dataclass, field, asdict
import uuid
import random
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional, Tuple

import csv
import math
import hashlib
import shutil
import json

import data_paths
import data_quality

try:
    from broker import ensure_mt5_symbol_visible
except ImportError:
    ensure_mt5_symbol_visible = None  # type: ignore


@contextmanager
def _hold_mt5_lock(lock):
    """Serialize MT5 API calls when sharing a Live broker connection."""
    if lock is None:
        yield
    else:
        with lock:
            yield


# ============================================================================
# SECTION 1: CONFIG
# ============================================================================

SYMBOLS: List[str] = [
    "XAUUSD",
]

TIMEFRAMES: Dict[str, str] = {
    "1min":  "TIMEFRAME_M1",
    "3min":  "TIMEFRAME_M3",
    "5min":  "TIMEFRAME_M5",
    "10min": "TIMEFRAME_M10",
    "15min": "TIMEFRAME_M15",
    "30min": "TIMEFRAME_M30",
    "1hour": "TIMEFRAME_H1",
}

START_DATE = datetime(2005, 1, 1, tzinfo=timezone.utc)
END_DATE = datetime.now(timezone.utc)

OUTPUT_ROOT = "data"

CHUNK_BY = "month"

# Spot vs futures live in separate subfolders under the data root:
#   data/spot/<symbol>/…
#   data/futures/<symbol>/…
# Legacy layout data/<symbol>/… is treated as spot when updating.
MARKET_SPOT = "spot"
MARKET_FUTURES = "futures"
MARKET_TYPES = (MARKET_SPOT, MARKET_FUTURES)

# ---- retry settings for MT5 requests (server hiccups happen over a
#      20-year pull, so failed chunks get retried instead of silently
#      skipped) ----
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5

# ---- data quality check settings ----
# A "gap" is flagged if the time between two consecutive candles is
# bigger than expected_gap_multiplier x the timeframe's normal spacing.
# Weekend closures (market shut Fri evening -> Sun evening) are excluded
# automatically so they don't get flagged as errors.
EXPECTED_GAP_MULTIPLIER = 2.0

TIMEFRAME_MINUTES: Dict[str, int] = {
    "1min": 1, "3min": 3, "5min": 5, "10min": 10, "15min": 15, "30min": 30, "1hour": 60,
}


# ============================================================================
# SECTION 2: FOLDER / FILE STRUCTURE HELPERS
# ============================================================================

def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _root(output_root: Optional[str] = None) -> str:
    return (output_root or OUTPUT_ROOT).strip() or OUTPUT_ROOT


def normalize_market_type(market_type: Optional[str]) -> str:
    mt = (market_type or MARKET_SPOT).strip().lower()
    if mt in ("future", "fut", "fwd", "forward"):
        mt = MARKET_FUTURES
    if mt not in MARKET_TYPES:
        return MARKET_SPOT
    return mt


def market_data_root(
    output_root: Optional[str] = None,
    market_type: Optional[str] = None,
) -> str:
    """
    Absolute/relative path where symbol folders live for this market type.
    If output_root already ends with spot/ or futures/, it is adjusted to
    the requested market type instead of nesting again.
    """
    root = os.path.normpath(_root(output_root))
    mt = normalize_market_type(market_type)
    base = os.path.basename(root).lower()
    if base in MARKET_TYPES:
        parent = os.path.dirname(root) or "."
        return os.path.normpath(os.path.join(parent, mt))
    return os.path.normpath(os.path.join(root, mt))


def classify_market_type(
    symbol: str,
    mt5_info: Optional[object] = None,
) -> str:
    """
    Guess spot vs futures from MT5 symbol_info (when available) or the name.

    Returns MARKET_SPOT or MARKET_FUTURES. Prefer explicit MT5 fields; fall
    back to path/description keywords and symbol-name heuristics.
    """
    sym = (symbol or "").strip()
    # --- MT5 symbol_info hints ---
    if mt5_info is not None:
        try:
            exp = int(getattr(mt5_info, "expiration_time", 0) or 0)
            if exp > 0:
                return MARKET_FUTURES
        except (TypeError, ValueError):
            pass
        path = str(getattr(mt5_info, "path", "") or "").lower()
        desc = str(getattr(mt5_info, "description", "") or "").lower()
        blob = f"{path} {desc} {sym.lower()}"
        fut_keys = (
            "future", "futures", "fwd", "forward", "comex", "cme", "nymex",
            "expiry", "expiration", "contango",
        )
        spot_keys = ("spot", "forex", "fx ", "cfd", "metal", "metals", "otc")
        if any(k in blob for k in fut_keys):
            return MARKET_FUTURES
        if any(k in blob for k in spot_keys):
            return MARKET_SPOT

    # --- name heuristics (offline / no MT5) ---
    s = sym.upper().replace(" ", "")
    if not s:
        return MARKET_SPOT
    # Contract-month style: XAUz25, GCZ5, CLH6, XAUUSD-JUN25
    if re.search(r"(20\d{2}|[FGHJKMNQUVXZ]\d{1,2})$", s):
        # Avoid treating plain XAUUSD / EURUSD as futures
        if re.search(r"[FGHJKMNQUVXZ]\d{1,2}$", s) or re.search(r"20\d{2}$", s):
            if not re.fullmatch(r"[A-Z]{6}", s):  # 6-letter FX pairs stay spot
                return MARKET_FUTURES
    if any(tok in s for tok in ("FUT", "FUTURE", "_F", "-F", ".F")):
        return MARKET_FUTURES
    if s.endswith("SPOT") or ".S" in s or s.endswith("_S"):
        return MARKET_SPOT
    return MARKET_SPOT


def detect_market_type_from_mt5(mt5, symbol: str) -> str:
    """Classify using live MT5 symbol_info when connected; else name only."""
    info = None
    try:
        if mt5 is not None and symbol:
            info = mt5.symbol_info(symbol)
    except Exception:
        info = None
    return classify_market_type(symbol, info)


def resolve_write_root(
    output_root: Optional[str],
    symbol: str,
    market_type: Optional[str],
    *,
    prefer_legacy_spot: bool = True,
    flat_under_root: bool = False,
    aliases: Tuple[str, ...] = (),
) -> str:
    """
    Folder that should contain <symbol>/<timeframe>/ for this fetch.

    flat_under_root=True (per Live account): spot writes directly under output_root
        data/<account_slug>/<symbol>/…
    and futures (market_type="futures") under data/<account_slug>/futures/<symbol>/…,
    which is where the backtest looks for Market data = Futures.

    Spot + prefer_legacy_spot: if legacy data/<symbol> exists and
    data/spot/<symbol> does not, keep writing into the legacy folder so
    existing client data updates in place. New installs use data/spot/.
    aliases: other names of the same symbol (broker name, e.g. XAUUSD.r).
    """
    names = (symbol,) + tuple(aliases)
    if flat_under_root:
        root = os.path.normpath(_root(output_root))
        # Peel accidental …/spot or …/futures so account roots stay flat
        base = os.path.basename(root).lower()
        if base in MARKET_TYPES:
            root = os.path.dirname(root) or root
        if market_type and normalize_market_type(market_type) == MARKET_FUTURES:
            root = os.path.join(root, MARKET_FUTURES)
        ensure_dir(root)
        return root

    mt = normalize_market_type(market_type)
    preferred = market_data_root(output_root, mt)
    if mt == MARKET_SPOT and prefer_legacy_spot:
        if (data_paths.find_symbol_folder(_root(output_root), names)
                and not data_paths.find_symbol_folder(preferred, names)):
            return _root(output_root)
    ensure_dir(preferred)
    return preferred


def disk_symbol_folder(write_root: str, symbol: str, mt5_symbol: str = "") -> str:
    """
    Symbol folder to write under write_root: the folder already holding this symbol
    (typed name or broker name, any suffix), else the typed name.
    """
    return data_paths.find_symbol_folder(write_root, [symbol, mt5_symbol]) or symbol


def month_folder(symbol: str, timeframe_label: str, year: int,
                 output_root: Optional[str] = None) -> str:
    path = os.path.join(_root(output_root), symbol, timeframe_label, str(year))
    ensure_dir(path)
    return path


def monthly_csv_path(symbol: str, timeframe_label: str, year: int, month: int,
                     output_root: Optional[str] = None) -> str:
    folder = month_folder(symbol, timeframe_label, year, output_root=output_root)
    filename = f"{symbol}_{timeframe_label}_{year:04d}-{month:02d}.csv"
    return os.path.join(folder, filename)


# ============================================================================
# SECTION 3: DATE-RANGE CHUNKING
# ============================================================================

def iter_month_chunks(start: datetime, end: datetime):
    current = datetime(start.year, start.month, 1, tzinfo=timezone.utc)
    while current <= end:
        if current.month == 12:
            next_month = datetime(current.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            next_month = datetime(current.year, current.month + 1, 1, tzinfo=timezone.utc)

        chunk_start = max(current, start)
        chunk_end = min(next_month - timedelta(seconds=1), end)

        yield chunk_start, chunk_end, current.year, current.month
        current = next_month


def iter_year_chunks(start: datetime, end: datetime):
    current = datetime(start.year, 1, 1, tzinfo=timezone.utc)
    while current <= end:
        next_year = datetime(current.year + 1, 1, 1, tzinfo=timezone.utc)
        chunk_start = max(current, start)
        chunk_end = min(next_year - timedelta(seconds=1), end)
        yield chunk_start, chunk_end, current.year
        current = next_year


# ============================================================================
# SECTION 4: DATA SOURCE -- REAL MT5 FETCH
# ============================================================================
#
# IMPORTANT: connect_to_mt5() is called ONCE at the start of the whole run
# (see run_fetcher), and disconnect_from_mt5() ONCE at the end. Individual
# fetch_from_mt5() calls reuse that single open connection instead of
# re-initializing per month/timeframe -- initializing hundreds of times
# over a full historical pull is slow and can make the terminal unstable.

def connect_to_mt5(
    terminal_path: str = "",
    login: int = 0,
    password: str = "",
    server: str = "",
    log=None,
):
    """
    Initializes ONE connection to the local MT5 terminal for this process.

    MetaTrader5's Python API is process-global: a second initialize() can
    switch terminals, and shutdown() kills every user of that connection
    (including Live). Prefer reusing an already-open Live broker module
    via run_fetch_job(mt5_module=..., own_connection=False).

    If terminal_path is set, initialize that terminal; otherwise attach
    to the nearest already-running MT5 instance. Optional login/password/
    server match Live Settings so Fetch and Live hit the same account.
    """
    _log = log or (lambda msg: print(msg))
    try:
        import MetaTrader5 as mt5
    except ImportError:
        raise RuntimeError(
            "MetaTrader5 package not found. Install it with:\n"
            "    pip install MetaTrader5\n"
            "and make sure you're running this on Windows with the MT5 "
            "terminal installed and logged in."
        )

    path = (terminal_path or "").strip()
    ok = mt5.initialize(path=path) if path else mt5.initialize()
    if not ok:
        raise RuntimeError(
            f"MT5 initialize() failed, error code: {mt5.last_error()}. "
            f"Make sure the MT5 terminal is open and logged into an account."
        )

    if login:
        authorized = mt5.login(
            login=int(login),
            password=password or "",
            server=(server or "").strip() or None,
        )
        if not authorized:
            err = mt5.last_error()
            try:
                mt5.shutdown()
            except Exception:
                pass
            raise RuntimeError(f"MT5 login failed: {err}")

    account_info = mt5.account_info()
    term = None
    try:
        term = mt5.terminal_info()
    except Exception:
        term = None
    if account_info is not None:
        path_note = ""
        if term is not None and getattr(term, "path", None):
            path_note = f" | Terminal: {term.path}"
        _log(
            f"[OK] Connected to MT5 -- Account: {account_info.login} | "
            f"Server: {account_info.server}{path_note}"
        )
    else:
        _log("[OK] Connected to MT5 (no account info available).")

    return mt5


def disconnect_from_mt5(mt5, *, owned: bool = True, log=None):
    """
    Shut down the MT5 connection only if this caller owns it.

    owned=False: shared with Live (or another owner) — do not shutdown.
    """
    _log = log or (lambda msg: print(msg))
    if not owned:
        _log("[OK] Leaving shared MT5 connection open (Live/other owner).")
        return
    if mt5 is None:
        return
    try:
        mt5.shutdown()
    except Exception:
        pass
    _log("[OK] MT5 connection closed.")


def _safe_print(msg: str) -> None:
    """print() can abort a windowed frozen exe when stdout is None/closed."""
    try:
        out = getattr(sys, "stdout", None)
        if out is None:
            return
        print(msg)
    except OSError:
        pass


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mt5_timestamp(dt: datetime) -> int:
    """Unix seconds for MT5 API (reliable on Windows vs naive/aware datetime)."""
    return int(_as_utc(dt).timestamp())


def _rates_to_candles(rates) -> List[dict]:
    """
    Convert MT5 copy_rates_* output to candle dicts without crashing.

    Native numpy records can carry bad timestamps; Windows fromtimestamp()
    on those values raises OSError and has been seen to abort the process
    if left uncaught around the C extension.
    """
    candles: List[dict] = []
    if rates is None:
        return candles
    try:
        n = len(rates)
    except TypeError:
        return candles
    if n == 0:
        return candles
    for r in rates:
        try:
            ts = int(r["time"])
            if ts <= 0 or ts >= 4_102_444_800:  # year 2100
                continue
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
            candles.append({
                "datetime": dt,
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": int(float(r["tick_volume"])),
            })
        except (OSError, OverflowError, ValueError, KeyError, TypeError, IndexError):
            continue
    return candles


def _copy_rates_range_safe(mt5, symbol: str, timeframe_const, start: datetime, end: datetime):
    """copy_rates_range can abort the process on some Windows MT5 builds."""
    start_u = _as_utc(start)
    end_u = _as_utc(end)
    if end_u <= start_u:
        return None
    try:
        rates = mt5.copy_rates_range(symbol, timeframe_const, start_u, end_u)
    except Exception:
        try:
            rates = mt5.copy_rates_range(
                symbol, timeframe_const, int(start_u.timestamp()), int(end_u.timestamp()),
            )
        except Exception:
            return None
    return rates


def iter_fetch_subchunks(chunk_start: datetime, chunk_end: datetime, timeframe_label: str):
    """
    Split a month into week windows for small timeframes.

    Requesting a full month of M1/M3 via one copy_rates_range has crashed
    the MetaTrader5 C module (and the whole Hammer exe) on Windows.
    """
    minutes = TIMEFRAME_MINUTES.get(timeframe_label, 60)
    if minutes > 5:
        yield chunk_start, chunk_end
        return
    cur = chunk_start
    step = timedelta(days=7)
    while cur <= chunk_end:
        piece_end = min(cur + step - timedelta(seconds=1), chunk_end)
        if piece_end < cur:
            break
        yield cur, piece_end
        cur = piece_end + timedelta(seconds=1)


def verify_symbol(mt5, symbol: str, log=None, api_lock=None) -> Tuple[bool, str]:
    """
    Confirm symbol exists, resolve broker aliases (XAUUSD → XAUUSDm), enable
    in Market Watch. Returns (ok, resolved_symbol).
    """
    _log = log or (lambda msg: print(msg))
    with _hold_mt5_lock(api_lock):
        if ensure_mt5_symbol_visible is not None:
            ok, resolved_or_msg = ensure_mt5_symbol_visible(mt5, symbol)
            if not ok:
                _log(f"[FAIL] {resolved_or_msg}")
                return False, symbol
            if resolved_or_msg != symbol:
                _log(f"[INFO] Symbol resolved: {symbol} → {resolved_or_msg}")
            else:
                _log(f"[OK] Symbol ready: {resolved_or_msg}")
            return True, resolved_or_msg

        info = mt5.symbol_info(symbol)
        if info is None:
            _log(
                f"[FAIL] Symbol '{symbol}' not found on this broker. "
                f"Check the exact symbol name in MT5's Market Watch panel "
                f"(some brokers use 'XAUUSD.m', 'GOLD', etc.)."
            )
            return False, symbol

        if not info.visible:
            _log(f"[INFO] Symbol '{symbol}' not visible in Market Watch, enabling it...")
            if not mt5.symbol_select(symbol, True):
                _log(f"[FAIL] Could not enable symbol '{symbol}'.")
                return False, symbol

        return True, symbol


def warmup_mt5_history(mt5, symbol: str, mt5_timeframe_name: str, log=None, api_lock=None) -> None:
    """
    Nudge MT5 to download history for symbol/timeframe before copy_rates_range.
    Empty [] results are common on Windows when the terminal never loaded that chart.
    """
    _log = log or (lambda msg: print(msg))
    try:
        with _hold_mt5_lock(api_lock):
            tf = getattr(mt5, mt5_timeframe_name)
            mt5.symbol_select(symbol, True)
            try:
                seed = mt5.copy_rates_from_pos(symbol, tf, 0, 200)
            except Exception as exc:
                _log(f"[WARN] History warm-up failed for {symbol}: {exc}")
                return
            if seed is not None and len(seed) > 0:
                _log(f"[OK] MT5 history warm-up: {len(seed)} recent bar(s) for {symbol} [{mt5_timeframe_name}]")
            else:
                _log(
                    f"[WARN] MT5 returned no recent bars for {symbol} [{mt5_timeframe_name}]. "
                    "Open that symbol on a chart in MT5, wait for history to load, then retry."
                )
    except Exception as exc:
        _log(f"[WARN] History warm-up failed for {symbol}: {exc}")


def validate_download(candles, start, end, timeframe_label):
    """Reject a bad response before it can replace any stored history."""
    lo, hi = _as_utc(start).replace(tzinfo=None), _as_utc(end).replace(tzinfo=None)
    minutes = TIMEFRAME_MINUTES.get(timeframe_label)
    for c in candles:
        dt = c["datetime"]
        prices = [float(c[k]) for k in ("open", "high", "low", "close")]
        if not lo <= dt <= hi:
            raise ValueError(f"Broker returned {dt} outside requested range {lo} → {hi}")
        if not all(math.isfinite(v) and v > 0 for v in prices):
            raise ValueError(f"Non-finite or non-positive price at {dt}")
        o, h, low, close = prices
        if h < max(o, low, close) or low > min(o, h, close):
            raise ValueError(f"Impossible OHLC at {dt}")
        if minutes and (dt.second or dt.microsecond or (dt.hour*60+dt.minute) % minutes):
            raise ValueError(f"Off-grid {timeframe_label} candle at {dt}")
    return merge_candles([], candles)


def fetch_from_mt5(mt5, symbol: str, mt5_timeframe_name: str, start: datetime, end: datetime,
                 api_lock=None):
    """
    Pulls one chunk of candles using the ALREADY-OPEN mt5 connection
    (passed in, not re-initialized here). Retries on failure instead of
    silently treating a server hiccup as "no data for this period" --
    over a 20-year pull, transient failures WILL happen occasionally.
    """
    try:
        timeframe_const = getattr(mt5, mt5_timeframe_name)
    except AttributeError:
        _safe_print(f"    [FAIL] This MT5 build has no {mt5_timeframe_name}")
        return None

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with _hold_mt5_lock(api_lock):
                rates = _copy_rates_range_safe(mt5, symbol, timeframe_const, start, end)
        except Exception as exc:
            last_error = exc
            rates = None

        if rates is not None:
            if len(rates) == 0 and attempt == 1:
                # Terminal may not have synced history yet — trigger download once
                try:
                    with _hold_mt5_lock(api_lock):
                        mt5.copy_rates_from(symbol, timeframe_const, _as_utc(end), 500)
                        rates = _copy_rates_range_safe(mt5, symbol, timeframe_const, start, end)
                except Exception:
                    pass

            if rates is not None and len(rates) == 0:
                return []  # genuinely no data for this period (e.g. before history starts)

            try:
                candles = _rates_to_candles(rates)
                if rates is None or len(candles) != len(rates):
                    raise ValueError("MT5 response contains unreadable candles")
                label = next((k for k, v in TIMEFRAMES.items() if v == mt5_timeframe_name), "")
                return validate_download(candles, start, end, label)
            except (ValueError, TypeError, KeyError) as exc:
                last_error = exc
                _safe_print(f"    [WARN] Rejected broker response: {exc}")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY_SECONDS)
                continue

        # rates is None -> request failed, retry
        try:
            last_error = mt5.last_error()
        except Exception:
            pass
        _safe_print(
            f"    [WARN] copy_rates_range failed (attempt {attempt}/{MAX_RETRIES}), "
            f"error: {last_error}. Retrying in {RETRY_DELAY_SECONDS}s..."
        )
        time.sleep(RETRY_DELAY_SECONDS)

    _safe_print(
        f"    [FAIL] Giving up on {symbol} {mt5_timeframe_name} "
        f"{start.date()}->{end.date()} after {MAX_RETRIES} attempts. "
        f"Last error: {last_error}"
    )
    return None  # explicit failure, distinct from [] (genuinely empty period)


def forming_bar_open(mt5, symbol: str, mt5_timeframe_name: str, api_lock=None) -> Optional[datetime]:
    """
    Open time of the bar MT5 is still building (position 0), in the same broker-time
    base as copy_rates_range. None when MT5 does not answer.
    """
    try:
        with _hold_mt5_lock(api_lock):
            rates = mt5.copy_rates_from_pos(symbol, getattr(mt5, mt5_timeframe_name), 0, 1)
    except Exception:
        return None
    bars = _rates_to_candles(rates)
    return bars[-1]["datetime"] if bars else None


def drop_forming_bar(candles: List[dict], cutoff: Optional[datetime]) -> List[dict]:
    """
    Keep only closed bars. With no cutoff from MT5 the newest bar is dropped as a
    precaution — the next update re-reads it from the last stored bar anyway.
    """
    if not candles:
        return candles
    if cutoff is None:
        return candles[:-1]
    return [c for c in candles if c["datetime"] < cutoff]


# ============================================================================
# SECTION 5: DATA SOURCE -- MOCK FETCH
# ============================================================================

def fetch_from_mock(symbol: str, timeframe_label: str, start: datetime, end: datetime,
                     seed_price: float = 100.0):
    minutes_per_candle = {
        "1min": 1, "3min": 3, "5min": 5, "10min": 10, "15min": 15, "30min": 30, "1hour": 60,
    }[timeframe_label]

    step = timedelta(minutes=minutes_per_candle)
    candles = []
    t = _as_utc(start).replace(tzinfo=None)
    end = min(_as_utc(end), datetime.now(timezone.utc)).replace(tzinfo=None)
    price = seed_price
    rng = random.Random(f"{symbol}-{timeframe_label}")

    i = 0
    while t <= end:
        i += 1
        if i % 50 == 0:
            rng_range = abs(price) * 0.01 or 1.0
            low = price - rng_range * 0.65
            body_size = rng_range * 0.10
            high = price + body_size + rng_range * 0.25
            if i % 100 == 0:
                open_ = price
                close = price + body_size
            else:
                open_ = price + body_size
                close = price
        else:
            move = rng.uniform(-0.3, 0.3) * (abs(price) * 0.001 or 0.1)
            open_ = price
            close = price + move
            high = max(open_, close) + abs(move) * rng.uniform(0.1, 0.6)
            low = min(open_, close) - abs(move) * rng.uniform(0.1, 0.6)

        candles.append({
            "datetime": t,
            "open": round(open_, 5),
            "high": round(high, 5),
            "low": round(low, 5),
            "close": round(close, 5),
            "volume": rng.randint(50, 500),
        })

        price = close
        t += step

    return candles


# ============================================================================
# SECTION 6: CSV WRITING
# ============================================================================

CSV_COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]


def preserve_csv(filepath):
    """Keep recoverable originals when replacing or repairing stored history."""
    if os.path.isfile(filepath):
        with open(filepath, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()[:16]
        backup = filepath + f".before-fetch-{digest}.bak"
        if not os.path.exists(backup):
            shutil.copy2(filepath, backup)


def write_csv(filepath: str, candles: List[dict]) -> None:
    # Written beside the target and swapped in, so a crash mid-write never leaves half a month.
    tmp = filepath + ".tmp"
    with open(tmp, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for c in candles:
            row = dict(c)
            row["datetime"] = c["datetime"].strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow(row)
    os.replace(tmp, filepath)


def remove_full_copy(symbol: str, timeframe_label: str, output_root: Optional[str] = None) -> Optional[str]:
    """Migrate FULL-only history before removing a verified redundant copy."""
    path = os.path.join(_root(output_root), symbol, timeframe_label, f"{symbol}_{timeframe_label}_FULL.csv")
    if not os.path.isfile(path):
        return None
    rows = read_csv_candles(path)
    with open(path, newline="") as handle:
        raw_count = sum(1 for _ in csv.DictReader(handle))
    if len(rows) != raw_count:
        raise ValueError(f"Cannot safely migrate unreadable FULL history: {path}")
    if not rows:
        return None
    rows = validate_download(rows, min(c["datetime"] for c in rows), max(c["datetime"] for c in rows), timeframe_label)
    by_month = {}
    for c in rows:
        by_month.setdefault((c["datetime"].year, c["datetime"].month), []).append(c)
    for (year, month), old in by_month.items():
        monthly = monthly_csv_path(symbol, timeframe_label, year, month, output_root)
        current = read_csv_candles(monthly)
        # Existing monthly candles have priority over the older FULL copy.
        combined = merge_candles(old, current)
        if combined != current:
            preserve_csv(monthly)
            write_csv(monthly, combined)
        if not {c["datetime"] for c in old}.issubset({c["datetime"] for c in read_csv_candles(monthly)}):
            raise OSError(f"FULL migration verification failed: {monthly}")
    preserve_csv(path)
    os.remove(path)
    return path


def read_csv_candles(filepath: str) -> List[dict]:
    """Load a monthly/FULL CSV into candle dicts (timezone-naive datetimes)."""
    if not os.path.isfile(filepath):
        return []
    out: List[dict] = []
    with open(filepath, "r", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                dt = datetime.strptime(row["datetime"].strip(), "%Y-%m-%d %H:%M:%S")
            except (KeyError, ValueError, AttributeError):
                continue
            try:
                out.append({
                    "datetime": dt,
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": int(float(row.get("volume") or 0)),
                })
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    return out


def merge_candles(existing: List[dict], new: List[dict]) -> List[dict]:
    """Merge by datetime; newer rows overwrite older ones. Sorted ascending."""
    by_dt: Dict[datetime, dict] = {}
    for c in existing:
        by_dt[c["datetime"]] = c
    for c in new:
        by_dt[c["datetime"]] = c
    return [by_dt[k] for k in sorted(by_dt.keys())]


def repair_local_history(symbol_dir: str, timeframe_label: str, *, dry_run: bool = False) -> dict:
    """Repartition/deduplicate existing valid candles without inventing data.

    Refuse conflicting or unreadable candles. Original bytes are backed up before
    replacement/removal, and every target is written before obsolete files go away.
    """
    paths = data_paths.csv_files_for_timeframe(symbol_dir, timeframe_label)
    by_time, raw_rows = {}, 0
    for path in paths:
        rows = read_csv_candles(path)
        with open(path, newline="") as handle:
            count = sum(1 for _ in csv.DictReader(handle))
        if count != len(rows):
            raise ValueError(f"Unreadable rows in {path}; original files left untouched")
        raw_rows += count
        for row in rows:
            validate_download([row], row["datetime"], row["datetime"], timeframe_label)
            previous = by_time.get(row["datetime"])
            if previous is not None and previous != row:
                raise ValueError(f"Conflicting candles at {row['datetime']} in {path}; originals left untouched")
            by_time[row["datetime"]] = row
    groups = {}
    symbol = os.path.basename(os.path.normpath(symbol_dir))
    for dt in sorted(by_time):
        path = os.path.join(symbol_dir, timeframe_label, str(dt.year), f"{symbol}_{timeframe_label}_{dt:%Y-%m}.csv")
        groups.setdefault(path, []).append(by_time[dt])
    changes = [path for path, rows in groups.items() if read_csv_candles(path) != rows]
    obsolete = [path for path in paths if path not in groups]
    digest = hashlib.sha256()
    for dt in sorted(by_time):
        digest.update(json.dumps(by_time[dt], sort_keys=True, default=str).encode("utf-8"))
    result = dict(candles_sha256=digest.hexdigest(), rows_before=raw_rows, candles=len(by_time), duplicates_removed=raw_rows-len(by_time),
                  files_rewritten=len(changes), obsolete_files=len(obsolete), dry_run=dry_run)
    if dry_run:
        return result
    # Back up the whole affected set first. Failures here do not alter originals.
    for path in changes + obsolete:
        preserve_csv(path)
    for path in changes:
        ensure_dir(os.path.dirname(path))
        write_csv(path, groups[path])
        if read_csv_candles(path) != groups[path]:
            raise OSError(f"Repair verification failed: {path}; backups retained")
    for path in obsolete:
        os.remove(path)
    return result


def list_monthly_csv_files(symbol: str, timeframe_label: str,
                           output_root: Optional[str] = None) -> List[str]:
    """All monthly CSVs under data/<symbol>/<tf>/<year>/… (excludes *_FULL.csv)."""
    base = os.path.join(_root(output_root), symbol, timeframe_label)
    if not os.path.isdir(base):
        return []
    files: List[str] = []
    for entry in sorted(os.listdir(base)):
        year_dir = os.path.join(base, entry)
        if not (os.path.isdir(year_dir) and entry.isdigit()):
            continue
        for fname in sorted(os.listdir(year_dir)):
            if fname.endswith(".csv") and "_FULL" not in fname:
                files.append(os.path.join(year_dir, fname))
    return files


def detect_latest_bar(
    symbol: str,
    timeframe_label: str,
    output_root: Optional[str] = None,
) -> Optional[datetime]:
    """
    Latest bar timestamp already on disk for this symbol+timeframe.
    Prefers monthly year folders; falls back to *_FULL.csv.
    """
    latest: Optional[datetime] = None
    for path in list_monthly_csv_files(symbol, timeframe_label, output_root):
        # Fast path: read last non-empty data line instead of whole file when possible
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                if size <= 0:
                    continue
                chunk = min(size, 8192)
                f.seek(-chunk, os.SEEK_END)
                tail = f.read().decode("utf-8", errors="replace")
            lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
            # drop header if it snuck into the tail
            for line in reversed(lines):
                if line.lower().startswith("datetime"):
                    continue
                part = line.split(",", 1)[0].strip()
                try:
                    dt = datetime.strptime(part, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                if latest is None or dt > latest:
                    latest = dt
                break
        except OSError:
            continue

    if latest is not None:
        return latest

    full_path = os.path.join(_root(output_root), symbol, timeframe_label,
                             f"{symbol}_{timeframe_label}_FULL.csv")
    return _last_csv_datetime(full_path)


def _last_csv_datetime(filepath: str) -> Optional[datetime]:
    """Last datetime in a CSV without loading the whole file into RAM."""
    if not os.path.isfile(filepath):
        return None
    try:
        with open(filepath, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return None
            chunk = min(size, 8192)
            f.seek(-chunk, os.SEEK_END)
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed([ln.strip() for ln in tail.splitlines() if ln.strip()]):
            if line.lower().startswith("datetime"):
                continue
            part = line.split(",", 1)[0].strip()
            try:
                return datetime.strptime(part, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
    except OSError:
        return None
    return None


def detect_data_folder_symbols(output_root: Optional[str] = None) -> List[str]:
    """Symbol subfolders under a market root (or legacy flat data root)."""
    root = _root(output_root)
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isdir(path) or name.startswith("."):
            continue
        if name.lower() in MARKET_TYPES:
            continue  # skip spot/futures containers when scanning flat root
        out.append(name)
    return out


def detect_market_inventory(output_root: Optional[str] = None) -> Dict[str, List[str]]:
    """
    Symbols found under spot/, futures/, and legacy flat folders.
    Returns {"spot": [...], "futures": [...], "legacy_spot": [...]}.
    """
    root = _root(output_root)
    inv = {MARKET_SPOT: [], MARKET_FUTURES: [], "legacy_spot": []}
    if not os.path.isdir(root):
        return inv
    for mt in MARKET_TYPES:
        mt_root = market_data_root(root, mt)
        inv[mt] = detect_data_folder_symbols(mt_root)
    # Legacy: symbols directly under data/ (not spot/futures)
    inv["legacy_spot"] = detect_data_folder_symbols(root)
    return inv


def write_or_merge_monthly(
    filepath: str,
    candles: List[dict],
    *,
    merge: bool,
) -> int:
    """Write monthly CSV; if merge and file exists, combine + dedupe. Returns row count written."""
    if merge and os.path.isfile(filepath):
        candles = merge_candles(read_csv_candles(filepath), candles)
    write_csv(filepath, candles)
    return len(candles)


# ============================================================================
# SECTION 6B: DATA QUALITY CHECK
# ============================================================================
#
# Runs basic sanity checks on the candles collected for one symbol+timeframe:
#   - duplicate timestamps
#   - zero/negative prices
#   - high < low (impossible candle)
#   - suspicious time gaps (weekends excluded automatically)
# This matters a lot for a hammer-candle backtest specifically, since a
# silently-missing stretch of candles means "the next candle" your
# strategy enters on isn't actually the next real candle -- it's whatever
# came after the gap, which corrupts entry price, SL, and results.

def check_data_quality(timeframe_label: str, candles: List[dict]) -> dict:
    report = {
        "timeframe": timeframe_label,
        "total_candles": len(candles),
        "duplicate_timestamps": 0,
        "invalid_price_rows": 0,
        "high_low_violations": 0,
        "suspicious_gaps": 0,
    }

    if not candles:
        report["is_clean"] = None  # not "dirty", just nothing to check
        return report

    sorted_candles = sorted(candles, key=lambda c: c["datetime"])

    # duplicate timestamps
    seen = set()
    dup_count = 0
    for c in sorted_candles:
        if c["datetime"] in seen:
            dup_count += 1
        seen.add(c["datetime"])
    report["duplicate_timestamps"] = dup_count

    # invalid (zero/negative) prices + high < low violations
    invalid_price_rows = 0
    hl_violations = 0
    for c in sorted_candles:
        if c["open"] <= 0 or c["high"] <= 0 or c["low"] <= 0 or c["close"] <= 0:
            invalid_price_rows += 1
        if c["high"] < c["low"]:
            hl_violations += 1
    report["invalid_price_rows"] = invalid_price_rows
    report["high_low_violations"] = hl_violations

    # gap detection (weekend closures excluded)
    minutes = TIMEFRAME_MINUTES.get(timeframe_label, 60)
    expected_gap = timedelta(minutes=minutes * EXPECTED_GAP_MULTIPLIER)
    weekend_gap_lower = timedelta(hours=40)
    weekend_gap_upper = timedelta(hours=72)

    suspicious = 0
    for i in range(1, len(sorted_candles)):
        diff = sorted_candles[i]["datetime"] - sorted_candles[i - 1]["datetime"]
        if diff > expected_gap and not (weekend_gap_lower <= diff <= weekend_gap_upper):
            suspicious += 1
    report["suspicious_gaps"] = suspicious

    is_clean = (dup_count == 0 and invalid_price_rows == 0 and hl_violations == 0)
    report["is_clean"] = is_clean

    return report


def print_quality_report(symbol: str, report: dict) -> None:
    if report.get("is_clean") is None:
        status = "NO DATA"
    elif report.get("is_clean"):
        status = "CLEAN"
    else:
        status = "NEEDS REVIEW"
    _safe_print(
        f"  [QUALITY] {symbol} | {report['timeframe']}: "
        f"{report['total_candles']} candles | "
        f"dupes={report['duplicate_timestamps']} | "
        f"bad_prices={report['invalid_price_rows']} | "
        f"high<low={report['high_low_violations']} | "
        f"gaps={report['suspicious_gaps']} | {status}"
    )


# ============================================================================
# SECTION 6C: WHERE THE CANDLES CAME FROM
# ============================================================================
#
# Every symbol folder Fetch writes gets a _source.json naming the MT5 server (the
# broker price feed) and the logins that filled it. A folder only ever takes candles
# from one server: prices and bar times differ between brokers, so a second feed
# mixed into the same files would silently change every backtest on them.

SOURCE_FILE = data_paths.SOURCE_FILE
MOCK_SERVER = "MOCK (test data)"
read_source_stamp = data_paths.read_source_stamp


def connected_source(mt5, *, use_mock: bool, expected_login: int = 0, api_lock=None) -> dict:
    """
    Login / server of the MT5 session Fetch is about to read. Raises when the terminal
    is offline (its history would be stale) or logged into another login than asked.
    """
    if use_mock:
        return {"login": 0, "server": MOCK_SERVER, "company": "", "name": ""}
    with _hold_mt5_lock(api_lock):
        try:
            term = mt5.terminal_info()
        except Exception:
            term = None
        try:
            info = mt5.account_info()
        except Exception:
            info = None
    if term is None or not getattr(term, "connected", False):
        raise RuntimeError(
            "MT5 terminal is open but not connected to the broker server — its history "
            "would be stale. Reconnect MT5 (bottom-right status must show a ping), then Fetch again."
        )
    source = {
        "login": int(getattr(info, "login", 0) or 0),
        "server": str(getattr(info, "server", "") or ""),
        "company": str(getattr(info, "company", "") or ""),
        "name": str(getattr(info, "name", "") or ""),
    }
    if not source["login"] or not source["server"]:
        raise RuntimeError("Cannot verify MT5 account login/server. Nothing was written; reconnect and retry.")
    if expected_login and int(expected_login) != source["login"]:
        raise RuntimeError(
            f"MT5 is logged into {source['login']} @ {source['server'] or '?'}, but this Fetch is "
            f"for login {int(expected_login)}. Nothing was written. Log that terminal into "
            f"{int(expected_login)} (or pick the matching account in Fetch) and try again."
        )
    return source


def _same_server(a: str, b: str) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower()


def check_source_stamp(symbol_dir: str, source: dict) -> None:
    """Refuse to add candles from another server to a folder already stamped with one."""
    stamped = read_source_stamp(symbol_dir).get("server", "")
    if os.path.isfile(os.path.join(symbol_dir, SOURCE_FILE)) and not stamped:
        raise RuntimeError(f"Cannot verify source stamp in {symbol_dir}; original data left untouched.")
    current = source.get("server", "")
    if stamped and current and not _same_server(stamped, current):
        raise RuntimeError(
            f"{symbol_dir} holds candles from server '{stamped}', but this MT5 session is on "
            f"'{current}'. Candles from two feeds must not be mixed, so nothing was written.\n"
            "Give this account its own data folder (Live → account → Data folder name) "
            "or fetch with the account that filled this folder."
        )


def write_source_stamp(symbol_dir: str, source: dict, mt5_symbol: str,
                       timeframes: Dict[str, dict], account_name: str = "") -> dict:
    """Merge this fetch into the folder's _source.json (atomic write). Returns the new stamp."""
    stamp = read_source_stamp(symbol_dir)
    now = datetime.now().isoformat(timespec="seconds")
    stamp.setdefault("first_stamped", now)
    stamp["updated"] = now
    if source.get("server"):
        stamp["server"] = source["server"]
    if source.get("company"):
        stamp["company"] = source["company"]
    logins = [int(x) for x in stamp.get("logins", []) if str(x).isdigit()]
    if source.get("login") and int(source["login"]) not in logins:
        logins.append(int(source["login"]))
    stamp["logins"] = logins
    names = list(stamp.get("account_names", []))
    if account_name and account_name not in names:
        names.append(account_name)
    stamp["account_names"] = names
    stamp["mt5_symbol"] = mt5_symbol or stamp.get("mt5_symbol", "")
    tfs = dict(stamp.get("timeframes", {}))
    tfs.update(timeframes)
    stamp["timeframes"] = tfs
    ensure_dir(symbol_dir)
    path = os.path.join(symbol_dir, SOURCE_FILE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(stamp, f, indent=2, sort_keys=True)
    os.replace(path + ".tmp", path)
    return stamp


# ============================================================================
# SECTION 7: MAIN FETCH PIPELINE
# ============================================================================

def fetch_and_save(mt5, symbol: str, timeframe_label: str, mt5_timeframe_name: str,
                    start: datetime, end: datetime, use_mock: bool,
                    output_root: Optional[str] = None, update_existing: bool = False,
                    log=None, history_warmed: bool = False, api_lock=None,
                    disk_symbol: Optional[str] = None, live_tail: bool = False,
                    should_stop=None, validate_source=None) -> dict:
    """Commit complete, validated months; a failed/cancelled month is never written."""
    _log = log or _safe_print
    stop = should_stop or (lambda: False)
    mt5_symbol, symbol = symbol, disk_symbol or symbol
    start, end = _as_utc(start), _as_utc(end)
    total_saved, failed, unavailable, preserved, sample = 0, [], [], [], []
    cancelled, dropped = False, None
    if stop():
        return dict(total_saved=0, failed_chunks=[], unavailable_chunks=[], preserved_chunks=[],
                    cancelled=True, quality=check_data_quality(timeframe_label, []), dropped_forming_bar=None)
    if validate_source:
        validate_source()
    # Migration precedes any incremental/full rewrite so old years cannot vanish.
    migrated = remove_full_copy(symbol, timeframe_label, output_root)
    if migrated:
        _log(f"Migrated and removed {os.path.basename(migrated)} after verifying all timestamps.")
    if not use_mock and not history_warmed:
        warmup_mt5_history(mt5, mt5_symbol, mt5_timeframe_name, log=_log, api_lock=api_lock)
    chunks = (iter_month_chunks(start, end) if CHUNK_BY == "month" else
              ((a, b, y, None) for a, b, y in iter_year_chunks(start, end)))
    for chunk_start, chunk_end, year, month in chunks:
        if stop():
            cancelled = True
            break
        label = f"{year}-{month:02d}" if month else str(year)
        candles, broken = [], False
        for lo, hi in iter_fetch_subchunks(chunk_start, chunk_end, timeframe_label):
            if stop():
                cancelled = True
                break
            if validate_source:
                validate_source()
            # Snapshot BEFORE copying: rollover after the copy cannot promote an
            # unfinished OHLC snapshot to a closed candle.
            cutoff = None
            tail = live_tail and hi >= end - timedelta(days=2)
            if tail and not use_mock:
                cutoff = forming_bar_open(mt5, mt5_symbol, mt5_timeframe_name, api_lock=api_lock)
                if cutoff is None:
                    broken = True
                    _log(f"[WARN] {label}: cannot establish the last closed candle; preserving existing data.")
                    break
            part = (fetch_from_mock(mt5_symbol, timeframe_label, lo, hi) if use_mock else
                    fetch_from_mt5(mt5, mt5_symbol, mt5_timeframe_name, lo, hi, api_lock=api_lock))
            if part is None:
                broken = True
                break
            try:
                part = validate_download(part, lo, hi, timeframe_label)
            except (ValueError, KeyError, TypeError) as exc:
                _log(f"[WARN] {label}: {exc}")
                broken = True
                break
            if tail:
                if use_mock:
                    now = datetime.now(timezone.utc).replace(tzinfo=None)
                    step = timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe_label, 60))
                    kept = [c for c in part if c["datetime"] + step <= now]
                else:
                    kept = drop_forming_bar(part, cutoff)
                if len(kept) < len(part):
                    dropped = part[-1]["datetime"]
                part = kept
            candles.extend(part)
        if cancelled or stop():
            cancelled = True
            _log(f"[STOP] {label}: unfinished month discarded; existing file preserved.")
            break
        if broken:
            failed.append(label)
            _log(f"[FAIL] {label}: no changes to this month's existing file.")
            continue
        candles = merge_candles([], candles)
        if CHUNK_BY == "month":
            out_path = monthly_csv_path(symbol, timeframe_label, year, month, output_root)
        else:
            out_path = os.path.join(month_folder(symbol, timeframe_label, year, output_root), f"{symbol}_{timeframe_label}_{year}.csv")
        if not candles:
            unavailable.append(label)
            if os.path.isfile(out_path):
                preserved.append(label)
            _log(f"[NO DATA] {label}: broker returned no closed candles; any existing file is preserved, not refreshed.")
            continue
        if validate_source:
            validate_source()
        existing = read_csv_candles(out_path)
        original = list(existing)
        unreadable_existing = False
        if os.path.isfile(out_path):
            with open(out_path, newline="") as handle:
                unreadable_existing = sum(1 for _ in csv.DictReader(handle)) != len(original)
        # Never merge known-invalid rows back into a freshly validated download.
        month_lo = datetime(year, month or 1, 1)
        month_hi = (datetime(year+1, 1, 1) if month is None or month == 12
                    else datetime(year, month+1, 1)) - timedelta(microseconds=1)
        valid_existing = []
        for c in existing:
            try:
                validate_download([c], month_lo, month_hi, timeframe_label)
                valid_existing.append(c)
            except (ValueError, TypeError, KeyError):
                pass
        existing = valid_existing
        if update_existing:
            combined = merge_candles(existing, candles)
        else:
            lo, hi = chunk_start.replace(tzinfo=None), chunk_end.replace(tzinfo=None)
            # Partial date requests must not delete the rest of that month.
            outside = [c for c in existing if not lo <= c["datetime"] <= hi]
            if tail and cutoff is not None:
                outside = [c for c in outside if c["datetime"] < cutoff]
            combined = merge_candles(outside, candles)
        if tail and cutoff is not None:
            combined = [c for c in combined if c["datetime"] < cutoff]
        final_by_time = {c["datetime"]: c for c in combined}
        changes_existing = (len(original) != len({c["datetime"] for c in original}) or
                            any(final_by_time.get(c["datetime"]) != c for c in original))
        if unreadable_existing or (original != combined and (not update_existing or changes_existing)):
            preserve_csv(out_path)
        write_csv(out_path, combined)
        new_rows = len({c["datetime"] for c in candles} - {c["datetime"] for c in existing})
        total_saved += new_rows if update_existing else len(candles)
        sample.extend(candles[:max(0, 8000-len(sample))])
        _log(f"  [{symbol} | {timeframe_label}] {label}: {len(candles)} fetched, +{new_rows} new -> {out_path}")
    if dropped is not None:
        _log(f"Not saved: bar {dropped} was still forming before the download.")
    return dict(total_saved=total_saved, failed_chunks=failed, unavailable_chunks=unavailable,
                preserved_chunks=preserved, cancelled=cancelled,
                quality=check_data_quality(timeframe_label, sample),
                dropped_forming_bar=dropped.strftime("%Y-%m-%d %H:%M:%S") if dropped else None)


def run_fetcher(use_mock: bool) -> None:
    """CLI uses the same checked pipeline as the dashboard."""
    run_fetch_job(output_root=OUTPUT_ROOT, symbols=SYMBOLS, timeframes=list(TIMEFRAMES),
                  start_date=START_DATE, end_date=END_DATE, update_existing=False,
                  use_mock=use_mock)


def run_fetch_job(
    *,
    output_root: str,
    symbols: Optional[List[str]] = None,
    timeframes: Optional[List[str]] = None,
    update_existing: bool = True,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    use_mock: bool = False,
    terminal_path: str = "",
    login: int = 0,
    password: str = "",
    server: str = "",
    market_type: Optional[str] = None,
    auto_detect_market: bool = True,
    flat_under_root: bool = False,
    mt5_module=None,
    own_connection: Optional[bool] = None,
    api_lock=None,
    log=None,
    should_stop=None,
    expected_login: int = 0,
    account_name: str = "",
) -> dict:
    """
    Programmatic fetch used by the dashboard Fetch menu.

    expected_login: abort before writing when the MT5 session is on another login.
    account_name: Live account label recorded in each symbol folder's _source.json.

    Spot and futures are stored separately:
        <output_root>/spot/<symbol>/…
        <output_root>/futures/<symbol>/…
    Legacy <output_root>/<symbol>/… is treated as spot for updates.

    flat_under_root=True (per Live account history):
        <output_root>/<symbol>/<timeframe>/…  e.g. data/ic_markets/XAUUSD/1hour

    market_type: "spot" | "futures" | None (auto from MT5 / name).

    Connection safety (critical):
      - Prefer mt5_module= from Live (own_connection=False + api_lock) so Fetch
        never initialize()/shutdown() a second terminal and never kills Live.
      - When Live runs in an account worker process, the dashboard routes Fetch
        into that worker (same shared MT5) — Live keeps polling while history downloads.
      - Otherwise Fetch opens ONE connection and shuts it down when done (only when
        Live is not using that account).
    """
    _log = log or (lambda msg: print(msg))
    stop = should_stop or (lambda: False)

    root = os.path.abspath(os.path.expanduser(output_root or OUTPUT_ROOT))
    # If caller already pointed at …/spot or …/futures, peel up to parent data root
    if os.path.basename(root).lower() in MARKET_TYPES:
        if market_type is None:
            market_type = os.path.basename(root).lower()
        root = os.path.dirname(root) or root
    ensure_dir(root)

    syms = list(symbols or SYMBOLS)
    tfs = list(timeframes or list(TIMEFRAMES.keys()))
    for tf in tfs:
        if tf not in TIMEFRAMES:
            raise ValueError(f"Unknown timeframe folder label: {tf}")

    # MT5 bar times are broker time (UTC+2/+3), so "now" in UTC would cut the newest
    # hours off; ask a day ahead and drop the bar that is still forming instead.
    live_tail = end_date is None
    end = end_date or (datetime.now(timezone.utc) + timedelta(days=1))
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    default_start = start_date or START_DATE
    if default_start.tzinfo is None:
        default_start = default_start.replace(tzinfo=timezone.utc)

    default_start, end = _as_utc(default_start), _as_utc(end)
    if default_start >= end:
        raise ValueError("Fetch start must be earlier than end")
    forced_market = normalize_market_type(market_type) if market_type else None
    mode = "UPDATE existing" if update_existing else "FULL refresh"
    _log(f"Data folder: {root}")
    inv = detect_market_inventory(root)
    _log(
        f"On disk — spot: {', '.join(inv[MARKET_SPOT]) or '(none)'} | "
        f"futures: {', '.join(inv[MARKET_FUTURES]) or '(none)'} | "
        f"legacy: {', '.join(inv['legacy_spot']) or '(none)'}"
    )
    _log(
        f"Mode: {mode} | Market: {forced_market or 'auto-detect'} | "
        f"Symbols: {syms} | Timeframes: {tfs}"
    )
    _log("-" * 60)

    mt5 = None
    owns_mt5 = False
    if not use_mock:
        if mt5_module is not None:
            mt5 = mt5_module
            owns_mt5 = False if own_connection is None else bool(own_connection)
            try:
                info = mt5.account_info()
                if info is not None:
                    _log(
                        f"[OK] Reusing open MT5 connection — Account: {info.login} | "
                        f"Server: {info.server} (shared, will not shut down)"
                    )
                else:
                    _log("[OK] Reusing open MT5 connection (shared, will not shut down)")
            except Exception:
                _log("[OK] Reusing open MT5 connection (shared, will not shut down)")
        else:
            mt5 = connect_to_mt5(
                terminal_path=terminal_path,
                login=int(login or 0),
                password=password or "",
                server=server or "",
                log=_log,
            )
            owns_mt5 = True if own_connection is None else bool(own_connection)

    all_results = []
    write_roots_used = set()
    up_to_date_count = 0
    verify_problems = 0
    try:
        source = connected_source(
            mt5, use_mock=use_mock, expected_login=int(expected_login or login or 0), api_lock=api_lock,
        )
        _log(
            f"Candles come from: server {source['server'] or '?'} | login {source['login'] or '?'}"
            + (f" | {source['company']}" if source.get("company") else "")
            + (f" | Live account '{account_name}'" if account_name else "")
        )
        def validate_source():
            current = connected_source(mt5, use_mock=use_mock, expected_login=int(expected_login or login or 0), api_lock=api_lock)
            if current["login"] != source["login"] or not _same_server(current["server"], source["server"]):
                raise RuntimeError("MT5 account/server changed during Fetch. Remaining writes stopped.")

        for symbol in syms:
            if stop():
                _log("[STOP] Fetch cancelled.")
                break
            mt5_symbol = symbol
            if not use_mock:
                ok, mt5_symbol = verify_symbol(mt5, symbol, log=_log, api_lock=api_lock)
                if not ok:
                    _log(f"[SKIP] Symbol '{symbol}' not found on this broker.")
                    continue

            if forced_market:
                sym_market = forced_market
                detected = (
                    detect_market_type_from_mt5(mt5, mt5_symbol)
                    if (auto_detect_market and mt5) else classify_market_type(symbol)
                )
                if detected != sym_market:
                    _log(
                        f"[INFO] '{symbol}' looks like {detected} from "
                        f"{'MT5' if mt5 else 'name'}, but saving under {sym_market} as selected."
                    )
            else:
                sym_market = (
                    detect_market_type_from_mt5(mt5, mt5_symbol)
                    if mt5 else classify_market_type(symbol)
                )

            # Account folders: only an explicit Futures choice goes to <account>/futures/
            # (Market data = Futures in the backtest); auto-detect keeps the flat folder.
            write_root = resolve_write_root(
                root, symbol, forced_market if flat_under_root else sym_market,
                flat_under_root=flat_under_root, aliases=(mt5_symbol,),
            )
            disk_symbol = disk_symbol_folder(write_root, symbol, mt5_symbol)
            write_roots_used.add(write_root)
            if flat_under_root:
                _log(f"\n=== {symbol} → account folder @ {os.path.join(write_root, disk_symbol)} ===")
            else:
                _log(f"\n=== {symbol} → {sym_market.upper()} @ {os.path.join(write_root, disk_symbol)} ===")
            if mt5_symbol != symbol:
                _log(f"MT5 symbol: {mt5_symbol}")
            symbol_dir = os.path.join(write_root, disk_symbol)
            check_source_stamp(symbol_dir, source)
            stamp_tfs: Dict[str, dict] = {}

            for timeframe_label in tfs:
                if stop():
                    _log("[STOP] Fetch cancelled.")
                    break
                mt5_tf = TIMEFRAMES[timeframe_label]
                tf_start = default_start
                updating = False
                migrated = remove_full_copy(disk_symbol, timeframe_label, output_root=write_root)
                if migrated:
                    _log(f"Migrated and removed {os.path.basename(migrated)} safely.")
                before_verify = data_quality.verify_timeframe(symbol_dir, timeframe_label)
                if (not before_verify["ok"] and not any(before_verify[k] for k in
                        ("unreadable_files", "unreadable_rows", "bad_ohlc", "off_grid"))):
                    repaired = repair_local_history(symbol_dir, timeframe_label)
                    _log(f"[REPAIR] Local monthly layout repaired with backups: {repaired}")
                    before_verify = data_quality.verify_timeframe(symbol_dir, timeframe_label)
                if update_existing:
                    latest = detect_latest_bar(disk_symbol, timeframe_label, output_root=write_root)
                    if latest is not None:
                        # Re-read the last stored bar too: an older Fetch may have saved it
                        # before it closed; the merge replaces it with the final candle.
                        tf_start = latest.replace(tzinfo=timezone.utc)
                        updating = True
                        repair_starts = []
                        requested = default_start.replace(tzinfo=None)
                        for a, b, _reason in before_verify.get("unexpected_gaps", []):
                            if b >= requested and a < end.replace(tzinfo=None):
                                repair_starts.append(max(requested, a))
                        if not before_verify["ok"]:
                            repair_starts.append(requested)
                        first = before_verify.get("first")
                        previous = read_source_stamp(symbol_dir).get("timeframes", {}).get(timeframe_label, {})
                        # An earlier requested month must be attempted once; remember
                        # attempted bounds so unavailable broker history isn't redownloaded every update.
                        attempted = previous.get("requested_start")
                        if previous.get("cancelled"):
                            repair_starts.append(requested)
                        if first and (requested.year, requested.month) < (first.year, first.month) and (not attempted or default_start.isoformat() < attempted):
                            repair_starts.append(requested)
                        for period in previous.get("failed_chunks", []):
                            try:
                                repair_starts.append(max(requested, datetime.strptime(period, "%Y-%m" if "-" in period else "%Y")))
                            except ValueError:
                                pass
                        if repair_starts:
                            tf_start = min(repair_starts + [latest]).replace(tzinfo=timezone.utc)
                            _log(f"[REPAIR] Rechecking earlier history from {tf_start} for gaps / invalid files / requested coverage.")
                        _log(
                            f"\n{symbol} [{timeframe_label}]: existing {sym_market} data through "
                            f"{latest} — updating from {latest} (re-checking that bar) …"
                        )
                    else:
                        _log(
                            f"\n{symbol} [{timeframe_label}]: no local {sym_market} data — "
                            f"full pull from {tf_start.date()} …"
                        )
                else:
                    _log(
                        f"\n{symbol} [{timeframe_label}]: full {sym_market} refresh "
                        f"from {tf_start.date()} …"
                    )

                if tf_start >= end:
                    _log(f"  Already up to date (latest on disk: {latest if updating else 'n/a'}).")
                    if before_verify.get("complete"):
                        up_to_date_count += 1
                    all_results.append((symbol, timeframe_label, {
                        "total_saved": 0,
                        "failed_chunks": [],
                        "market_type": sym_market,
                        "write_root": write_root,
                        "verify": data_quality.to_json(before_verify),
                        "quality": {
                            "timeframe": timeframe_label,
                            "total_candles": 0,
                            "duplicate_timestamps": 0,
                            "invalid_price_rows": 0,
                            "high_low_violations": 0,
                            "suspicious_gaps": 0,
                            "is_clean": None,
                        },
                    }))
                    continue

                result = fetch_and_save(
                    mt5=mt5,
                    symbol=mt5_symbol,
                    timeframe_label=timeframe_label,
                    mt5_timeframe_name=mt5_tf,
                    start=tf_start,
                    end=end,
                    use_mock=use_mock,
                    output_root=write_root,
                    update_existing=updating or update_existing,
                    log=_log,
                    history_warmed=False,
                    api_lock=api_lock,
                    disk_symbol=disk_symbol,
                    live_tail=live_tail,
                    should_stop=stop,
                    validate_source=validate_source,
                )
                result["market_type"] = sym_market
                result["write_root"] = write_root
                all_results.append((symbol, timeframe_label, result))
                _log(
                    f"  -> {symbol} [{timeframe_label}] ({sym_market}): "
                    f"{result['total_saved']} candle(s) written"
                )
                if (updating and result["total_saved"] == 0 and not result["failed_chunks"]
                        and not result.get("unavailable_chunks") and not result.get("cancelled")
                        and before_verify.get("complete")):
                    up_to_date_count += 1

                # Check the files as the backtest will read them, not just what came down.
                verify = data_quality.verify_timeframe(symbol_dir, timeframe_label)
                result["verify"] = data_quality.to_json(verify)
                _log(f"  [VERIFY] {disk_symbol} " + data_quality.summary_line(verify))
                if not verify["ok"]:
                    verify_problems += 1
                stamp_tfs[timeframe_label] = {
                    "last_fetch": datetime.now().isoformat(timespec="seconds"),
                    "login": source.get("login", 0),
                    "candles": verify["candles"],
                    "files": verify["files"],
                    "first_bar": result["verify"]["first"],
                    "last_bar": result["verify"]["last"],
                    "ok": verify["ok"],
                    "unexpected_gaps": verify["gaps_unexpected"],
                    "complete": verify.get("complete", False),
                    "requested_start": default_start.isoformat(),
                    "requested_end": end.isoformat(),
                    "failed_chunks": result.get("failed_chunks", []),
                    "unavailable_chunks": result.get("unavailable_chunks", []),
                    "preserved_chunks": result.get("preserved_chunks", []),
                    "cancelled": result.get("cancelled", False),
                }
            if stamp_tfs:
                write_source_stamp(symbol_dir, source, mt5_symbol, stamp_tfs, account_name=account_name)
    finally:
        if mt5 is not None:
            disconnect_from_mt5(mt5, owned=owns_mt5, log=_log)

    grand = sum(r["total_saved"] for _, _, r in all_results)
    _log("-" * 60)
    _log(f"DONE. Candles written this run: {grand}")
    if verify_problems:
        _log(
            f"File check: {verify_problems} timeframe(s) above have duplicates / bad rows / wrong month / "
            "impossible OHLC — 'Full re-fetch' rewrites them."
        )
    if grand == 0 and up_to_date_count > 0:
        _log(
            f"[INFO] {up_to_date_count} timeframe(s) already up to date — "
            "0 new bars is normal. Try 'Full re-fetch from start year' for a fresh pull."
        )
    elif grand == 0 and all_results:
        _log(
            "[WARN] 0 candles written. Check: (1) exact symbol in MT5 Market Watch, "
            "(2) open a chart for that symbol and wait for history, "
            "(3) try Full re-fetch mode, (4) some brokers do not offer 3min/10min bars."
        )
    _log(f"Data folder: {root}")
    for wr in sorted(write_roots_used):
        _log(f"  Wrote under: {wr}")
    primary_write = (
        sorted(write_roots_used)[0]
        if write_roots_used
        else market_data_root(root, forced_market or MARKET_SPOT)
    )
    return {
        "output_root": root,
        "write_root": primary_write,
        "market_type": forced_market or (
            all_results[0][2].get("market_type") if all_results else MARKET_SPOT
        ),
        "total_saved": grand,
        "up_to_date_count": up_to_date_count,
        "verify_problems": verify_problems,
        "source": source,
        "results": all_results,
        "cancelled": bool(stop()) or any(r.get("cancelled") for _, _, r in all_results),
        "failed_chunks": sum(len(r.get("failed_chunks", [])) for _, _, r in all_results),
        "unavailable_chunks": sum(len(r.get("unavailable_chunks", [])) for _, _, r in all_results),
        "preserved_chunks": sum(len(r.get("preserved_chunks", [])) for _, _, r in all_results),
    }


# Saved desktop schedules contain settings and status only, never credentials.
@dataclass
class AutoFetchSchedule:
    account_id: str
    symbols: List[str]
    timeframes: List[str]
    frequency: str = "Daily"
    at_time: str = "18:00"
    weekday: int = 0  # Monday=0
    start_year: int = 2020
    market_type: str = "auto"
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    next_run: str = ""  # computer-local wall clock; follows local DST/clock changes
    last_started: str = ""
    last_finished: str = ""
    state: str = "idle"
    last_result: str = "Not run yet"

    def validate(self):
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ValueError("Choose a Live account.")
        if not isinstance(self.id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.id):
            raise ValueError("Invalid schedule ID.")
        if self.frequency not in ("Daily", "Weekly"):
            raise ValueError("Choose Daily or Weekly.")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(self.at_time)):
            raise ValueError("Choose a time between 00:00 and 23:59.")
        if isinstance(self.weekday, bool) or not isinstance(self.weekday, int) or not 0 <= self.weekday <= 6:
            raise ValueError("Choose a weekday.")
        if not isinstance(self.enabled, bool):
            raise ValueError("Enabled must be true or false.")
        if isinstance(self.start_year, bool) or not isinstance(self.start_year, int) or not 1990 <= self.start_year <= datetime.now().year:
            raise ValueError("Start year must be between 1990 and the current year.")
        if not isinstance(self.symbols, list) or not self.symbols or any(
                not isinstance(s, str) or not s.strip() or s != s.strip() or s in (".", "..")
                or any(c in s for c in ("/", "\\", "\n", "\r", "\x00")) for s in self.symbols):
            raise ValueError("Enter broker symbols separated by commas; folder paths are not symbols.")
        if not isinstance(self.timeframes, list) or not self.timeframes or any(t not in TIMEFRAMES for t in self.timeframes):
            raise ValueError("Select at least one supported MT5 timeframe.")
        if self.market_type not in ("auto", "spot", "futures"):
            raise ValueError("Choose Auto, Spot or Futures.")
        for key in ("next_run", "last_started", "last_finished"):
            value = getattr(self, key)
            if value:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is not None:
                    raise ValueError("Schedule timestamps must use the computer's local wall clock.")
        return self

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError("Invalid saved schedule.")
        # Reject accidental credential persistence; whitelist declared fields.
        allowed = cls.__dataclass_fields__
        row = cls(**{k: v for k, v in raw.items() if k in allowed})
        row.validate()
        row.symbols = list(dict.fromkeys(row.symbols))
        row.timeframes = list(dict.fromkeys(row.timeframes))
        row.last_result = str(row.last_result)[:2000]
        return row

    def to_dict(self):
        self.validate()
        return asdict(self)

    def next_after(self, now: datetime) -> datetime:
        """Next strictly future local occurrence, with no backlog replay."""
        self.validate()
        if now.tzinfo is not None:
            raise ValueError("Use local naive time when scheduling.")
        hh, mm = map(int, self.at_time.split(":"))
        candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if self.frequency == "Weekly":
            candidate += timedelta(days=(self.weekday - now.weekday()) % 7)
        if candidate <= now:
            candidate += timedelta(days=7 if self.frequency == "Weekly" else 1)
        return candidate

    def due(self, now: datetime) -> bool:
        return bool(self.enabled and self.next_run and datetime.fromisoformat(self.next_run) <= now)


def auto_fetch_result_status(result: dict):
    """An incomplete/failed fetch must never be recorded as a successful update."""
    if not isinstance(result, dict) or result.get("cancelled"):
        return False, "Cancelled; incomplete months were not committed."
    entries = result.get("results") or []
    bad = any(result.get(k) for k in ("verify_problems", "failed_chunks", "unavailable_chunks", "preserved_chunks"))
    for entry in entries:
        if not isinstance(entry, (tuple, list)) or len(entry) != 3 or not isinstance(entry[2], dict):
            return False, "Unexpected fetch response; inspect the Fetch log."
        row = entry[2]
        ver = row.get("verify") or {}
        bad = bad or any(row.get(k) for k in ("failed_chunks", "unavailable_chunks", "preserved_chunks", "cancelled"))
        bad = bad or bool(ver and (not ver.get("ok") or not ver.get("candles") or ver.get("gaps_unexpected")))
    if bad:
        return False, "Needs review: download or history-integrity problems; see the Fetch log."
    if not entries or not (result.get("total_saved") or result.get("up_to_date_count")):
        return False, "No confirmed data update; check the account and available history."
    return True, f"Complete — {int(result.get('total_saved') or 0):,} candles written; {int(result.get('up_to_date_count') or 0)} timeframe(s) already current."


# ============================================================================
# SECTION 8: COMMAND-LINE ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Fetch MT5 historical candle data, sorted by timeframe/year/month."
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use fake test data instead of connecting to real MT5.",
    )
    args = parser.parse_args()

    run_fetcher(use_mock=args.mock)