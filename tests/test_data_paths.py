"""CSV / data-root resolution: cwd, spot, futures, both."""
from __future__ import annotations

from pathlib import Path

import backtest


def test_resolve_data_root_prefers_app_anchor_over_cwd(tmp_path: Path, monkeypatch):
    app = tmp_path / "app"
    (app / "data" / "XAUUSD" / "1hour" / "2024").mkdir(parents=True)
    (app / "data" / "XAUUSD" / "1hour" / "2024" / "XAUUSD_1hour_2024-01.csv").write_text(
        "datetime,open,high,low,close\n"
    )
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)

    root = backtest.resolve_data_root("data", anchor_dir=str(app))
    assert root == str(app / "data")
    files = backtest.find_csv_files(root, "XAUUSD", "1hour", preferred="spot")
    assert len(files) == 1


def test_spot_uses_legacy_folder(tmp_path: Path):
    data = tmp_path / "data"
    legacy = data / "XAUUSD" / "1hour" / "2024"
    legacy.mkdir(parents=True)
    (legacy / "XAUUSD_1hour_2024-01.csv").write_text("datetime,open,high,low,close\n")

    eff_root, eff_sym = backtest.resolve_symbol_data_root(
        str(data), "xauusd", preferred="spot",
    )
    assert eff_root == str(data)
    assert eff_sym == "XAUUSD"
    assert backtest.find_csv_files(str(data), "XAUUSD", "1hour", preferred="spot")


def test_spot_prefers_spot_folder_over_legacy(tmp_path: Path):
    data = tmp_path / "data"
    legacy = data / "XAUUSD" / "1hour" / "2024"
    legacy.mkdir(parents=True)
    (legacy / "XAUUSD_1hour_2024-01.csv").write_text("datetime,open,high,low,close\n")
    spot = data / "spot" / "XAUUSD" / "1hour" / "2024"
    spot.mkdir(parents=True)
    (spot / "XAUUSD_1hour_2024-02.csv").write_text("datetime,open,high,low,close\n")

    eff_root, _ = backtest.resolve_symbol_data_root(str(data), "XAUUSD", preferred="spot")
    assert Path(eff_root).name == "spot"
    files = backtest.find_csv_files(str(data), "XAUUSD", "1hour", preferred="spot")
    assert any("2024-02" in f for f in files)


def test_preferred_spot_and_futures_when_both_exist(tmp_path: Path):
    data = tmp_path / "data"
    for market, month in (("spot", "01"), ("futures", "02")):
        folder = data / market / "XAUUSD" / "1hour" / "2024"
        folder.mkdir(parents=True)
        (folder / f"XAUUSD_1hour_2024-{month}.csv").write_text(
            "datetime,open,high,low,close\n"
        )

    spot_root, _ = backtest.resolve_symbol_data_root(
        str(data), "XAUUSD", preferred="spot",
    )
    fut_root, _ = backtest.resolve_symbol_data_root(
        str(data), "XAUUSD", preferred="futures",
    )
    assert Path(spot_root).name == "spot"
    assert Path(fut_root).name == "futures"

    targets = backtest.expand_market_targets(str(data), "XAUUSD", "both")
    assert [t[0] for t in targets] == ["spot", "futures"]


def test_find_available_symbols_lists_nested(tmp_path: Path):
    data = tmp_path / "data"
    (data / "XAUUSD").mkdir(parents=True)
    (data / "spot" / "EURUSD").mkdir(parents=True)
    (data / "futures" / "GCZ5").mkdir(parents=True)

    labels = backtest.find_available_symbols(str(data))
    assert "XAUUSD" in labels
    assert "spot/EURUSD" in labels
    assert "futures/GCZ5" in labels

    labels2 = backtest.find_available_symbols(str(data / "spot"))
    assert "spot/EURUSD" in labels2
    assert "futures/GCZ5" in labels2


def test_market_data_default_is_spot():
    assert backtest.BacktestConfig().market_data == backtest.MarketDataSource.SPOT
    assert [e.value for e in backtest.MarketDataSource] == ["spot", "futures", "both"]


