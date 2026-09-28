"""Max SL caps stop distance; every loss is distance × size unless the bar gapped past the SL."""

from datetime import datetime

import polars as pl
import pytest

import hammer_context_logic as hc
import logic
from backtest import (
    EXIT_REASON_GAP_SL,
    EXIT_REASON_SL,
    EXIT_REASON_TP,
    BacktestConfig,
    PositionSizingMode,
    TradeOutcome,
    compute_metrics_grouped,
    exit_reason_for,
    ledger_to_polars,
    run_full_backtest,
)

BUY = logic.TradeDirection.BUY
SELL = logic.TradeDirection.SELL
MAX_SL = 11.0
UNITS = 100.0


@pytest.mark.parametrize(
    "direction,outcome,exit_price,expected",
    [
        (BUY, TradeOutcome.LOSS, 100.0, EXIT_REASON_SL),
        (BUY, TradeOutcome.LOSS, 97.5, EXIT_REASON_GAP_SL),
        (SELL, TradeOutcome.LOSS, 100.0, EXIT_REASON_SL),
        (SELL, TradeOutcome.LOSS, 103.0, EXIT_REASON_GAP_SL),
        (BUY, TradeOutcome.WIN, 120.0, EXIT_REASON_TP),
        (SELL, TradeOutcome.STILL_OPEN, None, "Still open"),
        (BUY, TradeOutcome.SKIPPED_OVERLAP, 100.0, "Skipped (overlap)"),
    ],
)
def test_exit_reason_for(direction, outcome, exit_price, expected):
    assert exit_reason_for(direction, outcome, exit_price, 100.0) == expected


@pytest.fixture(scope="module")
def client_case_ledger():
    """Client report: 15m only, RR 2.7, Max SL 11, 1 lot (100 units) — largest loss looked too big."""
    cfg = hc.HammerContextConfig(enable_risk_limit=True)
    cfg.timeframe_settings = dict(cfg.timeframe_settings)
    cfg.timeframe_settings["15m"] = logic.TimeframeSetting(rr_multiple=2.7, max_sl_usd=MAX_SL)
    bt = BacktestConfig(
        strategy_config=cfg,
        pattern_type="hammer_with_candles",
        symbol="XAUUSD",
        data_root="data",
        timeframes_to_test=["15min"],
        start_date=datetime(2025, 1, 1),
        end_date=datetime(2026, 7, 1),
        position_sizing_mode=PositionSizingMode.FIXED_UNITS,
        position_size=UNITS,
        allow_overlapping_trades=False,
    )
    ledger, _ = run_full_backtest(bt)
    df = ledger_to_polars(ledger)
    if df.height == 0:
        pytest.skip("no XAUUSD 15min data in data/")
    return df


def test_max_sl_caps_stop_distance(client_case_ledger):
    taken = client_case_ledger.filter(pl.col("outcome").is_in(["WIN", "LOSS"]))
    assert taken.height > 0
    assert taken["risk_price_distance"].max() <= MAX_SL + 1e-9


def test_sl_losses_are_distance_times_size(client_case_ledger):
    sl_losses = client_case_ledger.filter(pl.col("exit_reason") == EXIT_REASON_SL)
    assert sl_losses.height > 0
    for row in sl_losses.iter_rows(named=True):
        assert row["outcome"] == "LOSS"
        assert row["exit_price"] == pytest.approx(row["stop_loss"])
        assert row["pnl_usd"] == pytest.approx(-row["risk_price_distance"] * UNITS)
        assert row["pnl_usd"] >= -MAX_SL * UNITS - 1e-6


def test_only_gap_losses_exceed_max_sl_times_size(client_case_ledger):
    losses = client_case_ledger.filter(pl.col("outcome") == "LOSS")
    over_cap = losses.filter(pl.col("pnl_usd") < -MAX_SL * UNITS - 1e-6)
    assert set(over_cap["exit_reason"].to_list()) <= {EXIT_REASON_GAP_SL}

    gaps = losses.filter(pl.col("exit_reason") == EXIT_REASON_GAP_SL)
    assert gaps.height > 0
    for row in gaps.iter_rows(named=True):
        beyond = (
            row["exit_price"] < row["stop_loss"] if row["direction"] == "BUY"
            else row["exit_price"] > row["stop_loss"]
        )
        assert beyond
        sign = 1.0 if row["direction"] == "BUY" else -1.0
        assert row["pnl_usd"] == pytest.approx(sign * (row["exit_price"] - row["entry_price"]) * UNITS)


def test_gap_count_metric_matches_ledger(client_case_ledger):
    overall = compute_metrics_grouped(client_case_ledger, [], 10000.0)
    for row in overall.iter_rows(named=True):
        model_rows = client_case_ledger.filter(pl.col("exit_model") == row["exit_model"])
        expected = model_rows.filter(pl.col("exit_reason") == EXIT_REASON_GAP_SL).height
        assert row["gap_past_sl_losses"] == expected


def test_metrics_without_exit_reason_column_still_work(client_case_ledger):
    overall = compute_metrics_grouped(client_case_ledger.drop("exit_reason"), [], 10000.0)
    assert overall["gap_past_sl_losses"].to_list() == [0, 0, 0]


def test_models_differ_only_on_flagged_trades(client_case_ledger):
    """Unflagged trades have the same result in all three models; flagged ones split best vs worst."""
    key = ["timeframe", "signal_time", "entry_time", "direction", "entry_price"]
    wide = client_case_ledger.pivot(on="exit_model", index=key + ["models_disagree"], values="outcome")
    models = ["best_case", "candle_bias", "worst_case"]
    none_skipped = pl.all_horizontal([pl.col(m) != "SKIPPED_OVERLAP" for m in models])
    same = wide.filter(~pl.col("models_disagree") & none_skipped)
    assert (same["best_case"] == same["worst_case"]).all()
    assert (same["candle_bias"] == same["worst_case"]).all()
    flagged = wide.filter(pl.col("models_disagree"))
    assert flagged.height > 0
    overall = compute_metrics_grouped(client_case_ledger, [], 10000.0)
    wins = {r["exit_model"]: r["wins"] for r in overall.iter_rows(named=True)}
    differ = {r["exit_model"]: r["trades_where_models_differ"] for r in overall.iter_rows(named=True)}
    assert differ["best_case"] > 0
    assert wins["best_case"] - wins["worst_case"] <= differ["best_case"]


def test_metrics_without_models_disagree_column_still_work(client_case_ledger):
    overall = compute_metrics_grouped(client_case_ledger.drop("models_disagree"), [], 10000.0)
    assert overall["trades_where_models_differ"].to_list() == [0, 0, 0]
