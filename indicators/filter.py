"""
Apply indicator-based filters to logic.py TradeSignal objects after pattern detection.

Dashboard copy of these rules: indicators/registry.py → filter_rules on each entry.
Edit behavior here (_supertrend_passes, _vwap_passes, _rolling_vwap_passes, _rsi_passes, _macd_passes,
_adx_passes);
keep registry text in sync.
"""

from datetime import datetime
from typing import Dict, List, Optional, Tuple

import numpy as np
import polars as pl

import logic
from indicators.adx import (
    DI_AGAINST, DI_WITH, DEFAULT_MAX_ADX, DEFAULT_MIN_ADX, coerce_adx_level, coerce_adx_period, coerce_di_rule,
    compute_adx,
)
from indicators.config import ADXConfig, IndicatorCombineMode, IndicatorStackConfig, MACDConfig
from indicators.macd import (
    DEFAULT_FAST, DEFAULT_SIGNAL, DEFAULT_SLOW, RULE_BOTH, RULE_CHOICES, RULE_CROSS, RULE_SIGNAL, RULE_ZERO,
    coerce_choice, coerce_cross_bars, coerce_macd_period, compute_macd,
)
from indicators.rolling_vwap import coerce_rolling_period, compute_rolling_vwap
from indicators.rsi import coerce_rsi_level, coerce_rsi_period, compute_rsi
from indicators.supertrend import compute_supertrend
from indicators.vwap import compute_vwap
from indicators.stochastic import compute_stochastic, stochastic_passes
from indicators import EMA as ema_ind


def _ts_lookup_keys(ts) -> List[object]:
    """Multiple keys for the same bar time (Polars vs MT5 datetime types)."""
    if ts is None:
        return [("none",)]
    keys: List[object] = [ts]
    if isinstance(ts, datetime):
        keys.append(("epoch", int(ts.timestamp())))
        keys.append(("iso", ts.replace(microsecond=0).isoformat()))
    elif hasattr(ts, "timestamp") and callable(ts.timestamp):
        try:
            keys.append(("epoch", int(ts.timestamp())))
        except (TypeError, ValueError, OSError):
            pass
    keys.append(("str", str(ts)))
    return keys


def _build_timestamp_index(timestamps: List) -> Dict[object, int]:
    idx_map: Dict[object, int] = {}
    for i, t in enumerate(timestamps):
        for key in _ts_lookup_keys(t):
            idx_map.setdefault(key, i)
    return idx_map


def _index_for_timestamp(timestamps: List, ts, idx_map: Optional[Dict[object, int]] = None) -> Optional[int]:
    if idx_map is None:
        idx_map = _build_timestamp_index(timestamps)
    for key in _ts_lookup_keys(ts):
        if key in idx_map:
            return idx_map[key]
    try:
        return timestamps.index(ts)
    except ValueError:
        return None


def _build_series(df: pl.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List]:
    high = df["high"].to_numpy()
    low = df["low"].to_numpy()
    close = df["close"].to_numpy()
    vol = df["volume"].to_numpy() if "volume" in df.columns else None
    ts = df["datetime"].to_list()
    return high, low, close, vol, ts


def _compute_indicator_arrays(
    df: pl.DataFrame,
    stack: IndicatorStackConfig,
) -> Tuple[
    np.ndarray, np.ndarray, np.ndarray, Optional[np.ndarray], List,
    np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray,
]:
    high, low, close, vol, timestamps = _build_series(df)
    n = len(close)
    if stack.supertrend.enabled:
        st_line, st_dir = compute_supertrend(
            high, low, close,
            atr_period=stack.supertrend.atr_period,
            multiplier=stack.supertrend.multiplier,
        )
    else:
        st_line = np.full(n, np.nan)
        st_dir = np.zeros(n, dtype=np.int8)
    if stack.vwap.enabled:
        vwap = compute_vwap(high, low, close, vol, timestamps=timestamps)
    else:
        vwap = np.full(n, np.nan)
    if stack.rolling_vwap.enabled:
        rolling_vwap = compute_rolling_vwap(
            high, low, close, vol,
            period=coerce_rolling_period(stack.rolling_vwap.period),
        )
    else:
        rolling_vwap = np.full(n, np.nan)
    if stack.rsi.enabled:
        rsi = compute_rsi(close, period=coerce_rsi_period(stack.rsi.period))
    else:
        rsi = np.full(n, np.nan)
    return high, low, close, vol, timestamps, st_line, st_dir, vwap, rolling_vwap, rsi


