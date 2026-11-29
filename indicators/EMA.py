"""Single / two exponential moving averages and their signal-candle filters.

EMA starts at the SMA of the first `period` consecutive finite prices; then
EMA[t] = alpha * price[t] + (1-alpha) * EMA[t-1], alpha = 2/(period+1).
Missing prices reset the seed. No future data or chart offsets are used.
Two EMAs here means two separate lengths, not the DEMA indicator.
"""
from dataclasses import dataclass
import math

import numpy as np

MODE_SINGLE = "Single EMA"
MODE_DOUBLE = "Two EMAs"
MODE_CHOICES = [MODE_SINGLE, MODE_DOUBLE]
SOURCE_CHOICES = ["Close", "Open", "HL2", "HLC3", "OHLC4"]
RULE_PRICE = "Close vs EMA"
RULE_PRICE_CROSS = "Close crosses EMA"
RULE_SLOPE = "EMA rising / falling"
RULE_PRICE_SLOPE = "Close + EMA slope"
RULE_PAIR = "Fast vs slow EMA"
RULE_PAIR_CROSS = "Fast crosses slow EMA"
RULE_BOTH_PRICE = "Close vs both EMAs"
RULE_ALIGNED = "Close + fast/slow alignment"
RULE_BOTH_SLOPE = "Both EMAs rising / falling"
SINGLE_RULES = [RULE_PRICE, RULE_PRICE_CROSS, RULE_SLOPE, RULE_PRICE_SLOPE]
DOUBLE_RULES = [RULE_PAIR, RULE_PAIR_CROSS, RULE_BOTH_PRICE, RULE_ALIGNED, RULE_BOTH_SLOPE]
RULE_CHOICES = SINGLE_RULES + DOUBLE_RULES
UI_DEFAULTS = dict(mode=MODE_SINGLE, fast_period=20, slow_period=50, source="Close",
                   rule=RULE_PRICE, cross_within_bars=1, slope_bars=1, apply_filter=False)


def coerce_choice(value, choices, default):
    return value if value in choices else default


