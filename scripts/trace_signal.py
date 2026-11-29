"""
Trace one candle through every backtest stage, with the real app code.

  python3.11 scripts/trace_signal.py --preset my_preset.json --tf 15min --ts "2026-09-16 04:45"
  python3.11 scripts/trace_signal.py --pattern hwc --tf 15min --ts "2026-06-10 04:45" \
      --set buy_require_wick=false sell_require_wick=false --rsi 7 47 53 --rolling-vwap 20

Stages, in the engine's order (backtest.simulate_timeframe_outcomes):
  0 data            the candle is in the loaded CSV data (and has a next bar to enter on)
  1 pattern         the pattern's own detection rules (shape, colour, context) — values shown
  2 start date      signal candle >= Start Date
  3 risk / max SL   zero-risk / max-SL / direction-disabled checks inside the pattern builder
  4 indicators      RSI / VWAP / rolling VWAP / SuperTrend values on the signal candle
  5 session / IST   session and IST window of the entry bar
  6 entry fill      the entry price trades; a gap fill still inside max SL
  7 overlap         per exit model; the blocking trade when skipped
  8 ledger          the row that reaches the trade list

The config is built by the real dashboard from the preset (exactly what Run builds).
Then the whole timeframe is run once through backtest.simulate_timeframe_outcomes with
every stage's input/output recorded, and every detected signal must end in exactly one
place: a trade row, a SKIPPED_OVERLAP row, or ignored with a reason. Anything else is
printed as ABSENT (a silent drop) and the exit code is 1.

--stage-csv PATH writes every signal dropped at the traced signal's stage (whole dataset).
--table PATH (.md or .csv) writes one row per detected signal with every check and its numbers;
--table-from DATE limits the rows (the run still starts at --start, so overlap state is real).
"""
import argparse
import collections
import contextlib
import copy
import csv
import io
import json
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

EXAMPLE_PRESETS = {
    "hammer": "preset_example_hammer_green_buy_red_sell.json",
    "hwc": "preset_example_hammer_with_candles.json",
    "hwc35": "preset_example_hammer_with_candle_35.json",
    "doji": "preset_example_hammer_green_buy_red_sell.json",
}
STAGES = ["pattern", "start date", "risk / max SL", "indicators", "session / IST",
          "entry fill", "overlap", "ledger"]