def _compute_ema_arrays(df, stack):
    if not stack.ema.enabled:
        return None
    return ema_ind.compute_ema_arrays(df, stack.ema)


def _compute_stochastic_arrays(df, stack):
    cfg = stack.stochastic
    if not cfg.enabled:
        return None
    return compute_stochastic(df["high"].to_numpy(), df["low"].to_numpy(),
                              df["close"].to_numpy(), cfg.k_period, cfg.smooth_k, cfg.d_period)


MacdArrays = Tuple[np.ndarray, np.ndarray]


def _compute_macd_arrays(df: pl.DataFrame, stack: IndicatorStackConfig) -> Optional[MacdArrays]:
    """(MACD line, signal line) when MACD is added, else None."""
    cfg = stack.macd
    if not cfg.enabled:
        return None
    line, sig, _hist = compute_macd(
        df["close"].to_numpy(), cfg.fast_period, cfg.slow_period, cfg.signal_period, cfg.source,
    )
    return line, sig


AdxArrays = Tuple[np.ndarray, np.ndarray, np.ndarray]


def _compute_adx_arrays(df: pl.DataFrame, stack: IndicatorStackConfig) -> Optional[AdxArrays]:
    """(ADX, +DI, −DI) when ADX is added, else None."""
    cfg = getattr(stack, "adx", None)
    if cfg is None or not cfg.enabled:
        return None
    return compute_adx(df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy(), cfg.period)


def _supertrend_passes(
    direction: logic.TradeDirection,
    close: float,
    st_line: float,
    st_dir: int,
) -> Tuple[bool, str]:
    """
    Direction-based rule, applied to EVERY trade (classic, inverted, doji):
      BUY  -> SuperTrend must be bullish (green) AND close above the line.
      SELL -> SuperTrend must be bearish (red)  AND close below the line.
    A SELL while SuperTrend is green is always rejected.
    """
    if np.isnan(st_line):
        return False, (
            "SuperTrend filter: not enough history to compute SuperTrend on this bar "
            "(increase live history bars or backtest data length)."
        )

    if st_dir not in (1, -1):
        return False, (
            f"SuperTrend filter: trend direction not ready (internal state={st_dir})."
        )

    if direction == logic.TradeDirection.BUY:
        if st_dir != 1:
            return False, (
                f"SuperTrend filter: BUY requires bullish (green) SuperTrend — computed state is "
                f"bearish here (line={st_line:.2f}, close={close:.2f})."
            )
        if close <= st_line:
            return False, (
                f"SuperTrend filter: BUY requires close above the SuperTrend line "
                f"(line={st_line:.2f}, close={close:.2f})."
            )
        return True, ""

    if direction == logic.TradeDirection.SELL:
        if st_dir != -1:
            return False, (
                f"SuperTrend filter: SELL requires bearish (red) SuperTrend — computed state is "
                f"bullish here (line={st_line:.2f}, close={close:.2f})."
            )
        if close >= st_line:
            return False, (
                f"SuperTrend filter: SELL requires close below the SuperTrend line "
                f"(line={st_line:.2f}, close={close:.2f})."
            )
        return True, ""

    return True, ""


def _vwap_like_passes(
    direction: logic.TradeDirection,
    close: float,
    line: float,
    label: str,
) -> Tuple[bool, str]:
    """
    Direction-based rule, applied to EVERY trade:
      BUY  -> close must be above the line.
      SELL -> close must be below the line.
    """
    if np.isnan(line):
        return False, f"{label} filter: value not available on this bar (warmup or missing data)."

    if direction == logic.TradeDirection.BUY and close <= line:
        return False, (
            f"{label} filter: BUY requires close above {label} "
            f"({label}={line:.2f}, close={close:.2f})."
        )
    if direction == logic.TradeDirection.SELL and close >= line:
        return False, (
            f"{label} filter: SELL requires close below {label} "
            f"({label}={line:.2f}, close={close:.2f})."
        )
    return True, ""


def _vwap_passes(direction: logic.TradeDirection, close: float, vwap: float) -> Tuple[bool, str]:
    return _vwap_like_passes(direction, close, vwap, "VWAP")


def _rolling_vwap_passes(
    direction: logic.TradeDirection, close: float, rolling_vwap: float,
) -> Tuple[bool, str]:
    return _vwap_like_passes(direction, close, rolling_vwap, "Rolling VWAP")


