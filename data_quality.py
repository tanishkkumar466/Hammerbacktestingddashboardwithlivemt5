"""
Checks on candle CSV files as they sit on disk — run after every Fetch and recorded in
every backtest's data manifest.

Problems (the data itself is wrong): unreadable rows, duplicate timestamps, rows out of
order, rows filed under another month, impossible OHLC, timestamps off the timeframe grid.

Gaps are sorted into weekend closes, the broker's daily break (a gap that starts at the
same clock time on at least three days) and unexpected gaps — holidays, outages or
missing history — which are listed so they can be checked by eye.
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence

import polars as pl

import data_paths

DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
DAILY_BREAK_MAX = timedelta(hours=3)
DAILY_BREAK_MIN_DAYS = 3
WEEKEND_MAX = timedelta(hours=76)
# 1–5 minute bars: minutes without a single tick leave short holes that are not missing data
SHORT_GAP_MAX = timedelta(minutes=30)
SHORT_GAP_TIMEFRAME_MAX = 5
MAX_EXAMPLES = 10
PRICE_COLUMNS = ("open", "high", "low", "close")

_MONTH_FILE = re.compile(r"_(\d{4})-(\d{2})\.csv$", re.IGNORECASE)


def timeframe_minutes(timeframe_folder: str) -> Optional[int]:
    """'15min' → 15, '1hour' → 60, '4h' → 240; None when the name is not a timeframe."""
    s = (timeframe_folder or "").strip().lower()
    m = re.fullmatch(r"(\d+)\s*(min|m)", s)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r"(\d+)\s*(hour|h)", s)
    if m:
        return int(m.group(1)) * 60
    return None


def _fmt(dt: Optional[datetime]) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "—"


def _fmt_length(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts = ([f"{days}d"] if days else []) + ([f"{hours}h"] if hours else []) + ([f"{mins}m"] if mins else [])
    return "".join(parts) or "0m"


def _read_file(path: str, report: dict) -> Optional[pl.DataFrame]:
    name = os.path.basename(path)
    try:
        info = data_paths.csv_source_info(path)
        local_csv = info["tradingview"] or info["utc_offset_hours"] is not None
        raw = data_paths.read_candles_csv(path, info) if local_csv else pl.read_csv(path, infer_schema_length=0)
    except Exception as exc:
        report["problems"].append(f"{name}: could not be read ({exc})")
        report["unreadable_files"] += 1
        return None
    missing = [c for c in ("datetime",) + PRICE_COLUMNS if c not in raw.columns]
    if missing:
        report["problems"].append(f"{name}: missing column(s) {', '.join(missing)}")
        report["unreadable_files"] += 1
        return None
    df = raw.select(
        (pl.col("datetime") if local_csv else pl.col("datetime").str.strip_chars().str.strptime(
            pl.Datetime, format=DATETIME_FORMAT, strict=False,
        )),
        *[pl.col(c).cast(pl.Float64, strict=False) for c in PRICE_COLUMNS],
    )
    bad = pl.any_horizontal(pl.all().is_null()) | ~pl.all_horizontal(
        *[pl.col(c).is_finite() for c in PRICE_COLUMNS])
    n_bad = int(df.select(bad.sum()).item())
    if n_bad:
        report["unreadable_rows"] += n_bad
        report["problems"].append(f"{name}: {n_bad} row(s) with a bad timestamp or price")
    df = df.filter(~bad)

    backwards = int(df.select((pl.col("datetime").diff() < timedelta(0)).sum()).item() or 0)
    if backwards:
        report["out_of_order"] += backwards
        report["problems"].append(f"{name}: {backwards} row(s) earlier than the row above")

    m = _MONTH_FILE.search(name)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        wrong = df.filter(
            (pl.col("datetime").dt.year() != year) | (pl.col("datetime").dt.month() != month)
        )
        if wrong.height:
            report["wrong_month_file"] += wrong.height
            report["problems"].append(
                f"{name}: {wrong.height} row(s) from another month, e.g. {_fmt(wrong['datetime'][0])}"
            )

    ohlc_bad = df.filter(
        (pl.col("high") < pl.col("low"))
        | (pl.col("high") < pl.max_horizontal("open", "close"))
        | (pl.col("low") > pl.min_horizontal("open", "close"))
        | (pl.min_horizontal(*PRICE_COLUMNS) <= 0)
    )
    if ohlc_bad.height:
        report["bad_ohlc"] += ohlc_bad.height
        report["problems"].append(
            f"{name}: {ohlc_bad.height} candle(s) with impossible OHLC, e.g. {_fmt(ohlc_bad['datetime'][0])}"
        )
    return df


def _classify_gaps(times: List[datetime], step: timedelta, report: dict, *, daily_break_max=DAILY_BREAK_MAX) -> None:
    gaps = [(a, b) for a, b in zip(times, times[1:]) if b - a > step]
    if step <= timedelta(minutes=SHORT_GAP_TIMEFRAME_MAX):
        short = [(a, b) for a, b in gaps if b - a <= SHORT_GAP_MAX]
        report["gaps_short"] = len(short)
        gaps = [(a, b) for a, b in gaps if b - a > SHORT_GAP_MAX]
    weekday_gaps = []
    for a, b in gaps:
        spans_saturday = any(
            (a.date() + timedelta(days=d)).weekday() == 5 for d in range((b.date() - a.date()).days + 1)
        )
        if spans_saturday and b - a <= WEEKEND_MAX:
            report["gaps_weekend"] += 1
        elif spans_saturday:
            report["gaps_unexpected"] += 1
            report["unexpected_gaps"].append((a, b, "long weekend"))
        else:
            weekday_gaps.append((a, b))

    by_start: Dict[tuple, List[timedelta]] = defaultdict(list)
    days_by_start: Dict[tuple, set] = defaultdict(set)
    for a, b in weekday_gaps:
        if b - a <= daily_break_max:
            key = (a.hour, a.minute)
            by_start[key].append(b - a)
            days_by_start[key].add(a.date())
    typical = {
        key: sorted(lengths)[len(lengths) // 2]
        for key, lengths in by_start.items()
        if len(days_by_start[key]) >= DAILY_BREAK_MIN_DAYS
    }
    for a, b in weekday_gaps:
        usual = typical.get((a.hour, a.minute))
        if usual is not None and b - a <= usual * 1.5:
            report["gaps_daily_break"] += 1
        else:
            report["gaps_unexpected"] += 1
            report["unexpected_gaps"].append((a, b, ""))
    report["daily_break_starts"] = sorted(f"{h:02d}:{m:02d}" for h, m in typical)


def verify_files(paths: Sequence[str], timeframe_folder: str) -> dict:
    """Check every row of these CSVs (one symbol + timeframe) as one series."""
    report: dict = {
        "timeframe": timeframe_folder,
        "files": len(paths),
        "candles": 0,
        "first": None,
        "last": None,
        "unreadable_files": 0,
        "unreadable_rows": 0,
        "duplicates": 0,
        "out_of_order": 0,
        "wrong_month_file": 0,
        "bad_ohlc": 0,
        "off_grid": 0,
        "gaps_weekend": 0,
        "gaps_daily_break": 0,
        "gaps_short": 0,
        "gaps_unexpected": 0,
        "daily_break_starts": [],
        "unexpected_gaps": [],
        "problems": [],
    }
    frames = [df for df in (_read_file(p, report) for p in paths) if df is not None]
    frames = [df for df in frames if df.height]
    if frames:
        allrows = pl.concat(frames)
        report["duplicates"] = allrows.height - allrows["datetime"].n_unique()
        if report["duplicates"]:
            dup = allrows.filter(pl.col("datetime").is_duplicated())["datetime"][0]
            report["problems"].append(
                f"{report['duplicates']} duplicate timestamp(s), e.g. {_fmt(dup)}"
            )
        times = allrows["datetime"].unique().sort()
        report["candles"] = times.len()
        report["first"], report["last"] = times[0], times[-1]
        minutes = timeframe_minutes(timeframe_folder)
        if minutes:
            of_day = times.dt.hour().cast(pl.Int32) * 60 + times.dt.minute().cast(pl.Int32)
            local_exports = not report["unreadable_files"] and bool(paths) and all(data_paths.csv_source_info(path)["tradingview"] for path in paths)
            if local_exports:
                # Exchange-session candles can start at 09:15, unlike a broker's
                # midnight grid. Validate spacing against each day's first bar.
                origins = pl.DataFrame({"time": times, "minute": of_day}).with_columns(
                    pl.col("time").dt.date().alias("day"))
                of_day = origins.select(pl.col("minute") - pl.col("minute").min().over("day")).to_series()
            off = times.filter(((of_day % minutes) != 0) | (times.dt.second() != 0)) if minutes <= 1440 \
                else times.filter(times.dt.second() != 0)
            if off.len():
                report["off_grid"] = off.len()
                report["problems"].append(
                    f"{off.len()} timestamp(s) not on the {timeframe_folder} grid, e.g. {_fmt(off[0])}"
                )
            _classify_gaps(times.to_list(), timedelta(minutes=minutes), report,
                           daily_break_max=timedelta(hours=24) if local_exports else DAILY_BREAK_MAX)
    report["ok"] = not report["problems"]
    report["complete"] = report["ok"] and report["candles"] > 0 and report["gaps_unexpected"] == 0
    return report


def verify_timeframe(symbol_dir: str, timeframe_folder: str) -> dict:
    """verify_files on every CSV the backtest would load for this symbol folder + timeframe."""
    report = verify_files(data_paths.csv_files_for_timeframe(symbol_dir, timeframe_folder), timeframe_folder)
    report["symbol_dir"] = symbol_dir
    return report


def summary_line(report: dict) -> str:
    status = ("STRUCTURE OK; COVERAGE NEEDS REVIEW" if report.get("ok") and report.get("gaps_unexpected")
              else "OK" if report.get("ok") else "PROBLEMS FOUND")
    if not report.get("candles"):
        status = "NO DATA" if not report.get("problems") else status
    return (
        f"{report['timeframe']}: {report['files']} file(s), {report['candles']:,} candles "
        f"{_fmt(report['first'])} → {_fmt(report['last'])} | duplicates {report['duplicates']} | "
        f"bad rows {report['unreadable_rows']} | out of order {report['out_of_order']} | "
        f"bad OHLC {report['bad_ohlc']} | gaps: weekend {report['gaps_weekend']}, "
        f"daily break {report['gaps_daily_break']}, "
        + (f"short {report['gaps_short']}, " if report.get("gaps_short") else "")
        + f"unexpected {report['gaps_unexpected']} | {status}"
    )


def warning_lines(report: dict, limit: int = MAX_EXAMPLES, since: Optional[datetime] = None) -> List[str]:
    """Problems anywhere, plus unexpected gaps that end after `since` (all of them when None)."""
    lines = [f"[WARN] {p}" for p in report.get("problems", [])[:limit]]
    gaps = [g for g in report.get("unexpected_gaps", []) if since is None or g[1] > since]
    for a, b, note in gaps[:limit]:
        tag = f" ({note})" if note else ""
        lines.append(f"[WARN] unexpected gap{tag}: {_fmt(a)} → {_fmt(b)} ({_fmt_length(b - a)} without candles)")
    if len(gaps) > limit:
        lines.append(f"[WARN] … and {len(gaps) - limit} more unexpected gap(s)")
    return lines


def to_json(report: dict) -> dict:
    """Plain-JSON copy (datetimes as text) for manifests / sidecars."""
    out = {k: v for k, v in report.items() if k not in ("unexpected_gaps", "first", "last")}
    out["first"] = _fmt(report.get("first")) if report.get("first") else None
    out["last"] = _fmt(report.get("last")) if report.get("last") else None
    out["unexpected_gaps"] = [
        {"from": _fmt(a), "to": _fmt(b), "length": _fmt_length(b - a), "note": note}
        for a, b, note in report.get("unexpected_gaps", [])[:50]
    ]
    return out
