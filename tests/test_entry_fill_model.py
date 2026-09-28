"""Entries priced away from the market only fill once price trades there."""

from datetime import datetime, timedelta

import numpy as np

import backtest as bt
import logic
from backtest import (
    ENTRY_FILL_LIMIT,
    ENTRY_FILL_STOP,
    ExitModel,
    TradeOutcome,
    find_entry_fill,
    resolve_all_exit_models_for_trade,
)
from logic import TradeDirection

BUY, SELL = TradeDirection.BUY, TradeDirection.SELL


def _fill(direction, px, sl, tp, ref, bars):
    arr = np.array(bars, dtype=float)
    return find_entry_fill(
        direction, px, sl, tp, ref, arr[:, 1], arr[:, 2], arr[:, 0], 0, len(bars),
    )


# ---- find_entry_fill ------------------------------------------------------

def test_buy_limit_fills_mid_bar_when_low_reaches_it():
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 103, 99.5, 101)]) == (0, 100.0, ENTRY_FILL_LIMIT, True)


def test_buy_limit_gap_through_fills_at_better_open():
    got = _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 102.5, 101, 101.5), (99.8, 101, 99.5, 100)])
    assert got == (1, 99.8, ENTRY_FILL_LIMIT, False)


def test_buy_limit_abandoned_when_bar_opens_past_stop():
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 102.5, 101, 101.5), (98.5, 99, 98, 98.5)]) is None


def test_limit_never_touched_is_not_filled():
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 104, 101, 103), (103, 105, 102, 104)]) is None
    assert _fill(SELL, 104.0, 105.0, 101.0, 102.0, [(102, 103.5, 101, 103)]) is None


def test_sell_limit_mirrors_buy_limit():
    assert _fill(SELL, 104.0, 105.0, 101.0, 102.0, [(102, 104.5, 101.5, 103)]) == (0, 104.0, ENTRY_FILL_LIMIT, True)
    assert _fill(SELL, 104.0, 105.0, 101.0, 102.0, [(102, 103, 101.5, 102.5), (104.3, 104.6, 103, 103.5)]) == (
        1, 104.3, ENTRY_FILL_LIMIT, False,
    )


def test_buy_stop_fills_mid_bar_when_high_reaches_it():
    assert _fill(BUY, 102.0, 98.0, 106.0, 100.0, [(100, 102.5, 99.5, 102)]) == (0, 102.0, ENTRY_FILL_STOP, True)


def test_buy_stop_gap_through_fills_at_worse_open():
    got = _fill(BUY, 102.0, 98.0, 106.0, 100.0, [(100, 101, 99.5, 100.5), (103.0, 104, 102.5, 103.5)])
    assert got == (1, 103.0, ENTRY_FILL_STOP, False)


def test_buy_stop_cancelled_when_bar_opens_at_or_past_target():
    assert _fill(BUY, 102.0, 98.0, 106.0, 100.0, [(100, 101, 99.5, 100.5), (106.5, 107, 106, 106.5)]) is None


def test_buy_stop_cancelled_when_stop_loss_trades_first():
    assert _fill(BUY, 102.0, 98.0, 106.0, 100.0, [(100, 101, 97.5, 99), (99, 103, 98.5, 102)]) is None
    assert _fill(BUY, 102.0, 98.0, 106.0, 100.0, [(100, 101, 99, 100), (97, 99, 96, 98)]) is None


def test_sell_stop_mirrors_buy_stop():
    assert _fill(SELL, 98.0, 102.0, 94.0, 100.0, [(100, 100.5, 97.5, 98)]) == (0, 98.0, ENTRY_FILL_STOP, True)
    assert _fill(SELL, 98.0, 102.0, 94.0, 100.0, [(100, 100.5, 99, 99.5), (97.0, 97.5, 96, 96.5)]) == (
        1, 97.0, ENTRY_FILL_STOP, False,
    )
    assert _fill(SELL, 98.0, 102.0, 94.0, 100.0, [(100, 102.5, 99, 101)]) is None


def test_fill_search_respects_max_bars():
    arr = np.array([(102, 104, 101, 103)] * 5 + [(102, 103, 99, 100)], dtype=float)
    kw = dict(highs=arr[:, 1], lows=arr[:, 2], opens=arr[:, 0], start_idx=0)
    assert find_entry_fill(BUY, 100.0, 99.0, 105.0, 102.0, max_bars=5, **kw) is None
    assert find_entry_fill(BUY, 100.0, 99.0, 105.0, 102.0, max_bars=6, **kw) == (5, 100.0, ENTRY_FILL_LIMIT, True)


def test_limit_cancelled_once_target_trades_before_the_fill():
    # BUY limit 100 / SL 99 / TP 103 placed at 102: bar 0 reaches TP unfilled → cancelled
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 103.5, 101, 102.5), (102, 102.5, 99.5, 100)]) is None
    # A bar opening at/through TP before the fill → cancelled
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 102.5, 101, 101.5), (103.5, 104, 99.5, 100)]) is None
    assert _fill(SELL, 104.0, 105.0, 101.0, 102.0, [(102, 102.5, 100.5, 101), (102, 104.5, 101.5, 104)]) is None
    # Fill and TP on the same bar: the fill stands (the resolver handles that bar)
    assert _fill(BUY, 100.0, 99.0, 103.0, 102.0, [(102, 103.5, 99.5, 103)]) == (0, 100.0, ENTRY_FILL_LIMIT, True)


# ---- first bar of a stop fill ---------------------------------------------

