"""MACD on close: line = EMA(fast) − EMA(slow); signal = average of the line; histogram = line − signal.

Two calculation styles (dropdown in the dashboard):
  TradingView — signal line is an EMA of the MACD line (TradingView "MACD").
  MT5         — signal line is a simple moving average of the MACD line (MT5 built-in iMACD).
EMAs start from the simple average of their first `period` values; after a few hundred bars
the start no longer matters (backtests load warmup bars before the start date).
"""

import numpy as np

DEFAULT_FAST = 12
DEFAULT_SLOW = 26
DEFAULT_SIGNAL = 9
DEFAULT_CROSS_BARS = 3
MIN_PERIOD = 1
MAX_PERIOD = 500
MAX_CROSS_BARS = 100

SOURCE_TRADINGVIEW = "TradingView (signal = EMA)"
SOURCE_MT5 = "MT5 (signal = SMA)"
SOURCE_CHOICES = [SOURCE_TRADINGVIEW, SOURCE_MT5]

RULE_SIGNAL = "MACD line vs signal line"
RULE_ZERO = "MACD line vs zero"
RULE_BOTH = "Signal line AND zero"
RULE_CROSS = "Crossed signal line recently"
RULE_CHOICES = [RULE_SIGNAL, RULE_ZERO, RULE_BOTH, RULE_CROSS]


def _coerce_int(value, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, v))


def coerce_macd_period(value, default: int) -> int:
    return _coerce_int(value, default, MIN_PERIOD, MAX_PERIOD)


def coerce_cross_bars(value, default: int = DEFAULT_CROSS_BARS) -> int:
    return _coerce_int(value, default, 1, MAX_CROSS_BARS)


def coerce_choice(value, choices, default: str) -> str:
    text = str(value or "").strip()
    return text if text in choices else default


def _ema(values: np.ndarray, period: int) -> np.ndarray:
    """EMA seeded with the SMA of the first `period` valid values; NaN before that."""
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) < period:
        return out
    start = valid[0]
    seed_end = start + period
    if np.isnan(values[start:seed_end]).any():
        return out
    alpha = 2.0 / (period + 1.0)
    prev = float(np.mean(values[start:seed_end]))
    out[seed_end - 1] = prev
    for i in range(seed_end, len(values)):
        prev = alpha * float(values[i]) + (1.0 - alpha) * prev
        out[i] = prev
    return out


def _sma(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) < period:
        return out
    start = valid[0]
    csum = np.cumsum(values[start:])
    window = csum[period - 1:] - np.concatenate(([0.0], csum[:-period]))
    out[start + period - 1:] = window / period
    return out


def compute_macd(
    close: np.ndarray,
    fast: int = DEFAULT_FAST,
    slow: int = DEFAULT_SLOW,
    signal: int = DEFAULT_SIGNAL,
    source: str = SOURCE_TRADINGVIEW,
):
    """Returns (macd_line, signal_line, histogram); NaN during warmup."""
    close = np.asarray(close, dtype=float)
    fast = coerce_macd_period(fast, DEFAULT_FAST)
    slow = coerce_macd_period(slow, DEFAULT_SLOW)
    signal = coerce_macd_period(signal, DEFAULT_SIGNAL)
    line = _ema(close, fast) - _ema(close, slow)
    if coerce_choice(source, SOURCE_CHOICES, SOURCE_TRADINGVIEW) == SOURCE_MT5:
        sig = _sma(line, signal)
    else:
        sig = _ema(line, signal)
    return line, sig, line - sig
