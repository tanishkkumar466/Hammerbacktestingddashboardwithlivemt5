"""
What a backtest ran on — written as data_manifest.json + data_manifest.txt into every
run's output folder and shown on the Results screen, so a results screenshot names its
own input: the data files (SHA-256, rows, first/last bar), the candles actually used
(count, range, hash), the account/server that fetched them, preset state, app version
and git commit.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

import data_paths
import data_quality
import version
from strategy import hammer_context_custom

MANIFEST_JSON = "data_manifest.json"
MANIFEST_TXT = "data_manifest.txt"
MANIFEST_VERSION = 1


def _fmt(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime) else None


def _line_time(line: bytes) -> Optional[datetime]:
    try:
        value = line.split(b",", 1)[0].decode("utf-8-sig").strip().strip('"')
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, UnicodeDecodeError):
        return None


def file_facts(path: str) -> Dict[str, Any]:
    """SHA-256, size, data rows and first/last timestamp of one CSV (one read)."""
    with open(path, "rb") as f:
        blob = f.read()
    lines = [ln for ln in blob.splitlines() if ln.strip()]
    data = lines[1:] if lines and _line_time(lines[0]) is None else lines
    first = next((t for t in (_line_time(ln) for ln in data) if t), None)
    last = next((t for t in (_line_time(ln) for ln in reversed(data)) if t), None)
    return {
        "path": os.path.abspath(path),
        "name": os.path.basename(path),
        "sha256": hashlib.sha256(blob).hexdigest(),
        "bytes": len(blob),
        "rows": len(data),
        "first": _fmt(first),
        "last": _fmt(last),
        "_first": first,
        "_last": last,
    }


def symbol_dir_of(csv_path: str) -> str:
    """<symbol>/<tf>/<YYYY>/file.csv or <symbol>/<tf>/file.csv → <symbol> folder."""
    d = os.path.dirname(os.path.abspath(csv_path))
    if data_paths.tradingview_timeframe(os.path.basename(csv_path)) and not (
            os.path.basename(d).isdigit() or data_quality.timeframe_minutes(os.path.basename(d))):
        return d
    if os.path.basename(d).isdigit():
        d = os.path.dirname(d)
    return os.path.dirname(d)


def account_facts(symbol_dir: str) -> Dict[str, Any]:
    """Data folder name (account folder or legacy root) plus Fetch's _source.json stamp."""
    parent = os.path.dirname(symbol_dir)
    if os.path.basename(parent).lower() in data_paths.MARKET_DIRS:
        parent = os.path.dirname(parent)
    stamp = data_paths.read_source_stamp(symbol_dir)
    return {
        "data_folder": os.path.basename(parent),
        "data_folder_path": parent,
        "server": stamp.get("server", ""),
        "company": stamp.get("company", ""),
        "logins": stamp.get("logins", []),
        "account_names": stamp.get("account_names", []),
        "mt5_symbol": stamp.get("mt5_symbol", ""),
        "stamped": bool(stamp),
        "stamp_updated": stamp.get("updated", ""),
    }


def _input_entry(rec: dict) -> Dict[str, Any]:
    facts = [file_facts(p) for p in rec["files"]]
    lo, hi = rec.get("first_loaded"), rec.get("last")
    for f in facts:
        f["used"] = bool(lo and hi and f["_first"] and f["_last"] and f["_first"] <= hi and f["_last"] >= lo)
    check = data_quality.verify_files(rec["files"], rec["timeframe"])
    symbol_dir = symbol_dir_of(rec["files"][0]) if rec["files"] else ""
    account = account_facts(symbol_dir) if symbol_dir else {}
    if rec["files"] and all(data_paths.csv_source_info(path)["tradingview"] for path in rec["files"]):
        account["source"] = "TradingView CSV"
    return {
        "market": rec["market"],
        "timeframe": rec["timeframe"],
        "symbol_dir": symbol_dir,
        "account": account,
        "source_utc_offset_hours": rec.get("source_utc_offset_hours"),
        "candles_loaded": rec["candles_loaded"],
        "warmup_candles": rec["warmup_candles"],
        "candles_in_range": rec["candles_loaded"] - rec["warmup_candles"],
        "first_loaded": _fmt(rec.get("first_loaded")),
        "first_in_range": _fmt(rec.get("first_in_range")),
        "last": _fmt(rec.get("last")),
        "candles_sha256": rec["candles_sha256"],
        "files_read": len(facts),
        "files_used": sum(1 for f in facts if f["used"]),
        "files": [{k: v for k, v in f.items() if not k.startswith("_")} for f in facts],
        "check": data_quality.to_json(check),
    }


