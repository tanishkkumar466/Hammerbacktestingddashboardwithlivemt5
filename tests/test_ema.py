"""EMA formula, edge cases, all conditions, sources and backtest/live parity."""
from dataclasses import replace
from datetime import datetime, timedelta
import pickle
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

import logic
from indicators import EMA as e
from indicators.config import IndicatorStackConfig, IndicatorCombineMode, RSIConfig
from indicators.filter import apply_indicator_filters, verify_signal_passes_indicators_at_bar


@pytest.mark.parametrize("period", [1, 2, 3, 9, 20, 50])
def test_ema_matches_closed_form_weights_and_never_uses_future(period):
    x = 100 + np.random.default_rng(67).normal(size=140).cumsum()
    actual = e.compute_ema(x, period)
    expected = np.full(len(x), np.nan)
    alpha, beta = 2 / (period + 1), 1 - 2 / (period + 1)
    for t in range(period - 1, len(x)):
        # Closed-form weighted sum, independently of the implementation recurrence.
        expected[t] = beta**(t-period+1) * sum(x[:period])/period + sum(
            alpha * beta**(t-j) * x[j] for j in range(period, t+1))
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-10)
    np.testing.assert_array_equal(actual[:70], e.compute_ema(x[:70], period))
    changed = x.copy()
    changed[70:] += 10000
    np.testing.assert_array_equal(actual[:70], e.compute_ema(changed, period)[:70])


def test_known_numbers_flat_empty_short_and_missing_price_reseed():
    np.testing.assert_allclose(e.compute_ema([1,2,3,4,5], 3), [np.nan,np.nan,2,3,4])
    np.testing.assert_allclose(e.compute_ema([7]*6, 3), [np.nan,np.nan,7,7,7,7])
    assert len(e.compute_ema([])) == 0
    assert np.isnan(e.compute_ema([1,2], 3)).all()
    np.testing.assert_allclose(e.compute_ema([1,2,3,np.nan,4,5,6,7], 3),
                               [np.nan,np.nan,2,np.nan,np.nan,np.nan,5,6])
    np.testing.assert_allclose(e.compute_ema([1,np.inf,2,3], 2), [np.nan,np.nan,np.nan,2.5])
    with pytest.raises(ValueError):
        e.compute_ema([[1,2]])


@pytest.mark.parametrize("source", e.SOURCE_CHOICES)
def test_price_sources_and_single_double_arrays(source):
    df = pl.DataFrame(dict(open=[1.,3.,5.],high=[6.,8.,10.],low=[0.,2.,4.],close=[4.,6.,8.]))
    expected = {"Open": [1,3,5], "Close": [4,6,8], "HL2": [3,5,7],
                "HLC3": [10/3,16/3,22/3], "OHLC4": [11/4,19/4,27/4]}[source]
    cfg = e.EMAConfig(fast_period=1, slow_period=2, source=source)
    fast, slow = e.compute_ema_arrays(df, cfg)
    np.testing.assert_allclose(fast, expected)
    assert slow is None
    fast, slow = e.compute_ema_arrays(df, replace(cfg, mode=e.MODE_DOUBLE, rule=e.RULE_PAIR))
    np.testing.assert_allclose(fast, expected)
    np.testing.assert_allclose(slow, e.compute_ema(expected, 2))


CASES = [
    (e.RULE_PRICE, [8,11], [9,10], None),
    (e.RULE_PRICE_CROSS, [8,11], [9,10], None),
    (e.RULE_SLOPE, [8,11], [9,10], None),
    (e.RULE_PRICE_SLOPE, [8,11], [9,10], None),
    (e.RULE_PAIR, [8,12], [9,11], [10,10]),
    (e.RULE_PAIR_CROSS, [8,12], [9,11], [10,10]),
    (e.RULE_BOTH_PRICE, [8,12], [9,11], [10,10]),
    (e.RULE_ALIGNED, [8,12], [9,11], [10,10]),
    (e.RULE_BOTH_SLOPE, [8,12], [9,11], [8,10]),
]


