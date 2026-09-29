"""
Shared engine, hand-made candles, all four patterns (Hammer, HWC, HWC35, Doji).

Only signal generation differs per pattern: each scenario patches the chosen
pattern's run_strategy to return fixed signals (HWC35 = 35% pullback limit),
then runs the real run_full_backtest path — fills, SL/TP scan, overlap,
sizing — and checks the ledger invariants on every run.

Levels (BUY): signal entry 100, SL 90, RR 2 → TP 120; HWC35 limit 96.5.
SELL is the mirror image around 100 (SL 110, TP 80, HWC35 limit 103.5).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import polars as pl
import pytest

import backtest as bt
import doji_logic
import hammer_context_logic as hc
import logic
from backtest import BacktestConfig, ExitModel, PositionSizingMode, TradeOutcome

T0 = datetime(2024, 1, 2, 3, 0)
BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL
WIN, LOSS = TradeOutcome.WIN, TradeOutcome.LOSS
SKIP, OPEN = TradeOutcome.SKIPPED_OVERLAP, TradeOutcome.STILL_OPEN
WORST, BEST, BIAS = ExitModel.WORST_CASE, ExitModel.BEST_CASE, ExitModel.CANDLE_BIAS
PATTERNS = ["hammer", "hwc", "hwc35", "doji"]
_ENGINES = {"hammer": "logic", "hwc": "hwc_logic", "hwc35": "hwc35_logic", "doji": "doji_logic"}

FILLER = (100.0, 100.5, 99.5, 100.2)
SIGNAL = (100.0, 100.5, 90.5, 100.0)
ENTRY = (100.0, 101.0, 96.0, 100.5)  # opens at 100, trades down through the 96.5 limit


def _ts(i: int) -> datetime:
    return T0 + timedelta(hours=i)


def _mirror(bars):
    return [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in bars]


def _strategy(pattern: str):
    if pattern == "hammer":
        return "hammer", logic.StrategyConfig()
    if pattern == "hwc":
        return hc.PATTERN_TYPE, hc.HammerContextConfig()
    if pattern == "hwc35":
        return hc.PATTERN_TYPE_35, hc.HammerContextConfig(entry_pullback_pct=35.0)
    return "doji", doji_logic.DojiStrategyConfig()


def _cfg(pattern: str, *, overlap: bool = False) -> BacktestConfig:
    pattern_type, strategy = _strategy(pattern)
    return BacktestConfig(
        strategy_config=strategy,
        pattern_type=pattern_type,
        symbol="XAUUSD",
        data_root="data",
        start_date=datetime(2024, 1, 1),
        end_date=datetime(2024, 2, 1),
        timeframes_to_test=["1hour"],
        max_forward_candles=50,
        position_sizing_mode=PositionSizingMode.FIXED_RISK_USD,
        fixed_risk_usd=100.0,
        starting_capital=10000.0,
        allow_overlapping_trades=overlap,
        sessions_enabled={"Asian": True, "London": True, "US": True},
    )


def _signal(pattern: str, direction, sig_idx: int, bars) -> logic.TradeSignal:
    """Fixed levels; entry candle = bar after the signal bar (next-open entry)."""
    is_buy = direction == BUY
    base, sl = 100.0, (90.0 if is_buy else 110.0)
    tp = 120.0 if is_buy else 80.0
    o, h, l, c = bars[sig_idx]
    no, nh, nl, nc = bars[sig_idx + 1]
    limit = pattern == "hwc35"
    entry = (96.5 if is_buy else 103.5) if limit else base
    return logic.TradeSignal(
        direction=direction,
        hammer_candle=logic.Candle(_ts(sig_idx), o, h, l, c),
        entry_candle=logic.Candle(_ts(sig_idx + 1), no, nh, nl, nc),
        entry_price=entry, stop_loss=sl, risk=abs(entry - sl), rr_multiple=2.0,
        target=tp, timeframe="1h",
        await_limit_fill=limit,
        signal_entry_price=base if limit else None,
        entry_pullback_pct=35.0 if limit else None,
        entry_rule=logic.EntryRule.NEXT_CANDLE_OPEN.value,
    )


def _run(pattern: str, bars, signals, *, overlap: bool = False):
    """signals: [(direction, signal_bar_index)]. Returns (ledger, config)."""
    df = pl.DataFrame({
        "datetime": [_ts(i) for i in range(len(bars))],
        "open": [b[0] for b in bars], "high": [b[1] for b in bars],
        "low": [b[2] for b in bars], "close": [b[3] for b in bars],
    })

    def chosen(*_a, **_k):
        return [_signal(pattern, d, i, bars) for d, i in signals]

    def other(*_a, **_k):
        raise AssertionError("wrong pattern engine called")

    cfg = _cfg(pattern, overlap=overlap)
    patches = [patch.object(bt, "load_candles_df", return_value=df)]
    for p, attr in _ENGINES.items():
        patches.append(patch.object(getattr(bt, attr), "run_strategy",
                                    side_effect=chosen if p == pattern else other))
    for p in patches:
        p.start()
    try:
        ledger, ignored = bt.run_full_backtest(cfg)
    finally:
        for p in patches:
            p.stop()
    assert ignored == [], [s.ignore_reason for s in ignored]
    assert bt.check_ledger_invariants(ledger, cfg) == []
    for m in ExitModel:
        outs = [t.outcomes[m][0] for t in ledger]
        taken = sum(o in (WIN, LOSS) for o in outs)
        assert len(ledger) == len(signals) == taken + outs.count(SKIP) + outs.count(OPEN)
    return ledger, cfg


def _levels(direction):
    return (90.0, 120.0) if direction == BUY else (110.0, 80.0)


def _scenario(bars, direction):
    return bars if direction == BUY else _mirror(bars)


# --------------------------------------------------------------------------- TP / SL

@pytest.mark.parametrize("pattern", PATTERNS)
@pytest.mark.parametrize("direction", [BUY, SELL])
def test_tp_hit_closes_the_trade_as_a_win(pattern, direction):
    bars = _scenario([FILLER, SIGNAL, ENTRY, (100.5, 121.0, 99.0, 120.5), (120, 125, 119, 124)], direction)
    ledger, _ = _run(pattern, bars, [(direction, 1)])
    _sl, tp = _levels(direction)
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (WIN, tp, _ts(3), 2), (pattern, m)


@pytest.mark.parametrize("pattern", PATTERNS)
@pytest.mark.parametrize("direction", [BUY, SELL])
def test_sl_hit_closes_the_trade_as_a_loss(pattern, direction):
    bars = _scenario([FILLER, SIGNAL, ENTRY, (100.5, 101.0, 89.0, 89.5), (89, 125, 88, 124)], direction)
    ledger, _ = _run(pattern, bars, [(direction, 1)])
    sl, _tp = _levels(direction)
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (LOSS, sl, _ts(3), 2), (pattern, m)


@pytest.mark.parametrize("pattern", PATTERNS)
@pytest.mark.parametrize("direction", [BUY, SELL])
def test_tp_on_the_entry_bar_closes_there_and_a_later_sl_is_ignored(pattern, direction):
    # Entry bar spikes through TP and closes back near the entry; the next bar hits SL.
    bars = _scenario([FILLER, SIGNAL, (100.0, 121.0, 96.0, 101.0), (101.0, 102.0, 85.0, 86.0)], direction)
    ledger, _ = _run(pattern, bars, [(direction, 1)])
    _sl, tp = _levels(direction)
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (WIN, tp, _ts(2), 1), (pattern, m)


@pytest.mark.parametrize("pattern", PATTERNS)
@pytest.mark.parametrize("direction", [BUY, SELL])
@pytest.mark.parametrize("closes_with_trade", [True, False])
def test_sl_and_tp_on_the_same_bar_under_all_three_models(pattern, direction, closes_with_trade):
    both = (95.0, 121.0, 89.0, 120.0) if closes_with_trade else (105.0, 121.0, 89.0, 91.0)
    bars = _scenario([FILLER, SIGNAL, ENTRY, both, FILLER], direction)
    ledger, _ = _run(pattern, bars, [(direction, 1)])
    sl, tp = _levels(direction)
    out = ledger[0].outcomes
    assert out[WORST] == (LOSS, sl, _ts(3), 2)
    assert out[BEST] == (WIN, tp, _ts(3), 2)
    assert out[BIAS] == ((WIN, tp, _ts(3), 2) if closes_with_trade else (LOSS, sl, _ts(3), 2))


# --------------------------------------------------------------------------- overlap

_OVERLAP_BARS = [
    FILLER, SIGNAL, ENTRY,                 # A: signal 1, entry 2
    (100.0, 101.0, 96.0, 100.0),           # B: entry 3 (A still open)
    (100.0, 101.0, 97.0, 100.5),
    (100.5, 121.0, 99.0, 120.0),           # A and B hit TP
    FILLER,
]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_real_overlap_is_skipped_when_overlap_is_off(pattern):
    ledger, _ = _run(pattern, _OVERLAP_BARS, [(BUY, 1), (BUY, 2)])
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (WIN, 120.0, _ts(5), 4)
        assert ledger[1].outcomes[m][0] == SKIP, (pattern, m)


@pytest.mark.parametrize("pattern", PATTERNS)
def test_same_overlap_is_taken_when_overlap_is_on(pattern):
    ledger, _ = _run(pattern, _OVERLAP_BARS, [(BUY, 1), (BUY, 2)], overlap=True)
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (WIN, 120.0, _ts(5), 4)
        assert ledger[1].outcomes[m] == (WIN, 120.0, _ts(5), 3)


_SAME_BAR = [
    FILLER, SIGNAL, ENTRY,                 # A: signal 1, entry 2
    (100.5, 101.0, 97.0, 100.0),           # B signal
    (100.0, 121.0, 96.0, 120.0),           # A exits at TP; B's entry bar (opens at 100)
    (100.0, 101.0, 96.0, 100.5),           # C: entry after A closed
    (100.5, 121.0, 99.0, 120.0),
    FILLER,
]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_signal_entering_on_the_bar_a_trade_closes_is_skipped(pattern):
    """
    Documented behaviour: the previous trade exits somewhere inside its exit bar,
    so it is still open at that bar's open (market entry) and at a limit fill
    between the open and a TP beyond it — B is SKIPPED_OVERLAP. The next signal
    (C, entering after the exit bar) is taken.
    """
    ledger, _ = _run(pattern, _SAME_BAR, [(BUY, 1), (BUY, 3), (BUY, 4)])
    for m in ExitModel:
        assert ledger[0].outcomes[m] == (WIN, 120.0, _ts(4), 3)
        assert ledger[1].outcomes[m][0] == SKIP, (pattern, m)
        assert ledger[2].outcomes[m] == (WIN, 120.0, _ts(6), 2)


# --------------------------------------------------------------------------- max SL

def test_max_sl_rejects_on_price_distance_for_every_pattern():
    tf = lambda mx: {"1h": logic.TimeframeSetting(2.0, mx)}  # noqa: E731
    sig = logic.Candle(_ts(1), 100.0, 103.5, 90.0, 102.0)
    nxt = logic.Candle(_ts(2), 100.0, 101.0, 99.0, 100.5)
    flat = dict(buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=0.0)

    # Hammer: entry 100 (next open), SL 90 → risk 10.
    for mx, rejected in ((9.99, True), (10.0, False)):
        cfg = logic.StrategyConfig(entry_rule=logic.EntryRule.NEXT_CANDLE_OPEN, timeframe_settings=tf(mx), **flat)
        s = logic.build_trade_signal(logic.check_hammer(sig, cfg), nxt, "1h", cfg)
        assert s.direction == BUY and abs(s.risk - 10.0) < 1e-9
        assert s.ignored is rejected and (not rejected or "Risk ($10.00) exceeds max" in s.ignore_reason)

    # HWC: market entry 100, SL 90 → risk 10.
    for mx, rejected in ((9.99, True), (10.0, False)):
        cfg = hc.HammerContextConfig(timeframe_settings=tf(mx), **flat)
        s = hc.build_context_signal(BUY, sig, nxt, "1h", cfg)
        assert s.ignored is rejected

    # HWC35: real trade risk = pullback entry 96.5 − SL 90 = 6.5 (signal risk is 10).
    for mx, rejected in ((6.49, True), (6.5, False), (8.0, False)):
        cfg = hc.HammerContextConfig(entry_pullback_pct=35.0, timeframe_settings=tf(mx), **flat)
        s = hc.build_context_signal(BUY, sig, nxt, "1h", cfg)
        assert abs(s.entry_price - 96.5) < 1e-9 and abs(s.target - 120.0) < 1e-9
        assert s.ignored is rejected, mx
        if rejected:
            assert "Risk ($6.50)" in s.ignore_reason

    # Doji: entry 100, SL at the doji low 95 → risk 5.
    doji = logic.Candle(_ts(1), 100.0, 105.0, 95.0, 100.1)
    for mx, rejected in ((4.99, True), (5.0, False)):
        cfg = doji_logic.DojiStrategyConfig(
            doji_direction_mode=doji_logic.DojiDirectionMode.FIXED_BUY, timeframe_settings=tf(mx), **flat,
        )
        s = doji_logic.build_trade_signal(doji_logic.check_doji(doji, cfg), nxt, "1h", cfg)
        assert s.direction == BUY and abs(s.risk - 5.0) < 1e-9
        assert s.ignored is rejected


# --------------------------------------------------------------------------- float noise

def test_levels_carry_no_float_noise_so_an_exact_tp_touch_counts():
    """Entry 2000.3, SL 1995.1, RR 1.6: raw maths gives TP 2008.6200000000001 (a bar high of
    2008.62 would miss it); every pattern must produce exactly 2008.62."""
    tf = {"1h": logic.TimeframeSetting(1.6, 500.0)}
    flat = dict(buffer_mode=logic.BufferMode.FLAT_AMOUNT, sl_buffer_flat=0.0, timeframe_settings=tf)
    hammer = logic.Candle(_ts(1), 2005.1, 2008.6, 1995.1, 2007.1)
    doji = logic.Candle(_ts(1), 2000.0, 2004.9, 1995.1, 2000.1)
    nxt = logic.Candle(_ts(2), 2000.3, 2001.0, 1999.0, 2000.5)

    h_cfg = logic.StrategyConfig(entry_rule=logic.EntryRule.NEXT_CANDLE_OPEN, **flat)
    d_cfg = doji_logic.DojiStrategyConfig(doji_direction_mode=doji_logic.DojiDirectionMode.FIXED_BUY, **flat)
    built = {
        "hammer": logic.build_trade_signal(logic.check_hammer(hammer, h_cfg), nxt, "1h", h_cfg),
        "hwc": hc.build_context_signal(BUY, hammer, nxt, "1h", hc.HammerContextConfig(**flat)),
        "hwc35": hc.build_context_signal(BUY, hammer, nxt, "1h",
                                         hc.HammerContextConfig(entry_pullback_pct=35.0, **flat)),
        "doji": doji_logic.build_trade_signal(doji_logic.check_doji(doji, d_cfg), nxt, "1h", d_cfg),
    }
    for pattern, s in built.items():
        assert s.direction == BUY and s.stop_loss == 1995.1, pattern
        assert s.target == 2008.62, (pattern, repr(s.target))
        assert s.entry_price == (1998.48 if pattern == "hwc35" else 2000.3), (pattern, repr(s.entry_price))
    # The engine's touch test is high >= TP: a bar high of exactly 2008.62 closes the trade.
    out = bt.resolve_all_exit_models_for_trade(
        direction=BUY, sl=1995.1, target=built["hammer"].target,
        future_high=pl.Series([2008.62]).to_numpy(), future_low=pl.Series([1999.0]).to_numpy(),
        future_open=pl.Series([2000.3]).to_numpy(), future_close=pl.Series([2005.0]).to_numpy(),
        future_timestamps=[_ts(2)], max_scan=5,
    )
    assert all(out[m] == (WIN, 2008.62, _ts(2), 1) for m in ExitModel)


# --------------------------------------------------------------------------- determinism

def _fingerprint(ledger):
    return [
        (t.timeframe_folder, t.entry_time, float(t.signal.entry_price),
         tuple((m.value, t.outcomes[m], round(float(t.pnl[m]), 10)) for m in ExitModel))
        for t in ledger
    ]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_same_input_twice_gives_identical_output(pattern):
    runs = [_fingerprint(_run(pattern, _SAME_BAR, [(BUY, 1), (BUY, 3), (BUY, 4)])[0]) for _ in range(2)]
    assert runs[0] == runs[1]


# --------------------------------------------------------------------------- start date

def _write_random_walk(root, n=2400, seed=7):
    import random
    rnd = random.Random(seed)
    folder = root / "XAUUSD" / "1hour" / "2024"
    folder.mkdir(parents=True)
    t, px = datetime(2024, 1, 1), 2000.0
    lines = ["datetime,open,high,low,close,volume"]
    for _ in range(n):
        o = px
        c = round(o + rnd.gauss(0, 2.0), 2)
        h = round(max(o, c) + abs(rnd.gauss(0, 1.5)), 2)
        l = round(min(o, c) - abs(rnd.gauss(0, 1.5)), 2)
        lines.append(f"{t:%Y-%m-%d %H:%M:%S},{o},{h},{l},{c},{rnd.randint(50, 500)}")
        t, px = t + timedelta(hours=1), c
    (folder / "XAUUSD_1hour_2024.csv").write_text("\n".join(lines) + "\n")


@pytest.mark.parametrize("indicators", [False, True])
@pytest.mark.parametrize("pattern", PATTERNS)
def test_a_days_trades_do_not_depend_on_how_much_earlier_history_the_run_starts_with(
        tmp_path, pattern, indicators):
    _write_random_walk(tmp_path)
    day = datetime(2024, 3, 20)
    runs = []
    for start in (day, day - timedelta(days=7), day - timedelta(days=45)):
        cfg = _cfg(pattern, overlap=True)
        cfg.data_root = str(tmp_path)
        cfg.start_date, cfg.end_date = start, day + timedelta(days=5)
        if indicators:
            cfg.indicator_stack.rsi.enabled = True
            cfg.indicator_stack.rsi.period = 7
            cfg.indicator_stack.rsi.buy_above, cfg.indicator_stack.rsi.sell_below = 47.0, 53.0
            cfg.indicator_stack.rolling_vwap.enabled = True
        ledger, ignored = bt.run_full_backtest(cfg)
        assert all(t.signal.hammer_candle.timestamp >= start for t in ledger)
        assert all(s.hammer_candle.timestamp >= start for s in ignored)
        rows = sorted(
            (t.signal.hammer_candle.timestamp, t.signal.direction.value, float(t.signal.entry_price),
             float(t.signal.stop_loss), float(t.signal.target), tuple(t.outcomes[m] for m in ExitModel))
            for t in ledger if t.signal.hammer_candle.timestamp >= day)
        dropped = sorted((s.hammer_candle.timestamp, s.direction.value, s.ignore_reason)
                         for s in ignored if s.hammer_candle.timestamp >= day)
        runs.append((rows, dropped))
    assert runs[0][0] or runs[0][1], "no signals in the compared window"
    assert runs[0] == runs[1] == runs[2]


# --------------------------------------------------------------------------- signal accounting

@pytest.mark.parametrize("pattern", PATTERNS)
def test_signal_whose_entry_bar_is_not_in_the_data_is_ignored_with_a_reason(pattern):
    bars = [FILLER, SIGNAL, ENTRY, FILLER, FILLER]
    df = pl.DataFrame({
        "datetime": [_ts(i) for i in range(len(bars))],
        "open": [b[0] for b in bars], "high": [b[1] for b in bars],
        "low": [b[2] for b in bars], "close": [b[3] for b in bars],
    })
    sig = _signal(pattern, BUY, 1, bars)
    sig.entry_candle = logic.Candle(_ts(1) + timedelta(minutes=30), *ENTRY)
    patches = [patch.object(bt, "load_candles_df", return_value=df)]
    patches += [patch.object(getattr(bt, attr), "run_strategy", return_value=[sig] if p == pattern else [])
                for p, attr in _ENGINES.items()]
    for p in patches:
        p.start()
    try:
        ledger, ignored = bt.run_full_backtest(_cfg(pattern))
    finally:
        for p in patches:
            p.stop()
    assert ledger == []
    assert ignored == [sig] and "not found in the 1hour candle data" in sig.ignore_reason


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("pattern", PATTERNS)
def test_every_detected_signal_is_a_ledger_row_or_ignored_with_a_reason(tmp_path, pattern, overlap):
    _write_random_walk(tmp_path)
    cfg = _cfg(pattern, overlap=overlap)
    cfg.data_root = str(tmp_path)
    cfg.start_date, cfg.end_date = datetime(2024, 1, 20), datetime(2024, 4, 10)
    cfg.indicator_stack.rsi.enabled = True
    cfg.indicator_stack.rsi.period = 7
    cfg.indicator_stack.rsi.buy_above, cfg.indicator_stack.rsi.sell_below = 47.0, 53.0
    cfg.indicator_stack.rolling_vwap.enabled = True
    engine = getattr(bt, _ENGINES[pattern])
    detected = []
    real = engine.run_strategy

    def spy(*a, **k):
        out = real(*a, **k)
        detected.extend(out)
        return out

    with patch.object(engine, "run_strategy", side_effect=spy):
        ledger, ignored = bt.run_full_backtest(cfg)
    want = sorted((s.hammer_candle.timestamp, s.direction.value) for s in detected
                  if s.hammer_candle.timestamp >= cfg.start_date)
    got = sorted([(t.signal.hammer_candle.timestamp, t.signal.direction.value) for t in ledger]
                 + [(s.hammer_candle.timestamp, s.direction.value) for s in ignored])
    assert want and got == want
    assert all(s.ignore_reason for s in ignored)
    if overlap:
        assert all(t.outcomes[m][0] != SKIP for t in ledger for m in ExitModel)