def build(out_dir: str, config: Any, load_log: List[dict], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    market = getattr(config, "market_data", "spot")
    inputs = [_input_entry(rec) for rec in load_log]
    fingerprint = hashlib.sha256(
        "\n".join(f"{i['market']}|{i['timeframe']}|{i['candles_sha256']}" for i in inputs).encode("utf-8")
    ).hexdigest()
    manifest: Dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "created": datetime.now().isoformat(timespec="seconds"),
        "app_version": version.__version__,
        "git_commit": version.build_commit(),
        "run_name": getattr(config, "run_name", ""),
        "output_dir": os.path.abspath(out_dir),
        "symbol": getattr(config, "symbol", ""),
        "pattern": getattr(config, "pattern_type", ""),
        "timeframes": list(getattr(config, "timeframes_to_test", []) or []),
        "market_data": getattr(market, "value", str(market)),
        "requested_start": _fmt(getattr(config, "start_date", None)),
        "requested_end": _fmt(getattr(config, "end_date", None)),
        "data_root_setting": getattr(config, "data_root", ""),
        "data_fingerprint": fingerprint,
        "inputs": inputs,
    }
    strat = getattr(config, "strategy_config", None)
    if strat is not None and hasattr(strat, "context_mode"):
        manifest["context"] = hammer_context_custom.manifest_block(strat)
    if extra:
        manifest.update(extra)
    return manifest


def write(out_dir: str, config: Any, load_log: List[dict], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    manifest = build(out_dir, config, load_log, extra)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, MANIFEST_JSON), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    with open(os.path.join(out_dir, MANIFEST_TXT), "w", encoding="utf-8") as f:
        f.write(to_text(manifest) + "\n")
    return manifest