def _rsi_passes(
    direction: logic.TradeDirection,
    rsi: float,
    buy_above: float,
    sell_below: float,
) -> Tuple[bool, str]:
    """
    BUY  -> RSI must be strictly above buy_above.
    SELL -> RSI must be strictly below sell_below.
    Levels are independent (e.g. buy > 50 and sell < 60).
    """
    if np.isnan(rsi):
        return False, (
            "RSI filter: not enough history to compute RSI on this bar "
            "(increase live history bars or backtest data length)."
        )
    buy_lv = coerce_rsi_level(buy_above, 50.0)
    sell_lv = coerce_rsi_level(sell_below, 60.0)
    if direction == logic.TradeDirection.BUY and rsi <= buy_lv:
        return False, (
            f"RSI filter: BUY requires RSI above {buy_lv:g} "
            f"(RSI={rsi:.2f})."
        )
    if direction == logic.TradeDirection.SELL and rsi >= sell_lv:
        return False, (
            f"RSI filter: SELL requires RSI below {sell_lv:g} "
            f"(RSI={rsi:.2f})."
        )
    return True, ""


def _macd_label(cfg: MACDConfig) -> str:
    return (f"MACD({coerce_macd_period(cfg.fast_period, DEFAULT_FAST)},"
            f"{coerce_macd_period(cfg.slow_period, DEFAULT_SLOW)},"
            f"{coerce_macd_period(cfg.signal_period, DEFAULT_SIGNAL)})")


def _macd_passes(
    direction: logic.TradeDirection,
    idx: int,
    line: np.ndarray,
    sig: np.ndarray,
    cfg: MACDConfig,
) -> Tuple[bool, str]:
    """
    Rule chosen in the dashboard (cfg.rule):
      line vs signal  -> BUY: MACD > signal;  SELL: MACD < signal.
      line vs zero    -> BUY: MACD > 0;       SELL: MACD < 0.
      signal AND zero -> both.
      crossed recently-> BUY: MACD crossed above signal within the last N bars and is still above;
                         SELL: mirror.
    """
    label = _macd_label(cfg)
    if coerce_macd_period(cfg.fast_period, DEFAULT_FAST) >= coerce_macd_period(cfg.slow_period, DEFAULT_SLOW):
        return False, f"{label} filter: fast period must be smaller than slow period."
    m, s = float(line[idx]), float(sig[idx])
    if np.isnan(m) or np.isnan(s):
        return False, (
            f"{label} filter: not enough history to compute MACD on this bar "
            "(increase live history bars or backtest data length)."
        )
    rule = coerce_choice(cfg.rule, RULE_CHOICES, RULE_SIGNAL)
    buy = direction == logic.TradeDirection.BUY
    sell = direction == logic.TradeDirection.SELL
    values = f"(MACD={m:.4f}, signal={s:.4f})"

    if rule in (RULE_SIGNAL, RULE_BOTH, RULE_CROSS):
        if buy and m <= s:
            return False, f"{label} filter: BUY requires MACD above the signal line {values}."
        if sell and m >= s:
            return False, f"{label} filter: SELL requires MACD below the signal line {values}."
    if rule in (RULE_ZERO, RULE_BOTH):
        if buy and m <= 0.0:
            return False, f"{label} filter: BUY requires MACD above zero {values}."
        if sell and m >= 0.0:
            return False, f"{label} filter: SELL requires MACD below zero {values}."
    if rule == RULE_CROSS and (buy or sell):
        bars = coerce_cross_bars(cfg.cross_within_bars)
        for j in range(idx, max(idx - bars, 0), -1):
            pm, ps, cm, cs = line[j - 1], sig[j - 1], line[j], sig[j]
            if np.isnan(pm) or np.isnan(ps):
                break
            if (buy and pm <= ps and cm > cs) or (sell and pm >= ps and cm < cs):
                return True, ""
        side = "above" if buy else "below"
        return False, (
            f"{label} filter: {'BUY' if buy else 'SELL'} requires MACD to have crossed {side} the "
            f"signal line within the last {bars} candle(s) {values}."
        )
    return True, ""


