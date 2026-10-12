"""
Per-pattern backtest auditor (Hammer, HWC, HWC35, Doji — one shared engine).

  python3.11 scripts/audit_backtest.py --pattern hammer|hwc|hwc35|doji [--tfs 5min 15min ...]

A  independent re-implementation vs the app, trade by trade (scripts/independent_backtest_audit.py)
B  candle rules on every trade / skip / ignored signal of every config variant:
     R1 no candle between the position going live and the exit touched SL or TP
     R2 the exit candle reaches the exit level; exit price = TP, SL, or the gap open past SL
     R3 a candle touching both: worst → LOSS, best → WIN, candle bias by colour
     R4 STILL_OPEN: nothing touched SL/TP up to the end of the scan window
     R5 taken trades never overlap (overlap off)
     R6 every SKIPPED_OVERLAP had a taken trade still open at its entry (overlap proof)
     R7 fill on the first candle that trades the entry; a limit never fills after TP traded
     R8 an ignored "not filled" signal really never filled
     R9 Context Custom: every taken trade passes and every "Custom context" rejection fails the
        independent Custom rule (iba.custom_context_ok) on the same candles
     INV backtest.check_ledger_invariants (exit ≥ entry, no overlap, exit at SL/TP, counts,
         pnl formula, equity continuity)
C  every drop reason with its count and 10 full examples; 10 overlap skips with the blocking trade
D  3 identical runs: ledger + ignored CSVs byte-identical; total_signals equal in every exit model

Exit code 1 when anything fails. Prints FAILURES: N at the end.
"""
import argparse
import collections
import contextlib
import copy
import hashlib
import io
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "strategy"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import independent_backtest_audit as iba  # noqa: E402

# --app-root DIR: audit the app code in DIR (e.g. an older release) with THIS tree's
# reference implementation, candle rules, invariants, presets and data. Must be put on
# sys.path after importing iba (it inserts this tree first) and before any app import.
APP_ROOT = ROOT
if "--app-root" in sys.argv[:-1]:
    APP_ROOT = os.path.abspath(sys.argv[sys.argv.index("--app-root") + 1])
    sys.path.insert(0, os.path.join(APP_ROOT, "strategy"))
    sys.path.insert(0, APP_ROOT)

EPS = 1e-6
PATTERN_TYPES = {
    "hammer": "hammer",
    "hwc": "hammer_with_candles",
    "hwc35": "hammer_with_candles_35",
    "doji": "doji",
}


def pattern_jobs(pattern: str):
    """Preset + rule variants for one pattern, built by the real dashboard (as the Run button does)."""
    import doji_logic
    import glob

    presets = sorted(glob.glob(os.path.join(ROOT, "presets", "*.json")))
    configs = iba.dashboard_configs(presets)
    want = PATTERN_TYPES[pattern]
    jobs = []
    for name, c in configs:
        if pattern == "doji" and c.pattern_type == "hammer":
            d = copy.deepcopy(c)
            d.pattern_type = "doji"
            d.strategy_config = doji_logic.DojiStrategyConfig()
            bases = [("Doji (defaults)", d)]
            for mode in ("CANDLE_COLOR", "FIXED_SELL", "NEXT_CANDLE_COLOR"):
                e = copy.deepcopy(d)
                e.strategy_config.doji_direction_mode = doji_logic.DojiDirectionMode(mode)
                e.strategy_config.doji_style = (doji_logic.DojiStyle.DRAGONFLY if mode == "FIXED_SELL"
                                                else doji_logic.DojiStyle.ANY)
                bases.append((f"Doji {mode}", e))
            for bname, b in bases:
                jobs.extend(iba.variants(bname, b))
        elif c.pattern_type == want:
            jobs.extend(iba.variants(name, c))
    # Indicators on (VWAP + RSI) for every pattern.
    extra = []
    for name, c in jobs[:1]:
        e = copy.deepcopy(c)
        st = type(e.indicator_stack)()
        st.vwap.enabled = True
        st.rsi.enabled = True
        st.rsi.period = 7
        st.rsi.buy_above = 47.0
        st.rsi.sell_below = 53.0
        e.indicator_stack = st
        extra.append((f"{name} [VWAP + RSI 7 on]", e))
    return [(n, c, False) for n, c in jobs] + [(n, c, True) for n, c in extra]


