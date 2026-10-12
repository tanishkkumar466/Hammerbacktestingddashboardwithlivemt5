"""
Independent backtest audit — re-computes every trade from the raw candles with a
separate, plain implementation of the written rules and compares it with the app.

Nothing here imports strategy/*.py or reuses backtest.py maths. Only the config
values (read from the real dashboard, loaded with a preset) are shared.

Usage
  python3.11 scripts/independent_backtest_audit.py
  python3.11 scripts/independent_backtest_audit.py --start 2024-01-01 --end 2026-07-01 --tfs 5min 15min

Exit code 1 when any trade differs.
"""

from __future__ import annotations

import argparse
import copy
import csv
import glob
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

EPS = 1e-6
# Debug switch: process overlap in signal-bar order instead of real entry (fill) order.
SIGNAL_ORDER = os.environ.get("AUDIT_SIGNAL_ORDER") == "1"
MODELS = ("worst_case", "best_case", "candle_bias")


# ---------------------------------------------------------------------------- data

@dataclass
class Bar:
    t: datetime
    o: float
    h: float
    l: float
    c: float
    vol: float = 0.0


def read_bars(data_root: str, symbol: str, tf: str, start: Optional[datetime], end: Optional[datetime]) -> List[Bar]:
    """Plain csv reader: monthly files (or loose csvs), dedupe by time (first wins), sort."""
    base = os.path.join(data_root, symbol, tf)
    files = sorted(glob.glob(os.path.join(base, "[0-9][0-9][0-9][0-9]", "*.csv")))
    if not files:
        files = sorted(glob.glob(os.path.join(base, "*.csv")))
    seen: Dict[datetime, Bar] = {}
    for fp in files:
        with open(fp, newline="") as f:
            for row in csv.DictReader(f):
                try:
                    t = datetime.strptime(row["datetime"], "%Y-%m-%d %H:%M:%S")
                    b = Bar(t, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]),
                            float(row.get("volume") or 0.0))
                except (KeyError, ValueError, TypeError):
                    continue
                if t not in seen:
                    seen[t] = b
    bars = sorted(seen.values(), key=lambda b: b.t)
    if start:
        bars = [b for b in bars if b.t >= start]
    if end:
        bars = [b for b in bars if b.t <= end]
    return bars


# ---------------------------------------------------------------------------- helpers

def v(x) -> str:
    """Enum or string -> plain upper string."""
    return str(getattr(x, "value", x) or "").upper()


def pct(part: float, rng: float) -> float:
    return part / rng * 100.0


def shape(b: Bar, min_range: float) -> Tuple[float, float, float]:
    rng = b.h - b.l
    if rng <= min_range:
        return 0.0, 0.0, 0.0
    return (pct(abs(b.c - b.o), rng), pct(b.h - max(b.o, b.c), rng), pct(min(b.o, b.c) - b.l, rng))


def bounds(target, tol_sym, lo_tol, hi_tol, symmetric) -> Tuple[float, float]:
    lo_t, hi_t = (tol_sym, tol_sym) if symmetric else (lo_tol, hi_tol)
    return max(0.0, target - lo_t), min(100.0, target + hi_t)


def ratio_bands(r):
    dom = bounds(r.dominant_wick_pct, r.dominant_wick_tol, r.dominant_tol_lower, r.dominant_tol_upper, r.dominant_tol_is_symmetric)
    body = bounds(r.body_pct, r.body_tol, r.body_tol_lower, r.body_tol_upper, r.body_tol_is_symmetric)
    small = bounds(r.small_wick_pct, r.small_wick_tol, r.small_tol_lower, r.small_tol_upper, r.small_tol_is_symmetric)
    return dom, body, small


def within(x, band) -> bool:
    return band[0] <= x <= band[1]


def rr_and_max(tf_settings, label: str) -> Tuple[float, float]:
    s = tf_settings.get(label)
    if s is None:
        for k in ("3m", "5m", "1m"):
            if k in tf_settings:
                s = tf_settings[k]
                break
        else:
            s = next(iter(tf_settings.values()))
    return float(s.rr_multiple), float(s.max_sl_usd)


def entry_base(rule: str, sig: Bar, nxt: Bar) -> float:
    return {
        "NEXT_CANDLE_OPEN": nxt.o, "NEXT_CANDLE_CLOSE": nxt.c,
        "HAMMER_CLOSE": sig.c, "HAMMER_HIGH": sig.h, "HAMMER_LOW": sig.l,
    }[rule]


def stop(is_buy: bool, sig: Bar, entry: float, sl_mode: str, fixed: float, buf_mode: str, buf_pct: float, buf_flat: float) -> float:
    if sl_mode == "FIXED_FROM_ENTRY":
        d = max(0.0, fixed)
        return entry - d if is_buy else entry + d
    anchor = sig.l if is_buy else sig.h
    buf = {
        "PERCENT_OF_RANGE": (sig.h - sig.l) * buf_pct / 100.0,
        "PERCENT_OF_PRICE": anchor * buf_pct / 100.0,
        "FLAT_AMOUNT": buf_flat,
        "NONE": 0.0,
    }[buf_mode]
    return anchor - buf if is_buy else anchor + buf


@dataclass
class Sig:
    i: int                 # signal bar index
    is_buy: bool
    entry: float
    sl: float
    tp: float
    risk: float            # risk used for sizing
    ignored: bool
    rule: str
    limit: bool = False    # wait for a pullback limit fill


