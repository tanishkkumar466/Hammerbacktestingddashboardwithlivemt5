"""Marubozu candle pattern engine.

A bullish marubozu is a green, large-bodied candle with very small wicks and
creates a BUY signal.  A bearish marubozu is the red equivalent and creates a
SELL signal.  Each side can require a preceding downtrend or uptrend context.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import logic


@dataclass
class MarubozuConfig:
    min_body_pct: float = 80.0
    max_upper_wick_pct: float = 5.0
    max_lower_wick_pct: float = 5.0
    lookback_candles: int = 2
    require_buy_downtrend_context: bool = True
    require_sell_uptrend_context: bool = True
    enable_buy: bool = True
    enable_sell: bool = True
    entry_rule: logic.EntryRule = logic.EntryRule.NEXT_CANDLE_OPEN
    entry_offset: float = 0.0
    sl_mode: logic.StopLossMode = logic.StopLossMode.CANDLE_EXTREME
    sl_fixed_distance: float = 5.0
    buffer_mode: logic.BufferMode = logic.BufferMode.PERCENT_OF_RANGE
    sl_buffer_pct: float = 5.0
    sl_buffer_flat: float = 0.0
    actual_buffer: bool = False
    inverted_entry_rule: logic.EntryRule = logic.EntryRule.NEXT_CANDLE_OPEN
    inverted_entry_offset: float = 0.0
    inverted_sl_mode: logic.StopLossMode = logic.StopLossMode.CANDLE_EXTREME
    inverted_sl_fixed_distance: float = 5.0
    inverted_buffer_mode: logic.BufferMode = logic.BufferMode.PERCENT_OF_RANGE
    inverted_sl_buffer_pct: float = 5.0
    inverted_sl_buffer_flat: float = 0.0
    inverted_actual_buffer: bool = False
    timeframe_settings: Dict[str, logic.TimeframeSetting] = field(
        default_factory=lambda: dict(logic.DEFAULT_TIMEFRAME_SETTINGS)
    )
    enable_risk_limit: bool = True
    reject_zero_or_negative_risk: bool = True
    min_range: float = 1e-9


def describe_marubozu(config: MarubozuConfig) -> str:
    return (
        f"Marubozu · body ≥ {config.min_body_pct:g}% · upper/lower wick ≤ "
        f"{config.max_upper_wick_pct:g}%/{config.max_lower_wick_pct:g}% · "
        f"context {config.lookback_candles} candle(s)"
    )


def _context_passes(candles: List[logic.Candle], index: int, direction: logic.TradeDirection,
                    config: MarubozuConfig) -> bool:
    count = max(0, int(config.lookback_candles))
    required = config.require_buy_downtrend_context if direction == logic.TradeDirection.BUY else config.require_sell_uptrend_context
    if not required or count == 0:
        return True
    start = index - count
    if start < 0:
        return False
    if direction == logic.TradeDirection.BUY:
        return all(candles[i].close < candles[i - 1].close for i in range(start + 1, index + 1))
    return all(candles[i].close > candles[i - 1].close for i in range(start + 1, index + 1))


def marubozu_direction(candle: logic.Candle, config: MarubozuConfig) -> Optional[logic.TradeDirection]:
    if candle.range_ <= config.min_range:
        return None
    body_pct = candle.body / candle.range_ * 100.0
    upper_pct = candle.upper_wick / candle.range_ * 100.0
    lower_pct = candle.lower_wick / candle.range_ * 100.0
    if body_pct < config.min_body_pct or upper_pct > config.max_upper_wick_pct or lower_pct > config.max_lower_wick_pct:
        return None
    if candle.is_green and config.enable_buy:
        return logic.TradeDirection.BUY
    if candle.is_red and config.enable_sell:
        return logic.TradeDirection.SELL
    return None


def _build_signal(signal_candle: logic.Candle, next_candle: logic.Candle, timeframe: str,
                  direction: logic.TradeDirection, config: MarubozuConfig) -> logic.TradeSignal:
    variant = "INVERTED" if direction == logic.TradeDirection.SELL else "CLASSIC"
    entry = logic.clean_price(logic.calculate_entry_price(signal_candle, next_candle, config, variant=variant))
    stop = logic.clean_price(logic.calculate_stop_loss(signal_candle, direction, config, variant=variant, entry_price=entry))
    risk = logic.clean_price(entry - stop if direction == logic.TradeDirection.BUY else stop - entry)
    setting = logic.resolve_timeframe_setting(config.timeframe_settings, timeframe)
    tp_buffer = logic.tp_buffer_for(signal_candle, direction, stop, config, variant=variant)
    ignored, reason = False, None
    if config.reject_zero_or_negative_risk and risk <= 0:
        ignored, reason = True, "Risk is zero or negative -- invalid setup (check entry vs SL)."
    elif config.reject_zero_or_negative_risk and risk - tp_buffer <= 0:
        ignored, reason = True, logic.ACTUAL_BUFFER_NO_TARGET_REASON
    elif config.enable_risk_limit and risk > setting.max_sl_usd:
        ignored, reason = True, f"Risk (${risk:.2f}) exceeds max allowed SL (${setting.max_sl_usd}) for timeframe '{timeframe}'."
    if not ignored and config.enable_risk_limit:
        min_reason = logic.below_min_sl_reason(risk, setting, timeframe)
        if min_reason:
            ignored, reason = True, min_reason
    reward = (risk - tp_buffer) * setting.rr_multiple
    target = logic.clean_price(entry + reward if direction == logic.TradeDirection.BUY else entry - reward)
    return logic.TradeSignal(
        direction, signal_candle, next_candle, entry, stop, risk, setting.rr_multiple, target, timeframe,
        ignored=ignored, ignore_reason=reason,
        pattern_variant=variant,
        entry_rule=logic.coerce_entry_rule(config.entry_rule).value, tp_buffer=tp_buffer,
    )


def run_strategy(candles: List[logic.Candle], timeframe: str,
                 config: Optional[MarubozuConfig] = None) -> List[logic.TradeSignal]:
    config = config or MarubozuConfig()
    signals: List[logic.TradeSignal] = []
    for i in range(len(candles) - 1):
        direction = marubozu_direction(candles[i], config)
        if direction is not None and _context_passes(candles, i, direction, config):
            signals.append(_build_signal(candles[i], candles[i + 1], timeframe, direction, config))
    return signals
