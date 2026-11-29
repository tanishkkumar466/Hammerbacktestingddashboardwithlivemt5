"""
Fetch (writer) and backtest (reader) agree on where CSVs live:
broker-suffixed symbol folders, empty folders, spot/legacy per timeframe,
futures inside a Live account folder, custom-timeframe conversion.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import backtest
import candle_resample as cr
import data_paths
import fetch as fetcher

HEADER = "datetime,open,high,low,close,volume\n"


def _csv(folder: Path, name: str, rows: str = "") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(HEADER + rows)


def _hourly_rows(day: str, hours: int) -> str:
    return "".join(f"{day} {h:02d}:00:00,100,101,99,100.5,10\n" for h in range(hours))


def test_symbol_key_strips_only_recognized_broker_suffixes():
    for name in ("XAUUSD", "XAUUSD.r", "XAUUSDm", "xauusd#", "XAU/USD", "XAUUSD.pro"):
        assert data_paths.symbol_key(name) == "XAUUSD", name
    assert data_paths.symbol_key("EURUSD.r") == "EURUSD"
    assert data_paths.symbol_key("GCZ5") == "GCZ5"
    # Unrecognized identifiers stay separate: imported instruments must not be
    # silently merged into another symbol's price history.
    assert data_paths.symbol_key("XAUUSD_i") == "XAUUSD_I"
    assert data_paths.symbol_key("NIFTY_I") == "NIFTY_I"
    assert data_paths.symbol_key("WTI_CASH") == "WTI_CASH"


def test_backtest_for_xauusd_finds_the_broker_folder_xauusd_r(tmp_path: Path):
    data = tmp_path / "data"
    _csv(data / "XAUUSD.r" / "15min" / "2026", "XAUUSD.r_15min_2026-09.csv")
    files = backtest.find_csv_files(str(data), "XAUUSD", "15min", preferred="spot")
    assert len(files) == 1 and "XAUUSD.r" in files[0]
    assert backtest.expand_market_targets(str(data), "XAUUSD", "spot") == [("spot", str(data), "XAUUSD.r")]
    # and the other way round
    data2 = tmp_path / "data2"
    _csv(data2 / "XAUUSD" / "15min" / "2026", "XAUUSD_15min_2026-09.csv")
    assert backtest.find_csv_files(str(data2), "XAUUSD.r", "15min", preferred="spot")


def test_empty_folder_does_not_hide_the_one_with_data(tmp_path: Path):
    data = tmp_path / "data"
    (data / "XAUUSD" / "15min").mkdir(parents=True)
    _csv(data / "XAUUSD.r" / "15min" / "2026", "XAUUSD.r_15min_2026-09.csv")
    files = backtest.find_csv_files(str(data), "XAUUSD", "15min", preferred="spot")
    assert len(files) == 1 and "XAUUSD.r" in files[0]


def test_spot_folder_with_some_timeframes_does_not_hide_legacy_ones(tmp_path: Path):
    data = tmp_path / "data"
    _csv(data / "spot" / "XAUUSD" / "1hour" / "2026", "XAUUSD_1hour_2026-09.csv")
    _csv(data / "XAUUSD" / "15min" / "2026", "XAUUSD_15min_2026-09.csv")
    spot = backtest.find_csv_files(str(data), "XAUUSD", "1hour", preferred="spot")
    assert Path(spot[0]).relative_to(data).parts[0] == "spot"
    legacy = backtest.find_csv_files(str(data), "XAUUSD", "15min", preferred="spot")
    assert len(legacy) == 1 and Path(legacy[0]).relative_to(data).parts[0] == "XAUUSD"
    assert backtest.find_csv_files(str(data), "XAUUSD", "15min", preferred="futures") == []


def test_detect_latest_bar_does_not_create_folders(tmp_path: Path):
    root = tmp_path / "acct"
    root.mkdir()
    assert fetcher.detect_latest_bar("XAUUSD", "12min", output_root=str(root)) is None
    assert list(root.iterdir()) == []


def _mock_fetch(root: Path, **kw):
    logs = []
    res = fetcher.run_fetch_job(
        output_root=str(root), symbols=["XAUUSD"], timeframes=["1hour"],
        start_date=datetime(2026, 9, 1, tzinfo=timezone.utc),
        end_date=datetime(2026, 9, 2, 23, 0, tzinfo=timezone.utc),
        use_mock=True, flat_under_root=True, log=logs.append, **kw,
    )
    return res, logs


def test_account_update_continues_in_the_existing_broker_folder(tmp_path: Path):
    acct = tmp_path / "data" / "ic_markets"
    _csv(acct / "XAUUSD.r" / "1hour" / "2026", "XAUUSD.r_1hour_2026-09.csv",
         _hourly_rows("2026-09-01", 24))
    _res, logs = _mock_fetch(acct, update_existing=True)
    assert any("existing spot data through 2026-09-01 23:00:00" in line for line in logs), logs
    assert sorted(p.name for p in acct.iterdir()) == ["XAUUSD.r"]
    rows = fetcher.read_csv_candles(str(acct / "XAUUSD.r" / "1hour" / "2026" / "XAUUSD.r_1hour_2026-09.csv"))
    assert rows[0]["datetime"] == datetime(2026, 9, 1, 0) and rows[-1]["datetime"] == datetime(2026, 9, 2, 23)
    files = backtest.find_csv_files(str(acct), "XAUUSD", "1hour", preferred="spot")
    assert len(files) == 1


def test_account_futures_fetch_is_found_by_the_futures_backtest(tmp_path: Path):
    acct = tmp_path / "data" / "ic_markets"
    res, _ = _mock_fetch(acct, update_existing=False, market_type="futures")
    assert res["write_root"] == str(acct / "futures")
    assert backtest.expand_market_targets(str(acct), "XAUUSD", "futures") == [
        ("futures", str(acct / "futures"), "XAUUSD")]
    assert backtest.find_csv_files(str(acct), "XAUUSD", "1hour", preferred="futures")
    assert backtest.find_csv_files(str(acct), "XAUUSD", "1hour", preferred="spot") == []


def test_account_auto_market_stays_flat(tmp_path: Path):
    acct = tmp_path / "data" / "ic_markets"
    res, _ = _mock_fetch(acct, update_existing=False)
    assert res["write_root"] == str(acct)
    assert backtest.find_csv_files(str(acct), "XAUUSD", "1hour", preferred="spot")


def test_convert_writes_next_to_the_1min_data(tmp_path: Path):
    acct = tmp_path / "data" / "ic_markets"
    rows = "".join(f"2026-09-01 00:{m:02d}:00,100,101,99,100.5,1\n" for m in range(12))
    _csv(acct / "XAUUSD.r" / "1min" / "2026", "XAUUSD.r_1min_2026-09.csv", rows)
    out = cr.convert_1min_to_custom_timeframes(str(acct), "XAUUSD", [4])
    assert out == {"4min": 3}
    assert sorted(p.name for p in acct.iterdir()) == ["XAUUSD.r"]
    assert backtest.find_csv_files(str(acct), "XAUUSD", "4min", preferred="spot")


def test_missing_timeframe_message_lists_what_exists_and_where(tmp_path: Path):
    data = tmp_path / "data"
    _csv(data / "XAUUSD" / "1hour" / "2026", "XAUUSD_1hour_2026-09.csv")
    (data / "XAUUSD" / "12min").mkdir(parents=True)
    _csv(data / "ic_markets" / "XAUUSD.r" / "12min" / "2026", "XAUUSD.r_12min_2026-09.csv")
    msg = backtest.describe_missing_timeframe(str(data), "XAUUSD", "12min", "spot")
    assert "has: 1hour" in msg
    assert str(data / "ic_markets" / "XAUUSD.r") in msg