@pytest.mark.parametrize("side", [logic.TradeDirection.BUY, logic.TradeDirection.SELL])
@pytest.mark.parametrize("rule,close,fast,slow", CASES)
def test_all_conditions_mirrored_and_equalities_fail(side, rule, close, fast, slow):
    cfg = e.EMAConfig(mode=e.MODE_SINGLE if slow is None else e.MODE_DOUBLE, rule=rule,
                      fast_period=3, slow_period=8)
    arrays = [np.array(a, dtype=float) if a is not None else None for a in (close,fast,slow)]
    if side == logic.TradeDirection.SELL:
        arrays = [200-a if a is not None else None for a in arrays]
    assert e.ema_passes(side, 1, *arrays, cfg) == (True, "")
    assert not e.ema_passes(side, 1, np.array([10.,10.]), np.array([10.,10.]),
                           np.array([10.,10.]) if slow is not None else None, cfg)[0]
    arrays[1][1] = np.nan
    ok, reason = e.ema_passes(side, 1, *arrays, cfg)
    assert not ok and "unavailable" in reason


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("mode", e.MODE_CHOICES)
def test_crossover_window_boundary_requires_correct_current_side(side, mode):
    cfg = e.EMAConfig(mode=mode, rule=e.RULE_PRICE_CROSS if mode == e.MODE_SINGLE else e.RULE_PAIR_CROSS,
                      fast_period=2,slow_period=5,cross_within_bars=2)
    a, b = np.array([9.,11.,12.,13.]), np.array([10.,10.,10.,10.])
    if side == "SELL":a,b=200-a,200-b
    def check(idx, source=a):
        return e.ema_passes(side,idx,source if mode==e.MODE_SINGLE else b,
                            b if mode==e.MODE_SINGLE else source, None if mode==e.MODE_SINGLE else b,cfg)[0]
    assert check(1) and check(2) and not check(3)
    # A cross two bars ago does not qualify after price / fast EMA returns to the wrong side.
    turned = a.copy();turned[2] = 9 if side=="BUY" else 191
    assert not check(2,turned)
    gap = a.copy();gap[1] = np.nan
    assert not check(2,gap)


def test_slope_uses_configured_endpoint_and_needs_contiguous_available_values():
    cfg = e.EMAConfig(rule=e.RULE_SLOPE,slope_bars=2)
    close=np.array([10.,10.,10.])
    assert e.ema_passes("BUY",2,close,np.array([8.,11.,9.]),None,cfg)[0]
    assert not e.ema_passes("BUY",1,close,np.array([8.,11.,9.]),None,cfg)[0]
    assert not e.ema_passes("BUY",2,close,np.array([8.,np.nan,9.]),None,cfg)[0]


def _market():
    n=160
    close=100+np.sin(np.arange(n)/5)*8+np.arange(n)*.03
    times=[datetime(2026,1,2)+timedelta(minutes=3*i) for i in range(n)]
    return pl.DataFrame(dict(datetime=times,open=close-.2,high=close+1,low=close-1,close=close))


@pytest.mark.parametrize("source",e.SOURCE_CHOICES)
@pytest.mark.parametrize("rule",e.RULE_CHOICES)
def test_backtest_and_live_agree_for_every_rule_source_and_direction(source,rule):
    df=_market()
    cfg=e.EMAConfig(enabled=True,mode=e.MODE_SINGLE if rule in e.SINGLE_RULES else e.MODE_DOUBLE,
                    rule=rule,source=source,fast_period=3,slow_period=8,cross_within_bars=3,
                    slope_bars=2,apply_trade_filter=True)
    stack=IndicatorStackConfig(ema=cfg)
    fast,slow=e.compute_ema_arrays(df,cfg)
    close=df['close'].to_numpy()
    for idx in (0,2,7,23,44,87,159):
        for side in logic.TradeDirection:
            candle=logic.Candle(df['datetime'][idx],close[idx],close[idx]+1,close[idx]-1,close[idx])
            sig=logic.TradeSignal(side,candle,candle,close[idx],close[idx]-1,1,2,close[idx]+2,'3min')
            expected=e.ema_passes(side,idx,close,fast,slow,cfg)[0]
            assert apply_indicator_filters([sig],df,stack)[0].ignored == (not expected)
            assert verify_signal_passes_indicators_at_bar(df,idx,side,stack)[0] == expected
            display=replace(stack,ema=replace(cfg,apply_trade_filter=False))
            assert apply_indicator_filters([sig],df,display)[0] is sig


def test_invalid_config_warmup_and_combination():
    from indicators.filter import _indicator_checks_at_index, _combine_checks
    arr=np.array([100.,101.])
    for cfg in (e.EMAConfig(mode=e.MODE_DOUBLE,rule=e.RULE_PAIR,fast_period=50,slow_period=20),
                e.EMAConfig(mode=e.MODE_DOUBLE,rule=e.RULE_PAIR,fast_period=20,slow_period=20),
                e.EMAConfig(rule=e.RULE_PAIR),e.EMAConfig(mode="wrong")):
        ok,reason=e.ema_passes('BUY',1,arr,arr,arr,cfg)
        assert not ok and 'EMA filter' in reason
    cfg=IndicatorStackConfig(ema=e.EMAConfig(enabled=True,apply_trade_filter=True))
    checks=_indicator_checks_at_index(logic.TradeDirection.BUY,1,arr,arr,arr,arr,arr,arr,cfg)
    assert checks==[(False,'EMA filter: values were not computed.')]
    assert not _combine_checks(cfg,checks+[(True,'')])[0]
    cfg.combine_mode=IndicatorCombineMode.ANY
    assert _combine_checks(cfg,checks+[(True,'')])[0]
    assert not e.ema_passes('BUY',-1,arr,arr,None,e.EMAConfig())[0]
    assert not e.ema_passes('BUY',2,arr,arr,None,e.EMAConfig())[0]
    assert not e.ema_passes('unknown',1,arr,arr,None,e.EMAConfig())[0]


