"""
API accounts run MT5 without a visible window: the terminal's windows are kept hidden
from before MetaTrader5.initialize() until disconnect. The Live desk (user's own MT5)
is never hidden.
"""

from __future__ import annotations

import sys
import threading
import time
import types

import pytest

import broker
import terminal_window
from broker import BrokerCredentials, MT5Broker
from terminal_window import TerminalWindowHider

EXE = r"C:\Users\me\AppData\Local\Hammer\API\terminals\acc1\terminal64.exe"


def _wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return False


def test_hider_keeps_hiding_until_stopped():
    seen = []
    lock = threading.Lock()

    def hide(path):
        with lock:
            seen.append(path)
        return 1

    h = TerminalWindowHider(hide_fn=hide, enabled=lambda: True, fast_interval=0.005, slow_interval=0.005)
    assert h.start(EXE)
    assert _wait_for(lambda: len(seen) >= 5), "hider must keep re-hiding (MT5 re-shows its window)"
    assert set(seen) == {EXE}
    h.stop()
    time.sleep(0.05)
    with lock:
        n = len(seen)
    time.sleep(0.05)
    assert len(seen) == n, "no hiding after stop()"
    assert not h.running


def test_hider_survives_errors_from_the_os_call():
    calls = []

    def flaky(path):
        calls.append(path)
        raise OSError("window vanished")

    h = TerminalWindowHider(hide_fn=flaky, enabled=lambda: True, fast_interval=0.005)
    h.start(EXE)
    assert _wait_for(lambda: len(calls) >= 3)
    h.stop()


def test_hider_does_nothing_when_disabled_or_no_path():
    h = TerminalWindowHider(hide_fn=lambda p: pytest.fail("hid"), enabled=lambda: False)
    assert h.start(EXE) is False and not h.running
    h2 = TerminalWindowHider(hide_fn=lambda p: pytest.fail("hid"), enabled=lambda: True)
    assert h2.start("  ") is False and not h2.running


def test_restart_switches_to_the_new_terminal():
    seen = []
    h = TerminalWindowHider(hide_fn=seen.append, enabled=lambda: True, fast_interval=0.005)
    h.start(EXE)
    other = EXE.replace("acc1", "acc2")
    h.start(other)
    time.sleep(0.05)  # let the old thread finish its last call
    seen.clear()
    assert _wait_for(lambda: len(seen) >= 3)
    assert set(seen) == {other}
    h.stop()


def test_hiding_only_on_windows_and_can_be_switched_off(monkeypatch):
    monkeypatch.delenv("HAMMER_SHOW_MT5", raising=False)
    assert terminal_window.hiding_enabled("win32")
    assert not terminal_window.hiding_enabled("darwin")
    monkeypatch.setenv("HAMMER_SHOW_MT5", "1")
    assert not terminal_window.hiding_enabled("win32")


def test_same_exe_matches_only_the_same_file(tmp_path):
    a = tmp_path / "acc1" / "terminal64.exe"
    assert terminal_window.same_exe(str(a), str(tmp_path / "acc1" / ".." / "acc1" / "terminal64.exe"))
    assert not terminal_window.same_exe(str(a), str(tmp_path / "acc2" / "terminal64.exe"))
    assert not terminal_window.same_exe("", str(a))


@pytest.mark.skipif(sys.platform != "win32", reason="real Win32 window calls")
def test_real_windows_call_runs_and_leaves_other_programs_alone(tmp_path):
    # No process runs this exe, so nothing may be hidden — but the Win32 calls must work.
    assert terminal_window.hide_windows_of_exe(str(tmp_path / "terminal64.exe")) == 0


# ---------------------------------------------------------------- broker wiring

class _RecordingHider:
    def __init__(self):
        self.events = []

    def start(self, path):
        self.events.append(("start", path))
        return True

    def stop(self):
        self.events.append(("stop",))


def _fake_mt5(monkeypatch, hider, *, init_ok=True, login_ok=True):
    log = []

    def initialize(**kw):
        log.append(("initialize", kw, list(hider.events)))
        return init_ok

    mod = types.SimpleNamespace(
        initialize=initialize,
        login=lambda **kw: login_ok,
        last_error=lambda: (1, "err"),
        shutdown=lambda: log.append(("shutdown",)),
        account_info=lambda: types.SimpleNamespace(login=123, server="Demo"),
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", mod)
    return log


def _broker(hider):
    b = MT5Broker()
    b._window_hider = hider
    return b


def test_api_account_hides_terminal_before_initialize_and_stops_on_disconnect(monkeypatch):
    hider = _RecordingHider()
    log = _fake_mt5(monkeypatch, hider)
    b = _broker(hider)
    ok, _msg = b.connect(BrokerCredentials(terminal_path=EXE, login=123, password="p", server="Demo", portable=True))
    assert ok
    _name, kw, events_at_init = log[0]
    assert kw["path"] == EXE and kw["portable"] is True
    assert ("start", EXE) in events_at_init, "must start hiding before initialize() boots the terminal"
    hider.events.clear()
    b.disconnect()
    assert hider.events == [("stop",)]


def test_live_desk_terminal_is_never_hidden(monkeypatch):
    hider = _RecordingHider()
    _fake_mt5(monkeypatch, hider)
    b = _broker(hider)
    assert b.connect(BrokerCredentials(terminal_path=r"C:\MT5\terminal64.exe", portable=False))[0]
    assert b.connect(BrokerCredentials())[0]
    assert not [e for e in hider.events if e[0] == "start"]


def test_failed_connect_stops_hiding(monkeypatch):
    # API accounts log in inside initialize(), so a refused login fails initialize().
    hider = _RecordingHider()
    _fake_mt5(monkeypatch, hider, init_ok=False)
    b = _broker(hider)
    ok, _msg = b.connect(BrokerCredentials(terminal_path=EXE, login=123, portable=True))
    assert not ok
    assert hider.events[-1] == ("stop",)


def test_broker_uses_the_real_hider_by_default():
    assert isinstance(MT5Broker()._window_hider, broker.TerminalWindowHider)
