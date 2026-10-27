"""Combined bullish and bearish engulfing strategy engine.

BUY: C1 red then a larger-bodied C2 green.  SELL: C1 green then a
larger-bodied C2 red.  Wicks never decide a match; they set the C1/C2 stop.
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
    buy_lookback_candles: int = 2
    sell_lookback_candles: int = 2
    require_buy_context: bool = True
    require_sell_context: bool = True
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
    buy_context = (
        f"{int(config.buy_lookback_candles)} lower-close candles before C1"
        if config.require_buy_context and int(config.buy_lookback_candles or 0) else "off"
    )
    sell_context = (
        f"{int(config.sell_lookback_candles)} higher-close candles before C1"
        if config.require_sell_context and int(config.sell_lookback_candles or 0) else "off"
    )
    return (
        "Engulfing · bodies only · "
        f"BUY C2 body {body_limits_text(config, 'buy')}, context {buy_context} · "
        f"SELL C2 body {body_limits_text(config, 'sell')}, context {sell_context}"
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
    if direction == logic.TradeDirection.BUY:
        return all(prior[i].close < prior[i - 1].close for i in range(1, len(prior)))
    return all(prior[i].close > prior[i - 1].close for i in range(1, len(prior)))


def engulfing_direction(c1: logic.Candle, c2: logic.Candle,
                        config: EngulfingConfig) -> Optional[logic.TradeDirection]:
    if c1.body <= config.min_range or c2.body <= config.min_range or c2.body <= c1.body:
        return None
    if c1.is_red and c2.is_green:
        direction = logic.TradeDirection.BUY
    elif c1.is_green and c2.is_red:
        direction = logic.TradeDirection.SELL
    else:
        return None
    minimum, maximum = body_limits(config, "buy" if direction == logic.TradeDirection.BUY else "sell")
    # Boundaries are inclusive; clean arithmetic noise for decimal instruments.
    body = logic.clean_price(c2.body)
    return direction if body >= minimum and (not maximum or body <= maximum) else None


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
