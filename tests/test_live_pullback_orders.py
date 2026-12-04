"""Live/backtest parity for Hammer-with-candle pullback entry + fixed TP."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import logic
from hammer_context_logic import (
    HammerContextConfig,
    build_context_signal,
    find_limit_fill_index,
    pullback_entry_price,
)
from live.engine import (
    LiveTradingEngine,
    classify_live_entry,
    drop_partial_first_day,
    history_fetch_count,
    pending_order_cancel_reason,
    placement_action,
    reanchor_sl_tp_to_fill,
)
from indicators.filter import _mark_ignored
from logic import TimeframeSetting


def _candle(ts: str, o: float, h: float, l: float, c: float) -> logic.Candle:
    return logic.Candle(ts, o, h, l, c)


def test_reanchor_keeps_absolute_sl_tp_for_pullback():
    sig = logic.TradeSignal(
        direction=logic.TradeDirection.BUY,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4006.5,
        stop_loss=4000.0,
        risk=6.5,
        rr_multiple=2.0,
        target=4030.0,
        timeframe="3m",
        await_limit_fill=True,
    )
    sl, tp = reanchor_sl_tp_to_fill(sig, fill_price=4005.0)
    assert sl == 4000.0
    assert tp == 4030.0


def test_reanchor_shifts_tp_keeps_sl_for_normal_market_fill():
    sig = logic.TradeSignal(
        direction=logic.TradeDirection.BUY,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4010.0,
        stop_loss=4000.0,
        risk=10.0,
        rr_multiple=2.0,
        target=4030.0,
        timeframe="3m",
        await_limit_fill=False,
    )
    # Fill 2 above signal entry — SL stays buffered; TP from fill×RR
    sl, tp = reanchor_sl_tp_to_fill(sig, fill_price=4012.0)
    assert abs(sl - 4000.0) < 1e-9
    assert abs(tp - 4036.0) < 1e-9  # risk 12 → TP = 4012 + 24


def _pullback_engine(broker, order_mode: str, **cfg_extra) -> LiveTradingEngine:
    opts = {
        "order_mode": order_mode,
        "max_entry_deviation_points": 200.0,
        "limit_offset_from_market": True,
        "limit_offset_points": 0.0,
    }
    opts.update(cfg_extra)
    cfg = SimpleNamespace(**opts)
    engine = LiveTradingEngine.__new__(LiveTradingEngine)
    engine.broker = broker
    engine.live_config = cfg
    engine._broker_lock = MagicMock()
    engine._broker_lock.__enter__ = MagicMock(return_value=None)
    engine._broker_lock.__exit__ = MagicMock(return_value=False)
    engine.log = lambda *_a, **_k: None
    return engine


def test_resolve_live_order_market_mode_still_waits_for_the_pullback():
    """Order type Market does not skip the pullback — the order rests at the pullback price."""
    broker = MagicMock()
    broker.get_tick_prices.return_value = (4009.0, 4010.0)
    broker.symbol_point.return_value = 0.01
    engine = _pullback_engine(broker, "market")

    sig = logic.TradeSignal(
        direction=logic.TradeDirection.BUY,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4006.5,
        stop_loss=4000.0,
        risk=6.5,
        rr_multiple=2.0,
        target=4030.0,
        timeframe="3m",
        await_limit_fill=True,
    )
    resolved = engine._resolve_live_order(sig, "XAUUSD")
    assert resolved is not None
    mode, limit_px, sl, tp, exec_entry = resolved
    assert mode == "limit_entry"
    assert limit_px == 4006.5
    assert sl == 4000.0
    assert tp == 4030.0
    assert exec_entry == 4006.5


def test_resolve_live_order_limit_mode_keeps_pullback_limit():
    """Order type Limit → resting limit at pullback price; max_dev must not force market."""
    broker = MagicMock()
    # Market far from pullback limit (ask 4010, limit 4006.5 → 350 pts at 0.01)
    broker.get_tick_prices.return_value = (4009.0, 4010.0)
    broker.symbol_point.return_value = 0.01
    engine = _pullback_engine(broker, "limit_entry")

    sig = logic.TradeSignal(
        direction=logic.TradeDirection.BUY,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4006.5,
        stop_loss=4000.0,
        risk=6.5,
        rr_multiple=2.0,
        target=4030.0,
        timeframe="3m",
        await_limit_fill=True,
    )
    resolved = engine._resolve_live_order(sig, "XAUUSD")
    assert resolved is not None
    mode, limit_px, sl, tp, exec_entry = resolved
    assert mode == "limit_entry"
    assert limit_px == 4006.5
    assert exec_entry == 4006.5
    assert sl == 4000.0
    assert tp == 4030.0


def test_resolve_live_order_pullback_ignores_limit_offset_mode():
    broker = MagicMock()
    broker.get_tick_prices.return_value = (4001.0, 4001.2)  # below the SELL limit, clear of SL 4010
    broker.symbol_point.return_value = 0.01
    broker.limit_price_with_offset.return_value = (4009.5, True)

    engine = _pullback_engine(
        broker, "limit_offset", limit_offset_points=10.0,
    )

    sig = logic.TradeSignal(
        direction=logic.TradeDirection.SELL,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4003.5,
        stop_loss=4010.0,
        risk=6.5,
        rr_multiple=2.0,
        target=3980.0,
        timeframe="3m",
        await_limit_fill=True,
    )
    mode, limit_px, sl, tp, exec_entry = engine._resolve_live_order(sig, "XAUUSD")
    assert mode == "limit_entry"
    assert limit_px == 4003.5
    assert exec_entry == 4003.5
    assert sl == 4010.0
    assert tp == 3980.0
    broker.limit_price_with_offset.assert_not_called()


def test_find_limit_fill_and_fixed_target_match_backtest_rule():
    # Bars: entry bar never touches; next bar dips to pullback
    highs = [4012.0, 4011.0, 4010.0]
    lows = [4008.0, 4005.0, 4004.0]
    opens = [4010.0, 4009.0, 4008.0]
    idx = find_limit_fill_index(
        logic.TradeDirection.BUY, 4006.5, 4000.0, highs, lows, opens, 0, 10,
    )
    assert idx == 1
    buy_e, _ = pullback_entry_price(logic.TradeDirection.BUY, 4010.0, 4000.0, 35.0)
    assert abs(buy_e - 4006.5) < 1e-9
    # TP from signal entry × RR stays 4030
    assert abs(4010.0 + 2.0 * 10.0 - 4030.0) < 1e-9


def _bar(minute: int, o: float, h: float, l: float, c: float) -> logic.Candle:
    return logic.Candle(datetime(2026, 1, 5, 10, minute), o, h, l, c)


BUY, SELL = logic.TradeDirection.BUY, logic.TradeDirection.SELL


def _info(kind: str = "limit", direction=BUY, entry: float = 4006.5, sl: float = 4000.0,
          target: float = 4030.0, since_minute: int = 3, **extra) -> dict:
    info = {
        "direction": direction, "kind": kind, "entry": entry, "sl": sl, "target": target,
        "since": datetime(2026, 1, 5, 10, since_minute), "max_bars": 0, "max_sl": None,
        "signal": None, "volume": 0.1, "held": False, "held_since": None, "counted": True,
    }
    info.update(extra)
    return info


def test_pending_limit_cancelled_once_tp_traded_counting_only_bars_since_placement():
    old_spike = _bar(0, 4010.0, 4031.0, 4009.0, 4010.0)   # before the order existed
    closed = [old_spike, _bar(3, 4010.0, 4020.0, 4008.0, 4015.0)]
    assert pending_order_cancel_reason(_info(), closed, _bar(6, 4015.0, 4029.9, 4014.0, 4029.0)) is None
    assert "TP" in pending_order_cancel_reason(_info(), closed, _bar(6, 4015.0, 4030.0, 4014.0, 4029.0))
    sell = _info(direction=SELL, entry=4003.5, sl=4010.0, target=3980.0)
    assert "TP" in pending_order_cancel_reason(sell, [_bar(3, 4000.0, 4002.0, 3980.0, 3985.0)], None)
    sell = _info(direction=SELL, entry=4003.5, sl=4010.0, target=3979.0)
    assert pending_order_cancel_reason(sell, [_bar(3, 4000.0, 4002.0, 3980.0, 3985.0)], None) is None


def test_pending_limit_abandoned_when_a_bar_opens_past_the_stop():
    assert "past SL" in pending_order_cancel_reason(_info(), [_bar(3, 3999.0, 4001.0, 3990.0, 3995.0)], None)


def test_pending_order_expires_after_max_forward_scan_bars_even_past_the_fetch_window():
    info = _info(max_bars=3)
    quiet = lambda m: _bar(m, 4010.0, 4012.0, 4008.0, 4010.0)
    assert pending_order_cancel_reason(info, [quiet(3), quiet(6)], quiet(9)) is None
    # Next poll: the window slid (bar 3 dropped) but the count keeps growing.
    assert "Max Forward Scan" in pending_order_cancel_reason(info, [quiet(6), quiet(9)], quiet(12))
    assert info["bars_counted"] == 3


def test_pending_stop_cancelled_when_sl_trades_first_or_bar_opens_through_tp():
    stop = _info("stop", entry=4015.0, sl=4000.0, target=4045.0)
    assert "SL" in pending_order_cancel_reason(stop, [_bar(3, 4010.0, 4012.0, 3999.0, 4005.0)], None)
    assert pending_order_cancel_reason(stop, [_bar(3, 4010.0, 4014.0, 4001.0, 4005.0)], None) is None
    assert "TP" in pending_order_cancel_reason(stop, [_bar(3, 4046.0, 4050.0, 4044.0, 4048.0)], None)
    # Gap through the entry (below TP): MT5 fills it — nothing to cancel.
    assert pending_order_cancel_reason(stop, [_bar(3, 4020.0, 4025.0, 4018.0, 4022.0)], None) is None


def test_held_entry_dropped_once_its_entry_trades_while_a_position_is_open():
    held_since = datetime(2026, 1, 5, 10, 6)
    info = _info(held=True, held_since=held_since)
    before_hold = _bar(3, 4010.0, 4012.0, 4006.0, 4010.0)  # touched before it was held: MT5 decided
    assert pending_order_cancel_reason(info, [before_hold], _bar(6, 4010.0, 4012.0, 4007.0, 4010.0)) is None
    assert "overlapping" in pending_order_cancel_reason(info, [before_hold], _bar(6, 4010.0, 4012.0, 4006.5, 4010.0))
    stop = _info("stop", entry=4015.0, sl=4000.0, target=4045.0, held=True, held_since=held_since)
    assert "overlapping" in pending_order_cancel_reason(stop, [], _bar(6, 4010.0, 4015.0, 4008.0, 4012.0))


def _sig(entry: float, open_: float, direction=BUY, await_limit_fill: bool = False, sl: float = 4000.0) -> logic.TradeSignal:
    if direction == SELL:
        sl = 4030.0 if sl == 4000.0 else sl
    risk = abs(entry - sl)
    return logic.TradeSignal(
        direction=direction, hammer_candle=_bar(0, 4010, 4012, 4001, 4010),
        entry_candle=_bar(3, open_, open_ + 3, open_ - 3, open_),
        entry_price=entry, stop_loss=sl, risk=risk, rr_multiple=2.0,
        target=entry + 2 * risk if direction == BUY else entry - 2 * risk,
        timeframe="3m", await_limit_fill=await_limit_fill,
    )


def test_classify_live_entry_matches_backtest_split():
    assert classify_live_entry(_sig(4010.0, 4010.0)) == "market"
    assert classify_live_entry(_sig(4008.0, 4010.0)) == "limit"
    assert classify_live_entry(_sig(4012.0, 4010.0)) == "stop"
    assert classify_live_entry(_sig(4012.0, 4010.0, SELL)) == "limit"
    assert classify_live_entry(_sig(4008.0, 4010.0, SELL)) == "stop"
    assert classify_live_entry(_sig(4010.0, 4010.0, await_limit_fill=True)) == "limit"


def test_placement_action_rests_fills_now_or_skips_like_the_backtest():
    # BUY limit 4006.5, SL 4000, TP 4030
    assert placement_action("limit", BUY, 4006.5, 4000.0, 4030.0, 4009.0, 4009.2) == ("pending", "")
    assert placement_action("limit", BUY, 4006.5, 4000.0, 4030.0, 4006.0, 4006.2)[0] == "market"
    assert placement_action("limit", BUY, 4006.5, 4000.0, 4030.0, 3999.8, 4000.0)[0] == "skip"
    assert placement_action("limit", BUY, 4006.5, 4000.0, 4030.0, 4030.0, 4030.2)[0] == "skip"
    # BUY stop 4015: pending below, market once ask reaches it
    assert placement_action("stop", BUY, 4015.0, 4000.0, 4045.0, 4010.0, 4010.2) == ("pending", "")
    assert placement_action("stop", BUY, 4015.0, 4000.0, 4045.0, 4015.0, 4015.2)[0] == "market"
    # SELL stop 4005 (SL 4020, TP 3975): market once bid is at/below it
    assert placement_action("stop", SELL, 4005.0, 4020.0, 3975.0, 4010.0, 4010.2) == ("pending", "")
    assert placement_action("stop", SELL, 4005.0, 4020.0, 3975.0, 4004.8, 4005.0)[0] == "market"


def test_resolve_live_order_sends_stop_for_breakout_entry_with_fixed_tp():
    broker = MagicMock()
    broker.get_tick_prices.return_value = (4010.0, 4010.2)
    broker.symbol_point.return_value = 0.01
    engine = _pullback_engine(broker, "limit_entry", max_entry_deviation_points=0.0)
    engine._configured_entry_offset_abs = lambda _s: 0.0
    engine._configured_sl_buffer_note = lambda _s: ""
    engine._log_entry_offset_not_used = lambda *_a: None
    sig = _sig(4015.0, 4010.0)
    mode, limit_px, sl, tp, exec_entry = engine._resolve_live_order(sig, "XAUUSD")
    assert (mode, limit_px, exec_entry) == ("stop_entry", 4015.0, 4015.0)
    assert (sl, tp) == (sig.stop_loss, sig.target)


def _manager_engine(broker, open_count: int = 0, **cfg_extra) -> LiveTradingEngine:
    opts = dict(
        dry_run=False, magic=77, max_open_positions=1, price_deviation_points=20,
        volume=0.1, order_comment="t", timeframe_label="3m", pending_order_max_bars=0,
    )
    opts.update(cfg_extra)
    engine = _pullback_engine(broker, "limit_entry", **opts)
    engine._pending_limits = {}
    engine._pending_adopted = True
    engine._auto_close_retry = {}
    engine._virtual_seq = 0
    engine._trades_today = 0
    engine._last_order_time = 0.0
    engine.events = []
    engine._record_trade_event = lambda event, *a, **k: engine.events.append((event, k))
    engine.tracked = []
    engine._track_open_position = lambda sig, **k: engine.tracked.append(k["ticket"])
    engine._safety_blocks_order = lambda _s: None
    broker.count_open_positions.return_value = open_count
    return engine


def test_manager_cancels_pending_limit_once_tp_traded():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = [{"ticket": 11}]
    broker.cancel_pending_order.return_value = (True, "Pending order #11 cancelled")
    engine = _manager_engine(broker)
    engine._pending_limits[11] = _info()
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4031.0, 4009.0, 4028.0)], None)
    broker.cancel_pending_order.assert_called_once_with(11)
    assert engine._pending_limits == {}
    assert [e for e, _ in engine.events] == ["ORDER_CANCEL"]


def test_cancelled_pending_order_frees_its_max_trades_per_day_slot():
    # A pullback limit that never fills is not a trade: it must not use up Max trades / day.
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = [{"ticket": 11}]
    broker.cancel_pending_order.return_value = (True, "Pending order #11 cancelled")
    engine = _manager_engine(broker, max_daily_trades=10)
    today = datetime(2026, 9, 28).date()
    engine._calendar_day = today
    engine._trades_today = 3
    engine._pending_limits[11] = _info(counted_day=today)
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4031.0, 4009.0, 4028.0)], None)
    assert engine._trades_today == 2
    # An order counted on an earlier day does not touch today's count.
    engine._pending_limits[12] = _info(counted_day=datetime(2026, 9, 27).date())
    broker.list_pending_orders_for_magic.return_value = [{"ticket": 12}]
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4031.0, 4009.0, 4028.0)], None)
    assert engine._trades_today == 2


def test_manager_retries_cancel_when_broker_rejects_and_skips_when_query_fails():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = [{"ticket": 11}]
    broker.cancel_pending_order.return_value = (False, "rejected")
    engine = _manager_engine(broker)
    engine._pending_limits[11] = _info()
    closed = [_bar(3, 4010.0, 4031.0, 4009.0, 4028.0)]
    engine._manage_pending_orders("XAUUSD", closed, None)
    assert set(engine._pending_limits) == {11}
    broker.list_pending_orders_for_magic.return_value = None
    broker.cancel_pending_order.reset_mock()
    engine._manage_pending_orders("XAUUSD", closed, None)
    broker.cancel_pending_order.assert_not_called()
    assert set(engine._pending_limits) == {11}


def _pos(ticket: int, price: float, time_msc: int) -> dict:
    return {"ticket": ticket, "price_open": price, "sl": 4000.0, "tp": 4030.0,
            "volume": 0.1, "time_msc": time_msc, "direction": "BUY"}


def test_fill_that_overlaps_an_open_position_is_closed_and_first_fill_kept():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = []
    broker.position_for_order.side_effect = lambda _s, _m, t: {11: _pos(111, 4006.5, 1000), 12: _pos(112, 4006.0, 2000)}[t]
    broker.close_position_ticket.return_value = (True, "closed")
    engine = _manager_engine(broker, open_count=2)
    engine._pending_limits[11] = _info(signal=object())
    engine._pending_limits[12] = _info(entry=4006.0, signal=object())
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4012.0, 4005.0, 4010.0)], None)
    broker.close_position_ticket.assert_called_once()
    assert broker.close_position_ticket.call_args[0][0] == 112
    assert engine.tracked == [111]
    assert [e for e, _ in engine.events] == ["ENTRY_FILLED", "AUTO_CLOSE"]


def test_pullback_fill_is_reported_at_the_pullback_price_with_the_spread_difference():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = []
    broker.position_for_order.return_value = _pos(111, 4006.3, 1000)
    engine = _manager_engine(broker, open_count=1)
    engine._pending_limits[11] = _info(signal=object(), pullback=True)
    engine._manage_pending_orders("XAUUSD", [], None)
    [(event, kw)] = engine.events
    assert event == "PULLBACK_FILLED"
    assert kw["entry_price"] == 4006.5 and kw["reason"] == "Entered at pullback price 4006.50"
    assert "MT5 fill 4006.30" in kw["mt5_message"] and "better by 0.20" in kw["mt5_message"]
    assert engine.tracked == [111]


def test_fill_that_gaps_past_max_sl_is_closed_and_failed_close_retried():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = []
    broker.position_for_order.return_value = _pos(111, 4020.0, 1000)  # BUY stop 4015 gapped to 4020
    broker.close_position_ticket.return_value = (False, "market closed")
    engine = _manager_engine(broker, open_count=1)
    engine._pending_limits[11] = _info("stop", entry=4015.0, target=4045.0, max_sl=18.0)
    engine._manage_pending_orders("XAUUSD", [], None)
    assert set(engine._auto_close_retry) == {111}
    assert [e for e, _ in engine.events] == ["AUTO_CLOSE_FAIL"]
    broker.close_position_ticket.return_value = (True, "closed")
    engine._manage_pending_orders("XAUUSD", [], None)
    assert engine._auto_close_retry == {}
    assert [e for e, _ in engine.events] == ["AUTO_CLOSE_FAIL", "AUTO_CLOSE"]


def test_fill_closer_than_min_sl_is_closed_like_the_backtest():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = []
    broker.position_for_order.return_value = _pos(111, 4003.0, 1000)  # BUY limit 4006.5 gapped down to 4003
    broker.close_position_ticket.return_value = (True, "closed")
    engine = _manager_engine(broker, open_count=1)
    engine._pending_limits[11] = _info(signal=object(), max_sl=18.0, min_sl=5.0)
    engine._manage_pending_orders("XAUUSD", [], None)
    broker.close_position_ticket.assert_called_once()
    [(event, kw)] = engine.events
    assert event == "AUTO_CLOSE" and "is below min SL 5" in kw["reason"]
    assert engine.tracked == []


def test_live_min_sl_follows_the_risk_limit_toggle_and_zero_is_off():
    from live.engine import live_min_sl

    on = HammerContextConfig(timeframe_settings={"3m": TimeframeSetting(2.0, 12.0, 3.0)}, enable_risk_limit=True)
    assert live_min_sl(on, "3m") == 3.0
    off = HammerContextConfig(timeframe_settings={"3m": TimeframeSetting(2.0, 12.0, 3.0)}, enable_risk_limit=False)
    assert live_min_sl(off, "3m") is None
    zero = HammerContextConfig(timeframe_settings={"3m": TimeframeSetting(2.0, 12.0)}, enable_risk_limit=True)
    assert live_min_sl(zero, "3m") is None


def test_pending_order_held_while_position_open_then_replaced_when_slot_frees():
    broker = MagicMock()
    broker.list_pending_orders_for_magic.return_value = [{"ticket": 11}]
    broker.cancel_pending_order.return_value = (True, "cancelled")
    engine = _manager_engine(broker, open_count=1)
    engine._pending_limits[11] = _info()
    forming = _bar(6, 4010.0, 4012.0, 4008.0, 4010.0)
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4012.0, 4008.0, 4010.0)], forming)
    broker.cancel_pending_order.assert_called_once_with(11)
    assert engine._pending_limits[11]["held"] and engine._pending_limits[11]["held_since"] == forming.timestamp

    broker.list_pending_orders_for_magic.return_value = []
    broker.count_open_positions.return_value = 0
    broker.get_tick_prices.return_value = (4009.0, 4009.2)
    broker.send_trade_order.return_value = (True, "Limit order placed #21", 21)
    engine._manage_pending_orders("XAUUSD", [_bar(3, 4010.0, 4012.0, 4008.0, 4010.0)], forming)
    kwargs = broker.send_trade_order.call_args.kwargs
    assert kwargs["order_mode"] == "limit_entry" and kwargs["limit_price"] == 4006.5
    assert set(engine._pending_limits) == {21} and not engine._pending_limits[21]["held"]
    broker.position_for_order.assert_not_called()


def test_history_fetch_adds_one_day_and_partial_first_day_is_dropped():
    assert history_fetch_count(400, "5m") == 400 + 288
    bars = [
        logic.Candle(datetime(2026, 1, 5, 23, 50), 1, 1, 1, 1),
        logic.Candle(datetime(2026, 1, 5, 23, 55), 1, 1, 1, 1),
        logic.Candle(datetime(2026, 1, 6, 0, 0), 1, 1, 1, 1),
        logic.Candle(datetime(2026, 1, 6, 0, 5), 1, 1, 1, 1),
    ]
    assert [b.timestamp for b in drop_partial_first_day(bars)] == [bars[2].timestamp, bars[3].timestamp]


def test_broker_lists_own_pending_orders_and_removes_one():
    from broker import MT5Broker

    sent = []
    mt5 = SimpleNamespace(
        TRADE_ACTION_REMOVE=8,
        TRADE_RETCODE_DONE=10009,
        orders_get=lambda symbol=None: (
            SimpleNamespace(ticket=11, symbol=symbol, magic=77, type=2, price_open=4006.5, sl=4000.0, tp=4030.0,
                            volume_current=0.1, time_setup=1767607380),
            SimpleNamespace(ticket=12, symbol=symbol, magic=99, type=2, price_open=4001.0, sl=3990.0, tp=4040.0),
            SimpleNamespace(ticket=13, symbol=symbol, magic=77, type=5, price_open=3990.0, sl=4000.0, tp=3970.0),
        ),
        order_send=lambda req: sent.append(req) or SimpleNamespace(retcode=10009, comment="done"),
        last_error=lambda: (1, "Success"),
    )
    b = MT5Broker()
    b._mt5 = mt5
    b._connected = True
    b.resolve_and_ensure_symbol = lambda s: (True, "", s)
    rows = b.list_pending_orders_for_magic("XAUUSD", 77)
    assert [r["ticket"] for r in rows] == [11, 13] and rows[0]["tp"] == 4030.0
    assert (rows[0]["direction"], rows[0]["kind"], rows[0]["volume"]) == ("BUY", "limit", 0.1)
    assert rows[0]["time_setup"] == datetime(2026, 1, 5, 10, 3)
    assert (rows[1]["direction"], rows[1]["kind"], rows[1]["time_setup"]) == ("SELL", "stop", None)
    ok, _msg = b.cancel_pending_order(11)
    assert ok and sent == [{"action": 8, "order": 11}]


def test_broker_position_for_order_and_close_by_ticket():
    from broker import MT5Broker

    pos = SimpleNamespace(ticket=111, identifier=11, magic=77, type=0, price_open=4006.5, sl=4000.0,
                          tp=4030.0, volume=0.1, time_msc=5)
    mt5 = SimpleNamespace(
        POSITION_TYPE_BUY=0,
        positions_get=lambda symbol=None, ticket=None: (pos,) if ticket in (None, 111) else (),
    )
    b = MT5Broker()
    b._mt5 = mt5
    b._connected = True
    b.resolve_and_ensure_symbol = lambda s: (True, "", s)
    found = b.position_for_order("XAUUSD", 77, 11)
    assert found["ticket"] == 111 and found["direction"] == "BUY"
    assert b.position_for_order("XAUUSD", 77, 99) is None
    b._market_close_position = lambda p, dev, comment: (True, "")
    assert b.close_position_ticket(111)[0]
    assert not b.close_position_ticket(222)[0]


def test_broker_stop_order_rejects_price_on_wrong_side_of_market():
    from broker import MT5Broker

    b = MT5Broker()
    b._mt5 = SimpleNamespace(
        ORDER_TYPE_BUY_STOP=4, ORDER_TYPE_SELL_STOP=5,
        symbol_info=lambda s: SimpleNamespace(),
        symbol_info_tick=lambda s: SimpleNamespace(bid=4010.0, ask=4010.2),
    )
    b._connected = True
    b.terminal_allows_trading = lambda: (True, "")
    b.resolve_and_ensure_symbol = lambda s: (True, "", s)
    b._symbol_allows_trading = lambda info: (True, "")
    b._normalize_price = lambda info, px: px
    ok, msg, _ = b.send_trade_order("XAUUSD", BUY, 0.1, 4000.0, 4045.0, 77, order_mode="stop_entry", limit_price=4009.0)
    assert not ok and "above ask" in msg
    ok, msg, _ = b.send_trade_order("XAUUSD", SELL, 0.1, 4020.0, 3975.0, 77, order_mode="stop_entry", limit_price=4011.0)
    assert not ok and "below bid" in msg


def test_telegram_sends_pending_cancel_and_auto_close_events():
    from notification import telegram

    for event in ("ORDER_CANCEL", "AUTO_CLOSE", "AUTO_CLOSE_FAIL", "PULLBACK_FILLED", "ENTRY_FILLED"):
        assert event in telegram.ORDER_EVENTS and event in telegram.EVENT_TITLES
    card = telegram.format_order_alert(
        "PULLBACK_FILLED", symbol="XAUUSD", timeframe="3m", pattern="Hammer with candle 35%",
        direction="SELL", volume=0.1, entry_price=4156.80, stop_loss=4159.01, target=4145.34,
        mt5_message="MT5 fill 4156.78 (worse by 0.02 — spread / bid-ask)",
    )
    assert "ENTERED AT PULLBACK PRICE" in card and "4156.8" in card and "spread" in card


def _rule_sig(hammer: logic.Candle, entry: logic.Candle, rule: logic.EntryRule) -> logic.TradeSignal:
    return logic.TradeSignal(
        direction=logic.TradeDirection.BUY, hammer_candle=hammer, entry_candle=entry,
        entry_price=entry.close, stop_loss=hammer.low, risk=entry.close - hammer.low,
        rr_multiple=2.0, target=entry.close + 2 * (entry.close - hammer.low), timeframe="3m",
        entry_rule=rule.value,
    )


def test_next_candle_close_signal_acts_after_the_entry_bar_closes():
    from live.engine import signal_due_now

    b0, b1, b2 = _bar(0, 4000, 4011, 3990, 4010), _bar(3, 4010, 4015, 4008, 4014), _bar(6, 4014, 4016, 4013, 4015)
    ncc = logic.EntryRule.NEXT_CANDLE_CLOSE
    nco = logic.EntryRule.NEXT_CANDLE_OPEN
    # Signal bar b0 just closed, b1 forming: next-open acts now, next-close waits.
    assert signal_due_now(_rule_sig(b0, b1, nco), None, b0.timestamp, b1.timestamp)
    assert not signal_due_now(_rule_sig(b0, b1, ncc), None, b0.timestamp, b1.timestamp)
    # b1 closed, b2 forming: next-close signal from b0 acts (entry = b1's final close).
    assert signal_due_now(_rule_sig(b0, b1, ncc), b0.timestamp, b1.timestamp, b2.timestamp)
    assert not signal_due_now(_rule_sig(b0, b1, nco), b0.timestamp, b1.timestamp, b2.timestamp)


def test_find_bar_signal_outcome_returns_next_close_signal_one_bar_later(monkeypatch):
    from live import engine as live

    b0, b1, b2 = _bar(0, 4000, 4011, 3990, 4010), _bar(3, 4010, 4015, 4008, 4014), _bar(6, 4014, 4016, 4013, 4015)
    sig = _rule_sig(b0, b1, logic.EntryRule.NEXT_CANDLE_CLOSE)
    monkeypatch.setattr(live.hwc_logic, "run_strategy", lambda *a, **k: [sig])
    stack = SimpleNamespace(enabled_indicator_ids=lambda: [])
    cfg = HammerContextConfig(lookback_candles=0)
    early, _ = live.find_bar_signal_outcome([b0], b1, "3m", "hammer_with_candles", cfg, stack)
    assert early is None
    due, _ = live.find_bar_signal_outcome([b0, b1], b2, "3m", "hammer_with_candles", cfg, stack)
    assert due is sig and due.entry_price == b1.close


def test_live_max_sl_follows_the_risk_limit_toggle():
    from live.engine import live_max_sl, uses_next_candle_close

    cfg = HammerContextConfig(timeframe_settings={"3m": TimeframeSetting(2.0, 12.0)}, enable_risk_limit=True)
    assert live_max_sl(cfg, "3m") == 12.0
    cfg_off = HammerContextConfig(timeframe_settings={"3m": TimeframeSetting(2.0, 12.0)}, enable_risk_limit=False)
    assert live_max_sl(cfg_off, "3m") is None
    assert not uses_next_candle_close(cfg)
    assert uses_next_candle_close(HammerContextConfig(entry_rule=logic.EntryRule.NEXT_CANDLE_CLOSE))


def test_mark_ignored_preserves_await_limit_fill():
    sig = logic.TradeSignal(
        direction=logic.TradeDirection.BUY,
        hammer_candle=_candle("s", 1, 2, 0, 1.5),
        entry_candle=_candle("e", 1, 2, 0, 1.5),
        entry_price=4006.5,
        stop_loss=4000.0,
        risk=6.5,
        rr_multiple=2.0,
        target=4030.0,
        timeframe="3m",
        await_limit_fill=True,
    )
    out = _mark_ignored(sig, "SuperTrend")
    assert out.ignored is True
    assert out.await_limit_fill is True
    assert out.target == 4030.0


def test_build_context_signal_sell_pullback_tp_from_base():
    cfg = HammerContextConfig(
        lookback_candles=1,
        enable_buy=False,
        entry_pullback_pct=35.0,
        buffer_mode=logic.BufferMode.NONE,
        sl_buffer_pct=0.0,
        timeframe_settings={"3m": TimeframeSetting(2.0, 500.0)},
        enable_risk_limit=False,
    )
    signal = _candle("s", 4010.0, 4020.0, 4008.0, 4009.0)
    nxt = _candle("n", 4000.0, 4005.0, 3995.0, 3998.0)
    # Zero-pullback signal establishes base entry / SL / TP from shared engine
    cfg0 = HammerContextConfig(
        lookback_candles=1,
        enable_buy=False,
        entry_pullback_pct=0.0,
        buffer_mode=logic.BufferMode.NONE,
        sl_buffer_pct=0.0,
        timeframe_settings={"3m": TimeframeSetting(2.0, 500.0)},
        enable_risk_limit=False,
    )
    base_sig = build_context_signal(logic.TradeDirection.SELL, signal, nxt, "3m", cfg0)
    sig = build_context_signal(logic.TradeDirection.SELL, signal, nxt, "3m", cfg)
    assert base_sig is not None and sig is not None
    assert not sig.ignored and sig.await_limit_fill is True
    base = float(base_sig.entry_price)
    sl = float(base_sig.stop_loss)
    dist = abs(base - sl)
    expected_entry = base + dist * 0.35  # SELL rises toward SL
    expected_tp = float(base_sig.target)  # TP must stay on signal-entry RR
    assert abs(sig.stop_loss - sl) < 1e-9
    assert abs(sig.entry_price - expected_entry) < 1e-9
    assert abs(sig.target - expected_tp) < 1e-9
    assert abs(sig.target - (base - dist * 2.0)) < 1e-9
