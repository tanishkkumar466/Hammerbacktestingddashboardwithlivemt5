"""
Pattern contracts — the same checks run automatically for EVERY pattern in the
dashboard's PATTERN_REGISTRY (Hammer, Doji, HWC, HWC 35%, and any pattern added later).

Adding a new pattern?  Add it to PATTERN_REGISTRY *and* to CONTRACTS below.
`test_every_registered_pattern_has_a_contract` fails until you do, so a new pattern
can never ship without these checks:

  * backtest and Live both call the pattern's OWN engine (no silent fallback)
  * Live finds exactly the same signals as the backtest, bar by bar — also with a
    session filter and an indicator filter on
  * every signal's Entry / SL / TP obey the maths (RR, side of the stop, pullback)
  * Entry Offset moves the entry by exactly the configured row value, SL unchanged
  * Live history explains each signal with the row that built it, and that row's
    settings rebuild the signal's exact SL (candle extreme + buffer, or fixed distance)
  * backtest trades: WIN exits at TP, LOSS at SL (or a worse gap), P&L = size × move,
    and no two trades overlap when overlap is off
  * API accounts load the pattern from a preset; Telegram has a short name for it

Candles are synthetic but deterministic (seeded), so the tests need no data files
and give the same result on every machine and in CI.
"""

from __future__ import annotations

import copy
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import polars as pl
import pytest

import backtest as bt
import dashboard
import doji_logic
import hammer_context_logic as hc
from strategy import engulfing as engulfing_logic
from strategy import marubozu_candle as marubozu_logic
from live import engine as live
from live import history as live_history
import logic
from API.runtime import strategy_from_preset
from backtest import BacktestConfig, ExitModel, PositionSizingMode, TradeOutcome
from indicators.config import IndicatorStackConfig, RSIConfig
from indicators.EMA import EMAConfig, MODE_DOUBLE, RULE_PAIR
from notification.telegram import short_strategy_name

RR = 2.0
TF_FOLDER, TF_LABEL = "1hour", "1h"
N_BARS = 320
BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL


def _tf():
    return {TF_LABEL: logic.TimeframeSetting(rr_multiple=RR, max_sl_usd=1e9)}


def _hammer_cfg(o_buy: float, o_sell: float):
    return logic.StrategyConfig(
        hammer_wick_side=logic.WickSide.EITHER,
        entry_offset=o_buy,
        inverted_entry_offset=o_sell,
        buffer_mode=logic.BufferMode.FLAT_AMOUNT,
        sl_buffer_flat=0.3,
        inverted_buffer_mode=logic.BufferMode.FLAT_AMOUNT,
        inverted_sl_buffer_flat=0.4,
        enable_risk_limit=False,
        timeframe_settings=_tf(),
    )


def _doji_cfg(o_buy: float, _o_sell: float):
    return doji_logic.DojiStrategyConfig(
        entry_offset=o_buy,
        buffer_mode=logic.BufferMode.FLAT_AMOUNT,
        sl_buffer_flat=0.3,
        enable_risk_limit=False,
        timeframe_settings=_tf(),
    )


def _engulfing_cfg(o_buy: float, o_sell: float):
    return engulfing_logic.EngulfingConfig(
        buy_lookback_candles=0, sell_lookback_candles=0,
        buy_entry_offset=o_buy, sell_entry_offset=o_sell,
        enable_risk_limit=False, timeframe_settings=_tf(),
    )


def _marubozu_cfg(o_buy: float, o_sell: float):
    return marubozu_logic.MarubozuConfig(
        min_body_pct=40.0, max_upper_wick_pct=30.0, max_lower_wick_pct=30.0,
        lookback_candles=0, entry_offset=o_buy, inverted_entry_offset=o_sell,
        buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=0.3,
        inverted_buffer_mode=logic.BufferMode.FLAT_AMOUNT, inverted_sl_buffer_flat=0.3,
        enable_risk_limit=False, timeframe_settings=_tf(),
    )


def _hwc_cfg(pullback: float):
    def make(o_buy: float, o_sell: float):
        return hc.HammerContextConfig(
            lookback_candles=2,
            entry_offset=o_buy,
            inverted_entry_offset=o_sell,
            entry_pullback_pct=pullback,
            buffer_mode=logic.BufferMode.FLAT_AMOUNT,
            sl_buffer_flat=0.3,
            inverted_buffer_mode=logic.BufferMode.FLAT_AMOUNT,
            inverted_sl_buffer_flat=0.4,
            enable_risk_limit=False,
            timeframe_settings=_tf(),
        )
    return make


def _row_by_variant(sig, o_buy, o_sell):
    return o_sell if str(sig.pattern_variant or "").upper() == "INVERTED" else o_buy


def _row_by_direction(sig, o_buy, o_sell):
    return o_buy if sig.direction == BUY else o_sell


def _single_row(_sig, o_buy, _o_sell):
    return o_buy


def _bearish_single_row(_sig, _o_buy, o_sell):
    return o_sell


@dataclass(frozen=True)
class Contract:
    pattern_type: str
    engine: str                     # module attribute in backtest.py / live/engine.py that owns run_strategy
    short_name: str                 # Telegram
    make_config: Callable           # (buy/classic row offset, sell/inverted row offset) -> config
    offset_for: Callable            # (signal, o_buy, o_sell) -> offset that built this signal
    pullback_pct: float = 0.0
    directions: Tuple[logic.TradeDirection, ...] = (BUY, SELL)
    min_actionable: int = 5
    requires_overlap_case: bool = True


CONTRACTS: Dict[str, Contract] = {
    "Hammer": Contract("hammer", "logic", "Hammer", _hammer_cfg, _row_by_variant),
    "Doji": Contract("doji", "doji_logic", "Doji", _doji_cfg, _single_row),
    "Engulfing": Contract("engulfing", "engulfing_logic", "Engulfing", _engulfing_cfg, _row_by_direction),
    "Marubozu": Contract("marubozu", "marubozu_logic", "Marubozu", _marubozu_cfg, _row_by_direction),
    "Hammer with candles": Contract(
        hc.PATTERN_TYPE, "hwc_logic", "HWC", _hwc_cfg(0.0), _row_by_direction,
    ),
    "Hammer with candle 35%": Contract(
        hc.PATTERN_TYPE_35, "hwc35_logic", "HWC 35%", _hwc_cfg(35.0), _row_by_direction, 35.0,
    ),
}
ENGINES = ("logic", "doji_logic", "engulfing_logic", "hwc_logic", "hwc35_logic", "marubozu_logic")
PATTERNS = list(dashboard.PATTERN_REGISTRY)