def finish(i, is_buy, entry, sl, rr, max_sl, cfg, rule, *, base=None, limit=False) -> Sig:
    # Prices are cents: drop float noise so a level equal to a candle price touches it.
    q = lambda x: round(x, 8)
    entry, sl = q(entry), q(sl)
    base = entry if base is None else q(base)
    sig_risk = q((base - sl) if is_buy else (sl - base))
    fill_risk = q((entry - sl) if is_buy else (sl - entry))
    ignored = (cfg.reject_zero_or_negative_risk and (sig_risk <= 0 or fill_risk <= 0)) \
        or (cfg.enable_risk_limit and fill_risk > max_sl)
    tp = q(base + sig_risk * rr if is_buy else base - sig_risk * rr)
    return Sig(i, is_buy, entry, sl, tp, fill_risk if fill_risk > 0 else sig_risk, ignored, rule, limit)


# ---------------------------------------------------------------------------- patterns

def hammer_signals(bars: List[Bar], cfg, label: str) -> List[Sig]:
    r = cfg.hammer_ratios
    dom, body_b, small = ratio_bands(r)
    act = {("C", "G"): v(cfg.classic_green), ("C", "R"): v(cfg.classic_red),
           ("I", "G"): v(cfg.inverted_green), ("I", "R"): v(cfg.inverted_red)}
    classic_on = act[("C", "G")] != "NO" or act[("C", "R")] != "NO"
    inverted_on = act[("I", "G")] != "NO" or act[("I", "R")] != "NO"
    rr, max_sl = rr_and_max(cfg.timeframe_settings, label)
    out = []
    for i in range(len(bars) - 1):
        b, nxt = bars[i], bars[i + 1]
        if b.c == b.o:
            continue  # doji: no colour -> never trades
        colour = "G" if b.c > b.o else "R"
        bp, up, lp = shape(b, cfg.min_range)
        if not within(bp, body_b):
            continue
        variant = None
        if classic_on and within(lp, dom) and within(up, small):
            variant = "C"
        elif inverted_on and within(up, dom) and within(lp, small):
            variant = "I"
        if variant is None:
            continue
        a = act[(variant, colour)]
        if a == "NO":
            continue
        is_buy = a == "BUY"
        inv = variant == "I"
        rule = v(cfg.inverted_entry_rule if inv else cfg.entry_rule)
        off = float((cfg.inverted_entry_offset if inv else cfg.entry_offset) or 0.0)
        entry = entry_base(rule, b, nxt) + off
        if inv:
            sl = stop(is_buy, b, entry, v(cfg.inverted_sl_mode), float(cfg.inverted_sl_fixed_distance or 0),
                      v(cfg.inverted_buffer_mode), float(cfg.inverted_sl_buffer_pct or 0), float(cfg.inverted_sl_buffer_flat or 0))
        else:
            sl = stop(is_buy, b, entry, v(cfg.sl_mode), float(cfg.sl_fixed_distance or 0),
                      v(cfg.buffer_mode), float(cfg.sl_buffer_pct or 0), float(cfg.sl_buffer_flat or 0))
        out.append(finish(i, is_buy, entry, sl, rr, max_sl, cfg, rule))
    return out


def custom_context_ok(bars: List[Bar], i: int, n: int, cfg, is_buy: bool) -> bool:
    """Context tab → Custom, written from the spec (not the strategy code)."""
    if n <= 0:
        return True
    side = "buy" if is_buy else "sell"
    get = lambda k: getattr(cfg, f"{side}_ctx_{k}")
    src = str(get("price_source"))
    pick = {"open": lambda b: b.o, "high": lambda b: b.h, "low": lambda b: b.l, "close": lambda b: b.c,
            "hl2": lambda b: (b.h + b.l) / 2, "body_mid": lambda b: (b.o + b.c) / 2}[src]
    seq = [pick(bars[j]) for j in range(i - n, i)]
    if get("hammer_check"):
        if is_buy and min(seq) < bars[i].l:
            return False
        if not is_buy and max(seq) > bars[i].h:
            return False
    if get("chain"):
        wrong = [(seq[k] > seq[k - 1]) if is_buy else (seq[k] < seq[k - 1]) for k in range(1, n)]
        if sum(wrong) > int(get("max_violations")):
            return False
        last = min(int(get("last_k_strict")), len(wrong))
        if last and any(wrong[-last:]):
            return False
        need = float(get("min_net_move"))
        move = (seq[0] - seq[-1]) if is_buy else (seq[-1] - seq[0])
        if need > 0 and move < need - 1e-9:
            return False
    return True


def hwc_signals(bars: List[Bar], cfg, label: str, pullback_pct: float) -> List[Sig]:
    rr, max_sl = rr_and_max(cfg.timeframe_settings, label)
    n = int(cfg.lookback_candles)
    out = []

    def side_ok(i: int, is_buy: bool) -> bool:
        if not (cfg.enable_buy if is_buy else cfg.enable_sell):
            return False
        b = bars[i]
        r = cfg.buy_hammer_ratios if is_buy else cfg.sell_hammer_ratios
        need_wick = cfg.buy_require_wick if is_buy else cfg.sell_require_wick
        bp, up, lp = shape(b, cfg.min_range)
        if need_wick:
            dom, body_b, small = ratio_bands(r)
            if is_buy and not (b.c > b.o and within(bp, body_b) and within(lp, dom) and within(up, small)):
                return False
            if not is_buy and not (b.c < b.o and within(bp, body_b) and within(up, dom) and within(lp, small)):
                return False
        else:
            if i < 1:
                return False
            prev = bars[i - 1]
            if is_buy and not prev.c < prev.o:
                return False
            if not is_buy and not prev.c > prev.o:
                return False
            if bp > max(0.0, min(100.0, float(r.body_pct))):
                return False
        if is_buy and cfg.buy_min_lower_wick_enabled and lp < cfg.buy_min_lower_wick_pct:
            return False
        if not is_buy and cfg.sell_min_upper_wick_enabled and up < cfg.sell_min_upper_wick_pct:
            return False
        if str(getattr(cfg, "context_mode", "standard")).lower() == "custom":
            return custom_context_ok(bars, i, n, cfg, is_buy)
        for j in range(i - n, i):
            if is_buy and bars[j].c < b.l:
                return False
            if not is_buy and bars[j].c > b.h:
                return False
        return True

    for i in range(n, len(bars) - 1):
        for is_buy in (True, False):
            if not side_ok(i, is_buy):
                continue
            b, nxt = bars[i], bars[i + 1]
            if is_buy:
                rule, off = v(cfg.entry_rule), float(cfg.entry_offset or 0)
                base = entry_base(rule, b, nxt) + off
                sl = stop(True, b, base, v(cfg.sl_mode), float(cfg.sl_fixed_distance or 0),
                          v(cfg.buffer_mode), float(cfg.sl_buffer_pct or 0), float(cfg.sl_buffer_flat or 0))
            else:
                rule, off = v(cfg.inverted_entry_rule), float(cfg.inverted_entry_offset or 0)
                base = entry_base(rule, b, nxt) + off
                sl = stop(False, b, base, v(cfg.inverted_sl_mode), float(cfg.inverted_sl_fixed_distance or 0),
                          v(cfg.inverted_buffer_mode), float(cfg.inverted_sl_buffer_pct or 0), float(cfg.inverted_sl_buffer_flat or 0))
            entry, limit = base, False
            if pullback_pct > 0:
                shift = abs(base - sl) * min(100.0, pullback_pct) / 100.0
                entry = base - shift if is_buy else base + shift
                limit = True
            out.append(finish(i, is_buy, entry, sl, rr, max_sl, cfg, rule, base=base, limit=limit))
            break
    return out


