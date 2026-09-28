"""Rolling VWAP over the last N bars (does not reset at the calendar day).

Typical price = (high + low + close) / 3, volume-weighted. Bars with no
volume use weight=1 so the line is still defined. The first (period - 1)
bars are NaN (warmup).
"""

from typing import Optional

import numpy as np

DEFAULT_PERIOD = 20
MIN_PERIOD = 2
MAX_PERIOD = 20_000


def coerce_rolling_period(period, default: int = DEFAULT_PERIOD) -> int:
    try:
        p = int(period)
    except (TypeError, ValueError):
        return default
    if p != p:  # NaN
        return default
    return max(MIN_PERIOD, min(MAX_PERIOD, p))


def _window_sums(x: np.ndarray, period: int) -> np.ndarray:
    """Sum of the last `period` values (all values so far during warmup).

    Built from per-block prefix/suffix sums: a whole-history cumsum difference
    leaves ~1e-8 noise, enough to flip "close above line" when close == line.
    """
    n = len(x)
    pre = np.empty(n, dtype=float)
    suf = np.empty(n, dtype=float)
    for a in range(0, n, period):
        b = min(a + period, n)
        pre[a:b] = np.cumsum(x[a:b])
        suf[a:b] = np.cumsum(x[a:b][::-1])[::-1]
    idx = np.arange(n)
    start = idx - period + 1
    out = pre.copy()
    spans_two = (start > 0) & (idx % period != period - 1)
    out[spans_two] = suf[start[spans_two]] + pre[spans_two]
    return out


def compute_rolling_vwap(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: Optional[np.ndarray] = None,
    period: int = DEFAULT_PERIOD,
) -> np.ndarray:
    n = len(close)
    if n == 0:
        return np.array([])

    period = coerce_rolling_period(period)
    out = np.full(n, np.nan)
    typical = (high + low + close) / 3.0
    if volume is None or len(volume) != n:
        vol = np.ones(n, dtype=float)
    else:
        vol = np.maximum(np.asarray(volume, dtype=float), 0.0)
        vol[vol <= 0] = 1.0

    if n < period:
        return out

    tp_vol = typical * vol
    window_tp = _window_sums(tp_vol, period)
    window_v = _window_sums(vol, period)

    with np.errstate(divide="ignore", invalid="ignore"):
        rv = np.where(window_v > 0, window_tp / window_v, typical)
    out[period - 1:] = np.round(rv[period - 1:], 8)
    return out