# ---------------------------------------------------------------- synthetic market

def _synthetic_df(n: int = N_BARS, seed: int = 11) -> pl.DataFrame:
    """Random walk with a mix of hammer, inverted-hammer, doji and trend candles."""
    rng = random.Random(seed)
    t0 = datetime(2024, 1, 2, 0, 0)
    price = 2000.0
    rows = []
    for i in range(n):
        rng_size = rng.uniform(3.0, 12.0)
        kind = rng.random()
        if kind < 0.22:          # classic hammer: long lower wick
            body, upper = rng.uniform(0.08, 0.3), rng.uniform(0.0, 0.15)
        elif kind < 0.44:        # inverted hammer: long upper wick
            body, upper = rng.uniform(0.08, 0.3), None
        elif kind < 0.56:        # doji
            body, upper = rng.uniform(0.0, 0.05), rng.uniform(0.2, 0.75)
        else:                    # ordinary candle
            body, upper = rng.uniform(0.35, 0.9), None
        if upper is None:
            if kind < 0.44:
                lower = rng.uniform(0.0, 0.15)
                upper = 1.0 - body - lower
            else:
                upper = rng.uniform(0.0, 1.0 - body)
        lower = max(0.0, 1.0 - body - upper)
        green = rng.random() < 0.5
        o = price + rng.gauss(0.0, 0.4)
        c = o + body * rng_size if green else o - body * rng_size
        hi = max(o, c) + upper * rng_size
        lo = min(o, c) - lower * rng_size
        rows.append((t0 + timedelta(hours=i), round(o, 2), round(hi, 2), round(lo, 2), round(c, 2)))
        price = c + rng.gauss(0.0, 1.5)
    return pl.DataFrame({
        "datetime": [r[0] for r in rows],
        "open": [r[1] for r in rows],
        "high": [r[2] for r in rows],
        "low": [r[3] for r in rows],
        "close": [r[4] for r in rows],
    })


DF = _synthetic_df()
CANDLES = bt.df_to_candles(DF)


def _bt_config(ptype: str, strategy, *, stack=None, sessions=None, overlap=True) -> BacktestConfig:
    return BacktestConfig(
        pattern_type=ptype,
        strategy_config=strategy,
        indicator_stack=stack or IndicatorStackConfig(),
        timeframes_to_test=[TF_FOLDER],
        max_forward_candles=400,
        position_sizing_mode=PositionSizingMode.FIXED_RISK_USD,
        fixed_risk_usd=100.0,
        starting_capital=10000.0,
        allow_overlapping_trades=overlap,
        sessions_enabled=list(sessions or ["Asian", "London", "US"]),
    )


def _snap(sig) -> dict:
    return dict(
        signal_ts=sig.hammer_candle.timestamp,
        entry_ts=sig.entry_candle.timestamp,
        direction=sig.direction,
        entry=float(sig.entry_price),
        sl=float(sig.stop_loss),
        tp=float(sig.target),
        ignored=bool(sig.ignored),
        reason=str(sig.ignore_reason or ""),
        variant=str(getattr(sig, "pattern_variant", "") or ""),
        signal_entry=getattr(sig, "signal_entry_price", None),
        await_fill=bool(getattr(sig, "await_limit_fill", False)),
        sig=sig,
    )


def backtest_signals(ptype: str, strategy, *, stack=None, sessions=None) -> List[dict]:
    """Signals exactly as the backtest sees them after pattern + indicator + session filters."""
    captured: List[dict] = []
    real = bt.sessions.apply_session_and_time_filters

    def capture(signals, **kw):
        out = real(signals, **kw)
        captured.extend(_snap(s) for s in signals)
        return out

    cfg = _bt_config(ptype, strategy, stack=stack, sessions=sessions)
    with patch.object(bt, "load_candles_df", return_value=DF), \
         patch.object(bt.sessions, "apply_session_and_time_filters", side_effect=capture):
        bt.simulate_timeframe_outcomes(TF_FOLDER, cfg)
    return captured


def live_bar(ptype: str, strategy, i: int, *, stack=None, sessions=None):
    return live.find_bar_signal_outcome(
        CANDLES[:i], CANDLES[i], TF_LABEL, ptype, strategy,
        stack or IndicatorStackConfig(),
        sessions_enabled=list(sessions or ["Asian", "London", "US"]),
    )


def _same(a: dict, sig) -> bool:
    b = _snap(sig)
    return (
        a["direction"] == b["direction"]
        and a["ignored"] == b["ignored"]
        and abs(a["entry"] - b["entry"]) < 1e-9
        and abs(a["sl"] - b["sl"]) < 1e-9
        and abs(a["tp"] - b["tp"]) < 1e-9
    )


def _describe(d: Optional[dict]) -> str:
    if d is None:
        return "no signal"
    return (f"{d['direction'].value} entry={d['entry']:.2f} sl={d['sl']:.2f} tp={d['tp']:.2f} "
            f"{'IGNORED: ' + d['reason'] if d['ignored'] else 'actionable'}")


# ---------------------------------------------------------------- registry completeness

def test_every_registered_pattern_has_a_contract():
    missing = [p for p in PATTERNS if p not in CONTRACTS]
    assert not missing, (
        f"New pattern(s) {missing} in dashboard.PATTERN_REGISTRY have no contract. "
        "Add them to CONTRACTS in tests/test_pattern_contracts.py so backtest/Live/API "
        "parity and the signal maths are tested for them."
    )
    stale = [p for p in CONTRACTS if p not in PATTERNS]
    assert not stale, f"CONTRACTS lists patterns that are no longer registered: {stale}"
    for label in PATTERNS:
        assert dashboard.PATTERN_REGISTRY[label]["pattern_type"] == CONTRACTS[label].pattern_type


