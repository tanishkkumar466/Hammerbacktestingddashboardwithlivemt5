"""
Metrics / sizing audit fixes: next-candle-close pullbacks, sizing order on a shared
bar, resting-limit TP cancel, doji candle bias, zero-size P&L, market BOTH capital,
session from the order bar, actual RR, max SL after a gap fill, and a still-open
trade blocking a last-bar entry.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import polars as pl
import pytest

import backtest as bt
import hammer_context_logic as hc
import logic
import sessions
from backtest import BacktestConfig, ExitModel, PositionSizingMode, SimulatedTrade, TradeOutcome

BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL
T0 = datetime(2024, 1, 2, 3, 0)


def _t(i):
    return T0 + timedelta(hours=i)


def _df(bars):
    return pl.DataFrame({
        "datetime": [_t(i) for i in range(len(bars))],
        "open": [b[0] for b in bars], "high": [b[1] for b in bars],
        "low": [b[2] for b in bars], "close": [b[3] for b in bars],
    })


def _run(bars, signals, pattern_type, module, strategy_config, **cfg_kw):
    cfg = BacktestConfig(
        pattern_type=pattern_type, strategy_config=strategy_config,
        timeframes_to_test=["1hour"], max_forward_candles=10, **cfg_kw,
    )
    with patch.object(bt, "load_candles_df", return_value=_df(bars)), \
         patch.object(getattr(bt, module), "run_strategy", return_value=signals):
        return bt.run_full_backtest(cfg)


# ---------------------------------------------------------------- P1: next-candle-close pullback

def _pullback(candles, rule):
    return logic.TradeSignal(
        direction=BUY, hammer_candle=candles[0], entry_candle=candles[1],
        entry_price=100.0, stop_loss=90.0, risk=10.0, rr_multiple=2.0, target=120.0,
        timeframe="1h", await_limit_fill=True, signal_entry_price=104.0, entry_pullback_pct=35.0,
        entry_rule=rule.value,
    )


def _run_pullback(bars, rule):
    candles = bt.df_to_candles(_df(bars))
    return _run(
        bars, [_pullback(candles, rule)], hc.PATTERN_TYPE_35, "hwc35_logic",
        hc.HammerContextConfig(entry_pullback_pct=35.0), allow_overlapping_trades=True,
    )


ENTRY_BAR_DIPS = [
    (104.0, 105.0, 103.0, 104.5),
    (104.5, 105.0, 99.5, 104.0),    # trades the limit before its own close
    (104.0, 106.0, 103.0, 105.0),
    (105.0, 106.0, 104.0, 105.5),
]


def test_next_candle_close_pullback_cannot_fill_inside_the_entry_bar():
    ledger, ignored = _run_pullback(ENTRY_BAR_DIPS, logic.EntryRule.NEXT_CANDLE_CLOSE)
    assert ledger == []
    assert len(ignored) == 1 and ignored[0].ignore_reason.startswith("Pullback limit not filled")


def test_next_candle_close_pullback_fills_on_a_later_bar_and_keeps_the_order_bar():
    bars = ENTRY_BAR_DIPS[:3] + [(104.0, 105.0, 99.0, 101.0)]
    ledger, _ = _run_pullback(bars, logic.EntryRule.NEXT_CANDLE_CLOSE)
    assert len(ledger) == 1
    assert ledger[0].entry_time == _t(3)
    assert ledger[0].signal.order_time == _t(1)


def test_next_candle_open_pullback_still_fills_on_the_entry_bar():
    ledger, _ = _run_pullback(ENTRY_BAR_DIPS, logic.EntryRule.NEXT_CANDLE_OPEN)
    assert len(ledger) == 1 and ledger[0].entry_time == _t(1)


# ---------------------------------------------------------------- P2: sizing order on a shared bar

def _sig(when, entry=2000.0, sl=1990.0, rr=2.0, **kw):
    c = logic.Candle(timestamp=when, open=entry, high=entry, low=entry, close=entry)
    return logic.TradeSignal(
        direction=BUY, hammer_candle=c, entry_candle=c, entry_price=entry, stop_loss=sl,
        risk=entry - sl, rr_multiple=rr, target=entry + rr * (entry - sl), timeframe="1h", **kw,
    )


def test_entry_after_a_same_bar_exit_is_sized_on_the_realised_equity():
    t0, t1, t2 = _t(0), _t(1), _t(2)
    a = _sig(t0)
    late = _sig(t1, enters_at_bar_close=True)
    at_open = _sig(t1)
    rows = [
        (a, TradeOutcome.WIN, a.target, t1, 2),
        (late, TradeOutcome.WIN, late.target, t2, 1),
        (at_open, TradeOutcome.LOSS, at_open.stop_loss, t2, 2),
    ]
    cfg = BacktestConfig(
        position_sizing_mode=PositionSizingMode.PERCENT_OF_EQUITY, risk_pct_of_equity=1.0,
        starting_capital=10_000.0, commission_per_trade=0.0, slippage_usd=0.0,
    )
    ledger = bt.settle_position_sizing([("1hour", {m: list(rows) for m in ExitModel})], cfg)
    wc = ExitModel.WORST_CASE
    by_sig = {id(t.signal): t for t in ledger}
    assert by_sig[id(a)].pnl[wc] == pytest.approx(200.0)
    # Entered at bar t1's close, after A's TP inside that bar → 1 % of 10 200
    assert by_sig[id(late)].risk_usd[wc] == pytest.approx(102.0)
    # Entered at bar t1's open, before A's exit → 1 % of 10 000
    assert by_sig[id(at_open)].risk_usd[wc] == pytest.approx(100.0)


def test_mid_bar_fill_exiting_on_its_own_bar_is_sized_before_that_exit():
    t0, t1 = _t(0), _t(1)
    a = _sig(t0)
    b = _sig(t1, filled_mid_bar=True)
    rows = [
        (a, TradeOutcome.WIN, a.target, t1, 2),
        (b, TradeOutcome.LOSS, b.stop_loss, t1, 1),
    ]
    cfg = BacktestConfig(
        position_sizing_mode=PositionSizingMode.PERCENT_OF_EQUITY, risk_pct_of_equity=1.0,
        starting_capital=10_000.0, commission_per_trade=0.0, slippage_usd=0.0,
    )
    ledger = bt.settle_position_sizing([("1hour", {m: list(rows) for m in ExitModel})], cfg)
    wc = ExitModel.WORST_CASE
    b_trade = next(t for t in ledger if t.signal is b)
    assert b_trade.risk_usd[wc] == pytest.approx(102.0)
    assert b_trade.pnl[wc] == pytest.approx(-102.0)
    assert b_trade.equity_after[wc] == pytest.approx(10_098.0)


# ---------------------------------------------------------------- P4: doji candle bias

def _scan(direction, bars, sl, target):
    arr = np.array(bars, dtype=float)
    ts = [_t(i) for i in range(len(bars))]
    return bt.resolve_all_exit_models_for_trade(
        direction, sl, target, arr[:, 1], arr[:, 2], arr[:, 0], arr[:, 3], ts, max_scan=len(bars),
    )


@pytest.mark.parametrize("pad", [0, 80], ids=["short-scan", "long-scan"])
def test_doji_hitting_sl_and_tp_favours_neither_direction(pad):
    quiet = [(100.0, 101.0, 99.0, 100.5)] * pad
    buy = _scan(BUY, quiet + [(100.0, 111.0, 94.0, 100.0)], sl=95.0, target=110.0)
    sell = _scan(SELL, quiet + [(100.0, 106.0, 89.0, 100.0)], sl=105.0, target=90.0)
    assert buy[ExitModel.CANDLE_BIAS][:2] == (TradeOutcome.LOSS, 95.0)
    assert sell[ExitModel.CANDLE_BIAS][:2] == (TradeOutcome.LOSS, 105.0)


def test_candle_closes_in_trade_direction():
    assert bt.candle_closes_in_trade_direction(True, 100.0, 101.0)
    assert not bt.candle_closes_in_trade_direction(True, 100.0, 100.0)
    assert bt.candle_closes_in_trade_direction(False, 100.0, 99.0)
    assert not bt.candle_closes_in_trade_direction(False, 100.0, 100.0)


# ---------------------------------------------------------------- P5: zero size

def test_zero_size_trade_pays_no_commission():
    cfg = BacktestConfig(commission_per_trade=5.0, slippage_usd=0.1)
    sig = _sig(_t(0))
    assert bt.calculate_pnl(sig, TradeOutcome.LOSS, sig.stop_loss, 0.0, cfg) == 0.0
    assert bt.calculate_pnl(sig, TradeOutcome.WIN, sig.target, 0.0, cfg) == 0.0
    assert bt.calculate_pnl(sig, TradeOutcome.WIN, sig.target, 1.0, cfg) == pytest.approx(20.0 - 0.2 - 5.0)


# ---------------------------------------------------------------- P7: market BOTH capital

def test_market_both_overall_metrics_start_from_both_accounts(tmp_path):
    t0, t1 = _t(0), _t(1)
    sig = _sig(t0)
    trade = SimulatedTrade(
        signal=sig, timeframe_folder="1hour", entry_time=t0,
        outcomes={m: (TradeOutcome.WIN, sig.target, t1, 1) for m in ExitModel},
        position_size={m: 10.0 for m in ExitModel}, risk_usd={m: 100.0 for m in ExitModel},
        pnl={m: 200.0 for m in ExitModel}, equity_after={m: 10_200.0 for m in ExitModel},
    )
    cfg = BacktestConfig(
        starting_capital=10_000.0, output_root=str(tmp_path), run_name="both",
        market_data=bt.MarketDataSource.BOTH,
    )
    targets = [("spot", "data", "XAUUSD"), ("futures", "data", "XAUUSD")]
    with patch.object(bt, "expand_market_targets", return_value=targets), \
         patch.object(bt, "run_full_backtest", return_value=([trade], [])):
        tables = bt.run_backtest_and_export(cfg)
    wc = tables["overall"].filter(pl.col("exit_model") == "worst_case").row(0, named=True)
    assert wc["starting_capital"] == pytest.approx(20_000.0)
    assert wc["net_pnl"] == pytest.approx(400.0)
    assert wc["total_return_pct"] == pytest.approx(2.0)
    by_market = tables["by_market"].filter(pl.col("exit_model") == "worst_case")
    assert by_market["starting_capital"].to_list() == [10_000.0, 10_000.0]
    assert by_market["total_return_pct"].to_list() == pytest.approx([2.0, 2.0])


# ---------------------------------------------------------------- P8a / P8b: ledger columns

def _ledger_trade(sig, entry_time):
    return SimulatedTrade(
        signal=sig, timeframe_folder="1hour", entry_time=entry_time,
        outcomes={m: (TradeOutcome.WIN, sig.target, entry_time + timedelta(hours=2), 2) for m in ExitModel},
        position_size={m: 1.0 for m in ExitModel}, risk_usd={m: sig.risk for m in ExitModel},
        pnl={m: 0.0 for m in ExitModel}, equity_after={m: 10_000.0 for m in ExitModel},
    )


def test_session_comes_from_the_order_bar_not_the_fill_bar():
    order_bar, fill_bar = datetime(2026, 3, 2, 7, 0), datetime(2026, 3, 2, 9, 0)
    sig = _sig(fill_bar)
    sig.order_time = order_bar
    df = bt.ledger_to_polars([_ledger_trade(sig, fill_bar)])
    assert set(df["session"].to_list()) == {sessions.SESSION_ASIAN}
    assert set(df["entry_time"].to_list()) == {fill_bar}
    assert set(df["order_time"].to_list()) == {order_bar}
    # Market entries: order bar is the entry bar
    plain = _sig(fill_bar)
    df = bt.ledger_to_polars([_ledger_trade(plain, fill_bar)])
    assert set(df["session"].to_list()) == {sessions.SESSION_LONDON}


def test_actual_rr_reflects_a_better_fill_with_the_signal_tp():
    sig = _sig(_t(0), entry=100.0, sl=90.0, rr=2.0)      # TP 120
    sig.entry_price, sig.risk = 98.0, 8.0                   # pullback filled lower, TP fixed
    df = bt.ledger_to_polars([_ledger_trade(sig, _t(0))])
    row = df.row(0, named=True)
    assert row["rr_multiple_target"] == 2.0
    assert row["rr_actual"] == pytest.approx(22.0 / 8.0)
    assert "rr_actual" in bt.ledger_to_polars([]).columns
    assert "order_time" in bt.ledger_to_polars([]).columns


# ---------------------------------------------------------------- P8c: max SL after a gap fill

def _stop_entry_run(max_sl):
    bars = [
        (100.0, 103.0, 90.0, 102.0),
        (104.0, 105.0, 103.0, 104.5),
        (110.0, 111.0, 109.0, 110.5),   # opens through the 106 buy stop → fills at 110
        (110.5, 140.0, 110.0, 139.0),
    ]
    candles = bt.df_to_candles(_df(bars))
    sig = logic.TradeSignal(
        direction=BUY, hammer_candle=candles[0], entry_candle=candles[1],
        entry_price=106.0, stop_loss=90.0, risk=16.0, rr_multiple=2.0, target=138.0,
        timeframe="1h", entry_rule=logic.EntryRule.HAMMER_HIGH.value,
    )
    strat = hc.HammerContextConfig(
        timeframe_settings={"1h": logic.TimeframeSetting(rr_multiple=2.0, max_sl_usd=max_sl)},
        enable_risk_limit=True,
    )
    return _run(bars, [sig], hc.PATTERN_TYPE, "hwc_logic", strat, allow_overlapping_trades=True)


def test_stop_entry_gap_fill_beyond_max_sl_is_ignored():
    ledger, ignored = _stop_entry_run(18.0)
    assert ledger == []
    assert len(ignored) == 1 and "exceeds max SL 18" in ignored[0].ignore_reason


def test_stop_entry_gap_fill_within_max_sl_is_taken():
    ledger, _ = _stop_entry_run(25.0)
    assert len(ledger) == 1
    assert ledger[0].signal.entry_price == 110.0 and ledger[0].signal.risk == pytest.approx(20.0)


# ---------------------------------------------------------------- P8d: still-open blocks last bar

def test_still_open_trade_blocks_a_bar_close_entry_on_the_last_bar():
    flat = (100.0, 100.2, 99.9, 100.0)
    bars = [flat] * 5
    candles = bt.df_to_candles(_df(bars))
    first = logic.TradeSignal(
        direction=BUY, hammer_candle=candles[0], entry_candle=candles[1],
        entry_price=100.0, stop_loss=95.0, risk=5.0, rr_multiple=2.0, target=110.0,
        timeframe="1h", entry_rule=logic.EntryRule.NEXT_CANDLE_OPEN.value,
    )
    last = logic.TradeSignal(
        direction=BUY, hammer_candle=candles[3], entry_candle=candles[4],
        entry_price=100.0, stop_loss=95.0, risk=5.0, rr_multiple=2.0, target=110.0,
        timeframe="1h", entry_rule=logic.EntryRule.NEXT_CANDLE_CLOSE.value,
    )
    ledger, _ = _run(
        bars, [first, last], hc.PATTERN_TYPE, "hwc_logic", hc.HammerContextConfig(),
        allow_overlapping_trades=False,
    )
    out = {t.signal.entry_candle.timestamp: t.outcomes[ExitModel.WORST_CASE][0] for t in ledger}
    assert out[_t(1)] == TradeOutcome.STILL_OPEN
    assert out[_t(4)] == TradeOutcome.SKIPPED_OVERLAP


def test_cost_losing_break_even_uses_loss_metrics_and_keeps_zero_win_convention():
    # Two price-WIN exits: fees make one a net loss; the other really is $0.
    df = pl.DataFrame({
        "exit_model":["worst_case"]*3,"outcome":["WIN","WIN","WIN"],
        "entry_time":[_t(i) for i in range(3)],"exit_time":[_t(i+1) for i in range(3)],
        "pnl_usd":[-2.0,0.0,10.0],"risk_usd":[100.0]*3,"bars_held":[1,1,2],
        "settlement_sequence":[0,1,2]})
    r, = bt.compute_metrics_grouped(df,[],10000).to_dicts()
    assert r["gross_profit"] == 10 and r["gross_loss"] == -2
    assert r["net_pnl"] == 8 and r["ending_capital"] == 10008
    assert r["wins"] == 2 and r["losses"] == 1  # $0 WIN remains a win by convention.
    assert r["profit_factor"] == 5
    assert r["avg_win_usd"] == 5 and r["avg_loss_usd"] == -2
    assert r["win_rate_pct"] == pytest.approx(200/3)
    assert r["max_consecutive_losses"] == 1 and r["max_consecutive_wins"] == 2


def test_cost_losing_break_even_alone_never_has_negative_gross_profit():
    df = pl.DataFrame({"exit_model":["worst_case"],"outcome":["WIN"],
        "entry_time":[_t(0)],"exit_time":[_t(1)],"pnl_usd":[-2.0],
        "risk_usd":[100.0],"bars_held":[1]})
    r, = bt.compute_metrics_grouped(df,[],10000).to_dicts()
    assert r["gross_profit"] == 0 and r["gross_loss"] == -2
    assert r["net_pnl"] == -2 and r["profit_factor"] == 0
    assert r["wins"] == 0 and r["losses"] == 1
