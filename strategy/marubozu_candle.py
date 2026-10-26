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
    min_body_pct: float = 80.0  # Legacy preset field; detection now uses wick limits and price-unit body bounds.
    max_upper_wick_pct: float = 5.0
    max_lower_wick_pct: float = 5.0
    lookback_candles: int = 2
    require_buy_downtrend_context: bool = True
    require_sell_uptrend_context: bool = True
    enable_buy: bool = True
    enable_sell: bool = True
    buy_min_body: float = 0.0
    buy_max_body: float = 0.0
    sell_min_body: float = 0.0
    sell_max_body: float = 0.0
    buy_max_upper_wick_pct: Optional[float] = None
    buy_max_lower_wick_pct: Optional[float] = None
    sell_max_upper_wick_pct: Optional[float] = None
    sell_max_lower_wick_pct: Optional[float] = None
    buy_lookback_candles: Optional[int] = None
    sell_lookback_candles: Optional[int] = None
    buy_context_reference: str = "Prior close trend"
    sell_context_reference: str = "Prior close trend"
    buy_context_comparison: str = "At or above"
    sell_context_comparison: str = "At or below"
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


    def __post_init__(self):
        # Shared settings from older presets initialize both sides when new keys are absent.
        for side in ("buy", "sell"):
            for attr in ("max_upper_wick_pct", "max_lower_wick_pct", "lookback_candles"):
                if getattr(self, f"{side}_{attr}") is None:
                    setattr(self, f"{side}_{attr}", getattr(self, attr))


def describe_marubozu(config: MarubozuConfig) -> str:
    parts = []
    for side in ("buy", "sell"):
        cap = float(getattr(config, f"{side}_max_body") or 0)
        upper = getattr(config, f"{side}_max_upper_wick_pct")
        lower = getattr(config, f"{side}_max_lower_wick_pct")
        context_on = config.require_buy_downtrend_context if side == "buy" else config.require_sell_uptrend_context
        context = (f"{getattr(config, f'{side}_lookback_candles')} prior closes, "
                   f"{getattr(config, f'{side}_context_comparison').lower()} {getattr(config, f'{side}_context_reference')}"
                   if context_on else "off")
        parts.append(f"{side.upper()}: body ≥ {getattr(config, f'{side}_min_body'):g}, "
                     + (f"≤ {cap:g}" if cap else "uncapped")
                     + f" price units; wicks ≤ {upper:g}%/{lower:g}%; context {context}")
    return "Marubozu · " + " · ".join(parts)


def _context_passes(candles: List[logic.Candle], index: int, direction: logic.TradeDirection,
                    config: MarubozuConfig) -> bool:
    side = "buy" if direction == logic.TradeDirection.BUY else "sell"
    count = max(0, int(getattr(config, f"{side}_lookback_candles") or 0))
    required = config.require_buy_downtrend_context if side == "buy" else config.require_sell_uptrend_context
    if not required or count == 0:
        return True
    start = index - count
    if start < 0:
        return False
    prior = candles[start:index]  # C1 itself never belongs to the prior context.
    reference = getattr(config, f"{side}_context_reference")
    if reference == "Prior close trend":
        if side == "buy":
            return all(prior[i].close < prior[i-1].close for i in range(1, count))
        return all(prior[i].close > prior[i-1].close for i in range(1, count))
    signal = candles[index]
    anchors = {"C1 body midpoint": (signal.open + signal.close) / 2,
               "C1 high": signal.high, "C1 low": signal.low}
    if reference not in anchors:
        raise ValueError(f"Unknown Marubozu context reference: {reference}")
    anchor = anchors[reference]
    if getattr(config, f"{side}_context_comparison") == "At or above":
        return all(c.close >= anchor for c in prior)
    return all(c.close <= anchor for c in prior)


def marubozu_direction(candle: logic.Candle, config: MarubozuConfig) -> Optional[logic.TradeDirection]:
    if candle.range_ <= config.min_range or candle.body <= config.min_range:
        return None
    if candle.is_green and config.enable_buy:
        direction, side = logic.TradeDirection.BUY, "buy"
    elif candle.is_red and config.enable_sell:
        direction, side = logic.TradeDirection.SELL, "sell"
    else:
        return None
    minimum = max(0.0, float(getattr(config, f"{side}_min_body") or 0))
    maximum = max(0.0, float(getattr(config, f"{side}_max_body") or 0))
    if candle.body < minimum or (maximum and candle.body > maximum):
        return None
    upper_pct = candle.upper_wick / candle.range_ * 100.0
    lower_pct = candle.lower_wick / candle.range_ * 100.0
    if (upper_pct > float(getattr(config, f"{side}_max_upper_wick_pct"))
            or lower_pct > float(getattr(config, f"{side}_max_lower_wick_pct"))):
        return None
    return direction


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
        entry_rule=logic.entry_rule_for_variant(config, variant).value, tp_buffer=tp_buffer,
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