def _resolve(direction, sl, tp, bars, **kw):
    arr = np.array(bars, dtype=float)
    ts = [datetime(2026, 1, 1) + timedelta(hours=i) for i in range(len(bars))]
    return resolve_all_exit_models_for_trade(
        direction=direction, sl=sl, target=tp,
        future_open=arr[:, 0], future_high=arr[:, 1], future_low=arr[:, 2], future_close=arr[:, 3],
        future_timestamps=ts, max_scan=len(bars), **kw,
    )


def test_stop_fill_first_bar_counts_target_but_not_open():
    # BUY stop filled at 102 mid-bar; the bar then reaches TP 106 → WIN on bar 0
    out = _resolve(BUY, 98.0, 106.0, [(100, 106.5, 99.5, 106)], stop_fill_first_bar=True)
    for m in ExitModel:
        assert out[m] == (TradeOutcome.WIN, 106.0, datetime(2026, 1, 1), 1)
    # A limit-style prefill: target first would have cancelled the limit → TP after the fill
    out = _resolve(BUY, 98.0, 106.0, [(100, 106.5, 99.5, 102)], prefill_first_bar=True)
    for m in ExitModel:
        assert out[m] == (TradeOutcome.WIN, 106.0, datetime(2026, 1, 1), 1)
    # Open beyond SL on bar 0 predates a stop fill → not an exit at the open
    out = _resolve(SELL, 104.0, 90.0, [(105, 105.5, 97, 97.5)], stop_fill_first_bar=True)
    assert out[ExitModel.WORST_CASE] == (TradeOutcome.LOSS, 104.0, datetime(2026, 1, 1), 1)


def test_stop_fill_first_bar_same_bar_sl_and_target_uses_exit_models():
    out = _resolve(BUY, 98.0, 106.0, [(100, 106.5, 97.5, 105)], stop_fill_first_bar=True)
    assert out[ExitModel.WORST_CASE][0] == TradeOutcome.LOSS
    assert out[ExitModel.BEST_CASE][0] == TradeOutcome.WIN
    assert out[ExitModel.CANDLE_BIAS][0] == TradeOutcome.WIN


# ---- end to end through the backtest --------------------------------------

HAMMER = (100.0, 103.5, 90.0, 102.0)   # classic green hammer → BUY with defaults
FULL_BODY_UP = (101.0, 103.0, 100.9, 103.0)


def _write_bars(root, bars):
    folder = root / "XAUUSD" / "1hour" / "2024"
    folder.mkdir(parents=True)
    t0 = datetime(2024, 1, 2, 1, 0)
    lines = ["datetime,open,high,low,close,volume"]
    for i, (o, h, l, c) in enumerate(bars):
        lines.append(f"{(t0 + timedelta(hours=i)):%Y-%m-%d %H:%M:%S},{o},{h},{l},{c},10")
    (folder / "XAUUSD_1hour_2024-01.csv").write_text("\n".join(lines) + "\n")
    return t0


def _simulate(root, rule, **cfg_kw):
    sc = logic.StrategyConfig(entry_rule=rule, inverted_entry_rule=rule)
    cfg = bt.BacktestConfig(
        strategy_config=sc, data_root=str(root), symbol="XAUUSD",
        timeframes_to_test=["1hour"], **cfg_kw,
    )
    filtered, ignored = bt.simulate_timeframe_outcomes("1hour", cfg)
    return filtered[ExitModel.WORST_CASE], ignored


def test_entry_price_never_traded_is_not_a_trade(tmp_path):
    # Entry bar and everything after stay far above the hammer low (90)
    _write_bars(tmp_path, [(100.0, 101.0, 99.9, 101.0), HAMMER, (102.0, 104.0, 101.9, 104.0)] + [FULL_BODY_UP] * 4)

    rows, ignored = _simulate(tmp_path, logic.EntryRule.HAMMER_LOW)
    assert rows == []
    assert [s.ignore_reason for s in ignored] == [
        "Entry price never traded (not reached within scan window, or stop loss / target traded first)",
    ]


def test_limit_entry_fills_on_the_bar_that_trades_it(tmp_path):
    t0 = _write_bars(
        tmp_path,
        # Opens below the 91.08 target (an open at/through it cancels the limit), trades the 90 limit.
        [(100.0, 101.0, 99.9, 101.0), HAMMER, (91.0, 91.2, 89.9, 91.0)] + [FULL_BODY_UP] * 4,
    )
    rows, ignored = _simulate(tmp_path, logic.EntryRule.HAMMER_LOW)
    assert ignored == []
    (sig, outcome, exit_px, exit_time, bars_held), = rows
    assert sig.entry_price == 90.0
    assert sig.entry_candle.timestamp == t0 + timedelta(hours=2)
    # Target touched on the fill bar counts (target first would have cancelled the limit)
    assert outcome == TradeOutcome.WIN and bars_held == 1
    assert abs(exit_px - sig.target) < 1e-9


def test_market_entry_fills_immediately(tmp_path):
    t0 = _write_bars(
        tmp_path, [(100.0, 101.0, 99.9, 101.0), HAMMER, (102.0, 104.0, 101.9, 104.0)] + [FULL_BODY_UP] * 4,
    )
    for rule, price in ((logic.EntryRule.NEXT_CANDLE_OPEN, 102.0), (logic.EntryRule.NEXT_CANDLE_CLOSE, 104.0)):
        rows, ignored = _simulate(tmp_path, rule)
        assert ignored == [] and len(rows) == 1, rule
        sig = rows[0][0]
        assert sig.entry_price == price and sig.entry_candle.timestamp == t0 + timedelta(hours=2), rule