# ---------------------------------------------------------------------------- config
def build_config(args):
    from PySide6.QtWidgets import QApplication
    import dashboard

    dashboard.BacktestDashboard._restore_session_state = lambda self: None
    dashboard.BacktestDashboard._save_session_state = lambda self, force=False: None
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    app.processEvents()
    preset = args.preset or os.path.join(ROOT, "presets", EXAMPLE_PRESETS[args.pattern or "hammer"])
    with open(preset, encoding="utf-8") as f:
        w._apply_preset_snapshot(json.load(f))
    app.processEvents()
    bcfg = w._build_backtest_config(w._build_strategy_config())
    bcfg = copy.deepcopy(bcfg)

    if args.pattern == "doji" and bcfg.pattern_type != "doji":
        import doji_logic
        bcfg.pattern_type = "doji"
        bcfg.strategy_config = doji_logic.DojiStrategyConfig()
    for item in args.set or []:
        k, _, v = item.partition("=")
        cur = getattr(bcfg.strategy_config, k)
        if isinstance(cur, bool):
            val = v.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(cur, int):
            val = int(v)
        elif isinstance(cur, float):
            val = float(v)
        else:
            val = type(cur)(v) if cur is not None else v
        setattr(bcfg.strategy_config, k, val)
    st = bcfg.indicator_stack
    if args.no_indicators:
        bcfg.indicator_stack = st = type(st)()
    if args.rsi:
        st.rsi.enabled = True
        st.rsi.period = int(args.rsi[0])
        st.rsi.buy_above = float(args.rsi[1])
        st.rsi.sell_below = float(args.rsi[2])
    if args.rolling_vwap:
        st.rolling_vwap.enabled = True
        st.rolling_vwap.period = int(args.rolling_vwap)
    if args.vwap:
        st.vwap.enabled = True
    if args.overlap is not None:
        bcfg.allow_overlapping_trades = args.overlap == "on"
    if args.sessions:
        bcfg.sessions_enabled = list(args.sessions)
    if args.data_root:
        bcfg.data_root = os.path.abspath(args.data_root)
    elif not os.path.isabs(bcfg.data_root):
        bcfg.data_root = os.path.join(ROOT, bcfg.data_root)
    if args.symbol:
        bcfg.symbol = args.symbol
    bcfg.start_date = datetime.strptime(args.start, "%Y-%m-%d") if args.start else None
    bcfg.end_date = (datetime.strptime(args.end, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
                     if args.end else None)
    bcfg.timeframes_to_test = [args.tf]
    return bcfg, preset


def tf_label(bt, bcfg, tf):
    lab = bcfg.timeframe_folder_to_logic_label.get(tf)
    if lab:
        return lab
    from candle_resample import logic_label_for_folder
    return logic_label_for_folder(tf)


# ---------------------------------------------------------------------------- stage 1: pattern
def fmt_c(c):
    colour = "GREEN" if c.is_green else ("RED" if c.is_red else "DOJI")
    return (f"{c.timestamp:%Y-%m-%d %H:%M} O={c.open:.2f} H={c.high:.2f} L={c.low:.2f} "
            f"C={c.close:.2f} {colour}")


def pct(part, rng):
    return part / rng * 100.0 if rng > 1e-12 else 0.0


def hammer_rules(candle, cfg):
    """Every Hammer shape rule for one candle: [(rule, ok, detail)] + direction."""
    import logic
    rng = candle.range_
    b, u, lw = pct(candle.body, rng), pct(candle.upper_wick, rng), pct(candle.lower_wick, rng)
    blo, bhi = cfg.hammer_ratios.body_bounds()
    dlo, dhi = cfg.hammer_ratios.dominant_wick_bounds()
    slo, shi = cfg.hammer_ratios.small_wick_bounds()
    side = str(getattr(cfg.hammer_wick_side, "value", cfg.hammer_wick_side))
    rows = [
        ("range above min_range", rng > cfg.min_range, f"range {rng:.2f} (min {cfg.min_range:g})"),
        ("body % in band", blo <= b <= bhi, f"body {b:.1f}% need {blo:g}–{bhi:g}%"),
    ]
    classic = dlo <= lw <= dhi and slo <= u <= shi
    inverted = dlo <= u <= dhi and slo <= lw <= shi
    if side in ("LOWER", "EITHER"):
        rows.append(("classic: lower wick dominant + upper wick small", classic,
                     f"lower {lw:.1f}% need {dlo:g}–{dhi:g}% | upper {u:.1f}% need {slo:g}–{shi:g}%"))
    if side in ("UPPER", "EITHER"):
        rows.append(("inverted: upper wick dominant + lower wick small", inverted,
                     f"upper {u:.1f}% need {dlo:g}–{dhi:g}% | lower {lw:.1f}% need {slo:g}–{shi:g}%"))
    hr = logic.check_hammer(candle, cfg)
    colour = hr.color.value if hasattr(hr.color, "value") else str(hr.color)
    if hr.hammer_variant is not None:
        act = logic.hammer_trade_action(cfg, hr.hammer_variant, hr.color)
        rows.append(("colour → direction matrix gives BUY/SELL", hr.direction is not None,
                     f"{hr.hammer_variant.value} {colour} → {getattr(act, 'value', act)}"))
    elif candle.is_green is False and candle.is_red is False:
        rows.append(("candle has a colour", bool(cfg.allow_doji_signals), "open == close"))
    return rows, hr.direction


def context_rules(candles, i, cfg, is_buy):
    """Hammer-with-candles BUY or SELL rules for candle i: [(rule, ok, detail)]."""
    from strategy import hammer_context_core as hcc
    import logic
    sig = candles[i]
    name = "BUY" if is_buy else "SELL"
    rows = [(f"{name} enabled", cfg.enable_buy if is_buy else cfg.enable_sell, "")]
    lb = cfg.lookback_candles
    rows.append((f"{lb} candles before the signal bar", i >= lb, f"bar index {i}"))
    need_wick = cfg.buy_require_wick if is_buy else cfg.sell_require_wick
    ratios = cfg.buy_hammer_ratios if is_buy else cfg.sell_hammer_ratios
    if not need_wick:
        prev = candles[i - 1] if i >= 1 else None
        want = "RED" if is_buy else "GREEN"
        got = "none" if prev is None else ("RED" if prev.is_red else ("GREEN" if prev.is_green else "DOJI"))
        rows.append((f"wick off: previous candle {want} (sets direction {name})", got == want,
                     f"previous {fmt_c(prev) if prev else '—'}"))
        body = hcc.body_pct_of_candle(sig, cfg.min_range)
        cap = hcc.body_only_max_pct(ratios)
        rows.append(("wick off: body % ≤ Body % cap", body <= cap, f"body {body:.1f}% cap {cap:g}%"))
    else:
        shape_cfg = cfg.to_buy_shape_config() if is_buy else cfg.to_sell_shape_config()
        srows, d = hammer_rules(sig, shape_cfg)
        want = logic.TradeDirection.BUY if is_buy else logic.TradeDirection.SELL
        rows += [(f"wick on: {r}", ok, det) for r, ok, det in srows]
        rows.append((f"wick on: shape gives {name}", d == want, f"direction {getattr(d, 'value', d)}"))
    ok, msg = hcc.min_wick_ok(cfg, sig, is_buy)
    en = cfg.buy_min_lower_wick_enabled if is_buy else cfg.sell_min_upper_wick_enabled
    rows.append(("min wick %", ok, msg or ("off" if not en else "ok")))
    level = sig.low if is_buy else sig.high
    if str(getattr(cfg, "context_mode", "standard")).lower() == "custom":
        return rows + custom_context_rows(candles, i, cfg, is_buy)
    bad = []
    for j in range(max(0, i - lb), i):
        c = candles[j]
        if (c.close < level) if is_buy else (c.close > level):
            bad.append(f"{c.timestamp:%H:%M} close {c.close:.2f}")
    closes = ", ".join(f"{candles[j].timestamp:%H:%M}={candles[j].close:.2f}" for j in range(max(0, i - lb), i))
    rows.append((f"every prior close {'≥ hammer low' if is_buy else '≤ hammer high'} {level:.2f}",
                 not bad, f"closes {closes}" + (f" | FAIL: {'; '.join(bad)}" if bad else "")))
    return rows


def custom_context_rows(candles, i, cfg, is_buy):
    """Context tab → Custom, re-checked here from the written rule (not the strategy code)."""
    side = "buy" if is_buy else "sell"
    get = lambda k: getattr(cfg, f"{side}_ctx_{k}")
    src = str(get("price_source"))
    n = min(int(cfg.lookback_candles), i)
    if n <= 0:
        return [("custom: no prior candles (lookback 0)", True, "")]
    price = {"open": lambda c: c.open, "high": lambda c: c.high, "low": lambda c: c.low,
             "close": lambda c: c.close, "hl2": lambda c: (c.high + c.low) / 2,
             "body_mid": lambda c: (c.open + c.close) / 2}[src]
    seq = [(j - i, price(candles[j])) for j in range(i - n, i)]
    listing = ", ".join(f"{o}={p:.2f}" for o, p in seq)
    rows = []
    sig = candles[i]
    if get("hammer_check"):
        level = sig.low if is_buy else sig.high
        bad = [f"{o} {p:.2f}" for o, p in seq if (p < level if is_buy else p > level)]
        rows.append((f"custom: every {src} {'≥ hammer low' if is_buy else '≤ hammer high'} {level:.2f}",
                     not bad, f"{src} {listing}" + (f" | FAIL: {'; '.join(bad)}" if bad else "")))
    else:
        rows.append(("custom: hammer low/high check", True, "off"))
    if get("chain"):
        wrong = []
        for (oa, pa), (ob, pb) in zip(seq, seq[1:]):
            if (pb > pa) if is_buy else (pb < pa):
                wrong.append(f"{oa}→{ob} {pa:.2f}→{pb:.2f}")
        allowed = int(get("max_violations"))
        trend = "lower and lower" if is_buy else "higher and higher"
        rows.append((f"custom: {src} {trend}, wrong-way steps ≤ {allowed}", len(wrong) <= allowed,
                     f"{len(wrong)} wrong: {', '.join(wrong) or 'none'} | {src} {listing}"))
        k = min(int(get("last_k_strict")), n - 1)
        if k:
            tail = [w for w in wrong if int(w.split("→")[1].split()[0]) > -1 - k]
            rows.append((f"custom: last {k} step(s) strict", not tail, ", ".join(tail) or "ok"))
        need = float(get("min_net_move"))
        if need > 0:
            move = (seq[0][1] - seq[-1][1]) if is_buy else (seq[-1][1] - seq[0][1])
            rows.append((f"custom: net move ≥ {need:g}", move >= need - 1e-9,
                         f"{seq[0][0]}→{seq[-1][0]} move {move:.2f}"))
    else:
        rows.append(("custom: chain", True, "off"))
    return rows


def pattern_stage(bt, bcfg, candles, i):
    """Print the pattern's detection rules on candle i. Returns a short fail category."""
    import hammer_context_logic
    from strategy import hammer_with_candles_35_logic as hwc35_logic
    from strategy import hammer_with_candles_logic as hwc_logic
    import doji_logic

    pt = bcfg.pattern_type
    if pt == "doji":
        r = doji_logic.check_doji(candles[i], bcfg.strategy_config)
        print(f"      check_doji: {r}")
        return None
    if hammer_context_logic.is_context_pattern_type(pt):
        mod = hwc35_logic if hwc35_logic.is_pattern_type(pt) else hwc_logic
        cfg = mod.prepare_config(bcfg.strategy_config)
        fails = {}
        for is_buy in (True, False):
            name = "BUY" if is_buy else "SELL"
            rows = context_rules(candles, i, cfg, is_buy)
            fn = hammer_context_logic.detect_buy_setup if is_buy else hammer_context_logic.detect_sell_setup
            reason = fn(candles, i, cfg)
            print(f"      {name} setup — engine says: {'VALID' if reason is None else 'rejected: ' + reason}")
            for rule, ok, det in rows:
                print(f"        {'PASS' if ok else 'FAIL'}  {rule:58} {det}")
            fails[name] = reason
            if is_buy and reason is None:
                print("      (BUY valid → the engine does not test SELL on this candle)")
                break
        return fails
    cfg = bcfg.strategy_config
    rows, d = hammer_rules(candles[i], cfg)
    for rule, ok, det in rows:
        print(f"        {'PASS' if ok else 'FAIL'}  {rule:58} {det}")
    print(f"      check_hammer direction: {getattr(d, 'value', d)}")
    return {"any": None if d is not None else "; ".join(r for r, ok, _ in rows if not ok)}


def category(text):
    return re.sub(r"-?\d+(\.\d+)?", "#", text or "")


_DIRECTION_REASONS = ("Previous candle", "Not a", "Not classic", "Not inverted", "BUY setup disabled",
                      "SELL setup disabled")


def decisive(buy_reason, sell_reason):
    """The rejection that decided a Hammer-with-candles candle: the side whose colour / shape
    matched (its later rule failed); ('—', ...) when neither side matched at all."""
    b_dir = buy_reason is None or buy_reason.startswith(_DIRECTION_REASONS)
    s_dir = sell_reason is None or sell_reason.startswith(_DIRECTION_REASONS)
    if not b_dir:
        return "BUY", buy_reason
    if not s_dir:
        return "SELL", sell_reason
    return "—", f"no BUY/SELL colour or shape match (BUY: {buy_reason} | SELL: {sell_reason})"


# ---------------------------------------------------------------------------- instrumented run
class Recorder:
    def __init__(self):
        self.raw = None          # pattern builder output
        self.pre_ind = None      # after the start-date filter (indicator input)
        self.post_ind = None
        self.pre_sess = None
        self.post_sess = None
        self.df = None
        self.depth = 0


def snap(sigs):
    return [(key(s), bool(s.ignored), s.ignore_reason or "", s) for s in sigs]


def key(s):
    return (s.hammer_candle.timestamp, s.direction.value if s.direction else "")


@contextlib.contextmanager
def instrument(bt, rec):
    import logic
    import doji_logic
    import sessions
    from strategy import hammer_with_candles_35_logic as hwc35_logic
    from strategy import hammer_with_candles_logic as hwc_logic

    saved = []

    def patch(obj, name, fn):
        saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, fn)

    for mod in (logic, doji_logic, hwc_logic, hwc35_logic):
        orig = mod.run_strategy

        def wrapped(*a, _orig=orig, **k):
            rec.depth += 1
            try:
                out = _orig(*a, **k)
            finally:
                rec.depth -= 1
            if rec.depth == 0:
                rec.raw = snap(out)
            return out
        patch(mod, "run_strategy", wrapped)

    orig_ind = bt.apply_indicator_filters

    def ind(signals, df, stack):
        rec.pre_ind, rec.df = snap(signals), df
        out = orig_ind(signals, df, stack)
        rec.post_ind = snap(out)
        return out
    patch(bt, "apply_indicator_filters", ind)

    orig_sess = sessions.apply_session_and_time_filters

    def sess(signals, **kw):
        rec.pre_sess = snap(signals)
        out = orig_sess(signals, **kw)
        rec.post_sess = snap(signals)
        return out
    patch(sessions, "apply_session_and_time_filters", sess)
    try:
        yield
    finally:
        for obj, name, fn in reversed(saved):
            setattr(obj, name, fn)


