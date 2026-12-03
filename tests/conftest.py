"""Deterministic market data for accounting tests that must not depend on local CSVs."""
from datetime import datetime, timedelta
import pytest


@pytest.fixture
def deterministic_market(monkeypatch):
    import backtest
    import polars as pl
    # Reuse the seeded cross-pattern candles; only shift their clock to the test range.
    from test_pattern_contracts import DF
    minutes={'1hour':60,'30min':30,'15min':15}
    def load(_root,_symbol,timeframe,*args,**kwargs):
        step=minutes[timeframe]
        return DF.with_columns(pl.Series('datetime',[datetime(2026,1,2)+timedelta(minutes=step*i) for i in range(DF.height)]))
    monkeypatch.setattr(backtest,'load_candles_df',load)