# TradingView exports stay directly inside data/<SYMBOL>/; no converted copies.
import csv
import os
from datetime import datetime
import pytest
import data_paths
import logic
import sessions


def _tv_file(root, symbol="NIFTY", minutes=5, rows=None, volume=False, filename=None):
    folder=root/symbol
    folder.mkdir(parents=True,exist_ok=True)
    path=folder/(filename or f"NSE_DLY_{symbol}, {minutes}.csv")
    with path.open("w",encoding="utf-8-sig",newline="") as handle:
        writer=csv.writer(handle)
        writer.writerow(["time","open","high","low","close"] + (["Volume"] if volume else []) + ["EMA","Plot","EMA","Plot"])
        for row in rows or [("2026-11-27T09:15:00+05:30",100,104,98,102),
                            ("2026-11-27T09:20:00+05:30",102,106,100,104)]:
            writer.writerow(list(row)+["99999","12345","77777","999"])
    return path


@pytest.mark.parametrize("minutes,folder",[(5,"5min"),(10,"10min"),(15,"15min"),(30,"30min"),(60,"1hour")])
def test_tradingview_timeframe_discovery_and_native_resolution(tmp_path,minutes,folder):
    p=_tv_file(tmp_path,minutes=minutes,filename=f"NSE_DLY_NIFTY, {minutes} (1).csv")
    assert data_paths.tradingview_timeframe(p.name)==folder
    assert data_paths.has_csv(str(p.parent))
    inv=data_paths.symbols_with_data(str(tmp_path))
    assert len(inv)==1 and inv[0]['symbol']=='NIFTY' and inv[0]['timeframes']==[folder]
    assert backtest.find_csv_files(str(tmp_path),'NIFTY',folder)==[str(p)]
    # Case-insensitive symbol selection still works.
    assert backtest.find_csv_files(str(tmp_path),'nifty',folder)==[str(p)]


def test_tradingview_iso_preserves_ist_ignores_studies_and_supports_date_filter(tmp_path):
    p=_tv_file(tmp_path)
    original=p.read_bytes()
    df=backtest.load_candles_df(str(tmp_path),'NIFTY','5min')
    assert df.columns==['datetime','open','high','low','close']
    assert df['datetime'].to_list()==[datetime(2026,11,27,9,15),datetime(2026,11,27,9,20)]
    assert df['close'].to_list()==[102.,104.]
    assert not df['datetime'].dtype.time_zone
    cut=backtest.load_candles_df(str(tmp_path),'NIFTY','5min',datetime(2026,11,27,9,20))
    assert cut.height==1 and cut['close'][0]==104
    assert p.read_bytes()==original


def test_tradingview_banknifty_and_arbitrary_future_symbols_are_not_accounts(tmp_path):
    _tv_file(tmp_path,'NIFTY',5)
    _tv_file(tmp_path,'BANKNIFTY',60)
    _tv_file(tmp_path,'SENSEX',15)
    (tmp_path/'EMPTY_SYMBOL').mkdir()
    inv=data_paths.symbols_with_data(str(tmp_path))
    assert {e['symbol'] for e in inv}=={'NIFTY','BANKNIFTY','SENSEX'}
    assert backtest.load_candles_df(str(tmp_path),'BANKNIFTY','1hour').height==2


def test_newer_export_wins_overlap_and_old_disjoint_bars_remain(tmp_path):
    first=_tv_file(tmp_path)
    os.utime(first,ns=(1_000_000_000,1_000_000_000))
    second=_tv_file(tmp_path,filename='NSE_DLY_NIFTY, 5 (1).csv',rows=[
        ('2026-11-27T09:20:00+05:30',102,106,100,105),('2026-11-27T09:25:00+05:30',105,107,103,106)])
    os.utime(second,ns=(2_000_000_000,2_000_000_000))
    df=backtest.load_candles_df(str(tmp_path),'NIFTY','5min')
    assert df.height==3 and df['close'].to_list()==[102.,105.,106.]


