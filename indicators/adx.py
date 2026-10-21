"""ADX with +DI / −DI (Wilder, like TradingView "ADX and DI" / DMI and MT5 "ADX Wilder").

  TR   = max(high − low, |high − prev close|, |low − prev close|)
  +DM  = high − prev high when that is above 0 and above (prev low − low), else 0
  −DM  = prev low − low  when that is above 0 and above (high − prev high), else 0
  +DI  = 100 × RMA(+DM) / RMA(TR)        −DI = 100 × RMA(−DM) / RMA(TR)
  DX   = 100 × |+DI − −DI| / (+DI + −DI)  (0 when both are 0)
  ADX  = RMA(DX)
RMA = Wilder's moving average, started from the simple average of its first `period` values.
ADX measures trend strength only; +DI / −DI give the direction.
First +DI/−DI on bar `period`, first ADX on bar 2 × period − 1 (earlier bars are NaN).
"""

import numpy as np

DEFAULT_PERIOD = 14
DEFAULT_MIN_ADX = 0.0
DEFAULT_MAX_ADX = 25.0
MIN_PERIOD = 2
MAX_PERIOD = 500

DI_OFF = "Off"
DI_WITH = "With the trade (BUY: +DI > −DI, SELL: −DI > +DI)"
DI_AGAINST = "Against the trade (BUY: −DI > +DI, SELL: +DI > −DI)"
DI_CHOICES = [DI_OFF, DI_WITH, DI_AGAINST]


def coerce_adx_period(value, default: int = DEFAULT_PERIOD) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(MIN_PERIOD, min(MAX_PERIOD, v))


def coerce_adx_level(value, default: float) -> float:
    """0–100; blank or 0 means that limit is off."""
    if value is None or str(value).strip() == "":
        return 0.0
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:
        return default
    return max(0.0, min(100.0, v))


def coerce_di_rule(value) -> str:
    text = str(value or "").strip()
    return text if text in DI_CHOICES else DI_OFF


def _rma(values: np.ndarray, period: int, start: int) -> np.ndarray:
    """Wilder RMA of values[start:], seeded with the mean of its first `period` values."""
    out = np.full(len(values), np.nan)
    seed_end = start + period
    if seed_end > len(values):
        return out
    prev = float(np.mean(values[start:seed_end]))
    out[seed_end - 1] = prev
    for i in range(seed_end, len(values)):
        prev = (prev * (period - 1) + float(values[i])) / period
        out[i] = prev
    return out


def compute_adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = DEFAULT_PERIOD):
    """Returns (adx, plus_di, minus_di); NaN during warmup."""
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    close = np.asarray(close, dtype=float)
    period = coerce_adx_period(period)
    n = len(close)
    nan = np.full(n, np.nan)
    if n < period + 1:
        return nan, nan.copy(), nan.copy()

    tr = np.zeros(n)
    plus_dm = np.zeros(n)
    minus_dm = np.zeros(n)
    up = high[1:] - high[:-1]
    down = low[:-1] - low[1:]
    plus_dm[1:] = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm[1:] = np.where((down > up) & (down > 0), down, 0.0)
    prev_close = close[:-1]
    tr[1:] = np.maximum(high[1:] - low[1:], np.maximum(np.abs(high[1:] - prev_close), np.abs(low[1:] - prev_close)))

    atr = _rma(tr, period, 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = np.where(atr > 0, 100.0 * _rma(plus_dm, period, 1) / atr, 0.0)
        minus_di = np.where(atr > 0, 100.0 * _rma(minus_dm, period, 1) / atr, 0.0)
        di_sum = plus_di + minus_di
        dx = np.where(di_sum > 0, 100.0 * np.abs(plus_di - minus_di) / di_sum, 0.0)
    plus_di[np.isnan(atr)] = np.nan
    minus_di[np.isnan(atr)] = np.nan
    dx[np.isnan(atr)] = np.nan
    adx = _rma(dx, period, period)
    return adx, plus_di, minus_di
