"""Combined bullish and bearish engulfing strategy engine.

BUY: C1 red then a larger-bodied C2 green.  SELL: C1 green then a
larger-bodied C2 red. Body ratios ignore wicks. Optional C1 body percentage
uses its high-low range; both candles' wick extremes set the stop.
"""
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import logic


@dataclass
class EngulfingConfig:
    """Independent BUY and SELL rules for the combined C1/C2 pattern."""
    # Absolute price units. Zero disables that bound; decimals support silver.
    buy_min_c2_body: float = 0.0
    sell_min_c2_body: float = 0.0
    buy_max_c2_body: float = 0.0
    sell_max_c2_body: float = 0.0
    buy_min_c1_body: float = 0.0
    buy_max_c1_body: float = 0.0
    sell_min_c1_body: float = 0.0
    sell_max_c1_body: float = 0.0
    buy_min_c1_body_pct: float = 0.0
    buy_max_c1_body_pct: float = 0.0
    sell_min_c1_body_pct: float = 0.0
    sell_max_c1_body_pct: float = 0.0
    buy_max_body_ratio: float = 0.0
    sell_max_body_ratio: float = 0.0
    buy_require_close_beyond_c1_open: bool = True
    sell_require_close_beyond_c1_open: bool = True
    buy_lookback_candles: int = 2
    sell_lookback_candles: int = 2
    require_buy_context: bool = True
    require_sell_context: bool = True
    buy_context_reference: str = "Prior close trend"
    sell_context_reference: str = "Prior close trend"
    buy_context_comparison: str = "At or above"
    sell_context_comparison: str = "At or below"
    buy_entry_rule: logic.EntryRule = logic.EntryRule.NEXT_CANDLE_OPEN
    sell_entry_rule: logic.EntryRule = logic.EntryRule.NEXT_CANDLE_OPEN
    buy_entry_offset: float = 0.0
    sell_entry_offset: float = 0.0
    buy_buffer_mode: logic.BufferMode = logic.BufferMode.NONE
    sell_buffer_mode: logic.BufferMode = logic.BufferMode.NONE
    buy_sl_buffer_pct: float = 5.0
    sell_sl_buffer_pct: float = 5.0
    buy_sl_buffer_flat: float = 0.0
    sell_sl_buffer_flat: float = 0.0
    buy_actual_buffer: bool = False
    sell_actual_buffer: bool = False
    timeframe_settings: Dict[str, logic.TimeframeSetting] = field(
        default_factory=lambda: dict(logic.DEFAULT_TIMEFRAME_SETTINGS)
    )
    enable_risk_limit: bool = True
    reject_zero_or_negative_risk: bool = True
    min_range: float = 1e-9


    def __post_init__(self):
        for side in ("buy", "sell"):
            body_limits(self, side)
            for quantity in ("c1_body", "c1_body_pct", "body_ratio"):
                lo, hi = rule_limits(self, side, quantity)
                if quantity == "c1_body_pct" and max(lo, hi) > 100:
                    raise ValueError(f"{side.upper()} C1 body percentage must be between 0 and 100")
                if quantity == "body_ratio" and hi and hi <= 1:
                    raise ValueError(f"{side.upper()} maximum C2/C1 body ratio must exceed 1 (C2 body must be larger)")
            if getattr(self, f"{side}_context_reference") not in CONTEXT_REFERENCES:
                raise ValueError(f"Unknown {side.upper()} Engulfing context reference")
            if getattr(self, f"{side}_context_comparison") not in ("At or above", "At or below"):
                raise ValueError(f"Unknown {side.upper()} Engulfing context comparison")


CONTEXT_REFERENCES = ("Prior close trend", "C1 body midpoint", "C1 high", "C1 low")