def run_instrumented(bt, bcfg, tf):
    rec = Recorder()
    buf = io.StringIO()
    with instrument(bt, rec), contextlib.redirect_stdout(buf):
        filtered, ignored = bt.simulate_timeframe_outcomes(tf, copy.deepcopy(bcfg))
    return rec, filtered, ignored, buf.getvalue()


def classify(bt, bcfg, rec, filtered, ignored):
    """Where every detected signal (signal candle >= start) ended up."""
    start = bcfg.start_date
    in_range = [r for r in rec.raw if start is None or r[0][0] >= start]
    after_start = {r[0] for r in (rec.pre_ind if rec.pre_ind is not None else rec.pre_sess)}
    post_ind = {r[0]: r for r in (rec.post_ind or [])}
    post_sess = {r[0]: r for r in rec.post_sess}
    ign_ids = {id(s): s for s in ignored}
    rows = {m: {} for m in bt.ALL_EXIT_MODELS}
    for m, lst in filtered.items():
        for sig, outcome, px, t, bars in lst:
            rows[m][id(sig)] = (sig, outcome, px, t, bars)
    W = bt.ExitModel.WORST_CASE

    dup = [k for k, n in collections.Counter(r[0] for r in in_range).items() if n > 1]
    out = {}
    for k, ign0, reason0, s0 in in_range:
        if k not in after_start:
            out[k] = ("start date", f"signal candle before {start}", None)
        elif ign0:
            out[k] = ("risk / max SL", reason0, None)
        elif k in post_ind and post_ind[k][1]:
            out[k] = ("indicators", post_ind[k][2], None)
        elif post_sess[k][1]:
            out[k] = ("session / IST", post_sess[k][2], None)
        else:
            s = post_sess[k][3]
            if id(s) in ign_ids:
                out[k] = ("entry fill", s.ignore_reason or "", s)
            elif id(s) in rows[W]:
                oc = rows[W][id(s)][1]
                if oc == bt.TradeOutcome.SKIPPED_OVERLAP:
                    out[k] = ("overlap", "SKIPPED_OVERLAP (worst_case)", s)
                else:
                    out[k] = ("ledger", oc.value, s)
            else:
                out[k] = ("ABSENT", "not a trade, not skipped, not ignored", s)
    return out, rows, dup


