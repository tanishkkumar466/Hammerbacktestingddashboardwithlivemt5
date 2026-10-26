from datetime import datetime, timedelta

import polars as pl

import trade_explain

T0 = datetime(2026, 1, 5, 8, 45)


def _candles(bars):
    return pl.DataFrame({
        "datetime": [T0 + timedelta(minutes=15 * i) for i in range(len(bars))],
        "open": [b[0] for b in bars], "high": [b[1] for b in bars],
        "low": [b[2] for b in bars], "close": [b[3] for b in bars],
    })


def _trade(**kw):
    t = {
        "timeframe": "15min", "direction": "BUY", "exit_model": "worst_case",
        "entry_time": T0 + timedelta(minutes=15), "signal_time": T0,
        "entry_price": 100.0, "stop_loss": 98.0, "target": 105.4, "rr_multiple_target": 2.7,
        "risk_price_distance": 2.0, "position_size": 100.0, "risk_usd": 200.0,
        "entry_rule": "NEXT_CANDLE_OPEN", "entry_order_type": "MARKET", "filled_mid_bar": False,
    }
    t.update(kw)
    return t


BARS = [
    (99.0, 100.5, 98.0, 100.0),   # signal
    (100.0, 101.0, 97.5, 99.0),   # entry candle trades through SL
    (99.0, 106.0, 98.5, 105.0),
]


def test_loss_on_entry_candle_is_explained_and_math_checks_pass():
    trade = _trade(outcome="LOSS", exit_reason="SL", exit_price=98.0,
                   exit_time=T0 + timedelta(minutes=15), bars_held=1, pnl_usd=-200.0)
    ex = trade_explain.explain_trade(trade, _candles(BARS), max_sl=12.0)
    assert "entry candle itself" in ex.verdict
    assert all(ok for ok, _ in ex.checks), ex.checks
    notes = [r["note"] for r in ex.path]
    assert notes[0].startswith("signal candle") and "EXIT" in notes[1]
    assert not ex.path[0]["sl"] and ex.path[1]["sl"]
    assert "WHY THIS RESULT" in ex.to_text() and "<table>" in ex.to_html()


def test_same_candle_stop_and_target_names_the_exit_model_rule():
    bars = [BARS[0], (100.0, 106.0, 97.0, 104.0)]
    trade = _trade(outcome="WIN", exit_reason="TP", exit_price=105.4, exit_model="best_case",
                   exit_time=T0 + timedelta(minutes=15), bars_held=1, pnl_usd=540.0)
    ex = trade_explain.explain_trade(trade, _candles(bars))
    assert "BOTH the stop" in ex.verdict and "candle bias → candle is green → target" in ex.verdict
    assert all(ok for ok, _ in ex.checks), ex.checks


def test_wrong_ledger_numbers_are_flagged():
    trade = _trade(outcome="WIN", exit_reason="TP", exit_price=105.4,
                   exit_time=T0 + timedelta(minutes=30), bars_held=2, pnl_usd=999.0)
    ex = trade_explain.explain_trade(trade, _candles(BARS))
    failed = [msg for ok, msg in ex.checks if not ok]
    assert any(m.startswith("P&L") for m in failed)
    assert any("earlier live candle" in m for m in failed)


def test_skipped_trade_names_the_blocking_trade_and_all_models():
    blocker = _trade(entry_time=T0, outcome="LOSS", exit_time=T0 + timedelta(minutes=30))
    skipped = _trade(outcome="SKIPPED_OVERLAP")
    others = [dict(skipped, exit_model=m) for m in ("candle_bias", "best_case")]
    ex = trade_explain.explain_trade(skipped, _candles(BARS), ledger_rows=[blocker, skipped, *others])
    assert "2026-01-05 08:45" in ex.verdict and "still open until 2026-01-05 09:15" in ex.verdict
    assert [m["label"] for m in ex.models] == ["Worst case", "Candle bias", "Best case"]
    assert not any(r["sl"] or r["tp"] for r in ex.path)


CTX_BARS = [
    (101.0, 102.0, 100.0, 101.5),  # -3 close 101.5 ≥ low 99.0
    (101.5, 101.8, 98.0, 98.5),    # -2 close 98.5 < low 99.0 → fails BUY
    (98.5, 100.2, 98.4, 100.0),    # -1
    (100.0, 100.5, 99.0, 100.2),   # signal: low 99.0 / high 100.5
    (100.2, 106.0, 100.0, 105.0),  # entry candle hits target
]