def _adx_passes(
    direction: logic.TradeDirection,
    adx: float,
    plus_di: float,
    minus_di: float,
    cfg: ADXConfig,
) -> Tuple[bool, str]:
    """
    Min ADX (0 = off): ADX >= min.   Max ADX (0 = off): ADX <= max.
    DI rule  with the trade    -> BUY: +DI > −DI;  SELL: −DI > +DI.
             against the trade -> BUY: −DI > +DI;  SELL: +DI > −DI.
    """
    label = f"ADX({coerce_adx_period(cfg.period)})"
    lo = coerce_adx_level(cfg.min_adx, DEFAULT_MIN_ADX)
    hi = coerce_adx_level(cfg.max_adx, DEFAULT_MAX_ADX)
    if lo > 0 and hi > 0 and lo > hi:
        return False, f"{label} filter: Min ADX ({lo:g}) must not be above Max ADX ({hi:g})."
    if np.isnan(adx) or np.isnan(plus_di) or np.isnan(minus_di):
        return False, (
            f"{label} filter: not enough history to compute ADX on this bar "
            "(increase live history bars or backtest data length)."
        )
    values = f"(ADX={adx:.2f}, +DI={plus_di:.2f}, −DI={minus_di:.2f})"
    if lo > 0 and adx < lo:
        return False, f"{label} filter: needs ADX at or above {lo:g} — trend too weak {values}."
    if hi > 0 and adx > hi:
        return False, f"{label} filter: needs ADX at or below {hi:g} — trend too strong {values}."
    rule = coerce_di_rule(cfg.di_rule)
    buy = direction == logic.TradeDirection.BUY
    sell = direction == logic.TradeDirection.SELL
    if rule == DI_WITH:
        if buy and not plus_di > minus_di:
            return False, f"{label} filter: BUY needs +DI above −DI (trend with the trade) {values}."
        if sell and not minus_di > plus_di:
            return False, f"{label} filter: SELL needs −DI above +DI (trend with the trade) {values}."
    elif rule == DI_AGAINST:
        if buy and not minus_di > plus_di:
            return False, f"{label} filter: BUY needs −DI above +DI (reversal after a fall) {values}."
        if sell and not plus_di > minus_di:
            return False, f"{label} filter: SELL needs +DI above −DI (reversal after a rise) {values}."
    return True, ""


def _indicator_checks_at_index(
    direction: logic.TradeDirection,
    idx: int,
    close: np.ndarray,
    st_line: np.ndarray,
    st_dir: np.ndarray,
    vwap: np.ndarray,
    rolling_vwap: np.ndarray,
    rsi: np.ndarray,
    stack: IndicatorStackConfig,
    macd: Optional[MacdArrays] = None,
    adx: Optional[AdxArrays] = None,
    stochastic=None,
    ema=None,
) -> List[Tuple[bool, str]]:
    checks: List[Tuple[bool, str]] = []
    if idx < 0 or idx >= len(close):
        return [(False, f"Indicator filter: bar index {idx} out of range.")]

    c = float(close[idx])

    if stack.supertrend.enabled and stack.supertrend.apply_trade_filter:
        ok, reason = _supertrend_passes(
            direction, c, float(st_line[idx]), int(st_dir[idx]),
        )
        checks.append((ok, reason))

    if stack.vwap.enabled and stack.vwap.apply_trade_filter:
        ok, reason = _vwap_passes(direction, c, float(vwap[idx]))
        checks.append((ok, reason))

    if stack.rolling_vwap.enabled and stack.rolling_vwap.apply_trade_filter:
        ok, reason = _rolling_vwap_passes(direction, c, float(rolling_vwap[idx]))
        checks.append((ok, reason))

    if stack.rsi.enabled and stack.rsi.apply_trade_filter:
        ok, reason = _rsi_passes(
            direction,
            float(rsi[idx]),
            stack.rsi.buy_above,
            stack.rsi.sell_below,
        )
        checks.append((ok, reason))

    if stack.macd.enabled and stack.macd.apply_trade_filter:
        if macd is None:
            checks.append((False, "MACD filter: values were not computed — trade rejected for safety."))
        else:
            checks.append(_macd_passes(direction, idx, macd[0], macd[1], stack.macd))

    adx_cfg = getattr(stack, "adx", None)
    if adx_cfg is not None and adx_cfg.enabled and adx_cfg.apply_trade_filter:
        if adx is None:
            checks.append((False, "ADX filter: values were not computed — trade rejected for safety."))
        else:
            checks.append(_adx_passes(
                direction, float(adx[0][idx]), float(adx[1][idx]), float(adx[2][idx]), adx_cfg,
            ))

    cfg = stack.stochastic
    if cfg.enabled and cfg.apply_trade_filter:
        checks.append(stochastic_passes(direction, idx, *stochastic, cfg) if stochastic is not None else
                      (False, "Stochastic filter: values were not computed."))
    cfg = stack.ema
    if cfg.enabled and cfg.apply_trade_filter:
        checks.append(ema_ind.ema_passes(direction, idx, close, *ema, cfg) if ema is not None else
                      (False, "EMA filter: values were not computed."))
    return checks