def test_engulfing_buy_uses_red_green_bodies_prior_context_and_pair_low_stop():
    t0 = datetime(2024, 1, 1)
    c = lambda i, o, h, l, close: logic.Candle(t0 + timedelta(hours=i), o, h, l, close)
    bars = [
        c(0, 110, 111, 99, 100), c(1, 105, 106, 94, 95),
        c(2, 100, 101, 89, 90), c(3, 89, 106, 88, 104), c(4, 104, 105, 100, 103),
    ]
    cfg = engulfing_logic.EngulfingConfig(buy_lookback_candles=2, sell_lookback_candles=2, enable_risk_limit=False, timeframe_settings=_tf())
    signals = engulfing_logic.run_strategy(bars, TF_LABEL, cfg)
    assert len(signals) == 1
    assert signals[0].direction == BUY and signals[0].pattern_variant == "BULLISH_ENGULFING"
    assert signals[0].stop_loss == 88  # C2 low is lower than C1 low.
    strict = copy.deepcopy(cfg)
    strict.buy_max_c2_body = 10.0
    assert engulfing_logic.run_strategy(bars, TF_LABEL, strict) == []
    decimal_cap = copy.deepcopy(cfg)
    decimal_cap.buy_max_c2_body = 15.25
    assert len(engulfing_logic.run_strategy(bars, TF_LABEL, decimal_cap)) == 1
    broken_context = list(bars)
    broken_context[1] = c(1, 105, 106, 94, 105)
    assert engulfing_logic.run_strategy(broken_context, TF_LABEL, cfg) == []
    no_context = copy.deepcopy(cfg)
    no_context.require_buy_context = False
    assert engulfing_logic.run_strategy(broken_context, TF_LABEL, no_context)


def test_engulfing_sell_uses_green_red_bodies_prior_context_and_pair_high_stop():
    t0 = datetime(2024, 1, 1)
    c = lambda i, o, h, l, close: logic.Candle(t0 + timedelta(hours=i), o, h, l, close)
    bars = [
        c(0, 90, 101, 89, 100), c(1, 95, 106, 94, 105),
        c(2, 100, 111, 99, 110), c(3, 111, 112, 94, 96), c(4, 96, 98, 90, 94),
    ]
    cfg = engulfing_logic.EngulfingConfig(buy_lookback_candles=2, sell_lookback_candles=2, enable_risk_limit=False, timeframe_settings=_tf())
    signals = engulfing_logic.run_strategy(bars, TF_LABEL, cfg)
    assert len(signals) == 1
    assert signals[0].direction == SELL and signals[0].pattern_variant == "BEARISH_ENGULFING"
    assert signals[0].stop_loss == 112  # C2 high is higher than C1 high.
    strict = copy.deepcopy(cfg)
    strict.sell_max_c2_body = 10.0
    assert engulfing_logic.run_strategy(bars, TF_LABEL, strict) == []
    broken_context = list(bars)
    broken_context[1] = c(1, 95, 106, 94, 95)
    assert engulfing_logic.run_strategy(broken_context, TF_LABEL, cfg) == []
    no_context = copy.deepcopy(cfg)
    no_context.require_sell_context = False
    assert engulfing_logic.run_strategy(broken_context, TF_LABEL, no_context)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_marubozu_side_body_bounds_and_wicks_are_independent(side):
    # Price-unit bounds are inclusive and accept silver-sized decimal bodies.
    c = logic.Candle(datetime(2024, 1, 1), 20.0, 20.26, 19.99, 20.25)
    if side == "sell":
        c = logic.Candle(c.timestamp, 20.25, 20.26, 19.99, 20.0)
    cfg = marubozu_logic.MarubozuConfig(**{
        f"{side}_min_body": .25, f"{side}_max_body": .25,
        f"{side}_max_upper_wick_pct": 4.0, f"{side}_max_lower_wick_pct": 4.0,
    })
    expected = BUY if side == "buy" else SELL
    assert marubozu_logic.marubozu_direction(c, cfg) == expected
    setattr(cfg, f"{'sell' if side == 'buy' else 'buy'}_max_body", .01)
    assert marubozu_logic.marubozu_direction(c, cfg) == expected
    setattr(cfg, f"{side}_min_body", .251)
    assert marubozu_logic.marubozu_direction(c, cfg) is None
    setattr(cfg, f"{side}_min_body", 0.0)
    setattr(cfg, f"{side}_max_body", .249)
    assert marubozu_logic.marubozu_direction(c, cfg) is None
    setattr(cfg, f"{side}_max_body", 0.0)
    setattr(cfg, f"{side}_max_upper_wick_pct", 2.0)
    assert marubozu_logic.marubozu_direction(c, cfg) is None


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("reference,anchor", [("C1 body midpoint", 105), ("C1 high", 111), ("C1 low", 99)])
@pytest.mark.parametrize("comparison", ["At or above", "At or below"])
def test_marubozu_context_compares_prior_closes_to_c1(side, reference, anchor, comparison):
    t = datetime(2024, 1, 1)
    signal = logic.Candle(t + timedelta(hours=1), 100, 111, 99, 110)
    direction = BUY if side == "buy" else SELL
    cfg = marubozu_logic.MarubozuConfig(**{
        f"{side}_lookback_candles": 1,
        f"{side}_context_reference": reference,
        f"{side}_context_comparison": comparison,
    })
    def prior(close):
        return logic.Candle(t, close, close+1, close-1, close)
    # Only the candle preceding C1 participates, with equality accepted.
    assert marubozu_logic._context_passes([prior(anchor), signal], 1, direction, cfg)
    good = anchor + (1 if comparison == "At or above" else -1)
    bad = anchor - (1 if comparison == "At or above" else -1)
    assert marubozu_logic._context_passes([prior(good), signal], 1, direction, cfg)
    assert not marubozu_logic._context_passes([prior(bad), signal], 1, direction, cfg)
    setattr(cfg, "require_buy_downtrend_context" if side == "buy" else "require_sell_uptrend_context", False)
    assert marubozu_logic._context_passes([prior(bad), signal], 1, direction, cfg)


