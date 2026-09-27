"""
Hammer with candle 35%: "one trade at a time" must follow the real fill order.

A pullback limit can fill many bars after its signal. The overlap check used to run
in signal order with fill times, so a limit that filled late took the slot first and
wiped out trades that had already filled and closed before it (the client's 35%
preset showed 2,372 trades instead of 8,773 on 2025–2026 5m/15m/1h).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import polars as pl

import backtest as bt
import hammer_context_logic as hc
import logic
from backtest import BacktestConfig, ExitModel, TradeOutcome

BUY = logic.TradeDirection.BUY
T0 = datetime(2025, 1, 2, 3, 0)
FLAT = (100.0, 100.2, 99.9, 100.0)


def _bars(overrides):
    bars = [FLAT] * 16
    for i, bar in overrides.items():
        bars[i] = bar
    return bars


def _df(bars):
    return pl.DataFrame({
        "datetime": [T0 + timedelta(minutes=5 * i) for i in range(len(bars))],
        "open": [b[0] for b in bars], "high": [b[1] for b in bars],
        "low": [b[2] for b in bars], "close": [b[3] for b in bars],
    })


def _limit(candles, signal_bar, limit, sl, tp):
    return logic.TradeSignal(
        direction=BUY, hammer_candle=candles[signal_bar], entry_candle=candles[signal_bar + 1],
        entry_price=limit, stop_loss=sl, risk=limit - sl, rr_multiple=2.0, target=tp,
        timeframe="5m", await_limit_fill=True, signal_entry_price=limit + 0.5, entry_pullback_pct=35.0,
    )


def _run(bars, signals, pattern_type=hc.PATTERN_TYPE_35, module="hwc35_logic"):
    cfg = BacktestConfig(
        pattern_type=pattern_type,
        strategy_config=hc.HammerContextConfig(entry_pullback_pct=35.0 if module == "hwc35_logic" else 0.0),
        timeframes_to_test=["5min"], max_forward_candles=50, allow_overlapping_trades=False,
    )
    with patch.object(bt, "load_candles_df", return_value=_df(bars)), \
         patch.object(getattr(bt, module), "run_strategy", return_value=signals):
        ledger, _ = bt.run_full_backtest(cfg)
    return {t.signal.hammer_candle.timestamp: (t.entry_time, t.outcomes[ExitModel.WORST_CASE]) for t in ledger}


def _t(i):
    return T0 + timedelta(minutes=5 * i)


# Bars:
#   A: signal bar 0, limit 99.0 (SL 98, TP 103) — price stays above until bar 10 (fill), TP on bar 12.
#   B: signal bar 2, limit 99.8 (SL 99.6, TP 100.6) — fills on bar 3, TP on bar 4.
#   C: signal bar 9, limit 100.0 (SL 99.2, TP 101) — bar 10 opens at 99.6, below the limit, so C
#      fills at that open; the drop to 99.2 stops C out before A's limit at 99.0 trades.
BARS = _bars({
    3: (100.0, 100.2, 99.7, 100.0),
    4: (100.0, 100.7, 99.9, 100.6),
    10: (99.6, 99.7, 98.9, 99.2),
    12: (100.0, 103.2, 99.9, 103.0),
})


def _signals():
    candles = bt.df_to_candles(_df(BARS))
    return [
        _limit(candles, 0, 99.0, 98.0, 103.0),
        _limit(candles, 2, 99.8, 99.6, 100.6),
        _limit(candles, 9, 100.0, 99.2, 101.0),
    ]


def test_trade_that_fills_and_closes_before_a_late_limit_fill_is_counted():
    out = _run(BARS, _signals())
    assert out[_t(2)] == (_t(3), (TradeOutcome.WIN, 100.6, _t(4), 2)), "B filled bar 3, TP bar 4"
    entry_a, (res_a, px_a, exit_a, _n) = out[_t(0)]
    assert (entry_a, res_a, px_a, exit_a) == (_t(10), TradeOutcome.WIN, 103.0, _t(12)), "A filled bar 10, TP bar 12"


def test_same_bar_fills_follow_the_price_path_from_the_open():
    out = _run(BARS, _signals())
    assert out[_t(9)] == (_t(10), (TradeOutcome.LOSS, 99.2, _t(10), 1)), "C filled at bar 10's open first"
    assert out[_t(0)][1][:3] == (TradeOutcome.WIN, 103.0, _t(12)), "A fills after C's stop traded"
    assert sum(1 for _e, o in out.values() if o[0] in (TradeOutcome.WIN, TradeOutcome.LOSS)) == 3


def test_limit_filling_while_another_trade_is_open_is_still_skipped():
    # Bar 5 opens at 100 and falls to 99.2: X's limit 99.8 trades before Y's 99.3, even though
    # Y was signalled first. X is still open (TP on bar 8) when Y fills → Y skipped.
    bars = _bars({5: (100.0, 100.1, 99.2, 99.5), 8: (100.0, 101.5, 99.9, 101.4)})
    candles = bt.df_to_candles(_df(bars))
    y = _limit(candles, 1, 99.3, 98.5, 100.9)
    x = _limit(candles, 3, 99.8, 99.0, 101.4)
    out = _run(bars, [y, x])
    assert out[_t(3)] == (_t(5), (TradeOutcome.WIN, 101.4, _t(8), 4))
    assert out[_t(1)][0] == _t(5) and out[_t(1)][1][0] == TradeOutcome.SKIPPED_OVERLAP


def test_plain_hwc_market_overlap_is_unchanged():
    # Market entries (no limit): second signal enters while the first is open → skipped.
    bars = _bars({2: (100.0, 100.2, 99.9, 100.0), 6: (100.0, 102.2, 99.9, 102.0)})
    candles = bt.df_to_candles(_df(bars))

    def market(signal_bar):
        return logic.TradeSignal(
            direction=BUY, hammer_candle=candles[signal_bar], entry_candle=candles[signal_bar + 1],
            entry_price=100.0, stop_loss=99.0, risk=1.0, rr_multiple=2.0, target=102.0,
            timeframe="5m", entry_rule=logic.EntryRule.NEXT_CANDLE_OPEN.value,
        )

    out = _run(bars, [market(0), market(2)], pattern_type=hc.PATTERN_TYPE, module="hwc_logic")
    assert out[_t(0)] == (_t(1), (TradeOutcome.WIN, 102.0, _t(6), 6))
    assert out[_t(2)][1][0] == TradeOutcome.SKIPPED_OVERLAP


def test_entry_on_the_bar_the_previous_trade_exits_is_an_overlap():
    # A: enters bar 1 open, TP inside bar 6. B enters at bar 6's open, while A is still open.
    bars = _bars({6: (100.0, 102.2, 99.9, 102.0)})
    candles = bt.df_to_candles(_df(bars))

    def market(signal_bar, rule=logic.EntryRule.NEXT_CANDLE_OPEN):
        entry_bar = candles[signal_bar + 1]
        entry = entry_bar.close if rule == logic.EntryRule.NEXT_CANDLE_CLOSE else entry_bar.open
        return logic.TradeSignal(
            direction=BUY, hammer_candle=candles[signal_bar], entry_candle=entry_bar,
            entry_price=entry, stop_loss=entry - 1.0, risk=1.0, rr_multiple=2.0, target=entry + 2.0,
            timeframe="5m", entry_rule=rule.value,
        )

    out = _run(bars, [market(0), market(5)], pattern_type=hc.PATTERN_TYPE, module="hwc_logic")
    assert out[_t(0)][1][:3] == (TradeOutcome.WIN, 102.0, _t(6))
    assert out[_t(5)][1][0] == TradeOutcome.SKIPPED_OVERLAP

    # Next-candle-close entry happens at bar 6's close — after A exited inside bar 6.
    out = _run(
        bars, [market(0), market(5, logic.EntryRule.NEXT_CANDLE_CLOSE)],
        pattern_type=hc.PATTERN_TYPE, module="hwc_logic",
    )
    assert out[_t(5)][1][0] in (TradeOutcome.WIN, TradeOutcome.LOSS)
