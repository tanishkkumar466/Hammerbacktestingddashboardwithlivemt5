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
    # Strip dot/hash broker suffixes before checking expiry identifiers.
    stem = re.split(r"[.#]", s, maxsplit=1)[0]
    # Expiry/contract identifiers are part of an instrument, not broker suffixes.
    if re.search(r"(?:[_-](?:[A-Z]{3}\d{1,4}|\d{2,8})|[FGHJKMNQUVXZ]\d{1,4})$", stem.upper()):
        return stem.upper()
    # Only known broker suffixes are aliases. Descriptive instrument names
    # such as WTI_CASH and WTI_SPOT must remain distinct too.
    s = re.sub(r"[_-](?:r|m|s)$", "", stem, flags=re.IGNORECASE).rstrip("_-")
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


def symbols_with_data(root: str) -> List[dict]:
    """
    Symbols that hold CSVs in one account folder (or legacy data/), in the order the
    backtest looks them up: spot/<SYM>, <SYM>, futures/<SYM>. One entry per symbol and
    market: {"symbol", "market", "symbol_dir", "timeframes", "updated", "server", "also_in"}.
    also_in lists other folders holding the same symbol and market (a copy the backtest
    does not read while symbol_dir has that timeframe).
    """
    out: List[dict] = []
    by_key: dict = {}
    places = (("spot", os.path.join(root, "spot")), ("spot", root), ("futures", os.path.join(root, "futures")))
    for market, parent in places:
        for name in _subdirs(parent):
            if parent == root and name.lower() in MARKET_DIRS:
                continue
            symbol_dir = os.path.join(parent, name)
            tfs = timeframes_with_data(symbol_dir)
            if not tfs:
                continue
            key = (market, symbol_key(name))
            if key in by_key:
                by_key[key]["also_in"].append(symbol_dir)
                continue
            stamp = read_source_stamp(symbol_dir)
            entry = {
                "symbol": name, "market": market, "symbol_dir": symbol_dir, "timeframes": tfs,
                "updated": str(stamp.get("updated") or ""), "server": str(stamp.get("server") or ""),
                "also_in": [],
            }
            by_key[key] = entry
            out.append(entry)
    return out


def missing_for_slots(inventory: List[dict], wanted: Iterable[tuple]) -> List[dict]:
    """
    wanted: (slot_name, symbol, timeframe_folder) for each Live slot of the account.
    Returns the ones with no CSVs on disk: {"slot", "symbol", "timeframe", "reason"}
    where reason is "symbol not fetched" or "timeframe not fetched".
    """
    missing = []
    for slot_name, symbol, tf in wanted:
        hits = [e for e in inventory if symbol_key(e["symbol"]) == symbol_key(symbol)]
        if not hits:
            reason = "symbol not fetched"
        elif not any(tf in e["timeframes"] for e in hits):
            reason = "timeframe not fetched"
        else:
            continue
        missing.append({"slot": slot_name, "symbol": symbol, "timeframe": tf, "reason": reason})
    return missing