def load(out_dir: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(out_dir, MANIFEST_JSON), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def short_commit(commit: str) -> str:
    """First 12 hex digits, keeping the '-dirty' mark (uncommitted changes)."""
    text = str(commit or "unknown")
    return text[:12] + ("-dirty" if text.endswith("-dirty") else "")


def account_label(acc: Dict[str, Any]) -> str:
    if not acc:
        return "unknown data folder"
    bits = [f"data folder '{acc.get('data_folder', '?')}'"]
    if acc.get("account_names"):
        bits.append("account " + ", ".join(acc["account_names"]))
    if acc.get("server"):
        logins = ", ".join(str(x) for x in acc.get("logins") or []) or "?"
        bits.append(f"server {acc['server']} (login {logins})")
    elif acc.get("source"):
        bits.append(acc["source"])
    elif not acc.get("stamped"):
        bits.append("no fetch stamp — server unknown")
    return " · ".join(bits)


def preset_label(manifest: Dict[str, Any]) -> str:
    preset = manifest.get("preset") or {}
    if not preset.get("file"):
        return "No preset selected (settings on screen)"
    diffs = preset.get("differences") or []
    state = "screen matches file" if not diffs else f"screen differs from file in {len(diffs)} setting(s)"
    sha = (preset.get("sha256") or "")[:12]
    return f"Preset {preset['file']} (sha256 {sha}): {state}"


def _short_folder(entry: Dict[str, Any]) -> str:
    """data/<account>/XAUUSD shown as 'capitalnine/XAUUSD' (legacy: 'data/XAUUSD')."""
    acc = entry.get("account") or {}
    root = acc.get("data_folder_path")
    if root and entry.get("symbol_dir"):
        return os.path.relpath(entry["symbol_dir"], os.path.dirname(root))
    return entry.get("symbol_dir", "")


def screen_lines(manifest: Dict[str, Any]) -> List[str]:
    """Short lines for the Results banner: range, source and files per input, then build + preset."""
    if not manifest:
        return []
    out = []
    for i in manifest.get("inputs", []):
        used = [f["name"] for f in i["files"] if f.get("used")]
        names = ", ".join(used) if len(used) <= 2 else f"{used[0]} … {used[-1]}"
        out += [
            f"{manifest.get('symbol')} {i['timeframe']} ({i['market']}): {i['candles_in_range']:,} candles "
            f"{i['first_in_range'] or '—'} → {i['last'] or '—'} (+{i['warmup_candles']:,} warm-up)",
            f"Source: {account_label(i.get('account', {}))} · folder {_short_folder(i)}",
            f"Files: {names or 'none'} ({i['files_used']} of {i['files_read']} read)",
        ]
    out += [
        f"Data fingerprint {manifest.get('data_fingerprint', '')[:12]} · {preset_label(manifest)}",
    ]
    if manifest.get("context"):
        out.append(hammer_context_custom.manifest_label(manifest["context"]))
    out += [
        f"Hammer v{manifest.get('app_version')} · commit {short_commit(manifest.get('git_commit', ''))} · "
        f"run {manifest.get('run_name')}",
    ]
    return out


def summary_line(manifest: Dict[str, Any]) -> str:
    """One line for the collapsed Results banner: symbol, candles per timeframe, range, source, preset."""
    if not manifest:
        return ""
    inputs = manifest.get("inputs", [])
    markets = sorted({str(i.get("market", "")) for i in inputs if i.get("market")})
    counts = ", ".join(f"{i['timeframe']} {i['candles_in_range']:,}" for i in inputs)
    firsts = [i["first_in_range"] for i in inputs if i.get("first_in_range")]
    lasts = [i["last"] for i in inputs if i.get("last")]
    span = f"{min(firsts)} → {max(lasts)}" if firsts and lasts else "no candles in range"
    sources = list(dict.fromkeys(account_label(i.get("account", {})) for i in inputs))
    source = sources[0] if len(sources) == 1 else f"{len(sources)} different sources"
    context = hammer_context_custom.manifest_label(manifest.get("context") or {})
    return (
        f"{manifest.get('symbol')} ({', '.join(markets) or '?'}) · candles {counts or 'none'} · {span} · "
        f"{source} · fingerprint {manifest.get('data_fingerprint', '')[:12]} · {preset_label(manifest)}"
        + (f" · {context}" if context else "")
    )


def to_text(manifest: Dict[str, Any]) -> str:
    lines = [
        f"DATA MANIFEST — Hammer v{manifest.get('app_version')} · commit {manifest.get('git_commit')}",
        f"Run: {manifest.get('run_name')} · created {manifest.get('created')}",
        f"Output: {manifest.get('output_dir')}",
        f"Symbol {manifest.get('symbol')} · pattern {manifest.get('pattern')} · market {manifest.get('market_data')} "
        f"· timeframes {', '.join(manifest.get('timeframes', []))}",
        f"Requested range: {manifest.get('requested_start') or 'first bar'} → "
        f"{manifest.get('requested_end') or 'last bar'}",
        f"Data folder setting: {manifest.get('data_root_setting')}",
        f"Data fingerprint (hash of all candles used): {manifest.get('data_fingerprint')}",
    ]
    if manifest.get("data_account_choice"):
        lines.append(f"Run Settings → Use data from: {manifest['data_account_choice']}")
    lines.append(preset_label(manifest))
    if manifest.get("context"):
        lines.append(hammer_context_custom.manifest_label(manifest["context"]))
    for d in (manifest.get("preset") or {}).get("differences", [])[:40]:
        lines.append(f"    {d}")
    for i in manifest.get("inputs", []):
        chk = i.get("check", {})
        lines += [
            "",
            f"[{i['timeframe']} · {i['market']}] {i['symbol_dir']}",
            f"  Source: {account_label(i.get('account', {}))}",
            f"  Candles used: {i['candles_loaded']:,} loaded = {i['warmup_candles']:,} warm-up + "
            f"{i['candles_in_range']:,} in range",
            f"  First loaded {i['first_loaded']} · first in range {i['first_in_range']} · last {i['last']}",
            f"  Candles sha256: {i['candles_sha256']}",
            f"  File check: duplicates {chk.get('duplicates', 0)} · bad rows {chk.get('unreadable_rows', 0)} · "
            f"out of order {chk.get('out_of_order', 0)} · wrong month {chk.get('wrong_month_file', 0)} · "
            f"bad OHLC {chk.get('bad_ohlc', 0)} · unexpected gaps {chk.get('gaps_unexpected', 0)} · "
            f"{'OK' if chk.get('ok') else 'PROBLEMS'}",
            f"  Files holding the loaded candles ({i['files_used']} of {i['files_read']} read):",
        ]
        for f in i["files"]:
            if f.get("used"):
                lines.append(
                    f"    {f['path']}\n      rows {f['rows']:,}  {f['first']} → {f['last']}  sha256 {f['sha256']}"
                )
        others = i["files_read"] - i["files_used"]
        if others:
            lines.append(f"  ({others} older file(s) read but outside the loaded range — listed in {MANIFEST_JSON})")
    return "\n".join(lines)
