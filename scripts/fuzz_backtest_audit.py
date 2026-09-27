"""
Random-parameter backtest audit: builds many random configs per pattern and checks
every trade (entry, SL, TP, fill, exit bar/price, overlap skips, P&L under all three
exit models) against the independent re-implementation in independent_backtest_audit.py.

Parameters vary freely (ratios, lookback, wick filters, entry rule/offset, SL mode,
buffers, pullback %, RR / max SL, risk limit, sizing, costs, overlap, scan length,
timeframes and date window), so a pass means the calculations hold for any settings.

Usage
  python3.11 scripts/fuzz_backtest_audit.py --n 40
  python3.11 scripts/fuzz_backtest_audit.py --n 100 --patterns hammer_with_candles hammer_with_candles_35 --seed 7

Exit code 1 when any trade differs; each failing config is printed so it can be re-run.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import random
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backtest as bt  # noqa: E402
import doji_logic  # noqa: E402
import hammer_context_logic as hc  # noqa: E402
import logic  # noqa: E402
from independent_backtest_audit import app_rows, compare, ref_rows  # noqa: E402

PATTERNS = ("hammer", "doji", "hammer_with_candles", "hammer_with_candles_35")
TF_LABELS = {"3min": "3m", "5min": "5m", "10min": "10m", "15min": "15m", "30min": "30m", "1hour": "1h"}
DATA_START, DATA_END = datetime(2025, 1, 1), datetime(2026, 7, 1)


def _ratios(r: random.Random) -> logic.HammerRatioConfig:
    def tol():
        return round(r.uniform(3, 35), 1)
    return logic.HammerRatioConfig(
        dominant_wick_pct=round(r.uniform(30, 80), 1), dominant_wick_tol=tol(),
        body_pct=round(r.uniform(2, 40), 1), body_tol=tol(),
        small_wick_pct=round(r.uniform(0, 30), 1), small_wick_tol=tol(),
        body_tol_is_symmetric=r.random() < 0.6, body_tol_lower=tol(), body_tol_upper=tol(),
        dominant_tol_is_symmetric=r.random() < 0.6, dominant_tol_lower=tol(), dominant_tol_upper=tol(),
        small_tol_is_symmetric=r.random() < 0.6, small_tol_lower=tol(), small_tol_upper=tol(),
    )


def _entry_sl(r: random.Random, prefix: str = "") -> dict:
    out = {
        f"{prefix}entry_rule": r.choice(list(logic.EntryRule)),
        f"{prefix}entry_offset": r.choice([0.0, 0.0, round(r.uniform(-2, 2), 2)]),
        f"{prefix}sl_mode": r.choice([logic.StopLossMode.CANDLE_EXTREME] * 3 + [logic.StopLossMode.FIXED_FROM_ENTRY]),
        f"{prefix}sl_fixed_distance": round(r.uniform(0.5, 12), 2),
        f"{prefix}buffer_mode": r.choice(list(logic.BufferMode)),
        f"{prefix}sl_buffer_pct": round(r.uniform(0, 30), 1),
        f"{prefix}sl_buffer_flat": round(r.uniform(0, 3), 2),
    }
    return out


def _common(r: random.Random) -> dict:
    tfs = {
        lab: logic.TimeframeSetting(rr_multiple=round(r.uniform(0.5, 5), 2), max_sl_usd=round(r.uniform(1, 30), 1))
        for lab in TF_LABELS.values()
    }
    return dict(
        timeframe_settings=tfs,
        enable_risk_limit=r.random() < 0.7,
        reject_zero_or_negative_risk=r.random() < 0.85,
    )


def random_strategy(pattern: str, r: random.Random):
    if pattern == "hammer":
        cfg = logic.StrategyConfig(hammer_ratios=_ratios(r), **_common(r))
        for f in ("classic_green", "classic_red", "inverted_green", "inverted_red"):
            setattr(cfg, f, r.choice(list(logic.TradeAction)))
        cfg.hammer_wick_side = r.choice(list(logic.WickSide))
        logic.sync_legacy_direction_flags(cfg)  # what the dashboard's config build does
        for k, val in {**_entry_sl(r), **_entry_sl(r, "inverted_")}.items():
            setattr(cfg, k, val)
        return cfg
    if pattern == "doji":
        cfg = doji_logic.DojiStrategyConfig(**_common(r))
        dr = cfg.doji_ratios
        dr.max_body_pct, dr.max_body_tol = round(r.uniform(2, 25), 1), round(r.uniform(0, 15), 1)
        dr.min_upper_wick_pct, dr.min_lower_wick_pct = round(r.uniform(10, 45), 1), round(r.uniform(10, 45), 1)
        dr.min_wick_tol = round(r.uniform(0, 15), 1)
        dr.dominant_wick_pct, dr.dominant_wick_tol = round(r.uniform(30, 75), 1), round(r.uniform(0, 20), 1)
        dr.small_wick_pct, dr.small_wick_tol = round(r.uniform(0, 25), 1), round(r.uniform(0, 15), 1)
        dr.wick_bias_threshold_pct = round(r.uniform(0, 30), 1)
        cfg.doji_style = r.choice(list(doji_logic.DojiStyle))
        cfg.doji_direction_mode = r.choice(list(doji_logic.DojiDirectionMode))
        cfg.fallback_direction = r.choice(list(logic.TradeDirection))
        cfg.green_direction = r.choice(list(logic.TradeDirection))
        cfg.red_direction = r.choice(list(logic.TradeDirection))
        cfg.allow_green_trades = r.random() < 0.8
        cfg.allow_red_trades = r.random() < 0.8
        for k, val in _entry_sl(r).items():
            setattr(cfg, k, val)
        return cfg
    cfg = hc.HammerContextConfig(
        buy_hammer_ratios=_ratios(r), sell_hammer_ratios=_ratios(r),
        lookback_candles=r.choice([0, 1, 2, 2, 3, 5, 8]),
        enable_buy=r.random() < 0.85, enable_sell=r.random() < 0.85,
        buy_require_wick=r.random() < 0.6, sell_require_wick=r.random() < 0.6,
        buy_min_lower_wick_enabled=r.random() < 0.3, buy_min_lower_wick_pct=round(r.uniform(5, 70), 1),
        sell_min_upper_wick_enabled=r.random() < 0.3, sell_min_upper_wick_pct=round(r.uniform(5, 70), 1),
        **_common(r),
    )
    for k, val in {**_entry_sl(r), **_entry_sl(r, "inverted_")}.items():
        setattr(cfg, k, val)
    if pattern == "hammer_with_candles_35":
        cfg.entry_pullback_pct = r.choice([35.0, 35.0, round(r.uniform(1, 99), 1), 100.0, 0.0])
    else:
        cfg.entry_pullback_pct = r.choice([None, 0.0, 35.0])  # plain HWC must ignore it
    return cfg


def random_backtest(pattern: str, r: random.Random) -> bt.BacktestConfig:
    tfs = r.sample(list(TF_LABELS), k=r.choice([1, 1, 2, 3]))
    days = r.choice([30, 60, 120, 240, 540])
    start = DATA_START + timedelta(days=r.randrange(0, max(1, (DATA_END - DATA_START).days - days)))
    if "3min" in tfs:
        days = min(days, 120)
    mode = r.choice(list(bt.PositionSizingMode))
    return bt.BacktestConfig(
        pattern_type=pattern,
        strategy_config=random_strategy(pattern, r),
        data_root=os.path.join(ROOT, "data"),
        symbol="XAUUSD",
        timeframes_to_test=tfs,
        start_date=start,
        end_date=start + timedelta(days=days),
        max_forward_candles=r.choice([3, 20, 200, 2000]),
        position_sizing_mode=mode,
        position_size=round(r.uniform(0.01, 200), 2),
        fixed_risk_usd=round(r.uniform(5, 1000), 1),
        risk_pct_of_equity=round(r.uniform(0.1, 5), 2),
        starting_capital=round(r.uniform(500, 100_000), 0),
        equity_floor_usd=r.choice([0.0, 0.0, 200.0]),
        max_equity_multiple=r.choice([50.0, 3.0]),
        allow_overlapping_trades=r.random() < 0.3,
        commission_per_trade=r.choice([0.0, round(r.uniform(0, 7), 2)]),
        slippage_usd=r.choice([0.0, round(r.uniform(0, 0.5), 3)]),
    )


def describe(c: bt.BacktestConfig) -> str:
    s = c.strategy_config
    keep = {k: getattr(s, k) for k in (
        "lookback_candles", "enable_buy", "enable_sell", "buy_require_wick", "sell_require_wick",
        "entry_pullback_pct", "entry_rule", "entry_offset", "sl_mode", "buffer_mode",
        "inverted_entry_rule", "inverted_entry_offset", "inverted_sl_mode", "inverted_buffer_mode",
        "doji_style", "doji_direction_mode", "enable_risk_limit",
    ) if hasattr(s, k)}
    return (f"tfs={c.timeframes_to_test} {c.start_date:%Y-%m-%d}..{c.end_date:%Y-%m-%d} "
            f"sizing={c.position_sizing_mode.value} overlap={c.allow_overlapping_trades} "
            f"max_fwd={c.max_forward_candles} {keep}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=25, help="random configs per pattern")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--patterns", nargs="+", default=list(PATTERNS))
    args = ap.parse_args()

    bad_configs = 0
    trades_checked = 0
    for pattern in args.patterns:
        for k in range(args.n):
            r = random.Random(f"{args.seed}:{pattern}:{k}")
            cfg = random_backtest(pattern, r)
            with contextlib.redirect_stdout(io.StringIO()):
                app = app_rows(cfg)
            ref = ref_rows(cfg)
            probs = compare(app, ref)
            trades_checked += len(app)
            tag = "OK " if not probs else "BAD"
            print(f"{tag} {pattern:24s} #{k:<3d} trades={len(app):5d} diffs={len(probs)}", flush=True)
            if probs:
                bad_configs += 1
                print("      config:", describe(cfg))
                for p in probs[:6]:
                    print("     ", p)
    print(f"\nChecked {trades_checked:,} trades.")
    print("ALL MATCH" if bad_configs == 0 else f"{bad_configs} configs with differences")
    return 1 if bad_configs else 0


if __name__ == "__main__":
    raise SystemExit(main())