def rule_limits(config, side, quantity):
    lo = float(getattr(config, f"{side}_min_{quantity}", 0) or 0)
    hi = float(getattr(config, f"{side}_max_{quantity}", 0) or 0)
    if not all(math.isfinite(v) and v >= 0 for v in (lo, hi)):
        raise ValueError(f"{side.upper()} {quantity} limits must be finite, non-negative numbers")
    if hi and lo > hi:
        raise ValueError(f"{side.upper()} minimum {quantity} cannot exceed its maximum")
    return lo, hi


def context_text(config, side):
    count = int(getattr(config, f"{side}_lookback_candles") or 0)
    if not getattr(config, f"require_{side}_context") or not count:
        return "off"
    reference = getattr(config, f"{side}_context_reference", "Prior close trend")
    rule = ("lower closes" if side == "buy" else "higher closes") if reference == "Prior close trend" else (
        f"closes {getattr(config, f'{side}_context_comparison').lower()} {reference}")
    return f"{count} prior candles: {rule}, before C1"


def body_rules_text(config, side):
    parts = []
    for quantity, label in (("c1_body", "C1 body (price units)"),
                            ("c1_body_pct", "C1 body (% of range)"),
                            ("body_ratio", "C2/C1 body ratio")):
        lo, hi = rule_limits(config, side, quantity)
        parts.append((f"{label}: > 1" if quantity == "body_ratio" else f"{label}: ≥ {lo:g}") + (f", ≤ {hi:g}" if hi else "; no maximum"))
    parts.append("C2 body " + body_limits_text(config, side))
    if getattr(config, f"{side}_require_close_beyond_c1_open", True):
        parts.append("C2 close " + (">" if side == "buy" else "<") + " C1 open")
    return " · ".join(parts)


def preview_dimensions(config, side):
    """A feasible body/range example for the UI, or an explicit empty-set error."""
    lo1, hi1 = rule_limits(config, side, "c1_body")
    lo2, hi2 = body_limits(config, side)
    cap = float(getattr(config, f"{side}_max_body_ratio", 0) or 0)
    lower = max(lo1, lo2 / cap if cap else 0, config.min_range * 10)
    upper = min(hi1 or math.inf, hi2 / (1 + 1e-6) if hi2 else math.inf)
    if lower > upper:
        raise ValueError("No C1/C2 example fits these body limits and ratio cap")
    body1 = min(max(1.0, lower), upper)
    ratio_lo = max(1 + 1e-6, lo2 / body1)
    ratio_hi = min(cap or math.inf, hi2 / body1 if hi2 else math.inf)
    if ratio_lo > ratio_hi:
        raise ValueError("No C1/C2 example fits these body limits and ratio cap")
    ratio = min(max(1.25, ratio_lo), ratio_hi)
    pct_lo, pct_hi = rule_limits(config, side, "c1_body_pct")
    pct = min(max(60.0, pct_lo), pct_hi or 100)
    return body1, body1 * ratio, pct


def body_limits(config, side):
    minimum = float(getattr(config, f"{side}_min_c2_body", 0.0) or 0.0)
    maximum = float(getattr(config, f"{side}_max_c2_body", 0.0) or 0.0)
    if not all(math.isfinite(v) and v >= 0 for v in (minimum, maximum)):
        raise ValueError(f"{side.upper()} C2 body limits must be finite, non-negative numbers")
    if maximum and minimum > maximum:
        raise ValueError(f"{side.upper()} minimum C2 body size cannot exceed its maximum")
    return minimum, maximum


def body_limits_text(config, side):
    minimum, maximum = body_limits(config, side)
    return f"≥ {minimum:g}" + (f" and ≤ {maximum:g} price units" if maximum else " price units; no maximum")


def _side_value(config: EngulfingConfig, direction: logic.TradeDirection, name: str):
    side = "buy" if direction == logic.TradeDirection.BUY else "sell"
    return getattr(config, f"require_{side}_context" if name == "context" else f"{side}_{name}")