def coerce_period(value, default=20):
    try:
        return max(1, min(500, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default


def rules_for_mode(mode):
    return DOUBLE_RULES if mode == MODE_DOUBLE else SINGLE_RULES


@dataclass
class EMAConfig:
    enabled: bool = False
    mode: str = MODE_SINGLE
    fast_period: int = 20
    slow_period: int = 50
    source: str = "Close"
    rule: str = RULE_PRICE
    cross_within_bars: int = 1
    slope_bars: int = 1
    apply_trade_filter: bool = False


def config_from_values(values, *, enabled=False):
    """Canonical coercion shared by the dashboard and JSON preset loader."""
    mode = coerce_choice(values.get("mode"), MODE_CHOICES, MODE_SINGLE)
    rules = rules_for_mode(mode)
    flag = values.get("apply_filter", values.get("apply_trade_filter", False))
    flag = flag if isinstance(flag, bool) else str(flag).lower() in ("true", "1", "yes", "on")
    return EMAConfig(
        enabled=enabled, mode=mode,
        fast_period=coerce_period(values.get("fast_period"), 20),
        slow_period=coerce_period(values.get("slow_period"), 50),
        source=coerce_choice(values.get("source"), SOURCE_CHOICES, "Close"),
        rule=coerce_choice(values.get("rule"), rules, rules[0]),
        cross_within_bars=coerce_period(values.get("cross_within_bars"), 1),
        slope_bars=coerce_period(values.get("slope_bars"), 1),
        apply_trade_filter=flag,
    )


def compute_ema(values, period=20):
    """Aligned EMA array, NaN until a complete seed; O(n) time."""
    values = np.asarray(values, dtype=float)
    if values.ndim != 1:
        raise ValueError("EMA needs a one-dimensional price array")
    period = coerce_period(period)
    out = np.full(len(values), np.nan)
    seed = []
    previous = math.nan
    alpha = 2.0 / (period + 1.0)
    for i, value in enumerate(values):
        if not math.isfinite(value):
            seed.clear()
            previous = math.nan
            continue
        if math.isnan(previous):
            seed.append(value)
            if len(seed) < period:
                continue
            # Center before averaging so a flat decimal price stays exactly flat.
            previous = float(seed[0] + np.mean(np.asarray(seed) - seed[0]))
            seed.clear()
        else:
            previous += alpha * (value - previous)
        out[i] = previous
    return out


def compute_ema_arrays(df, cfg):
    """Return (first/fast EMA, optional slow EMA) on the configured price source."""
    source = cfg.source
    if source not in SOURCE_CHOICES:
        raise ValueError(f"Unknown EMA price source: {source}")
    columns = {"Close": ("close",), "Open": ("open",), "HL2": ("high", "low"),
               "HLC3": ("high", "low", "close"), "OHLC4": ("open", "high", "low", "close")}[source]
    arrays = [df[name].to_numpy().astype(float) for name in columns]
    prices = sum(arrays) / len(arrays)
    return (compute_ema(prices, cfg.fast_period),
            compute_ema(prices, cfg.slow_period) if cfg.mode == MODE_DOUBLE else None)


def config_problem(cfg):
    if cfg.mode not in MODE_CHOICES or cfg.rule not in rules_for_mode(cfg.mode):
        return "select an EMA rule valid for the chosen single/two EMA mode"
    if cfg.mode == MODE_DOUBLE and coerce_period(cfg.fast_period) >= coerce_period(cfg.slow_period, 50):
        return "fast EMA period must be smaller than slow EMA period"
    return ""


def warmup_bars(cfg):
    period = coerce_period(cfg.fast_period)
    if cfg.mode == MODE_DOUBLE:
        period = max(period, coerce_period(cfg.slow_period, 50))
    # Recursive seed influence decays below float precision (~e^-80).
    return 40 * period + max(coerce_period(cfg.cross_within_bars, 1), coerce_period(cfg.slope_bars, 1))


def ema_passes(direction, idx, close, fast, slow, cfg):
    """BUY uses above/rising/cross-up; SELL below/falling/cross-down. Ties fail."""
    problem = config_problem(cfg)
    if problem:
        return False, "EMA filter: " + problem + "."
    side = str(getattr(direction, "value", direction)).upper()
    if side not in ("BUY", "SELL"):
        return False, "EMA filter: unknown trade direction."
    buy = side == "BUY"
    active = (fast, slow) if cfg.mode == MODE_DOUBLE else (fast,)
    if any(a is None or idx < 0 or idx >= len(a) or not np.isfinite(a[idx]) for a in (close, *active)):
        return False, "EMA filter: values unavailable (warmup or missing data)."
    above = lambda a, b: a > b if buy else a < b

    def slope(arr):
        n = coerce_period(cfg.slope_bars, 1)
        return (idx >= n and np.isfinite(arr[idx-n:idx+1]).all()
                and above(arr[idx], arr[idx-n]))

    def crossed(a, b):
        if not above(a[idx], b[idx]):
            return False
        n = coerce_period(cfg.cross_within_bars, 1)
        for j in range(idx, max(idx-n, 0), -1):
            if not all(np.isfinite(v) for v in (a[j-1], b[j-1], a[j], b[j])):
                break
            previous_other_side = a[j-1] <= b[j-1] if buy else a[j-1] >= b[j-1]
            if previous_other_side and above(a[j], b[j]):
                return True
        return False

    rule = cfg.rule
    if rule == RULE_PRICE:
        ok = above(close[idx], fast[idx])
    elif rule == RULE_PRICE_CROSS:
        ok = crossed(close, fast)
    elif rule == RULE_SLOPE:
        ok = slope(fast)
    elif rule == RULE_PRICE_SLOPE:
        ok = above(close[idx], fast[idx]) and slope(fast)
    elif rule == RULE_PAIR:
        ok = above(fast[idx], slow[idx])
    elif rule == RULE_PAIR_CROSS:
        ok = crossed(fast, slow)
    elif rule == RULE_BOTH_PRICE:
        ok = all(above(close[idx], arr[idx]) for arr in active)
    elif rule == RULE_ALIGNED:
        ok = above(fast[idx], slow[idx]) and all(above(close[idx], arr[idx]) for arr in active)
    else:  # RULE_BOTH_SLOPE (rule already validated above)
        ok = all(slope(arr) for arr in active)
    if ok:
        return True, ""
    values = f"close={close[idx]:.5f}, EMA={fast[idx]:.5f}"
    if slow is not None:
        values += f", slow={slow[idx]:.5f}"
    return False, f"EMA filter: {side} fails {rule} ({values})."
