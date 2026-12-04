"""
MT5 connection reliability for API accounts:

* IPC errors (-10001 … -10005: terminal still starting / updating / not answering) are
  retried with a pause; wrong login (-6) is not retried and says what to check.
* API accounts log in inside initialize() with a long timeout.
* A running strategy reconnects by itself when the terminal stops answering
  (at most once per MT5_RECOVER_MIN_INTERVAL_SEC) and never re-sends orders.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import broker as broker_mod
from live import engine as live
from broker import BrokerCredentials, MT5Broker

IPC_TIMEOUT = (-10005, "IPC timeout")
IPC_SEND = (-10001, "IPC send failed")
AUTH = (-6, "Terminal: Authorization failed")
OK = (1, "Success")
EXE = r"C:\Users\me\AppData\Local\Hammer\API\terminals\acc1\terminal64.exe"
API_CREDS = BrokerCredentials(terminal_path=EXE, login=5001, password="pw", server="Broker-Demo", portable=True)


class FakeMT5:
    """initialize()/login() answer from scripted results; records every call."""

    def __init__(self, init_results, login_results=None):
        self.init_results = list(init_results)
        self.login_results = list(login_results or [])
        self.calls = []
        self.err = OK
        self.terminal = SimpleNamespace(connected=True)

    def _next(self, results, name, kw):
        self.calls.append((name, kw))
        res = results.pop(0) if results else OK
        self.err = res
        return res == OK

    def initialize(self, **kw):
        return self._next(self.init_results, "initialize", kw)

    def login(self, **kw):
        return self._next(self.login_results, "login", kw)

    def last_error(self):
        return self.err

    def shutdown(self):
        self.calls.append(("shutdown", {}))

    def account_info(self):
        return SimpleNamespace(login=5001, server="Broker-Demo")

    def terminal_info(self):
        return self.terminal


@pytest.fixture
def fake(monkeypatch):
    def install(init_results, login_results=None):
        mt5 = FakeMT5(init_results, login_results)
        monkeypatch.setitem(sys.modules, "MetaTrader5", mt5)
        b = MT5Broker()
        b._window_hider = SimpleNamespace(start=lambda p: True, stop=lambda: None)
        b.slept = []
        b._sleep = b.slept.append
        return b, mt5
    return install


def _names(mt5):
    return [c[0] for c in mt5.calls]


# ---------------------------------------------------------------- connect

def test_api_account_logs_in_inside_initialize_with_long_timeout(fake):
    b, mt5 = fake([OK])
    ok, msg = b.connect(API_CREDS)
    assert ok and "5001" in msg
    kw = mt5.calls[0][1]
    assert kw == {"path": EXE, "portable": True, "timeout": broker_mod.CONNECT_TIMEOUT_MS,
                  "login": 5001, "password": "pw", "server": "Broker-Demo"}
    assert "login" not in _names(mt5), "no second login round-trip for API accounts"


def test_live_desk_keeps_separate_login_with_timeout(fake):
    b, mt5 = fake([OK], [OK])
    ok, _ = b.connect(BrokerCredentials(terminal_path=r"C:\MT5\terminal64.exe", login=7, password="x", server="S"))
    assert ok
    assert mt5.calls[0] == ("initialize", {"path": r"C:\MT5\terminal64.exe", "timeout": broker_mod.CONNECT_TIMEOUT_MS})
    assert mt5.calls[1][0] == "login" and mt5.calls[1][1]["timeout"] == broker_mod.CONNECT_TIMEOUT_MS


def test_ipc_timeout_is_retried_until_the_terminal_answers(fake):
    b, mt5 = fake([IPC_TIMEOUT, IPC_SEND, OK])
    logs = []
    ok, _ = b.connect(API_CREDS, log=logs.append)
    assert ok
    assert _names(mt5).count("initialize") == 3
    assert b.slept == list(broker_mod.CONNECT_RETRY_DELAYS_SEC[:2])
    assert len(logs) == 2 and "-10005" in logs[0] and "try 2/4" in logs[0]
    assert "did not answer" in logs[0]
    assert b.is_connected and b.can_reconnect


def test_ipc_timeout_every_time_fails_with_an_explanation(fake):
    b, mt5 = fake([IPC_TIMEOUT] * 10)
    ok, msg = b.connect(API_CREDS)
    assert not ok
    assert _names(mt5).count("initialize") == len(broker_mod.CONNECT_RETRY_DELAYS_SEC) + 1
    assert "after 4 tries" in msg and "-10005" in msg and "did not answer" in msg
    assert not b.is_connected and not b.can_reconnect


def test_wrong_password_is_not_retried(fake):
    b, mt5 = fake([AUTH])
    ok, msg = b.connect(API_CREDS)
    assert not ok and b.slept == []
    assert _names(mt5).count("initialize") == 1
    assert "check the account login, password and server" in msg


def test_ipc_error_during_login_is_retried(fake):
    b, mt5 = fake([OK, OK], [IPC_SEND, OK])
    ok, _ = b.connect(BrokerCredentials(terminal_path=r"C:\MT5\terminal64.exe", login=7, password="x", server="S"))
    assert ok and _names(mt5).count("login") == 2 and len(b.slept) == 1


def test_plain_failure_message_is_unchanged_for_other_errors(fake):
    b, _ = fake([(-2, "Invalid params")])
    ok, msg = b.connect(BrokerCredentials())
    assert not ok and msg == "MT5 initialize() failed: (-2, 'Invalid params')"


# ---------------------------------------------------------------- link lost / reconnect

def test_link_lost_detects_ipc_errors_and_a_closed_terminal(fake):
    b, mt5 = fake([OK])
    b.connect(API_CREDS)
    assert not b.link_lost()
    mt5.err = IPC_TIMEOUT
    assert b.link_lost()
    mt5.err = OK
    mt5.terminal = None
    assert b.link_lost()


def test_reconnect_uses_the_last_working_account(fake):
    b, mt5 = fake([OK, OK])
    b.connect(API_CREDS)
    mt5.err = IPC_SEND
    ok, _ = b.reconnect()
    assert ok and _names(mt5).count("initialize") == 2
    assert mt5.calls[-1][1]["login"] == 5001


def test_reconnect_skips_when_another_slot_already_fixed_it(fake):
    b, mt5 = fake([OK])
    b.connect(API_CREDS)
    ok, msg = b.reconnect()
    assert ok and msg == "already reconnected" and _names(mt5).count("initialize") == 1


def test_user_disconnect_stops_automatic_reconnects(fake):
    b, _ = fake([OK])
    b.connect(API_CREDS)
    b.disconnect()
    assert not b.can_reconnect
    assert b.reconnect()[0] is False


def test_failed_login_to_another_account_never_reconnects_to_the_old_one(fake):
    b, mt5 = fake([OK, AUTH])
    b.connect(API_CREDS)
    other = BrokerCredentials(terminal_path=EXE, login=9009, password="bad", server="Broker-Demo", portable=True)
    ok, _ = b.connect(other)
    assert not ok and not b.is_connected
    assert not b.can_reconnect
    assert b.reconnect()[0] is False
    assert [c[1].get("login") for c in mt5.calls if c[0] == "initialize"] == [5001, 9009]


def test_failed_reconnect_keeps_trying_later(fake):
    b, mt5 = fake([OK] + [IPC_TIMEOUT] * 4)
    b.connect(API_CREDS)
    mt5.err = IPC_TIMEOUT
    assert b.reconnect()[0] is False
    assert b.can_reconnect, "a terminal that is still restarting must be retried on a later poll"


# ---------------------------------------------------------------- live engine recovery

def _engine(broker):
    eng = live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    eng.broker = broker
    eng._broker_lock = MagicMock()
    eng._broker_lock.__enter__ = MagicMock(return_value=None)
    eng._broker_lock.__exit__ = MagicMock(return_value=False)
    eng._last_closed_bar_ts = None
    eng.logs = []
    eng.log = eng.logs.append
    return eng


def _broker(lost=True, reconnect_ok=True, fetch_results=()):
    b = MagicMock()
    b.can_reconnect = True
    b.link_lost.return_value = lost
    b.reconnect.return_value = (reconnect_ok, "Connected — account 5001")
    b.fetch_rates.side_effect = list(fetch_results)
    return b


CANDLE = SimpleNamespace(timestamp=1, close=1.0)


def test_rates_fetch_reconnects_and_retries_once_when_the_terminal_stopped_answering(monkeypatch):
    b = _broker(fetch_results=[([], None, "No rates: (-10005, 'IPC timeout')", {}), ([CANDLE], CANDLE, "", {})])
    eng = _engine(b)
    closed, _f, err, _m = eng._fetch_rates_for_live("XAUUSD", "5m", 100)
    assert err == "" and closed == [CANDLE]
    assert b.reconnect.call_count == 1 and b.fetch_rates.call_count == 2
    assert any("reconnecting" in m for m in eng.logs) and any("Reconnected" in m for m in eng.logs)


def test_ordinary_fetch_error_does_not_reconnect():
    b = _broker(lost=False, fetch_results=[([], None, "Symbol not found", {})])
    eng = _engine(b)
    _c, _f, err, _m = eng._fetch_rates_for_live("XAUUSD", "5m", 100)
    assert err == "Symbol not found" and b.reconnect.call_count == 0


def test_recovery_is_rate_limited(monkeypatch):
    b = _broker()
    eng = _engine(b)
    clock = [1000.0]
    monkeypatch.setattr(live.time, "monotonic", lambda: clock[0])
    assert eng._recover_mt5_link("IPC")
    assert not eng._recover_mt5_link("IPC"), "second try inside the interval must wait"
    clock[0] += live.MT5_RECOVER_MIN_INTERVAL_SEC
    assert eng._recover_mt5_link("IPC")
    assert b.reconnect.call_count == 2


def test_no_recovery_for_brokers_that_never_connected():
    b = _broker()
    b.can_reconnect = False
    eng = _engine(b)
    assert not eng._recover_mt5_link("IPC") and b.reconnect.call_count == 0


def test_disconnected_poll_reconnects_before_giving_up(monkeypatch):
    b = _broker(reconnect_ok=False)
    b.is_connected = False
    eng = _engine(b)
    eng.live_config = SimpleNamespace()
    eng._poll_once("5m")
    assert b.reconnect.call_count == 1
    assert any("poll skipped" in m for m in eng.logs)
