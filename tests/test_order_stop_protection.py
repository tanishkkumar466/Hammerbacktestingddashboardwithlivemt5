"""
A live trade must never sit in MT5 without its stop loss.

Real case (BTCUSD, v1.0.35): SELL at bid 83978.19 with SL 83982.71 (candle high + $1)
while the ask was 83983.19. MT5 checks a SELL's stop against the ASK, so the SL was
already crossed -> 10016 "Invalid stops". The fallback entered without SL, the attach
failed, and the order was still reported as placed: a naked position for 1h24m.

Now:
* SL/TP are checked against the price MT5 uses (bid for BUY, ask for SELL) before sending;
  a stop the spread has already crossed skips the trade with a clear reason.
* If a fill ends up without SL/TP, they are attached at once, or the position is closed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from live import engine as live
import logic
from broker import MT5Broker

BUY = logic.TradeDirection.BUY
SELL = logic.TradeDirection.SELL
DONE, INVALID_STOPS, NO_MONEY = 10009, 10016, 10019
MAGIC = 777


class FakeTradeMT5:
    """
    Enough of MetaTrader5 to trade one symbol. By default it enforces stops like a real
    server (BUY SL/TP vs bid, SELL vs ask, plus trade_stops_level); scripts override it.
    """

    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP = 1, 5, 6
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    POSITION_TYPE_BUY = 0
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    SYMBOL_FILLING_FOK, SYMBOL_FILLING_IOC = 1, 2
    TRADE_RETCODE_DONE = DONE
    TRADE_RETCODE_INVALID_STOPS = INVALID_STOPS
    TRADE_RETCODE_INVALID_FILL = 10030

    def __init__(self, bid, ask, *, point=0.01, stops_level=0, symbol="BTCUSD"):
        self.symbol = symbol
        self.tick = SimpleNamespace(bid=bid, ask=ask)
        self.info = SimpleNamespace(
            name=symbol, point=point, digits=2, trade_stops_level=stops_level,
            volume_min=0.01, volume_max=100.0, volume_step=0.01,
            trade_mode=4, filling_mode=self.SYMBOL_FILLING_IOC,
        )
        self.positions = []
        self.requests = []
        self.next_ticket = 1966408456
        self.reject_entry_stops = False
        self.reject_sltp = False
        self.reject_close = False
        self.move_tick_after_fill = None

    # --- queries
    def terminal_info(self):
        return SimpleNamespace(trade_allowed=True, dlls_allowed=True)

    def symbol_info(self, symbol):
        return self.info

    def symbol_info_tick(self, symbol):
        return self.tick

    def positions_get(self, symbol=None):
        return tuple(self.positions)

    def last_error(self):
        return (1, "Success")

    # --- trading
    def _stops_ok(self, is_buy, sl, tp):
        ref = self.tick.bid if is_buy else self.tick.ask
        gap = self.info.trade_stops_level * self.info.point
        if is_buy:
            return (not sl or sl <= ref - gap) and (not tp or tp >= ref + gap)
        return (not sl or sl >= ref + gap) and (not tp or tp <= ref - gap)

    def order_send(self, req):
        self.requests.append(dict(req))
        act = req["action"]
        if act == self.TRADE_ACTION_SLTP:
            p = next(p for p in self.positions if p.ticket == req["position"])
            if self.reject_sltp or not self._stops_ok(p.type == self.POSITION_TYPE_BUY, req["sl"], req["tp"]):
                return SimpleNamespace(retcode=INVALID_STOPS, comment="Invalid stops")
            p.sl, p.tp = req["sl"], req["tp"]
            return SimpleNamespace(retcode=DONE, comment="done")
        if act == self.TRADE_ACTION_DEAL and "position" in req:
            if self.reject_close:
                return SimpleNamespace(retcode=NO_MONEY, comment="No money")
            self.positions = [p for p in self.positions if p.ticket != req["position"]]
            return SimpleNamespace(retcode=DONE, comment="closed", order=1, deal=1)
        is_buy = req["type"] in (self.ORDER_TYPE_BUY, self.ORDER_TYPE_BUY_LIMIT)
        has_stops = bool(req["sl"] or req["tp"])
        if has_stops and (self.reject_entry_stops or not self._stops_ok(is_buy, req["sl"], req["tp"])):
            return SimpleNamespace(retcode=INVALID_STOPS, comment="Invalid stops")
        ticket = self.next_ticket
        self.next_ticket += 1
        if act == self.TRADE_ACTION_DEAL:
            self.positions.append(SimpleNamespace(
                ticket=ticket, identifier=ticket, symbol=req["symbol"], magic=req["magic"],
                volume=req["volume"], type=0 if is_buy else 1, sl=req["sl"], tp=req["tp"],
                time_msc=ticket,
            ))
            if self.move_tick_after_fill:
                self.tick = SimpleNamespace(**self.move_tick_after_fill)
        return SimpleNamespace(retcode=DONE, comment="done", order=ticket, deal=ticket)

    # --- helpers for assertions
    def sent(self, action):
        return [r for r in self.requests if r["action"] == action]


def _broker(mt5):
    b = MT5Broker()
    b._mt5 = mt5
    b._connected = True
    b.resolve_and_ensure_symbol = lambda s: (True, "", s)
    return b


def _market(b, direction, sl, tp, volume=0.1):
    return b.send_market_order("BTCUSD", direction, volume, sl, tp, MAGIC)


# ---------------------------------------------------------------- the reported trade

def test_reported_btc_sell_with_sl_under_the_ask_is_skipped_not_sent_naked():
    mt5 = FakeTradeMT5(bid=83978.19, ask=83983.19)
    ok, msg, oid = _market(_broker(mt5), SELL, sl=83982.71, tp=83964.63)
    assert ok is False and oid is None
    assert mt5.requests == [], "nothing may reach the broker"
    assert mt5.positions == []
    assert "83982.71" in msg and "ask 83983.19" in msg and "spread 5" in msg
    assert "trade skipped" in msg


def test_same_sell_goes_through_with_its_exact_sl_when_the_spread_allows():
    mt5 = FakeTradeMT5(bid=83978.19, ask=83980.00)
    ok, msg, oid = _market(_broker(mt5), SELL, sl=83982.71, tp=83964.63)
    assert ok and oid == 1966408456
    [pos] = mt5.positions
    assert pos.sl == 83982.71 and pos.tp == 83964.63
    assert len(mt5.sent(mt5.TRADE_ACTION_DEAL)) == 1


# ---------------------------------------------------------------- pre-send checks

@pytest.mark.parametrize(
    "direction,bid,ask,sl,tp,word",
    [
        (BUY, 100.00, 100.50, 100.00, 102.0, "Stop loss"),     # BUY SL at the bid
        (BUY, 100.00, 100.50, 100.20, 102.0, "Stop loss"),     # BUY SL between bid and ask
        (BUY, 100.00, 100.50, 99.00, 99.90, "Take profit"),    # BUY TP already under bid
        (SELL, 100.00, 100.50, 100.50, 98.0, "Stop loss"),     # SELL SL at the ask
        (SELL, 100.00, 100.50, 100.30, 98.0, "Stop loss"),     # SELL SL between bid and ask
        (SELL, 100.00, 100.50, 102.00, 100.60, "Take profit"), # SELL TP already over ask
    ],
)
def test_stop_or_target_already_crossed_by_the_quote_is_skipped(direction, bid, ask, sl, tp, word):
    mt5 = FakeTradeMT5(bid=bid, ask=ask)
    ok, msg, _ = _market(_broker(mt5), direction, sl, tp)
    assert not ok and mt5.requests == []
    assert msg.startswith(word) and "trade skipped" in msg


@pytest.mark.parametrize(
    "direction,sl,tp",
    [(BUY, 99.99, 100.01), (SELL, 100.51, 100.49)],
)
def test_stops_just_outside_the_quote_are_accepted_unchanged(direction, sl, tp):
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50)
    ok, _msg, _ = _market(_broker(mt5), direction, sl, tp)
    assert ok
    [deal] = mt5.sent(mt5.TRADE_ACTION_DEAL)
    assert (deal["sl"], deal["tp"]) == (sl, tp)


def test_sell_minimum_stop_distance_is_measured_from_the_ask():
    # stops_level 100 pts = 1.00. SL 101.20 is 1.20 over the bid but only 0.70 over the ask.
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50, stops_level=100)
    ok, _msg, _ = _market(_broker(mt5), SELL, sl=101.20, tp=98.00)
    assert ok
    [deal] = mt5.sent(mt5.TRADE_ACTION_DEAL)
    assert deal["sl"] == 101.52, "widened to ask + stops level (+2 pts) in one request"
    assert mt5.positions[0].sl == 101.52


def test_buy_minimum_stop_distance_is_measured_from_the_bid():
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50, stops_level=100)
    ok, _msg, _ = _market(_broker(mt5), BUY, sl=99.50, tp=103.00)
    assert ok
    [deal] = mt5.sent(mt5.TRADE_ACTION_DEAL)
    assert deal["sl"] == 98.98 and deal["tp"] == 103.00


# ---------------------------------------------------------------- fill without stops

def _fill_without_stops(**tick):
    """Broker refuses stops on the entry request, so the order fills with SL=0/TP=0 first."""
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50, **tick)
    mt5.reject_entry_stops = True
    return mt5


def test_fill_without_stops_gets_them_attached_right_away():
    mt5 = _fill_without_stops()
    ok, msg, oid = _market(_broker(mt5), SELL, sl=102.00, tp=98.00)
    assert ok and oid == 1966408456
    [pos] = mt5.positions
    assert (pos.sl, pos.tp) == (102.00, 98.00)
    assert "SL/TP set on position #1966408456" in msg
    [sltp] = mt5.sent(mt5.TRADE_ACTION_SLTP)
    assert sltp["position"] == 1966408456


def test_fill_whose_stops_are_refused_is_closed_immediately_and_reported_as_failed():
    mt5 = _fill_without_stops()
    mt5.reject_sltp = True
    ok, msg, oid = _market(_broker(mt5), SELL, sl=102.00, tp=98.00)
    assert ok is False, "a position without SL must never be reported as a placed order"
    assert oid == 1966408456
    assert mt5.positions == []
    close = [r for r in mt5.sent(mt5.TRADE_ACTION_DEAL) if "position" in r]
    assert len(close) == 1
    assert close[0]["position"] == 1966408456 and close[0]["type"] == mt5.ORDER_TYPE_BUY
    assert close[0]["price"] == 100.50 and close[0]["comment"] == "HammerNoSL"
    assert "closed immediately" in msg and "SLTP rejected: 10016" in msg


def test_price_through_the_stop_after_the_fill_closes_without_trying_to_attach():
    mt5 = _fill_without_stops()
    mt5.move_tick_after_fill = {"bid": 101.90, "ask": 102.40}
    ok, msg, _ = _market(_broker(mt5), SELL, sl=102.00, tp=98.00)
    assert not ok and mt5.positions == []
    assert mt5.sent(mt5.TRADE_ACTION_SLTP) == []
    assert "already through the stop" in msg and "closed immediately" in msg


def test_naked_position_that_cannot_be_closed_raises_a_danger_message():
    mt5 = _fill_without_stops()
    mt5.reject_sltp = True
    mt5.reject_close = True
    ok, msg, oid = _market(_broker(mt5), BUY, sl=98.00, tp=103.00)
    assert not ok and oid == 1966408456
    assert len(mt5.positions) == 1
    assert msg.startswith("DANGER") and "OPEN WITHOUT STOP LOSS" in msg
    assert "Close it in MT5 now" in msg and "10019" in msg


def test_stops_go_on_the_new_position_not_an_older_one_with_the_same_magic():
    mt5 = _fill_without_stops()
    older = SimpleNamespace(ticket=5, identifier=5, symbol="BTCUSD", magic=MAGIC, volume=0.1,
                            type=1, sl=103.0, tp=97.0, time_msc=10**15)
    mt5.positions.append(older)
    ok, _msg, oid = _market(_broker(mt5), SELL, sl=102.00, tp=98.00)
    assert ok
    assert (older.sl, older.tp) == (103.0, 97.0)
    new = next(p for p in mt5.positions if p.ticket == oid)
    assert (new.sl, new.tp) == (102.00, 98.00)


# ---------------------------------------------------------------- other paths unchanged

def test_limit_order_keeps_stops_relative_to_its_own_price():
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50)
    ok, _msg, _ = _broker(mt5).send_limit_order("BTCUSD", SELL, 0.1, 101.00, 102.00, 99.00, MAGIC)
    assert ok
    [pending] = mt5.sent(mt5.TRADE_ACTION_PENDING)
    assert (pending["price"], pending["sl"], pending["tp"]) == (101.00, 102.00, 99.00)
    assert mt5.positions == []


def test_emergency_flatten_still_closes_every_matching_position():
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50)
    mk = lambda t, m, typ: SimpleNamespace(ticket=t, identifier=t, symbol="BTCUSD", magic=m,
                                           volume=0.1, type=typ, sl=0, tp=0, time_msc=t)
    mt5.positions = [mk(1, MAGIC, 0), mk(2, MAGIC, 1), mk(3, 999, 0)]
    closed, failed, detail = _broker(mt5).close_positions_for_magics([MAGIC])
    assert (closed, failed) == (2, 0)
    assert detail == "closed #1 BTCUSD; closed #2 BTCUSD"
    assert [p.ticket for p in mt5.positions] == [3]
    prices = {r["position"]: (r["type"], r["price"], r["comment"]) for r in mt5.requests}
    assert prices == {1: (mt5.ORDER_TYPE_SELL, 100.00, "HammerFlatten"),
                      2: (mt5.ORDER_TYPE_BUY, 100.50, "HammerFlatten")}


def test_emergency_flatten_reports_failures_per_ticket():
    mt5 = FakeTradeMT5(bid=100.00, ask=100.50)
    mt5.positions = [SimpleNamespace(ticket=9, identifier=9, symbol="BTCUSD", magic=MAGIC,
                                     volume=0.1, type=0, sl=0, tp=0, time_msc=9)]
    mt5.reject_close = True
    closed, failed, detail = _broker(mt5).close_positions_for_magics([MAGIC])
    assert (closed, failed, detail) == (0, 1, "#9 10019")
    mt5.symbol_info_tick = lambda s: None
    assert _broker(mt5).close_positions_for_magics([MAGIC]) == (0, 1, "#9 no tick")


# ---------------------------------------------------------------- live start when MT5 is not answering

def _starting_engine(broker):
    eng = live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    eng.broker = broker
    eng._broker_lock = MagicMock()
    eng._broker_lock.__enter__ = MagicMock(return_value=None)
    eng._broker_lock.__exit__ = MagicMock(return_value=False)
    eng.live_config = SimpleNamespace(timeframe_label="5m", symbol="XAUUSD")
    eng.logs, eng.skips = [], []
    eng.log = eng.logs.append
    eng._record_skip = lambda event, why, *a, **k: eng.skips.append((event, why))
    return eng


def _start_broker(term_results, lost):
    b = MagicMock()
    b.is_connected = True
    b.can_reconnect = True
    b.terminal_allows_trading.side_effect = list(term_results)
    b.link_lost.return_value = lost
    b.reconnect.return_value = (True, "Connected — account 5001")
    b.resolve_and_ensure_symbol.return_value = (False, "stop after terminal check", "")
    return b


def test_start_reconnects_once_when_terminal_info_is_unavailable():
    b = _start_broker([(False, "MT5 terminal_info() unavailable."), (True, "")], lost=True)
    eng = _starting_engine(b)
    eng._run_impl()
    assert b.reconnect.call_count == 1 and b.terminal_allows_trading.call_count == 2
    assert eng.skips == [("STARTUP_FAIL", "stop after terminal check")], "startup went past the terminal check"


def test_start_does_not_reconnect_when_algo_trading_is_just_switched_off():
    why = "AutoTrading disabled in MT5 — click 'Algo Trading' on the toolbar"
    b = _start_broker([(False, why)], lost=False)
    eng = _starting_engine(b)
    eng._run_impl()
    assert b.reconnect.call_count == 0
    assert eng.skips == [("STARTUP_FAIL", why)]


def test_start_gives_up_cleanly_when_the_reconnect_fails():
    b = _start_broker([(False, "MT5 terminal_info() unavailable.")], lost=True)
    b.reconnect.return_value = (False, "MT5 initialize() failed after 4 tries")
    eng = _starting_engine(b)
    eng._run_impl()
    assert b.reconnect.call_count == 1
    assert eng.skips == [("STARTUP_FAIL", "MT5 terminal_info() unavailable.")]