def describe_engulfing(config: EngulfingConfig) -> str:
    return (
        "Engulfing · bodies only · "
        f"BUY {body_rules_text(config, 'buy')}, context {context_text(config, 'buy')} · "
        f"SELL {body_rules_text(config, 'sell')}, context {context_text(config, 'sell')}"
    )


def _context_passes(candles: List[logic.Candle], c1_index: int,
                    direction: logic.TradeDirection, config: EngulfingConfig) -> bool:
    """Check C1's preceding candles only: lower closes BUY, higher closes SELL."""
    count = max(0, int(_side_value(config, direction, "lookback_candles") or 0))
    if not bool(_side_value(config, direction, "context")) or count == 0:
        return True
    start = c1_index - count
    if start < 0:
        return False
    prior = candles[start:c1_index]
    if len(prior) != count:
        return False
    side = "buy" if direction == logic.TradeDirection.BUY else "sell"
    reference = getattr(config, f"{side}_context_reference", "Prior close trend")
    if reference != "Prior close trend":
        c1 = candles[c1_index]
        level = {"C1 body midpoint": (c1.open + c1.close) / 2,
                 "C1 high": c1.high, "C1 low": c1.low}[reference]
        above = getattr(config, f"{side}_context_comparison") == "At or above"
        return all(c.close >= level if above else c.close <= level for c in prior)
    if direction == logic.TradeDirection.BUY:
        return all(prior[i].close < prior[i - 1].close for i in range(1, len(prior)))
    return all(prior[i].close > prior[i - 1].close for i in range(1, len(prior)))


def engulfing_direction(c1: logic.Candle, c2: logic.Candle,
                        config: EngulfingConfig) -> Optional[logic.TradeDirection]:
    # Use the same price precision as the body bounds and calculated levels.
    # Decimal-equal bodies can differ after float subtraction (e.g. 4.86).
    c1_body, c2_body = logic.clean_price(c1.body), logic.clean_price(c2.body)
    if c1.body <= config.min_range or c2.body <= config.min_range or c2_body <= c1_body:
        return None
    if c1.is_red and c2.is_green:
        direction = logic.TradeDirection.BUY
    elif c1.is_green and c2.is_red:
        direction = logic.TradeDirection.SELL
    else:
        return None
    side = "buy" if direction == logic.TradeDirection.BUY else "sell"
    if getattr(config, f"{side}_require_close_beyond_c1_open", True):
        if not (c2.close > c1.open if side == "buy" else c2.close < c1.open):
            return None
    values = {"c1_body": c1_body,
              "c1_body_pct": logic.clean_price(100 * c1.body / c1.range_) if c1.range_ > 0 else 0,
              "body_ratio": logic.clean_price(c2.body / c1.body)}
    for quantity, value in values.items():
        lo, hi = rule_limits(config, side, quantity)
        if value < lo or (hi and value > hi):
            return None
    minimum, maximum = body_limits(config, side)
    # Boundaries are inclusive; clean arithmetic noise for decimal instruments.
    return direction if c2_body >= minimum and (not maximum or c2_body <= maximum) else None


def _entry_price(c2: logic.Candle, next_candle: logic.Candle,
                 direction: logic.TradeDirection, config: EngulfingConfig) -> float:
    rule = logic.coerce_entry_rule(_side_value(config, direction, "entry_rule"))
    if rule == logic.EntryRule.NEXT_CANDLE_CLOSE:
        base = next_candle.close
    elif rule == logic.EntryRule.HAMMER_CLOSE:
        base = c2.close
    elif rule == logic.EntryRule.HAMMER_HIGH:
        base = c2.high
    elif rule == logic.EntryRule.HAMMER_LOW:
        base = c2.low
    else:
        base = next_candle.open
    offset = float(_side_value(config, direction, "entry_offset") or 0.0)
    return base + offset


