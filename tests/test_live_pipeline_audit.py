"""Live worker lifecycle and execution guards; no real MT5 orders are sent."""
import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from live import engine as live
import logic
from auth import access


def _worker(monkeypatch,engine_class,*,delayed_start=False):
    import broker
    from live import account_worker as worker_module
    class Broker:
        is_connected=True
        def account_info_dict(self):return {}
        def disconnect(self):self.is_connected=False
    monkeypatch.setattr(broker,'MT5Broker',Broker)
    monkeypatch.setattr(live,'LiveTradingEngine',engine_class)
    monkeypatch.setattr(access,'_session_token',None)
    if delayed_start:
        class SlowThread(threading.Thread):
            def start(self):super().start();time.sleep(.03)
        monkeypatch.setattr(worker_module,'threading',SimpleNamespace(Thread=SlowThread,Event=threading.Event))
    commands,events=queue.Queue(),queue.Queue()
    process=threading.Thread(target=worker_module.account_worker_main,args=('a','Demo',commands,events))
    process.start()
    return commands,events,process


def _start(commands,slot):
    commands.put(dict(cmd='start_slot',slot_id=slot,live_config=SimpleNamespace(slot=slot),
                      pattern_type='hammer',strategy_config=object(),indicator_stack=object()))


def _until(events,predicate,timeout=3):
    found=[];deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        event=events.get(timeout=max(.01,deadline-time.monotonic()));found.append(event)
        if predicate(found):return found
    raise AssertionError('Expected worker events not received')


def test_immediate_slot_exit_cannot_leave_stale_started_state(monkeypatch):
    class Engine:
        def __init__(self,**kwargs):pass
        def run(self):return
        def request_stop(self):pass
    commands,events,worker=_worker(monkeypatch,Engine,delayed_start=True)
    try:
        _start(commands,'one')
        found=_until(events,lambda rows:any(e['kind']=='slot_stopped' for e in rows))
        kinds=[e['kind'] for e in found if e.get('slot_id')=='one']
        assert kinds.index('slot_started')<kinds.index('slot_stopped')
    finally:
        commands.put({'cmd':'shutdown'});worker.join(3)
        assert not worker.is_alive()


def test_stop_all_notifies_other_engines_before_waiting(monkeypatch):
    instances={}
    class Engine:
        def __init__(self,live_config,**kwargs):
            self.name=live_config.slot;self.stop=threading.Event();self.all_stopped=False;instances[self.name]=self
        def run(self):
            self.stop.wait(3)
            if self.name=='one':self.all_stopped=instances['two'].stop.wait(1)
        def request_stop(self):self.stop.set()
    commands,events,worker=_worker(monkeypatch,Engine)
    try:
        _start(commands,'one');_start(commands,'two')
        _until(events,lambda rows:sum(e['kind']=='slot_started' for e in rows)==2)
        commands.put({'cmd':'stop_all_slots'})
        _until(events,lambda rows:sum(e['kind']=='slot_stopped' for e in rows)==2)
        assert instances['one'].all_stopped
    finally:
        commands.put({'cmd':'shutdown'});worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize('direction,fill,stop,quote,trigger',[
    (logic.TradeDirection.BUY,102.,90.,112.,114.),
    (logic.TradeDirection.SELL,98.,110.,88.,86.),
])
def test_trailing_tracks_actual_fill_risk_not_reference_price(direction,fill,stop,quote,trigger):
    candle=logic.Candle('signal',100,110,90,101)
    sig=logic.TradeSignal(direction=direction,hammer_candle=candle,entry_candle=candle,
        entry_price=100.,stop_loss=stop,risk=10.,rr_multiple=3.,target=130. if direction==logic.TradeDirection.BUY else 70.,timeframe='3m')
    row=dict(ticket=1,symbol='XAUUSD',direction=direction.value,volume=.1,price_open=fill,sl=stop,tp=sig.target,price_current=quote)
    engine=live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    engine.live_config=live.LiveRunConfig('XAUUSD','3m',.1,1100,1,2,dry_run=False,trailing_stop_enabled=True,
                                        trailing_break_even_rr=1.,trailing_lock_rr=0.,trailing_distance_rr=1.)
    engine._active_symbol='XAUUSD';engine.pattern_label='Engulfing';engine._tracked_positions={};engine._broker_lock=threading.RLock()
    engine._signal_breakdown=lambda sig:{};engine._params_summary=lambda:'';engine.log=lambda message:None
    engine.broker=SimpleNamespace(list_open_positions_for_magic=lambda *a:[dict(row)],modify_position_stops=Mock(return_value=(True,'OK')))
    engine._track_open_position(sig,volume=.1,ticket=1,position=row)
    assert engine._tracked_positions[1]['entry_price']==fill
    assert engine._tracked_positions[1]['risk']==12.
    engine._check_position_exits();engine.broker.modify_position_stops.assert_not_called()
    row['price_current']=trigger
    engine._check_position_exits()
    engine.broker.modify_position_stops.assert_called_once_with(1,'XAUUSD',fill,row['tp'])