# ---------------------------------------------------------------------------- report
def indicator_values(bcfg, df, sig):
    from indicators import filter as fl
    stack = bcfg.indicator_stack
    _, _, close, _, ts, st_line, st_dir, vwap, rvwap, rsi = fl._compute_indicator_arrays(df, stack)
    idx = fl._index_for_timestamp(ts, sig.hammer_candle.timestamp, fl._build_timestamp_index(ts))
    if idx is None:
        return [("bar found in price history", False, "timestamp mismatch")]
    rows = []
    c = float(close[idx])
    names = [n for n, ind in (("SuperTrend", stack.supertrend), ("VWAP", stack.vwap),
                              ("Rolling VWAP", stack.rolling_vwap), ("RSI", stack.rsi), ("MACD", stack.macd),
                              ("ADX", stack.adx), ("Stochastic", stack.stochastic), ("EMA", stack.ema))
             if ind.enabled and ind.apply_trade_filter]
    checks = fl._indicator_checks_at_index(sig.direction, idx, close, st_line, st_dir,
                                           vwap, rvwap, rsi, stack, macd=fl._compute_macd_arrays(df, stack),
                                           adx=fl._compute_adx_arrays(df, stack),
                                           stochastic=fl._compute_stochastic_arrays(df, stack), ema=fl._compute_ema_arrays(df, stack))
    for name, (ok, reason) in zip(names, checks):
        rows.append((name, ok, f"{name}: {reason or 'passes'}"))
    ok_all, why = fl._combine_checks(stack, checks)
    rows.append(("combined", ok_all, f"combine mode {getattr(stack.combine_mode, 'value', stack.combine_mode)}"
                 + (f" → {why}" if not ok_all else "")))
    vals = [f"close={c:.2f}"]
    if stack.ema.enabled:
        first, slow = fl._compute_ema_arrays(df, stack)
        vals.append(f"EMA={first[idx]:.5f}" + (f", slow={slow[idx]:.5f}" if slow is not None else "")
                    + f"; {stack.ema.rule}")
    if stack.stochastic.enabled:
        k, d = fl._compute_stochastic_arrays(df, stack)
        vals.append(f"Stochastic K={k[idx]:.2f}, D={d[idx]:.2f}; {stack.stochastic.rule}")
    if stack.rsi.enabled:
        vals.append(f"RSI{stack.rsi.period}={rsi[idx]:.2f} (BUY needs > {stack.rsi.buy_above:g}, "
                    f"SELL needs < {stack.rsi.sell_below:g})")
    if stack.vwap.enabled:
        vals.append(f"VWAP={vwap[idx]:.2f}")
    if stack.rolling_vwap.enabled:
        vals.append(f"RollingVWAP{stack.rolling_vwap.period}={rvwap[idx]:.2f}")
    if stack.supertrend.enabled:
        vals.append(f"SuperTrend={st_line[idx]:.2f} dir={int(st_dir[idx])}")
    rows.insert(0, ("values on the signal candle", True, " | ".join(vals)))
    return rows


def blocking_trade(bt, rows_m, sig):
    ets = sig.entry_candle.timestamp
    best = None
    for s, oc, px, t, bars in rows_m.values():
        if s is sig or oc == bt.TradeOutcome.SKIPPED_OVERLAP:
            continue
        if s.entry_candle.timestamp <= ets and (t is None or t >= ets):
            if best is None or s.entry_candle.timestamp > best[0].entry_candle.timestamp:
                best = (s, oc, px, t)
    return best