def _combine_checks(stack: IndicatorStackConfig, checks: List[Tuple[bool, str]]) -> Tuple[bool, str]:
    if not checks:
        return True, ""
    if stack.combine_mode == IndicatorCombineMode.ALL:
        failed = [(ok, r) for ok, r in checks if not ok]
        if failed:
            return False, failed[0][1]
        return True, ""
    if any(ok for ok, _ in checks):
        return True, ""
    return False, checks[0][1] or "Indicator filter rejected trade."


def verify_signal_passes_indicators_at_bar(
    df: pl.DataFrame,
    bar_index: int,
    direction: logic.TradeDirection,
    stack: IndicatorStackConfig,
) -> Tuple[bool, str]:
    """
    Fail-closed gate: same rules as apply_indicator_filters on one bar index.
    Used by live trading before sending orders.
    """
    if not stack.enabled_indicator_ids():
        return True, ""

    _, _, close, _, _, st_line, st_dir, vwap, rolling_vwap, rsi = _compute_indicator_arrays(df, stack)
    checks = _indicator_checks_at_index(
        direction, bar_index, close, st_line, st_dir, vwap, rolling_vwap, rsi, stack,
        macd=_compute_macd_arrays(df, stack), adx=_compute_adx_arrays(df, stack),
        stochastic=_compute_stochastic_arrays(df, stack), ema=_compute_ema_arrays(df, stack),
    )
    ok, reason = _combine_checks(stack, checks)
    return ok, reason


def _mark_ignored(sig: logic.TradeSignal, reason: str) -> logic.TradeSignal:
    return logic.TradeSignal(
        direction=sig.direction,
        hammer_candle=sig.hammer_candle,
        entry_candle=sig.entry_candle,
        entry_price=sig.entry_price,
        stop_loss=sig.stop_loss,
        risk=sig.risk,
        rr_multiple=sig.rr_multiple,
        target=sig.target,
        timeframe=sig.timeframe,
        ignored=True,
        ignore_reason=reason,
        pattern_variant=getattr(sig, "pattern_variant", None),
        await_limit_fill=bool(getattr(sig, "await_limit_fill", False)),
        signal_entry_price=getattr(sig, "signal_entry_price", None),
        entry_pullback_pct=getattr(sig, "entry_pullback_pct", None),
        entry_rule=getattr(sig, "entry_rule", None),
    )


def apply_indicator_filters(
    signals: List[logic.TradeSignal],
    df: pl.DataFrame,
    stack: IndicatorStackConfig,
) -> List[logic.TradeSignal]:
    """Returns the same list with ignored=True where indicator rules fail."""
    if not stack.enabled_indicator_ids():
        return signals

    _, _, close, _, timestamps, st_line, st_dir, vwap, rolling_vwap, rsi = _compute_indicator_arrays(
        df, stack,
    )
    ts_index = _build_timestamp_index(timestamps)
    macd = _compute_macd_arrays(df, stack)
    adx = _compute_adx_arrays(df, stack)
    stochastic = _compute_stochastic_arrays(df, stack)
    ema = _compute_ema_arrays(df, stack)

    out: List[logic.TradeSignal] = []
    for sig in signals:
        if sig.ignored:
            out.append(sig)
            continue

        idx = _index_for_timestamp(timestamps, sig.hammer_candle.timestamp, ts_index)
        if idx is None:
            out.append(_mark_ignored(
                sig,
                "Indicator filter: could not align signal candle to price history "
                "(timestamp mismatch) — trade rejected for safety.",
            ))
            continue

        checks = _indicator_checks_at_index(
            sig.direction, idx, close, st_line, st_dir, vwap, rolling_vwap, rsi, stack,
            macd=macd, adx=adx, stochastic=stochastic, ema=ema,
        )
        if not checks:
            out.append(sig)
            continue

        ok, reason = _combine_checks(stack, checks)
        if not ok:
            out.append(_mark_ignored(sig, reason))
        else:
            out.append(sig)

    return out
