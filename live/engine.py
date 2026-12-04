"""
live.engine — Live strategy loop: poll MT5, run hammer/doji rules, optional orders.

Uses the same strategy / indicator config objects as the backtest dashboard.
Risk limits are enforced only from LiveRunConfig (Live tab), not backtest settings.
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import polars as pl

import doji_logic
import hammer_context_logic
import logic
from strategy import engulfing as engulfing_logic
from strategy import hammer_with_candles_35_logic as hwc35_logic
from strategy import hammer_with_candles_logic as hwc_logic
from strategy import marubozu_candle as marubozu_logic
import sessions
from notification import telegram as telegram_notify
from broker import MT5Broker, TIMEFRAME_MT5_MAP
from indicators.filter import apply_indicator_filters, verify_signal_passes_indicators_at_bar
from live.journal import append_session_header, append_trade_row, session_log_path, trades_csv_path
from live import history as live_history


LogFn = Callable[[str], None]

MAX_CONSECUTIVE_POLL_ERRORS = 25
SIGNAL_COMPUTE_TIMEOUT_SEC = 90.0
MT5_RECOVER_MIN_INTERVAL_SEC = 20.0


def _is_frozen_build() -> bool:
    """True when running as a PyInstaller one-file/one-dir exe (Ray must stay off)."""
    return bool(getattr(sys, "frozen", False))


def summarize_strategy_params(strategy_config, timeframe_label: str, pattern_type: str) -> str:
    """One-line snapshot of logic parameters used for signals (matches backtest config)."""
    tf_settings = getattr(strategy_config, "timeframe_settings", None) or {}
    tf_set = tf_settings.get(timeframe_label)
    if tf_set is not None:
        rr = getattr(tf_set, "rr_multiple", "?")
        max_sl = getattr(tf_set, "max_sl_usd", "?")
        tf_part = f"TF {timeframe_label}: RR={rr} max_SL=${max_sl}"
    else:
        tf_part = f"TF {timeframe_label}: (no RR/SL in config)"

    entry_rule = getattr(strategy_config, "entry_rule", None)
    entry_off = getattr(strategy_config, "entry_offset", 0.0)
    buf_mode = getattr(strategy_config, "buffer_mode", None)
    sl_pct = getattr(strategy_config, "sl_buffer_pct", None)
    risk_on = getattr(strategy_config, "enable_risk_limit", True)

    parts = [
        "[PARAMS]",
        tf_part,
        f"risk_limit={'on' if risk_on else 'off'}",
    ]

    if pattern_type == "doji":
        parts.append(doji_logic.describe_doji_detection(strategy_config))
        parts.append(doji_logic.describe_doji_entry_exit(strategy_config))
    elif pattern_type == "engulfing":
        parts.append(engulfing_logic.describe_engulfing(strategy_config))
    elif pattern_type == "marubozu":
        parts.append(marubozu_logic.describe_marubozu(strategy_config))
    elif hammer_context_logic.is_context_pattern_type(pattern_type):
        parts.append(hammer_context_logic.describe_hammer_context_rules(strategy_config))
        parts.append(hammer_context_logic.describe_hammer_context_entry_exit(strategy_config))
    else:
        parts.append(logic.describe_hammer_direction_matrix(strategy_config))
        parts.append(logic.describe_hammer_detection(strategy_config))
        parts.append(logic.describe_hammer_entry_exit(strategy_config))
    return " | ".join(str(p) for p in parts)


@dataclass
class LiveRunConfig:
    symbol: str
    timeframe_label: str  # 1h, 30m, ...
    volume: float
    magic: int
    max_open_positions: int
    poll_interval_sec: float
    dry_run: bool = True
    history_bars: int = 400
    # Safety limits — real orders are blocked unless these are satisfied (see validate_risk_config)
    max_daily_trades: int = 10
    max_daily_loss_usd: float = 100.0
    min_minutes_between_trades: float = 0.0
    max_spread_points: float = 50.0
    demo_accounts_only: bool = False
    max_lot_size: float = 0.10
    use_thread_pool_signal_cpu: bool = True
    use_ray_if_available: bool = False
    journal_dir: str = ""  # output/live — session log + live_trades.csv
    order_mode: str = "market"  # market | limit_entry | limit_offset
    limit_offset_points: float = 0.0
    price_deviation_points: int = 20
    order_comment: str = "HammerDashboard"
    fallback_to_market_on_limit_fail: bool = False
    # Pending entries not filled within this many bars are cancelled (backtest Max Forward Scan); 0 = never
    pending_order_max_bars: int = 5000
    # If strategy entry (candle open) is farther than this from bid/ask, use market + re-anchored SL/TP
    max_entry_deviation_points: float = 200.0
    # limit_offset: base limit price on current bid/ask instead of strategy entry (live-friendly)
    limit_offset_from_market: bool = True
    # Same Asian/London/US gate as backtest Timeframes tab (server/broker or IST clock)
    sessions_enabled: Optional[List[str]] = None
    session_clock: str = "broker"
    broker_utc_offset_hours: Optional[float] = None  # None = auto IC Markets by bar date
    ist_time_filter_enabled: bool = False
    ist_time_start: str = "00:00"
    ist_time_end: str = "23:59"
    # Telegram alerts (legacy single chat — still supported)
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Multi-bot Notification Manager snapshot (preferred when non-empty)
    notification_bots: Optional[List[dict]] = None
    account_id: str = ""
    account_name: str = ""
    # When False, Telegram alerts are skipped for this slot (Notification Manager)
    notify_enabled: bool = True
    slot_id: str = ""
    slot_name: str = ""
    # Preset file the slot trades with (shown in History); empty = Parameters panel
    preset_name: str = ""
    trailing_stop_enabled: bool = False
    trailing_break_even_rr: float = 1.0
    trailing_lock_rr: float = 0.0
    trailing_distance_rr: float = 1.0
    break_even_stop_enabled: bool = False
    break_even_trigger_rr: float = 1.0


def reanchor_sl_tp_to_fill(
    sig: logic.TradeSignal,
    fill_price: float,
) -> Tuple[float, float]:
    """
    Levels to send with a live fill/pending price.

    Pattern-agnostic (hammer / doji / Hammer with candles / 35%): every Live order
    goes through this helper. Candle-extreme SL (+ buffer) stays absolute.

    Pullback-limit signals (await_limit_fill): SL and TP stay absolute — TP was set
    from the signal entry × RR and must not move when we fill closer to the stop.

    Normal signals: keep stop_loss absolute (candle extreme + flat/% buffer).
    Rebuild TP from the actual fill so RR matches Live fill without sliding the
    buffered SL by entry_offset (that was logging/placing SL ~offset away).
    Actual buffer (sig.tp_buffer): TP = RR x (fill -> candle low/high), not to the buffered SL.
    """
    sl = float(sig.stop_loss)
    if getattr(sig, "await_limit_fill", False):
        return sl, float(sig.target)

    fill = float(fill_price)
    try:
        rr = float(getattr(sig, "rr_multiple", 0) or 0)
    except (TypeError, ValueError):
        rr = 0.0
    if rr <= 0:
        return sl, float(sig.target)
    tp_buffer = float(getattr(sig, "tp_buffer", 0.0) or 0.0)

    if sig.direction == logic.TradeDirection.BUY:
        risk = fill - sl - tp_buffer
        if risk <= 0:
            return sl, float(sig.target)
        return sl, fill + rr * risk

    risk = sl - fill - tp_buffer
    if risk <= 0:
        return sl, float(sig.target)
    return sl, fill - rr * risk


def validate_risk_config(cfg: LiveRunConfig, *, real_money: bool) -> Optional[str]:
    """Return error message if risk settings are insufficient for real orders."""
    stop_error = logic.validate_stop_management_settings(cfg)
    if stop_error:
        return stop_error
    if cfg.dry_run or not real_money:
        return None
    if cfg.max_daily_trades <= 0:
        return "Set Max trades / day to a positive number before live orders."
    if cfg.max_daily_loss_usd <= 0:
        return "Set Max daily loss ($) before live orders — required for real accounts."
    if cfg.max_lot_size <= 0 and cfg.volume <= 0:
        return "Set Lot size and/or Max lot cap before live orders."
    if cfg.volume > 0 and cfg.max_lot_size > 0 and cfg.volume > cfg.max_lot_size:
        return "Lot size is above Max lot cap — lower lot size or raise the cap intentionally."
    return None


def _candles_to_polars(closed: List[logic.Candle], forming: logic.Candle) -> pl.DataFrame:
    rows = []
    for c in closed + [forming]:
        rows.append({
            "datetime": c.timestamp,
            "open": c.open,
            "high": c.high,
            "low": c.low,
            "close": c.close,
            # Real MT5 tick volume — VWAP is wrong without it.
            "volume": float(getattr(c, "volume", 0.0) or 0.0),
        })
    return pl.DataFrame(rows)


def describe_candle(c: logic.Candle) -> str:
    """Human-readable bar snapshot for the live log (color decides BUY/SELL)."""
    if c.close > c.open:
        color = "GREEN"
    elif c.close < c.open:
        color = "RED"
    else:
        color = "DOJI"
    return (
        f"{c.timestamp} O={c.open:.2f} H={c.high:.2f} L={c.low:.2f} "
        f"C={c.close:.2f} ({color})"
    )


def indicator_snapshot_text(
    closed: List[logic.Candle],
    forming: logic.Candle,
    indicator_stack,
) -> str:
    """
    SuperTrend / VWAP values on the LAST CLOSED bar, exactly as the filter
    sees them. Logged each bar so users can compare with their MT5 chart
    (TradingView uses a different data feed and may disagree).
    """
    if not indicator_stack.enabled_indicator_ids() or len(closed) < 3:
        return ""
    try:
        import numpy as np

        from indicators.supertrend import compute_supertrend
        from indicators.vwap import compute_vwap
        from indicators.rolling_vwap import coerce_rolling_period, compute_rolling_vwap
        from indicators.rsi import coerce_rsi_period, compute_rsi
        from indicators.macd import compute_macd

        df = _candles_to_polars(closed, forming)
        high = df["high"].to_numpy()
        low = df["low"].to_numpy()
        close = df["close"].to_numpy()
        vol = df["volume"].to_numpy()
        ts = df["datetime"].to_list()
        idx = len(closed) - 1  # last closed bar (signal bar)
        c = float(close[idx])
        parts: List[str] = []

        st_cfg = indicator_stack.supertrend
        if st_cfg.enabled:
            st_line, st_dir = compute_supertrend(
                high, low, close,
                atr_period=st_cfg.atr_period, multiplier=st_cfg.multiplier,
            )
            line, d = float(st_line[idx]), int(st_dir[idx])
            if np.isnan(line):
                parts.append(f"SuperTrend({st_cfg.atr_period},{st_cfg.multiplier}): warmup (not enough bars)")
            else:
                state = "GREEN (bullish)" if d == 1 else "RED (bearish)"
                # Walk back to the last flip so users can compare the flip
                # time with their chart (feeds can flip minutes apart).
                flip_i = idx
                while flip_i > 0 and st_dir[flip_i - 1] == d:
                    flip_i -= 1
                since = f" since {ts[flip_i]}" if flip_i > 0 else ""
                parts.append(
                    f"SuperTrend({st_cfg.atr_period},{st_cfg.multiplier})={state}{since} "
                    f"line={line:.2f} close={'above' if c > line else 'below'}"
                )

        if indicator_stack.vwap.enabled:
            v = float(compute_vwap(high, low, close, vol, timestamps=ts)[idx])
            if not np.isnan(v):
                parts.append(f"VWAP={v:.2f} close={'above' if c > v else 'below'}")

        rv_cfg = indicator_stack.rolling_vwap
        if rv_cfg.enabled:
            period = coerce_rolling_period(rv_cfg.period)
            rv = float(compute_rolling_vwap(high, low, close, vol, period=period)[idx])
            if np.isnan(rv):
                parts.append(f"RollingVWAP({period}): warmup (not enough bars)")
            else:
                parts.append(
                    f"RollingVWAP({period})={rv:.2f} close={'above' if c > rv else 'below'}"
                )

        rsi_cfg = indicator_stack.rsi
        if rsi_cfg.enabled:
            period = coerce_rsi_period(rsi_cfg.period)
            r = float(compute_rsi(close, period=period)[idx])
            if np.isnan(r):
                parts.append(f"RSI({period}): warmup (not enough bars)")
            else:
                parts.append(
                    f"RSI({period})={r:.2f} (BUY if > {rsi_cfg.buy_above:g}, "
                    f"SELL if < {rsi_cfg.sell_below:g})"
                )

        macd_cfg = indicator_stack.macd
        if macd_cfg.enabled:
            name = f"MACD({macd_cfg.fast_period},{macd_cfg.slow_period},{macd_cfg.signal_period})"
            line, sig, hist = compute_macd(
                close, macd_cfg.fast_period, macd_cfg.slow_period, macd_cfg.signal_period, macd_cfg.source,
            )
            m, s = float(line[idx]), float(sig[idx])
            if np.isnan(m) or np.isnan(s):
                parts.append(f"{name}: warmup (not enough bars)")
            else:
                parts.append(
                    f"{name}={m:.4f} signal={s:.4f} hist={m - s:.4f} "
                    f"[{macd_cfg.rule}; {macd_cfg.source}]"
                )

        if indicator_stack.ema.enabled:
            from indicators.EMA import compute_ema_arrays, config_problem
            first, second = compute_ema_arrays(df, indicator_stack.ema)
            e = indicator_stack.ema
            values = f"first={first[idx]:.5f}" + (f", slow={second[idx]:.5f}" if second is not None else "")
            problem = config_problem(e)
            parts.append(f"EMA ({e.mode}, {e.fast_period}/{e.slow_period}, {e.source}): {values}; "
                         f"{e.rule}; filter {'ON' if e.apply_trade_filter else 'OFF'}" + (f"; {problem}" if problem else ""))
        s = indicator_stack.stochastic
        if s.enabled:
            from indicators.stochastic import compute_stochastic
            k, d = compute_stochastic(high, low, close, s.k_period, s.smooth_k, s.d_period)
            parts.append(f"Stochastic({s.k_period},{s.smooth_k},{s.d_period}): "
                         f"K={k[idx]:.2f}, D={d[idx]:.2f}; {s.rule}; "
                         f"filter {'ON' if s.apply_trade_filter else 'OFF'}")
        adx_cfg = indicator_stack.adx
        if adx_cfg.enabled:
            from indicators.adx import compute_adx

            adx, pdi, mdi = compute_adx(high, low, close, adx_cfg.period)
            a, p, m = float(adx[idx]), float(pdi[idx]), float(mdi[idx])
            if np.isnan(a) or np.isnan(p) or np.isnan(m):
                parts.append(f"ADX({adx_cfg.period}): warmup (not enough bars)")
            else:
                parts.append(
                    f"ADX({adx_cfg.period})={a:.2f} +DI={p:.2f} −DI={m:.2f} "
                    f"[min {adx_cfg.min_adx:g}, max {adx_cfg.max_adx:g} (0 = off); DI {adx_cfg.di_rule}]"
                )

        return " | ".join(parts)
    except Exception:
        return ""


def _signal_key(sig: logic.TradeSignal) -> Tuple:
    return (sig.hammer_candle.timestamp, sig.direction.value, sig.timeframe)


def live_timeframe_minutes(timeframe_label: str) -> Optional[int]:
    try:
        from candle_resample import folder_for_logic_label, minutes_from_folder

        return minutes_from_folder(folder_for_logic_label(timeframe_label))
    except Exception:
        return None


def history_fetch_count(history_bars: int, timeframe_label: str) -> int:
    """history_bars plus one day, so the oldest day can be dropped and today's VWAP starts at the day's first bar."""
    minutes = live_timeframe_minutes(timeframe_label)
    extra = int(math.ceil(1440 / minutes)) if minutes and minutes < 1440 else 0
    return int(history_bars) + extra


def drop_partial_first_day(closed: List[logic.Candle]) -> List[logic.Candle]:
    """
    Session VWAP resets each calendar day; a fetch window that starts mid-day would
    anchor that day's VWAP at the window start. Drop bars before the first day boundary
    (the backtest's CSV history always contains whole days).
    """
    for i in range(1, len(closed)):
        prev, cur = closed[i - 1].timestamp, closed[i].timestamp
        if getattr(prev, "date", None) and prev.date() != cur.date():
            return closed[i:]
    return closed


def live_order_reference(sig: logic.TradeSignal) -> float:
    """Market price when the order goes in — backtest entry_order_reference()."""
    if enters_at_entry_bar_close(sig):
        return float(sig.entry_candle.close)
    return float(sig.entry_candle.open)


def classify_live_entry(sig: logic.TradeSignal) -> str:
    """
    "market" | "limit" | "stop" — the backtest's split: pullbacks are limits; an entry
    at the reference price is a market entry; BUY below / SELL above it is a limit;
    BUY above / SELL below it is a stop (breakout).
    """
    if getattr(sig, "await_limit_fill", False):
        return "limit"
    px, ref = float(sig.entry_price), live_order_reference(sig)
    if abs(px - ref) <= 1e-9:
        return "market"
    below = px < ref
    is_buy = sig.direction == logic.TradeDirection.BUY
    return "limit" if (below if is_buy else not below) else "stop"


def placement_action(
    kind: str,
    direction: logic.TradeDirection,
    entry: float,
    sl: float,
    tp: float,
    bid: float,
    ask: float,
) -> Tuple[str, str]:
    """
    ("pending" | "market" | "skip", reason) for a limit/stop entry at order time.
    Mirrors the backtest fill scan: past the stop or at the target before the fill →
    no trade; entry already traded through → filled now (market); else rest the order.
    BUY positions close at bid, SELL at ask; BUY entries fill at ask, SELL at bid.
    """
    is_buy = direction == logic.TradeDirection.BUY
    exit_px = bid if is_buy else ask
    fill_px = ask if is_buy else bid
    if (exit_px <= sl) if is_buy else (exit_px >= sl):
        return "skip", f"price {exit_px:.2f} already at/through SL {sl:.2f} before the entry filled"
    if (exit_px >= tp) if is_buy else (exit_px <= tp):
        return "skip", f"price {exit_px:.2f} already at/through TP {tp:.2f} before the entry filled"
    if kind == "limit":
        through = (fill_px <= entry) if is_buy else (fill_px >= entry)
    else:
        through = (fill_px >= entry) if is_buy else (fill_px <= entry)
    if through:
        return "market", f"entry {entry:.2f} already traded (price {fill_px:.2f}) — filling now"
    return "pending", ""


def pending_order_cancel_reason(
    info: Dict[str, Any],
    closed: List[logic.Candle],
    forming: Optional[logic.Candle],
) -> Optional[str]:
    """
    Why a tracked pending entry must go, else None — backtest find_entry_fill /
    find_limit_fill_index rules on the bars since the order could first fill:
    - not filled within max_bars bars (Max Forward Scan);
    - limit: a bar opened past the stop, or the target traded before the fill;
    - stop: the stop loss traded before the fill, or a bar opened at/through the target;
    - held (pulled from MT5 while another position is open): its entry traded
      during that time — the backtest skips a fill that overlaps an open trade.
    Fills themselves are decided by MT5 for orders resting there.
    Closed bars are counted cumulatively in info (bars_counted / last_counted) because
    an order can outlive the fetched history window.
    """
    since = info.get("since")
    bars = [c for c in (closed or []) if since is None or c.timestamp >= since]
    last = info.get("last_counted")
    new = [c for c in bars if last is None or c.timestamp > last]
    if new:
        info["bars_counted"] = int(info.get("bars_counted") or 0) + len(new)
        info["last_counted"] = new[-1].timestamp
    max_bars = int(info.get("max_bars") or 0)
    if max_bars > 0 and int(info.get("bars_counted") or 0) >= max_bars:
        return f"not filled within {max_bars} bars (Max Forward Scan)"
    if forming is not None and (since is None or forming.timestamp >= since):
        bars = bars + [forming]
    is_buy = info["direction"] == logic.TradeDirection.BUY
    px, sl, tp = float(info["entry"]), float(info["sl"]), float(info["target"])
    held = bool(info.get("held"))
    held_since = info.get("held_since")
    overlap = "entry traded while another position was open (backtest skips an overlapping fill)"
    for c in bars:
        o, h, l = float(c.open), float(c.high), float(c.low)
        watch_fill = held and (held_since is None or c.timestamp >= held_since)
        if info.get("kind") == "stop":
            if (o >= px) if is_buy else (o <= px):
                if (o >= tp) if is_buy else (o <= tp):
                    return f"bar opened at/through TP {tp:.2f} before the stop entry filled"
                if watch_fill:
                    return overlap
                continue
            if (o <= sl) if is_buy else (o >= sl):
                return f"SL {sl:.2f} traded before the stop entry filled"
            if watch_fill and ((h >= px) if is_buy else (l <= px)):
                return overlap
            if (l <= sl) if is_buy else (h >= sl):
                return f"SL {sl:.2f} traded before the stop entry filled"
            continue
        if (o <= sl and o < px) if is_buy else (o >= sl and o > px):
            return f"bar opened past SL {sl:.2f} before the limit filled"
        if (o >= tp) if is_buy else (o <= tp):
            return f"TP {tp:.2f} traded before the limit filled"
        if watch_fill and ((l <= px) if is_buy else (h >= px)):
            return overlap
        if (h >= tp) if is_buy else (l <= tp):
            return f"TP {tp:.2f} traded before the limit filled"
    return None


def parity_warnings(cfg: "LiveRunConfig") -> List[str]:
    """Live settings that make fills differ from the backtest on the same data."""
    mode = (cfg.order_mode or "market").strip().lower()
    notes: List[str] = []
    if mode == "market":
        notes.append(
            "Order type Market: entries fill at ask/bid now with SL/TP re-anchored to the fill; "
            "the backtest fills limit/stop entries only when price reaches the strategy entry. "
            "Use 'At strategy entry price' to match the backtest. "
            "Pullback entries (Hammer with candle 35%) always wait at the pullback price."
        )
    elif mode == "limit_offset":
        notes.append(
            "Order type Limit ± offset: the order price is moved away from the strategy entry, "
            "so fills and SL/TP differ from the backtest."
        )
    elif float(cfg.max_entry_deviation_points or 0) > 0:
        notes.append(
            f"Max entry deviation {float(cfg.max_entry_deviation_points):g} pts: when the strategy "
            "entry is farther than this from bid/ask the order goes in at MARKET (backtest keeps "
            "waiting at the entry price). Set it to 0 to match the backtest."
        )
    if mode != "market" and cfg.fallback_to_market_on_limit_fail:
        notes.append(
            "Fallback to market is on: a rejected pending order is replaced by a market order "
            "(the backtest has no such fallback)."
        )
    max_bars = int(getattr(cfg, "pending_order_max_bars", 0) or 0)
    if mode != "market":
        notes.append(
            f"Pending entries expire after {max_bars} bars (Max Forward Scan)."
            if max_bars > 0 else "Pending entries never expire (Max Forward Scan is 0)."
        )
    if int(cfg.max_daily_trades or 0) > 0:
        notes.append(
            f"Max trades / day = {int(cfg.max_daily_trades)}: after that many trades today every "
            "further signal is blocked (SAFETY_BLOCK). The backtest has no daily cap — raise it "
            "if live registers fewer trades than the backtest."
        )
    if float(cfg.min_minutes_between_trades or 0) > 0:
        notes.append(
            f"Cooldown {float(cfg.min_minutes_between_trades):g} min between trades: signals inside "
            "it are blocked. The backtest has no cooldown — set it to 0 to match."
        )
    return notes


def enters_at_entry_bar_close(sig: logic.TradeSignal) -> bool:
    return getattr(sig, "entry_rule", None) == logic.EntryRule.NEXT_CANDLE_CLOSE.value


def signal_due_now(sig: logic.TradeSignal, prev_closed_ts, last_closed_ts, forming_ts) -> bool:
    """
    Is this the poll where the order goes in? Next-candle-close entries are priced at
    the entry bar's close, so (as in the backtest) they act once that bar has closed:
    signal bar = the bar before the last closed one. Every other rule acts when the
    signal bar closes, with the forming bar as the entry bar.
    """
    if enters_at_entry_bar_close(sig):
        return (
            prev_closed_ts is not None
            and sig.hammer_candle.timestamp == prev_closed_ts
            and sig.entry_candle.timestamp == last_closed_ts
        )
    return sig.hammer_candle.timestamp == last_closed_ts and sig.entry_candle.timestamp == forming_ts


def uses_next_candle_close(strategy_config) -> bool:
    ncc = logic.EntryRule.NEXT_CANDLE_CLOSE.value
    for attr in ("entry_rule", "inverted_entry_rule"):
        rule = getattr(strategy_config, attr, None)
        if getattr(rule, "value", rule) == ncc:
            return True
    return False


def live_min_sl(strategy_config, timeframe_label: str) -> Optional[float]:
    """Per-timeframe min SL distance when the risk limit is on and Min SL > 0, else None."""
    if strategy_config is None or not getattr(strategy_config, "enable_risk_limit", False):
        return None
    settings = getattr(strategy_config, "timeframe_settings", None)
    if not settings:
        return None
    try:
        min_sl = logic.min_sl_of(logic.resolve_timeframe_setting(settings, timeframe_label))
    except Exception:
        return None
    return min_sl or None


def live_max_sl(strategy_config, timeframe_label: str) -> Optional[float]:
    """Per-timeframe max SL distance when the strategy's risk limit is on, else None."""
    if strategy_config is None or not getattr(strategy_config, "enable_risk_limit", False):
        return None
    settings = getattr(strategy_config, "timeframe_settings", None)
    if not settings:
        return None
    try:
        max_sl = float(logic.resolve_timeframe_setting(settings, timeframe_label).max_sl_usd)
    except Exception:
        return None
    return max_sl if math.isfinite(max_sl) else None


def find_bar_signal_outcome(
    closed: List[logic.Candle],
    forming: logic.Candle,
    timeframe_logic_label: str,
    pattern_type: str,
    strategy_config,
    indicator_stack,
    sessions_enabled: Optional[List[str]] = None,
    session_clock: str = "broker",
    broker_utc_offset_hours: Optional[float] = None,
    ist_time_filter_enabled: bool = False,
    ist_time_start: str = "00:00",
    ist_time_end: str = "23:59",
) -> Tuple[Optional[logic.TradeSignal], Optional[logic.TradeSignal]]:
    """
    Returns (actionable_signal, ignored_on_this_bar).
    ignored_on_this_bar is set when a pattern matched the last closed bar but was filtered.
    """
    if hammer_context_logic.is_context_pattern_type(pattern_type):
        try:
            lookback = max(0, int(getattr(strategy_config, "lookback_candles", 5)))
        except (TypeError, ValueError):
            lookback = 5
        if len(closed) < lookback + 1:
            return None, None
    elif len(closed) < 3:
        return None, None

    extended = closed + [forming]
    if pattern_type == "doji":
        signals = doji_logic.run_strategy(
            extended, timeframe=timeframe_logic_label, config=strategy_config,
        )
    elif pattern_type == "engulfing":
        signals = engulfing_logic.run_strategy(
            extended, timeframe=timeframe_logic_label, config=strategy_config,
        )
    elif pattern_type == "marubozu":
        signals = marubozu_logic.run_strategy(extended, timeframe=timeframe_logic_label, config=strategy_config)
    elif hwc35_logic.is_pattern_type(pattern_type):
        strategy_config = hwc35_logic.prepare_config(strategy_config)
        signals = hwc35_logic.run_strategy(
            extended, timeframe=timeframe_logic_label, config=strategy_config,
        )
    elif hwc_logic.is_pattern_type(pattern_type):
        strategy_config = hwc_logic.prepare_config(strategy_config)
        signals = hwc_logic.run_strategy(
            extended, timeframe=timeframe_logic_label, config=strategy_config,
        )
    else:
        signals = logic.run_strategy(
            extended, timeframe=timeframe_logic_label, config=strategy_config,
        )

    if indicator_stack.enabled_indicator_ids():
        df = _candles_to_polars(closed, forming)
        signals = apply_indicator_filters(signals, df, indicator_stack)

    sessions.apply_session_and_time_filters(
        signals,
        sessions_enabled=sessions_enabled,
        session_clock=session_clock,
        broker_utc_offset_hours=broker_utc_offset_hours,
        ist_time_filter_enabled=ist_time_filter_enabled,
        ist_time_start=ist_time_start,
        ist_time_end=ist_time_end,
    )

    last_closed_ts = closed[-1].timestamp
    forming_ts = forming.timestamp
    prev_closed_ts = closed[-2].timestamp if len(closed) >= 2 else None

    ignored_match: Optional[logic.TradeSignal] = None
    for sig in reversed(signals):
        if not signal_due_now(sig, prev_closed_ts, last_closed_ts, forming_ts):
            continue
        if sig.ignored:
            ignored_match = sig
            continue
        if pattern_type not in ("doji", "engulfing", "marubozu") and not hammer_context_logic.is_context_pattern_type(pattern_type):
            ok, vmsg = logic.verify_hammer_trade_signal(sig, strategy_config)
            if not ok:
                sig = logic.TradeSignal(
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
                    ignore_reason=vmsg,
                    pattern_variant=getattr(sig, "pattern_variant", None),
                    await_limit_fill=bool(getattr(sig, "await_limit_fill", False)),
                    signal_entry_price=getattr(sig, "signal_entry_price", None),
                    entry_pullback_pct=getattr(sig, "entry_pullback_pct", None),
                    entry_rule=getattr(sig, "entry_rule", None),
                )
                ignored_match = sig
                continue
        return sig, None
    return None, ignored_match


def _custom_context_log(closed: List[logic.Candle], sig: logic.TradeSignal, ctx_cfg) -> str:
    """Custom context numbers for the signal bar (same evaluate() the engine decided with)."""
    custom = hammer_context_logic.custom
    idx = next((i for i in range(len(closed) - 1, -1, -1)
                if closed[i].timestamp == sig.hammer_candle.timestamp), None)
    if idx is None:
        return custom.describe_side(ctx_cfg, sig.direction == logic.TradeDirection.BUY)
    is_buy = sig.direction == logic.TradeDirection.BUY
    ev = custom.evaluate(closed, idx, int(getattr(ctx_cfg, "lookback_candles", 0) or 0),
                         custom.side_rule(ctx_cfg, is_buy), is_buy)
    prices = ", ".join(f"{o}={p:.2f}" for o, p in zip(ev["offsets"], ev["prices"]))
    return f"{custom.summary(ev)} | {ev['rule'].source}: {prices or '—'}"


def find_actionable_signal(
    closed: List[logic.Candle],
    forming: logic.Candle,
    timeframe_logic_label: str,
    pattern_type: str,
    strategy_config,
    indicator_stack,
    sessions_enabled: Optional[List[str]] = None,
    session_clock: str = "broker",
    broker_utc_offset_hours: Optional[float] = None,
    ist_time_filter_enabled: bool = False,
    ist_time_start: str = "00:00",
    ist_time_end: str = "23:59",
) -> Optional[logic.TradeSignal]:
    """Signal on last closed bar with entry on the forming bar.

    timeframe_logic_label must match strategy config keys (1m, 1h, …), not MT5 folder names (1min, 1hour).
    """
    actionable, _ignored = find_bar_signal_outcome(
        closed, forming, timeframe_logic_label, pattern_type, strategy_config, indicator_stack,
        sessions_enabled=sessions_enabled,
        session_clock=session_clock,
        broker_utc_offset_hours=broker_utc_offset_hours,
        ist_time_filter_enabled=ist_time_filter_enabled,
        ist_time_start=ist_time_start,
        ist_time_end=ist_time_end,
    )
    return actionable


def execution_risk_breach(risk: float, minimum: Optional[float], maximum: Optional[float]) -> Optional[str]:
    """A live fill needs positive finite risk even when optional size limits are off."""
    if not math.isfinite(risk) or risk <= 0:
        return 'has a non-positive or invalid SL distance'
    return logic.sl_limit_breach(risk, minimum, maximum)


class LiveTradingEngine:
    """Blocking poll loop — run on a dedicated QThread (never on the UI thread)."""

    def __init__(
        self,
        broker: MT5Broker,
        live_config: LiveRunConfig,
        pattern_type: str,
        pattern_label: str,
        strategy_config,
        indicator_stack,
        log: LogFn,
    ):
        from auth.access import require_live
        require_live()
        self.broker = broker
        self.live_config = live_config
        self.pattern_type = pattern_type
        self.pattern_label = pattern_label
        self.strategy_config = strategy_config
        self.indicator_stack = indicator_stack
        self.log = log
        self._journal_dir = (live_config.journal_dir or "").strip()
        if self._journal_dir:
            os.makedirs(self._journal_dir, exist_ok=True)
        self._stop = False
        self._last_closed_bar_ts: Optional[object] = None
        self._active_symbol: str = (live_config.symbol or "").strip()
        self._traded_keys: Set[Tuple] = set()
        self._trades_today: int = 0
        self._calendar_day: Optional[date] = None
        self._session_start_equity: Optional[float] = None
        self._last_order_time: float = 0.0
        self._broker_lock = getattr(broker, "api_lock", None) or threading.RLock()
        self._strategy_lock = threading.RLock()
        self._consecutive_errors = 0
        self.last_heartbeat_mono: float = time.monotonic()
        self._poll_ticks: int = 0
        self._last_watch_log_mono: float = 0.0
        # ticket -> snapshot used for EXIT Telegram alerts when position disappears
        self._tracked_positions: Dict[int, Dict[str, Any]] = {}
        # Resting entries (MT5 ticket, or a negative key while held in the app) ->
        # {direction, kind, entry, sl, target, since, max_bars, max_sl, signal, volume,
        #  held, held_since, counted}
        self._pending_limits: Dict[int, Dict[str, Any]] = {}
        self._pending_adopted = False
        self._virtual_seq = 0
        self._auto_close_retry: Dict[int, Tuple[Dict[str, Any], str]] = {}
        self._resolve_skip_reason = ""
        self._executor: Optional[ThreadPoolExecutor] = None
        self._ray_remote = None
        if live_config.use_thread_pool_signal_cpu:
            self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="live-signal")
        if live_config.use_ray_if_available:
            self._try_init_ray()
        bots = getattr(live_config, "notification_bots", None) or []
        if bots:
            from notification.manager import NotificationManager

            self._telegram = NotificationManager.from_snapshot(bots, log=log)
        else:
            self._telegram = telegram_notify.TelegramNotifier.from_live_config(live_config, log)
        if live_config.break_even_stop_enabled:
            self.log(f"[BE] Enabled: move SL to the actual fill price at {live_config.break_even_trigger_rr:g}R (before costs).")
        if live_config.trailing_stop_enabled:
            self.log(
                "[TRAIL] Enabled: break-even at "
                f"{live_config.trailing_break_even_rr:g}R, lock {live_config.trailing_lock_rr:g}R, "
                f"trail distance {live_config.trailing_distance_rr:g}R."
            )

    def _try_init_ray(self):
        if _is_frozen_build():
            self.log(
                "[LIVE] Ray disabled in packaged exe — it spawns console workers that "
                "freeze/crash the app. Thread pool is used instead."
            )
            return
        try:
            import psutil  # noqa: F401 — required by Ray
            import ray  # type: ignore

            if not ray.is_initialized():
                ray.init(
                    ignore_reinit_error=True,
                    num_cpus=2,
                    include_dashboard=False,
                    logging_level="ERROR",
                )

            @ray.remote
            def _ray_find(
                closed, forming, logic_tf, pattern_type, strategy_config, indicator_stack,
                sessions_enabled=None,
                session_clock="broker",
                broker_utc_offset_hours=None,
                ist_time_filter_enabled=False,
                ist_time_start="00:00",
                ist_time_end="23:59",
            ):
                return find_bar_signal_outcome(
                    closed, forming, logic_tf, pattern_type, strategy_config, indicator_stack,
                    sessions_enabled=sessions_enabled,
                    session_clock=session_clock,
                    broker_utc_offset_hours=broker_utc_offset_hours,
                    ist_time_filter_enabled=ist_time_filter_enabled,
                    ist_time_start=ist_time_start,
                    ist_time_end=ist_time_end,
                )

            self._ray_remote = _ray_find
            self.log("[LIVE] Ray optional CPU worker enabled (falls back to threads if Ray fails).")
        except ImportError as e:
            self.log(f"[WARN] Ray not used (missing dependency, e.g. psutil): {e}")
        except Exception as e:
            self.log(f"[WARN] Ray not used: {e}")

    def request_stop(self):
        self._stop = True

    def update_runtime_strategy(
        self,
        strategy_config,
        indicator_stack,
        pattern_type: str,
        pattern_label: str,
        sessions_enabled: Optional[List[str]] = None,
        session_clock: Optional[str] = None,
        broker_utc_offset_hours: Optional[float] = None,
        ist_time_filter_enabled: Optional[bool] = None,
        ist_time_start: Optional[str] = None,
        ist_time_end: Optional[str] = None,
        telegram_enabled: Optional[bool] = None,
        telegram_bot_token: Optional[str] = None,
        telegram_chat_id: Optional[str] = None,
        notification_bots: Optional[List[dict]] = None,
    ) -> None:
        """Call from the UI thread after parameter changes — no need to Stop/Start live."""
        with self._strategy_lock:
            self.strategy_config = strategy_config
            self.indicator_stack = indicator_stack
            self.pattern_type = pattern_type
            self.pattern_label = pattern_label
            if sessions_enabled is not None:
                self.live_config.sessions_enabled = list(sessions_enabled)
            if session_clock is not None:
                self.live_config.session_clock = session_clock
            # None = auto IC Markets GMT+2/GMT+3 by bar date
            self.live_config.broker_utc_offset_hours = broker_utc_offset_hours
            if ist_time_filter_enabled is not None:
                self.live_config.ist_time_filter_enabled = bool(ist_time_filter_enabled)
            if ist_time_start is not None:
                self.live_config.ist_time_start = str(ist_time_start)
            if ist_time_end is not None:
                self.live_config.ist_time_end = str(ist_time_end)
            if telegram_enabled is not None:
                self.live_config.telegram_enabled = bool(telegram_enabled)
            if telegram_bot_token is not None:
                self.live_config.telegram_bot_token = str(telegram_bot_token)
            if telegram_chat_id is not None:
                self.live_config.telegram_chat_id = str(telegram_chat_id)
            if notification_bots is not None:
                self.live_config.notification_bots = list(notification_bots)
                from notification.manager import NotificationManager

                self._telegram = NotificationManager.from_snapshot(
                    self.live_config.notification_bots, log=self.log,
                )
            elif self.live_config.notification_bots:
                # Already on multi-bot Notification Manager — do not inject
                # legacy-default from stale QSettings token/chat fields.
                pass
            elif hasattr(self._telegram, "update"):
                self._telegram.update(
                    enabled=self.live_config.telegram_enabled,
                    bot_token=self.live_config.telegram_bot_token,
                    chat_id=self.live_config.telegram_chat_id,
                )
            elif hasattr(self._telegram, "update_from_legacy_single"):
                self._telegram.update_from_legacy_single(
                    enabled=self.live_config.telegram_enabled,
                    bot_token=self.live_config.telegram_bot_token,
                    chat_id=self.live_config.telegram_chat_id,
                )
        extra = ""
        try:
            if hasattr(strategy_config, "lookback_candles"):
                extra = (
                    f"{hammer_context_logic.describe_hammer_context_rules(strategy_config)} | "
                    f"{hammer_context_logic.describe_hammer_context_entry_exit(strategy_config)} | "
                )
            elif hasattr(strategy_config, "classic_green"):
                extra = (
                    f"{logic.describe_hammer_direction_matrix(strategy_config)} | "
                    f"{logic.describe_hammer_entry_exit(strategy_config)} | "
                )
        except Exception:
            extra = ""
        self.log(
            f"[LIVE] Parameters refreshed — {pattern_label} | {extra}"
            f"indicators: {', '.join(indicator_stack.enabled_indicator_ids()) or 'none'}"
        )
        try:
            self.log(summarize_strategy_params(
                strategy_config, self.live_config.timeframe_label, pattern_type,
            ))
        except Exception:
            pass

    def update_runtime_safety(
        self,
        *,
        max_spread_points: Optional[float] = None,
        min_minutes_between_trades: Optional[float] = None,
        max_daily_trades: Optional[int] = None,
        max_daily_loss_usd: Optional[float] = None,
        max_lot_size: Optional[float] = None,
        demo_accounts_only: Optional[bool] = None,
    ) -> None:
        """Hot-reload safety limits — no Stop/Start required."""
        parts = []
        if max_spread_points is not None:
            self.live_config.max_spread_points = float(max_spread_points)
            parts.append(f"spread≤{self.live_config.max_spread_points:g} pts")
        if min_minutes_between_trades is not None:
            self.live_config.min_minutes_between_trades = float(min_minutes_between_trades)
            parts.append(f"cooldown={self.live_config.min_minutes_between_trades:g}m")
        if max_daily_trades is not None:
            self.live_config.max_daily_trades = int(max_daily_trades)
            parts.append(f"max_trades/day={self.live_config.max_daily_trades}")
        if max_daily_loss_usd is not None:
            self.live_config.max_daily_loss_usd = float(max_daily_loss_usd)
            parts.append(f"max_loss=${self.live_config.max_daily_loss_usd:g}")
        if max_lot_size is not None:
            self.live_config.max_lot_size = float(max_lot_size)
            parts.append(f"lot_cap={self.live_config.max_lot_size:g}")
        if demo_accounts_only is not None:
            self.live_config.demo_accounts_only = bool(demo_accounts_only)
            parts.append(f"demo_only={self.live_config.demo_accounts_only}")
        if parts:
            self.log("[SAFETY] Updated live — " + ", ".join(parts))

    def update_telegram_settings(
        self,
        *,
        enabled: bool,
        bot_token: str,
        chat_id: str,
        notification_bots: Optional[List[dict]] = None,
    ) -> None:
        """Lightweight Telegram refresh — safe from the notifications dialog."""
        self.live_config.telegram_enabled = bool(enabled)
        self.live_config.telegram_bot_token = str(bot_token or "")
        self.live_config.telegram_chat_id = str(chat_id or "")
        if notification_bots is not None:
            self.live_config.notification_bots = list(notification_bots)
            from notification.manager import NotificationManager

            self._telegram = NotificationManager.from_snapshot(
                self.live_config.notification_bots, log=self.log,
            )
            n = len(self._telegram.list_bots())
            self.log(f"[TELEGRAM] Notification manager updated ({n} bot(s)).")
            return
        # Prefer keeping an existing multi-bot manager over legacy single-chat update
        try:
            from notification.manager import NotificationManager as _NM
            if isinstance(self._telegram, _NM):
                self.log("[TELEGRAM] Keeping multi-bot manager (legacy fields ignored).")
                return
        except Exception:
            pass
        if self.live_config.notification_bots:
            self.log("[TELEGRAM] Keeping multi-bot snapshot (legacy fields ignored).")
            return
        if hasattr(self._telegram, "update"):
            self._telegram.update(
                enabled=self.live_config.telegram_enabled,
                bot_token=self.live_config.telegram_bot_token,
                chat_id=self.live_config.telegram_chat_id,
            )
            state = "on" if getattr(self._telegram, "enabled", False) else "off"
            self.log(f"[TELEGRAM] Alerts {state}.")
        elif hasattr(self._telegram, "update_from_legacy_single"):
            self._telegram.update_from_legacy_single(
                enabled=self.live_config.telegram_enabled,
                bot_token=self.live_config.telegram_bot_token,
                chat_id=self.live_config.telegram_chat_id,
            )
            self.log("[TELEGRAM] Legacy bot settings applied to manager.")

    def set_notify_enabled(self, enabled: bool) -> None:
        """Hot-reload per-slot Telegram Alert toggle from Notification Manager."""
        prev = bool(getattr(self.live_config, "notify_enabled", True))
        self.live_config.notify_enabled = bool(enabled)
        if prev != self.live_config.notify_enabled:
            state = "on" if self.live_config.notify_enabled else "off"
            label = getattr(self.live_config, "slot_name", "") or "slot"
            self.log(f"[TELEGRAM] Slot '{label}' alerts {state}.")

    def _record_trade_event(
        self,
        event: str,
        sig: Optional[logic.TradeSignal] = None,
        *,
        volume: float = 0.0,
        dry_run: bool = False,
        mt5_order_id: Optional[int] = None,
        mt5_message: str = "",
        reason: str = "",
        order_mode: str = "",
        exit_price: Optional[float] = None,
        profit: Optional[float] = None,
        profit_currency: str = "",
        close_reason: str = "",
        entry_price: Optional[float] = None,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        breakdown: Optional[Dict[str, Any]] = None,
        direction_hint: str = "",
    ) -> None:
        """
        Append one audit row to this account/slot live_trades.csv.

        Covers executed orders, dry-runs, safety blocks, fails, ignored setups,
        and infra errors — always with a reason when something did not trade.
        Telegram still only fires for ORDER_EVENTS; CSV always gets the row.
        """
        why = (reason or mt5_message or close_reason or "").strip()
        variant = str(getattr(sig, "pattern_variant", "") or "") if sig else ""
        signal_bar = ""
        entry_bar = ""
        direction = ""
        strat_entry = strat_sl = strat_tp = ""
        log_entry = log_sl = log_tp = 0.0
        log_risk = 0.0
        rr = 0.0
        if sig is not None:
            signal_bar = str(getattr(getattr(sig, "hammer_candle", None), "timestamp", "") or "")
            entry_bar = str(getattr(getattr(sig, "entry_candle", None), "timestamp", "") or "")
            direction = sig.direction.value
            # ORDER/EXIT must log prices that were actually used — not a stale strategy
            # entry while SL/TP were sent at different levels.
            log_entry = float(sig.entry_price if entry_price is None else entry_price)
            log_sl = float(sig.stop_loss if stop_loss is None else stop_loss)
            log_tp = float(sig.target if target is None else target)
            try:
                log_risk = abs(log_entry - log_sl)
            except (TypeError, ValueError):
                log_risk = float(getattr(sig, "risk", 0) or 0)
            rr = float(getattr(sig, "rr_multiple", 0) or 0)
            strat_entry = round(float(sig.entry_price), 5)
            strat_sl = round(float(sig.stop_loss), 5)
            strat_tp = round(float(sig.target), 5)
        elif entry_price is not None:
            direction = direction_hint
            log_entry = float(entry_price)
            log_sl = float(stop_loss or 0.0)
            log_tp = float(target or 0.0)
            log_risk = abs(log_entry - log_sl)

        msg_for_row = mt5_message or why
        if breakdown is None:
            breakdown = self._signal_breakdown(sig) if isinstance(sig, logic.TradeSignal) else {}
        append_trade_row(
            self._journal_dir,
            {
                "account": getattr(self.live_config, "account_name", "") or "",
                "preset": getattr(self.live_config, "preset_name", "") or "",
                "params": self._params_summary(),
                **breakdown,
                "logged_at": datetime.now().isoformat(timespec="seconds"),
                "event": event,
                "symbol": self._active_symbol or self.live_config.symbol,
                "timeframe": self.live_config.timeframe_label,
                "pattern": self.pattern_label,
                "pattern_variant": variant,
                "direction": direction,
                "volume": volume,
                "entry_price": round(log_entry, 5) if sig is not None or entry_price is not None else "",
                "stop_loss": round(log_sl, 5) if sig is not None or stop_loss is not None else "",
                "target": round(log_tp, 5) if sig is not None or target is not None else "",
                "risk": round(log_risk, 5) if (sig is not None or entry_price is not None) else "",
                "rr_multiple": round(rr, 4) if rr else "",
                "dry_run": "yes" if dry_run else "no",
                "order_mode": order_mode or self.live_config.order_mode,
                "magic": self.live_config.magic,
                "mt5_order_id": mt5_order_id or "",
                "mt5_message": msg_for_row,
                "reason": why,
                "signal_bar_time": signal_bar,
                "entry_bar_time": entry_bar,
                "exit_price": exit_price if exit_price is not None else "",
                "profit": profit if profit is not None else "",
                "close_reason": close_reason,
                "slot": getattr(self.live_config, "slot_name", "") or "",
                "strategy_entry": strat_entry,
                "strategy_sl": strat_sl,
                "strategy_tp": strat_tp,
            },
        )
        # Per-slot Notification Manager toggle — journal still records above
        if not bool(getattr(self.live_config, "notify_enabled", True)):
            if event == "ORDER" and not dry_run and sig is not None:
                self._refresh_tracked_from_broker(sig, volume=volume)
            return
        if sig is None and not direction:
            return
        self._telegram.notify_order_event(
            event,
            symbol=self._active_symbol or self.live_config.symbol,
            timeframe=self.live_config.timeframe_label,
            pattern=self.pattern_label,
            direction=direction,
            volume=volume,
            entry_price=log_entry,
            stop_loss=log_sl,
            target=log_tp,
            dry_run=dry_run,
            order_mode=order_mode or self.live_config.order_mode,
            mt5_order_id=mt5_order_id,
            mt5_message=msg_for_row,
            account_id=getattr(self.live_config, "account_id", "") or "",
            account_name=getattr(self.live_config, "account_name", "") or "",
            risk=log_risk,
            rr_multiple=rr,
            magic=int(self.live_config.magic),
            pattern_variant=variant,
            signal_bar_time=signal_bar,
            entry_bar_time=entry_bar,
            exit_price=exit_price,
            profit=profit,
            profit_currency=profit_currency,
            close_reason=close_reason or why,
            preset_name=getattr(self.live_config, "preset_name", "") or "",
        )
        if event == "ORDER" and not dry_run and sig is not None:
            self._refresh_tracked_from_broker(sig, volume=volume)

    def _signal_breakdown(self, sig: logic.TradeSignal) -> Dict[str, Any]:
        try:
            return live_history.signal_breakdown(sig, self.strategy_config, self.pattern_type)
        except Exception:
            return {}

    def _params_summary(self) -> str:
        try:
            return summarize_strategy_params(
                self.strategy_config, self.live_config.timeframe_label, self.pattern_type,
            )
        except Exception:
            return ""

    def _record_skip(
        self,
        event: str,
        reason: str,
        sig: Optional[logic.TradeSignal] = None,
        *,
        volume: float = 0.0,
    ) -> None:
        """CSV-only audit for not-traded / error outcomes (with why)."""
        self._record_trade_event(
            event,
            sig,
            volume=volume if volume else float(getattr(self.live_config, "volume", 0) or 0),
            dry_run=bool(getattr(self.live_config, "dry_run", False)),
            reason=reason,
            mt5_message=reason,
        )

    def _track_open_position(
        self,
        sig: logic.TradeSignal,
        *,
        volume: float,
        ticket: int,
        position: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not ticket:
            return
        position = position or {}
        fill = float(position.get('price_open') or sig.entry_price)
        initial_sl = float(sig.stop_loss)
        initial_risk = fill - initial_sl if sig.direction == logic.TradeDirection.BUY else initial_sl - fill
        self._tracked_positions[int(ticket)] = {
            "ticket": int(ticket),
            "symbol": self._active_symbol or self.live_config.symbol,
            "timeframe": self.live_config.timeframe_label,
            "pattern": self.pattern_label,
            "pattern_variant": str(getattr(sig, "pattern_variant", "") or ""),
            "direction": sig.direction.value,
            "volume": float(volume),
            "entry_price": fill,
            "stop_loss": float(position.get('sl') or initial_sl),
            "target": float(position.get('tp') or sig.target),
            "risk": max(0.0, initial_risk),
            "break_even_initial_sl": initial_sl,
            "rr_multiple": float(getattr(sig, "rr_multiple", 0) or 0),
            "magic": int(self.live_config.magic),
            "signal_bar_time": str(getattr(getattr(sig, "hammer_candle", None), "timestamp", "") or ""),
            "entry_bar_time": str(getattr(getattr(sig, "entry_candle", None), "timestamp", "") or ""),
            "dry_run": False,
            "breakdown": {
                **self._signal_breakdown(sig),
                "preset": getattr(self.live_config, "preset_name", "") or "",
                "params": self._params_summary(),
            },
        }

    def _refresh_tracked_from_broker(
        self,
        sig: Optional[logic.TradeSignal] = None,
        *,
        volume: float = 0.0,
    ) -> None:
        """Attach strategy snapshot to any open magic tickets (order id ≠ position id)."""
        cfg = self.live_config
        if cfg.dry_run:
            return
        sym = self._active_symbol or cfg.symbol
        try:
            with self._broker_lock:
                open_rows = self.broker.list_open_positions_for_magic(sym, cfg.magic)
        except Exception:
            return
        for row in open_rows:
            ticket = int(row.get("ticket") or 0)
            if not ticket:
                continue
            if ticket in self._tracked_positions:
                continue
            if sig is not None:
                self._track_open_position(sig, volume=volume or float(row.get("volume") or 0), ticket=ticket, position=row)
            else:
                self._tracked_positions[ticket] = {
                    "ticket": ticket,
                    "symbol": row.get("symbol") or sym,
                    "timeframe": cfg.timeframe_label,
                    "pattern": self.pattern_label,
                    "pattern_variant": "",
                    "direction": row.get("direction") or "",
                    "volume": float(row.get("volume") or 0),
                    "entry_price": float(row.get("price_open") or 0),
                    "stop_loss": float(row.get("sl") or 0),
                    "target": float(row.get("tp") or 0),
                    "risk": 0.0,
                    "initial_risk_unknown": True,
                    "rr_multiple": 0.0,
                    "magic": int(cfg.magic),
                    "signal_bar_time": "",
                    "entry_bar_time": "",
                    "dry_run": False,
                }
                if getattr(cfg, 'trailing_stop_enabled', False) or getattr(cfg, 'break_even_stop_enabled', False):
                    self.log(f'[RECOVERY] Position #{ticket}: original entry risk is unavailable after restart. '
                             'Existing broker SL/TP remain in place; automatic RR stop changes are paused for this recovered position.')

    def _sync_tracked_positions_from_broker(self) -> None:
        """Seed tracker with any already-open magic positions (restart-safe)."""
        self._refresh_tracked_from_broker(None)

    def _manage_pending_orders(
        self,
        sym: str,
        closed: List[logic.Candle],
        forming: Optional[logic.Candle],
    ) -> None:
        """
        Resting entries follow the backtest: cancelled when the target / stop trades
        first or after Max Forward Scan bars; pulled from MT5 and held while a
        position fills the slot (skipped if their entry trades meanwhile, re-placed
        when the slot frees); fills that overlap an open position or gap past max SL
        are closed at once.
        """
        cfg = self.live_config
        if cfg.dry_run:
            return
        self._retry_auto_closes()
        with self._broker_lock:
            pending = self.broker.list_pending_orders_for_magic(sym, cfg.magic)
        if pending is None:
            return
        at_broker = {int(p["ticket"]): p for p in pending}
        if not self._pending_adopted:
            self._pending_adopted = True
            self._adopt_pending_orders(at_broker)
        if not self._pending_limits:
            return

        filled: List[Tuple[int, Dict[str, Any]]] = []
        for ticket, info in list(self._pending_limits.items()):
            held = bool(info.get("held"))
            if not held and ticket not in at_broker:
                self._pending_limits.pop(ticket, None)
                filled.append((ticket, info))
                continue
            reason = pending_order_cancel_reason(info, closed, forming)
            if reason is None:
                continue
            if held:
                self._pending_limits.pop(ticket, None)
                self._pending_dropped(ticket, info, reason)
                continue
            with self._broker_lock:
                ok, msg = self.broker.cancel_pending_order(ticket)
            if ok:
                self._pending_limits.pop(ticket, None)
                self._pending_dropped(ticket, info, reason, mt5_message=msg)
            else:
                self.log(f"[WARN] Could not cancel pending #{ticket}: {msg} (will retry)")
        if filled:
            self._check_new_fills(sym, filled)
        self._hold_or_release_pending(sym, forming)

    def _refund_daily_trade(self, info: Dict[str, Any]) -> None:
        """An order that never became a trade (backtest: no trade) frees its Max trades / day slot."""
        if not info.get("counted") or info.get("counted_day") is None:
            return
        info["counted"] = False
        today = getattr(self, "_calendar_day", None)
        if info.get("counted_day") != today or int(getattr(self, "_trades_today", 0) or 0) <= 0:
            return
        self._trades_today -= 1
        self.log(
            f"[SAFETY] Not a trade — Max trades / day count back to "
            f"{self._trades_today}/{getattr(self.live_config, 'max_daily_trades', '?')} today."
        )

    def _pending_dropped(self, ticket: int, info: Dict[str, Any], reason: str, mt5_message: str = "") -> None:
        kind = info.get("kind", "limit")
        where = "held" if info.get("held") else f"#{ticket}"
        self.log(f"[ORDER] Pending {kind} {where} @ {float(info['entry']):.2f} cancelled — {reason}.")
        self._refund_daily_trade(info)
        self._record_trade_event(
            "ORDER_CANCEL", info.get("signal"), volume=float(info.get("volume") or 0.0),
            dry_run=False, mt5_order_id=ticket if ticket > 0 else None,
            mt5_message=mt5_message or reason, reason=reason,
            entry_price=float(info["entry"]), stop_loss=float(info["sl"]), target=float(info["target"]),
            direction_hint=info["direction"].value,
        )

    def _check_new_fills(self, sym: str, filled: List[Tuple[int, Dict[str, Any]]]) -> None:
        cfg = self.live_config
        fills = []
        for ticket, info in filled:
            with self._broker_lock:
                pos = self.broker.position_for_order(sym, cfg.magic, ticket)
            if pos is None:
                self.log(
                    f"[ORDER] Pending #{ticket} left MT5 without an open position "
                    "(filled and already closed, or cancelled / expired in MT5)."
                )
                continue
            fills.append((ticket, pos, info))
        if not fills:
            return
        with self._broker_lock:
            open_count = self.broker.count_open_positions(sym, cfg.magic)
        allowed = max(0, int(cfg.max_open_positions) - (open_count - len(fills)))
        fills.sort(key=lambda f: f[1]["time_msc"])
        for i, (ticket, pos, info) in enumerate(fills):
            is_buy = info["direction"] == logic.TradeDirection.BUY
            fill_px, sl = float(pos["price_open"]), float(info["sl"])
            risk = (fill_px - sl) if is_buy else (sl - fill_px)
            breach = execution_risk_breach(risk, info.get("min_sl"), info.get("max_sl"))
            why = None
            if i >= allowed:
                why = "filled while another position was open (backtest skips an overlapping fill)"
            elif breach:
                why = f"filled at {fill_px:.2f} (gap past the entry) — SL distance {risk:.2f} {breach}"
            if why is None:
                self._announce_fill(ticket, pos, info)
                sig = info.get("signal")
                if sig is not None:
                    self._track_open_position(sig, volume=float(pos["volume"]), ticket=int(pos["ticket"]), position=pos)
                continue
            self._auto_close(int(pos["ticket"]), float(pos["volume"]), fill_px, info, why)
            self._refund_daily_trade(info)

    def _announce_fill(self, ticket: int, pos: Dict[str, Any], info: Dict[str, Any]) -> None:
        """Entry is reported at the strategy price; the MT5 fill difference is spread / bid-ask."""
        entry = float(info["entry"])
        fill_px = float(pos["price_open"])
        is_buy = info["direction"] == logic.TradeDirection.BUY
        # Positive = better than the order price for this side.
        edge = (entry - fill_px) if is_buy else (fill_px - entry)
        what = "pullback price" if info.get("pullback") else "entry price"
        fill_note = (
            f"MT5 fill {fill_px:.2f} ({'better' if edge > 0 else 'worse'} by {abs(edge):.2f} — spread / bid-ask)"
            if abs(edge) > 1e-9 else f"MT5 fill {fill_px:.2f}"
        )
        self.log(
            f"[ORDER] ENTERED at {what} {entry:.2f} — pending {info.get('kind', 'limit')} #{ticket} "
            f"→ position #{pos['ticket']}; {fill_note}. SL {float(info['sl']):.2f} · TP {float(info['target']):.2f}."
        )
        self._record_trade_event(
            "PULLBACK_FILLED" if info.get("pullback") else "ENTRY_FILLED",
            info.get("signal"), volume=float(pos["volume"]), dry_run=False,
            mt5_order_id=int(pos["ticket"]), mt5_message=fill_note, reason=f"Entered at {what} {entry:.2f}",
            order_mode="stop_entry" if info.get("kind") == "stop" else "limit_entry",
            entry_price=entry, stop_loss=float(info["sl"]), target=float(info["target"]),
            direction_hint=info["direction"].value,
        )

    def _auto_close(self, pos_ticket: int, volume: float, fill_px: float, info: Dict[str, Any], why: str) -> None:
        cfg = self.live_config
        with self._broker_lock:
            ok, msg = self.broker.close_position_ticket(
                pos_ticket, deviation=int(cfg.price_deviation_points or 30), comment="HammerAuto",
            )
        if ok:
            self._auto_close_retry.pop(pos_ticket, None)
            self.log(f"[ORDER] Position #{pos_ticket} closed by the app — {why}.")
        else:
            self._auto_close_retry[pos_ticket] = (dict(info, _volume=volume, _fill=fill_px), why)
            self.log(
                f"[ALERT] Position #{pos_ticket} must be closed ({why}) but MT5 refused: {msg}. "
                "Retrying every poll — close it in MT5 if this persists."
            )
        self._record_trade_event(
            "AUTO_CLOSE" if ok else "AUTO_CLOSE_FAIL", info.get("signal"), volume=volume,
            dry_run=False, mt5_order_id=pos_ticket, mt5_message=msg, reason=why,
            entry_price=fill_px, stop_loss=float(info["sl"]), target=float(info["target"]),
            direction_hint=info["direction"].value,
        )

    def _retry_auto_closes(self) -> None:
        for pos_ticket, (info, why) in list(self._auto_close_retry.items()):
            cfg = self.live_config
            with self._broker_lock:
                ok, msg = self.broker.close_position_ticket(
                    pos_ticket, deviation=int(cfg.price_deviation_points or 30), comment="HammerAuto",
                )
            if ok or "not found" in (msg or "").lower():
                self._auto_close_retry.pop(pos_ticket, None)
                self.log(f"[ORDER] Position #{pos_ticket} {'closed by the app' if ok else 'already closed'} — {why}.")
                if ok:
                    self._record_trade_event(
                        "AUTO_CLOSE", info.get("signal"), volume=float(info.get("_volume") or 0.0),
                        dry_run=False, mt5_order_id=pos_ticket, mt5_message=msg, reason=why,
                        entry_price=float(info.get("_fill") or info["entry"]),
                        stop_loss=float(info["sl"]), target=float(info["target"]),
                        direction_hint=info["direction"].value,
                    )

    def _hold_or_release_pending(self, sym: str, forming: Optional[logic.Candle]) -> None:
        cfg = self.live_config
        if not self._pending_limits:
            return
        with self._broker_lock:
            open_count = self.broker.count_open_positions(sym, cfg.magic)
        if open_count >= int(cfg.max_open_positions):
            for ticket, info in list(self._pending_limits.items()):
                if info.get("held"):
                    continue
                with self._broker_lock:
                    ok, msg = self.broker.cancel_pending_order(ticket)
                if not ok:
                    self.log(f"[WARN] Could not pull pending #{ticket} while a position is open: {msg} (will retry)")
                    continue
                info["held"] = True
                info["held_since"] = forming.timestamp if forming is not None else None
                self.log(
                    f"[ORDER] Position open — pending {info.get('kind', 'limit')} #{ticket} "
                    f"@ {float(info['entry']):.2f} pulled from MT5 and held in the app: skipped if its "
                    "entry trades while the position is open, re-placed when the slot frees (backtest rule)."
                )
            return
        for ticket, info in list(self._pending_limits.items()):
            if info.get("held"):
                self._replace_held(sym, ticket, info)

    def _replace_held(self, sym: str, ticket: int, info: Dict[str, Any]) -> None:
        cfg = self.live_config
        sig = info.get("signal")
        if not info.get("counted") and sig is not None:
            block = self._safety_blocks_order(sig)
            if block:
                self._pending_limits.pop(ticket, None)
                self.log(f"[SAFETY] Held entry dropped: {block}")
                self._record_trade_event(
                    "SAFETY_BLOCK", sig, volume=float(info.get("volume") or 0.0), dry_run=False,
                    mt5_message=block, reason=block,
                )
                return
        with self._broker_lock:
            ticks = self.broker.get_tick_prices(sym)
        if not ticks:
            return
        bid, ask = ticks
        is_buy = info["direction"] == logic.TradeDirection.BUY
        entry, sl, tp = float(info["entry"]), float(info["sl"]), float(info["target"])
        action, why = placement_action(info.get("kind", "limit"), info["direction"], entry, sl, tp, bid, ask)
        if action == "skip":
            self._pending_limits.pop(ticket, None)
            self._pending_dropped(ticket, info, why)
            return
        mode = "market" if action == "market" else ("stop_entry" if info.get("kind") == "stop" else "limit_entry")
        if mode == "market":
            fill_px = ask if is_buy else bid
            risk = (fill_px - sl) if is_buy else (sl - fill_px)
            breach = execution_risk_breach(risk, info.get("min_sl"), info.get("max_sl"))
            if breach:
                self._pending_limits.pop(ticket, None)
                self._pending_dropped(ticket, info, f"price {fill_px:.2f} makes SL distance {risk:.2f} — {breach}")
                return
        volume = float(info.get("volume") or cfg.volume)
        with self._broker_lock:
            ok, msg, order_id = self._send_authorized_order(
                sym, info["direction"], volume, sl, tp, cfg.magic,
                order_mode=mode, limit_price=entry, limit_offset_points=0.0,
                comment=cfg.order_comment, deviation=cfg.price_deviation_points,
            )
        if not ok:
            info["replace_failures"] = int(info.get("replace_failures") or 0) + 1
            if info["replace_failures"] >= 3:
                self._pending_limits.pop(ticket, None)
                self._pending_dropped(ticket, info, f"could not re-place after the slot freed: {msg}")
            else:
                self.log(f"[WARN] Re-placing held entry failed: {msg} (will retry)")
            return
        self._pending_limits.pop(ticket, None)
        counted_day = info.get("counted_day")
        if not info.get("counted"):
            self._trades_today += 1
            self._last_order_time = time.monotonic()
            counted_day = getattr(self, "_calendar_day", None)
        reason = "Slot freed — held entry re-placed" if mode != "market" else f"Slot freed — {why}"
        self.log(f"[ORDER] {reason}: {msg}")
        self._record_trade_event(
            "ORDER", sig, volume=volume, dry_run=False, mt5_order_id=order_id, mt5_message=msg,
            order_mode=mode, entry_price=entry if mode != "market" else (ask if is_buy else bid),
            stop_loss=sl, target=tp, reason=reason, direction_hint=info["direction"].value,
        )
        if mode != "market" and order_id:
            self._pending_limits[int(order_id)] = dict(
                info, held=False, held_since=None, counted=True, counted_day=counted_day,
                replace_failures=0,
            )

    def _adopt_pending_orders(self, at_broker: Dict[int, Dict[str, Any]]) -> None:
        """Pending orders with this magic from an earlier session: manage them, or cancel if unreadable."""
        cfg = self.live_config
        tf_min = live_timeframe_minutes(cfg.timeframe_label)
        with self._strategy_lock:
            max_sl = live_max_sl(self.strategy_config, cfg.timeframe_label)
            min_sl = live_min_sl(self.strategy_config, cfg.timeframe_label)
        for ticket, p in at_broker.items():
            if ticket in self._pending_limits:
                continue
            direction = {"BUY": logic.TradeDirection.BUY, "SELL": logic.TradeDirection.SELL}.get(p.get("direction"))
            setup = p.get("time_setup")
            if (
                direction is None or p.get("kind") not in ("limit", "stop")
                or not p.get("tp") or not p.get("sl") or setup is None or not tf_min
            ):
                with self._broker_lock:
                    ok, msg = self.broker.cancel_pending_order(ticket)
                self.log(
                    f"[ORDER] Pending #{ticket} from an earlier session cannot be managed "
                    f"(no SL/TP or unknown type) — {'cancelled' if ok else 'cancel failed: ' + msg}."
                )
                continue
            step = tf_min * 60
            epoch = datetime(1970, 1, 1)
            secs = int((setup - epoch).total_seconds())
            since = epoch + timedelta(seconds=secs - secs % step)
            self._pending_limits[ticket] = {
                "direction": direction, "kind": p["kind"], "entry": float(p["price_open"]),
                "sl": float(p["sl"]), "target": float(p["tp"]), "since": since,
                "max_bars": int(getattr(cfg, "pending_order_max_bars", 0) or 0), "max_sl": max_sl,
                "min_sl": min_sl, "signal": None, "volume": float(p.get("volume") or cfg.volume),
                "held": False, "held_since": None, "counted": True,
            }
            self.log(
                f"[ORDER] Resuming pending {p['kind']} #{ticket} from an earlier session "
                f"(entry {float(p['price_open']):.2f}, SL {float(p['sl']):.2f}, TP {float(p['tp']):.2f})."
            )

    def _check_position_exits(self) -> None:
        """EXIT alerts only for real Live positions — never in Dry-run."""
        cfg = self.live_config
        # Dry-run never places trades → entry alert only, no close monitoring
        if cfg.dry_run:
            return
        # Pick up limit fills / new tickets before comparing
        self._refresh_tracked_from_broker(None)
        if not self._tracked_positions:
            return
        sym = self._active_symbol or cfg.symbol
        try:
            with self._broker_lock:
                open_rows = self.broker.list_open_positions_for_magic(sym, cfg.magic)
        except Exception as e:
            self.log(f"[WARN] Exit check skipped: {e}")
            return
        open_tickets = {int(r["ticket"]) for r in open_rows if r.get("ticket")}
        if cfg.break_even_stop_enabled:
            for row in open_rows:
                ticket = int(row.get("ticket") or 0)
                snap = self._tracked_positions.get(ticket)
                if not snap:
                    continue
                if snap.get('initial_risk_unknown'):
                    continue
                is_buy = str(row.get("direction") or snap.get("direction")) == "BUY"
                entry = float(row.get("price_open") or snap.get("entry_price") or 0)
                old_sl = float(row.get("sl") or snap.get("stop_loss") or 0)
                current = float(row.get("price_current") or 0)
                initial_sl = float(snap.setdefault("break_even_initial_sl", old_sl))
                risk = entry - initial_sl if is_buy else initial_sl - entry
                if entry <= 0 or initial_sl <= 0 or risk <= 0:
                    continue
                trigger = entry + (1 if is_buy else -1) * risk * cfg.break_even_trigger_rr
                reached = current >= trigger and current > entry if is_buy else current <= trigger and current < entry
                improves = entry > old_sl if is_buy else entry < old_sl
                if not reached or not improves:
                    continue
                with self._broker_lock:
                    ok, msg = self.broker.modify_position_stops(ticket, sym, entry, float(row.get("tp") or snap.get("target") or 0))
                if ok:
                    snap["stop_loss"] = entry
                    row["sl"] = entry  # Following trailing check must never move this protection backwards.
                    self.log(f"[BE] Position #{ticket}: SL → actual entry {entry:g} at {cfg.break_even_trigger_rr:g}R.")
                else:
                    self.log(f"[WARN] Break-even SL update for #{ticket} failed: {msg}")
        if cfg.trailing_stop_enabled:
            for row in open_rows:
                ticket = int(row.get("ticket") or 0)
                snap = self._tracked_positions.get(ticket)
                if not snap:
                    continue
                risk = float(snap.get("risk") or 0)
                entry = float(snap.get("entry_price") or 0)
                current = float(row.get("price_current") or row.get("price_open") or 0)
                old_sl = float(row.get("sl") or snap.get("stop_loss") or 0)
                is_buy = str(snap.get("direction")) == "BUY"
                if risk <= 0 or current <= 0:
                    continue
                trigger = entry + (1 if is_buy else -1) * risk * float(cfg.trailing_break_even_rr)
                if (current < trigger if is_buy else current > trigger):
                    continue
                candidate = current - risk * float(cfg.trailing_distance_rr) if is_buy else current + risk * float(cfg.trailing_distance_rr)
                lock = entry + (1 if is_buy else -1) * risk * float(cfg.trailing_lock_rr)
                new_sl = max(old_sl, lock, candidate) if is_buy else min(old_sl, lock, candidate)
                if abs(new_sl - old_sl) <= 1e-8:
                    continue
                with self._broker_lock:
                    ok, msg = self.broker.modify_position_stops(ticket, sym, new_sl, float(row.get("tp") or snap.get("target") or 0))
                if ok:
                    snap["stop_loss"] = new_sl
                    self.log(f"[TRAIL] Position #{ticket}: SL → {new_sl:.2f} ({float(cfg.trailing_break_even_rr):g}R trigger).")
                else:
                    self.log(f"[WARN] Trailing SL update for #{ticket} failed: {msg}")
        closed_tickets = [
            t for t, snap in self._tracked_positions.items()
            if snap.get("symbol") == sym and t not in open_tickets
        ]
        if not closed_tickets:
            return

        currency = ""
        try:
            with self._broker_lock:
                info = self.broker.account_info_dict()
            currency = str(info.get("currency") or "")
        except Exception:
            currency = ""

        for ticket in closed_tickets:
            snap = self._tracked_positions.pop(ticket, None)
            if not snap:
                continue
            deal = None
            try:
                with self._broker_lock:
                    deal = self.broker.lookup_closed_deal_for_position(ticket)
            except Exception:
                deal = None
            exit_price = float(deal["price"]) if deal and deal.get("price") else None
            profit = float(deal["profit"]) if deal and deal.get("profit") is not None else None
            reason = str((deal or {}).get("reason") or "Position closed")

            class _ExitSig:
                direction = type("D", (), {"value": snap.get("direction") or ""})()
                entry_price = float(snap.get("entry_price") or 0)
                stop_loss = float(snap.get("stop_loss") or 0)
                target = float(snap.get("target") or 0)
                risk = float(snap.get("risk") or 0)
                rr_multiple = float(snap.get("rr_multiple") or 0)
                pattern_variant = snap.get("pattern_variant") or ""
                hammer_candle = type("C", (), {"timestamp": snap.get("signal_bar_time") or ""})()
                entry_candle = type("C", (), {"timestamp": snap.get("entry_bar_time") or ""})()

            self.log(
                f"[EXIT] Position #{ticket} closed ({reason})"
                + (f" P/L={profit:.2f}{(' ' + currency) if currency else ''}" if profit is not None else "")
            )
            self._record_trade_event(
                "EXIT",
                _ExitSig(),  # type: ignore[arg-type]
                volume=float(snap.get("volume") or 0),
                dry_run=False,
                mt5_order_id=ticket,
                mt5_message=reason,
                exit_price=exit_price,
                profit=profit,
                profit_currency=currency,
                close_reason=reason,
                breakdown=snap.get("breakdown") or {},
            )

    def touch_heartbeat(self):
        self.last_heartbeat_mono = time.monotonic()

    def run(self):
        try:
            self._run_impl()
        except Exception as e:
            self.log(f"[FATAL] Live loop stopped: {e}\n{traceback.format_exc()}")
        finally:
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
            if self._ray_remote is not None:
                # Ray belongs to this process and can be shared by sibling
                # slots. Stopping one engine must not shut down their runtime.
                self._ray_remote = None
            self.touch_heartbeat()
            self.log("[LIVE] Worker exited.")

    def _run_impl(self):
        cfg = self.live_config
        if cfg.timeframe_label not in TIMEFRAME_MT5_MAP:
            why = f"Unknown live timeframe label: {cfg.timeframe_label}"
            self.log(f"[ERROR] {why}")
            self._record_skip("STARTUP_FAIL", why)
            return

        if not self.broker.is_connected and not self._recover_mt5_link("not connected at start"):
            why = "MT5 not connected — connect in Live panel before Start."
            self.log(f"[ERROR] {why}")
            self._record_skip("STARTUP_FAIL", why)
            return

        with self._broker_lock:
            ok_term, term_msg = self.broker.terminal_allows_trading()
        if not ok_term and self._mt5_link_lost() and self._recover_mt5_link(term_msg):
            with self._broker_lock:
                ok_term, term_msg = self.broker.terminal_allows_trading()
        if not ok_term:
            self.log(f"[ERROR] {term_msg}")
            self._record_skip("STARTUP_FAIL", term_msg)
            return

        with self._broker_lock:
            ok, msg, resolved = self.broker.resolve_and_ensure_symbol(cfg.symbol)
        if not ok:
            self.log(f"[ERROR] {msg}")
            self._record_skip("STARTUP_FAIL", msg)
            return
        self._active_symbol = resolved
        if resolved != (cfg.symbol or "").strip():
            self.log(f"[LIVE] Broker symbol resolved: {cfg.symbol!r} → {resolved!r}")

        with self._broker_lock:
            is_demo = self.broker.account_is_demo()
        real_money = is_demo is False

        if cfg.demo_accounts_only and real_money:
            why = "Demo-only mode is on — refusing to run on a LIVE/real account."
            self.log(f"[SAFETY] {why}")
            self._record_skip("STARTUP_FAIL", why)
            return

        risk_err = validate_risk_config(cfg, real_money=real_money)
        if risk_err and not cfg.dry_run:
            self.log(f"[SAFETY] {risk_err}")
            self._record_skip("STARTUP_FAIL", risk_err)
            return

        if real_money and not cfg.dry_run:
            self.log(
                "[SAFETY] LIVE account — orders use Live tab limits only: "
                f"max {cfg.max_daily_trades} trades/day, "
                f"max ${cfg.max_daily_loss_usd:.2f} daily loss, "
                f"spread≤{cfg.max_spread_points} pts, "
                f"lots≤{cfg.max_lot_size or cfg.volume}."
            )
        elif is_demo is True:
            self.log("[LIVE] Demo account — same risk limits apply when dry run is off.")

        with self._broker_lock:
            info = self.broker.account_info_dict()
        self._session_start_equity = float(info.get("equity") or info.get("balance") or 0.0)
        self._reset_daily_counters_if_needed()

        enabled_inds = self.indicator_stack.enabled_indicator_ids()
        inds = ", ".join(enabled_inds) or "none"
        if not enabled_inds:
            self.log(
                "[WARN] No indicator filters active — SuperTrend / VWAP / Rolling VWAP / RSI / MACD / ADX will NOT gate trades. "
                "To use them: Backtest Parameters → Indicators → Add, then Stop and Start live again."
            )
        if self.indicator_stack.supertrend.enabled and not self.indicator_stack.supertrend.apply_trade_filter:
            self.log(
                "[WARN] SuperTrend is added but 'Apply trade filter' is UNCHECKED — "
                "it will NOT block any trades. Check the box in Indicators and restart live."
            )
        if self.indicator_stack.vwap.enabled and not self.indicator_stack.vwap.apply_trade_filter:
            self.log(
                "[WARN] VWAP is added but 'Apply trade filter' is UNCHECKED — "
                "it will NOT block any trades. Check the box in Indicators and restart live."
            )
        if self.indicator_stack.rolling_vwap.enabled and not self.indicator_stack.rolling_vwap.apply_trade_filter:
            self.log(
                "[WARN] Rolling VWAP is added but 'Apply trade filter' is UNCHECKED — "
                "it will NOT block any trades. Check the box in Indicators and restart live."
            )
        if self.indicator_stack.rsi.enabled and not self.indicator_stack.rsi.apply_trade_filter:
            self.log(
                "[WARN] RSI is added but 'Apply trade filter' is UNCHECKED — "
                "it will NOT block any trades. Check the box in Indicators and restart live."
            )
        if self._journal_dir:
            self.log(f"[LIVE] Journal folder: {self._journal_dir}")
            self.log(f"[LIVE] Session log: {session_log_path(self._journal_dir)}")
            self.log(f"[LIVE] Trades CSV: {trades_csv_path(self._journal_dir)}")
            append_session_header(
                self._journal_dir,
                f"Live session — {self.pattern_label} on {self._active_symbol} "
                f"@ {cfg.timeframe_label} magic={cfg.magic}",
            )
        else:
            self.log("[WARN] journal_dir not set — live_trades.csv will not be written.")

        self.log(
            f"[LIVE] MT5 account {info.get('login', '?')} @ {info.get('server', '?')} "
            f"({info.get('currency', '')})"
        )
        self.log(
            f"[LIVE] Strategy: {self.pattern_label} ({self.pattern_type}) | "
            f"Indicators: {inds} | {self._active_symbol} {cfg.timeframe_label} | "
            f"lots={cfg.volume} | dry_run={cfg.dry_run} | order={cfg.order_mode}"
        )
        for note in parity_warnings(cfg):
            self.log(f"[PARITY] {note}")
        if self.pattern_type == "hammer":
            self.log(
                f"[LIVE] Direction locked for this session: "
                f"{logic.describe_hammer_direction_matrix(self.strategy_config)} "
                f"(signal bar shape+color; entry is next bar). "
                f"Change Parameters then use 'Apply to live' or Stop/Start live."
            )
        elif hammer_context_logic.is_context_pattern_type(self.pattern_type):
            self.log(
                f"[LIVE] Context rules: "
                f"{hammer_context_logic.describe_hammer_context_rules(self.strategy_config)}"
            )
        self.log(summarize_strategy_params(
            self.strategy_config, cfg.timeframe_label, self.pattern_type,
        ))
        self._sync_tracked_positions_from_broker()

        while not self._stop:
            self.touch_heartbeat()
            try:
                self._poll_once(cfg.timeframe_label)
                self._consecutive_errors = 0
            except Exception as e:
                self._consecutive_errors += 1
                why = f"Poll failed ({self._consecutive_errors}): {e}"
                self.log(f"[ERROR] {why}")
                self._record_skip("ERROR", why)
                if self._consecutive_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                    fatal = "Too many consecutive errors — stopping live loop to protect the app."
                    self.log(f"[FATAL] {fatal}")
                    self._record_skip("ERROR", fatal)
                    break
            time.sleep(max(0.5, cfg.poll_interval_sec))

        self.log("[LIVE] Stopped.")

    def _reset_daily_counters_if_needed(self):
        today = date.today()
        if self._calendar_day != today:
            self._calendar_day = today
            self._trades_today = 0
            with self._broker_lock:
                info = self.broker.account_info_dict()
            self._session_start_equity = float(info.get("equity") or info.get("balance") or 0.0)
            self.log(f"[SAFETY] Daily counters reset ({today.isoformat()}).")

    def _safety_blocks_order(self, sig: logic.TradeSignal) -> Optional[str]:
        from auth.access import require_live
        try:
            require_live()
        except PermissionError as exc:
            return str(exc)
        cfg = self.live_config
        self._reset_daily_counters_if_needed()

        if not math.isfinite(sig.risk) or sig.risk <= 0:
            return "Signal risk is zero or negative — order blocked."

        if cfg.max_daily_trades > 0 and self._trades_today >= cfg.max_daily_trades:
            return f"Max daily trades reached ({cfg.max_daily_trades})."

        if cfg.max_daily_loss_usd > 0 and self._session_start_equity is not None:
            with self._broker_lock:
                info = self.broker.account_info_dict()
            equity = float(info.get("equity") or 0.0)
            loss = self._session_start_equity - equity
            if loss >= cfg.max_daily_loss_usd:
                return f"Max daily loss reached (${loss:.2f} >= ${cfg.max_daily_loss_usd:.2f})."

        if cfg.min_minutes_between_trades > 0:
            elapsed_min = (time.monotonic() - self._last_order_time) / 60.0
            if self._last_order_time > 0 and elapsed_min < cfg.min_minutes_between_trades:
                return f"Cooldown active ({cfg.min_minutes_between_trades:.0f} min between trades)."

        if cfg.max_spread_points > 0:
            with self._broker_lock:
                spread = self.broker.spread_points(self._active_symbol or cfg.symbol)
            if spread is not None and spread > cfg.max_spread_points:
                return (
                    f"Spread too wide ({spread:.1f} pts > max {cfg.max_spread_points:.1f}). "
                    "Raise Max spread (pts) in Safety if intentional."
                )

        return None

    def _send_authorized_order(self, *args, **kwargs):
        """Final gate, called while holding the broker lock, including fallbacks."""
        from auth.access import require_live
        if getattr(self, '_stop', False):
            return False, 'Strategy stop requested; new order blocked.', None
        try:
            require_live()
        except PermissionError as exc:
            return False, str(exc), None
        return self.broker.send_trade_order(*args, **kwargs)

    def _compute_signal_outcome(
        self,
        closed: List[logic.Candle],
        forming: logic.Candle,
        logic_tf: str,
    ) -> Tuple[Optional[logic.TradeSignal], Optional[logic.TradeSignal]]:
        with self._strategy_lock:
            args = (
                closed, forming, logic_tf, self.pattern_type,
                self.strategy_config, self.indicator_stack,
                self.live_config.sessions_enabled,
                getattr(self.live_config, "session_clock", "broker"),
                getattr(self.live_config, "broker_utc_offset_hours", None),
                bool(getattr(self.live_config, "ist_time_filter_enabled", False)),
                getattr(self.live_config, "ist_time_start", "00:00"),
                getattr(self.live_config, "ist_time_end", "23:59"),
            )
        if self._ray_remote is not None:
            try:
                import ray  # type: ignore

                return ray.get(self._ray_remote.remote(*args), timeout=SIGNAL_COMPUTE_TIMEOUT_SEC)
            except Exception as e:
                self.log(f"[WARN] Ray signal step failed, using thread pool: {e}")

        if self._executor is not None:
            fut = self._executor.submit(find_bar_signal_outcome, *args)
            try:
                return fut.result(timeout=SIGNAL_COMPUTE_TIMEOUT_SEC)
            except FuturesTimeoutError:
                self.log("[ERROR] Signal computation timed out.")
                return None, None

        return find_bar_signal_outcome(*args)

    def _compute_signal(
        self,
        closed: List[logic.Candle],
        forming: logic.Candle,
        logic_tf: str,
    ) -> Optional[logic.TradeSignal]:
        sig, _ignored = self._compute_signal_outcome(closed, forming, logic_tf)
        return sig

    def _configured_entry_offset_abs(self, sig: logic.TradeSignal) -> float:
        """Absolute $ entry_offset for this signal's side (per-pattern classic vs inverted row)."""
        try:
            p = live_history.side_params(
                getattr(self, "strategy_config", None), getattr(self, "pattern_type", "hammer"), sig,
            )
        except Exception:
            return 0.0
        return abs(p.entry_offset) if p is not None else 0.0

    def _log_entry_offset_not_used(self, entry_offset_abs: float, reason: str) -> None:
        if entry_offset_abs > 1e-9:
            self.log(
                f"[LIVE] WARNING: Entry Offset ${entry_offset_abs:g} NOT applied — {reason}. "
                f"Backtest entry includes it, so results can differ. "
                f"Use Order type 'Limit — at strategy entry price' to apply it."
            )

    def _configured_sl_buffer_note(self, sig: logic.TradeSignal) -> str:
        """Short note for logs: how SL buffer was applied (never moves entry)."""
        try:
            p = live_history.side_params(
                getattr(self, "strategy_config", None), getattr(self, "pattern_type", "hammer"), sig,
            )
        except Exception:
            return ""
        if p is None:
            return ""
        text = live_history.buffer_setting_text(p)
        return "" if text == "none" else f"SL buffer {text}"

    def _resolve_live_order(
        self,
        sig: logic.TradeSignal,
        sym: str,
    ) -> Optional[Tuple[str, Optional[float], float, float, float]]:
        """
        Returns (order_mode, limit_price_or_none, sl, tp, exec_entry) for MT5.

        exec_entry is the price used for the order (market ask/bid or pending price) —
        journal/Telegram must log this, not a mismatched strategy entry.

        Pullback: always a pending limit at the pullback entry, whatever the Order type.
        Flat SL buffer only affects stop_loss in the signal — never entry.
        """
        cfg = self.live_config
        with self._broker_lock:
            ticks = self.broker.get_tick_prices(sym)
            point = self.broker.symbol_point(sym)
        if not ticks:
            self.log("[ORDER] No tick data — cannot send order.")
            return None
        bid, ask = ticks
        is_buy = sig.direction == logic.TradeDirection.BUY
        market = ask if is_buy else bid
        strat_entry = float(sig.entry_price)
        pt = point or 0.01
        dev_pts = abs(strat_entry - market) / pt
        order_mode = (cfg.order_mode or "market").strip().lower()
        entry_offset_abs = self._configured_entry_offset_abs(sig)
        buf_note = self._configured_sl_buffer_note(sig)
        offset_note = f"entry offset ${entry_offset_abs:g}" if entry_offset_abs > 1e-9 else "entry offset $0"

        # ---- Hammer with candle 35% (and any await_limit_fill signal) ----
        if getattr(sig, "await_limit_fill", False):
            side = "ask" if is_buy else "bid"
            signal_e = getattr(sig, "signal_entry_price", None)
            pull = getattr(sig, "entry_pullback_pct", None)
            if signal_e is not None:
                try:
                    se = float(signal_e)
                    direction = "DOWN" if is_buy else "UP"
                    pct_txt = f"{float(pull):g}%" if pull is not None else "?"
                    self.log(
                        f"[LIVE] Pullback check: signal entry {se:.2f} → target {strat_entry:.2f} "
                        f"({pct_txt} toward SL, wait {direction})."
                    )
                except (TypeError, ValueError):
                    pass

            # Every Order type waits for the pullback: entering at market would skip the
            # pullback % entirely and trade a different entry / stop distance than the backtest.
            if order_mode != "limit_entry":
                self.log(
                    f"[LIVE] Pullback entry: Order type '{order_mode}' does not apply — "
                    f"the order waits at the pullback price {strat_entry:.2f} (same as the backtest)."
                )
            sl, tp = reanchor_sl_tp_to_fill(sig, strat_entry)
            action, why = placement_action("limit", sig.direction, strat_entry, sl, tp, bid, ask)
            if action == "skip":
                self._resolve_skip_reason = f"Pullback limit not placed — {why} (backtest: no trade)."
                return "skip", None, sl, tp, strat_entry
            if action == "market":
                self.log(f"[LIVE] Pullback limit {strat_entry:.2f}: {why} (MARKET @ {side} {market:.2f}).")
                return "market", None, sl, tp, market
            self.log(
                f"[LIVE] Pullback limit @ {strat_entry:.2f} "
                f"(toward SL {float(sig.stop_loss):.2f}; TP fixed @ {tp:.2f}). "
                f"Tick {side}={market:.2f} ({dev_pts:.0f} pts away) — waiting for fill. "
                f"SL locked (not slid with fill)."
            )
            return "limit_entry", strat_entry, sl, tp, strat_entry

        effective_mode = order_mode
        limit_price: Optional[float] = strat_entry

        max_dev = float(cfg.max_entry_deviation_points or 0)
        force_market_dev = max_dev > 0 and dev_pts > max_dev

        if order_mode == "market" or force_market_dev:
            if order_mode != "market" and force_market_dev:
                self.log(
                    f"[LIVE] Strategy entry {strat_entry:.2f} vs "
                    f"{'ask' if is_buy else 'bid'} {market:.2f} ({dev_pts:.0f} pts) — "
                    f"using MARKET (max deviation {max_dev:.0f} pts)."
                )
            effective_mode = "market"
            exec_entry = market
            sl, tp = reanchor_sl_tp_to_fill(sig, exec_entry)
            limit_price = None
            self._log_entry_offset_not_used(
                entry_offset_abs,
                "Order type Market fills at ask/bid" if order_mode == "market"
                else "switched to MARKET (max deviation)",
            )
        elif order_mode == "limit_offset":
            base = market if cfg.limit_offset_from_market else strat_entry
            if cfg.limit_offset_from_market:
                self._log_entry_offset_not_used(
                    entry_offset_abs, "Limit ± offset is placed from the current bid/ask",
                )
            with self._broker_lock:
                lp, _resolved = self.broker.limit_price_with_offset(
                    sym, sig.direction, base, cfg.limit_offset_points,
                )
            if lp is None:
                self.log("[ORDER] Could not compute limit price.")
                return None
            limit_price = lp
            exec_entry = float(limit_price)
            sl, tp = reanchor_sl_tp_to_fill(sig, exec_entry)
            effective_mode = "limit_entry"
        else:
            # "At strategy entry price": same order the backtest simulates.
            kind = classify_live_entry(sig)
            sl, tp = float(sig.stop_loss), float(sig.target)
            if kind == "market":
                effective_mode = "market"
                exec_entry = market
                sl, tp = reanchor_sl_tp_to_fill(sig, exec_entry)
                limit_price = None
            else:
                action, why = placement_action(kind, sig.direction, strat_entry, sl, tp, bid, ask)
                if action == "skip":
                    self._resolve_skip_reason = (
                        f"{kind.title()} entry {strat_entry:.2f} not placed — {why} (backtest: no trade)."
                    )
                    return "skip", None, sl, tp, strat_entry
                if action == "market":
                    self.log(f"[LIVE] {kind.title()} entry {strat_entry:.2f}: {why} (MARKET, TP fixed).")
                    effective_mode = "market"
                    exec_entry = market
                    limit_price = None
                else:
                    effective_mode = "stop_entry" if kind == "stop" else "limit_entry"
                    exec_entry = strat_entry
                    limit_price = strat_entry

        side = "ask" if is_buy else "bid"
        hammer = getattr(sig, "hammer_candle", None)
        if hammer is not None:
            extreme = float(hammer.low) if is_buy else float(hammer.high)
            extreme_name = "candle low" if is_buy else "candle high"
        else:
            extreme = float(sig.stop_loss)
            extreme_name = "signal SL"
        self.log(
            f"[LIVE] Strategy levels: entry={strat_entry:.2f} ({offset_note}) "
            f"SL={float(sig.stop_loss):.2f}"
            + (f" ({buf_note})" if buf_note else "")
            + f" TP={float(sig.target):.2f}"
        )
        self.log(
            f"[LIVE] Order levels: entry={exec_entry:.2f} SL={sl:.2f} TP={tp:.2f} "
            f"| tick {side}={market:.2f} mode={effective_mode}"
        )
        # Candle-extreme SL must stay put — never slide with fill/entry_offset gap.
        if abs(sl - float(sig.stop_loss)) > 1e-9:
            self.log(
                f"[LIVE][BUG] SL moved off signal ({float(sig.stop_loss):.2f} → {sl:.2f}); "
                f"expected locked at {extreme_name} {extreme:.2f} ± buffer."
            )
        else:
            self.log(
                f"[LIVE] SL locked at {sl:.2f} ({extreme_name} {extreme:.2f} ± buffer) "
                f"— not slid with fill (entry Δ={exec_entry - strat_entry:+.2f})."
            )

        return effective_mode, limit_price, sl, tp, exec_entry

    def _mt5_link_lost(self) -> bool:
        probe = getattr(self.broker, "link_lost", None)
        try:
            return bool(probe and probe())
        except Exception:
            return False

    def _recover_mt5_link(self, reason: str) -> bool:
        """Reconnect after the terminal stopped answering (IPC -10001/-10005, crash, restart)."""
        if not getattr(self.broker, "can_reconnect", False):
            return False
        now = time.monotonic()
        if now - getattr(self, "_last_mt5_recover", float("-inf")) < MT5_RECOVER_MIN_INTERVAL_SEC:
            return False
        self._last_mt5_recover = now
        self.log(f"[LIVE] MT5 terminal stopped answering ({reason}) — reconnecting…")
        ok, msg = self.broker.reconnect(log=self.log)
        self.log(f"[LIVE] {'Reconnected' if ok else 'Reconnect failed'}: {msg}")
        return ok

    def _fetch_rates_for_live(
        self,
        sym: str,
        timeframe_label: str,
        count: int,
    ):
        """
        Fetch OHLC from MT5. On a new closed bar, re-pull once after a short
        delay so MT5 can finalize the bar — closed history is never tick-merged.
        """
        with self._broker_lock:
            closed, forming, err, meta = self.broker.fetch_rates(sym, timeframe_label, count)
        if err and self._mt5_link_lost() and self._recover_mt5_link(err):
            with self._broker_lock:
                closed, forming, err, meta = self.broker.fetch_rates(sym, timeframe_label, count)
        if err or not closed:
            return closed, forming, err, meta

        prev_ts = self._last_closed_bar_ts
        last_ts = closed[-1].timestamp
        if prev_ts is None or last_ts == prev_ts:
            return closed, forming, err, meta

        time.sleep(0.15)
        with self._broker_lock:
            c2, f2, e2, m2 = self.broker.fetch_rates(sym, timeframe_label, count)
        if e2 or not c2 or c2[-1].timestamp != last_ts:
            return closed, forming, err, meta
        if abs(c2[-1].close - closed[-1].close) > 0.009:
            self.log(
                "[LIVE] Refreshed last closed bar from MT5 "
                f"(close {closed[-1].close:.2f} → {c2[-1].close:.2f})."
            )
        return c2, f2, e2, m2

    def _poll_once(self, config_timeframe_label: str):
        """config_timeframe_label: dashboard TF key (1m, 1h, …) matching strategy timeframe_settings."""
        cfg = self.live_config
        if not self.broker.is_connected and not self._recover_mt5_link("MT5 disconnected"):
            self.log("[WARN] MT5 disconnected — poll skipped. Reconnect and Start live again.")
            return
        # Exit alerts must run every poll (not only on new bars)
        self._check_position_exits()

        sym = self._active_symbol or cfg.symbol
        history_bars = cfg.history_bars
        ema_cfg = self.indicator_stack.ema
        ema_history = 0
        if ema_cfg.enabled:
            from indicators.EMA import warmup_bars
            ema_history = warmup_bars(ema_cfg) + 1
            history_bars = max(history_bars, ema_history)
        closed, forming, err, rate_meta = self._fetch_rates_for_live(
            sym, cfg.timeframe_label, history_fetch_count(history_bars, cfg.timeframe_label),
        )
        if err:
            self.log(f"[WARN] {sym}: {err}")
            return
        if not closed:
            return
        tf_min = live_timeframe_minutes(cfg.timeframe_label)
        if tf_min and tf_min < 1440:
            closed = drop_partial_first_day(closed)

        try:
            self._manage_pending_orders(sym, closed, forming)
        except Exception as e:
            self.log(f"[WARN] Pending order check failed: {e} (will retry)")

        if ema_cfg.enabled and ema_cfg.apply_trade_filter and len(closed) < ema_history:
            self.log(f"[WARN] EMA needs at least {ema_history} closed history bars for stable values; "
                     f"MT5 supplied {len(closed)} after day alignment. Load more history in MT5; new entries are skipped.")
            return

        self._poll_ticks += 1
        stale = rate_meta.get("stale_warning")
        if stale:
            self.log(f"[WARN] {stale}")
        if rate_meta.get("forming_tick_merge_skipped"):
            self.log(
                "[WARN] Skipped tick merge on forming bar — bar time is stale "
                "(market break or no quotes). Waiting for fresh bars."
            )

        now_mono = time.monotonic()
        if now_mono - self._last_watch_log_mono >= 30.0:
            self._last_watch_log_mono = now_mono
            bid = rate_meta.get("bid")
            ask = rate_meta.get("ask")
            f_close = rate_meta.get("forming_close")
            lc = rate_meta.get("last_closed_close")
            lc_t = rate_meta.get("last_closed_time")
            tick_part = ""
            if bid is not None and ask is not None:
                tick_part = f" | tick bid={bid:.2f} ask={ask:.2f}"
            self.log(
                f"[LIVE] Data watch | last closed {lc_t} close={lc} | "
                f"forming close≈{f_close}{tick_part} | source={rate_meta.get('rates_source', '?')}"
            )
            gap = rate_meta.get("tick_vs_last_closed")
            gap_thr = 20.0
            # BTC/ETH move more than gold; only warn on large gaps.
            try:
                lc_f = float(lc) if lc is not None else 0.0
            except (TypeError, ValueError):
                lc_f = 0.0
            if lc_f >= 1000.0:
                gap_thr = max(50.0, lc_f * 0.0005)
            if gap is not None and abs(float(gap)) > gap_thr:
                self.log(
                    f"[LIVE] Tick vs last closed gap={float(gap):+.2f} — "
                    f"expected while price moves in the OPEN {cfg.timeframe_label} bar; "
                    "signals use the last CLOSED bar only (same OHLC as MT5 chart bid bars)."
                )

        last_ts = closed[-1].timestamp
        if self._last_closed_bar_ts is None:
            self._last_closed_bar_ts = last_ts
            self.log(f"[LIVE] Watching bars — last closed {describe_candle(closed[-1])}")
            with self._strategy_lock:
                ind_stack = self.indicator_stack
            snapshot = indicator_snapshot_text(closed, forming, ind_stack)
            if snapshot:
                self.log(
                    f"[LIVE] Indicators right now ({cfg.timeframe_label}, broker feed): {snapshot} — "
                    f"Compare OHLC with your MT5 {cfg.timeframe_label} chart on the same symbol "
                    "(live uses closed bars; the open bar's tick can differ)."
                )
            return

        if last_ts == self._last_closed_bar_ts:
            return

        self._last_closed_bar_ts = last_ts
        signal_bar = closed[-1]
        if not logic.candle_ohlc_valid(signal_bar):
            self.log(
                f"[WARN] Invalid OHLC on last closed bar — skipping signal check: "
                f"{describe_candle(signal_bar)}"
            )
            return

        # Log the broker's bar explicitly: this is the candle signals are based
        # on. It can differ from TradingView (different feed / bar boundaries).
        self.log(f"[LIVE] New closed bar (broker feed): {describe_candle(signal_bar)}")
        snapshot = indicator_snapshot_text(closed, forming, self.indicator_stack)
        if snapshot:
            self.log(f"[LIVE] Indicators on this bar ({cfg.timeframe_label}): {snapshot}")

        sig, ignored = self._compute_signal_outcome(closed, forming, config_timeframe_label)
        if sig is None:
            if ignored is not None and ignored.ignore_reason:
                variant = getattr(ignored, "pattern_variant", None) or "—"
                why = str(ignored.ignore_reason)
                self.log(
                    f"[LIVE] Pattern on signal bar but not traded ({variant}): {why}"
                )
                self._record_skip("IGNORED", why, ignored)
                reason_l = why.lower()
                if "exceeds max" in reason_l and "sl" in reason_l:
                    tip_key = "_max_sl_tip_logged"
                    if not getattr(self, tip_key, False):
                        setattr(self, tip_key, True)
                        self.log(
                            "[LIVE] Tip: max SL is in price units (same as OHLC), not account $ risk. "
                            "BTC/ETH often need a much larger max SL than gold (e.g. $50–$200+), "
                            "or turn off the risk-limit toggle — otherwise every setup is skipped."
                        )
                if self.pattern_type == "hammer":
                    self.log(
                        logic.explain_hammer_signal_direction(
                            ignored.hammer_candle,
                            ignored.direction,
                            self.strategy_config,
                            variant,
                        )
                    )
                self.log(
                    f"[LIVE] Entry would be on next bar: {describe_candle(forming)}"
                )
            else:
                self.log(
                    f"[LIVE] No {self.pattern_label} pattern on this closed bar — no trade. "
                    "(Indicators only FILTER pattern signals; SuperTrend/VWAP being bullish "
                    "never opens a trade by itself.)"
                )
                with self._strategy_lock:
                    ncc = uses_next_candle_close(self.strategy_config)
                if ncc:
                    self.log(
                        "[LIVE] Entry rule 'Next candle close': a pattern on this bar is traded "
                        "when the NEXT bar closes (entry at that close, same as the backtest)."
                    )
                if self.pattern_type == "hammer":
                    self.log(
                        f"[LIVE] Hammer probe: "
                        f"{logic.describe_hammer_probe(signal_bar, self.strategy_config)}"
                    )
                    hr = logic.check_hammer(signal_bar, self.strategy_config)
                    if (
                        hr.hammer_variant is not None
                        and hr.direction is None
                        and hr.color in (logic.CandleColor.GREEN, logic.CandleColor.RED)
                    ):
                        action = logic.hammer_trade_action(
                            self.strategy_config, hr.hammer_variant, hr.color,
                        )
                        if action == logic.TradeAction.NO:
                            self.log(
                                f"[LIVE] {hr.hammer_variant.value} {hr.color.value} matched shape "
                                f"but Direction tab is NO — no order."
                            )
                elif hammer_context_logic.is_context_pattern_type(self.pattern_type) and len(closed) >= 2:
                    ctx_cfg = self.strategy_config
                    idx = len(closed) - 1
                    signal_bar = closed[idx]
                    body_pct = hammer_context_logic.body_pct_of_candle(
                        signal_bar, getattr(ctx_cfg, "min_range", 1e-9),
                    )
                    buy_fail = hammer_context_logic.detect_buy_setup(closed, idx, ctx_cfg)
                    sell_fail = hammer_context_logic.detect_sell_setup(closed, idx, ctx_cfg)
                    self.log(
                        f"[LIVE] Signal bar body={body_pct:.1f}% of range "
                        f"(wick-off uses this vs Body tab cap)"
                    )
                    if buy_fail and sell_fail:
                        self.log(
                            f"[LIVE] Context probe: BUY — {buy_fail} | SELL — {sell_fail}"
                        )
            return

        key = _signal_key(sig)
        if key in self._traded_keys:
            why = "Signal already acted on — skip."
            self.log(f"[LIVE] {why}")
            self._record_skip("SKIP_DUP", why, sig)
            return

        with self._broker_lock:
            open_count = self.broker.count_open_positions(sym, cfg.magic)
        at_max_positions = open_count >= cfg.max_open_positions
        # Resting entries are not skipped here: the backtest only skips a fill that
        # overlaps an open trade, so they are held in the app until the slot frees.
        if (
            at_max_positions
            and (cfg.order_mode or "market").strip().lower() == "market"
            and not getattr(sig, "await_limit_fill", False)
        ):
            why = f"Max open positions ({cfg.max_open_positions}) — skip."
            self.log(f"[LIVE] {why}")
            self._record_skip("SKIP_MAX_POS", why, sig)
            return

        # Hard gate (fail-closed): never send an order if indicators reject this bar.
        signal_bar_index = next(
            (i for i in range(len(closed) - 1, -1, -1)
             if closed[i].timestamp == sig.hammer_candle.timestamp),
            len(closed) - 1,
        )
        df_bars = _candles_to_polars(closed, forming)
        ind_ok, ind_reason = verify_signal_passes_indicators_at_bar(
            df_bars,
            signal_bar_index,
            sig.direction,
            self.indicator_stack,
        )
        if not ind_ok:
            why = f"Order blocked on {cfg.timeframe_label} — {ind_reason}"
            self.log(f"[LIVE] {why}")
            allow_snapshot = indicator_snapshot_text(closed, forming, self.indicator_stack)
            if allow_snapshot:
                self.log(f"[LIVE] Indicators at signal bar: {allow_snapshot}")
            self._record_skip("INDICATOR_BLOCK", why, sig)
            return

        variant = getattr(sig, "pattern_variant", None) or "—"
        self.log(
            f"[SIGNAL] {sig.direction.value} ({variant}) — hammer/signal bar: "
            f"{describe_candle(sig.hammer_candle)}"
        )
        if self.pattern_type == "hammer":
            self.log(logic.explain_hammer_signal_direction(
                sig.hammer_candle, sig.direction, self.strategy_config, variant,
            ))
            self.log(
                f"[SIGNAL] Entry/SL from {'inverted' if variant == 'INVERTED' else 'classic'} "
                f"row: {logic.entry_rule_label_for_variant(self.strategy_config, variant)}"
            )
        elif hammer_context_logic.is_context_pattern_type(self.pattern_type):
            ctx_cfg = self.strategy_config
            n = getattr(ctx_cfg, "lookback_candles", "?")
            body_pct = hammer_context_logic.body_pct_of_candle(
                sig.hammer_candle, getattr(ctx_cfg, "min_range", 1e-9),
            )
            if sig.direction == logic.TradeDirection.BUY:
                wick_note = (
                    "body only, prev red→BUY, signal color ignored"
                    if not getattr(ctx_cfg, "buy_require_wick", True)
                    else "classic wick required"
                )
                if getattr(ctx_cfg, "buy_min_lower_wick_enabled", False):
                    wick_note += f", lower wick ≥ {ctx_cfg.buy_min_lower_wick_pct:g}%"
                self.log(
                    f"[SIGNAL] Context BUY ({wick_note}, body={body_pct:.1f}%): "
                    + (_custom_context_log(closed, sig, ctx_cfg) if hammer_context_logic.custom.is_custom(ctx_cfg)
                       else f"{n} prior close(s) not below hammer low {sig.hammer_candle.low:.2f}")
                )
            else:
                wick_note = (
                    "body only, prev green→SELL, signal color ignored"
                    if not getattr(ctx_cfg, "sell_require_wick", True)
                    else "inverted wick required"
                )
                if getattr(ctx_cfg, "sell_min_upper_wick_enabled", False):
                    wick_note += f", upper wick ≥ {ctx_cfg.sell_min_upper_wick_pct:g}%"
                self.log(
                    f"[SIGNAL] Context SELL ({wick_note}, body={body_pct:.1f}%): "
                    + (_custom_context_log(closed, sig, ctx_cfg) if hammer_context_logic.custom.is_custom(ctx_cfg)
                       else f"{n} prior close(s) not above hammer high {sig.hammer_candle.high:.2f}")
                )
            sl_variant = (
                logic.HammerVariant.INVERTED
                if sig.direction == logic.TradeDirection.SELL
                else logic.HammerVariant.CLASSIC
            )
            trade_cfg = (
                ctx_cfg.to_buy_trade_config()
                if sig.direction == logic.TradeDirection.BUY
                else ctx_cfg.to_sell_trade_config()
            )
            self.log(
                f"[SIGNAL] Entry/SL row: "
                f"{logic.entry_rule_label_for_variant(trade_cfg, sl_variant)}"
            )
        off = self._configured_entry_offset_abs(sig)
        buf = self._configured_sl_buffer_note(sig)
        level_bits = [f"entry={sig.entry_price:.2f}"]
        if off > 1e-9:
            level_bits.append(f"offset ${off:g}")
        level_bits.append(f"SL={sig.stop_loss:.2f}")
        if buf:
            level_bits.append(f"({buf})")
        level_bits.append(f"TP={sig.target:.2f}")
        self.log(
            f"[SIGNAL] Entry bar (next candle): {describe_candle(sig.entry_candle)} | "
            f"{' '.join(level_bits)} TF={sig.timeframe}"
        )
        # Record WHY this trade was allowed: indicator values at decision time.
        allow_snapshot = indicator_snapshot_text(closed, forming, self.indicator_stack)
        if allow_snapshot:
            self.log(f"[SIGNAL] Allowed by indicators ({sym} {cfg.timeframe_label}): {allow_snapshot}")
        self._record_trade_event("SIGNAL", sig, volume=cfg.volume, dry_run=cfg.dry_run)

        if cfg.dry_run:
            self.log("[DRY RUN] Order not sent (uncheck Dry run on Live panel to place orders).")
            self._record_trade_event(
                "DRY_RUN", sig, volume=cfg.volume, dry_run=True,
                mt5_message="dry_run", reason="Dry run — order not sent",
            )
            self._traded_keys.add(key)
            return

        block = self._safety_blocks_order(sig)
        if block:
            self.log(f"[SAFETY] Order blocked: {block}")
            self._record_trade_event(
                "SAFETY_BLOCK", sig, volume=cfg.volume, dry_run=False,
                mt5_message=block, reason=block,
            )
            return

        volume = cfg.volume
        if cfg.max_lot_size > 0:
            volume = min(volume, cfg.max_lot_size)

        self._resolve_skip_reason = ""
        resolved = self._resolve_live_order(sig, sym)
        if resolved is None:
            why = "Could not resolve live order (no tick / limit price)."
            self.log(f"[ORDER FAIL] {why}")
            self._record_trade_event(
                "ORDER_FAIL", sig, volume=volume, dry_run=False,
                mt5_message=why, reason=why,
            )
            return
        order_mode, limit_price, sl, tp, exec_entry = resolved
        if order_mode == "skip":
            why = self._resolve_skip_reason or "Entry not placed (backtest: no trade)."
            self.log(f"[LIVE] {why}")
            self._record_skip("IGNORED", why, sig)
            self._traded_keys.add(key)
            return

        with self._strategy_lock:
            max_sl = live_max_sl(self.strategy_config, config_timeframe_label)
            min_sl = live_min_sl(self.strategy_config, config_timeframe_label)
        exec_risk = (exec_entry - sl) if sig.direction == logic.TradeDirection.BUY else (sl - exec_entry)
        breach = execution_risk_breach(exec_risk, min_sl, max_sl)
        if breach:
            why = (
                f"Order price {exec_entry:.2f} makes SL distance {exec_risk:.2f} — "
                f"{breach} (same rule as the backtest fill check)."
            )
            self.log(f"[LIVE] {why}")
            self._record_skip("IGNORED", why, sig)
            return

        pending_info = None
        if order_mode in ("limit_entry", "stop_entry"):
            pending_info = {
                "direction": sig.direction,
                "kind": "stop" if order_mode == "stop_entry" else "limit",
                "entry": float(limit_price if limit_price is not None else exec_entry),
                "sl": float(sl),
                "target": float(tp),
                # First bar the order can fill on (the forming bar at placement).
                "since": forming.timestamp,
                "max_bars": int(getattr(cfg, "pending_order_max_bars", 0) or 0),
                "max_sl": max_sl,
                "min_sl": min_sl,
                "signal": sig,
                "volume": volume,
                "held": False,
                "held_since": None,
                "counted": True,
                "pullback": bool(getattr(sig, "await_limit_fill", False)),
            }
        if at_max_positions:
            if pending_info is None:
                why = (
                    f"Max open positions ({cfg.max_open_positions}) — entry would fill now "
                    "while a position is open (backtest skips it)."
                )
                self.log(f"[LIVE] {why}")
                self._record_skip("SKIP_MAX_POS", why, sig)
                self._traded_keys.add(key)
                return
            self._virtual_seq += 1
            pending_info.update(held=True, held_since=forming.timestamp, counted=False)
            self._pending_limits[-self._virtual_seq] = pending_info
            self._traded_keys.add(key)
            why = (
                f"Max open positions ({cfg.max_open_positions}) — {pending_info['kind']} entry "
                f"@ {pending_info['entry']:.2f} held in the app: placed when the slot frees, "
                "skipped if its entry trades first (backtest overlap rule)."
            )
            self.log(f"[LIVE] {why}")
            self._record_skip("HELD", why, sig)
            return

        self.log(
            f"[ORDER] Sending {sig.direction.value} {volume} lot(s) via {order_mode} on {sym} "
            f"@ {exec_entry:.2f} SL={sl:.2f} TP={tp:.2f}"
        )
        with self._broker_lock:
            ok, msg, order_id = self._send_authorized_order(
                sym,
                sig.direction,
                volume,
                sl,
                tp,
                cfg.magic,
                order_mode=order_mode,
                limit_price=limit_price if limit_price is not None else exec_entry,
                limit_offset_points=cfg.limit_offset_points,
                comment=cfg.order_comment,
                deviation=cfg.price_deviation_points,
            )
        if ok:
            self.log(f"[ORDER] {msg}")
            self._record_trade_event(
                "ORDER", sig, volume=volume, dry_run=False,
                mt5_order_id=order_id, mt5_message=msg, order_mode=order_mode,
                entry_price=exec_entry, stop_loss=sl, target=tp,
                reason="Order accepted by broker",
            )
            if pending_info is not None and order_id:
                pending_info["counted_day"] = getattr(self, "_calendar_day", None)
                self._pending_limits[int(order_id)] = pending_info
            self._traded_keys.add(key)
            self._trades_today += 1
            self._last_order_time = time.monotonic()
        elif (
            order_mode != "market"
            and cfg.fallback_to_market_on_limit_fail
            and not getattr(sig, "await_limit_fill", False)
            and not getattr(self, '_stop', False)
        ):
            self.log(f"[ORDER FAIL] {msg}")
            self.log("[ORDER] Limit failed — trying one market fallback…")
            with self._broker_lock:
                ticks = self.broker.get_tick_prices(sym)
            if not ticks:
                self._record_trade_event(
                    "ORDER_FAIL", sig, volume=volume, dry_run=False,
                    mt5_message=msg, reason=f"Limit failed and no tick for market fallback: {msg}",
                )
                return
            bid, ask = ticks
            mkt = ask if sig.direction == logic.TradeDirection.BUY else bid
            sl_m, tp_m = reanchor_sl_tp_to_fill(sig, mkt)
            fallback_risk = mkt - sl_m if sig.direction == logic.TradeDirection.BUY else sl_m - mkt
            breach = execution_risk_breach(fallback_risk, min_sl, max_sl)
            block = self._safety_blocks_order(sig)
            if breach or block:
                reason = 'Market fallback blocked: ' + (breach or block)
                self.log('[SAFETY] ' + reason)
                self._record_skip('SAFETY_BLOCK', reason, sig)
                return
            with self._broker_lock:
                ok, msg, order_id = self._send_authorized_order(
                    sym,
                    sig.direction,
                    volume,
                    sl_m,
                    tp_m,
                    cfg.magic,
                    order_mode="market",
                    limit_price=mkt,
                    comment=cfg.order_comment,
                    deviation=cfg.price_deviation_points,
                )
            if ok:
                self.log(f"[ORDER] Market fallback: {msg}")
                self._record_trade_event(
                    "ORDER", sig, volume=volume, dry_run=False,
                    mt5_order_id=order_id, mt5_message=f"fallback market: {msg}",
                    order_mode="market",
                    entry_price=mkt, stop_loss=sl_m, target=tp_m,
                    reason="Limit failed — market fallback accepted",
                )
                self._traded_keys.add(key)
                self._trades_today += 1
                self._last_order_time = time.monotonic()
            else:
                self.log(f"[ORDER FAIL] Market fallback: {msg}")
                self._record_trade_event(
                    "ORDER_FAIL", sig, volume=volume, dry_run=False,
                    mt5_message=msg, reason=f"Limit and market fallback failed: {msg}",
                )
        else:
            self.log(f"[ORDER FAIL] {msg}")
            self._record_trade_event(
                "ORDER_FAIL", sig, volume=volume, dry_run=False,
                mt5_message=msg, reason=msg,
            )