def test_restart_without_initial_risk_keeps_broker_protection_and_warns():
    engine=live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    engine.live_config=live.LiveRunConfig('XAUUSD','3m',.1,1100,1,2,dry_run=False,break_even_stop_enabled=True,trailing_stop_enabled=True)
    engine._active_symbol='XAUUSD';engine.pattern_label='Hammer';engine._tracked_positions={};engine._broker_lock=threading.RLock()
    logs=[];engine.log=logs.append
    row=dict(ticket=1,symbol='XAUUSD',direction='BUY',volume=.1,price_open=100.,sl=95.,tp=130.,price_current=120.)
    engine.broker=SimpleNamespace(list_open_positions_for_magic=lambda *a:[dict(row)],modify_position_stops=Mock())
    engine._check_position_exits()
    assert engine._tracked_positions[1]['initial_risk_unknown']
    engine.broker.modify_position_stops.assert_not_called()
    assert any('original entry risk is unavailable' in line for line in logs)


def test_final_send_gate_blocks_stop_and_revoked_authorization(monkeypatch):
    engine=live.LiveTradingEngine.__new__(live.LiveTradingEngine);engine.broker=SimpleNamespace(send_trade_order=Mock())
    engine._stop=True
    assert engine._send_authorized_order('XAUUSD')[0] is False
    engine._stop=False;monkeypatch.setattr(access,'_session_token','')
    assert engine._send_authorized_order('XAUUSD')[0] is False
    engine.broker.send_trade_order.assert_not_called()