def doji_signals(bars: List[Bar], cfg, label: str) -> List[Sig]:
    r = cfg.doji_ratios
    rr, max_sl = rr_and_max(cfg.timeframe_settings, label)
    style, mode = v(cfg.doji_style), v(cfg.doji_direction_mode)
    body_max = min(100.0, r.max_body_pct + r.max_body_tol)
    out = []
    for i in range(len(bars) - 1):
        b, nxt = bars[i], bars[i + 1]
        bp, up, lp = shape(b, cfg.min_range)
        if bp > body_max:
            continue
        dom_lo = max(0.0, r.dominant_wick_pct - r.dominant_wick_tol)
        small_hi = min(100.0, r.small_wick_pct + r.small_wick_tol)
        ok = {
            "ANY": True,
            "CLASSIC": up >= max(0.0, r.min_upper_wick_pct - r.min_wick_tol) and lp >= max(0.0, r.min_lower_wick_pct - r.min_wick_tol),
            "LONG_LEGGED": up >= dom_lo and lp >= dom_lo,
            "DRAGONFLY": lp >= dom_lo and up <= small_hi,
            "GRAVESTONE": up >= dom_lo and lp <= small_hi,
        }[style]
        if not ok:
            continue
        fb = v(cfg.fallback_direction) == "BUY"
        if mode == "FIXED_BUY":
            d = True
        elif mode == "FIXED_SELL":
            d = False
        elif mode == "CANDLE_COLOR":
            if b.c > b.o:
                if not cfg.allow_green_trades:
                    continue
                d = v(cfg.green_direction) == "BUY"
            elif b.c < b.o:
                if not cfg.allow_red_trades:
                    continue
                d = v(cfg.red_direction) == "BUY"
            else:
                d = fb
        elif mode == "NEXT_CANDLE_COLOR":
            d = True if nxt.c > nxt.o else (False if nxt.c < nxt.o else fb)
        else:
            diff = lp - up
            th = r.wick_bias_threshold_pct
            d = True if diff > th else (False if diff < -th else fb)
        rule = v(cfg.entry_rule)
        entry = entry_base(rule, b, nxt) + float(cfg.entry_offset or 0)
        sl = stop(d, b, entry, v(cfg.sl_mode), float(cfg.sl_fixed_distance or 0),
                  v(cfg.buffer_mode), float(cfg.sl_buffer_pct or 0), float(cfg.sl_buffer_flat or 0))
        out.append(finish(i, d, entry, sl, rr, max_sl, cfg, rule))
    return out


# ---------------------------------------------------------------------------- indicators

def day_vwap(bars: List[Bar]) -> List[float]:
    out, day, pv, vv = [], None, 0.0, 0.0
    for b in bars:
        if b.t.date() != day:
            day, pv, vv = b.t.date(), 0.0, 0.0
        w = b.vol if b.vol > 0 else 1.0
        pv += (b.h + b.l + b.c) / 3.0 * w
        vv += w
        out.append(pv / vv)
    import numpy as np  # same 8-decimal rounding as the app's VWAP line
    return [float(x) for x in np.round(np.array(out), 8)]


