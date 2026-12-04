"""
Fetch → disk → backtest keeps every account's candles separate, correct and traceable.

A fake MT5 terminal stands in for each broker server (bar times in broker time, the
newest bar still forming), so the real run_fetch_job path runs end to end.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import backtest
import data_quality
import fetch as fetcher
from live import accounts as live_accounts
import run_manifest

START = datetime(2026, 9, 1)


class FakeBroker:
    """One MT5 terminal logged into one server; bars in broker time (UTC + utc_offset)."""

    TIMEFRAME_M15 = "TIMEFRAME_M15"
    TIMEFRAME_H1 = "TIMEFRAME_H1"
    MINUTES = {"TIMEFRAME_M15": 15, "TIMEFRAME_H1": 60}

    def __init__(self, server, login, *, price_offset=0.0, utc_offset=3, connected=True):
        self.server, self.login = server, login
        self.price_offset = price_offset
        self.connected = connected
        now = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=utc_offset)
        self.now = now.replace(second=0, microsecond=0)

    def forming_open(self, tf):
        step = self.MINUTES[tf]
        minute_of_day = self.now.hour * 60 + self.now.minute
        return self.now.replace(hour=0, minute=0) + timedelta(minutes=minute_of_day - minute_of_day % step)

    def bar(self, tf, t, final=True):
        i = int((t - START).total_seconds() // 60)
        base = 4300 + self.price_offset + 20 * math.sin(i / 700) + (i % 97) * 0.05
        o, c = round(base, 2), round(base + (0.5 if final else 0.01), 2)
        h, lo = round(max(o, c) + (2.0 if final else 0.02), 2), round(min(o, c) - (1.5 if final else 0.01), 2)
        return {"time": int(t.replace(tzinfo=timezone.utc).timestamp()),
                "open": o, "high": h, "low": lo, "close": c, "tick_volume": 100 + i % 50}

    def _bars(self, tf):
        step = timedelta(minutes=self.MINUTES[tf])
        forming = self.forming_open(tf)
        t, out = START, []
        while t <= forming:
            out.append(self.bar(tf, t, final=t < forming))
            t += step
        return out

    # --- the MetaTrader5 calls fetch.py makes ---
    def terminal_info(self):
        return SimpleNamespace(connected=self.connected)

    def account_info(self):
        return SimpleNamespace(login=self.login, server=self.server, company=self.server.split("-")[0], name="Test")

    def symbol_info(self, sym):
        return SimpleNamespace(visible=True, path="Metals\\XAUUSD", description="Gold vs US Dollar", expiration_time=0)

    def symbol_select(self, sym, flag):
        return True

    def last_error(self):
        return (1, "Success")

    def copy_rates_range(self, sym, tf, start, end):
        lo, hi = int(start.timestamp()), int(end.timestamp())
        return [b for b in self._bars(tf) if lo <= b["time"] <= hi]

    def copy_rates_from_pos(self, sym, tf, pos, count):
        bars = self._bars(tf)
        return bars[max(0, len(bars) - pos - count): len(bars) - pos]

    def copy_rates_from(self, sym, tf, date_from, count):
        return []


@pytest.fixture(autouse=True)
def _symbol_visible(monkeypatch):
    monkeypatch.setattr(fetcher, "ensure_mt5_symbol_visible", lambda mt5, sym: (True, sym))


def _fetch(root: Path, broker: FakeBroker, tfs=("15min",), **kw):
    logs = []
    kw.setdefault("update_existing", True)
    res = fetcher.run_fetch_job(
        output_root=str(root), symbols=["XAUUSD"], timeframes=list(tfs),
        start_date=START.replace(tzinfo=timezone.utc),
        flat_under_root=True, mt5_module=broker, own_connection=False,
        log=logs.append, **kw,
    )
    return res, logs


def _hashes(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _csv_rows(path: Path):
    return fetcher.read_csv_candles(str(path))


def test_two_accounts_same_symbol_stay_in_separate_files(tmp_path):
    data = tmp_path / "data"
    a = FakeBroker("BrokerA-Live", 111111)
    b = FakeBroker("BrokerB-Live", 222222, price_offset=0.37, utc_offset=2)
    _fetch(data / "broker_a", a, expected_login=111111, account_name="Broker A")
    before_b = _hashes(data / "broker_a")
    _fetch(data / "broker_b", b, expected_login=222222, account_name="Broker B")

    assert _hashes(data / "broker_a") == before_b, "fetching B touched A's folder"
    fa = backtest.find_csv_files(str(data / "broker_a"), "XAUUSD", "15min", preferred="spot")
    fb = backtest.find_csv_files(str(data / "broker_b"), "XAUUSD", "15min", preferred="spot")
    assert fa and fb
    assert all("broker_a" in p for p in fa) and all("broker_b" in p for p in fb)
    assert {hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in fa}.isdisjoint(
        {hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in fb})

    sa = fetcher.read_source_stamp(str(data / "broker_a" / "XAUUSD"))
    sb = fetcher.read_source_stamp(str(data / "broker_b" / "XAUUSD"))
    assert (sa["server"], sa["logins"], sa["account_names"]) == ("BrokerA-Live", [111111], ["Broker A"])
    assert (sb["server"], sb["logins"], sb["account_names"]) == ("BrokerB-Live", [222222], ["Broker B"])


def test_fetch_saves_up_to_the_last_closed_bar_in_broker_time(tmp_path):
    broker = FakeBroker("BrokerA-Live", 111111)
    res, logs = _fetch(tmp_path / "acct", broker)
    rows = []
    for p in backtest.find_csv_files(str(tmp_path / "acct"), "XAUUSD", "15min", preferred="spot"):
        rows += _csv_rows(Path(p))
    forming = broker.forming_open("TIMEFRAME_M15")
    assert rows[-1]["datetime"] == forming - timedelta(minutes=15)
    assert all(r["datetime"] < forming for r in rows)
    # Broker time runs ahead of UTC: asking MT5 only up to UTC-now would miss these hours.
    assert rows[-1]["datetime"] > datetime.now(timezone.utc).replace(tzinfo=None)
    assert any("still forming" in line for line in logs)
    ver = res["results"][0][2]["verify"]
    assert ver["ok"] and ver["duplicates"] == 0 and ver["candles"] == len(rows)


def test_update_replaces_a_half_built_last_bar_without_duplicates(tmp_path):
    broker = FakeBroker("BrokerA-Live", 111111)
    acct = tmp_path / "acct"
    _fetch(acct, broker)
    path = Path(backtest.find_csv_files(str(acct), "XAUUSD", "15min", preferred="spot")[-1])
    rows = _csv_rows(path)
    # What an older build left behind: the newest bar saved while it was still forming.
    rows[-1] = dict(rows[-1], high=rows[-1]["open"] + 0.02, low=rows[-1]["open"] - 0.01,
                    close=rows[-1]["open"] + 0.01)
    fetcher.write_csv(str(path), rows)
    half_built = rows[-1]["datetime"]

    _fetch(acct, broker)
    after = _csv_rows(path)
    fixed = next(r for r in after if r["datetime"] == half_built)
    final = broker.bar("TIMEFRAME_M15", half_built)
    assert (fixed["high"], fixed["low"], fixed["close"]) == (final["high"], final["low"], final["close"])
    times = [r["datetime"] for r in after]
    assert len(times) == len(set(times)) and times == sorted(times)


def test_fetch_keeps_one_copy_and_removes_an_old_full_csv(tmp_path):
    broker = FakeBroker("BrokerA-Live", 111111)
    acct = tmp_path / "acct"
    _fetch(acct, broker)
    assert not list(acct.rglob("*_FULL.csv"))
    old_full = acct / "XAUUSD" / "15min" / "XAUUSD_15min_FULL.csv"
    old_full.write_text("datetime,open,high,low,close,volume\n2026-09-01 00:00:00,1,2,0.5,1.5,1\n")
    monthly = {k: v for k, v in _hashes(acct).items() if "/2026/" in k}
    res, logs = _fetch(acct, broker)
    assert not old_full.exists()
    assert any("removed XAUUSD_15min_FULL.csv" in line for line in logs)
    assert {k: v for k, v in _hashes(acct).items() if "/2026/" in k}.keys() == monthly.keys()
    assert res["results"][0][2]["verify"]["duplicates"] == 0


def test_other_timeframe_is_untouched(tmp_path):
    broker = FakeBroker("BrokerA-Live", 111111)
    acct = tmp_path / "acct"
    _fetch(acct, broker, tfs=("15min",))
    m15 = {k: v for k, v in _hashes(acct).items() if "/15min/" in k}
    _fetch(acct, broker, tfs=("1hour",))
    assert {k: v for k, v in _hashes(acct).items() if "/15min/" in k} == m15
    assert backtest.find_csv_files(str(acct), "XAUUSD", "1hour", preferred="spot")


def test_folder_filled_from_one_server_refuses_another(tmp_path):
    acct = tmp_path / "acct"
    _fetch(acct, FakeBroker("BrokerA-Live", 111111))
    before = _hashes(acct)
    with pytest.raises(RuntimeError, match="must not be mixed"):
        _fetch(acct, FakeBroker("BrokerB-Live", 222222, price_offset=0.37))
    assert _hashes(acct) == before


def test_wrong_login_or_offline_terminal_writes_nothing(tmp_path):
    acct = tmp_path / "acct"
    with pytest.raises(RuntimeError, match="logged into 111111"):
        _fetch(acct, FakeBroker("BrokerA-Live", 111111), expected_login=999999)
    with pytest.raises(RuntimeError, match="not connected"):
        _fetch(acct, FakeBroker("BrokerA-Live", 111111, connected=False))
    assert not acct.exists() or not any(p.is_file() for p in acct.rglob("*"))


def test_account_folder_collisions_are_reported():
    desk = live_accounts.LiveDesk()
    a = live_accounts.LiveAccount.new("Capital Nine")
    b = live_accounts.LiveAccount.new("capital-nine")
    c = live_accounts.LiveAccount.new("Futures")
    d = live_accounts.LiveAccount.new("Amana Capital")
    desk.accounts = [a, b, c, d]
    assert "capital_nine" in desk.data_folder_conflict(a.id)
    assert "capital_nine" in desk.data_folder_conflict(b.id)
    assert "market folder" in desk.data_folder_conflict(c.id)
    assert desk.data_folder_conflict(d.id) == ""
    b.data_folder = "capital_nine_demo"
    assert desk.data_folder_conflict(a.id) == ""


# --- file check ---------------------------------------------------------------

HEADER = "datetime,open,high,low,close,volume\n"


def _write(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HEADER + "".join(f"{t:%Y-%m-%d %H:%M:%S},{o},{h},{lo},{c},1\n" for t, o, h, lo, c in rows))


def _session_bars(first_day: datetime, days: int):
    """15min bars 01:00–23:45 on weekdays (broker daily break 23:45 → 01:00, weekend closed)."""
    out = []
    for d in range(days):
        day = first_day + timedelta(days=d)
        if day.weekday() >= 5:
            continue
        t = day.replace(hour=1)
        while t.date() == day.date():
            out.append((t, 100.0, 101.0, 99.0, 100.5))
            t += timedelta(minutes=15)
    return out


def test_file_check_flags_bad_data_and_sorts_gaps(tmp_path):
    sym = tmp_path / "XAUUSD" / "15min" / "2026"
    bars = _session_bars(datetime(2026, 9, 1), 20)
    holiday = [b for b in bars if not (b[0].date() == datetime(2026, 9, 7).date() and b[0].hour >= 20)]
    _write(sym / "XAUUSD_15min_2026-09.csv", holiday)
    clean = data_quality.verify_timeframe(str(tmp_path / "XAUUSD"), "15min")
    assert clean["ok"] and clean["duplicates"] == 0
    assert clean["daily_break_starts"] == ["23:45"]
    assert clean["gaps_weekend"] == 2 and clean["gaps_unexpected"] == 1
    assert clean["unexpected_gaps"][0][0] == datetime(2026, 9, 7, 19, 45)

    broken = list(holiday)
    broken.insert(10, broken[5])                                    # duplicate + out of order
    broken.append((datetime(2026, 10, 1, 1, 0), 100, 101, 99, 100))  # another month's row
    broken.append((datetime(2026, 9, 30, 2, 7), 100, 99, 101, 100))  # off grid, high < low
    _write(sym / "XAUUSD_15min_2026-09.csv", broken)
    bad = data_quality.verify_timeframe(str(tmp_path / "XAUUSD"), "15min")
    assert not bad["ok"]
    assert bad["duplicates"] == 1 and bad["out_of_order"] >= 1
    assert bad["wrong_month_file"] == 1 and bad["bad_ohlc"] == 1 and bad["off_grid"] == 1
    assert any("duplicate" in w for w in data_quality.warning_lines(bad))


def test_backtest_loader_rejects_impossible_ohlc_rows(tmp_path):
    folder = tmp_path / "XAUUSD" / "1hour" / "2026"
    _write(folder / "XAUUSD_1hour_2026-09.csv", [
        (datetime(2026, 9, 1, 0, 0), 100, 101, 99, 100.5),
        (datetime(2026, 9, 1, 1, 0), 100, 99, 98, 100.5),  # high below close
    ])
    loaded = backtest.load_candles_df(str(tmp_path), "XAUUSD", "1hour")
    assert loaded.height == 1
    assert loaded["datetime"].to_list() == [datetime(2026, 9, 1, 0, 0)]


# --- manifest -----------------------------------------------------------------

def _run(data_root: Path, out: Path, name: str, extra=None):
    cfg = backtest.BacktestConfig(
        symbol="XAUUSD", timeframes_to_test=["15min"], data_root=str(data_root),
        start_date=datetime(2026, 9, 15), end_date=datetime(2026, 9, 25, 23, 59, 59),
        run_name=name, output_root=str(out),
    )
    backtest.run_backtest_and_export(cfg, extra)
    return run_manifest.load(str(out / name)), cfg


def test_manifest_names_the_exact_files_candles_and_account(tmp_path):
    data = tmp_path / "data"
    _fetch(data / "broker_a", FakeBroker("BrokerA-Live", 111111), account_name="Broker A")
    _fetch(data / "broker_b", FakeBroker("BrokerB-Live", 222222, price_offset=0.37, utc_offset=2),
           account_name="Broker B")
    preset = {"file": "testthis.json", "sha256": "ab" * 32, "differences": []}
    ma, cfg_a = _run(data / "broker_a", tmp_path / "out", "run_a", {"preset": preset})
    mb, _ = _run(data / "broker_b", tmp_path / "out", "run_b")

    for m, folder, server in ((ma, "broker_a", "BrokerA-Live"), (mb, "broker_b", "BrokerB-Live")):
        (inp,) = m["inputs"]
        assert inp["symbol_dir"] == str(data / folder / "XAUUSD")
        assert inp["account"]["server"] == server and inp["account"]["data_folder"] == folder
        for f in inp["files"]:
            assert f["sha256"] == hashlib.sha256(Path(f["path"]).read_bytes()).hexdigest()
            assert f"/{folder}/" in f["path"]
        assert inp["check"]["ok"]
        assert (Path(m["output_dir"]) / run_manifest.MANIFEST_TXT).is_file()
        assert m["app_version"] and m["git_commit"]

    df, first = backtest.load_candles_with_warmup(cfg_a, "15min")
    (inp_a,) = ma["inputs"]
    assert inp_a["candles_loaded"] == df.height and inp_a["warmup_candles"] == first
    assert inp_a["first_in_range"] == f"{df['datetime'][first]:%Y-%m-%d %H:%M}"
    assert inp_a["last"] == f"{df['datetime'][-1]:%Y-%m-%d %H:%M}"
    assert inp_a["candles_sha256"] == backtest.candles_sha256(df)
    assert ma["data_fingerprint"] != mb["data_fingerprint"]
    assert ma["preset"]["file"] == "testthis.json"
    assert "screen matches file" in run_manifest.preset_label(ma)
    assert json.loads((Path(ma["output_dir"]) / run_manifest.MANIFEST_JSON).read_text())["run_name"] == "run_a"


def test_manifest_changes_when_one_candle_changes(tmp_path):
    data = tmp_path / "data"
    _fetch(data / "acct", FakeBroker("BrokerA-Live", 111111))
    m1, _ = _run(data / "acct", tmp_path / "out", "r1")
    # Change a candle actually used by the September run, even when today's
    # fake broker history extends into later months.
    path = next(Path(f["path"]) for f in m1["inputs"][0]["files"] if f["path"].endswith("2026-09.csv"))
    rows = _csv_rows(path)
    target = next(i for i, r in enumerate(rows) if r["datetime"] >= datetime(2026, 9, 20))
    rows[target] = dict(rows[target], close=rows[target]["close"] + 0.01)
    fetcher.write_csv(str(path), rows)
    m2, _ = _run(data / "acct", tmp_path / "out", "r2")
    assert m1["data_fingerprint"] != m2["data_fingerprint"]
    before = next(f for f in m1["inputs"][0]["files"] if f["path"] == str(path))
    after = next(f for f in m2["inputs"][0]["files"] if f["path"] == str(path))
    assert before["sha256"] != after["sha256"]


def test_nonfinite_prices_fail_verification_and_gap_is_not_complete(tmp_path):
    path = tmp_path / "XAUUSD_15min_2026-01.csv"
    _write(path, [(datetime(2026, 1, 5, 10), float("inf"), float("inf"), float("inf"), float("inf"))])
    report = data_quality.verify_files([str(path)], "15min")
    assert not report["ok"] and report["unreadable_rows"] == 1
    _write(path, [(datetime(2026, 1, 5, 10),100,102,99,101),
                  (datetime(2026, 1, 5, 10,30),100,102,99,101)])
    report = data_quality.verify_files([str(path)], "15min")
    assert report["ok"] and not report["complete"]
    assert "COVERAGE NEEDS REVIEW" in data_quality.summary_line(report)
    assert not data_quality.verify_files([], "15min")["complete"]


def test_update_repairs_earlier_gap_instead_of_starting_at_latest(tmp_path):
    broker = FakeBroker("BrokerA-Live", 111111)
    root = tmp_path / "acct"
    # Keep two bars with one missing interior 15m candle.
    t = datetime(2026, 9, 15, 10)
    rows = fetcher._rates_to_candles([broker.bar("TIMEFRAME_M15", dt) for dt in (t, t+timedelta(minutes=30))])
    path = fetcher.monthly_csv_path("XAUUSD", "15min", 2026, 9, str(root))
    fetcher.write_csv(path, rows)
    _fetch(root, broker)
    after = fetcher.read_csv_candles(path)
    assert any(c["datetime"] == t+timedelta(minutes=15) for c in after)
    assert next(c for c in after if c["datetime"] == t)["close"] == rows[0]["close"]


def test_empty_first_fetch_is_unavailable_not_current(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "fetch_from_mock", lambda *a, **kw: [])
    result = fetcher.run_fetch_job(output_root=str(tmp_path), symbols=["XAUUSD"], timeframes=["1hour"],
                                   start_date=datetime(2026,1,1), end_date=datetime(2026,1,31),
                                   use_mock=True, flat_under_root=True, log=lambda m:None)
    assert result["up_to_date_count"] == 0
    assert result["unavailable_chunks"] == 1
    assert not result["results"][0][2]["verify"]["complete"]