@pytest.mark.parametrize('direction,quote,allowed',[
    (logic.TradeDirection.BUY,120.,False),(logic.TradeDirection.BUY,85.,False),(logic.TradeDirection.BUY,97.,True),
    (logic.TradeDirection.SELL,80.,False),(logic.TradeDirection.SELL,115.,False),(logic.TradeDirection.SELL,103.,True),
])
def test_market_fallback_rechecks_fill_risk_in_actual_poll(monkeypatch,direction,quote,allowed):
    from datetime import datetime,timedelta
    from indicators.config import IndicatorStackConfig
    from strategy.engulfing import EngulfingConfig
    monkeypatch.setattr(access,'_session_token',None)
    monkeypatch.setattr(live,'drop_partial_first_day',lambda rows:rows)
    start=datetime(2026,12,4,10)
    candle=logic.Candle(start,100.,105.,95.,101.)
    forming=logic.Candle(start+timedelta(minutes=3),101.,104.,98.,102.)
    stop=90. if direction==logic.TradeDirection.BUY else 110.
    target=130. if direction==logic.TradeDirection.BUY else 70.
    sig=logic.TradeSignal(direction=direction,hammer_candle=candle,entry_candle=forming,
                         entry_price=100.,stop_loss=stop,risk=10.,rr_multiple=3.,target=target,timeframe='3m')
    engine=live.LiveTradingEngine.__new__(live.LiveTradingEngine)
    engine.live_config=live.LiveRunConfig('XAUUSD','3m',.1,1100,1,2,dry_run=False,order_mode='limit_entry',fallback_to_market_on_limit_fail=True)
    engine.pattern_type='engulfing';engine.pattern_label='Engulfing';engine.indicator_stack=IndicatorStackConfig()
    engine.strategy_config=EngulfingConfig(timeframe_settings={'3m':logic.TimeframeSetting(3.,15.)})
    engine._broker_lock=threading.RLock();engine._strategy_lock=threading.RLock()
    engine._active_symbol='XAUUSD';engine._stop=False;engine._poll_ticks=0
    engine._last_watch_log_mono=time.monotonic();engine._last_closed_bar_ts=start-timedelta(minutes=3)
    engine._traded_keys=set();engine._trades_today=0;engine._last_order_time=0.
    engine._check_position_exits=Mock();engine._manage_pending_orders=Mock();engine.log=lambda message:None
    engine._fetch_rates_for_live=lambda *args:([candle],forming,None,{})
    engine._compute_signal_outcome=lambda *args:(sig,None)
    engine._configured_entry_offset_abs=lambda sig:0.;engine._configured_sl_buffer_note=lambda sig:''
    engine._record_trade_event=Mock();engine._record_skip=Mock();engine._safety_blocks_order=lambda sig:None
    engine._resolve_live_order=lambda *args:('limit_entry',100.,stop,target,100.)
    engine.broker=SimpleNamespace(is_connected=True,count_open_positions=lambda *args:0,
        get_tick_prices=lambda symbol:(quote,quote),send_trade_order=Mock(side_effect=[(False,'pending rejected',None),(True,'accepted',7)]))
    engine._poll_once('3m')
    assert engine.broker.send_trade_order.call_count==(2 if allowed else 1)
    if not allowed:
        assert 'Market fallback blocked' in engine._record_skip.call_args.args[1]


def test_disconnect_waits_for_inflight_fetch_cancellation(monkeypatch,tmp_path):
    import fetch
    active=threading.Event();cancelled=threading.Event()
    def download(**kwargs):
        active.set()
        deadline=time.monotonic()+3
        while not kwargs['should_stop']() and time.monotonic()<deadline:time.sleep(.005)
        assert kwargs['should_stop']();cancelled.set();return {}
    monkeypatch.setattr(fetch,'run_fetch_job',download)
    import broker
    from live import account_worker as worker_module
    disconnected=[]
    class Broker:
        is_connected=True;raw_mt5=object();api_lock=threading.RLock()
        def account_info_dict(self):return {}
        def disconnect(self):disconnected.append(cancelled.is_set());self.is_connected=False
    monkeypatch.setattr(broker,'MT5Broker',Broker)
    commands,events=queue.Queue(),queue.Queue()
    worker=threading.Thread(target=worker_module.account_worker_main,args=('a','Demo',commands,events));worker.start()
    try:
        commands.put(dict(cmd='fetch_job',output_root=str(tmp_path)))
        assert active.wait(2)
        commands.put(dict(cmd='disconnect'))
        _until(events,lambda rows:any(e['kind']=='disconnected' for e in rows))
        assert disconnected and disconnected[0] is True
    finally:
        commands.put(dict(cmd='shutdown'));worker.join(3)
        assert not worker.is_alive()


def test_reconnect_is_refused_while_strategy_is_running(monkeypatch):
    class Engine:
        def __init__(self,**kwargs):self.stop=threading.Event()
        def run(self):self.stop.wait(3)
        def request_stop(self):self.stop.set()
    commands,events,worker=_worker(monkeypatch,Engine)
    try:
        _start(commands,'one');_until(events,lambda rows:any(e['kind']=='slot_started' for e in rows))
        commands.put(dict(cmd='connect',login='123',server='Other'))
        found=_until(events,lambda rows:any(e['kind']=='error' for e in rows))
        assert 'before reconnecting' in found[-1]['message']
    finally:
        commands.put(dict(cmd='shutdown'));worker.join(3)
        assert not worker.is_alive()
