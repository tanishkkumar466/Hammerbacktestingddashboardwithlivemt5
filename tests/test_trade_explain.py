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
