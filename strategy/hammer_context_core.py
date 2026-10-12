"""
hammer_context_core.py (strategy/hammer_context_core.py)
=======================================================
Shared detection + signal builder for the "Hammer with candles" family.

Product patterns (separate strategies — do not merge rules):
  strategy/hammer_with_candles_logic.py      — market entry at rule price
  strategy/hammer_with_candles_35_logic.py   — pullback limit toward SL

This core has NO product label/type and does not coerce pullback %.
Each product module sets entry_pullback_pct before calling run_strategy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from . import hammer_context_custom as custom
from . import logic

def _clamp_pct(raw, default: float) -> float:
    try:
        pct = float(raw)
    except (TypeError, ValueError):
        return default
    if pct != pct:  # NaN
        return default
    return max(0.0, min(100.0, pct))


@dataclass
class HammerContextConfig:
    buy_hammer_ratios: logic.HammerRatioConfig = field(default_factory=logic.HammerRatioConfig)
    sell_hammer_ratios: logic.HammerRatioConfig = field(default_factory=logic.HammerRatioConfig)
    lookback_candles: int = 5
    enable_buy: bool = True
    enable_sell: bool = True
    # When False, that side matches on body % only (wick + signal color ignored);
    # direction uses the previous candle color (red→BUY, green→SELL).
    buy_require_wick: bool = True
    sell_require_wick: bool = True
    # Extra wick filter (off by default). Applies with the wick shape on or off.
    # BUY: lower wick ≥ this % of range; SELL: upper wick ≥ this % of range.
    buy_min_lower_wick_enabled: bool = False
    buy_min_lower_wick_pct: float = 35.0
    sell_min_upper_wick_enabled: bool = False
    sell_min_upper_wick_pct: float = 35.0
    # Context tab mode. "standard" = prior closes vs signal low/high (unchanged);
    # "custom" = per-side rules in hammer_context_custom.py.
    context_mode: str = custom.MODE_STANDARD
    buy_ctx_price_source: str = "close"
    buy_ctx_hammer_check: bool = True
    buy_ctx_chain: bool = False
    buy_ctx_max_violations: int = 0
    buy_ctx_last_k_strict: int = 0
    buy_ctx_min_net_move: float = 0.0
    sell_ctx_price_source: str = "close"
    sell_ctx_hammer_check: bool = True
    sell_ctx_chain: bool = False
    sell_ctx_max_violations: int = 0
    sell_ctx_last_k_strict: int = 0
    sell_ctx_min_net_move: float = 0.0
    # Wait for price to move this % of |entry−SL| toward the stop before entering.
    # BUY: entry drops; SELL: entry rises. 0 = enter at the normal entry rule price.
    entry_pullback_pct: float = 0.0

    # BUY — classic green hammer
    entry_rule: logic.EntryRule = logic.EntryRule.NEXT_CANDLE_OPEN
    entry_offset: float = 0.0
    sl_mode: logic.StopLossMode = logic.StopLossMode.CANDLE_EXTREME
    sl_fixed_distance: float = 5.0
    buffer_mode: logic.BufferMode = logic.BufferMode.PERCENT_OF_RANGE
    sl_buffer_pct: float = 5.0
    sl_buffer_flat: float = 0.0
    actual_buffer: bool = False

    # SELL — inverted red hammer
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
        try:
            self.lookback_candles = max(0, int(self.lookback_candles))
        except (TypeError, ValueError):
            self.lookback_candles = 5
        try:
            self.entry_pullback_pct = float(self.entry_pullback_pct or 0.0)
        except (TypeError, ValueError):
            self.entry_pullback_pct = 0.0
        if self.entry_pullback_pct < 0:
            self.entry_pullback_pct = 0.0
        if self.entry_pullback_pct > 100:
            self.entry_pullback_pct = 100.0
        self.buy_min_lower_wick_pct = _clamp_pct(self.buy_min_lower_wick_pct, 35.0)
        self.sell_min_upper_wick_pct = _clamp_pct(self.sell_min_upper_wick_pct, 35.0)
        custom.normalize(self)
        self.entry_rule = logic.coerce_entry_rule(self.entry_rule)
        self.inverted_entry_rule = logic.coerce_entry_rule(self.inverted_entry_rule)
        self.sl_mode = logic.coerce_stop_loss_mode(self.sl_mode)
        self.inverted_sl_mode = logic.coerce_stop_loss_mode(self.inverted_sl_mode)
        self.buffer_mode = logic.coerce_buffer_mode(self.buffer_mode)
        self.inverted_buffer_mode = logic.coerce_buffer_mode(self.inverted_buffer_mode)

    def to_buy_shape_config(self) -> logic.StrategyConfig:
        """Hammer shape check: classic only, green → BUY."""
        return logic.StrategyConfig(
            hammer_ratios=self.buy_hammer_ratios,
            hammer_wick_side=logic.WickSide.LOWER,
            classic_green=logic.TradeAction.BUY,
            classic_red=logic.TradeAction.NO,
            inverted_green=logic.TradeAction.NO,
            inverted_red=logic.TradeAction.NO,
            allow_doji_signals=False,
            min_range=self.min_range,
        )

    def to_sell_shape_config(self) -> logic.StrategyConfig:
        """Hammer shape check: inverted only, red → SELL."""
        return logic.StrategyConfig(
            hammer_ratios=self.sell_hammer_ratios,
            hammer_wick_side=logic.WickSide.UPPER,
            classic_green=logic.TradeAction.NO,
            classic_red=logic.TradeAction.NO,
            inverted_green=logic.TradeAction.NO,
            inverted_red=logic.TradeAction.SELL,
            allow_doji_signals=False,
            min_range=self.min_range,
        )

    def to_buy_trade_config(self) -> logic.StrategyConfig:
        cfg = self.to_buy_shape_config()
        cfg.entry_rule = self.entry_rule
        cfg.entry_offset = self.entry_offset
        cfg.sl_mode = self.sl_mode
        cfg.sl_fixed_distance = self.sl_fixed_distance
        cfg.buffer_mode = self.buffer_mode
        cfg.sl_buffer_pct = self.sl_buffer_pct
        cfg.sl_buffer_flat = self.sl_buffer_flat
        cfg.actual_buffer = self.actual_buffer
        cfg.timeframe_settings = dict(self.timeframe_settings)
        cfg.enable_risk_limit = self.enable_risk_limit
        cfg.reject_zero_or_negative_risk = self.reject_zero_or_negative_risk
        return cfg

    def to_sell_trade_config(self) -> logic.StrategyConfig:
        cfg = self.to_sell_shape_config()
        cfg.entry_rule = self.inverted_entry_rule
        cfg.entry_offset = self.inverted_entry_offset
        cfg.inverted_entry_rule = self.inverted_entry_rule
        cfg.inverted_entry_offset = self.inverted_entry_offset
        cfg.inverted_sl_mode = self.inverted_sl_mode
        cfg.inverted_sl_fixed_distance = self.inverted_sl_fixed_distance
        cfg.buffer_mode = self.inverted_buffer_mode
        cfg.inverted_buffer_mode = self.inverted_buffer_mode
        cfg.sl_buffer_pct = self.inverted_sl_buffer_pct
        cfg.sl_buffer_flat = self.inverted_sl_buffer_flat
        cfg.inverted_sl_buffer_pct = self.inverted_sl_buffer_pct
        cfg.inverted_sl_buffer_flat = self.inverted_sl_buffer_flat
        cfg.inverted_actual_buffer = self.inverted_actual_buffer
        cfg.timeframe_settings = dict(self.timeframe_settings)
        cfg.enable_risk_limit = self.enable_risk_limit
        cfg.reject_zero_or_negative_risk = self.reject_zero_or_negative_risk
        return cfg


def body_pct_of_candle(candle: logic.Candle, min_range: float = 1e-9) -> float:
    rng = candle.range_
    if rng <= min_range:
        return 0.0
    return (candle.body / rng) * 100.0


def body_only_max_pct(ratios: logic.HammerRatioConfig) -> float:
    """When wick is off, Body % is a hard cap (tolerance is not used)."""
    raw = getattr(ratios, "body_pct", 10.0)
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        cap = 10.0
    if cap != cap:  # NaN
        cap = 10.0
    return max(0.0, min(100.0, cap))


def body_only_ok(
    candle: logic.Candle,
    ratios: logic.HammerRatioConfig,
    min_range: float = 1e-9,
) -> Tuple[bool, str]:
    """Legal when body % of range is at most Body % (wick and signal color ignored)."""
    actual = body_pct_of_candle(candle, min_range)
    cap = body_only_max_pct(ratios)
    if actual > cap:
        return False, f"Body {actual:.1f}% above max {cap:g}%"
    return True, ""


def wick_pct_of_candle(candle: logic.Candle, side: str, min_range: float = 1e-9) -> float:
    """Lower (side='lower') or upper wick as % of the candle range."""
    rng = candle.range_
    if rng <= min_range:
        return 0.0
    wick = candle.lower_wick if side == "lower" else candle.upper_wick
    return (wick / rng) * 100.0


def min_wick_ok(config: HammerContextConfig, candle: logic.Candle, is_buy: bool) -> Tuple[bool, str]:
    """Optional extra filter: BUY lower wick / SELL upper wick at least the configured %."""
    if is_buy:
        if not config.buy_min_lower_wick_enabled:
            return True, ""
        need, side, name = config.buy_min_lower_wick_pct, "lower", "Lower"
    else:
        if not config.sell_min_upper_wick_enabled:
            return True, ""
        need, side, name = config.sell_min_upper_wick_pct, "upper", "Upper"
    actual = wick_pct_of_candle(candle, side, config.min_range)
    if actual < need:
        return False, f"{name} wick {actual:.1f}% below min {need:g}%"
    return True, ""


def previous_candle_direction(
    candles: List[logic.Candle],
    signal_index: int,
) -> Tuple[Optional[logic.TradeDirection], str]:
    """
    Wick-off direction: previous candle RED → BUY, GREEN → SELL.
    Signal candle color is ignored.
    """
    if signal_index < 1:
        return None, "Need previous candle for direction (wick off)"
    prev = candles[signal_index - 1]
    if prev.is_red:
        return logic.TradeDirection.BUY, ""
    if prev.is_green:
        return logic.TradeDirection.SELL, ""
    return None, "Previous candle has no color (doji) — wick-off needs red→BUY or green→SELL"


def describe_hammer_context_rules(config: HammerContextConfig) -> str:
    """Human-readable rules for Hammer with candles pattern."""
    n = config.lookback_candles
    if n <= 0:
        buy_ctx = "no prior-candle context (lookback=0)"
        sell_ctx = "no prior-candle context (lookback=0)"
    else:
        buy_ctx = (
            f"lookback={n}: each of the {n} prior close(s) must stay "
            f">= signal low"
        )
        sell_ctx = (
            f"lookback={n}: each of the {n} prior close(s) must stay "
            f"<= signal high"
        )
    if custom.is_custom(config):
        buy_ctx = custom.describe_side(config, True)
        sell_ctx = custom.describe_side(config, False)
    parts = []
    if config.enable_buy:
        if config.buy_require_wick:
            buy_shape = "classic green hammer"
        else:
            buy_hi = body_only_max_pct(config.buy_hammer_ratios)
            buy_shape = (
                f"body ≤ {buy_hi:g}% (signal color ignored; prev red → BUY; "
                f"wick upper/lower ignored)"
            )
        if config.buy_min_lower_wick_enabled:
            buy_shape += f" + lower wick ≥ {config.buy_min_lower_wick_pct:g}% of range"
        parts.append(f"BUY: {buy_shape} + {buy_ctx}")
    if config.enable_sell:
        if config.sell_require_wick:
            sell_shape = "inverted red hammer"
        else:
            sell_hi = body_only_max_pct(config.sell_hammer_ratios)
            sell_shape = (
                f"body ≤ {sell_hi:g}% (signal color ignored; prev green → SELL; "
                f"wick upper/lower ignored)"
            )
        if config.sell_min_upper_wick_enabled:
            sell_shape += f" + upper wick ≥ {config.sell_min_upper_wick_pct:g}% of range"
        parts.append(f"SELL: {sell_shape} + {sell_ctx}")
    note = " | ".join(parts) if parts else "Both BUY and SELL setups disabled"
    if (config.enable_buy and not config.buy_require_wick) or (
        config.enable_sell and not config.sell_require_wick
    ):
        if (
            config.sl_mode == logic.StopLossMode.CANDLE_EXTREME
            and config.inverted_sl_mode == logic.StopLossMode.CANDLE_EXTREME
        ):
            note += " | SL still at candle low (BUY) / high (SELL) — long wicks still set stop distance"
    return note


def _sl_mode_label(mode: logic.StopLossMode, fixed: float, buf: logic.BufferMode) -> str:
    if mode == logic.StopLossMode.FIXED_FROM_ENTRY:
        return f"fixed ${fixed:g} from entry"
    return buf.value


def describe_hammer_context_entry_exit(config: HammerContextConfig) -> str:
    c_rule = logic.coerce_entry_rule(config.entry_rule)
    s_rule = logic.coerce_entry_rule(config.inverted_entry_rule)
    pull = float(getattr(config, "entry_pullback_pct", 0.0) or 0.0)
    pull_note = ""
    if pull > 0:
        pull_note = (
            f" | Pullback entry {pull:g}% of SL distance toward stop "
            "(BUY waits for a drop; SELL waits for a rise); "
            "TP still from signal entry × RR (pullback does not move target)"
        )
    return (
        f"BUY entry={c_rule.value} offset=${config.entry_offset:g} "
        f"SL={_sl_mode_label(config.sl_mode, config.sl_fixed_distance, config.buffer_mode)} | "
        f"SELL entry={s_rule.value} offset=${config.inverted_entry_offset:g} "
        f"SL={_sl_mode_label(config.inverted_sl_mode, config.inverted_sl_fixed_distance, config.inverted_buffer_mode)}"
        f"{pull_note}"
    )


def pullback_entry_price(
    direction: logic.TradeDirection,
    base_entry: float,
    stop_loss: float,
    pullback_pct: float,
) -> Tuple[float, float]:
    """
    Move entry toward SL by pullback_pct of |base_entry − stop_loss|.

    BUY example: entry 4010, SL 4000, 35% → wait at 4006.5 (drop 3.5).
    SELL example: entry 4000, SL 4010, 35% → wait at 4003.5 (rise 3.5).

    Returns (adjusted_entry, raw_sl_distance). raw_sl_distance is |base−SL| before pullback.
    """
    try:
        pct = float(pullback_pct or 0.0)
    except (TypeError, ValueError):
        pct = 0.0
    if pct <= 0:
        dist = abs(float(base_entry) - float(stop_loss))
        return float(base_entry), dist
    pct = min(100.0, pct)
    base = float(base_entry)
    sl = float(stop_loss)
    dist = abs(base - sl)
    shift = dist * (pct / 100.0)
    if direction == logic.TradeDirection.BUY:
        # Toward lower SL
        return base - shift, dist
    # SELL — toward higher SL
    return base + shift, dist


def find_limit_fill_index(
    direction: logic.TradeDirection,
    limit_price: float,
    stop_loss: float,
    highs,
    lows,
    opens,
    start_idx: int,
    max_bars: int,
    target: Optional[float] = None,
) -> Optional[int]:
    """
    First bar at/after start_idx where a limit at limit_price would fill.
    Returns None if the path is abandoned (never touched before max_bars).
    With ``target`` set, the pending limit is cancelled (None) on the first bar
    that trades the target without filling the limit — the move already ran to
    TP, so a later pullback fill would be a new, unrelated trade. A bar that
    opens at/through the target cancels before any fill on that bar (the open
    is its first price).
    Same-bar SL after fill is left to the exit resolver.
    """
    n = len(highs)
    end = min(start_idx + max(1, int(max_bars)), n)
    is_buy = direction == logic.TradeDirection.BUY
    tgt = None if target is None else float(target)
    for i in range(start_idx, end):
        o = float(opens[i])
        h = float(highs[i])
        l = float(lows[i])
        if is_buy:
            # Gap through stop without trading the limit zone
            if o <= stop_loss and o < limit_price:
                return None
            if tgt is not None and o >= tgt:
                return None
            if o <= limit_price:
                return i
            if l <= limit_price:
                return i
            if tgt is not None and h >= tgt:
                return None
        else:
            if o >= stop_loss and o > limit_price:
                return None
            if tgt is not None and o <= tgt:
                return None
            if o >= limit_price:
                return i
            if h >= limit_price:
                return i
            if tgt is not None and l <= tgt:
                return None
    return None


def prior_closes_ok_for_buy(
    candles: List[logic.Candle],
    signal_index: int,
    lookback: int,
) -> Tuple[bool, str]:
    """Every prior candle close must be >= hammer low (not below hammer low)."""
    signal = candles[signal_index]
    start = signal_index - lookback
    for j in range(start, signal_index):
        prev = candles[j]
        if prev.close < signal.low:
            return False, (
                f"Context fail BUY: bar {j} close {prev.close:.2f} "
                f"below hammer low {signal.low:.2f}"
            )
    return True, ""


def prior_closes_ok_for_sell(
    candles: List[logic.Candle],
    signal_index: int,
    lookback: int,
) -> Tuple[bool, str]:
    """Every prior candle close must be <= hammer high (not above hammer high)."""
    signal = candles[signal_index]
    start = signal_index - lookback
    for j in range(start, signal_index):
        prev = candles[j]
        if prev.close > signal.high:
            return False, (
                f"Context fail SELL: bar {j} close {prev.close:.2f} "
                f"above hammer high {signal.high:.2f}"
            )
    return True, ""


def detect_buy_setup(
    candles: List[logic.Candle],
    signal_index: int,
    config: HammerContextConfig,
) -> Optional[str]:
    """Returns None if valid BUY context+shape; otherwise ignore reason."""
    if not config.enable_buy:
        return "BUY setup disabled"
    lookback = config.lookback_candles
    if signal_index < lookback:
        return f"Need {lookback} candles before signal bar"
    signal = candles[signal_index]
    if not config.buy_require_wick:
        direction, dir_msg = previous_candle_direction(candles, signal_index)
        if direction != logic.TradeDirection.BUY:
            return dir_msg or "Previous candle is not red (wick-off BUY needs prev red)"
        ok_body, msg = body_only_ok(
            signal, config.buy_hammer_ratios, config.min_range,
        )
        if not ok_body:
            return msg
    else:
        hr = logic.check_hammer(signal, config.to_buy_shape_config())
        if hr.direction != logic.TradeDirection.BUY:
            return "Not a classic green hammer"
        if hr.hammer_variant != logic.HammerVariant.CLASSIC:
            return "Not classic hammer shape"
    ok, msg = min_wick_ok(config, signal, is_buy=True)
    if not ok:
        return msg
    if custom.is_custom(config):
        ok, msg = custom.check(candles, signal_index, config, is_buy=True)
    else:
        ok, msg = prior_closes_ok_for_buy(candles, signal_index, lookback)
    if not ok:
        return msg
    return None


def detect_sell_setup(
    candles: List[logic.Candle],
    signal_index: int,
    config: HammerContextConfig,
) -> Optional[str]:
    if not config.enable_sell:
        return "SELL setup disabled"
    lookback = config.lookback_candles
    if signal_index < lookback:
        return f"Need {lookback} candles before signal bar"
    signal = candles[signal_index]
    if not config.sell_require_wick:
        direction, dir_msg = previous_candle_direction(candles, signal_index)
        if direction != logic.TradeDirection.SELL:
            return dir_msg or "Previous candle is not green (wick-off SELL needs prev green)"
        ok_body, msg = body_only_ok(
            signal, config.sell_hammer_ratios, config.min_range,
        )
        if not ok_body:
            return msg
    else:
        hr = logic.check_hammer(signal, config.to_sell_shape_config())
        if hr.direction != logic.TradeDirection.SELL:
            return "Not an inverted red hammer"
        if hr.hammer_variant != logic.HammerVariant.INVERTED:
            return "Not inverted hammer shape"
    ok, msg = min_wick_ok(config, signal, is_buy=False)
    if not ok:
        return msg
    if custom.is_custom(config):
        ok, msg = custom.check(candles, signal_index, config, is_buy=False)
    else:
        ok, msg = prior_closes_ok_for_sell(candles, signal_index, lookback)
    if not ok:
        return msg
    return None


def build_context_signal(
    direction: logic.TradeDirection,
    signal_candle: logic.Candle,
    next_candle: logic.Candle,
    timeframe: str,
    config: HammerContextConfig,
) -> Optional[logic.TradeSignal]:
    tf_setting = logic.resolve_timeframe_setting(config.timeframe_settings, timeframe)
    is_buy = direction == logic.TradeDirection.BUY
    trade_cfg = config.to_buy_trade_config() if is_buy else config.to_sell_trade_config()
    variant = logic.HammerVariant.CLASSIC if is_buy else logic.HammerVariant.INVERTED
    wick_required = config.buy_require_wick if is_buy else config.sell_require_wick
    stored_variant = variant.value if wick_required else "BODY_ONLY"

    base_entry = logic.clean_price(logic.calculate_entry_price(
        signal_candle, next_candle, trade_cfg, variant,
    ))
    stop_loss = logic.clean_price(logic.calculate_stop_loss(
        signal_candle, direction, trade_cfg, variant, entry_price=base_entry,
    ))

    # RR / target always use the signal entry vs SL (pullback must not move TP).
    # Example: base 4010, SL 4000, RR 2 → target 4030 even if fill is 4006.5.
    if direction == logic.TradeDirection.BUY:
        signal_risk = logic.clean_price(base_entry - stop_loss)
    else:
        signal_risk = logic.clean_price(stop_loss - base_entry)
    tp_buffer = logic.tp_buffer_for(signal_candle, direction, stop_loss, trade_cfg, variant)

    pullback_pct = float(getattr(config, "entry_pullback_pct", 0.0) or 0.0)
    await_limit = False
    entry_price = base_entry
    if pullback_pct > 0:
        entry_price, _raw_dist = pullback_entry_price(
            direction, base_entry, stop_loss, pullback_pct,
        )
        entry_price = logic.clean_price(entry_price)
        await_limit = True

    if direction == logic.TradeDirection.BUY:
        fill_risk = logic.clean_price(entry_price - stop_loss)
    else:
        fill_risk = logic.clean_price(stop_loss - entry_price)

    # Max SL / zero-risk use the price the trade actually enters at (the pullback
    # limit when await_limit) — that is the real SL distance the trade carries.
    ignored = False
    ignore_reason = None
    if config.reject_zero_or_negative_risk and (signal_risk <= 0 or fill_risk <= 0):
        ignored = True
        ignore_reason = "Risk is zero or negative — check entry vs SL."
    elif config.reject_zero_or_negative_risk and signal_risk - tp_buffer <= 0:
        ignored = True
        ignore_reason = logic.ACTUAL_BUFFER_NO_TARGET_REASON
    elif config.enable_risk_limit and fill_risk > tf_setting.max_sl_usd:
        ignored = True
        ignore_reason = (
            f"Risk (${fill_risk:.2f}) exceeds max SL (${tf_setting.max_sl_usd}) for '{timeframe}' "
            f"(max SL is price distance, not lot P&L)."
        )
    if not ignored and config.enable_risk_limit:
        min_reason = logic.below_min_sl_reason(fill_risk, tf_setting, timeframe)
        if min_reason:
            ignored, ignore_reason = True, min_reason

    reward = (signal_risk - tp_buffer) * tf_setting.rr_multiple
    if direction == logic.TradeDirection.BUY:
        target = logic.clean_price(base_entry + reward)
    else:
        target = logic.clean_price(base_entry - reward)

    return logic.TradeSignal(
        direction=direction,
        hammer_candle=signal_candle,
        entry_candle=next_candle,
        entry_price=entry_price,
        stop_loss=stop_loss,
        risk=fill_risk if fill_risk > 0 else signal_risk,
        rr_multiple=tf_setting.rr_multiple,
        target=target,
        timeframe=timeframe,
        ignored=ignored,
        ignore_reason=ignore_reason,
        pattern_variant=stored_variant,
        await_limit_fill=await_limit,
        signal_entry_price=float(base_entry) if await_limit else None,
        entry_pullback_pct=float(pullback_pct) if await_limit else None,
        entry_rule=logic.entry_rule_for_variant(trade_cfg, variant).value,
        tp_buffer=tp_buffer,
    )


def run_strategy(
    candles: List[logic.Candle],
    timeframe: str,
    config: Optional[HammerContextConfig] = None,
) -> List[logic.TradeSignal]:
    if config is None:
        config = HammerContextConfig()

    lookback = config.lookback_candles
    custom_mode = custom.is_custom(config)
    signals: List[logic.TradeSignal] = []
    min_index = lookback
    max_index = len(candles) - 2  # need entry bar after signal

    for i in range(min_index, max_index + 1):
        signal_candle = candles[i]
        next_candle = candles[i + 1]

        buy_fail = detect_buy_setup(candles, i, config)
        if buy_fail is None:
            sig = build_context_signal(
                logic.TradeDirection.BUY,
                signal_candle,
                next_candle,
                timeframe,
                config,
            )
            if sig is not None:
                signals.append(sig)
            continue

        sell_fail = detect_sell_setup(candles, i, config)
        if sell_fail is None:
            sig = build_context_signal(
                logic.TradeDirection.SELL,
                signal_candle,
                next_candle,
                timeframe,
                config,
            )
            if sig is not None:
                signals.append(sig)
            continue

        # Standard records nothing here. Custom lists bars whose shape passed but whose
        # context failed, so ignored_signals shows the Custom numbers.
        if custom_mode:
            for direction, fail in ((logic.TradeDirection.BUY, buy_fail), (logic.TradeDirection.SELL, sell_fail)):
                if fail and fail.startswith(custom.REASON_PREFIX):
                    sig = build_context_signal(direction, signal_candle, next_candle, timeframe, config)
                    if sig is not None:
                        sig.ignored = True
                        sig.ignore_reason = fail
                        signals.append(sig)
                    break

    return signals