def trace(bt, bcfg, tf, ts, direction, candles, rec, filtered, ignored, verdicts, rows):
    import sessions
    import logic
    label = tf_label(bt, bcfg, tf)
    idx = {c.timestamp: i for i, c in enumerate(candles)}
    print(f"\n== TRACE {tf} {ts:%Y-%m-%d %H:%M} pattern={bcfg.pattern_type} direction={direction or 'any'}")

    # 0 data
    i = idx.get(ts)
    if i is None:
        near = [c.timestamp for c in candles if abs((c.timestamp - ts).total_seconds()) <= 3600]
        print(f"  0 data            FAIL  no candle at {ts} in the loaded data "
              f"({candles[0].timestamp} .. {candles[-1].timestamp}); bars within 1h: "
              f"{[f'{t:%H:%M}' for t in near]}")
        return "data"
    nxt = candles[i + 1] if i + 1 < len(candles) else None
    print(f"  0 data            {'PASS' if nxt else 'FAIL'}  signal {fmt_c(candles[i])}")
    print(f"                          prev   {fmt_c(candles[i - 1]) if i else '—'}")
    print(f"                          next   {fmt_c(nxt) if nxt else '— (last bar: no entry bar, never scanned)'}")
    if nxt is None:
        return "data"

    # 1 pattern
    sigs = [r for r in rec.raw if r[0][0] == ts and (not direction or r[0][1] == direction)]
    print(f"  1 pattern         {'PASS' if sigs else 'FAIL'}  "
          f"{len(sigs)} signal(s) built on this candle by the pattern's run_strategy")
    fails = pattern_stage(bt, bcfg, candles, i)
    if not sigs:
        return ("pattern", fails)

    for k, ign0, reason0, s0 in sigs:
        v_stage, v_reason, s = verdicts[k]
        print(f"\n  signal {k[1]} {s0.pattern_variant or ''}: entry {s0.entry_price:.2f} "
              f"SL {s0.stop_loss:.2f} TP {s0.target:.2f} risk {s0.risk:.2f} (entry bar "
              f"{s0.entry_candle.timestamp:%H:%M})")
        stop = STAGES.index(v_stage) if v_stage in STAGES else len(STAGES)

        def line(n, name, ok, detail):
            print(f"  {n} {name:16} {'PASS' if ok else 'FAIL'}  {detail}")

        st = bcfg.start_date
        line(2, "start date", stop > 1, f"signal {ts} vs start {st}")
        if stop <= 1:
            continue
        tfs = logic.resolve_timeframe_setting(getattr(bcfg.strategy_config, "timeframe_settings", None), label)
        risk_on = getattr(bcfg.strategy_config, "enable_risk_limit", False)
        line(3, "risk / max SL", stop > 2,
             f"risk {s0.risk:.2f} vs max SL {tfs.max_sl_usd:g} ({'on' if risk_on else 'off'}) "
             f"RR {tfs.rr_multiple:g}" + (f" → {reason0}" if stop == 2 else ""))
        if stop <= 2:
            continue
        if bcfg.indicator_stack.enabled_indicator_ids():
            for rule, ok, det in indicator_values(bcfg, rec.df, s0):
                line(4, "indicators", ok, det)
        else:
            line(4, "indicators", True, "no indicator enabled")
        if stop <= 3:
            continue
        ets = s0.entry_candle.timestamp
        sess_name = sessions.classify_session(ets, clock=getattr(bcfg, "session_clock", "broker"),
                                              broker_utc_offset_hours=getattr(bcfg, "broker_utc_offset_hours", None))
        ist = sessions.broker_to_ist(ets, None)
        line(5, "session / IST", stop > 4,
             f"entry bar session {sess_name} (enabled {bcfg.sessions_enabled}) | IST {ist:%H:%M} "
             f"window {'on ' + bcfg.ist_time_start + '–' + bcfg.ist_time_end if bcfg.ist_time_filter_enabled else 'off'}"
             + (f" → {v_reason}" if stop == 4 else ""))
        if stop <= 4:
            continue
        if stop == 5:
            line(6, "entry fill", False, v_reason)
            continue
        line(6, "entry fill", True,
             f"{getattr(s, 'entry_order_type', '')} fill {s.entry_price:.2f} on "
             f"{s.entry_candle.timestamp:%Y-%m-%d %H:%M} (mid-bar {getattr(s, 'filled_mid_bar', False)})")
        for m in bt.ALL_EXIT_MODELS:
            sig, oc, px, t, bars = rows[m][id(s)]
            if oc == bt.TradeOutcome.SKIPPED_OVERLAP:
                b = blocking_trade(bt, rows[m], s)
                who = (f"blocked by {b[0].direction.value} entry {b[0].entry_candle.timestamp:%Y-%m-%d %H:%M} "
                       f"exit {b[3] or 'open'}") if b else "blocking trade not found"
                line(7, f"overlap {m.value}", False, f"SKIPPED_OVERLAP — {who} "
                     f"(allow_overlapping_trades={bcfg.allow_overlapping_trades})")
            else:
                line(7, f"overlap {m.value}", True, f"allow_overlapping_trades={bcfg.allow_overlapping_trades}")
                line(8, f"ledger {m.value}", True, f"{oc.value} exit {px} at {t} bars {bars}")
    return verdicts[sigs[0][0]][0]


def pattern_census(bt, bcfg, candles, start, end, want_cat, limit):
    """Hammer-with-candles: every candle in range by the engine's rejection reason."""
    import hammer_context_logic
    from strategy import hammer_with_candles_35_logic as hwc35_logic
    from strategy import hammer_with_candles_logic as hwc_logic
    pt = bcfg.pattern_type
    if not hammer_context_logic.is_context_pattern_type(pt):
        return
    mod = hwc35_logic if hwc35_logic.is_pattern_type(pt) else hwc_logic
    cfg = mod.prepare_config(bcfg.strategy_config)
    cats = collections.Counter()
    hits = []
    for i in range(cfg.lookback_candles, len(candles) - 1):
        t = candles[i].timestamp
        if (start and t < start) or (end and t > end):
            continue
        b = hammer_context_logic.detect_buy_setup(candles, i, cfg)
        if b is None:
            cats["valid BUY setup (signal built)"] += 1
            continue
        s = hammer_context_logic.detect_sell_setup(candles, i, cfg)
        if s is None:
            cats["valid SELL setup (signal built)"] += 1
            continue
        side, r = decisive(b, s)
        c = f"{side}: {category(r)}" if side != "—" else "no BUY/SELL colour or shape match"
        cats[c] += 1
        if c in want_cat:
            hits.append((t, side, r))
    print("\n== PATTERN STAGE — every candle in range by the rule that decided it")
    for c, n in cats.most_common():
        print(f"  {n:7}  {c}")
    if hits:
        print(f"\n  candles rejected for the same reason as the traced candle: {len(hits)}"
              + (f" (first {limit})" if limit and len(hits) > limit else ""))
        for t, side, r in hits[:limit or None]:
            print(f"    {t:%Y-%m-%d %H:%M} {side} {r}")