def _build_signal(c1: logic.Candle, c2: logic.Candle, next_candle: logic.Candle,
                  timeframe: str, direction: logic.TradeDirection,
                  config: EngulfingConfig) -> logic.TradeSignal:
    entry = logic.clean_price(_entry_price(c2, next_candle, direction, config))
    anchor = min(c1.low, c2.low) if direction == logic.TradeDirection.BUY else max(c1.high, c2.high)
    pair_range = max(c1.high, c2.high) - min(c1.low, c2.low)
    buffer_mode = logic.coerce_buffer_mode(_side_value(config, direction, "buffer_mode"))
    if buffer_mode == logic.BufferMode.PERCENT_OF_RANGE:
        buffer = pair_range * (float(_side_value(config, direction, "sl_buffer_pct") or 0.0) / 100.0)
    elif buffer_mode == logic.BufferMode.PERCENT_OF_PRICE:
        buffer = anchor * (float(_side_value(config, direction, "sl_buffer_pct") or 0.0) / 100.0)
    elif buffer_mode == logic.BufferMode.FLAT_AMOUNT:
        buffer = float(_side_value(config, direction, "sl_buffer_flat") or 0.0)
    else:
        buffer = 0.0
    stop = logic.clean_price(anchor - buffer if direction == logic.TradeDirection.BUY else anchor + buffer)
    risk = logic.clean_price(entry - stop if direction == logic.TradeDirection.BUY else stop - entry)
    setting = logic.resolve_timeframe_setting(config.timeframe_settings, timeframe)
    ignored, reason = False, None
    if config.reject_zero_or_negative_risk and risk <= 0:
        ignored, reason = True, "Risk is zero or negative -- invalid setup (check entry vs two-candle stop)."
    elif config.enable_risk_limit and risk > setting.max_sl_usd:
        ignored, reason = True, f"Risk (${risk:.2f}) exceeds max allowed SL (${setting.max_sl_usd}) for timeframe '{timeframe}'."
    if not ignored and config.enable_risk_limit:
        min_reason = logic.below_min_sl_reason(risk, setting, timeframe)
        if min_reason:
            ignored, reason = True, min_reason
    target_risk = risk - buffer if bool(_side_value(config, direction, "actual_buffer")) else risk
    if not ignored and target_risk <= 0:
        ignored, reason = True, logic.ACTUAL_BUFFER_NO_TARGET_REASON
    target = logic.clean_price(entry + target_risk * setting.rr_multiple if direction == logic.TradeDirection.BUY else entry - target_risk * setting.rr_multiple)
    if not ignored and (not math.isfinite(target) or
                        (target <= entry if direction == logic.TradeDirection.BUY else target >= entry)):
        ignored, reason = True, "Target must be finite and on the profitable side of entry."
    rule = logic.coerce_entry_rule(_side_value(config, direction, "entry_rule"))
    return logic.TradeSignal(
        direction, c2, next_candle, entry, stop, risk, setting.rr_multiple, target, timeframe,
        ignored=ignored, ignore_reason=reason,
        pattern_variant="BULLISH_ENGULFING" if direction == logic.TradeDirection.BUY else "BEARISH_ENGULFING",
        entry_rule=rule.value, tp_buffer=logic.clean_price(buffer if bool(_side_value(config, direction, "actual_buffer")) else 0.0), pattern_candle_1=c1,
    )


def run_strategy(candles: List[logic.Candle], timeframe: str,
                 config: Optional[EngulfingConfig] = None) -> List[logic.TradeSignal]:
    config = config or EngulfingConfig()
    signals: List[logic.TradeSignal] = []
    for c2_index in range(1, len(candles) - 1):
        c1, c2 = candles[c2_index - 1], candles[c2_index]
        direction = engulfing_direction(c1, c2, config)
        if direction is not None and _context_passes(candles, c2_index - 1, direction, config):
            signals.append(_build_signal(c1, c2, candles[c2_index + 1], timeframe, direction, config))
    return signals