def test_context_candles_list_ohlc_and_rule_for_buy_and_sell():
    rows = _candles(CTX_BARS).to_dicts()
    rule, ctx = trade_explain.context_candles(rows, 3, 3, is_buy=True)
    assert rule == f"BUY: every close ≥ signal low {trade_explain._px(99.0)}"
    assert [c["offset"] for c in ctx] == [-3, -2, -1]
    assert [(c["open"], c["high"], c["low"], c["close"]) for c in ctx] == [b for b in CTX_BARS[:3]]
    assert [c["ok"] for c in ctx] == [True, False, True]
    assert [c["colour"] for c in ctx] == ["green", "red", "green"]

    rule, ctx = trade_explain.context_candles(rows, 3, 2, is_buy=False)
    assert rule == f"SELL: every close ≤ signal high {trade_explain._px(100.5)}"
    assert [c["index"] for c in ctx] == [1, 2]
    assert [c["ok"] for c in ctx] == [True, True]

    assert trade_explain.context_candles(rows, 1, 5, is_buy=True)[1][0]["index"] == 0
    assert trade_explain.context_candles(rows, 3, 0, is_buy=True) == ("", [])


def test_trade_details_show_context_candles_only_when_lookback_is_set():
    sig = T0 + timedelta(minutes=45)
    trade = _trade(signal_time=sig, entry_time=sig + timedelta(minutes=15), exit_time=sig + timedelta(minutes=15),
                   outcome="WIN", exit_reason="TP", exit_price=105.4, bars_held=1, pnl_usd=540.0)
    ex = trade_explain.explain_trade(trade, _candles(CTX_BARS), context_lookback=3)
    assert [c["close"] for c in ex.context] == [101.5, 98.5, 100.0]
    text, html = ex.to_text(), ex.to_html()
    assert "CONTEXT CANDLES (3 before the signal)" in text and "FAIL" in text
    assert "Context candles" in html and trade_explain.CONTEXT_BG in html
    for v in ("101.00", "101.80", "98.00", "98.50"):
        assert v in html

    plain = trade_explain.explain_trade(trade, _candles(CTX_BARS))
    assert plain.context == [] and "CONTEXT CANDLES" not in plain.to_text()
    assert "Context candles" not in plain.to_html()


def test_engulfing_inspection_context_starts_before_c1_not_c2():
    from strategy.engulfing import EngulfingConfig
    rows = _candles([(120,121,118,119),(115,116,112,113),(110,111,99,100),
                     (99,115,98,114),(114,116,113,115)]).to_dicts()
    cfg = EngulfingConfig(buy_lookback_candles=2)
    rule, ctx = trade_explain.context_candles(rows,3,2,True,cfg,"engulfing")
    assert [r["index"] for r in ctx] == [0,1]
    assert all(r["ok"] for r in ctx)
    assert "before C1" in rule
    assert trade_explain.context_check(rows,3,2,True,cfg,"engulfing")[0]
    assert not trade_explain.context_check(rows,3,3,True,cfg,"engulfing")[0]


def test_marubozu_inspection_shows_the_selected_midpoint_boundary():
    from strategy.marubozu_candle import MarubozuConfig
    rows = _candles([(110,112,108,111),(109,111,107,110),
                     (100,112,99,110),(110,114,109,113)]).to_dicts()
    cfg = MarubozuConfig(buy_context_reference="C1 body midpoint", buy_context_comparison="At or above")
    rule, ctx=trade_explain.context_candles(rows,2,2,True,cfg,"marubozu")
    assert "midpoint" in rule and all(r["level"] == 105 for r in ctx)
    assert trade_explain.context_check(rows,2,2,True,cfg,"marubozu")[0]
    cfg.buy_context_comparison="At or below"
    assert not trade_explain.context_check(rows,2,2,True,cfg,"marubozu")[0]


def test_trailing_inspection_uses_next_bar_stop_and_explains_profitable_stop():
    import backtest
    bars=[(99,101,98,100),(100,103,99,102),(102,104,101,103)]
    trade=_trade(stop_loss=98, target=110, rr_multiple_target=5,
                 outcome="WIN",exit_price=101, exit_time=T0+timedelta(minutes=30),
                 bars_held=2,pnl_usd=100)
    cfg=backtest.BacktestConfig(trailing_stop_enabled=True, trailing_break_even_rr=1,
                                 trailing_lock_rr=0,trailing_distance_rr=1)
    replay=trade_explain.trailing_inspection(trade,_candles(bars).to_dicts(),cfg)
    assert [r["stop"] for r in replay["trace"]] == [98,101]
    ex=trade_explain.explain_trade(trade,_candles(bars),backtest_config=cfg)
    assert "RR trailing stop" in ex.verdict
    assert all(ok for ok,_ in ex.checks),ex.checks
    assert "active SL" in ex.path[1]["note"]