TABLE_COLUMNS = ["#", "signal (broker)", "entry IST", "dir", "pattern check", "session check",
                 "indicator check", "max SL check", "entry / SL / TP", "overlap check", "final outcome"]


def _pattern_cell(bcfg, candles, i, is_buy):
    """PASS/FAIL + the numbers of every pattern rule on candle i (rules re-evaluated here)."""
    import hammer_context_logic
    from strategy import hammer_context_core as hcc
    from strategy import hammer_with_candles_35_logic as hwc35_logic
    from strategy import hammer_with_candles_logic as hwc_logic

    pt = bcfg.pattern_type
    if not hammer_context_logic.is_context_pattern_type(pt):
        if pt == "doji":
            return "PASS (doji)"
        rows, _ = hammer_rules(candles[i], bcfg.strategy_config)
        ok = all(r[1] for r in rows)
        return ("PASS " if ok else "FAIL ") + " · ".join(d for _, _, d in rows if d)
    mod = hwc35_logic if hwc35_logic.is_pattern_type(pt) else hwc_logic
    cfg = mod.prepare_config(bcfg.strategy_config)
    rows = context_rules(candles, i, cfg, is_buy)
    ok = all(r[1] for r in rows)
    need_wick = cfg.buy_require_wick if is_buy else cfg.sell_require_wick
    if need_wick:
        return ("PASS " if ok else "FAIL ") + " · ".join(d for _, _, d in rows if d)
    sig, prev = candles[i], candles[i - 1]
    prev_col = "RED" if prev.is_red else ("GREEN" if prev.is_green else "DOJI")
    ratios = cfg.buy_hammer_ratios if is_buy else cfg.sell_hammer_ratios
    body = hcc.body_pct_of_candle(sig, cfg.min_range)
    cap = hcc.body_only_max_pct(ratios)
    side = "lower" if is_buy else "upper"
    wick = hcc.wick_pct_of_candle(sig, side, cfg.min_range)
    wick_on = cfg.buy_min_lower_wick_enabled if is_buy else cfg.sell_min_upper_wick_enabled
    need = cfg.buy_min_lower_wick_pct if is_buy else cfg.sell_min_upper_wick_pct
    level = sig.low if is_buy else sig.high
    lb = cfg.lookback_candles
    closes = ", ".join(f"{candles[j].close:.2f}" for j in range(max(0, i - lb), i))
    parts = [
        f"prev {prev_col}",
        f"body {body:.1f}% ≤ {cap:g}%",
        f"{side} wick {wick:.1f}% ≥ {need:g}%" if wick_on else f"{side} wick {wick:.1f}% (min off)",
        f"closes {closes} {'≥ low' if is_buy else '≤ high'} {level:.2f}",
    ]
    return ("PASS " if ok else "FAIL ") + " · ".join(parts)