def test_tradingview_volume_is_used_and_optional_exports_can_be_combined(tmp_path):
    import numpy as np
    from indicators.vwap import compute_vwap
    _tv_file(tmp_path,volume=True,rows=[('2026-11-27T09:15:00+05:30',100,104,98,102,10),
                                       ('2026-11-27T09:20:00+05:30',102,106,100,104,30)])
    df=backtest.load_candles_df(str(tmp_path),'NIFTY','5min')
    assert df['volume'].to_list()==[10.,30.]
    vwap=compute_vwap(df['high'].to_numpy(),df['low'].to_numpy(),df['close'].to_numpy(),df['volume'].to_numpy(),df['datetime'].to_list())
    assert vwap[-1]==pytest.approx(((104+98+102)/3*10+(106+100+104)/3*30)/40)
    _tv_file(tmp_path,filename='NSE_DLY_NIFTY, 5 (2).csv',rows=[('2026-11-27T09:25:00+05:30',104,108,102,106)])
    df=backtest.load_candles_df(str(tmp_path),'NIFTY','5min')
    assert df['volume'].null_count()==0
    assert np.isfinite(compute_vwap(df['high'].to_numpy(),df['low'].to_numpy(),df['close'].to_numpy(),df['volume'].to_numpy(),df['datetime'].to_list())).all()


@pytest.mark.parametrize('timestamps',[
    ['2026-11-27T09:15:00+05:30','2026-11-27T09:20:00+00:00'],
    ['2026-11-27T09:15:00+05:30','2026-11-27T09:20:00'],
    ['2026-11-27T09:15:00','2026-11-27T09:20:00+05:30'],
    ['2026-11-27T09:15:00+05:30','invalid'],
])
def test_tradingview_bad_or_mixed_timestamps_fail_clearly(tmp_path,timestamps):
    _tv_file(tmp_path,rows=[(t,100,104,98,102) for t in timestamps])
    with pytest.raises(ValueError,match='local CSV'):
        backtest.load_candles_df(str(tmp_path),'NIFTY','5min')


def test_tradingview_clock_keeps_ist_filter_and_export_times_correct(tmp_path):
    _tv_file(tmp_path)
    cfg=backtest.BacktestConfig(data_root=str(tmp_path),symbol='NIFTY',timeframes_to_test=['5min'])
    backtest.apply_csv_source_clock(cfg)
    assert cfg.broker_utc_offset_hours==5.5
    df,idx=backtest.load_candles_with_warmup(cfg,'5min')
    stamp=df['datetime'][0]
    assert sessions.broker_to_ist(stamp,cfg.broker_utc_offset_hours)==stamp
    candle=logic.Candle(stamp,100,104,98,102)
    sig=logic.TradeSignal(logic.TradeDirection.BUY,candle,candle,102,98,4,2,110,'5m')
    assert sessions.apply_session_and_time_filters([sig],ist_time_filter_enabled=True,
        ist_time_start='09:15',ist_time_end='15:30',broker_utc_offset_hours=cfg.broker_utc_offset_hours)==(0,0)
    assert not sig.ignored


def test_tradingview_different_timeframe_offsets_rejected(tmp_path):
    _tv_file(tmp_path,'NIFTY',5)
    _tv_file(tmp_path,minutes=15,rows=[('2026-11-27T09:15:00+00:00',100,104,98,102)])
    cfg=backtest.BacktestConfig(data_root=str(tmp_path),symbol='NIFTY',timeframes_to_test=['5min','15min'])
    with pytest.raises(ValueError,match='timezones differ'):
        backtest.apply_csv_source_clock(cfg)