def wilder_rsi(bars: List[Bar], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(bars)
    if len(bars) <= period:
        return out

    def value(g, l):
        if g <= 0 and l <= 0:
            return 50.0
        return 100.0 if l <= 0 else (0.0 if g <= 0 else 100.0 - 100.0 / (1.0 + g / l))

    moves = [bars[k].c - bars[k - 1].c for k in range(1, len(bars))]
    g = sum(max(m, 0.0) for m in moves[:period]) / period
    l = sum(max(-m, 0.0) for m in moves[:period]) / period
    out[period] = value(g, l)
    for k in range(period + 1, len(bars)):
        m = moves[k - 1]
        g = (g * (period - 1) + max(m, 0.0)) / period
        l = (l * (period - 1) + max(-m, 0.0)) / period
        out[k] = value(g, l)
    return out


def indicator_filter(bars: List[Bar], sigs: List[Sig], stack) -> None:
    """VWAP (daily) and RSI gates on the signal candle's close; marks failing signals ignored."""
    use_vwap = stack.vwap.enabled and stack.vwap.apply_trade_filter
    use_rsi = stack.rsi.enabled and stack.rsi.apply_trade_filter
    if not (use_vwap or use_rsi):
        return
    vw = day_vwap(bars) if use_vwap else None
    rs = wilder_rsi(bars, max(2, min(500, int(stack.rsi.period)))) if use_rsi else None
    buy_above = max(0.0, min(100.0, float(stack.rsi.buy_above)))
    sell_below = max(0.0, min(100.0, float(stack.rsi.sell_below)))
    need_all = v(stack.combine_mode) == "ALL"
    for s in sigs:
        if s.ignored:
            continue
        c = bars[s.i].c
        results = []
        if use_vwap:
            results.append(c > vw[s.i] if s.is_buy else c < vw[s.i])
        if use_rsi:
            r = rs[s.i]
            results.append(r is not None and (r > buy_above if s.is_buy else r < sell_below))
        if not (all(results) if need_all else any(results)):
            s.ignored = True


# ---------------------------------------------------------------------------- simulation

def resolve_exit(bars: List[Bar], start: int, s: Sig, max_fwd: int, first_bar_prefill: bool,
                 first_bar_stop: bool = False):
    """First bar touching SL/TP. Opening past a level exits at the open (SL) or at TP (never more).

    first_bar_prefill: limit filled mid-bar — open predates the fill; a TP touch on that bar
      comes after the fill (TP first would have cancelled the limit), so TP alone is a win in
      every model; SL + TP on that bar: worst → SL, best → TP, candle bias by candle colour.
    first_bar_stop: stop filled mid-bar — open predates the fill, TP/SL on that bar count.
    """
    end = min(start + max_fwd, len(bars))
    if first_bar_prefill and start < end:
        b = bars[start]
        hit_sl = (b.l <= s.sl) if s.is_buy else (b.h >= s.sl)
        hit_tp = (b.h >= s.tp) if s.is_buy else (b.l <= s.tp)
        loss, win = ("LOSS", s.sl, b.t, 1), ("WIN", s.tp, b.t, 1)
        optimistic = win if hit_tp else (loss if hit_sl else None)
        pessimistic = loss if hit_sl else (win if hit_tp else None)
        bias_tp = (b.c > b.o) if s.is_buy else (b.c < b.o)
        first = {"worst_case": pessimistic, "best_case": optimistic,
                 "candle_bias": optimistic if bias_tp else pessimistic}
        rest = resolve_exit(bars, start + 1, s, max_fwd - 1, False)
        return {m: first[m] if first[m] is not None
                else (rest[m][:3] + (None if rest[m][3] is None else rest[m][3] + 1,))
                for m in MODELS}
    for k in range(start, end):
        b = bars[k]
        if not (first_bar_stop and k == start):
            if (b.o <= s.sl) if s.is_buy else (b.o >= s.sl):
                return {m: ("LOSS", b.o, b.t, k - start + 1) for m in MODELS}
            if (b.o >= s.tp) if s.is_buy else (b.o <= s.tp):
                return {m: ("WIN", s.tp, b.t, k - start + 1) for m in MODELS}
        hit_sl = (b.l <= s.sl) if s.is_buy else (b.h >= s.sl)
        hit_tp = (b.h >= s.tp) if s.is_buy else (b.l <= s.tp)
        if not (hit_sl or hit_tp):
            continue
        loss = ("LOSS", s.sl, b.t, k - start + 1)
        win = ("WIN", s.tp, b.t, k - start + 1)
        if hit_sl and hit_tp:
            bias_win = (b.c > b.o) if s.is_buy else (b.c < b.o)
            return {"worst_case": loss, "best_case": win, "candle_bias": win if bias_win else loss}
        return {m: (loss if hit_sl else win) for m in MODELS}
    return {m: ("STILL_OPEN", None, None, None) for m in MODELS}


def find_fill(bars: List[Bar], s: Sig, start: int, max_fwd: int):
    """
    Pullback limit: (index, fill_price, filled_mid_bar) or None if never filled,
    gapped past SL, or cancelled because TP traded before the limit filled.
    """
    for k in range(start, min(start + max(1, max_fwd), len(bars))):
        b = bars[k]
        if s.is_buy:
            if b.o <= s.sl and b.o < s.entry:
                return None
            if b.o >= s.tp:
                return None
            if b.o <= s.entry:
                return k, b.o, False
            if b.l <= s.entry:
                return k, s.entry, True
            if b.h >= s.tp:
                return None
        else:
            if b.o >= s.sl and b.o > s.entry:
                return None
            if b.o <= s.tp:
                return None
            if b.o >= s.entry:
                return k, b.o, False
            if b.h >= s.entry:
                return k, s.entry, True
            if b.l <= s.tp:
                return None
    return None


def find_resting_fill(bars: List[Bar], s: Sig, ref: float, start: int, max_fwd: int):
    """
    Entry priced away from the market (ref) when the order goes in.
    BUY below / SELL above ref = limit, BUY above / SELL below = stop (breakout).
    Returns (index, fill_price, "limit"|"stop", filled_mid_bar) or None.
    SELL is solved as a BUY on negated prices (high/low swap roles).
    """
    g = 1.0 if s.is_buy else -1.0
    px, sl, tp, r = s.entry * g, s.sl * g, s.tp * g, ref * g
    kind = "limit" if px < r else "stop"
    for k in range(start, min(start + max(1, max_fwd), len(bars))):
        b = bars[k]
        o = b.o * g
        up, down = (b.h, b.l) if s.is_buy else (-b.l, -b.h)
        if kind == "limit":
            if o <= sl and o < px:
                return None
            if o >= tp:
                return None
            if o <= px:
                return k, o * g, kind, False
            if down <= px:
                return k, px * g, kind, True
            if up >= tp:
                return None
        else:
            if o >= px:
                return None if o >= tp else (k, o * g, kind, False)
            if o <= sl:
                return None
            if up >= px:
                return k, px * g, kind, True
            if down <= sl:
                return None
    return None


def simulate(bars: List[Bar], sigs: List[Sig], bcfg, max_sl: Optional[float] = None) -> List[dict]:
    """
    Per-timeframe trades (before sizing): entry, SL/TP and outcome per exit model, overlap applied.
    max_sl (risk limit on): a resting fill whose gap open widens the SL distance past it is skipped.
    """
    rows = []
    for s in sigs:
        if s.ignored:
            continue
        e = s.i + 1
        entry, risk, prefill, stopfill = s.entry, s.risk, False, False
        ref, first = (bars[e].c, e + 1) if s.rule == "NEXT_CANDLE_CLOSE" else (bars[e].o, e)
        if s.limit:
            # The pullback limit is priced off the rule entry: for next-candle-close it
            # exists only after that candle closes.
            f = find_fill(bars, s, first, bcfg.max_forward_candles)
            if f is None:
                continue
            e, entry, prefill = f
            risk = (entry - s.sl) if s.is_buy else (s.sl - entry)
            start = e
        elif abs(s.entry - ref) > 1e-9:
            f = find_resting_fill(bars, s, ref, first, bcfg.max_forward_candles)
            if f is None:
                continue
            e, entry, kind, mid = f
            prefill, stopfill = mid and kind == "limit", mid and kind == "stop"
            risk = (entry - s.sl) if s.is_buy else (s.sl - entry)
            if max_sl is not None and risk > max_sl + 1e-9:
                continue
            start = e
        elif s.rule == "NEXT_CANDLE_CLOSE":
            start = e + 1
        else:
            start = e
        outs = resolve_exit(bars, start, Sig(s.i, s.is_buy, entry, s.sl, s.tp, risk, False, s.rule),
                            bcfg.max_forward_candles, prefill, stopfill)
        rows.append(dict(t=bars[e].t, sig_t=bars[s.i + 1].t, is_buy=s.is_buy, entry=entry, sl=s.sl, tp=s.tp, risk=risk, outs=outs,
                         at_close=start > e, from_open=abs(entry - bars[e].o), o=bars[e].o,
                         mid=bool(prefill or stopfill)))
    rows.sort(key=lambda r: r["sig_t"] if SIGNAL_ORDER else (r["t"], r["at_close"], r["from_open"]))
    last_t = bars[-1].t if bars else None
    for m in MODELS:
        busy_until, busy_px, busy_forever = None, None, False
        for r in rows:
            # A trade that exits during bar X is still open at X's open; only an
            # entry at X's close (next candle close) comes after that exit — or a
            # mid-bar fill whose path from X's open passes the exit price first.
            exited_first = (r["mid"] and busy_px is not None
                            and min(r["o"], r["entry"]) <= busy_px <= max(r["o"], r["entry"]))
            if not bcfg.allow_overlapping_trades and busy_until is not None and (
                r["t"] < busy_until
                or (r["t"] == busy_until and (busy_forever or (not r["at_close"] and not exited_first)))
            ):
                r.setdefault("skip", set()).add(m)
                continue
            oc, px, xt, _n = r["outs"][m]
            if not bcfg.allow_overlapping_trades:
                busy_px, busy_forever = px, False
                if xt is not None:
                    busy_until = xt
                elif oc == "STILL_OPEN":
                    busy_until, busy_forever = last_t, True
    return rows


def size_and_pnl(all_rows: List[Tuple[str, dict]], bcfg) -> None:
    """One account across timeframes, FIXED_UNITS / FIXED_RISK_USD / PERCENT_OF_EQUITY."""
    mode = v(bcfg.position_sizing_mode)
    for m in MODELS:
        events = []
        for idx, (tf, r) in enumerate(all_rows):
            # Bar-open entries, then exits inside the bar, then entries reached later in it.
            late = r["at_close"] or r["mid"]
            events.append((r["t"], 2 if late else 0, tf, idx))
            oc, _px, xt, _n = r["outs"][m]
            if m not in r.get("skip", ()) and oc in ("WIN", "LOSS"):
                events.append((xt, 3 if late and xt == r["t"] else 1, tf, idx))
        events.sort()
        eq = bcfg.starting_capital
        for _t, kind, _tf, idx in events:
            r = all_rows[idx][1]
            if kind in (0, 2):
                if m in r.get("skip", ()) or r["risk"] <= 0:
                    r.setdefault("size", {})[m] = 0.0
                    continue
                if mode == "FIXED_UNITS":
                    size = bcfg.position_size
                elif mode == "FIXED_RISK_USD":
                    size = bcfg.fixed_risk_usd / r["risk"]
                else:
                    if eq <= bcfg.equity_floor_usd or eq <= 0:
                        size = 0.0
                    else:
                        cap = bcfg.starting_capital * (bcfg.max_equity_multiple if bcfg.max_equity_multiple > 0 else 50.0)
                        size = min(eq, cap) * bcfg.risk_pct_of_equity / 100.0 / r["risk"]
                r.setdefault("size", {})[m] = size
            else:
                oc, px, _xt, _n = r["outs"][m]
                if r["size"][m] <= 0:
                    r.setdefault("pnl", {})[m] = 0.0
                    continue
                slip = bcfg.slippage_usd
                ein = r["entry"] + slip if r["is_buy"] else r["entry"] - slip
                eout = px - slip if r["is_buy"] else px + slip
                pnl = ((eout - ein) if r["is_buy"] else (ein - eout)) * r["size"][m] - bcfg.commission_per_trade
                r.setdefault("pnl", {})[m] = pnl
                eq += pnl


# ---------------------------------------------------------------------------- app side

def app_rows(bcfg):
    import backtest as bt
    ledger, _ignored = bt.run_full_backtest(copy.deepcopy(bcfg))
    out = []
    for t in ledger:
        s = t.signal
        row = dict(tf=t.timeframe_folder, t=t.entry_time, is_buy=s.direction.value == "BUY",
                   entry=float(s.entry_price), sl=float(s.stop_loss), tp=float(s.target), outs={}, pnl={}, skip=set())
        for em, (oc, px, xt, n) in t.outcomes.items():
            row["outs"][em.value] = (oc.value, px, xt, n)
            if oc.value == "SKIPPED_OVERLAP":
                row["skip"].add(em.value)
            row["pnl"][em.value] = t.pnl.get(em, 0.0)
        out.append(row)
    return out


def warmup_bars(stack) -> int:
    n = 1000
    if stack.rsi.enabled:
        n = max(n, 60 * int(stack.rsi.period))
    if stack.supertrend.enabled:
        n = max(n, 60 * int(stack.supertrend.atr_period))
    if stack.rolling_vwap.enabled:
        n = max(n, 1000 + int(stack.rolling_vwap.period))
    return n


def ref_rows(bcfg):
    import backtest as bt  # only for the folder → label map and data root resolution
    pt = bcfg.pattern_type
    all_rows: List[Tuple[str, dict]] = []
    for tf in bcfg.timeframes_to_test:
        label = bcfg.timeframe_folder_to_logic_label.get(tf) or {
            "1min": "1m", "3min": "3m", "5min": "5m", "10min": "10m",
            "15min": "15m", "30min": "30m", "1hour": "1h",
        }.get(tf, tf)
        root, sym = bt.resolve_symbol_data_root(bcfg.data_root, bcfg.symbol, preferred="spot")
        bars = read_bars(root, sym, tf, None, bcfg.end_date)
        start = bcfg.start_date
        if start is not None:
            # Spec: 1000 warm-up bars before start (60x the period for RSI / SuperTrend,
            # +period for rolling VWAP); signals before start are not trades.
            first = next((k for k, b in enumerate(bars) if b.t >= start), len(bars))
            bars = bars[max(0, first - warmup_bars(bcfg.indicator_stack)):]
        if sum(1 for b in bars if start is None or b.t >= start) < 3:
            continue
        cfg = bcfg.strategy_config
        if pt == "doji":
            sigs = doji_signals(bars, cfg, label)
        elif pt == "hammer_with_candles_35":
            raw = getattr(cfg, "entry_pullback_pct", None)
            pull = 35.0 if raw in (None, "") else max(0.0, min(100.0, float(raw)))
            sigs = hwc_signals(bars, cfg, label, pull)
        elif pt in ("hammer_with_candles", "hammer_context"):
            sigs = hwc_signals(bars, cfg, label, 0.0)
        else:
            sigs = hammer_signals(bars, cfg, label)
        if start is not None:
            sigs = [s for s in sigs if bars[s.i].t >= start]
        indicator_filter(bars, sigs, bcfg.indicator_stack)
        _rr, max_sl = rr_and_max(cfg.timeframe_settings, label)
        for r in simulate(bars, sigs, bcfg, max_sl if cfg.enable_risk_limit else None):
            r["tf"] = tf
            all_rows.append((tf, r))
    size_and_pnl(all_rows, bcfg)
    return [r for _tf, r in all_rows]


def compare(app: List[dict], ref: List[dict]) -> List[str]:
    key = lambda r: (r["tf"], r["t"], r["is_buy"])
    a = {key(r): r for r in app}
    b = {key(r): r for r in ref}
    problems = []
    for k in sorted(set(a) | set(b), key=lambda k: (k[1], k[0])):
        if k not in a:
            problems.append(f"missing in app: {k}")
            continue
        if k not in b:
            problems.append(f"extra in app (reference has no trade): {k}")
            continue
        x, y = a[k], b[k]
        for f in ("entry", "sl", "tp"):
            if abs(x[f] - y[f]) > EPS:
                problems.append(f"{k} {f}: app {x[f]} vs ref {y[f]}")
        for m in MODELS:
            if (m in x["skip"]) != (m in y.get("skip", set())):
                problems.append(f"{k} {m} overlap skip: app {m in x['skip']} vs ref {m in y.get('skip', set())}")
                continue
            if m in x["skip"]:
                continue
            ao, ro = x["outs"][m], y["outs"][m]
            if ao[0] != ro[0] or ao[2] != ro[2] or ao[3] != ro[3] or (
                ao[1] is not None and ro[1] is not None and abs(ao[1] - ro[1]) > EPS
            ):
                problems.append(f"{k} {m} outcome: app {ao} vs ref {ro}")
            ap, rp = x["pnl"].get(m, 0.0), y.get("pnl", {}).get(m, 0.0)
            if abs(ap - rp) > 1e-4 * max(1.0, abs(rp)):
                problems.append(f"{k} {m} pnl: app {ap:.4f} vs ref {rp:.4f}")
    return problems


# ---------------------------------------------------------------------------- configs

def dashboard_configs(preset_files: List[str]):
    """Real dashboard (offscreen) → exactly the configs a user's Run button builds."""
    from PySide6.QtWidgets import QApplication
    import dashboard

    dashboard.BacktestDashboard._restore_session_state = lambda self: None
    dashboard.BacktestDashboard._save_session_state = lambda self, force=False: None
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    out = []
    for pf in preset_files:
        with open(pf, encoding="utf-8") as f:
            data = json.load(f)
        w._apply_preset_snapshot(data)
        app.processEvents()
        strat = w._build_strategy_config()
        bcfg = w._build_backtest_config(strat)
        out.append((os.path.basename(pf), bcfg))
    return out


def variants(name: str, bcfg):
    """A few rule variants per pattern so every branch is exercised."""
    yield name, bcfg
    pt = bcfg.pattern_type
    s = bcfg.strategy_config

    def mk(tag, **changes):
        c = copy.deepcopy(bcfg)
        for k, val in changes.items():
            if k.startswith("bt_"):
                setattr(c, k[3:], val)
            else:
                setattr(c.strategy_config, k, val)
        return f"{name} [{tag}]", c

    import logic as lg
    yield mk("flat $1 buffer, fixed units",
             buffer_mode=lg.BufferMode.FLAT_AMOUNT, sl_buffer_flat=1.0,
             inverted_buffer_mode=lg.BufferMode.FLAT_AMOUNT, inverted_sl_buffer_flat=1.0,
             bt_position_sizing_mode=__import__("backtest").PositionSizingMode.FIXED_UNITS, bt_position_size=0.5)
    yield mk("fixed SL $4 from entry, % equity, costs",
             sl_mode=lg.StopLossMode.FIXED_FROM_ENTRY, sl_fixed_distance=4.0,
             inverted_sl_mode=lg.StopLossMode.FIXED_FROM_ENTRY, inverted_sl_fixed_distance=4.0,
             bt_position_sizing_mode=__import__("backtest").PositionSizingMode.PERCENT_OF_EQUITY,
             bt_risk_pct_of_equity=1.0, bt_slippage_usd=0.1, bt_commission_per_trade=3.0)
    yield mk("next candle close entry, overlap allowed",
             entry_rule=lg.EntryRule.NEXT_CANDLE_CLOSE, inverted_entry_rule=lg.EntryRule.NEXT_CANDLE_CLOSE,
             bt_allow_overlapping_trades=True)
    yield mk("risk limit off",
             enable_risk_limit=False)
    if pt.startswith("hammer_with_candles") or pt == "hammer_context":
        yield mk("lookback 0, wick off", lookback_candles=0, buy_require_wick=False, sell_require_wick=False)
        yield mk("min wick 40%", buy_min_lower_wick_enabled=True, buy_min_lower_wick_pct=40.0,
                 sell_min_upper_wick_enabled=True, sell_min_upper_wick_pct=40.0)
        yield mk("custom: close chain 1 wrong, net 3, hammer off", context_mode="custom", lookback_candles=5,
                 buy_ctx_hammer_check=False, buy_ctx_chain=True, buy_ctx_max_violations=1, buy_ctx_min_net_move=3.0,
                 sell_ctx_hammer_check=False, sell_ctx_chain=True, sell_ctx_max_violations=1, sell_ctx_min_net_move=3.0)
        yield mk("custom: high/low sources, strict chain + hammer", context_mode="custom", lookback_candles=3,
                 buy_ctx_price_source="low", buy_ctx_chain=True, sell_ctx_price_source="high", sell_ctx_chain=True)
        yield mk("custom: hl2/body_mid, last 2 strict, wick off", context_mode="custom", lookback_candles=6,
                 buy_require_wick=False, sell_require_wick=False,
                 buy_ctx_price_source="hl2", buy_ctx_chain=True, buy_ctx_max_violations=2, buy_ctx_last_k_strict=2,
                 sell_ctx_price_source="body_mid", sell_ctx_chain=True, sell_ctx_max_violations=2,
                 sell_ctx_last_k_strict=2, sell_ctx_hammer_check=False)
        yield mk("custom: open source, hammer check only", context_mode="custom", lookback_candles=4,
                 buy_ctx_price_source="open", sell_ctx_price_source="open")
    if pt == "hammer_with_candles_35":
        yield mk("pullback 60%", entry_pullback_pct=60.0)


def fuzz_configs(configs, count: int, seed: int, tfs: List[str]):
    """Random HWC / HWC35 configs: every strategy and backtest parameter drawn independently."""
    import random
    import backtest as bt
    import logic as lg

    rng = random.Random(seed)
    bases = [(n, c) for n, c in configs if c.pattern_type in ("hammer_with_candles", "hammer_with_candles_35")]
    rules = list(lg.EntryRule)
    buffers = list(lg.BufferMode)
    sizing = list(bt.PositionSizingMode)
    for k in range(count):
        name, base = bases[k % len(bases)]
        c = copy.deepcopy(base)
        s = c.strategy_config
        pick = rng.choice
        s.lookback_candles = rng.randint(0, 6)
        s.enable_buy, s.enable_sell = pick([(True, True), (True, False), (False, True)])
        s.buy_require_wick = pick([True, False])
        s.sell_require_wick = pick([True, False])
        s.buy_min_lower_wick_enabled = pick([True, False])
        s.sell_min_upper_wick_enabled = pick([True, False])
        s.buy_min_lower_wick_pct = pick([10.0, 35.0, 55.0])
        s.sell_min_upper_wick_pct = pick([10.0, 35.0, 55.0])
        for r in (s.buy_hammer_ratios, s.sell_hammer_ratios):
            r.body_pct = pick([5.0, 12.3, 25.0, 40.0])
            r.body_tol = pick([0.0, 5.0, 15.0])
        for pre in ("", "inverted_"):
            setattr(s, pre + "entry_rule", pick(rules))
            setattr(s, pre + "entry_offset", pick([0.0, 0.0, 0.5, -0.5, 2.0, -2.0]))
            setattr(s, pre + "sl_mode", pick([lg.StopLossMode.CANDLE_EXTREME] * 3 + [lg.StopLossMode.FIXED_FROM_ENTRY]))
            setattr(s, pre + "sl_fixed_distance", pick([2.0, 5.0, 10.0]))
            setattr(s, pre + "buffer_mode", pick(buffers))
            setattr(s, pre + "sl_buffer_pct", pick([0.0, 5.0, 20.0]))
            setattr(s, pre + "sl_buffer_flat", pick([0.0, 2.0, 10.0]))
        s.entry_pullback_pct = pick([0.0, 10.0, 35.0, 45.0, 60.0, 100.0])
        s.context_mode = pick(["standard", "custom"])
        for side in ("buy", "sell"):
            setattr(s, f"{side}_ctx_price_source", pick(["close", "open", "high", "low", "hl2", "body_mid"]))
            setattr(s, f"{side}_ctx_hammer_check", pick([True, False]))
            setattr(s, f"{side}_ctx_chain", pick([True, False]))
            setattr(s, f"{side}_ctx_max_violations", pick([0, 1, 2]))
            setattr(s, f"{side}_ctx_last_k_strict", pick([0, 0, 1, 3, 9]))
            setattr(s, f"{side}_ctx_min_net_move", pick([0.0, 0.0, 0.5, 2.0, 5.0]))
        s.enable_risk_limit = pick([True, True, False])
        s.reject_zero_or_negative_risk = pick([True, True, False])
        for lbl, ts in list(s.timeframe_settings.items()):
            s.timeframe_settings[lbl] = type(ts)(**{**ts.__dict__,
                                                     "rr_multiple": pick([1.0, 1.5, 2.7, 4.0]),
                                                     "max_sl_usd": pick([5.0, 12.0, 50.0])})
        c.allow_overlapping_trades = pick([False, False, False, True])
        c.position_sizing_mode = pick(sizing)
        c.position_size = pick([0.5, 1.0, 100.0])
        c.fixed_risk_usd = pick([50.0, 100.0])
        c.risk_pct_of_equity = pick([0.5, 1.0, 2.0])
        c.slippage_usd = pick([0.0, 0.0, 0.1])
        c.commission_per_trade = pick([0.0, 0.0, 3.0])
        c.max_forward_candles = pick([5000, 5000, 60])
        c.timeframes_to_test = rng.sample(tfs, rng.randint(1, len(tfs)))
        st = type(c.indicator_stack)()
        st.combine_mode = pick(list(type(st.combine_mode)))
        st.vwap.enabled = pick([True, False])
        st.rsi.enabled = pick([True, False])
        st.rsi.period = pick([7, 14])
        st.rsi.buy_above = pick([45.0, 50.0])
        st.rsi.sell_below = pick([55.0, 60.0])
        c.indicator_stack = st
        tag = (f"fuzz#{k} rule={v(s.entry_rule)[:10]}/{v(s.inverted_entry_rule)[:10]} "
               f"buf={v(s.buffer_mode)[:8]} pull={s.entry_pullback_pct:g} lb={s.lookback_candles} "
               f"ctx={s.context_mode[:3]} "
               f"ovl={int(c.allow_overlapping_trades)} {v(c.position_sizing_mode)[:10]} "
               f"ind={'V' * st.vwap.enabled}{'R' * st.rsi.enabled}{v(st.combine_mode)[:3]}")
        yield f"{name} [{tag}]", c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-01-01")
    ap.add_argument("--end", default="2026-07-02")
    ap.add_argument("--tfs", nargs="+", default=["5min", "15min", "1hour"])
    ap.add_argument("--presets", nargs="*", default=None)
    ap.add_argument("--fuzz", type=int, default=0, help="run N random HWC/HWC35 configs instead of the preset variants")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--data-root", default=None, help="candle folder to use instead of the preset's (e.g. data/primary)")
    args = ap.parse_args()
    presets = args.presets or sorted(glob.glob(os.path.join(ROOT, "presets", "*.json")))

    configs = dashboard_configs(presets)
    if args.fuzz:
        return run_all([(n, c, True) for n, c in fuzz_configs(configs, args.fuzz, args.seed, list(args.tfs))], args)
    extra = []
    for name, c in configs:
        if c.pattern_type == "hammer":
            d = copy.deepcopy(c)
            import doji_logic
            d.pattern_type = "doji"
            d.strategy_config = doji_logic.DojiStrategyConfig()
            extra.append(("Doji (defaults)", d))
            for mode in ("CANDLE_COLOR", "FIXED_SELL", "NEXT_CANDLE_COLOR"):
                e = copy.deepcopy(d)
                e.strategy_config.doji_direction_mode = doji_logic.DojiDirectionMode(mode)
                e.strategy_config.doji_style = doji_logic.DojiStyle.DRAGONFLY if mode == "FIXED_SELL" else doji_logic.DojiStyle.ANY
                extra.append((f"Doji {mode}", e))
    jobs = [(vname, bcfg, False) for name, base in configs + extra for vname, bcfg in variants(name, base)]
    return run_all(jobs, args)


def run_all(jobs, args) -> int:
    import contextlib
    import io

    total_bad = 0
    for vname, bcfg, fuzzed in jobs:
        bcfg.start_date = datetime.strptime(args.start, "%Y-%m-%d")
        bcfg.end_date = datetime.strptime(args.end, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999999,
        )
        if not fuzzed:
            bcfg.timeframes_to_test = list(args.tfs)
            bcfg.indicator_stack = type(bcfg.indicator_stack)()
        bcfg.sessions_enabled = ["Asian", "London", "US"]
        bcfg.ist_time_filter_enabled = False
        if getattr(args, "data_root", None):
            bcfg.data_root = os.path.abspath(args.data_root)
        with contextlib.redirect_stdout(io.StringIO()):
            app = app_rows(bcfg)
        ref = ref_rows(bcfg)
        probs = compare(app, ref)
        taken = sum(1 for r in app if "worst_case" not in r["skip"])
        status = "OK " if not probs else "BAD"
        print(f"{status} {vname:70} trades={len(app):5} (taken worst={taken}) diffs={len(probs)}", flush=True)
        for p in probs[:8]:
            print("     ", p)
        total_bad += len(probs)
    print("\nALL MATCH" if total_bad == 0 else f"\n{total_bad} differences")
    return 1 if total_bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