def signal_table(bt, bcfg, tf, candles, rec, verdicts, rows, since=None):
    """One row per detected signal (signal candle >= since): every check with its numbers.

    Each check is evaluated with the engine's own functions for every signal, so values are
    visible even past the stage that stopped it; 'final outcome' names the stage where the
    engine actually stopped the signal (engine order: max SL → indicators → session → fill →
    overlap)."""
    import sessions
    import logic
    from indicators import filter as fl

    label = tf_label(bt, bcfg, tf)
    tfs = logic.resolve_timeframe_setting(getattr(bcfg.strategy_config, "timeframe_settings", None), label)
    risk_on = bool(getattr(bcfg.strategy_config, "enable_risk_limit", False))
    stack = bcfg.indicator_stack
    ind_on = bool(stack.enabled_indicator_ids())
    if ind_on:
        _, _, close, _, ts_arr, st_line, st_dir, vwap, rvwap, rsi = fl._compute_indicator_arrays(rec.df, stack)
        ts_map = fl._build_timestamp_index(ts_arr)
        macd_arrays = fl._compute_macd_arrays(rec.df, stack)
        adx_arrays = fl._compute_adx_arrays(rec.df, stack)
        stochastic_arrays = fl._compute_stochastic_arrays(rec.df, stack)
        ema_arrays = fl._compute_ema_arrays(rec.df, stack)
    names = [n for n, ind in (("SuperTrend", stack.supertrend), ("VWAP", stack.vwap),
                              ("Rolling VWAP", stack.rolling_vwap), ("RSI", stack.rsi), ("MACD", stack.macd),
                              ("ADX", stack.adx), ("Stochastic", stack.stochastic), ("EMA", stack.ema))
             if ind.enabled and ind.apply_trade_filter]
    idx = {c.timestamp: i for i, c in enumerate(candles)}
    W = bt.ExitModel.WORST_CASE
    table = []
    for k, ign0, reason0, s0 in sorted(rec.raw, key=lambda r: (r[0][0], r[0][1])):
        if k not in verdicts or (since and k[0] < since):
            continue
        stage, reason, s = verdicts[k]
        is_buy = k[1] == "BUY"
        i = idx[k[0]]

        # indicators
        if not ind_on:
            ind_cell = "PASS no indicator enabled"
        else:
            j = fl._index_for_timestamp(ts_arr, k[0], ts_map)
            checks = fl._indicator_checks_at_index(s0.direction, j, close, st_line, st_dir,
                                                   vwap, rvwap, rsi, stack, macd=macd_arrays, adx=adx_arrays, stochastic=stochastic_arrays, ema=ema_arrays)
            ok_all, _ = fl._combine_checks(stack, checks)
            bits = [f"close {close[j]:.2f}"]
            for name, (ok, _r) in zip(names, checks):
                if name == "RSI":
                    need = f"> {stack.rsi.buy_above:g}" if is_buy else f"< {stack.rsi.sell_below:g}"
                    bits.append(f"RSI{stack.rsi.period} {rsi[j]:.3f} {need} {'ok' if ok else 'FAIL'}")
                elif name == "Rolling VWAP":
                    bits.append(f"RVWAP{stack.rolling_vwap.period} {rvwap[j]:.3f} "
                                f"{'close above' if is_buy else 'close below'} {'ok' if ok else 'FAIL'}")
                elif name == "EMA":
                    first, slow = ema_arrays
                    bits.append(f"EMA={first[j]:.5f}" + (f" slow={slow[j]:.5f}" if slow is not None else "")
                                + f" {stack.ema.rule} {'ok' if ok else 'FAIL'}")
                elif name == "Stochastic":
                    sk, sd = stochastic_arrays
                    bits.append(f"Stochastic K={sk[j]:.2f} D={sd[j]:.2f} {stack.stochastic.rule} {'ok' if ok else 'FAIL'}")
                elif name == "VWAP":
                    bits.append(f"VWAP {vwap[j]:.2f} {'ok' if ok else 'FAIL'}")
                else:
                    bits.append(f"SuperTrend {st_line[j]:.2f} dir {int(st_dir[j])} {'ok' if ok else 'FAIL'}")
            ind_cell = ("PASS " if ok_all else "FAIL ") + " · ".join(bits)

        # session (engine function on a copy of this one signal)
        probe = copy.copy(s0)
        probe.ignored, probe.ignore_reason = False, None
        sessions.apply_session_and_time_filters(
            [probe],
            sessions_enabled=list(bcfg.sessions_enabled),
            session_clock=getattr(bcfg, "session_clock", sessions.CLOCK_BROKER),
            broker_utc_offset_hours=getattr(bcfg, "broker_utc_offset_hours", None),
            ist_time_filter_enabled=bool(getattr(bcfg, "ist_time_filter_enabled", False)),
            ist_time_start=getattr(bcfg, "ist_time_start", "00:00"),
            ist_time_end=getattr(bcfg, "ist_time_end", "23:59"),
        )
        ets = s0.entry_candle.timestamp
        sess_name = sessions.classify_session(ets, clock=getattr(bcfg, "session_clock", "broker"),
                                              broker_utc_offset_hours=getattr(bcfg, "broker_utc_offset_hours", None))
        sess_cell = (f"FAIL {probe.ignore_reason}" if probe.ignored
                     else f"PASS {sess_name} (on: {'/'.join(bcfg.sessions_enabled)})")

        # max SL (price distance entry → SL, as the pattern builder checks it)
        if ign0 and stage == "risk / max SL" and "zero or negative" in reason0:
            risk_cell = f"FAIL risk {s0.risk:.2f} ≤ 0"
        elif risk_on:
            risk_cell = (f"{'FAIL' if ign0 and stage == 'risk / max SL' else 'PASS'} "
                         f"{s0.risk:.2f} {'>' if s0.risk > tfs.max_sl_usd else '≤'} {tfs.max_sl_usd:g}")
        else:
            risk_cell = f"PASS limit off (risk {s0.risk:.2f})"
        levels = f"{s0.entry_price:.2f} / {s0.stop_loss:.2f} / {s0.target:.2f}"

        # overlap + outcome (what the engine actually did)
        overlap_cell = "not reached"
        if stage == "ledger":
            sig, oc, px, t, bars = rows[W][id(s)]
            overlap_cell = "PASS no open trade" if not bcfg.allow_overlapping_trades else "PASS overlap on"
            levels = f"{s.entry_price:.2f} / {s.stop_loss:.2f} / {s.target:.2f}"
            fill = getattr(s, "entry_order_type", "") or "MARKET"
            outcome = f"TRADE {oc.value} ({fill}) exit {px:.2f} at {t:%m-%d %H:%M}"
        elif stage == "overlap":
            b = blocking_trade(bt, rows[W], s)
            overlap_cell = ("FAIL blocked by " + (f"{b[0].direction.value} entry {b[0].entry_candle.timestamp:%m-%d %H:%M} "
                                                  f"exit {b[3]:%m-%d %H:%M}" if b and b[3] else "open trade"))
            outcome = "SKIPPED_OVERLAP"
        else:
            outcome = f"IGNORED at {stage}: {reason}"
        table.append([
            f"{k[0]:%Y-%m-%d %H:%M}",
            f"{sessions.broker_to_ist(ets, None):%m-%d %H:%M}",
            k[1],
            _pattern_cell(bcfg, candles, i, is_buy),
            sess_cell,
            ind_cell,
            risk_cell,
            levels,
            overlap_cell,
            outcome,
        ])
    return [[str(n)] + r for n, r in enumerate(table, 1)]


