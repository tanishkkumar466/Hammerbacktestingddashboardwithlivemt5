"""
Plain-English breakdown of one backtest trade (Results → Trades → Inspect).

Re-walks the trade on the candles — signal candle, fill, every candle until
the exit — and says why it ended as WIN / LOSS / skipped / open, what the
other exit models decided for the same setup, and re-checks the ledger math
(risk, target, exit price, P&L, first touch) so a wrong number stands out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from typing import Any, Dict, List, Optional, Sequence, Tuple

MODEL_ORDER = ("worst_case", "candle_bias", "best_case")
MODEL_LABEL = {"worst_case": "Worst case", "candle_bias": "Candle bias", "best_case": "Best case"}
MAX_PATH_BARS = 60
BARS_AFTER_EXIT = 2
_TOL = 1e-6

ORDER_LABEL = {
    "MARKET": "Market (fills at the reference price)",
    "LIMIT": "Limit (waits for price to come back to the entry; cancelled if TP trades first)",
    "STOP": "Stop (waits for price to break through the entry)",
    "PULLBACK_LIMIT": "Pullback limit (HWC 35%: waits for the pullback toward SL; cancelled if TP trades first)",
}


def _f(v) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        out = float(v)
        return None if out != out else out
    except (TypeError, ValueError):
        return None


def _dt(v) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "").replace("T", " "))
    except ValueError:
        return None


def _b(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def _px(v) -> str:
    f = _f(v)
    if f is None:
        return "—"
    if abs(f) >= 1000:
        return f"{f:,.2f}"
    return f"{f:,.3f}".rstrip("0").rstrip(".")


def _usd(v) -> str:
    f = _f(v)
    return "—" if f is None else f"${f:,.2f}" if f >= 0 else f"−${-f:,.2f}"


def _ts(v) -> str:
    d = _dt(v)
    return "—" if d is None else d.strftime("%Y-%m-%d %H:%M")


def _close(a: Optional[float], b: Optional[float], tol: float = _TOL) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


@dataclass
class TradeExplanation:
    verdict: str = ""
    sections: List[Tuple[str, List[Tuple[str, str]]]] = field(default_factory=list)
    path: List[Dict[str, Any]] = field(default_factory=list)
    path_note: str = ""
    models: List[Dict[str, Any]] = field(default_factory=list)
    checks: List[Tuple[bool, str]] = field(default_factory=list)

    # ---------------------------------------------------------------- text
    def to_text(self) -> str:
        out = ["WHY THIS RESULT", self.verdict, ""]
        for title, rows in self.sections:
            out.append(title.upper())
            out += [f"  {k}: {v}" for k, v in rows]
            out.append("")
        if self.models:
            out.append("ALL EXIT MODELS (same setup)")
            for m in self.models:
                out.append(
                    f"  {m['label']:<12} {m['outcome']:<16} {m['reason']:<18} exit {m['exit_time']} "
                    f"@ {m['exit_price']}  bars {m['bars']}  P&L {m['pnl']}  R {m['r']}"
                )
            out.append("")
        if self.checks:
            out.append("MATH CHECKS")
            out += [f"  [{'OK' if ok else '!!'}] {msg}" for ok, msg in self.checks]
            out.append("")
        if self.path:
            out.append("CANDLE BY CANDLE")
            if self.path_note:
                out.append(f"  {self.path_note}")
            out.append("  SL / TP = touched while the position was live")
            out.append(f"  {'time':<16} {'open':>10} {'high':>10} {'low':>10} {'close':>10}  SL  TP  note")
            for r in self.path:
                out.append(
                    f"  {r['time']:<16} {r['open']:>10} {r['high']:>10} {r['low']:>10} {r['close']:>10}"
                    f"  {'x ' if r['sl'] else '- '}  {'x ' if r['tp'] else '- '}  {r['note']}"
                )
        return "\n".join(out).rstrip() + "\n"

    # ---------------------------------------------------------------- html
    def to_html(self) -> str:
        css = (
            "<style>"
            "h3{margin:10px 0 4px 0;font-size:13px;color:#202124}"
            "table{border-collapse:collapse;margin-bottom:4px}"
            "td,th{padding:2px 6px;border-bottom:1px solid #EEF0F2;font-size:12px}"
            "th{background:#F1F3F4;text-align:left}"
            "td.k{color:#5F6368;white-space:nowrap}"
            ".ok{color:#188038;font-weight:700}.bad{color:#D93025;font-weight:700}"
            "</style>"
        )
        parts = [css, "<h3>Why this result</h3>",
                 f"<div style='background:#FFF8E1;border:1px solid #F9AB00;border-radius:6px;"
                 f"padding:6px;font-size:12.5px'>{escape(self.verdict).replace(chr(10), '<br>')}</div>"]
        if self.checks:
            bad = [c for c in self.checks if not c[0]]
            parts.append(
                "<h3>Math checks — "
                + ("<span class='ok'>all OK</span>" if not bad else f"<span class='bad'>{len(bad)} problem(s)</span>")
                + "</h3><table>"
            )
            for ok, msg in self.checks:
                tag = "<span class='ok'>OK</span>" if ok else "<span class='bad'>CHECK</span>"
                parts.append(f"<tr><td>{tag}</td><td>{escape(msg)}</td></tr>")
            parts.append("</table>")
        for title, rows in self.sections:
            parts.append(f"<h3>{escape(title)}</h3><table>")
            for k, v in rows:
                parts.append(f"<tr><td class='k'>{escape(k)}</td><td>{escape(str(v))}</td></tr>")
            parts.append("</table>")
        if self.models:
            parts.append("<h3>All exit models (same setup)</h3><table><tr>"
                         "<th>Model</th><th>Outcome</th><th>Reason</th><th>Exit</th><th>@</th>"
                         "<th>Bars</th><th>P&amp;L</th><th>R</th></tr>")
            for m in self.models:
                bg = "#E6F4EA" if m["outcome"] == "WIN" else "#FCE8E6" if m["outcome"] == "LOSS" else "#FFFFFF"
                weight = "font-weight:700;" if m.get("current") else ""
                parts.append(
                    f"<tr style='background:{bg};{weight}'><td>{escape(m['label'])}</td><td>{m['outcome']}</td>"
                    f"<td>{escape(m['reason'])}</td><td>{m['exit_time']}</td><td>{m['exit_price']}</td>"
                    f"<td>{m['bars']}</td><td>{m['pnl']}</td><td>{m['r']}</td></tr>"
                )
            parts.append("</table>")
        if self.path:
            parts.append("<h3>Candle by candle</h3>")
            if self.path_note:
                parts.append(f"<div style='color:#5F6368;font-size:11.5px'>{escape(self.path_note)}</div>")
            parts.append("<table><tr><th>Time</th><th>Open</th><th>High</th><th>Low</th><th>Close</th>"
                         "<th>SL</th><th>TP</th><th>Note</th></tr>")
            for r in self.path:
                bg = r.get("bg") or "#FFFFFF"
                sl = "<span class='bad'>hit</span>" if r["sl"] else ""
                tp = "<span class='ok'>hit</span>" if r["tp"] else ""
                parts.append(
                    f"<tr style='background:{bg}'><td>{r['time']}</td><td>{r['open']}</td><td>{r['high']}</td>"
                    f"<td>{r['low']}</td><td>{r['close']}</td><td>{sl}</td><td>{tp}</td>"
                    f"<td>{escape(r['note'])}</td></tr>"
                )
            parts.append("</table>")
        return "".join(parts)


def _index_at_or_after(times: Sequence[datetime], ts: Optional[datetime]) -> Optional[int]:
    if ts is None:
        return None
    for i, t in enumerate(times):
        if t is not None and t >= ts:
            return i
    return None


def _same_setup_rows(trade: dict, ledger_rows: Optional[Sequence[dict]]) -> List[dict]:
    if not ledger_rows:
        return []
    et, tf, d = _dt(trade.get("entry_time")), trade.get("timeframe"), trade.get("direction")
    return [
        r for r in ledger_rows
        if _dt(r.get("entry_time")) == et and r.get("timeframe") == tf and r.get("direction") == d
    ]


def _blocking_trade(trade: dict, ledger_rows: Optional[Sequence[dict]]) -> Optional[dict]:
    """The earlier trade (same timeframe + exit model) still open at this entry —
    including one that filled earlier on the same candle."""
    if not ledger_rows:
        return None
    et, tf, model = _dt(trade.get("entry_time")), trade.get("timeframe"), trade.get("exit_model")
    best = None
    for r in ledger_rows:
        if r.get("timeframe") != tf or r.get("exit_model") != model:
            continue
        if r.get("outcome") not in ("WIN", "LOSS", "STILL_OPEN"):
            continue
        rt, rx = _dt(r.get("entry_time")), _dt(r.get("exit_time"))
        if rt is None or et is None or rt > et:
            continue
        if rx is None or rx >= et:
            if best is None or rt > _dt(best.get("entry_time")):
                best = r
    return best


def explain_trade(
    trade: dict,
    candles,
    *,
    ledger_rows: Optional[Sequence[dict]] = None,
    max_sl: Optional[float] = None,
    commission_per_trade: float = 0.0,
    slippage_usd: float = 0.0,
) -> TradeExplanation:
    """
    trade: one ledger row (dict). candles: Polars frame (datetime/open/high/low/close)
    for the trade's timeframe. ledger_rows: the whole run's ledger as dicts (for the
    other exit models and the trade that blocked an overlap skip).
    """
    ex = TradeExplanation()
    is_buy = str(trade.get("direction") or "").upper() == "BUY"
    model = str(trade.get("exit_model") or "")
    outcome = str(trade.get("outcome") or "")
    entry, sl, tp = _f(trade.get("entry_price")), _f(trade.get("stop_loss")), _f(trade.get("target"))
    signal_entry = _f(trade.get("signal_entry_price"))
    exit_px = _f(trade.get("exit_price"))
    rr = _f(trade.get("rr_multiple_target"))
    size = _f(trade.get("position_size"))
    pnl = _f(trade.get("pnl_usd"))
    risk_usd = _f(trade.get("risk_usd"))
    order = str(trade.get("entry_order_type") or ("PULLBACK_LIMIT" if _b(trade.get("await_limit_fill")) else "MARKET"))
    rule = str(trade.get("entry_rule") or "")
    mid_bar = _b(trade.get("filled_mid_bar"))
    entry_t, exit_t = _dt(trade.get("entry_time")), _dt(trade.get("exit_time"))
    signal_t = _dt(trade.get("signal_time"))

    rows: List[dict] = []
    if candles is not None and getattr(candles, "height", 0):
        rows = list(candles.select(["datetime", "open", "high", "low", "close"]).iter_rows(named=True))
    times = [r["datetime"] for r in rows]

    entry_idx = _index_at_or_after(times, entry_t)
    exit_idx = _index_at_or_after(times, exit_t) if exit_t is not None else None
    signal_idx = _index_at_or_after(times, signal_t) if signal_t is not None else None
    if signal_idx is None and entry_idx is not None and order == "MARKET":
        signal_idx = max(0, entry_idx - 1)
    entry_at_close = order == "MARKET" and rule == "NEXT_CANDLE_CLOSE"
    live_idx = None if entry_idx is None else entry_idx + (1 if entry_at_close else 0)
    limit_mid_fill = mid_bar and order in ("LIMIT", "PULLBACK_LIMIT")
    stop_mid_fill = mid_bar and order == "STOP"

    def touches(bar) -> Tuple[bool, bool, bool, bool]:
        if sl is None or tp is None:
            return False, False, False, False
        hit_sl = bar["low"] <= sl if is_buy else bar["high"] >= sl
        hit_tp = bar["high"] >= tp if is_buy else bar["low"] <= tp
        open_sl = bar["open"] <= sl if is_buy else bar["open"] >= sl
        open_tp = bar["open"] >= tp if is_buy else bar["open"] <= tp
        return hit_sl, hit_tp, open_sl, open_tp

    # ------------------------------------------------------------ sections
    sig_bar = rows[signal_idx] if signal_idx is not None and signal_idx < len(rows) else None
    so = _f(trade.get("signal_open")) if trade.get("signal_open") is not None else (sig_bar or {}).get("open")
    sh = _f(trade.get("signal_high")) if trade.get("signal_high") is not None else (sig_bar or {}).get("high")
    slo = _f(trade.get("signal_low")) if trade.get("signal_low") is not None else (sig_bar or {}).get("low")
    sc = _f(trade.get("signal_close")) if trade.get("signal_close") is not None else (sig_bar or {}).get("close")
    signal_rows: List[Tuple[str, str]] = [
        ("Signal candle", _ts(signal_t or (sig_bar or {}).get("datetime"))),
        ("Hammer colour", str(trade.get("hammer_color") or "—")),
        ("Pattern variant", str(trade.get("pattern_variant") or "—")),
    ]
    if None not in (so, sh, slo, sc):
        rng = sh - slo
        signal_rows.append(("Open / High / Low / Close", f"{_px(so)} / {_px(sh)} / {_px(slo)} / {_px(sc)}"))
        if rng > 0:
            body = abs(sc - so) / rng * 100
            upper = (sh - max(so, sc)) / rng * 100
            lower = (min(so, sc) - slo) / rng * 100
            signal_rows.append(("Range", _px(rng)))
            signal_rows.append(("Body / upper wick / lower wick", f"{body:.1f}% / {upper:.1f}% / {lower:.1f}%"))
    ex.sections.append(("Signal", signal_rows))

    entry_rows: List[Tuple[str, str]] = [
        ("Entry rule", rule or "—"),
        ("Order type", ORDER_LABEL.get(order, order)),
    ]
    if signal_entry is not None and entry is not None and not _close(signal_entry, entry):
        entry_rows.append(("Planned entry (signal)", _px(signal_entry)))
        pull = _f(trade.get("entry_pullback_pct"))
        if pull is not None:
            entry_rows.append(("Pullback", f"{pull:g}% of the SL distance"))
    entry_rows += [
        ("Filled at", f"{_px(entry)} on {_ts(entry_t)}" + (f" (IST {_ts(trade.get('entry_time_ist'))})"
                                                           if trade.get("entry_time_ist") else "")),
        ("Filled mid-candle", "yes — the candle opened on the far side of the entry" if mid_bar else "no"),
    ]
    if signal_idx is not None and entry_idx is not None:
        entry_rows.append(("Candles from signal to fill", str(entry_idx - signal_idx)))
    if live_idx is not None and live_idx < len(rows):
        entry_rows.append((
            "SL/TP checked from",
            f"{_ts(times[live_idx])} " + ("(next candle — entry is at the entry candle's close)" if entry_at_close
                                          else "(the fill candle itself)"),
        ))
    ex.sections.append(("Entry", entry_rows))

    risk = None if entry is None or sl is None else (entry - sl if is_buy else sl - entry)
    risk_rows: List[Tuple[str, str]] = [
        ("Stop loss", _px(sl)),
        ("Target", _px(tp)),
        ("Risk distance (entry → SL)", _px(risk)),
        ("RR target", "—" if rr is None else f"{rr:g}"),
    ]
    if tp is not None and entry is not None and risk:
        risk_rows.append(("Actual RR from fill", f"{abs(tp - entry) / risk:.2f}"))
    if max_sl is not None:
        risk_rows.append(("Max SL for timeframe", _px(max_sl)))
    risk_rows += [("Position size", _px(size)), ("Risk $", _usd(risk_usd))]
    ex.sections.append(("Risk & target", risk_rows))

    r_mult = pnl / risk_usd if pnl is not None and risk_usd else None
    exit_rows: List[Tuple[str, str]] = [
        ("Exit model", MODEL_LABEL.get(model, model or "—")),
        ("Outcome", outcome or "—"),
        ("Exit reason", str(trade.get("exit_reason") or "—")),
        ("Exit", f"{_px(exit_px)} on {_ts(exit_t)}" + (f" (IST {_ts(trade.get('exit_time_ist'))})"
                                                       if trade.get("exit_time_ist") else "")),
        ("Candles held", str(trade.get("bars_held") if trade.get("bars_held") is not None else "—")),
        ("P&L", _usd(pnl)),
        ("R multiple", "—" if r_mult is None else f"{r_mult:+.2f} R"),
        ("Equity after", _usd(trade.get("equity_after"))),
        ("Session / market", f"{trade.get('session') or '—'} / {trade.get('market') or '—'}"),
    ]
    ex.sections.append(("Exit", exit_rows))

    # ------------------------------------------------------------ other models
    same = _same_setup_rows(trade, ledger_rows)
    by_model = {r.get("exit_model"): r for r in same}
    for m in MODEL_ORDER:
        r = by_model.get(m)
        if r is None:
            continue
        rp, ru = _f(r.get("pnl_usd")), _f(r.get("risk_usd"))
        ex.models.append({
            "label": MODEL_LABEL[m], "current": m == model,
            "outcome": str(r.get("outcome") or ""), "reason": str(r.get("exit_reason") or ""),
            "exit_time": _ts(r.get("exit_time")), "exit_price": _px(r.get("exit_price")),
            "bars": str(r.get("bars_held") if r.get("bars_held") is not None else "—"),
            "pnl": _usd(rp), "r": "—" if rp is None or not ru else f"{rp / ru:+.2f}",
        })

    # ------------------------------------------------------------ verdict
    ex.verdict = _verdict(
        trade, rows, entry_idx, exit_idx, live_idx, touches, is_buy, model, outcome,
        limit_mid_fill, stop_mid_fill, entry_at_close, ledger_rows, sl, tp,
    )

    # ------------------------------------------------------------ candle path
    if entry_idx is not None:
        first = signal_idx if signal_idx is not None and signal_idx < entry_idx else entry_idx
        taken = outcome in ("WIN", "LOSS", "STILL_OPEN")
        if outcome in ("WIN", "LOSS") and exit_idx is not None:
            last = min(len(rows) - 1, exit_idx + BARS_AFTER_EXIT)
        elif not taken:
            last = min(len(rows) - 1, entry_idx + BARS_AFTER_EXIT)
        else:
            last = min(len(rows) - 1, (live_idx or entry_idx) + 15)
        if last - first + 1 > MAX_PATH_BARS:
            last = first + MAX_PATH_BARS - 1
            ex.path_note = f"First {MAX_PATH_BARS} candles shown."
        for k in range(first, last + 1):
            bar = rows[k]
            hit_sl, hit_tp, open_sl, open_tp = touches(bar)
            notes = []
            bg = None
            if k == signal_idx and k < entry_idx:
                notes.append("signal candle (not traded)")
                bg = "#FFF2A8"
            elif k < entry_idx:
                notes.append("waiting for the entry price to trade")
            if k == entry_idx and not taken:
                notes.append("entry candle — setup not taken")
                bg = "#F1F3F4"
            elif k == entry_idx:
                bg = "#D2E3FC"
                if entry_at_close:
                    notes.append(f"entry at this candle's close {_px(entry)} — its range is before the entry")
                elif limit_mid_fill:
                    notes.append(f"limit filled mid-candle at {_px(entry)} (open was above it)" if is_buy
                                 else f"limit filled mid-candle at {_px(entry)} (open was below it)")
                elif stop_mid_fill:
                    notes.append(f"stop filled mid-candle at {_px(entry)}")
                else:
                    notes.append(f"entry at the open {_px(entry)}")
            closed = outcome in ("WIN", "LOSS") and exit_idx is not None
            live = taken and live_idx is not None and k >= live_idx and (not closed or k <= exit_idx)
            if live and k == entry_idx and limit_mid_fill and hit_tp and exit_idx != k:
                notes.append("target touched, possibly before the fill — not counted by this exit model")
            elif live and (open_sl or open_tp) and not (k == entry_idx and mid_bar):
                notes.append("opened beyond " + ("the stop (gap)" if open_sl else "the target"))
            if k == exit_idx and outcome in ("WIN", "LOSS"):
                notes.append(f"EXIT — {outcome} at {_px(exit_px)}")
                bg = "#E6F4EA" if outcome == "WIN" else "#FCE8E6"
            elif (exit_idx is not None and k > exit_idx and outcome in ("WIN", "LOSS")) or (
                not taken and k > entry_idx
            ):
                notes.append("after exit" if taken else "not taken")
                bg = "#F8F9FA"
            elif live_idx is not None and k < live_idx and k >= entry_idx and not notes:
                notes.append("before the position is live")
            ex.path.append({
                "time": _ts(bar["datetime"]), "open": _px(bar["open"]), "high": _px(bar["high"]),
                "low": _px(bar["low"]), "close": _px(bar["close"]),
                "sl": live and hit_sl, "tp": live and hit_tp, "note": "; ".join(notes), "bg": bg,
            })

    # ------------------------------------------------------------ math checks
    ex.checks = _checks(
        trade, rows, entry_idx, exit_idx, live_idx, touches, is_buy, outcome, entry, sl, tp,
        signal_entry, rr, exit_px, size, pnl, risk, max_sl, commission_per_trade, slippage_usd,
        limit_mid_fill, stop_mid_fill,
    )
    return ex


def _verdict(trade, rows, entry_idx, exit_idx, live_idx, touches, is_buy, model, outcome,
             limit_mid_fill, stop_mid_fill, entry_at_close, ledger_rows, sl, tp) -> str:
    label = MODEL_LABEL.get(model, model)
    if outcome == "SKIPPED_OVERLAP":
        blocker = _blocking_trade(trade, ledger_rows)
        if blocker is None:
            return (f"Skipped: another {trade.get('timeframe')} trade was still open at this entry "
                    f"under {label} (overlapping trades are off).")
        return (
            f"Skipped: under {label} the earlier {blocker.get('direction')} trade entered "
            f"{_ts(blocker.get('entry_time'))} was still open until {_ts(blocker.get('exit_time'))} "
            f"({blocker.get('outcome')}). A new entry before the candle where that trade exits "
            f"overlaps it. On the exit candle itself the entry is only allowed when it provably "
            f"comes after the exit (entry at that candle's close, or a mid-candle fill whose path "
            f"from the open passes the exit price first) — here it did not, so this setup was not taken."
        )
    if outcome == "STILL_OPEN":
        start = _ts(rows[live_idx]["datetime"]) if live_idx is not None and live_idx < len(rows) else "the entry"
        return (f"Still open: from {start} to the end of the data / scan window, price never traded "
                f"the stop {_px(sl)} or the target {_px(tp)}.")
    if outcome not in ("WIN", "LOSS") or exit_idx is None or exit_idx >= len(rows):
        return f"{outcome or 'Unknown'} — no exit candle found in the loaded data."

    bar = rows[exit_idx]
    hit_sl, hit_tp, open_sl, open_tp = touches(bar)
    on_fill_bar = exit_idx == entry_idx
    open_live = not ((limit_mid_fill or stop_mid_fill) and on_fill_bar)
    when = "on the entry candle itself" if on_fill_bar else f"on the candle at {_ts(bar['datetime'])}"
    color = "green" if bar["close"] > bar["open"] else "red" if bar["close"] < bar["open"] else "doji"
    bias_level = "target" if ((bar["close"] > bar["open"]) if is_buy else (bar["close"] < bar["open"])) else "stop"
    lines = []
    if open_live and open_sl:
        lines.append(f"LOSS {when}: the candle OPENED at {_px(bar['open'])}, already beyond the stop "
                     f"{_px(sl)} (gap). A stop fills at the first available price, so the loss is bigger "
                     f"than the planned risk.")
    elif open_live and open_tp:
        lines.append(f"WIN {when}: the candle opened at {_px(bar['open'])}, already beyond the target "
                     f"{_px(tp)}. Booked at the target (never more than the planned RR).")
    elif hit_sl and hit_tp and limit_mid_fill and on_fill_bar:
        lines.append(
            f"{outcome} {when}: the limit filled mid-candle and this candle also traded both the stop "
            f"{_px(sl)} and the target {_px(tp)}. The target may have traded before the fill.\n"
            f"Worst case → stop. Best case → fill first, then target. Candle bias → candle is {color} "
            f"→ {bias_level}."
        )
    elif hit_sl and hit_tp:
        lines.append(
            f"{outcome} {when}: this candle traded BOTH the stop {_px(sl)} (low {_px(bar['low'])}) and the "
            f"target {_px(tp)} (high {_px(bar['high'])})." if is_buy else
            f"{outcome} {when}: this candle traded BOTH the stop {_px(sl)} (high {_px(bar['high'])}) and the "
            f"target {_px(tp)} (low {_px(bar['low'])})."
        )
        lines.append(
            f"OHLC cannot show which came first, so the exit model decides: worst case → stop, best case → "
            f"target, candle bias → candle is {color} → {bias_level}."
        )
    elif hit_sl:
        lines.append(f"LOSS {when}: price traded the stop {_px(sl)} "
                     f"({'low' if is_buy else 'high'} {_px(bar['low'] if is_buy else bar['high'])}); "
                     f"the target was not reached first.")
    elif hit_tp:
        lines.append(f"WIN {when}: price traded the target {_px(tp)} "
                     f"({'high' if is_buy else 'low'} {_px(bar['high'] if is_buy else bar['low'])}) "
                     f"without touching the stop first.")
        if limit_mid_fill and on_fill_bar:
            if (bar["close"] >= tp) if is_buy else (bar["close"] <= tp):
                lines.append(f"The limit filled mid-candle and the candle closed at {_px(bar['close'])}, beyond "
                             f"the target — price went from the fill to the close, so it reached the target "
                             f"after the fill (every exit model).")
            else:
                lines.append(f"The limit filled mid-candle; {label} assumes price reached the target after the fill.")
    else:
        lines.append(f"{outcome} recorded {when}, but that candle does not reach the stop or target "
                     f"in the loaded data — see Math checks.")
    if on_fill_bar and not entry_at_close:
        lines.append("The entry candle counts: once the order is filled the stop and target are live on "
                     "that same candle, exactly like a live MT5 order.")
    if live_idx is not None and exit_idx > live_idx:
        lines.append(f"{exit_idx - live_idx} earlier checked candle(s) touched neither level.")
    return "\n".join(lines)


def _checks(trade, rows, entry_idx, exit_idx, live_idx, touches, is_buy, outcome, entry, sl, tp,
            signal_entry, rr, exit_px, size, pnl, risk, max_sl, commission, slippage,
            limit_mid_fill, stop_mid_fill) -> List[Tuple[bool, str]]:
    out: List[Tuple[bool, str]] = []
    ledger_risk = _f(trade.get("risk_price_distance"))
    if risk is not None:
        out.append((risk > 0, f"Stop is on the losing side of the entry (risk {_px(risk)})"))
        if ledger_risk is not None:
            out.append((_close(risk, ledger_risk, 1e-6),
                        f"Risk distance |entry − SL| = {_px(risk)} matches ledger {_px(ledger_risk)}"))
    if max_sl is not None and risk is not None:
        base_risk = abs((signal_entry if signal_entry is not None else entry) - sl)
        out.append((base_risk <= max_sl + 1e-9, f"Signal risk {_px(base_risk)} ≤ max SL {_px(max_sl)}"))
    if None not in (tp, sl, rr):
        base = signal_entry if signal_entry is not None else entry
        want = base + rr * (base - sl) if is_buy else base - rr * (sl - base)
        out.append((_close(want, tp, 1e-7),
                    f"Target = entry {_px(base)} {'+' if is_buy else '−'} {rr:g} × risk "
                    f"{_px(abs(base - sl))} = {_px(want)} (ledger {_px(tp)})"))
    if outcome in ("WIN", "LOSS") and exit_px is not None:
        exit_bar = rows[exit_idx] if exit_idx is not None and exit_idx < len(rows) else None
        if outcome == "WIN":
            out.append((_close(exit_px, tp, 1e-9), f"WIN exits at the target ({_px(exit_px)} vs {_px(tp)})"))
        else:
            gap = str(trade.get("exit_reason") or "") == "Gap past SL"
            if gap and exit_bar is not None:
                out.append((_close(exit_px, exit_bar["open"], 1e-9),
                            f"Gap loss exits at the candle open ({_px(exit_px)} vs open {_px(exit_bar['open'])})"))
            else:
                out.append((_close(exit_px, sl, 1e-9), f"LOSS exits at the stop ({_px(exit_px)} vs {_px(sl)})"))
        if exit_bar is not None:
            hit_sl, hit_tp, _, _ = touches(exit_bar)
            reached = hit_tp if outcome == "WIN" else hit_sl
            out.append((reached, f"Exit candle {_ts(exit_bar['datetime'])} actually reaches the "
                                 f"{'target' if outcome == 'WIN' else 'stop'}"))
        if live_idx is not None and exit_idx is not None:
            early = []
            for k in range(live_idx, min(exit_idx, len(rows))):
                hit_sl, hit_tp, open_sl, open_tp = touches(rows[k])
                if k == entry_idx and limit_mid_fill:
                    hit_tp = False
                if hit_sl or hit_tp:
                    early.append(_ts(rows[k]["datetime"]))
            out.append((not early, "No earlier live candle touched the stop/target"
                        + (f" — touched on {', '.join(early[:3])}" if early else "")))
        if None not in (size, pnl, entry):
            e_adj = entry + slippage if is_buy else entry - slippage
            x_adj = exit_px - slippage if is_buy else exit_px + slippage
            want = ((x_adj - e_adj) if is_buy else (e_adj - x_adj)) * size - commission
            move = f"({_px(exit_px)} − {_px(entry)})" if is_buy else f"({_px(entry)} − {_px(exit_px)})"
            out.append((abs(want - pnl) <= 0.01 + 1e-9 * abs(want),
                        f"P&L = {move} × {_px(size)}"
                        + (" − costs" if commission or slippage else "")
                        + f" = {_usd(want)} (ledger {_usd(pnl)})"))
    return out
