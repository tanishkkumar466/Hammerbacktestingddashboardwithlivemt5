"""SMA-smoothed price Stochastic (not Stochastic RSI).

raw K = 100 * (close - rolling lowest low) / (rolling highest high - lowest low)
K = SMA(raw K, smooth_k); D = SMA(K, d_period).
Only complete, finite windows are used. A zero price range is undefined (NaN),
so an active filter fails closed until both lines are available again.
"""
from collections import deque
from dataclasses import dataclass
import math

import numpy as np

DEFAULT_K_PERIOD = 14
DEFAULT_SMOOTH_K = 3
DEFAULT_D_PERIOD = 3
RULE_SIGNAL = "%K vs %D"
RULE_CROSS = "%K crosses %D on signal candle"
RULE_LEVELS = "%K in BUY / SELL zones"
RULE_CHOICES = [RULE_SIGNAL, RULE_CROSS, RULE_LEVELS]


def coerce_period(value, default=DEFAULT_K_PERIOD):
    try:
        return max(1, min(500, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default


def coerce_level(value, default):
    try:
        value = float(value)
        return max(0.0, min(100.0, value)) if math.isfinite(value) else default
    except (TypeError, ValueError, OverflowError):
        return default


def coerce_rule(value):
    return value if value in RULE_CHOICES else RULE_SIGNAL


@dataclass
class StochasticConfig:
    enabled: bool = False
    k_period: int = DEFAULT_K_PERIOD
    smooth_k: int = DEFAULT_SMOOTH_K
    d_period: int = DEFAULT_D_PERIOD
    rule: str = RULE_SIGNAL
    buy_below: float = 20.0
    sell_above: float = 80.0
    apply_trade_filter: bool = False


def _sma(values, period):
    finite = np.isfinite(values)
    sums = np.r_[0.0, np.cumsum(np.where(finite, values, 0.0))]
    counts = np.r_[0, np.cumsum(finite)]
    out = np.full(len(values), np.nan)
    if len(values) >= period:
        good = counts[period:] - counts[:-period] == period
        out[period - 1:] = np.where(good, (sums[period:] - sums[:-period]) / period, np.nan)
    return out


def compute_stochastic(high, low, close, k_period=DEFAULT_K_PERIOD,
                       smooth_k=DEFAULT_SMOOTH_K, d_period=DEFAULT_D_PERIOD):
    """Return aligned (K, D) arrays without reading future candles; O(n) time."""
    high, low, close = (np.asarray(a, dtype=float) for a in (high, low, close))
    if any(a.ndim != 1 for a in (high, low, close)) or not len(high) == len(low) == len(close):
        raise ValueError("Stochastic needs equal-length, one-dimensional high, low and close arrays")
    period = coerce_period(k_period)
    raw = np.full(len(close), np.nan)
    highs, lows = deque(), deque()
    invalid = -1
    for i, (h, l, c) in enumerate(zip(high, low, close)):
        if not all(math.isfinite(v) for v in (h, l, c)) or not l <= c <= h:
            highs.clear()
            lows.clear()
            invalid = i
            continue
        while highs and highs[0] <= i - period:
            highs.popleft()
        while lows and lows[0] <= i - period:
            lows.popleft()
        while highs and high[highs[-1]] <= h:
            highs.pop()
        while lows and low[lows[-1]] >= l:
            lows.pop()
        highs.append(i)
        lows.append(i)
        if i >= period - 1 and i - invalid >= period:
            bottom, top = low[lows[0]], high[highs[0]]
            if top > bottom:
                raw[i] = 100.0 * (c - bottom) / (top - bottom)
    k = _sma(raw, coerce_period(smooth_k, DEFAULT_SMOOTH_K))
    d = _sma(k, coerce_period(d_period, DEFAULT_D_PERIOD))
    return k, d


def stochastic_passes(direction, idx, k, d, cfg):
    """Same signal-candle rules for backtest, live and inspection."""
    if idx < 0 or idx >= len(k) or idx >= len(d) or not all(
            math.isfinite(float(v)) for v in (k[idx], d[idx])):
        return False, "Stochastic filter: values unavailable (warmup, flat range or missing data)."
    side = getattr(direction, "value", direction)
    buy = str(side).upper() == "BUY"
    rule = coerce_rule(cfg.rule)
    if rule == RULE_LEVELS:
        level = coerce_level(cfg.buy_below, 20) if buy else coerce_level(cfg.sell_above, 80)
        ok = k[idx] < level if buy else k[idx] > level
        requirement = f"%K {'below' if buy else 'above'} {level:g}"
    else:
        ok = k[idx] > d[idx] if buy else k[idx] < d[idx]
        requirement = f"%K {'above' if buy else 'below'} %D"
        if rule == RULE_CROSS:
            previous = idx > 0 and np.isfinite(k[idx - 1]) and np.isfinite(d[idx - 1])
            ok = bool(ok and previous and (k[idx - 1] <= d[idx - 1] if buy else k[idx - 1] >= d[idx - 1]))
            requirement = f"%K crossing {'above' if buy else 'below'} %D on this candle"
    return (True, "") if ok else (False, f"Stochastic filter: {side} requires {requirement} (%K={k[idx]:.2f}, %D={d[idx]:.2f}).")
