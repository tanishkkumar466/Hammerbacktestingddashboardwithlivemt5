"""Tests for fetch.py data-folder detect + merge helpers."""

from datetime import datetime, timezone
from pathlib import Path

import fetch as fetcher


def test_merge_candles_dedupes_and_sorts():
    a = [
        {"datetime": datetime(2026, 1, 1, 1, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1},
        {"datetime": datetime(2026, 1, 1, 2, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1},
    ]
    b = [
        {"datetime": datetime(2026, 1, 1, 2, 0), "open": 9, "high": 10, "low": 8, "close": 9.5, "volume": 2},
        {"datetime": datetime(2026, 1, 1, 3, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1},
    ]
    merged = fetcher.merge_candles(a, b)
    assert len(merged) == 3
    assert merged[1]["open"] == 9
    assert merged[2]["datetime"] == datetime(2026, 1, 1, 3, 0)


def test_detect_latest_bar_from_monthly(tmp_path: Path):
    root = tmp_path / "data"
    path = fetcher.monthly_csv_path("XAUUSD", "1hour", 2026, 7, output_root=str(root))
    candles = [
        {"datetime": datetime(2026, 7, 1, 1, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10},
        {"datetime": datetime(2026, 7, 2, 5, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 11},
    ]
    fetcher.write_csv(path, candles)
    latest = fetcher.detect_latest_bar("XAUUSD", "1hour", output_root=str(root))
    assert latest == datetime(2026, 7, 2, 5, 0)


def test_detect_data_folder_symbols(tmp_path: Path):
    root = tmp_path / "data"
    (root / "XAUUSD").mkdir(parents=True)
    (root / "EURUSD").mkdir(parents=True)
    assert fetcher.detect_data_folder_symbols(str(root)) == ["EURUSD", "XAUUSD"]


def test_classify_market_type_spot_vs_futures():
    assert fetcher.classify_market_type("XAUUSD") == fetcher.MARKET_SPOT
    assert fetcher.classify_market_type("EURUSD") == fetcher.MARKET_SPOT
    assert fetcher.classify_market_type("XAUUSD.s") == fetcher.MARKET_SPOT
    assert fetcher.classify_market_type("GCZ5") == fetcher.MARKET_FUTURES
    assert fetcher.classify_market_type("XAUz25") == fetcher.MARKET_FUTURES
    assert fetcher.classify_market_type("GOLD_FUT") == fetcher.MARKET_FUTURES


def test_market_data_root_and_inventory(tmp_path: Path):
    root = tmp_path / "data"
    (root / "spot" / "XAUUSD").mkdir(parents=True)
    (root / "futures" / "GCZ5").mkdir(parents=True)
    (root / "XAUUSD").mkdir(parents=True)  # legacy
    assert fetcher.market_data_root(str(root), "spot").endswith("spot")
    assert fetcher.market_data_root(str(root), "futures").endswith("futures")
    inv = fetcher.detect_market_inventory(str(root))
    assert "XAUUSD" in inv["spot"]
    assert "GCZ5" in inv["futures"]
    assert "XAUUSD" in inv["legacy_spot"]


def test_disconnect_shared_does_not_shutdown():
    class FakeMT5:
        def __init__(self):
            self.shutdown_calls = 0

        def shutdown(self):
            self.shutdown_calls += 1

    fake = FakeMT5()
    fetcher.disconnect_from_mt5(fake, owned=False, log=lambda _m: None)
    assert fake.shutdown_calls == 0
    fetcher.disconnect_from_mt5(fake, owned=True, log=lambda _m: None)
    assert fake.shutdown_calls == 1


def test_write_or_merge_monthly(tmp_path: Path):
    path = tmp_path / "m.csv"
    first = [
        {"datetime": datetime(2026, 1, 1, 1, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1},
    ]
    second = [
        {"datetime": datetime(2026, 1, 1, 2, 0), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1},
    ]
    n1 = fetcher.write_or_merge_monthly(str(path), first, merge=False)
    n2 = fetcher.write_or_merge_monthly(str(path), second, merge=True)
    assert n1 == 1
    assert n2 == 2
    assert len(fetcher.read_csv_candles(str(path))) == 2


def test_rates_to_candles_skips_bad_timestamps():
    class Row(dict):
        pass

    good = Row(time=1_704_067_200, open=1, high=2, low=0.5, close=1.5, tick_volume=3)
    bad = Row(time=-1, open=1, high=2, low=0.5, close=1.5, tick_volume=3)
    candles = fetcher._rates_to_candles([good, bad])
    assert len(candles) == 1
    assert candles[0]["close"] == 1.5
    assert candles[0]["volume"] == 3


def test_iter_fetch_subchunks_splits_m1_not_h1():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 20, 23, 59, 59, tzinfo=timezone.utc)
    m1 = list(fetcher.iter_fetch_subchunks(start, end, "1min"))
    h1 = list(fetcher.iter_fetch_subchunks(start, end, "1hour"))
    assert len(m1) >= 2
    assert len(h1) == 1
    assert h1[0][0] == start
    assert h1[0][1] == end


def test_verify_symbol_resolves_alias(monkeypatch):
    class FakeInfo:
        visible = True

    class FakeMT5:
        def symbol_info(self, sym):
            if sym == "XAUUSDm":
                return FakeInfo()
            return None

        def symbol_get(self):
            return []

        def symbol_select(self, sym, visible):
            return True

    monkeypatch.setattr(
        fetcher,
        "ensure_mt5_symbol_visible",
        lambda mt5, sym: (True, "XAUUSDm"),
    )
    ok, resolved = fetcher.verify_symbol(FakeMT5(), "XAUUSD", log=lambda _m: None)
    assert ok is True
    assert resolved == "XAUUSDm"


def test_resolve_write_root_legacy_spot(tmp_path: Path):
    root = tmp_path / "data"
    (root / "XAUUSD").mkdir(parents=True)
    wr = fetcher.resolve_write_root(str(root), "XAUUSD", "spot")
    assert wr == str(root)
    wr_f = fetcher.resolve_write_root(str(root), "GCZ5", "futures")
    assert wr_f.endswith("futures")


# Regression cases from the fetch audit: these exercise the actual writer.
import pytest
from datetime import timedelta
from types import SimpleNamespace


def _candle(t, price=100):
    return dict(datetime=t, open=price, high=price+2, low=price-1, close=price+1, volume=1)


def _download(tmp_path, monkeypatch, response, **kwargs):
    monkeypatch.setattr(fetcher, "fetch_from_mt5", response)
    return fetcher.fetch_and_save(None, "XAUUSD", "1min", "TIMEFRAME_M1",
                                 datetime(2026, 1, 1, tzinfo=timezone.utc),
                                 datetime(2026, 1, 20, 23, 59, 59, tzinfo=timezone.utc),
                                 False, str(tmp_path), history_warmed=True, log=lambda m: None, **kwargs)


def test_partial_failure_preserves_complete_month_and_reports_failure(tmp_path, monkeypatch):
    path = fetcher.monthly_csv_path("XAUUSD", "1min", 2026, 1, str(tmp_path))
    fetcher.write_csv(path, [_candle(datetime(2026, 1, i)) for i in range(1, 21)])
    original = Path(path).read_bytes()
    def response(mt5, sym, tf, start, end, **kw):
        return None if start.day == 8 else [_candle(start.replace(tzinfo=None))]
    result = _download(tmp_path, monkeypatch, response)
    assert result["failed_chunks"] == ["2026-01"]
    assert result["total_saved"] == 0
    assert Path(path).read_bytes() == original


def test_out_of_range_candles_never_reach_disk(tmp_path, monkeypatch):
    result = _download(tmp_path, monkeypatch, lambda *a, **k: [_candle(datetime(2026, 6, 18))])
    assert result["failed_chunks"] == ["2026-01"]
    assert not list(tmp_path.rglob("*.csv"))


def test_bad_broker_response_retried_instead_of_being_treated_as_empty(monkeypatch):
    class MT5:
        TIMEFRAME_M1 = 1
        calls = 0
        def copy_rates_range(self, *args):
            self.calls += 1
            return [dict(time=int(datetime(2026, 6, 18, tzinfo=timezone.utc).timestamp()),
                         open=100, high=102, low=99, close=101, tick_volume=1)]
    mt5 = MT5()
    monkeypatch.setattr(fetcher.time, "sleep", lambda seconds: None)
    result = fetcher.fetch_from_mt5(mt5, "XAUUSD", "TIMEFRAME_M1",
                                    datetime(2020, 1, 1), datetime(2020, 1, 31))
    assert result is None
    assert mt5.calls == fetcher.MAX_RETRIES


def test_full_migration_keeps_old_years_and_newer_monthly_prices(tmp_path):
    folder = tmp_path / "XAUUSD" / "1hour"
    folder.mkdir(parents=True)
    full = folder / "XAUUSD_1hour_FULL.csv"
    t = datetime(2025, 1, 1)
    fetcher.write_csv(str(full), [_candle(t), _candle(datetime(2026, 1, 20))])
    monthly = fetcher.monthly_csv_path("XAUUSD", "1hour", 2025, 1, str(tmp_path))
    fetcher.write_csv(monthly, [_candle(t, 200)])
    fetcher.remove_full_copy("XAUUSD", "1hour", str(tmp_path))
    assert not full.exists()
    assert fetcher.read_csv_candles(monthly)[0]["open"] == 200
    assert fetcher.detect_latest_bar("XAUUSD", "1hour", str(tmp_path)) == datetime(2026, 1, 20)


def test_invalid_full_migration_retains_original(tmp_path):
    folder = tmp_path / "XAUUSD" / "1hour"
    folder.mkdir(parents=True)
    full = folder / "XAUUSD_1hour_FULL.csv"
    full.write_text("datetime,open,high,low,close,volume\ninvalid,1,2,0.5,1.5,1\n")
    original = full.read_bytes()
    with pytest.raises(ValueError, match="safely migrate"):
        fetcher.remove_full_copy("XAUUSD", "1hour", str(tmp_path))
    assert full.read_bytes() == original


def test_cancel_between_subchunks_does_not_commit_partial_month(tmp_path, monkeypatch):
    state = {"stop":False, "calls":0}
    def response(mt5, sym, tf, start, end, **kw):
        state.update(stop=True, calls=state["calls"]+1)
        return [_candle(start.replace(tzinfo=None))]
    result = _download(tmp_path, monkeypatch, response, should_stop=lambda: state["stop"])
    assert state["calls"] == 1
    assert result["cancelled"]
    assert not list(tmp_path.rglob("*.csv"))


def test_full_refresh_empty_response_preserves_old_file_but_reports_not_refreshed(tmp_path, monkeypatch):
    path = fetcher.monthly_csv_path("XAUUSD", "1min", 2026, 1, str(tmp_path))
    fetcher.write_csv(path, [_candle(datetime(2026, 1, 1))])
    original = Path(path).read_bytes()
    result = _download(tmp_path, monkeypatch, lambda *a, **kw: [])
    assert Path(path).read_bytes() == original
    assert result["unavailable_chunks"] == result["preserved_chunks"] == ["2026-01"]


def test_rollover_uses_cutoff_from_before_the_copy(tmp_path, monkeypatch):
    state = {"copied":False}
    t = datetime(2026, 1, 20, 10)
    def cutoff(*a, **kw):
        assert not state["copied"]
        return t
    def response(*a, **kw):
        state["copied"] = True
        return [_candle(t-timedelta(minutes=15)), _candle(t)]
    monkeypatch.setattr(fetcher, "forming_bar_open", cutoff)
    monkeypatch.setattr(fetcher, "fetch_from_mt5", response)
    result = fetcher.fetch_and_save(None, "XAUUSD", "15min", "TIMEFRAME_M15",
                                    t.replace(tzinfo=timezone.utc)-timedelta(minutes=15),
                                    t.replace(tzinfo=timezone.utc)+timedelta(hours=1), False,
                                    str(tmp_path), history_warmed=True, live_tail=True, log=lambda m: None)
    assert result["total_saved"] == 1
    assert result["dropped_forming_bar"] == "2026-01-20 10:00:00"


def test_unknown_forming_cutoff_never_commits_unverified_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "forming_bar_open", lambda *a, **k: None)
    result = _download(tmp_path, monkeypatch, lambda *a, **k: [], live_tail=True)
    assert result["failed_chunks"] == ["2026-01"]
    assert not list(tmp_path.rglob("*.csv"))


def test_missing_account_identity_fails_closed():
    mt5 = SimpleNamespace(terminal_info=lambda: SimpleNamespace(connected=True), account_info=lambda: None)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        fetcher.connected_source(mt5, use_mock=False, expected_login=100)


def test_contract_months_do_not_share_a_disk_folder(tmp_path):
    path = fetcher.monthly_csv_path("GC_DEC26", "1min", 2026, 1, str(tmp_path))
    fetcher.write_csv(path, [_candle(datetime(2026, 1, 1))])
    assert fetcher.disk_symbol_folder(str(tmp_path), "GC_JAN27", "GC_JAN27") == "GC_JAN27"


def test_partial_full_refresh_preserves_dates_outside_requested_range_and_backup(tmp_path, monkeypatch):
    path = fetcher.monthly_csv_path("XAUUSD", "15min", 2026, 1, str(tmp_path))
    original_rows = [_candle(datetime(2026, 1, i)) for i in (1, 10, 20)]
    fetcher.write_csv(path, original_rows)
    original = Path(path).read_bytes()
    monkeypatch.setattr(fetcher, "fetch_from_mt5", lambda *a, **kw: [_candle(datetime(2026, 1, 10), 200)])
    fetcher.fetch_and_save(None, "XAUUSD", "15min", "TIMEFRAME_M15", datetime(2026, 1, 10),
                          datetime(2026, 1, 10, 23, 59), False, str(tmp_path), history_warmed=True, log=lambda m: None)
    rows = fetcher.read_csv_candles(path)
    assert [r["datetime"].day for r in rows] == [1, 10, 20]
    assert rows[1]["open"] == 200
    assert next(tmp_path.rglob("*.bak")).read_bytes() == original


def test_local_repair_preserves_unique_candles_moves_wrong_month_and_backs_up(tmp_path):
    sym = tmp_path / "XAUUSD"
    old = fetcher.monthly_csv_path("XAUUSD", "1min", 2020, 1, str(tmp_path))
    proper = fetcher.monthly_csv_path("XAUUSD", "1min", 2026, 6, str(tmp_path))
    t = datetime(2026, 6, 18, 14, 51)
    fetcher.write_csv(old, [_candle(t), _candle(t)])
    fetcher.write_csv(proper, [_candle(t), _candle(t+timedelta(minutes=1))])
    original = Path(old).read_bytes()
    plan = fetcher.repair_local_history(str(sym), "1min", dry_run=True)
    assert Path(old).exists() and plan["duplicates_removed"] == 2
    fetcher.repair_local_history(str(sym), "1min")
    assert not Path(old).exists()
    assert len(fetcher.read_csv_candles(proper)) == 2
    assert next(Path(old).parent.glob("*.bak")).read_bytes() == original
    again = fetcher.repair_local_history(str(sym), "1min", dry_run=True)
    assert again["files_rewritten"] == again["obsolete_files"] == 0


def test_local_repair_conflict_refuses_all_mutation(tmp_path):
    t = datetime(2026, 1, 1)
    a = fetcher.monthly_csv_path("XAUUSD", "1min", 2020, 1, str(tmp_path))
    b = fetcher.monthly_csv_path("XAUUSD", "1min", 2026, 1, str(tmp_path))
    fetcher.write_csv(a, [_candle(t)])
    fetcher.write_csv(b, [_candle(t, 200)])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.csv")}
    with pytest.raises(ValueError, match="Conflicting candles"):
        fetcher.repair_local_history(str(tmp_path / "XAUUSD"), "1min")
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.csv")} == before


def test_cli_delegates_to_same_checked_pipeline(monkeypatch):
    seen = {}
    monkeypatch.setattr(fetcher, "run_fetch_job", lambda **kw: seen.update(kw))
    fetcher.run_fetcher(use_mock=True)
    assert seen["use_mock"] and not seen["update_existing"]
    assert seen["start_date"] == fetcher.START_DATE


def test_corrupt_source_stamp_cannot_bypass_feed_guard(tmp_path):
    (tmp_path / "_source.json").write_text("{bad json")
    with pytest.raises(RuntimeError, match="Cannot verify source stamp"):
        fetcher.check_source_stamp(str(tmp_path), {"server":"BrokerB"})


def test_contract_identifier_survives_broker_dot_suffix(tmp_path):
    import data_paths
    assert data_paths.symbol_key("GC_DEC26.r") == "GC_DEC26"
    assert data_paths.symbol_key("GC_DEC26.r") != data_paths.symbol_key("GC_JAN27.r")
    assert data_paths.symbol_key("XAUUSD.r") == "XAUUSD"


def test_plain_incremental_append_does_not_create_unbounded_backups(tmp_path, monkeypatch):
    path = fetcher.monthly_csv_path("XAUUSD", "15min", 2026, 1, str(tmp_path))
    fetcher.write_csv(path, [_candle(datetime(2026, 1, 1))])
    monkeypatch.setattr(fetcher, "fetch_from_mt5", lambda *a, **kw: [_candle(datetime(2026, 1, 2))])
    fetcher.fetch_and_save(None, "XAUUSD", "15min", "TIMEFRAME_M15", datetime(2026, 1, 2),
                          datetime(2026, 1, 2, 23, 59), False, str(tmp_path), update_existing=True,
                          history_warmed=True, log=lambda m:None)
    assert len(fetcher.read_csv_candles(path)) == 2
    assert not list(tmp_path.rglob("*.bak"))


def test_descriptive_instrument_suffixes_are_not_collapsed():
    import data_paths
    assert data_paths.symbol_key("WTI_CASH") != data_paths.symbol_key("WTI_SPOT")
    assert data_paths.symbol_key("XAUUSD_r") == "XAUUSD"
    assert data_paths.symbol_key("NASUSD_") == "NASUSD"


def test_unreadable_existing_row_is_backed_up_before_a_valid_download_replaces_it(tmp_path, monkeypatch):
    path = fetcher.monthly_csv_path("XAUUSD", "15min", 2026, 1, str(tmp_path))
    fetcher.write_csv(path, [_candle(datetime(2026, 1, 1))])
    with open(path, "a") as handle:
        handle.write("bad-date,100,102,99,101,1\n")
    original = Path(path).read_bytes()
    monkeypatch.setattr(fetcher, "fetch_from_mt5", lambda *a, **kw: [_candle(datetime(2026, 1, 1))])
    fetcher.fetch_and_save(None, "XAUUSD", "15min", "TIMEFRAME_M15", datetime(2026, 1, 1),
                          datetime(2026, 1, 1, 23, 59), False, str(tmp_path), update_existing=True,
                          history_warmed=True, log=lambda m:None)
    assert next(tmp_path.rglob("*.bak")).read_bytes() == original
    assert len(fetcher.read_csv_candles(path)) == 1


# App-owned auto-update scheduling uses local wall-clock time.
def test_auto_schedule_daily_and_weekly_boundaries():
    row = fetcher.AutoFetchSchedule('a', ['XAUUSD'], ['5min'], at_time='18:00')
    assert row.next_after(datetime(2026, 11, 29, 17, 59)) == datetime(2026, 11, 29, 18)
    assert row.next_after(datetime(2026, 11, 29, 18)) == datetime(2026, 11, 30, 18)
    row.frequency, row.weekday = 'Weekly', 0
    assert row.next_after(datetime(2026, 11, 29, 19)) == datetime(2026, 11, 30, 18)
    assert row.next_after(datetime(2026, 11, 30, 18)) == datetime(2026, 12, 7, 18)


def test_auto_schedule_overdue_catches_up_once_and_disabled_never_runs():
    row = fetcher.AutoFetchSchedule('a', ['XAUUSD'], ['5min'], next_run='2026-01-01T18:00:00')
    now = datetime(2026, 11, 29, 19)
    assert row.due(now)
    row.next_run = row.next_after(now).isoformat()
    assert row.next_run == '2026-11-30T18:00:00'
    assert not row.due(now)
    row.next_run, row.enabled = '2026-01-01T18:00:00', False
    assert not row.due(now)


def test_auto_schedule_validation_and_no_credentials_in_storage():
    import pytest
    raw = dict(account_id='a', symbols=['XAUUSD', 'XAUUSD'], timeframes=['5min'], password='secret')
    row = fetcher.AutoFetchSchedule.from_dict(raw)
    assert row.symbols == ['XAUUSD']
    assert 'password' not in row.to_dict()
    for overrides in [dict(symbols=['../data']), dict(timeframes=[]), dict(at_time='25:00'),
                      dict(frequency='Hourly'), dict(weekday=8), dict(enabled='false'),
                      dict(next_run='2026-01-01T18:00:00+05:30')]:
        with pytest.raises((ValueError, TypeError)):
            fetcher.AutoFetchSchedule.from_dict(dict(raw, **overrides))


def test_auto_fetch_status_does_not_hide_failed_or_cancelled_chunks():
    result = dict(results=[('XAUUSD', '5min', {})], total_saved=3, up_to_date_count=0)
    assert fetcher.auto_fetch_result_status(result)[0]
    for key in ['failed_chunks', 'unavailable_chunks', 'preserved_chunks', 'verify_problems', 'cancelled']:
        assert not fetcher.auto_fetch_result_status(dict(result, **{key: 1}))[0]
    assert not fetcher.auto_fetch_result_status(dict(results=[], total_saved=0))[0]
    assert fetcher.auto_fetch_result_status(dict(result, total_saved=0, up_to_date_count=1))[0]
    assert not fetcher.auto_fetch_result_status(dict(result, results=[('XAUUSD','5min',{'verify':{'ok':False}})]))[0]