def test_inspection_pnl_uses_contract_multiplier_and_costs():
    # This is the same cost and contract multiplier arithmetic used by the engine.
    trade=_trade(outcome="LOSS",exit_price=98,exit_time=T0+timedelta(minutes=15),
                 bars_held=1,pnl_usd=-463,position_size=2)
    ex=trade_explain.explain_trade(trade,_candles(BARS),commission_per_trade=3,
                                  slippage_usd=.15,usd_per_price_unit=100)
    pnl_check=[(ok,msg) for ok,msg in ex.checks if msg.startswith("P&L")]
    assert pnl_check and pnl_check[0][0],pnl_check


def test_independent_break_even_moves_once_without_trailing():
    import backtest
    from strategy import logic
    cfg=backtest.BacktestConfig(break_even_stop_enabled=True,break_even_trigger_rr=1)
    for direction,stop,target,high,low,opened,expected in (
        (logic.TradeDirection.BUY,90,140,[111,115,105],[99,101,99],[100,111,104],100),
        (logic.TradeDirection.SELL,110,60,[101,99,101],[89,85,95],[100,89,96],100),
    ):
        trace=[]
        result=next(iter(backtest.resolve_rr_trailing_exit(direction,stop,target,100,10,high,low,[0,1,2],cfg,
                         open_prices=opened,trace=trace).values()))
        assert [r['stop'] for r in trace]==[stop,100,100]
        assert result[0]==backtest.TradeOutcome.WIN and result[1]==expected and result[2]==2


def test_trailing_gap_exit_is_first_available_open_for_buy_and_sell():
    import backtest
    from strategy import logic
    cfg=backtest.BacktestConfig(trailing_stop_enabled=True,trailing_break_even_rr=1,trailing_lock_rr=0,trailing_distance_rr=.5)
    for direction,stop,target,high,low,opened,expected in (
        (logic.TradeDirection.BUY,90,140,[120,110],[101,104],[102,105],105),
        (logic.TradeDirection.SELL,110,60,[99,96],[80,90],[98,95],95),
    ):
        result=next(iter(backtest.resolve_rr_trailing_exit(direction,stop,target,100,10,high,low,[0,1],cfg,open_prices=opened).values()))
        assert result[1]==expected
        assert low[1] <= result[1] <= high[1]


def test_break_even_is_next_bar_only_and_never_loosens_trailing():
    import backtest
    from strategy import logic
    cfg=backtest.BacktestConfig(break_even_stop_enabled=True,break_even_trigger_rr=1)
    one=next(iter(backtest.resolve_rr_trailing_exit(logic.TradeDirection.BUY,90,140,100,10,[110],[95],[0],cfg,open_prices=[100]).values()))
    assert one[0]==backtest.TradeOutcome.STILL_OPEN
    cfg.trailing_stop_enabled=True;cfg.trailing_distance_rr=.5
    trace=[]
    result=next(iter(backtest.resolve_rr_trailing_exit(logic.TradeDirection.BUY,90,140,100,10,[120,118],[99,114],[0,1],cfg,open_prices=[100,116],trace=trace).values()))
    assert trace[1]['stop']==115 and result[1]==115
    cfg.break_even_stop_enabled=False;cfg.trailing_stop_enabled=False
    assert backtest.resolve_rr_trailing_exit(logic.TradeDirection.BUY,90,140,100,10,[110],[95],[0],cfg) is None


def test_stop_management_preset_preserves_both_options_and_old_defaults():
    from API.runtime import stop_settings_from_preset
    got=stop_settings_from_preset({'fields': {'break_even_stop_enabled':True,'break_even_trigger_rr':'1.5',
         'trailing_stop_enabled':True,'trailing_break_even_rr':'2','trailing_lock_rr':'.25','trailing_distance_rr':'.5'}})
    assert got==dict(break_even_stop_enabled=True,break_even_trigger_rr=1.5,trailing_stop_enabled=True,
                    trailing_break_even_rr=2,trailing_lock_rr=.25,trailing_distance_rr=.5)
    old=stop_settings_from_preset({'fields':{}})
    assert not old['break_even_stop_enabled'] and not old['trailing_stop_enabled']


def test_managed_stop_exit_is_not_mislabeled_as_take_profit():
    import backtest
    from strategy import logic
    assert backtest.exit_reason_for(logic.TradeDirection.BUY,backtest.TradeOutcome.WIN,100,90,
                managed_stop=100,target=140,entry=100)=='Break-even SL'
    assert backtest.exit_reason_for(logic.TradeDirection.BUY,backtest.TradeOutcome.WIN,115,90,
                managed_stop=115,target=140,entry=100)=='Trailing SL'
    assert backtest.exit_reason_for(logic.TradeDirection.BUY,backtest.TradeOutcome.WIN,105,90,
                managed_stop=115,target=140,entry=100)=='Gap past managed SL'