def prepare(bcfg, args, keep_indicators):
    bcfg.start_date = datetime.strptime(args.start, "%Y-%m-%d")
    bcfg.end_date = datetime.strptime(args.end, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    bcfg.timeframes_to_test = list(args.tfs)
    if not keep_indicators:
        bcfg.indicator_stack = type(bcfg.indicator_stack)()
    bcfg.sessions_enabled = ["Asian", "London", "US"]
    bcfg.ist_time_filter_enabled = False
    if APP_ROOT != ROOT:
        bcfg.data_root = os.path.join(ROOT, "data")
    if getattr(args, "data_root", None):
        bcfg.data_root = os.path.abspath(args.data_root)
    return bcfg


def invariant_checker(bt):
    """The app's check_ledger_invariants; for an app version without it, this tree's
    checker is compiled into that app's backtest module (uses its own enums/helpers)."""
    fn = getattr(bt, "check_ledger_invariants", None)
    if fn is not None:
        return fn
    import ast
    path = os.path.join(ROOT, "backtest.py")
    src = open(path, encoding="utf-8").read()
    code = "\n\n".join(ast.get_source_segment(src, n) for n in ast.parse(src).body
                       if isinstance(n, ast.FunctionDef) and n.name in ("_equity_chain", "check_ledger_invariants"))
    bt.__dict__.setdefault("collections", collections)
    exec(compile(code, path, "exec"), bt.__dict__)
    print(f"   (invariant checker taken from {path} — the audited app has none)")
    return bt.check_ledger_invariants


def run(bcfg):
    import backtest as bt
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ledger, ignored = bt.run_full_backtest(copy.deepcopy(bcfg))
    return ledger, ignored, buf.getvalue()


def key(s):
    return f"{s.hammer_candle.timestamp:%Y-%m-%d %H:%M} {s.direction.value}"


def tf_label(bcfg, tf):
    return (getattr(bcfg, "timeframe_folder_to_logic_label", None) or {}).get(tf) or {
        "1min": "1m", "3min": "3m", "5min": "5m", "10min": "10m",
        "15min": "15m", "30min": "30m", "1hour": "1h",
    }.get(tf, tf)


# ---------------------------------------------------------------------------- B: candle rules

def candle_rules(bcfg, ledger, ignored):
    import backtest as bt
    import logic

    bad = collections.defaultdict(list)
    fwd = bcfg.max_forward_candles
    for tf in bcfg.timeframes_to_test:
        df = bt.load_candles_df(bcfg.data_root, bcfg.symbol, tf, bcfg.start_date, bcfg.end_date,
                                preferred=bt.market_preferred_for_config(bcfg))
        if df.height < 3:
            continue
        O, H, L, C = (df[c].to_numpy() for c in ("open", "high", "low", "close"))
        T = df["datetime"].to_list()
        idx = {t: i for i, t in enumerate(T)}
        rows = [t for t in ledger if t.timeframe_folder == tf]

        def touches(i, is_buy, sl, tgt):
            hs = L[i] <= sl + EPS if is_buy else H[i] >= sl - EPS
            ht = H[i] >= tgt - EPS if is_buy else L[i] <= tgt + EPS
            return hs, ht

        for tr in rows:
            s = tr.signal
            is_buy = s.direction == logic.TradeDirection.BUY
            sl, tgt, px = float(s.stop_loss), float(s.target), float(s.entry_price)
            fi, si = idx.get(s.entry_candle.timestamp), idx.get(s.hammer_candle.timestamp)
            tag = f"{tf} {key(s)} entry {px:.2f} SL {sl:.2f} TP {tgt:.2f}"
            if fi is None or si is None:
                bad["R0"].append(f"{tag}: candle not in data")
                continue
            live = fi + 1 if s.enters_at_bar_close else fi
            otype = s.entry_order_type
            ncc = s.entry_rule == logic.EntryRule.NEXT_CANDLE_CLOSE.value
            if otype in ("PULLBACK_LIMIT", "LIMIT"):
                start = si + (2 if ncc else 1)
                if fi < start:
                    bad["R7"].append(f"{tag}: filled before the order existed")
                for k in range(start, fi):
                    if (L[k] <= px + EPS) if is_buy else (H[k] >= px - EPS):
                        bad["R7"].append(f"{tag}: limit traded at {T[k]:%m-%d %H:%M}, filled {T[fi]:%m-%d %H:%M}")
                        break
                    if (H[k] >= tgt - EPS) if is_buy else (L[k] <= tgt + EPS):
                        bad["R7"].append(f"{tag}: TP traded {T[k]:%m-%d %H:%M} before the fill {T[fi]:%m-%d %H:%M}")
                        break
                if not ((L[fi] <= px + EPS) if is_buy else (H[fi] >= px - EPS)):
                    bad["R7"].append(f"{tag}: fill candle never trades {px}")
            elif otype == "MARKET" and not s.enters_at_bar_close and s.entry_rule == logic.EntryRule.NEXT_CANDLE_OPEN.value:
                if abs(px - O[fi]) > EPS:
                    bad["R7"].append(f"{tag}: market entry {px} != entry candle open {O[fi]}")

            for m in bt.ALL_EXIT_MODELS:
                out, xpx, xt, _n = tr.outcomes[m]
                o = out.value
                if o in ("WIN", "LOSS"):
                    xi = idx.get(xt)
                    if xi is None or xi < live:
                        bad["R2"].append(f"{tag} [{m.value}]: exit {xt} before the position is live")
                        continue
                    for k in range(live, xi):
                        hs, ht = touches(k, is_buy, sl, tgt)
                        if hs or ht:
                            bad["R1"].append(f"{tag} [{m.value}]: {'TP' if ht else 'SL'} touched "
                                             f"{T[k]:%m-%d %H:%M} but the trade ran to {xt:%m-%d %H:%M} ({o})")
                            break
                    hs, ht = touches(xi, is_buy, sl, tgt)
                    open_live = xi != fi or otype == "MARKET"
                    op_sl = open_live and (O[xi] <= sl if is_buy else O[xi] >= sl)
                    op_tp = open_live and (O[xi] >= tgt if is_buy else O[xi] <= tgt)
                    if o == "WIN" and (not (ht or op_tp) or abs(xpx - tgt) > EPS):
                        bad["R2"].append(f"{tag} [{m.value}]: WIN at {xpx}, candle {xt:%m-%d %H:%M} does not reach TP")
                    if o == "LOSS":
                        exp = O[xi] if op_sl else sl
                        if not (hs or op_sl) or abs(xpx - exp) > EPS:
                            bad["R2"].append(f"{tag} [{m.value}]: LOSS at {xpx}, expected {exp}")
                    if hs and ht and not op_sl and not op_tp:
                        green = C[xi] > O[xi] if is_buy else C[xi] < O[xi]
                        exp_o = {"worst_case": "LOSS", "best_case": "WIN",
                                 "candle_bias": "WIN" if green else "LOSS"}[m.value]
                        if o != exp_o:
                            bad["R3"].append(f"{tag} [{m.value}]: SL+TP on {xt:%m-%d %H:%M} → {o}, expected {exp_o}")
                elif o == "STILL_OPEN":
                    for k in range(live, min(live + fwd, len(T))):
                        hs, ht = touches(k, is_buy, sl, tgt)
                        if hs or ht:
                            bad["R4"].append(f"{tag} [{m.value}]: STILL_OPEN but touched {T[k]:%m-%d %H:%M}")
                            break

        if not bcfg.allow_overlapping_trades:
            for m in bt.ALL_EXIT_MODELS:
                order = sorted(rows, key=lambda t: (t.signal.entry_candle.timestamp,
                                                    bool(t.signal.enters_at_bar_close),
                                                    abs(float(t.signal.entry_price) - float(t.signal.entry_candle.open))))
                busy = None
                for tr in order:
                    s = tr.signal
                    out, xpx, xt, _ = tr.outcomes[m]
                    ets = s.entry_candle.timestamp
                    blocked = False
                    if busy is not None:
                        bx, bpx, btag = busy
                        mid_ok = False
                        if s.filled_mid_bar and bpx is not None:
                            lo, hi = sorted((float(s.entry_candle.open), float(s.entry_price)))
                            mid_ok = lo <= bpx <= hi
                        blocked = bx is None or ets < bx or (ets == bx and not s.enters_at_bar_close and not mid_ok)
                    if out.value == "SKIPPED_OVERLAP":
                        if not blocked:
                            bad["R6"].append(f"{tf} {key(s)} [{m.value}]: skipped at {ets} but the last trade "
                                             f"({busy[2] if busy else '-'}) exited {busy[0] if busy else '-'}")
                        continue
                    if blocked:
                        bad["R5"].append(f"{tf} {key(s)} [{m.value}]: taken while {busy[2]} open until {busy[0]}")
                    busy = (xt if out.value in ("WIN", "LOSS") else None, xpx, key(s))

        label = tf_label(bcfg, tf)
        for s in ignored:
            r = s.ignore_reason or ""
            if "not filled" not in r or s.timeframe != label:
                continue
            si = idx.get(s.hammer_candle.timestamp)
            if si is None or s.entry_candle.timestamp not in idx:
                continue
            is_buy = s.direction == logic.TradeDirection.BUY
            px, sl, tgt = float(s.entry_price), float(s.stop_loss), float(s.target)
            start = si + (2 if s.entry_rule == logic.EntryRule.NEXT_CANDLE_CLOSE.value else 1)
            for k in range(start, min(start + fwd, len(T))):
                if ((O[k] <= sl and O[k] < px) if is_buy else (O[k] >= sl and O[k] > px)) or \
                        ((O[k] >= tgt) if is_buy else (O[k] <= tgt)):
                    break
                if (L[k] <= px + EPS) if is_buy else (H[k] >= px - EPS):
                    bad["R8"].append(f"{tf} {key(s)} limit {px:.2f}: ignored as not filled but "
                                     f"{T[k]:%m-%d %H:%M} trades it before TP")
                    break
                if (H[k] >= tgt) if is_buy else (L[k] <= tgt):
                    break

        strat = bcfg.strategy_config
        if str(getattr(strat, "context_mode", "standard")).lower() == "custom":
            bars = [iba.Bar(T[k], float(O[k]), float(H[k]), float(L[k]), float(C[k])) for k in range(len(T))]
            n = int(strat.lookback_candles)
            for tr in rows:
                si = idx.get(tr.signal.hammer_candle.timestamp)
                is_buy = tr.signal.direction == logic.TradeDirection.BUY
                if si is not None and si >= n and not iba.custom_context_ok(bars, si, n, strat, is_buy):
                    bad["R9"].append(f"{tf} {key(tr.signal)}: taken but the independent Custom rule rejects it")
            for s in ignored:
                if s.timeframe != label or not (s.ignore_reason or "").startswith("Custom context"):
                    continue
                si = idx.get(s.hammer_candle.timestamp)
                is_buy = s.direction == logic.TradeDirection.BUY
                if si is not None and si >= n and iba.custom_context_ok(bars, si, n, strat, is_buy):
                    bad["R9"].append(f"{tf} {key(s)}: rejected ({s.ignore_reason}) but the independent rule passes it")
    return bad


# ---------------------------------------------------------------------------- C: drop reasons

def drop_report(ledger, ignored, examples=10):
    import backtest as bt
    W = bt.ExitModel.WORST_CASE
    groups = collections.defaultdict(list)
    for s in ignored:
        groups[re.sub(r"-?\d+(\.\d+)?", "#", s.ignore_reason or "?")].append(s)
    total = len(ledger) + len(ignored)
    print(f"  signals detected: {total} | became ledger rows: {len(ledger)} | dropped before trading: {len(ignored)}")
    for reason, sigs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        print(f"  {len(sigs):6}  {reason}")
        for s in sigs[:examples]:
            print(f"            {s.timeframe:>4} {key(s)} entry {float(s.entry_price):.2f} SL {float(s.stop_loss):.2f} "
                  f"TP {float(s.target):.2f} risk {float(s.risk or 0):.2f} → {s.ignore_reason}")
    skipped = [t for t in ledger if t.outcomes[W][0].value == "SKIPPED_OVERLAP"]
    print(f"  {len(skipped):6}  SKIPPED_OVERLAP (worst_case) — each shown with the trade that was still open:")
    taken = sorted((t for t in ledger if t.outcomes[W][0].value in ("WIN", "LOSS", "STILL_OPEN")),
                   key=lambda t: t.entry_time)
    for t in skipped[:examples]:
        blocker = None
        for p in taken:
            if p.timeframe_folder != t.timeframe_folder or p.entry_time > t.entry_time or p is t:
                continue
            xt = p.outcomes[W][2]
            if xt is None or xt >= t.entry_time:
                blocker = p
        s = t.signal
        if blocker is None:
            print(f"            {key(s)} entry {t.entry_time:%m-%d %H:%M}: NO BLOCKING TRADE FOUND")
        else:
            b = blocker.outcomes[W]
            print(f"            {key(s)} entry {t.entry_time:%m-%d %H:%M} ← open trade {key(blocker.signal)} "
                  f"entered {blocker.entry_time:%m-%d %H:%M}, exits {b[2]:%m-%d %H:%M} ({b[0].value})"
                  if b[2] else f"            {key(s)} ← trade {key(blocker.signal)} still open at data end")


# ---------------------------------------------------------------------------- D: determinism

def fingerprint(bcfg):
    import backtest as bt
    import polars as pl
    ledger, ignored, _ = run(bcfg)
    df = bt.ledger_to_polars(ledger)
    ig = pl.DataFrame([{"signal": key(s), "tf": s.timeframe, "entry": float(s.entry_price), "sl": float(s.stop_loss),
                        "tp": float(s.target), "reason": s.ignore_reason or ""} for s in ignored]) if ignored else pl.DataFrame()
    blob = df.write_csv().encode() + b"\n--ignored--\n" + (ig.write_csv().encode() if ignored else b"")
    per_model = df.group_by("exit_model").len().sort("exit_model").rows() if df.height else []
    return hashlib.sha256(blob).hexdigest(), len(blob), per_model


# ---------------------------------------------------------------------------- main

def iba_git_commit(root):
    import subprocess
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pattern", required=True, choices=sorted(PATTERN_TYPES))
    ap.add_argument("--start", default="2025-01-01")
    ap.add_argument("--end", default="2026-07-02")
    ap.add_argument("--tfs", nargs="+", default=["5min", "15min", "30min", "1hour"])
    ap.add_argument("--app-root", default=ROOT, help="app code to audit (default: this tree)")
    ap.add_argument("--data-root", default=None, help="candle folder to use instead of the preset's (e.g. data/primary)")
    args = ap.parse_args()
    import backtest as bt
    import version

    jobs = pattern_jobs(args.pattern)
    if not jobs:
        print(f"NO CONFIGS for pattern {args.pattern} — not audited")
        return 1
    failures = 0
    commit = version.build_commit() if hasattr(version, "build_commit") else iba_git_commit(APP_ROOT)
    print(f"==== AUDIT {args.pattern.upper()} — {len(jobs)} configs, {args.start}..{args.end}, tfs {args.tfs}")
    print(f"     app under audit: {os.path.dirname(os.path.abspath(bt.__file__))} | "
          f"v{version.__version__} | commit {commit}")
    print(f"     auditor (reference, rules, invariants, presets, data): {ROOT}")
    check_invariants = invariant_checker(bt)
    print("\n-- A: independent re-implementation vs app (trade by trade) + B: candle rules + invariants")
    first = None
    for name, bcfg, keep_ind in jobs:
        bcfg = prepare(bcfg, args, keep_ind)
        ledger, ignored, log = run(bcfg)
        with contextlib.redirect_stdout(io.StringIO()):
            app = iba.app_rows(copy.deepcopy(bcfg))
        ref = iba.ref_rows(copy.deepcopy(bcfg))
        diffs = iba.compare(app, ref)
        inv = check_invariants(ledger, bcfg)
        rules = candle_rules(bcfg, ledger, ignored)
        n_rules = sum(len(v) for v in rules.values())
        W = bt.ExitModel.WORST_CASE
        oc = collections.Counter(t.outcomes[W][0].value for t in ledger)
        n = len(diffs) + len(inv) + n_rules
        failures += n
        print(f"{'OK ' if not n else 'BAD'} {name[:78]:78} signals={len(ledger) + len(ignored):5} "
              f"trades={oc['WIN'] + oc['LOSS']:5} skipped={oc['SKIPPED_OVERLAP']:5} open={oc['STILL_OPEN']} "
              f"ignored={len(ignored):5} | ref-diffs={len(diffs)} invariants={len(inv)} rules={n_rules}"
              + ("".join(f" {k}={len(v)}" for k, v in sorted(rules.items()))))
        for line in diffs[:5] + inv[:5] + [f"{k}: {x}" for k, v in sorted(rules.items()) for x in v[:5]]:
            print(f"      {line}")
        if first is None:
            first = (name, bcfg, ledger, ignored)

    name, bcfg, ledger, ignored = first
    print(f"\n-- C: drop reasons ({name})")
    drop_report(ledger, ignored)

    print(f"\n-- D: determinism — 3 runs of {name}")
    prints = [fingerprint(bcfg) for _ in range(3)]
    for i, (h, size, per_model) in enumerate(prints, 1):
        print(f"  run {i}: sha256 {h}  ({size} bytes)  rows per exit model {per_model}")
    if len({p[0] for p in prints}) != 1:
        print("  FAIL: runs differ")
        failures += 1
    else:
        print("  identical: yes")
    counts = {c for _m, c in prints[0][2]}
    if len(counts) > 1:
        print(f"  FAIL: total_signals differ between exit models {prints[0][2]}")
        failures += 1
    else:
        print(f"  total_signals identical in all 3 exit models: {counts.pop() if counts else 0}")

    print(f"\nFAILURES: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
