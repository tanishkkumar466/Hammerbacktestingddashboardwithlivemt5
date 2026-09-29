"""
Where price history lives on disk — shared by Fetch (writer) and the backtest (reader).

  <root>/<SYMBOL>/<tf>/<YYYY>/<SYMBOL>_<tf>_<YYYY-MM>.csv   legacy data/ or a Live account folder (spot)
  <root>/spot/<SYMBOL>/…                                     spot
  <root>/futures/<SYMBOL>/…                                  futures (also inside an account folder)

The symbol folder may carry the broker's suffix (XAUUSD.r, XAUUSDm, XAUUSD#): a backtest for
XAUUSD finds XAUUSD.r and the other way round, and Fetch keeps writing into the folder that
already holds the symbol instead of starting a second one.
"""
from __future__ import annotations

import json
import os
import re
from typing import Iterable, List, Optional

MARKET_DIRS = ("spot", "futures")
# Written by Fetch in each symbol folder: MT5 server, logins, per-timeframe last fetch
SOURCE_FILE = "_source.json"


def read_source_stamp(symbol_dir: str) -> dict:
    try:
        with open(os.path.join(symbol_dir, SOURCE_FILE), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def symbol_key(name: str) -> str:
    """XAUUSD.r / XAUUSDm / xauusd# / XAU/USD → XAUUSD."""
    s = (name or "").strip().replace("/", "").replace(" ", "")
    s = re.split(r"[.#_\-]", s, maxsplit=1)[0]
    if len(s) > 6 and s.endswith("m"):
        s = s[:-1]
    return s.upper()


def _subdirs(parent: str) -> List[str]:
    try:
        return sorted(e for e in os.listdir(parent)
                      if not e.startswith(".") and os.path.isdir(os.path.join(parent, e)))
    except OSError:
        return []


def find_symbol_folder(parent: str, names: Iterable[str]) -> Optional[str]:
    """
    Existing folder under parent for any of names: exact name (any case) first,
    then the same symbol with a different broker suffix. A matching folder that
    holds CSVs wins over an empty one (e.g. empty XAUUSD next to XAUUSD.r with data).
    None when nothing matches.
    """
    wanted = [n.strip() for n in names if n and n.strip()]
    if not wanted:
        return None
    entries = [e for e in _subdirs(parent) if e.lower() not in MARKET_DIRS]
    matches = [e for n in wanted for e in entries if e.lower() == n.lower()]
    keys = {symbol_key(n) for n in wanted}
    matches += [e for e in entries if symbol_key(e) in keys]
    matches = list(dict.fromkeys(matches))
    for e in matches:
        if has_csv(os.path.join(parent, e)):
            return e
    return matches[0] if matches else None


def has_csv(symbol_dir: str) -> bool:
    """True when any <tf>/ or <tf>/<YYYY>/ under the symbol folder holds a CSV."""
    for tf in _subdirs(symbol_dir):
        base = os.path.join(symbol_dir, tf)
        try:
            names = os.listdir(base)
        except OSError:
            continue
        if any(n.endswith(".csv") for n in names):
            return True
        for year in names:
            if year.isdigit():
                try:
                    if any(n.endswith(".csv") for n in os.listdir(os.path.join(base, year))):
                        return True
                except OSError:
                    continue
    return False


def csv_files_for_timeframe(symbol_dir: str, timeframe_folder: str) -> List[str]:
    """Monthly CSVs under <symbol_dir>/<tf>/<YYYY>/, else loose CSVs in <symbol_dir>/<tf>/."""
    base = os.path.join(symbol_dir, timeframe_folder)
    if not os.path.isdir(base):
        return []
    monthly = []
    for year in _subdirs(base):
        if not year.isdigit():
            continue
        try:
            names = sorted(os.listdir(os.path.join(base, year)))
        except OSError:
            continue
        monthly += [os.path.join(base, year, f) for f in names if f.endswith(".csv")]
    if monthly:
        return sorted(monthly)
    try:
        loose = sorted(os.listdir(base))
    except OSError:
        return []
    return [os.path.join(base, f) for f in loose
            if f.endswith(".csv") and os.path.isfile(os.path.join(base, f))]


def timeframes_with_data(symbol_dir: str) -> List[str]:
    """Timeframe folders under a symbol folder that contain at least one CSV."""
    return [tf for tf in _subdirs(symbol_dir) if csv_files_for_timeframe(symbol_dir, tf)]