def test_tradingview_provenance_and_session_anchored_quality_grid(tmp_path):
    import run_manifest,data_quality
    rows=[(f"2026-11-{day:02d}T{hour:02d}:15:00+05:30",100,104,98,102)
          for day in range(23,27) for hour in (9,10,11)]
    p=_tv_file(tmp_path,minutes=60,rows=rows)
    quality=data_quality.verify_files([str(p)],'1hour')
    assert quality['candles']==12 and quality['off_grid']==0 and quality['ok']
    assert quality['gaps_daily_break']==3 and quality['gaps_unexpected']==0
    facts=run_manifest.file_facts(str(p))
    assert facts['rows']==12 and facts['first']=='2026-11-23 09:15'
    assert run_manifest.symbol_dir_of(str(p))==str(p.parent)
    cfg=backtest.BacktestConfig(data_root=str(tmp_path),symbol='NIFTY',timeframes_to_test=['1hour'])
    record=[];token=backtest._LOAD_LOG.set(record)
    try:df,_=backtest.load_candles_with_warmup(cfg,'1hour')
    finally:backtest._LOAD_LOG.reset(token)
    manifest=run_manifest.build(str(tmp_path/'output'),cfg,record)
    item=manifest['inputs'][0]
    assert item['symbol_dir']==str(p.parent) and item['files_used']==1
    assert item['source_utc_offset_hours']==5.5
    assert item['account']['source']=='TradingView CSV'
    assert 'TradingView CSV' in run_manifest.account_label(item['account'])
    assert item['check']['ok']
    # Session anchoring must still flag a genuinely off-grid bar.
    rows[1]=('2026-11-23T10:20:00+05:30',100,104,98,102)
    _tv_file(tmp_path,minutes=60,rows=rows)
    assert data_quality.verify_files([str(p)],'1hour')['off_grid']==1


@pytest.mark.parametrize('manual',[None,3.0])
def test_auto_csv_clock_does_not_leak_into_a_separate_broker_dataset(tmp_path,manual):
    import copy
    _tv_file(tmp_path)
    native=tmp_path/'XAUUSD'/'5min';native.mkdir(parents=True)
    (native/'bars.csv').write_text('datetime,open,high,low,close\n2026-11-27 09:15:00,100,104,98,102\n')
    cfg=backtest.BacktestConfig(data_root=str(tmp_path),symbol='NIFTY',timeframes_to_test=['5min'],broker_utc_offset_hours=manual)
    backtest.apply_csv_source_clock(cfg)
    assert cfg.broker_utc_offset_hours==5.5
    backtest.apply_csv_source_clock(cfg)
    assert cfg.broker_utc_offset_hours==5.5
    other=copy.deepcopy(cfg);other.symbol='XAUUSD'
    backtest.apply_csv_source_clock(other)
    assert other.broker_utc_offset_hours==manual
    assert cfg.broker_utc_offset_hours==5.5


@pytest.mark.parametrize('tradingview',[False, True])
def test_decimal_prices_and_volume_after_integer_prefix_are_not_rejected(tmp_path, tradingview):
    from datetime import timedelta
    start=datetime(2026,11,20,9,15)
    root=tmp_path/'NIFTY'
    if not tradingview:
        root=root/'5min'/'2026'
    root.mkdir(parents=True)
    path=root/('NSE_NIFTY, 5.csv' if tradingview else 'NIFTY_5min_2026-11.csv')
    def stamp(i):
        value=start+timedelta(minutes=5*i)
        return value.isoformat()+'+05:30' if tradingview else value.strftime('%Y-%m-%d %H:%M:%S')
    header='Time,Open,High,Low,Close,Volume' if tradingview else 'datetime,open,high,low,close,volume'
    rows=[f'{stamp(i)},10,12,9,11,1' for i in range(110)]
    rows.append(f'{stamp(110)},10.5,12.5,9.5,11.5,1.5')
    path.write_text(header+'\n'+'\n'.join(rows)+'\n')
    df=backtest.load_candles_df(str(tmp_path),'NIFTY','5min')
    assert df.height==111
    assert df['close'][-1]==11.5 and df['volume'][-1]==1.5


def test_tradingview_quality_reports_unreadable_file_without_crashing(tmp_path):
    import data_quality
    good=_tv_file(tmp_path)
    bad=good.parent/'NSE_NIFTY, 5 (3).csv'
    bad.write_bytes(b'\xff\xfe\x00invalid')
    report=data_quality.verify_files([str(good),str(bad)],'5min')
    assert not report['ok'] and report['unreadable_files']==1
    assert report['candles']==2