@pytest.mark.parametrize("label", PATTERNS)
def test_api_preset_loads_the_same_pattern(label):
    got_label, ptype, cfg, _stack = strategy_from_preset({"pattern": label, "fields": {}})
    assert got_label == label
    assert ptype == CONTRACTS[label].pattern_type


def test_telegram_short_names_are_set_and_distinct():
    names = {label: short_strategy_name(label) for label in PATTERNS}
    for label, name in names.items():
        assert name == CONTRACTS[label].short_name
    assert len(set(names.values())) == len(names), f"two patterns share a Telegram name: {names}"


# ---------------------------------------------------------------- dispatch

def _spies(module) -> Tuple[list, list]:
    called: list = []
    patches = []
    for name in ENGINES:
        eng = getattr(module, name)

        def spy(*_a, _n=name, **_k):
            called.append(_n)
            return []
        patches.append(patch.object(eng, "run_strategy", side_effect=spy))
    return called, patches


@pytest.mark.parametrize("label", PATTERNS)
def test_backtest_and_live_call_only_the_patterns_own_engine(label):
    c = CONTRACTS[label]
    cfg = c.make_config(0.0, 0.0)
    for module, run in (
        (bt, lambda: bt.simulate_timeframe_outcomes(TF_FOLDER, _bt_config(c.pattern_type, cfg))),
        (live, lambda: live_bar(c.pattern_type, cfg, 20)),
    ):
        called, patches = _spies(module)
        with patch.object(bt, "load_candles_df", return_value=DF):
            for p in patches:
                p.start()
            try:
                run()
            finally:
                for p in patches:
                    p.stop()
        assert called == [c.engine], f"{module.__name__}: {label} ran {called}, expected [{c.engine!r}]"


# ---------------------------------------------------------------- Live == backtest, bar by bar