def write_table(path, table):
    if path.lower().endswith(".md"):
        with open(path, "w", encoding="utf-8") as f:
            f.write("| " + " | ".join(TABLE_COLUMNS) + " |\n")
            f.write("|" + "---|" * len(TABLE_COLUMNS) + "\n")
            for r in table:
                f.write("| " + " | ".join(c.replace("|", "/") for c in r) + " |\n")
    else:
        with open(path, "w", newline="", encoding="utf-8") as f:
            wr = csv.writer(f)
            wr.writerow(TABLE_COLUMNS)
            wr.writerows(table)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", help="dashboard preset JSON (Run Settings → Save preset)")
    ap.add_argument("--pattern", choices=sorted(EXAMPLE_PRESETS), help="bundled example preset when no --preset")
    ap.add_argument("--tf", required=True, help="timeframe folder, e.g. 15min")
    ap.add_argument("--ts", help="signal candle, 'YYYY-MM-DD HH:MM' (broker time, as in the CSV)")
    ap.add_argument("--direction", choices=["BUY", "SELL"])
    ap.add_argument("--start", help="Start Date YYYY-MM-DD (default: preset / none)")
    ap.add_argument("--end", help="End Date YYYY-MM-DD")
    ap.add_argument("--data-root")
    ap.add_argument("--symbol")
    ap.add_argument("--overlap", choices=["on", "off"])
    ap.add_argument("--sessions", nargs="+")
    ap.add_argument("--set", nargs="+", metavar="FIELD=VALUE", help="strategy_config field overrides")
    ap.add_argument("--rsi", nargs=3, metavar=("PERIOD", "BUY_ABOVE", "SELL_BELOW"))
    ap.add_argument("--rolling-vwap", metavar="PERIOD")
    ap.add_argument("--vwap", action="store_true", help="session VWAP on")
    ap.add_argument("--no-indicators", action="store_true")
    ap.add_argument("--stage-csv", help="write every signal dropped at the traced signal's stage")
    ap.add_argument("--limit", type=int, default=40, help="rows printed per list (0 = all)")
    ap.add_argument("--table", help="write one row per detected signal with every check (.md or .csv)")
    ap.add_argument("--table-from", help="only signals on/after this date YYYY-MM-DD in --table "
                                         "(the run itself still starts at --start)")
    args = ap.parse_args()

    with contextlib.redirect_stdout(io.StringIO()):
        bcfg, preset = build_config(args)
    import backtest as bt
    import version
    print(version.build_line())
    st = bcfg.indicator_stack
    print(f"preset {os.path.basename(preset)} | pattern {bcfg.pattern_type} | {bcfg.symbol} {args.tf} | "
          f"{bcfg.start_date} .. {bcfg.end_date} | overlap {bcfg.allow_overlapping_trades} | "
          f"sessions {bcfg.sessions_enabled} | indicators {st.enabled_indicator_ids()} "
          f"(RSI {st.rsi.period} {st.rsi.buy_above:g}/{st.rsi.sell_below:g}, rolling VWAP {st.rolling_vwap.period})")

    rec, filtered, ignored, log = run_instrumented(bt, bcfg, args.tf)
    if rec.raw is None:
        print(log)
        print("no pattern run (not enough data?)")
        return 1
    verdicts, rows, dup = classify(bt, bcfg, rec, filtered, ignored)
    df, _ = bt.load_candles_with_warmup(bcfg, args.tf)
    candles = bt.df_to_candles(df)

    stage = None
    if args.ts:
        ts = datetime.strptime(args.ts, "%Y-%m-%d %H:%M")
        stage = trace(bt, bcfg, args.tf, ts, args.direction, candles, rec, filtered, ignored, verdicts, rows)
        if isinstance(stage, tuple):
            fails = stage[1] or {}
            if "BUY" in fails and "SELL" in fails:
                side, r = decisive(fails["BUY"], fails["SELL"])
                want = {f"{side}: {category(r)}" if side != "—" else "no BUY/SELL colour or shape match"}
                print(f"\n  decided by: {side} {r}")
            else:
                want = set()
            pattern_census(bt, bcfg, candles, bcfg.start_date, bcfg.end_date, want, args.limit)

    # accounting — every detected signal ends in exactly one place
    counts = collections.Counter(v[0] for v in verdicts.values())
    n_rows = {m.value: len(filtered[m]) for m in bt.ALL_EXIT_MODELS}
    print(f"\n== ACCOUNTING {args.tf}: signals detected (signal candle in range) = {len(verdicts)}")
    for s in STAGES + ["ABSENT"]:
        if counts.get(s):
            print(f"  {counts[s]:7}  {'reached the trade list' if s == 'ledger' else 'dropped at ' + s}")
    reasons = collections.Counter((v[0], category(v[1])) for v in verdicts.values() if v[0] not in ("ledger",))
    for (s, r), n in sorted(reasons.items(), key=lambda x: (STAGES.index(x[0][0]) if x[0][0] in STAGES else 99, -x[1])):
        print(f"           {n:6}  {s}: {r}")
    print(f"  rows per exit model (trades + overlap skips): {n_rows} | ignored export: {len(ignored)}")
    skipped_any = {m.value: sum(1 for r in filtered[m] if r[1] == bt.TradeOutcome.SKIPPED_OVERLAP)
                   for m in bt.ALL_EXIT_MODELS}
    print(f"  SKIPPED_OVERLAP per exit model: {skipped_any} (allow_overlapping_trades={bcfg.allow_overlapping_trades})")
    absent = [(k, v) for k, v in verdicts.items() if v[0] == "ABSENT"]
    print(f"  duplicate signal keys (same candle + direction): {len(dup)} | ABSENT (silent drops): {len(absent)}")
    for k, v in absent[:args.limit or None]:
        print(f"    ABSENT {k[0]} {k[1]}")

    if args.table:
        since = datetime.strptime(args.table_from, "%Y-%m-%d") if args.table_from else None
        table = signal_table(bt, bcfg, args.tf, candles, rec, verdicts, rows, since)
        write_table(args.table, table)
        part = {k: v for k, v in verdicts.items() if since is None or k[0] >= since}
        n_trade = sum(1 for v in part.values() if v[0] == "ledger")
        n_skip = sum(1 for v in part.values() if v[0] == "overlap")
        n_ign = sum(1 for v in part.values() if v[0] not in ("ledger", "overlap", "ABSENT"))
        n_abs = sum(1 for v in part.values() if v[0] == "ABSENT")
        n_dup = sum(1 for k in dup if since is None or k[0] >= since)
        print(f"\n== TABLE {len(table)} signal rows → {args.table}"
              + (f" (signals from {since:%Y-%m-%d})" if since else ""))
        print(f"  signals {len(part)} = trades {n_trade} + skipped overlap {n_skip} + ignored {n_ign}"
              f" | ABSENT {n_abs} | duplicates {n_dup} | "
              f"{'balanced' if len(part) == n_trade + n_skip + n_ign and not n_abs else 'NOT BALANCED'}")

    if args.stage_csv and stage and not isinstance(stage, tuple) and stage not in ("ledger", "data"):
        sel = sorted((k, v) for k, v in verdicts.items() if v[0] == stage)
        with open(args.stage_csv, "w", newline="", encoding="utf-8") as f:
            wr = csv.writer(f)
            wr.writerow(["signal_time", "direction", "stage", "reason"])
            for k, v in sel:
                wr.writerow([f"{k[0]:%Y-%m-%d %H:%M}", k[1], v[0], v[1]])
        print(f"\n== every signal dropped at '{stage}': {len(sel)} → {args.stage_csv}")
        for k, v in sel[:args.limit or None]:
            print(f"    {k[0]:%Y-%m-%d %H:%M} {k[1]:4} {v[1]}")
    return 1 if absent or dup else 0


if __name__ == "__main__":
    raise SystemExit(main())