@pytest.mark.parametrize('mode',e.MODE_CHOICES)
def test_preset_flat_nested_and_legacy_session(mode):
    from API.runtime import build_indicator_stack
    rule=e.RULE_PRICE_CROSS if mode==e.MODE_SINGLE else e.RULE_PAIR_CROSS
    values=dict(mode=mode,fast_period=9,slow_period=21,source='HLC3',rule=rule,
                cross_within_bars=3,slope_bars=4,apply_filter=True)
    expected=e.config_from_values(values,enabled=True)
    nested={('apply_trade_filter' if k=='apply_filter' else k):v for k,v in values.items()}
    assert build_indicator_stack({'indicators':{'ema':dict(nested,enabled=True)}}).ema==expected
    fields={'indicators_ema_'+k:str(v) for k,v in values.items()}
    assert build_indicator_stack({'indicators_added':['ema'],'fields':fields}).ema==expected
    assert build_indicator_stack({}).ema==e.EMAConfig()
    old=IndicatorStackConfig();del old.ema
    restored=pickle.loads(pickle.dumps(old))
    assert restored.ema==e.EMAConfig()


def test_warmup_is_sufficient_and_single_mode_ignores_unused_slow_period():
    import backtest
    cfg=e.EMAConfig(enabled=True,fast_period=50,slow_period=500)
    assert e.warmup_bars(cfg)==2001
    assert backtest.warmup_bars_for(SimpleNamespace(indicator_stack=IndicatorStackConfig(ema=cfg)))==2001
    x=np.random.default_rng(31).normal(size=4000).cumsum()
    full=e.compute_ema(x,50);cut=e.compute_ema(x[500:],50)
    np.testing.assert_allclose(full[500+2001:],cut[2001:],rtol=0,atol=1e-12)
    assert e.coerce_period(float('inf'))==20
    assert e.coerce_period(0)==1 and e.coerce_period(501)==500
    assert e.config_from_values({'mode':e.MODE_DOUBLE}).rule==e.RULE_PAIR
    assert not e.config_from_values({'apply_filter':'false'}).apply_trade_filter


@pytest.mark.parametrize("price",[0.1,100.1,4379.14])
@pytest.mark.parametrize("period",[1,3,20,50])
def test_flat_decimal_prices_never_create_false_direction(price,period):
    values=np.full(120,price)
    first=e.compute_ema(values,period)
    np.testing.assert_array_equal(first[period-1:],values[period-1:])
    for rule in e.SINGLE_RULES:
        cfg=e.EMAConfig(fast_period=period,rule=rule)
        for side in ('BUY','SELL'):
            assert not e.ema_passes(side,119,values,first,None,cfg)[0]


def test_live_poll_requests_ema_warmup_and_refuses_incomplete_history():
    from live import engine as live
    engine=live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    engine.live_config=SimpleNamespace(symbol='X',timeframe_label='3m',history_bars=400)
    engine.broker=SimpleNamespace(is_connected=True)
    engine._active_symbol='X'
    engine._check_position_exits=lambda:None
    engine.indicator_stack=IndicatorStackConfig()
    calls=[]
    engine._fetch_rates_for_live=lambda sym,tf,count:(calls.append(count) or [],None,None,{})
    engine._poll_once('3m')
    assert calls[-1]==live.history_fetch_count(400,'3m')
    engine.indicator_stack.ema=e.EMAConfig(enabled=True,fast_period=50,apply_trade_filter=True)
    engine._poll_once('3m')
    assert calls[-1]==live.history_fetch_count(2002,'3m')
    candle=logic.Candle(datetime(2026,1,2,10),100,101,99,100)
    engine._fetch_rates_for_live=lambda *args:([candle],None,None,{})
    logs=[];engine.log=logs.append
    pending=[];engine._manage_pending_orders=lambda *args:pending.append(True)
    engine._poll_once('3m')
    assert logs and 'EMA needs at least 2002' in logs[-1] and 'new entries are skipped' in logs[-1]
    assert pending==[True]  # Existing pending orders are still managed while new entries wait.


def test_live_diagnostic_uses_last_closed_candle_not_forming_price():
    from live import engine as live
    df=_market()
    candles=[logic.Candle(row['datetime'],row['open'],row['high'],row['low'],row['close']) for row in df.iter_rows(named=True)]
    cfg=e.EMAConfig(enabled=True,mode=e.MODE_DOUBLE,rule=e.RULE_PAIR,fast_period=9,slow_period=21)
    stack=IndicatorStackConfig(ema=cfg)
    first,second=e.compute_ema_arrays(df,cfg)
    text=live.indicator_snapshot_text(candles[:-1],candles[-1],stack)
    assert f'first={first[-2]:.5f}' in text and f'slow={second[-2]:.5f}' in text
    candles[-1].close=999999
    assert live.indicator_snapshot_text(candles[:-1],candles[-1],stack)==text