SCENARIOS = {
    "plain": dict(),
    "london_session_only": dict(sessions=["London"]),
    "ema_single": dict(stack=IndicatorStackConfig(ema=EMAConfig(enabled=True, fast_period=9, apply_trade_filter=True))),
    "ema_double": dict(stack=IndicatorStackConfig(ema=EMAConfig(enabled=True, mode=MODE_DOUBLE, fast_period=9, slow_period=21, rule=RULE_PAIR, apply_trade_filter=True))),
    "rsi_filter": dict(stack=IndicatorStackConfig(
        rsi=RSIConfig(enabled=True, period=14, buy_above=50.0, sell_below=50.0, apply_trade_filter=True),
    )),
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
@pytest.mark.parametrize("label", PATTERNS)
def test_live_finds_exactly_the_backtest_signals(label, scenario):
    c = CONTRACTS[label]
    cfg = c.make_config(0.0, 0.0)
    opts = SCENARIOS[scenario]
    by_bar: Dict = {}
    for s in backtest_signals(c.pattern_type, cfg, **opts):
        by_bar.setdefault(s["signal_ts"], []).append(s)

    warmup = max(3, int(getattr(cfg, "lookback_candles", 0) or 0) + 1)
    compared = actionable = filtered = 0
    mismatches = []
    for i in range(warmup, len(CANDLES)):
        signal_bar = CANDLES[i - 1].timestamp
        expected = by_bar.get(signal_bar, [])
        want_act = next((s for s in expected if not s["ignored"]), None)
        want_ign = next((s for s in reversed(expected) if s["ignored"]), None)
        act, ign = live_bar(c.pattern_type, cfg, i, **opts)
        compared += 1
        if want_act is not None:
            actionable += 1
            if act is None or not _same(want_act, act):
                mismatches.append(f"bar {signal_bar}: backtest {_describe(want_act)} | live "
                                  f"{_describe(_snap(act)) if act else _describe(_snap(ign)) if ign else 'none'}")
            continue
        if act is not None:
            mismatches.append(f"bar {signal_bar}: backtest {_describe(want_ign)} | live {_describe(_snap(act))}")
            continue
        if want_ign is not None:
            if scenario != "plain" and ("Session" in want_ign["reason"] or "RSI" in want_ign["reason"] or "EMA" in want_ign["reason"]):
                filtered += 1
            if ign is None or not _same(want_ign, ign):
                mismatches.append(f"bar {signal_bar}: backtest {_describe(want_ign)} | live "
                                  f"{_describe(_snap(ign)) if ign else 'none'}")
        elif ign is not None:
            mismatches.append(f"bar {signal_bar}: backtest none | live {_describe(_snap(ign))}")

    assert not mismatches, f"{label}/{scenario}: Live differs from backtest:\n" + "\n".join(mismatches[:10])
    assert actionable >= c.min_actionable, (
        f"{label}/{scenario}: only {actionable} tradable signals — fixture too weak"
    )
    if scenario != "plain":
        assert filtered >= 1, f"{label}/{scenario}: filter never rejected anything — test would be vacuous"


# ---------------------------------------------------------------- signal maths

@pytest.mark.parametrize("label", PATTERNS)
def test_signal_levels_obey_the_maths(label):
    c = CONTRACTS[label]
    sigs = [s for s in backtest_signals(c.pattern_type, c.make_config(0.0, 0.0)) if not s["ignored"]]
    assert {s["direction"] for s in sigs} == set(c.directions), (
        f"{label}: unexpected trade directions"
    )
    for s in sigs:
        base = s["signal_entry"] if s["await_fill"] else s["entry"]
        dist = abs(base - s["sl"])
        assert dist > 0
        if s["direction"] == BUY:
            assert s["sl"] < s["entry"] <= base + 1e-9 < s["tp"]
        else:
            assert s["sl"] > s["entry"] >= base - 1e-9 > s["tp"]
        assert abs(abs(s["tp"] - base) - RR * dist) < 1e-6, f"{label}: TP is not signal entry ± RR × risk"
        if c.pullback_pct:
            assert s["await_fill"]
            assert abs(abs(base - s["entry"]) - dist * c.pullback_pct / 100.0) < 1e-6
        else:
            assert not s["await_fill"], f"{label}: plain pattern must not wait for a limit fill"


@pytest.mark.parametrize("label", PATTERNS)
def test_max_sl_limit_rejects_exactly_the_signals_above_it(label):
    c = CONTRACTS[label]
    free = {(s["signal_ts"], s["direction"]): s
            for s in backtest_signals(c.pattern_type, c.make_config(0.0, 0.0)) if not s["ignored"]}

    def risk(s):
        return abs(s["entry"] - s["sl"])  # real trade risk: HWC35 checks its pullback entry

    risks = sorted(risk(s) for s in free.values())
    limit = risks[len(risks) // 2]
    cfg = copy.deepcopy(c.make_config(0.0, 0.0))
    cfg.enable_risk_limit = True
    cfg.timeframe_settings = {TF_LABEL: logic.TimeframeSetting(rr_multiple=RR, max_sl_usd=limit)}
    limited = {(s["signal_ts"], s["direction"]): s for s in backtest_signals(c.pattern_type, cfg)}
    rejected = kept = 0
    for key, s in free.items():
        got = limited.get(key)
        assert got is not None, f"{label}: signal at {key[0]} vanished instead of being ignored"
        if risk(s) > limit + 1e-9:
            assert got["ignored"] and "exceeds max" in got["reason"], (
                f"{label}: risk {risk(s):.2f} > max SL {limit:.2f} but {_describe(got)}"
            )
            rejected += 1
        elif risk(s) < limit - 1e-9:
            assert not got["ignored"], f"{label}: risk {risk(s):.2f} < max SL {limit:.2f} but {_describe(got)}"
            kept += 1
    assert rejected >= 3 and kept >= 3, f"{label}: limit not exercised (rejected {rejected}, kept {kept})"


@pytest.mark.parametrize("label", PATTERNS)
def test_min_sl_limit_rejects_exactly_the_signals_below_it_and_zero_changes_nothing(label):
    c = CONTRACTS[label]
    free_list = backtest_signals(c.pattern_type, c.make_config(0.0, 0.0))
    free = {(s["signal_ts"], s["direction"]): s for s in free_list if not s["ignored"]}

    def risk(s):
        return abs(s["entry"] - s["sl"])

    def with_limits(min_sl):
        cfg = copy.deepcopy(c.make_config(0.0, 0.0))
        cfg.enable_risk_limit = True
        cfg.timeframe_settings = {TF_LABEL: logic.TimeframeSetting(rr_multiple=RR, max_sl_usd=1e9, min_sl_usd=min_sl)}
        return cfg

    zero = backtest_signals(c.pattern_type, with_limits(0.0))
    def key_fields(sigs):
        return [(s["signal_ts"], s["direction"], s["entry"], s["sl"], s["tp"], s["ignored"]) for s in sigs]

    assert key_fields(zero) == key_fields(free_list), f"{label}: Min SL 0 changed the signals"

    limit = sorted(risk(s) for s in free.values())[len(free) // 2]
    limited = {(s["signal_ts"], s["direction"]): s for s in backtest_signals(c.pattern_type, with_limits(limit))}
    rejected = kept = 0
    for key, s in free.items():
        got = limited.get(key)
        assert got is not None, f"{label}: signal at {key[0]} vanished instead of being ignored"
        if risk(s) < limit - 1e-9:
            assert got["ignored"] and "below min SL" in got["reason"], (
                f"{label}: risk {risk(s):.2f} < min SL {limit:.2f} but {_describe(got)}"
            )
            rejected += 1
        elif risk(s) > limit + 1e-9:
            assert not got["ignored"], f"{label}: risk {risk(s):.2f} > min SL {limit:.2f} but {_describe(got)}"
            kept += 1
    assert rejected >= 3 and kept >= 3, f"{label}: limit not exercised (rejected {rejected}, kept {kept})"

    off = with_limits(limit)
    off.enable_risk_limit = False
    assert not any(s["ignored"] and "min SL" in s["reason"] for s in backtest_signals(c.pattern_type, off))

    live_hits = 0
    for i in range(30, N_BARS - 1):
        _act, ign = live_bar(c.pattern_type, with_limits(limit), i)
        if ign is not None and "below min SL" in str(ign.ignore_reason or ""):
            live_hits += 1
    assert live_hits >= 1, f"{label}: Live never applied the Min SL"


@pytest.mark.parametrize("label", PATTERNS)
def test_entry_offset_moves_entry_by_exactly_the_row_value(label):
    c = CONTRACTS[label]
    o_buy, o_sell = 1.25, -0.75
    base = {(s["signal_ts"], s["direction"]): s
            for s in backtest_signals(c.pattern_type, c.make_config(0.0, 0.0))}
    shifted = backtest_signals(c.pattern_type, c.make_config(o_buy, o_sell))
    matched = {BUY: 0, SELL: 0}
    for s in shifted:
        b = base.get((s["signal_ts"], s["direction"]))
        if b is None:
            continue
        want = c.offset_for(s["sig"], o_buy, o_sell)
        e0 = b["signal_entry"] if b["await_fill"] else b["entry"]
        e1 = s["signal_entry"] if s["await_fill"] else s["entry"]
        assert abs((e1 - e0) - want) < 1e-9, (
            f"{label} {s['direction'].value} ({s['variant']}): entry moved {e1 - e0:+.4f}, "
            f"expected the row offset {want:+g}"
        )
        assert abs(s["sl"] - b["sl"]) < 1e-9, f"{label}: candle-extreme SL must not move with the offset"
        matched[s["direction"]] += 1
    assert all(matched[direction] >= 3 for direction in c.directions), (
        f"{label}: too few matched signals {matched}"
    )


@pytest.mark.parametrize("label", PATTERNS)
def test_live_history_explains_each_signal_with_its_own_row(label):
    c = CONTRACTS[label]
    o_buy, o_sell = 1.25, -0.75
    cfg = c.make_config(o_buy, o_sell)
    sigs = backtest_signals(c.pattern_type, cfg)
    assert sigs
    for s in sigs:
        p = live_history.side_params(cfg, c.pattern_type, s["sig"])
        assert p is not None
        assert abs(p.entry_offset - c.offset_for(s["sig"], o_buy, o_sell)) < 1e-12, (
            f"{label} {s['direction'].value}: history shows offset {p.entry_offset}"
        )


FIXED_SL = 6.0


def _sell_row_fixed_stop(cfg):
    """SELL / inverted row uses a fixed stop, BUY / classic row keeps the candle extreme."""
    cfg = copy.deepcopy(cfg)
    if hasattr(cfg, "inverted_sl_mode"):
        cfg.inverted_sl_mode = logic.StopLossMode.FIXED_FROM_ENTRY
        cfg.inverted_sl_fixed_distance = FIXED_SL
    else:
        cfg.sl_mode = logic.StopLossMode.FIXED_FROM_ENTRY
        cfg.sl_fixed_distance = FIXED_SL
    return cfg


STOP_SETUPS = {
    "candle_extreme": lambda cfg: cfg,
    "sell_row_fixed": _sell_row_fixed_stop,
}


@pytest.mark.parametrize("setup", list(STOP_SETUPS))
@pytest.mark.parametrize("label", PATTERNS)
def test_stop_loss_is_rebuilt_from_the_history_row(label, setup):
    """
    SL = signal candle LOW (BUY) / HIGH (SELL) ∓ buffer, or signal entry ∓ fixed distance,
    using exactly the settings row Live history shows for that signal.
    """
    c = CONTRACTS[label]
    cfg = STOP_SETUPS[setup](c.make_config(0.0, 0.0))
    sigs = [s for s in backtest_signals(c.pattern_type, cfg) if not s["ignored"]]
    seen = {BUY: 0, SELL: 0}
    fixed_used = 0
    for s in sigs:
        sig = s["sig"]
        p = live_history.side_params(cfg, c.pattern_type, sig)
        is_buy = s["direction"] == BUY
        if c.pattern_type == "engulfing":
            c1 = sig.pattern_candle_1
            want = min(c1.low, sig.hammer_candle.low) if is_buy else max(c1.high, sig.hammer_candle.high)
            assert p.buffer_mode == logic.BufferMode.NONE
        elif p.sl_mode == logic.StopLossMode.FIXED_FROM_ENTRY:
            fixed_used += 1
            base = s["signal_entry"] if s["await_fill"] else s["entry"]
            want = base - p.sl_fixed_distance if is_buy else base + p.sl_fixed_distance
        else:
            assert p.buffer_mode == logic.BufferMode.FLAT_AMOUNT
            candle = sig.hammer_candle
            want = candle.low - p.sl_buffer_flat if is_buy else candle.high + p.sl_buffer_flat
        assert abs(s["sl"] - want) < 1e-9, (
            f"{label}/{setup} {s['direction'].value} ({s['variant'] or 'n/a'}) at {s['signal_ts']}: "
            f"SL {s['sl']:.4f}, history row gives {want:.4f} ({p.sl_mode.value})"
        )
        seen[s["direction"]] += 1
    assert all(seen[direction] >= 3 for direction in c.directions), (
        f"{label}/{setup}: too few signals {seen}"
    )
    if setup == "sell_row_fixed" and SELL in c.directions and c.pattern_type != "engulfing":
        assert fixed_used >= 3, f"{label}: fixed stop never exercised"


# ---------------------------------------------------------------- backtest trade accounting

@pytest.mark.parametrize("label", PATTERNS)
def test_backtest_trades_exit_at_their_levels_and_pnl_adds_up(label):
    c = CONTRACTS[label]
    cfg = _bt_config(c.pattern_type, c.make_config(0.0, 0.0), overlap=False)
    with patch.object(bt, "load_candles_df", return_value=DF):
        ledger, _ignored = bt.run_full_backtest(cfg)
    counts = {"WIN": 0, "LOSS": 0, "SKIPPED_OVERLAP": 0}
    for model in bt.ALL_EXIT_MODELS:
        last_exit = None
        for t in sorted(ledger, key=lambda t: t.entry_time):
            outcome, exit_px, exit_time, _bars = t.outcomes[model]
            sig = t.signal
            size, risk_usd, pnl = t.position_size[model], t.risk_usd[model], t.pnl[model]
            is_buy = sig.direction == BUY
            if outcome == TradeOutcome.SKIPPED_OVERLAP:
                assert size == 0 and pnl == 0
                counts["SKIPPED_OVERLAP"] += 1
                continue
            # Overlap off: a taken trade never starts before the previous one closed
            if last_exit is not None:
                assert t.entry_time >= last_exit, f"{label}/{model.value}: overlapping trades"
            if outcome == TradeOutcome.STILL_OPEN:
                last_exit = DF["datetime"][-1]
                continue
            last_exit = exit_time
            counts[outcome.value] += 1
            assert abs(risk_usd - 100.0) < 1e-9
            assert abs(size - 100.0 / sig.risk) < 1e-9
            move = (exit_px - sig.entry_price) if is_buy else (sig.entry_price - exit_px)
            assert abs(pnl - size * move) < 1e-6, f"{label}: P&L is not size × price move"
            if outcome == TradeOutcome.WIN:
                assert abs(exit_px - sig.target) < 1e-9, f"{label}: WIN must exit at TP"
                assert pnl > 0
            else:
                worse_or_at_sl = exit_px <= sig.stop_loss + 1e-9 if is_buy else exit_px >= sig.stop_loss - 1e-9
                assert worse_or_at_sl, f"{label}: LOSS must exit at SL or a worse gap"
                assert pnl < 0
    assert counts["WIN"] >= 3 and counts["LOSS"] >= 3, f"{label}: fixture too weak {counts}"
    if c.requires_overlap_case:
        assert counts["SKIPPED_OVERLAP"] >= 1, f"{label}: overlap filter never exercised {counts}"


@pytest.mark.parametrize("label", PATTERNS)
@pytest.mark.parametrize("direction", [BUY, SELL])
@pytest.mark.parametrize("feature", ["break_even", "trailing"])
def test_managed_stops_keep_each_exit_model_for_every_pattern(label, direction, feature):
    c = CONTRACTS[label]
    buy = direction == BUY
    t0 = datetime(2026, 1, 5)
    bars = [(100, 101, 99, 100), (100, 121, 89, 110), (110, 111, 109, 110)] if buy else [
        (100, 101, 99, 100), (100, 111, 79, 90), (90, 91, 89, 90)]
    df = pl.DataFrame({"datetime":[t0+timedelta(hours=i) for i in range(3)],
                       **{name:[row[j] for row in bars] for j,name in enumerate(("open","high","low","close"))}})
    candles = bt.df_to_candles(df)
    stop, target = (90, 120) if buy else (110, 80)
    sig = logic.TradeSignal(direction, candles[0], candles[1], 100, stop, 10, 2, target, "1h",
                            entry_rule="NEXT_CANDLE_OPEN")
    cfg = _bt_config(c.pattern_type, c.make_config(0,0), overlap=False)
    cfg.break_even_stop_enabled = feature == "break_even"
    cfg.trailing_stop_enabled = feature == "trailing"
    cfg.break_even_trigger_rr = cfg.trailing_break_even_rr = 100  # Never activates.
    with patch.object(bt, "load_candles_df", return_value=df), \
         patch.object(getattr(bt,c.engine), "run_strategy", return_value=[sig]):
        trades, ignored = bt.run_full_backtest(cfg)
    assert len(trades) == 1 and not ignored
    trade = trades[0]
    assert trade.outcomes[ExitModel.WORST_CASE][:2] == (TradeOutcome.LOSS, stop)
    assert trade.outcomes[ExitModel.BEST_CASE][:2] == (TradeOutcome.WIN, target)
    assert trade.outcomes[ExitModel.CANDLE_BIAS][:2] == (TradeOutcome.WIN, target)


@pytest.mark.parametrize("direction", [BUY, SELL])
@pytest.mark.parametrize("entry_offset", [0, -1])
def test_engulfing_actual_buffer_rejects_zero_or_wrong_side_target(direction, entry_offset):
    buy = direction == BUY
    t0 = datetime(2026,1,5)
    rows = [(100,101,90,99),(99,103,89,102),(89,92,88,90)]
    if not buy:
        rows = [(200-o,200-low,200-h,200-close) for o,h,low,close in rows]
    candles = [logic.Candle(t0+timedelta(hours=i),*row) for i,row in enumerate(rows)]
    cfg = engulfing_logic.EngulfingConfig(
        buy_lookback_candles=0, sell_lookback_candles=0, require_buy_context=False, require_sell_context=False,
        buy_entry_rule=logic.EntryRule.HAMMER_LOW, sell_entry_rule=logic.EntryRule.HAMMER_HIGH,
        buy_entry_offset=entry_offset, sell_entry_offset=-entry_offset,
        buy_buffer_mode=logic.BufferMode.FLAT_AMOUNT,sell_buffer_mode=logic.BufferMode.FLAT_AMOUNT,
        buy_sl_buffer_flat=2,sell_sl_buffer_flat=2,buy_actual_buffer=True,sell_actual_buffer=True,
        enable_risk_limit=False)
    sig, = engulfing_logic.run_strategy(candles,"1h",cfg)
    assert sig.ignored
    assert "Actual buffer" in sig.ignore_reason


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_engulfing_c1_bounds_ratio_cap_and_strict_close(side):
    from dataclasses import replace
    t = datetime(2024, 1, 1)
    def candle(o, h, l, c):
        # Mirror around 200 to exercise identical SELL boundaries.
        if side == 'sell':
            o, h, l, c = 200-o, 200-l, 200-h, 200-c
        return logic.Candle(t, o, h, l, c)
    c1 = candle(100, 101, 96, 98)  # Body 2, range 5 => 40%.
    c2 = candle(98, 102, 97, 100.6)  # Body 2.6 => exactly 1.30x.
    cfg = engulfing_logic.EngulfingConfig(**{
        f'{side}_min_c1_body': 2, f'{side}_max_c1_body': 2,
        f'{side}_min_c1_body_pct': 40, f'{side}_max_c1_body_pct': 40,
        f'{side}_max_body_ratio': 1.3,
    })
    expected = BUY if side == 'buy' else SELL
    assert engulfing_logic.engulfing_direction(c1, c2, cfg) == expected
    for field, value in [('min_c1_body', 2.01), ('max_c1_body', 1.99),
                         ('min_c1_body_pct', 40.01), ('max_c1_body_pct', 39.99),
                         ('max_body_ratio', 1.299)]:
        changed = copy.deepcopy(cfg)
        if field.startswith('min_'):
            setattr(changed, f'{side}_max_{field[4:]}', 0)
        elif field.startswith('max_') and field != 'max_body_ratio':
            setattr(changed, f'{side}_min_{field[4:]}', 0)
        setattr(changed, f'{side}_{field}', value)
        assert engulfing_logic.engulfing_direction(c1, c2, changed) is None
    # C2 can be larger but gap away from C1 open: close rule must reject it.
    gap = candle(96, 101, 95, 98.6)
    assert engulfing_logic.engulfing_direction(c1, gap, cfg) is None
    disabled = replace(cfg, **{f'{side}_require_close_beyond_c1_open': False})
    assert engulfing_logic.engulfing_direction(c1, gap, disabled) == expected
    equal_close = candle(97.4, 101, 96, 100)
    assert engulfing_logic.engulfing_direction(c1, equal_close, cfg) is None
    assert engulfing_logic.engulfing_direction(c1, candle(98,101,97,100), cfg) is None  # equal bodies
    # Different side's cap cannot alter this direction.
    setattr(cfg, f'{"sell" if side == "buy" else "buy"}_max_body_ratio', 1.01)
    assert engulfing_logic.engulfing_direction(c1, c2, cfg) == expected


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('reference,level', [('C1 low', 95), ('C1 high', 105), ('C1 body midpoint', 100)])
@pytest.mark.parametrize('comparison', ['At or above', 'At or below'])
def test_engulfing_context_reference_uses_c1_and_only_preceding_candles(side, reference, level, comparison):
    from trade_explain import context_candles, context_check
    t=datetime(2024,1,1)
    c=lambda i,o,h,l,close: logic.Candle(t+timedelta(hours=i),o,h,l,close)
    c1=c(2,101 if side=='buy' else 99,105,95,99 if side=='buy' else 101)
    c2=c(3,99 if side=='buy' else 101,104,96,103 if side=='buy' else 97)
    delta=1 if comparison=='At or above' else -1
    prior=[c(0,level,level+2,level-2,level+delta),c(1,level,level+2,level-2,level)]
    cfg=engulfing_logic.EngulfingConfig(**{f'{side}_context_reference':reference,
        f'{side}_context_comparison':comparison})
    direction=BUY if side=='buy' else SELL
    bars=prior+[c1,c2]
    assert engulfing_logic._context_passes(bars,2,direction,cfg)
    rows=[dict(datetime=x.timestamp,open=x.open,high=x.high,low=x.low,close=x.close) for x in bars]
    rule,ctx=context_candles(rows,3,2,side=='buy',cfg,'engulfing')
    assert reference in rule and [r['index'] for r in ctx]==[0,1]
    assert context_check(rows,3,2,side=='buy',cfg,'engulfing')[0]
    bars[1]=c(1,level,level+2,level-2,level-delta)
    assert not engulfing_logic._context_passes(bars,2,direction,cfg)


@pytest.mark.parametrize('kwargs', [dict(buy_max_body_ratio=1), dict(sell_max_body_ratio=-1),
    dict(buy_min_c1_body_pct=101), dict(sell_max_c1_body_pct=float('nan')),
    dict(buy_min_c1_body=3,buy_max_c1_body=2)])
def test_engulfing_rejects_invalid_new_bounds(kwargs):
    with pytest.raises(ValueError):
        engulfing_logic.EngulfingConfig(**kwargs)


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('quotes', [
    ('100.00', '99.98', '99.99', '100.01'),
    ('4379.14', '4376.55', '4376.56', '4379.15'),
    ('4255.33', '4250.47', '4250.49', '4255.35'),
    ('30.00', '29.98', '29.99', '30.01'),
])
def test_engulfing_equal_decimal_bodies_never_produce_a_signal(side, quotes):
    from decimal import Decimal
    values = [Decimal(v) for v in quotes]
    assert abs(values[1]-values[0]) == abs(values[3]-values[2])
    if side == 'sell':
        values = [Decimal('10000')-v for v in values]
    t = datetime(2026, 1, 5)
    def candle(i, o, c):
        return logic.Candle(t+timedelta(minutes=3*i), float(o), float(max(o,c)+Decimal('.2')),
                            float(min(o,c)-Decimal('.2')), float(c))
    c1, c2 = candle(0, *values[:2]), candle(1, *values[2:])
    next_bar = candle(2, values[3], values[3]+Decimal('.01'))
    cfg = engulfing_logic.EngulfingConfig(require_buy_context=False, require_sell_context=False,
                                         enable_risk_limit=False)
    assert engulfing_logic.engulfing_direction(c1, c2, cfg) is None
    assert engulfing_logic.run_strategy([c1, c2, next_bar], '3m', cfg) == []
    from trade_explain import _pattern_sections
    rows = [dict(datetime=c.timestamp, open=c.open, high=c.high, low=c.low, close=c.close)
            for c in [c1,c2,next_bar]]
    sections, checks = _pattern_sections(rows, 1, cfg, 'engulfing',
                                        dict(direction=side.upper(),timeframe='3min'))
    details = dict(sections[0][1])
    assert details['C2 body > C1 body'].endswith('FAIL')
    assert details['Detection replay'].startswith('FAIL')


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('step', ['-0.01', '0.00', '0.01', '-0.00000001', '0.00000001'])
def test_engulfing_decimal_body_comparison_preserves_one_tick_differences(side, step):
    from decimal import Decimal
    o1, c1 = Decimal('4379.14'), Decimal('4376.55')
    o2 = c1 + Decimal('.02')
    c2 = o2 + (o1-c1) + Decimal(step)
    if side == 'sell':
        o1,c1,o2,c2 = [Decimal('10000')-x for x in (o1,c1,o2,c2)]
    t = datetime(2026,1,5)
    def candle(i,o,c):
        return logic.Candle(t+timedelta(minutes=3*i),float(o),float(max(o,c)+Decimal('.2')),
                            float(min(o,c)-Decimal('.2')),float(c))
    a,b = candle(0,o1,c1),candle(1,o2,c2)
    cfg = engulfing_logic.EngulfingConfig(require_buy_context=False,require_sell_context=False,
                                         enable_risk_limit=False)
    expected = (BUY if side=='buy' else SELL) if Decimal(step)>0 else None
    if step == '0.01':
        # Exact inclusive decimal bounds must still accept a truly larger C2.
        setattr(cfg, f'{side}_min_c1_body', 2.59)
        setattr(cfg, f'{side}_max_c1_body', 2.59)
        setattr(cfg, f'{side}_min_c2_body', 2.60)
        setattr(cfg, f'{side}_max_c2_body', 2.60)
        from trade_explain import _pattern_sections
        next_bar = candle(2,c2,c2+Decimal('.01'))
        rows = [dict(datetime=c.timestamp,open=c.open,high=c.high,low=c.low,close=c.close)
                for c in [a,b,next_bar]]
        sections, _ = _pattern_sections(rows,1,cfg,'engulfing',
                                       dict(direction=side.upper(),timeframe='3min'))
        details = dict(sections[0][1])
        assert details['C2 body cap'].endswith('PASS')
        assert details['C2 body minimum'].endswith('PASS')
        assert details['Detection replay']=='PASS'
    assert engulfing_logic.engulfing_direction(a,b,cfg) == expected
    signals = engulfing_logic.run_strategy([a,b,candle(2,c2,c2+Decimal('.01'))],'3m',cfg)
    assert len(signals)==int(expected is not None)
