"""
broker.py — MetaTrader 5 connection and order execution for live trading.

Requires: pip install MetaTrader5 (Windows, MT5 terminal installed).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
import threading
import time

import logic
from terminal_window import TerminalWindowHider

# MetaTrader5 package could not talk to the terminal: -10001 send failed, -10002 receive
# failed, -10003 IPC init failed, -10004 no IPC, -10005 IPC timeout.
MT5_IPC_ERROR_CODES = frozenset({-10001, -10002, -10003, -10004, -10005})
MT5_AUTH_FAILED = -6
CONNECT_TIMEOUT_MS = 120_000
CONNECT_RETRY_DELAYS_SEC = (3.0, 8.0, 15.0)


def mt5_error_code(err: Any) -> Optional[int]:
    try:
        return int(err[0])
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def is_mt5_ipc_error(err: Any) -> bool:
    return mt5_error_code(err) in MT5_IPC_ERROR_CODES


def explain_mt5_error(err: Any) -> str:
    code = mt5_error_code(err)
    if code in MT5_IPC_ERROR_CODES:
        return (
            "the MT5 terminal did not answer (usually it is still starting or updating, "
            "or Hammer and MT5 do not both run as Administrator / both as normal user)"
        )
    if code == MT5_AUTH_FAILED:
        return "login refused — check the account login, password and server name"
    return ""

# Dashboard timeframe label -> (MT5 constant name, logic/backtest folder label)
TIMEFRAME_MT5_MAP: Dict[str, Tuple[str, str]] = {
    "1h": ("TIMEFRAME_H1", "1hour"),
    "30m": ("TIMEFRAME_M30", "30min"),
    "15m": ("TIMEFRAME_M15", "15min"),
    "10m": ("TIMEFRAME_M10", "10min"),
    "5m": ("TIMEFRAME_M5", "5min"),
    "3m": ("TIMEFRAME_M3", "3min"),
    "1m": ("TIMEFRAME_M1", "1min"),
}

# Bar duration in seconds (for live freshness checks)
TIMEFRAME_SECONDS: Dict[str, int] = {
    "1h": 3600,
    "30m": 1800,
    "15m": 900,
    "10m": 600,
    "5m": 300,
    "3m": 180,
    "1m": 60,
}


@dataclass
class BrokerCredentials:
    terminal_path: str = ""
    login: int = 0
    password: str = ""
    server: str = ""
    # API Accounts: attach to / start the isolated /portable copy (Live desk keeps False)
    portable: bool = False


def resolve_mt5_symbol_name(mt5, symbol: str) -> Optional[str]:
    """
    Find the broker-exact symbol name (e.g. XAUUSD → XAUUSDm).
    Works with any open MetaTrader5 module (fetch or live).
    """
    sym = (symbol or "").strip()
    if not sym or mt5 is None:
        return sym or None
    if mt5.symbol_info(sym) is not None:
        return sym
    wanted = sym.upper().replace("/", "").replace(" ", "")
    candidates: List[str] = []
    try:
        all_syms = mt5.symbols_get(group="*")
    except Exception:
        all_syms = mt5.symbols_get()
    if all_syms:
        for info in all_syms:
            name = getattr(info, "name", "") or ""
            if name.upper().replace("/", "") == wanted:
                return name
        for info in all_syms:
            name = getattr(info, "name", "") or ""
            nu = name.upper().replace("/", "").replace(".", "")
            if nu.startswith(wanted) or wanted.startswith(nu):
                candidates.append(name)
        for suffix in ("m", ".m", "_m", "M", ".i", ".pro", ".", "#"):
            trial = sym + suffix
            if mt5.symbol_info(trial) is not None:
                return trial
        # Common gold aliases when user types XAUUSD but broker lists GOLD / XAUUSDm
        if wanted in ("XAUUSD", "GOLD", "XAUUSDM"):
            for trial in ("XAUUSD", "XAUUSDm", "XAUUSD.", "XAUUSD#", "GOLD", "GOLDm", "GOLD."):
                if mt5.symbol_info(trial) is not None:
                    return trial
            for info in all_syms:
                name = getattr(info, "name", "") or ""
                nu = name.upper()
                if "XAU" in nu or nu.startswith("GOLD"):
                    candidates.append(name)
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            for c in candidates:
                if c.upper().replace(".", "").startswith(wanted):
                    return c
            return candidates[0]
    return None


def ensure_mt5_symbol_visible(mt5, symbol: str) -> Tuple[bool, str]:
    """Enable symbol in Market Watch. Returns (ok, message)."""
    resolved = resolve_mt5_symbol_name(mt5, symbol)
    if not resolved:
        return (
            False,
            f"Symbol '{symbol}' not found on this broker. "
            "Use the exact name from MT5 Market Watch (e.g. XAUUSD vs XAUUSDm).",
        )
    info = mt5.symbol_info(resolved)
    if info is None:
        return False, f"Symbol '{resolved}' unavailable."
    if not info.visible and not mt5.symbol_select(resolved, True):
        return False, f"Could not enable '{resolved}' in Market Watch."
    return True, resolved


class MT5Broker:
    """Thin wrapper around MetaTrader5 Python API."""

    def __init__(self):
        self._mt5: Any = None
        self._connected = False
        # Shared by every live slot on this broker — MT5 Python is process-global.
        self.api_lock = threading.RLock()
        self._window_hider = TerminalWindowHider()
        # Last credentials that connected — used to reconnect when the terminal stops answering.
        self._creds: Optional[BrokerCredentials] = None
        self._sleep: Callable[[float], None] = time.sleep

    @property
    def is_connected(self) -> bool:
        return self._connected and self._mt5 is not None

    @property
    def can_reconnect(self) -> bool:
        return self._creds is not None

    @property
    def raw_mt5(self):
        """Underlying MetaTrader5 module when connected (process-global)."""
        return self._mt5 if self.is_connected else None

    def connect(
        self,
        creds: BrokerCredentials,
        log: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        try:
            import MetaTrader5 as mt5
        except ImportError:
            return False, (
                "MetaTrader5 package not installed. On Windows run:\n"
                "    pip install MetaTrader5"
            )

        self._close()
        if creds is not self._creds:
            # A new login that fails must never let auto-reconnect fall back to the old account.
            self._creds = None

        path = (creds.terminal_path or "").strip()
        init_kwargs: Dict[str, Any] = {"timeout": CONNECT_TIMEOUT_MS}
        if path:
            init_kwargs["path"] = path
        login_in_initialize = False
        if path and creds.portable:
            init_kwargs["portable"] = True
            if creds.login:
                # API accounts: the fresh terminal logs straight into this account on start.
                init_kwargs.update(
                    login=int(creds.login),
                    password=creds.password or "",
                    server=(creds.server or "").strip(),
                )
                login_in_initialize = True
            # Before initialize(): it may start the terminal itself and wait for it to boot.
            self._window_hider.start(path)

        attempts = len(CONNECT_RETRY_DELAYS_SEC) + 1
        ok, err, stage = False, None, "initialize()"
        for attempt in range(1, attempts + 1):
            ok, err, stage = self._initialize_and_login(
                mt5, init_kwargs, creds, login=bool(creds.login) and not login_in_initialize,
            )
            if ok:
                break
            try:
                mt5.shutdown()
            except Exception:
                pass
            if not is_mt5_ipc_error(err) or attempt == attempts:
                break
            delay = CONNECT_RETRY_DELAYS_SEC[attempt - 1]
            if log is not None:
                log(
                    f"MT5 {stage}: {err} — {explain_mt5_error(err)}. "
                    f"Retrying in {delay:g}s (try {attempt + 1}/{attempts})…"
                )
            self._sleep(delay)
        if not ok:
            self._window_hider.stop()
            tries = f" after {attempt} tries" if attempt > 1 else ""
            hint = explain_mt5_error(err)
            return False, f"MT5 {stage} failed{tries}: {err}" + (f" — {hint}." if hint else "")

        self._mt5 = mt5
        self._connected = True
        self._creds = creds
        info = mt5.account_info()
        if info is not None:
            return True, f"Connected — account {info.login} @ {info.server}"
        return True, "Connected to MT5 terminal."

    @staticmethod
    def _initialize_and_login(mt5, init_kwargs, creds: BrokerCredentials, *, login: bool):
        if not mt5.initialize(**init_kwargs):
            return False, mt5.last_error(), "initialize()"
        if login:
            authorized = mt5.login(
                login=int(creds.login),
                password=creds.password or "",
                server=(creds.server or "").strip() or None,
                timeout=CONNECT_TIMEOUT_MS,
            )
            if not authorized:
                return False, mt5.last_error(), "login"
        return True, None, ""

    def link_lost(self) -> bool:
        """True when the terminal stopped answering (IPC error, terminal closed or crashed)."""
        if self._mt5 is None:
            return self._creds is not None
        try:
            if is_mt5_ipc_error(self._mt5.last_error()):
                return True
            return self._mt5.terminal_info() is None
        except Exception:
            return True

    def reconnect(self, log: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
        """Reconnect with the last working credentials (shared by every slot on this broker)."""
        with self.api_lock:
            creds = self._creds
            if creds is None:
                return False, "never connected — nothing to reconnect"
            if self.is_connected and not self.link_lost():
                return True, "already reconnected"
            return self.connect(creds, log=log)

    def disconnect(self) -> None:
        self._close()
        self._creds = None

    def _close(self) -> None:
        self._window_hider.stop()
        if self._mt5 is not None:
            try:
                self._mt5.shutdown()
            except Exception:
                pass
        self._mt5 = None
        self._connected = False

    def account_info_dict(self) -> Dict[str, Any]:
        if not self.is_connected:
            return {}
        info = self._mt5.account_info()
        if info is None:
            return {}
        return {
            "login": info.login,
            "server": info.server,
            "balance": info.balance,
            "equity": info.equity,
            "margin_free": info.margin_free,
            "currency": info.currency,
            "trade_mode": getattr(info, "trade_mode", None),
        }

    def account_is_demo(self) -> Optional[bool]:
        """True if demo account, False if real/live, None if unknown."""
        if not self.is_connected:
            return None
        info = self._mt5.account_info()
        if info is None:
            return None
        # MT5: 0 = demo, 2 = real (contest = 1)
        mode = int(getattr(info, "trade_mode", -1))
        if mode == 0:
            return True
        if mode == 2:
            return False
        return None

    def spread_points(self, symbol: str) -> Optional[float]:
        if not self.is_connected:
            return None
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None
        info = self._mt5.symbol_info(resolved)
        tick = self._mt5.symbol_info_tick(resolved)
        if info is None or tick is None or info.point <= 0:
            return None
        return (float(tick.ask) - float(tick.bid)) / float(info.point)

    def get_tick_prices(self, symbol: str) -> Optional[Tuple[float, float]]:
        """Current (bid, ask) after resolving symbol."""
        if not self.is_connected:
            return None
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None
        tick = self._mt5.symbol_info_tick(resolved)
        if tick is None:
            return None
        return float(tick.bid), float(tick.ask)

    def symbol_point(self, symbol: str) -> Optional[float]:
        if not self.is_connected:
            return None
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None
        info = self._mt5.symbol_info(resolved)
        if info is None:
            return None
        pt = float(getattr(info, "point", 0.0) or 0.0)
        return pt if pt > 0 else None

    def ensure_symbol(self, symbol: str) -> Tuple[bool, str]:
        ok, msg, _resolved = self.resolve_and_ensure_symbol(symbol)
        return ok, msg

    def resolve_symbol_name(self, symbol: str) -> Optional[str]:
        """Find broker-exact symbol name (e.g. XAUUSD → XAUUSDm)."""
        if not self.is_connected:
            return (symbol or "").strip() or None
        return resolve_mt5_symbol_name(self._mt5, symbol)

    def resolve_and_ensure_symbol(self, symbol: str) -> Tuple[bool, str, str]:
        """Resolve broker symbol name and enable it in Market Watch."""
        if not self.is_connected:
            return False, "Not connected.", (symbol or "").strip()
        requested = (symbol or "").strip()
        if not requested:
            return False, "Symbol is empty.", requested
        ok, resolved_or_msg = ensure_mt5_symbol_visible(self._mt5, requested)
        if not ok:
            return False, resolved_or_msg, requested
        resolved = resolved_or_msg
        note = f" (resolved from {requested})" if resolved != requested else ""
        return True, f"Symbol ready: {resolved}{note}", resolved

    @staticmethod
    def _rate_bar_time(r) -> datetime:
        return datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _merge_tick_into_forming(
        forming: logic.Candle,
        tick,
        *,
        forming_age_sec: float,
        tf_sec: int,
    ) -> logic.Candle:
        """
        Update ONLY the open forming bar from the latest tick.
        Never applied to closed/historical bars. Skipped when the forming bar
        timestamp is stale (e.g. market closed) to avoid monster candles.

        Close prefers **bid** so the forming bar matches MT5 `copy_rates` OHLC
        (bid series) and the terminal chart — not ask/last, which made live
        "current price" look several points off the chart on CFDs/crypto.
        """
        if tick is None:
            return forming
        if forming_age_sec > tf_sec * 2:
            return forming
        bid = float(getattr(tick, "bid", 0) or 0)
        ask = float(getattr(tick, "ask", 0) or 0)
        last = float(getattr(tick, "last", 0) or 0)
        # Bid-first to stay consistent with closed bars from copy_rates.
        if bid > 0:
            close_px = bid
        elif last > 0:
            close_px = last
        elif ask > 0:
            close_px = ask
        else:
            return forming
        hi_candidates = [forming.high, forming.open, close_px]
        lo_candidates = [forming.low, forming.open, close_px]
        if bid > 0:
            hi_candidates.append(bid)
            lo_candidates.append(bid)
        if ask > 0:
            hi_candidates.append(ask)
            lo_candidates.append(ask)
        if last > 0:
            hi_candidates.append(last)
            lo_candidates.append(last)
        return logic.Candle(
            timestamp=forming.timestamp,
            open=forming.open,
            high=max(hi_candidates),
            low=min(lo_candidates),
            close=close_px,
            volume=forming.volume,
        )

    @staticmethod
    def _split_mt5_rates(rates) -> Tuple[Any, List[Any]]:
        """
        MT5 Python returns bars sorted by open time ascending.
        The forming (current) bar is the one with the latest open time.
        """
        if rates is None or len(rates) == 0:
            raise ValueError("empty rates")
        if len(rates) == 1:
            return rates[0], []
        by_time = sorted(rates, key=lambda r: int(r["time"]))
        forming_r = by_time[-1]
        closed_rs = by_time[:-1]
        return forming_r, closed_rs

    def fetch_rates(
        self,
        symbol: str,
        timeframe_label: str,
        count: int = 400,
    ) -> Tuple[List[logic.Candle], Optional[logic.Candle], str, Dict[str, Any]]:
        """
        Returns (closed_candles chronological, forming_candle, error_msg, meta).
        Forming bar = latest open time in the MT5 array (ascending). Meta includes bid/ask and freshness.
        """
        meta: Dict[str, Any] = {}
        if not self.is_connected:
            return [], None, "Not connected.", meta
        ok, msg, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return [], None, msg, meta
        sym = resolved
        if timeframe_label not in TIMEFRAME_MT5_MAP:
            return [], None, f"Unknown timeframe: {timeframe_label}", meta
        tf_name, _ = TIMEFRAME_MT5_MAP[timeframe_label]
        tf_const = getattr(self._mt5, tf_name)
        tf_sec = TIMEFRAME_SECONDS.get(timeframe_label, 60)

        if not self._mt5.symbol_select(sym, True):
            return [], None, f"Could not select symbol {sym} in Market Watch.", meta

        tick = self._mt5.symbol_info_tick(sym)
        if tick is not None:
            meta["bid"] = float(tick.bid)
            meta["ask"] = float(tick.ask)
            meta["tick_time"] = datetime.fromtimestamp(
                int(getattr(tick, "time", 0) or 0), tz=timezone.utc,
            ).replace(tzinfo=None)

        def _to_candle(r) -> logic.Candle:
            ts = self._rate_bar_time(r)
            try:
                vol = float(r["tick_volume"])
            except (KeyError, ValueError, IndexError):
                vol = 0.0
            return logic.Candle(
                timestamp=ts,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=vol,
            )

        rates = self._mt5.copy_rates_from_pos(sym, tf_const, 0, count)
        rates_source = "copy_rates_from_pos"
        if rates is None or len(rates) == 0:
            now_utc = datetime.now(timezone.utc)
            rates = self._mt5.copy_rates_from(sym, tf_const, now_utc, count)
            rates_source = "copy_rates_from"
        meta["rates_source"] = rates_source
        if rates is None or len(rates) == 0:
            err = self._mt5.last_error()
            return [], None, f"No rates for {sym} {timeframe_label}: {err}", meta

        try:
            forming_r_probe, _ = self._split_mt5_rates(rates)
            forming_ts = self._rate_bar_time(forming_r_probe)
        except ValueError:
            forming_ts = self._rate_bar_time(rates[-1])
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        forming_age = (now_naive - forming_ts).total_seconds()
        meta["forming_bar_time"] = forming_ts
        meta["forming_age_sec"] = forming_age
        meta["server_now_utc"] = now_naive

        if forming_age > tf_sec * 3:
            meta["stale_warning"] = (
                f"Forming bar time {forming_ts} looks stale vs UTC now "
                f"(age {forming_age:.0f}s). Check MT5 quotes / symbol {sym}."
            )

        try:
            forming_r, closed_rs = self._split_mt5_rates(rates)
        except ValueError:
            return [], None, f"No rates for {sym} {timeframe_label}.", meta

        forming = _to_candle(forming_r)
        forming = self._merge_tick_into_forming(
            forming, tick, forming_age_sec=forming_age, tf_sec=tf_sec,
        )
        if forming_age > tf_sec * 2:
            meta["forming_tick_merge_skipped"] = True
        meta["forming_close"] = forming.close
        closed = [_to_candle(r) for r in closed_rs]
        invalid = [c.timestamp for c in closed if not logic.candle_ohlc_valid(c)]
        if invalid:
            meta["invalid_closed_bars"] = invalid[-5:]
        if closed and not logic.candle_ohlc_valid(closed[-1]):
            return (
                [],
                forming,
                f"Last closed bar has invalid OHLC ({closed[-1].timestamp}) — skipped.",
                meta,
            )
        if not logic.candle_ohlc_valid(forming):
            meta["invalid_forming_bar"] = True
        if closed:
            meta["last_closed_time"] = closed[-1].timestamp
            meta["last_closed_close"] = closed[-1].close
        bid = meta.get("bid")
        if bid is not None and closed:
            meta["tick_vs_last_closed"] = float(bid) - float(closed[-1].close)
        return closed, forming, "", meta

    def fetch_rates_legacy(
        self, symbol: str, timeframe_label: str, count: int = 400,
    ) -> Tuple[List[logic.Candle], Optional[logic.Candle], str]:
        closed, forming, err, _meta = self.fetch_rates(symbol, timeframe_label, count)
        return closed, forming, err

    def count_open_positions(self, symbol: str, magic: int) -> int:
        if not self.is_connected:
            return 0
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return 0
        positions = self._mt5.positions_get(symbol=resolved)
        if positions is None:
            return 0
        return sum(1 for p in positions if int(p.magic) == int(magic))

    def list_open_positions_for_magic(
        self, symbol: str, magic: int,
    ) -> List[Dict[str, Any]]:
        """Open positions matching symbol+magic (for exit alerts)."""
        if not self.is_connected:
            return []
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return []
        with self.api_lock:
            positions = self._mt5.positions_get(symbol=resolved)
        if positions is None:
            return []
        buy_type = int(getattr(self._mt5, "POSITION_TYPE_BUY", 0))
        out: List[Dict[str, Any]] = []
        for p in positions:
            if int(getattr(p, "magic", 0) or 0) != int(magic):
                continue
            pos_type = int(getattr(p, "type", 0) or 0)
            out.append({
                "ticket": int(getattr(p, "ticket", 0) or 0),
                "symbol": str(getattr(p, "symbol", resolved) or resolved),
                "magic": int(getattr(p, "magic", 0) or 0),
                "volume": float(getattr(p, "volume", 0) or 0),
                "price_open": float(getattr(p, "price_open", 0) or 0),
                "price_current": float(getattr(p, "price_current", 0) or 0),
                "sl": float(getattr(p, "sl", 0) or 0),
                "tp": float(getattr(p, "tp", 0) or 0),
                "profit": float(getattr(p, "profit", 0) or 0),
                "direction": "BUY" if pos_type == buy_type else "SELL",
            })
        return out

    def list_pending_orders_for_magic(
        self, symbol: str, magic: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Pending (unfilled) orders for symbol+magic. None when the query itself failed."""
        if not self.is_connected:
            return None
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None
        with self.api_lock:
            orders = self._mt5.orders_get(symbol=resolved)
        if orders is None:
            return None
        mt5 = self._mt5
        kinds = {
            int(getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)): ("BUY", "limit"),
            int(getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3)): ("SELL", "limit"),
            int(getattr(mt5, "ORDER_TYPE_BUY_STOP", 4)): ("BUY", "stop"),
            int(getattr(mt5, "ORDER_TYPE_SELL_STOP", 5)): ("SELL", "stop"),
        }
        out: List[Dict[str, Any]] = []
        for o in orders:
            if int(getattr(o, "magic", 0) or 0) != int(magic):
                continue
            otype = int(getattr(o, "type", -1))
            direction, kind = kinds.get(otype, ("", ""))
            setup = int(getattr(o, "time_setup", 0) or 0)
            out.append({
                "ticket": int(getattr(o, "ticket", 0) or 0),
                "symbol": str(getattr(o, "symbol", resolved) or resolved),
                "type": otype,
                "direction": direction,
                "kind": kind,
                "price_open": float(getattr(o, "price_open", 0) or 0),
                "sl": float(getattr(o, "sl", 0) or 0),
                "tp": float(getattr(o, "tp", 0) or 0),
                "volume": float(getattr(o, "volume_current", 0) or getattr(o, "volume_initial", 0) or 0),
                # Same clock as bar timestamps (broker server time, naive)
                "time_setup": (
                    datetime.fromtimestamp(setup, tz=timezone.utc).replace(tzinfo=None) if setup else None
                ),
            })
        return out

    def position_for_order(self, symbol: str, magic: int, order_ticket: int) -> Optional[Dict[str, Any]]:
        """Open position created by a (pending) order ticket, else None."""
        if not self.is_connected or not order_ticket:
            return None
        ok, _, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None
        with self.api_lock:
            positions = self._mt5.positions_get(symbol=resolved)
        buy_type = int(getattr(self._mt5, "POSITION_TYPE_BUY", 0))
        for p in positions or ():
            if int(getattr(p, "magic", 0) or 0) != int(magic):
                continue
            if int(getattr(p, "identifier", 0) or 0) != int(order_ticket) and int(
                getattr(p, "ticket", 0) or 0
            ) != int(order_ticket):
                continue
            return {
                "ticket": int(getattr(p, "ticket", 0) or 0),
                "price_open": float(getattr(p, "price_open", 0) or 0),
                "sl": float(getattr(p, "sl", 0) or 0),
                "tp": float(getattr(p, "tp", 0) or 0),
                "volume": float(getattr(p, "volume", 0) or 0),
                "time_msc": int(getattr(p, "time_msc", 0) or int(getattr(p, "time", 0) or 0) * 1000),
                "direction": "BUY" if int(getattr(p, "type", 0) or 0) == buy_type else "SELL",
            }
        return None

    def close_position_ticket(
        self, position_ticket: int, deviation: int = 30, comment: str = "HammerAuto",
    ) -> Tuple[bool, str]:
        """Market-close one open position by ticket."""
        if not self.is_connected:
            return False, "Not connected."
        with self.api_lock:
            positions = self._mt5.positions_get(ticket=int(position_ticket))
            if not positions:
                return False, f"Position #{int(position_ticket)} not found."
            ok, err = self._market_close_position(positions[0], deviation, comment)
        return (True, f"Position #{int(position_ticket)} closed") if ok else (False, err)

    def cancel_pending_order(self, ticket: int) -> Tuple[bool, str]:
        """Delete one pending order (TRADE_ACTION_REMOVE)."""
        if not self.is_connected:
            return False, "Not connected."
        mt5 = self._mt5
        request = {"action": mt5.TRADE_ACTION_REMOVE, "order": int(ticket)}
        with self.api_lock:
            result = mt5.order_send(request)
            if result is None:
                return False, f"order_send failed: {mt5.last_error()}"
        if result.retcode == mt5.TRADE_RETCODE_DONE:
            return True, f"Pending order #{int(ticket)} cancelled"
        return False, f"Cancel #{int(ticket)} rejected: {result.retcode} — {result.comment}"

    def lookup_closed_deal_for_position(
        self,
        position_ticket: int,
        *,
        lookback_hours: float = 48.0,
    ) -> Optional[Dict[str, Any]]:
        """
        Find the closing deal for a position ticket via history_deals_get.
        Returns exit price, profit, and a short reason when available.
        """
        if not self.is_connected or not position_ticket:
            return None
        mt5 = self._mt5
        try:
            from datetime import timedelta

            now = datetime.now()
            start = now - timedelta(hours=max(1.0, float(lookback_hours)))
            with self.api_lock:
                deals = None
                selected_by_position = False
                if hasattr(mt5, "history_deals_get"):
                    try:
                        deals = mt5.history_deals_get(position=int(position_ticket))
                        selected_by_position = deals is not None
                    except TypeError:
                        deals = None
                    if deals is None:
                        mt5.history_select(start, now)
                        deals = mt5.history_deals_get(start, now)
            if not deals:
                return None
            entry_out = int(getattr(mt5, "DEAL_ENTRY_OUT", 1))
            entry_inout = int(getattr(mt5, "DEAL_ENTRY_INOUT", 2))
            reason_map = {
                int(getattr(mt5, "DEAL_REASON_SL", -1)): "Stop loss",
                int(getattr(mt5, "DEAL_REASON_TP", -1)): "Take profit",
                int(getattr(mt5, "DEAL_REASON_SO", -1)): "Stop out",
                int(getattr(mt5, "DEAL_REASON_CLIENT", -1)): "Manual / client",
                int(getattr(mt5, "DEAL_REASON_EXPERT", -1)): "Expert advisor",
            }
            best = None
            for d in deals:
                pos_id = int(getattr(d, "position_id", 0) or 0)
                if not selected_by_position and pos_id and pos_id != int(position_ticket):
                    continue
                entry = int(getattr(d, "entry", -1))
                if entry not in (entry_out, entry_inout) and entry != 1:
                    continue
                reason_code = int(getattr(d, "reason", -1))
                best = {
                    "ticket": int(getattr(d, "ticket", 0) or 0),
                    "price": float(getattr(d, "price", 0) or 0),
                    "profit": float(getattr(d, "profit", 0) or 0),
                    "volume": float(getattr(d, "volume", 0) or 0),
                    "symbol": str(getattr(d, "symbol", "") or ""),
                    "reason": reason_map.get(reason_code, "Closed"),
                    "time": str(getattr(d, "time", "") or ""),
                }
            return best
        except Exception:
            return None

    def close_positions_for_magics(
        self, magics: List[int], deviation: int = 30,
    ) -> Tuple[int, int, str]:
        """Market-close open positions whose magic is in magics. Returns (closed, failed, detail)."""
        if not self.is_connected:
            return 0, 0, "Not connected."
        wanted = {int(m) for m in magics}
        if not wanted:
            return 0, 0, "No magics."
        with self.api_lock:
            positions = self._mt5.positions_get()
            if positions is None:
                return 0, 0, f"positions_get failed: {self._mt5.last_error()}"
            closed = 0
            failed = 0
            notes: List[str] = []
            for p in list(positions):
                if int(getattr(p, "magic", 0) or 0) not in wanted:
                    continue
                ok, err = self._market_close_position(p, deviation, "HammerFlatten")
                if ok:
                    closed += 1
                    notes.append(f"closed #{int(p.ticket)} {p.symbol}")
                else:
                    failed += 1
                    notes.append(f"#{int(p.ticket)} {err}")
            detail = "; ".join(notes) if notes else "No matching open positions."
            return closed, failed, detail

    def _market_close_position(self, p, deviation: int, comment: str) -> Tuple[bool, str]:
        """Close one open position at market. Returns (ok, error)."""
        symbol = str(p.symbol)
        tick = self._mt5.symbol_info_tick(symbol)
        if tick is None:
            return False, "no tick"
        if int(p.type) == getattr(self._mt5, "POSITION_TYPE_BUY", 0):
            order_type = self._mt5.ORDER_TYPE_SELL
            price = float(tick.bid)
        else:
            order_type = self._mt5.ORDER_TYPE_BUY
            price = float(tick.ask)
        last_err = "close failed"
        filling_modes = self._filling_modes_for_symbol(self._mt5.symbol_info(symbol))
        for type_filling in filling_modes or [getattr(self._mt5, "ORDER_FILLING_IOC", 1)]:
            request = {
                "action": self._mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(p.volume),
                "type": order_type,
                "position": int(p.ticket),
                "price": price,
                "deviation": int(deviation),
                "magic": int(p.magic),
                "comment": comment[:31],
                "type_time": self._mt5.ORDER_TIME_GTC,
                "type_filling": type_filling,
            }
            result = self._mt5.order_send(request)
            if result is not None and result.retcode == self._mt5.TRADE_RETCODE_DONE:
                return True, ""
            last_err = str(result.retcode if result else self._mt5.last_error())
        return False, last_err

    def _filling_modes_for_symbol(self, sym_info) -> List[int]:
        """Broker-supported order filling modes, most preferred first."""
        mt5 = self._mt5
        modes: List[int] = []
        filling = int(getattr(sym_info, "filling_mode", 0) or 0)
        candidates = (
            (getattr(mt5, "SYMBOL_FILLING_FOK", 1), getattr(mt5, "ORDER_FILLING_FOK", 0)),
            (getattr(mt5, "SYMBOL_FILLING_IOC", 2), getattr(mt5, "ORDER_FILLING_IOC", 1)),
            (getattr(mt5, "SYMBOL_FILLING_RETURN", 4), getattr(mt5, "ORDER_FILLING_RETURN", 2)),
        )
        for flag, order_fill in candidates:
            if order_fill and (filling & flag):
                modes.append(order_fill)
        if not modes:
            for order_fill in (
                getattr(mt5, "ORDER_FILLING_IOC", None),
                getattr(mt5, "ORDER_FILLING_FOK", None),
                getattr(mt5, "ORDER_FILLING_RETURN", None),
            ):
                if order_fill is not None:
                    modes.append(order_fill)
        # de-dupe preserving order
        seen = set()
        out: List[int] = []
        for m in modes:
            if m not in seen:
                seen.add(m)
                out.append(m)
        return out

    def _normalize_volume(self, sym_info, volume: float) -> float:
        volume = max(sym_info.volume_min, min(sym_info.volume_max, float(volume)))
        step = float(sym_info.volume_step or 0.01)
        if step > 0:
            volume = round(volume / step) * step
        return float(round(volume, 8))

    def _normalize_price(self, sym_info, price: float) -> float:
        digits = int(getattr(sym_info, "digits", 5) or 5)
        return round(float(price), digits)

    def terminal_allows_trading(self) -> Tuple[bool, str]:
        if not self.is_connected:
            return False, "Not connected."
        term = self._mt5.terminal_info()
        if term is None:
            return False, "MT5 terminal_info() unavailable."
        if not getattr(term, "trade_allowed", True):
            return False, (
                "AutoTrading disabled in MT5 — click 'Algo Trading' on the toolbar "
                "or Tools → Options → Expert Advisors → Allow algorithmic trading."
            )
        if getattr(term, "dlls_allowed", True) is False:
            return False, "DLL imports disabled in MT5 terminal settings."
        return True, ""

    def _symbol_allows_trading(self, sym_info) -> Tuple[bool, str]:
        if sym_info is None:
            return False, "Symbol info unavailable."
        mode = int(getattr(sym_info, "trade_mode", 4) or 4)
        disabled = getattr(self._mt5, "SYMBOL_TRADE_MODE_DISABLED", 0)
        close_only = getattr(self._mt5, "SYMBOL_TRADE_MODE_CLOSEONLY", 3)
        if mode == disabled:
            return False, "Symbol trading is disabled on this broker."
        if mode == close_only:
            return False, "Symbol is close-only — new entries not allowed."
        return True, ""

    def _prepare_sl_tp(
        self,
        sym_info,
        direction: logic.TradeDirection,
        ref_price: float,
        sl: float,
        tp: float,
    ) -> Tuple[float, float, Optional[str]]:
        """Normalize prices and enforce broker minimum stop distance (trade_stops_level)."""
        sl_n = self._normalize_price(sym_info, float(sl)) if sl else 0.0
        tp_n = self._normalize_price(sym_info, float(tp)) if tp else 0.0
        ref = float(ref_price)
        point = float(getattr(sym_info, "point", 0.0) or 0.0)
        stops_level = int(getattr(sym_info, "trade_stops_level", 0) or 0)
        if point <= 0 or stops_level <= 0:
            return sl_n, tp_n, None
        min_dist = stops_level * point
        if direction == logic.TradeDirection.BUY:
            if sl_n > 0 and (ref - sl_n) < min_dist - point * 0.01:
                return sl_n, tp_n, (
                    f"Stop loss too close to price for {getattr(sym_info, 'name', '?')} "
                    f"(broker min {stops_level} points)."
                )
            if tp_n > 0 and (tp_n - ref) < min_dist - point * 0.01:
                return sl_n, tp_n, (
                    f"Take profit too close to price (broker min {stops_level} points)."
                )
        else:
            if sl_n > 0 and (sl_n - ref) < min_dist - point * 0.01:
                return sl_n, tp_n, (
                    f"Stop loss too close to price (broker min {stops_level} points)."
                )
            if tp_n > 0 and (ref - tp_n) < min_dist - point * 0.01:
                return sl_n, tp_n, (
                    f"Take profit too close to price (broker min {stops_level} points)."
                )
        return sl_n, tp_n, None

    def _coerce_stops_to_broker(
        self,
        sym_info,
        direction: logic.TradeDirection,
        ref_price: float,
        sl: float,
        tp: float,
    ) -> Tuple[float, float]:
        """Widen SL/TP outward to satisfy trade_stops_level (avoids MT5 retcode 10016)."""
        sl_n = self._normalize_price(sym_info, float(sl)) if sl else 0.0
        tp_n = self._normalize_price(sym_info, float(tp)) if tp else 0.0
        ref = float(ref_price)
        point = float(getattr(sym_info, "point", 0.0) or 0.0)
        stops_level = int(getattr(sym_info, "trade_stops_level", 0) or 0)
        if point <= 0 or stops_level <= 0:
            return sl_n, tp_n
        min_dist = stops_level * point + point * 2
        if direction == logic.TradeDirection.BUY:
            if sl_n > 0 and (ref - sl_n) < min_dist:
                sl_n = self._normalize_price(sym_info, ref - min_dist)
            if tp_n > 0 and (tp_n - ref) < min_dist:
                tp_n = self._normalize_price(sym_info, ref + min_dist)
        else:
            if sl_n > 0 and (sl_n - ref) < min_dist:
                sl_n = self._normalize_price(sym_info, ref + min_dist)
            if tp_n > 0 and (ref - tp_n) < min_dist:
                tp_n = self._normalize_price(sym_info, ref - min_dist)
        return sl_n, tp_n

    @staticmethod
    def _stop_check_price(direction: logic.TradeDirection, tick) -> float:
        """MT5 triggers a BUY's SL/TP on the bid and a SELL's on the ask."""
        if direction == logic.TradeDirection.BUY:
            return float(tick.bid)
        return float(tick.ask)

    @staticmethod
    def _stops_already_crossed(
        direction: logic.TradeDirection, tick, sl: float, tp: float,
    ) -> Optional[str]:
        """Reason text when the live quote is already at/through SL or TP (e.g. wide spread)."""
        bid, ask = float(tick.bid), float(tick.ask)
        spread = f"spread {ask - bid:.5g}"
        if direction == logic.TradeDirection.BUY:
            if sl and float(sl) >= bid:
                return (
                    f"Stop loss {float(sl)} is at/above bid {bid} ({spread}) — "
                    "price is already through the stop, trade skipped."
                )
            if tp and float(tp) <= bid:
                return (
                    f"Take profit {float(tp)} is at/below bid {bid} ({spread}) — "
                    "target already reached, trade skipped."
                )
        else:
            if sl and float(sl) <= ask:
                return (
                    f"Stop loss {float(sl)} is at/below ask {ask} ({spread}) — "
                    "price is already through the stop, trade skipped."
                )
            if tp and float(tp) >= ask:
                return (
                    f"Take profit {float(tp)} is at/above ask {ask} ({spread}) — "
                    "target already reached, trade skipped."
                )
        return None

    def _find_own_position(self, symbol: str, magic: int, order_id: Optional[int]):
        """The position opened by order_id, else the newest position with this magic."""
        positions = self._mt5.positions_get(symbol=symbol)
        own = [p for p in (positions or ()) if int(getattr(p, "magic", 0) or 0) == int(magic)]
        if not own:
            return None
        if order_id:
            for p in own:
                if int(getattr(p, "ticket", 0) or 0) == int(order_id) or int(
                    getattr(p, "identifier", 0) or 0
                ) == int(order_id):
                    return p
        return max(
            own,
            key=lambda p: (
                int(getattr(p, "time_msc", 0) or 0),
                int(getattr(p, "time", 0) or 0),
                int(getattr(p, "ticket", 0) or 0),
            ),
        )

    def _set_position_sl_tp(self, p, sl: float, tp: float) -> Tuple[bool, str]:
        request = {
            "action": self._mt5.TRADE_ACTION_SLTP,
            "position": int(p.ticket),
            "symbol": str(p.symbol),
            "sl": float(sl),
            "tp": float(tp),
            "magic": int(p.magic),
        }
        result = self._mt5.order_send(request)
        if result is None:
            return False, f"SLTP modify failed: {self._mt5.last_error()}"
        if result.retcode == self._mt5.TRADE_RETCODE_DONE:
            return True, f"SL/TP set on position #{int(p.ticket)}"
        return False, f"SLTP rejected: {result.retcode} — {result.comment}"

    def _protect_or_close_position(
        self,
        symbol: str,
        magic: int,
        order_id: Optional[int],
        direction: logic.TradeDirection,
        sl: float,
        tp: float,
        deviation: int,
    ) -> Tuple[bool, str]:
        """
        A market order filled without SL/TP: attach them now, or close the position.
        Returns (True, note) only when the position is protected by a stop loss.
        """
        oid = f"#{order_id}" if order_id else "(no ticket)"
        p = self._find_own_position(symbol, magic, order_id)
        if p is None:
            return False, (
                f"DANGER: order {oid} filled without SL/TP and the position was not found "
                "to protect it — check MT5 now."
            )
        tick = self._mt5.symbol_info_tick(symbol)
        sym_info = self._mt5.symbol_info(symbol)
        if tick is None or sym_info is None:
            why = "no tick / symbol info to place the stop"
        else:
            why = self._stops_already_crossed(direction, tick, sl, tp) or ""
            if not why:
                sl2, tp2 = self._coerce_stops_to_broker(
                    sym_info, direction, self._stop_check_price(direction, tick), sl, tp,
                )
                ok, msg = self._set_position_sl_tp(p, sl2, tp2)
                if ok:
                    return True, f"{msg} after fill (SL={sl2} TP={tp2})"
                why = msg
        closed, err = self._market_close_position(p, deviation, "HammerNoSL")
        if closed:
            return False, (
                f"Order {oid} filled but SL/TP could not be attached ({why}) — "
                "position closed immediately so it never runs without a stop loss."
            )
        return False, (
            f"DANGER: order {oid} is OPEN WITHOUT STOP LOSS — SL/TP attach failed ({why}) "
            f"and auto-close failed ({err}). Close it in MT5 now."
        )

    def _compute_limit_price(
        self,
        sym_info,
        direction: logic.TradeDirection,
        entry_price: float,
        offset_points: float,
    ) -> float:
        point = float(getattr(sym_info, "point", 0.0) or 0.0)
        offset = float(offset_points) * point
        if direction == logic.TradeDirection.BUY:
            return self._normalize_price(sym_info, entry_price - offset)
        return self._normalize_price(sym_info, entry_price + offset)

    def limit_price_with_offset(
        self,
        symbol: str,
        direction: logic.TradeDirection,
        base_price: float,
        offset_points: float,
    ) -> Tuple[Optional[float], str]:
        if not self.is_connected:
            return None, "Not connected."
        ok, msg, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok:
            return None, msg
        sym_info = self._mt5.symbol_info(resolved)
        if sym_info is None:
            return None, f"Symbol {resolved} unavailable."
        price = self._compute_limit_price(sym_info, direction, float(base_price), offset_points)
        return price, resolved

    def send_trade_order(
        self,
        symbol: str,
        direction: logic.TradeDirection,
        volume: float,
        sl: float,
        tp: float,
        magic: int,
        *,
        order_mode: str = "market",
        limit_price: Optional[float] = None,
        limit_offset_points: float = 0.0,
        comment: str = "HammerLive",
        deviation: int = 20,
    ) -> Tuple[bool, str, Optional[int]]:
        mode = (order_mode or "market").strip().lower()
        if mode not in ("market", "limit_entry", "limit_offset", "stop_entry"):
            return False, f"Unknown order_mode {order_mode!r}.", None
        if mode == "market":
            return self.send_market_order(
                symbol, direction, volume, sl, tp, magic,
                comment=comment, deviation=deviation,
            )
        if limit_price is None:
            return False, "Pending order requires a price (strategy entry).", None
        lp = float(limit_price)
        if mode == "stop_entry":
            return self.send_stop_order(
                symbol, direction, volume, lp, sl, tp, magic,
                comment=comment, deviation=deviation,
            )
        if mode == "limit_offset":
            sym_info = self._mt5.symbol_info(symbol) if self.is_connected else None
            if sym_info is None:
                return False, f"Symbol {symbol} unavailable.", None
            lp = self._compute_limit_price(sym_info, direction, lp, limit_offset_points)
        return self.send_limit_order(
            symbol, direction, volume, lp, sl, tp, magic,
            comment=comment, deviation=deviation,
        )

    def send_market_order(
        self,
        symbol: str,
        direction: logic.TradeDirection,
        volume: float,
        sl: float,
        tp: float,
        magic: int,
        comment: str = "HammerLive",
        deviation: int = 20,
    ) -> Tuple[bool, str, Optional[int]]:
        if not self.is_connected:
            return False, "Not connected.", None

        ok_term, term_msg = self.terminal_allows_trading()
        if not ok_term:
            return False, term_msg, None

        ok_sym, msg, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok_sym:
            return False, msg, None
        symbol = resolved

        sym_info = self._mt5.symbol_info(symbol)
        if sym_info is None:
            return False, f"Symbol {symbol} unavailable.", None

        ok_trade, trade_msg = self._symbol_allows_trading(sym_info)
        if not ok_trade:
            return False, trade_msg, None

        tick = self._mt5.symbol_info_tick(symbol)
        if tick is None:
            return False, "No tick data.", None

        if direction == logic.TradeDirection.BUY:
            order_type = self._mt5.ORDER_TYPE_BUY
            price = float(tick.ask)
        else:
            order_type = self._mt5.ORDER_TYPE_SELL
            price = float(tick.bid)

        volume = self._normalize_volume(sym_info, volume)
        if volume < float(sym_info.volume_min):
            return False, f"Volume {volume} below symbol minimum {sym_info.volume_min}.", None

        crossed = self._stops_already_crossed(direction, tick, sl, tp)
        if crossed:
            return False, crossed, None
        stop_ref = self._stop_check_price(direction, tick)
        sl, tp, stop_err = self._prepare_sl_tp(sym_info, direction, stop_ref, sl, tp)
        if stop_err:
            sl, tp = self._coerce_stops_to_broker(sym_info, direction, stop_ref, sl, tp)
            sl, tp, stop_err = self._prepare_sl_tp(sym_info, direction, stop_ref, sl, tp)
            if stop_err:
                return False, stop_err, None

        filling_modes = self._filling_modes_for_symbol(sym_info)
        last_err = "No filling mode available"
        retcode_unsupported = getattr(self._mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
        retcode_invalid_stops = getattr(self._mt5, "TRADE_RETCODE_INVALID_STOPS", 10016)

        for type_filling in filling_modes:
            request = {
                "action": self._mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": volume,
                "type": order_type,
                "price": price,
                "sl": float(sl),
                "tp": float(tp),
                "deviation": deviation,
                "magic": int(magic),
                "comment": comment[:31],
                "type_time": self._mt5.ORDER_TIME_GTC,
                "type_filling": type_filling,
            }

            result = self._mt5.order_send(request)
            if result is None:
                last_err = f"order_send failed: {self._mt5.last_error()}"
                continue

            if result.retcode == self._mt5.TRADE_RETCODE_DONE:
                order_id = int(getattr(result, "order", 0) or getattr(result, "deal", 0) or 0)
                return True, f"Order placed #{order_id} vol={volume} @ {price} SL={sl} TP={tp}", order_id or None

            last_err = f"Order rejected: {result.retcode} — {result.comment}"
            if result.retcode == retcode_invalid_stops:
                sl2, tp2 = self._coerce_stops_to_broker(sym_info, direction, stop_ref, sl, tp)
                request["sl"] = float(sl2)
                request["tp"] = float(tp2)
                request["type_filling"] = type_filling
                result2 = self._mt5.order_send(request)
                if result2 and result2.retcode == self._mt5.TRADE_RETCODE_DONE:
                    oid = int(getattr(result2, "order", 0) or getattr(result2, "deal", 0) or 0)
                    return True, f"Order placed #{oid} @ {price} (widened SL/TP)", oid or None
                # Some brokers only accept stops after the fill: enter without SL/TP, then
                # attach them — the position is closed at once if they cannot be attached.
                request["sl"] = 0.0
                request["tp"] = 0.0
                result3 = self._mt5.order_send(request)
                if result3 and result3.retcode == self._mt5.TRADE_RETCODE_DONE:
                    oid = int(getattr(result3, "order", 0) or getattr(result3, "deal", 0) or 0)
                    ok_sl, msg_sl = self._protect_or_close_position(
                        symbol, magic, oid or None, direction, sl2, tp2, deviation,
                    )
                    if ok_sl:
                        return True, f"Order #{oid} @ {price}; {msg_sl}", oid or None
                    return False, msg_sl, oid or None
            if result.retcode != retcode_unsupported:
                return False, last_err, None

        return False, (
            f"{last_err}. Enable Algo Trading in MT5 (toolbar) and check symbol is tradable."
        ), None

    def send_limit_order(
        self,
        symbol: str,
        direction: logic.TradeDirection,
        volume: float,
        limit_price: float,
        sl: float,
        tp: float,
        magic: int,
        comment: str = "HammerLive",
        deviation: int = 20,
    ) -> Tuple[bool, str, Optional[int]]:
        return self._send_pending_order(
            "limit", symbol, direction, volume, limit_price, sl, tp, magic,
            comment=comment, deviation=deviation,
        )

    def send_stop_order(
        self,
        symbol: str,
        direction: logic.TradeDirection,
        volume: float,
        stop_price: float,
        sl: float,
        tp: float,
        magic: int,
        comment: str = "HammerLive",
        deviation: int = 20,
    ) -> Tuple[bool, str, Optional[int]]:
        """Breakout entry: BUY STOP above ask / SELL STOP below bid."""
        return self._send_pending_order(
            "stop", symbol, direction, volume, stop_price, sl, tp, magic,
            comment=comment, deviation=deviation,
        )

    def modify_position_stops(self, ticket: int, symbol: str, sl: float, tp: float) -> Tuple[bool, str]:
        """Move SL/TP for an open MT5 position without changing its volume."""
        if not self.is_connected:
            return False, "Not connected."
        request = {
            "action": self._mt5.TRADE_ACTION_SLTP, "position": int(ticket),
            "symbol": str(symbol), "sl": float(sl), "tp": float(tp),
        }
        result = self._mt5.order_send(request)
        if result is not None and result.retcode == self._mt5.TRADE_RETCODE_DONE:
            return True, "Stop updated"
        return False, str(getattr(result, "comment", "MT5 rejected stop update"))

    def _send_pending_order(
        self,
        kind: str,
        symbol: str,
        direction: logic.TradeDirection,
        volume: float,
        limit_price: float,
        sl: float,
        tp: float,
        magic: int,
        comment: str = "HammerLive",
        deviation: int = 20,
    ) -> Tuple[bool, str, Optional[int]]:
        is_stop = kind == "stop"
        label = "Stop" if is_stop else "Limit"
        if not self.is_connected:
            return False, "Not connected.", None

        ok_term, term_msg = self.terminal_allows_trading()
        if not ok_term:
            return False, term_msg, None

        ok_sym, msg, resolved = self.resolve_and_ensure_symbol(symbol)
        if not ok_sym:
            return False, msg, None
        symbol = resolved

        sym_info = self._mt5.symbol_info(symbol)
        if sym_info is None:
            return False, f"Symbol {symbol} unavailable.", None

        ok_trade, trade_msg = self._symbol_allows_trading(sym_info)
        if not ok_trade:
            return False, trade_msg, None

        tick = self._mt5.symbol_info_tick(symbol)
        if tick is None:
            return False, "No tick data.", None

        price = self._normalize_price(sym_info, limit_price)
        if is_stop:
            if direction == logic.TradeDirection.BUY:
                order_type = self._mt5.ORDER_TYPE_BUY_STOP
                if price <= float(tick.ask):
                    return False, f"Buy stop price {price} must be above ask {tick.ask}.", None
            else:
                order_type = self._mt5.ORDER_TYPE_SELL_STOP
                if price >= float(tick.bid):
                    return False, f"Sell stop price {price} must be below bid {tick.bid}.", None
        elif direction == logic.TradeDirection.BUY:
            order_type = self._mt5.ORDER_TYPE_BUY_LIMIT
            if price >= float(tick.ask):
                return False, (
                    f"Buy limit price {price} must be below ask {tick.ask}. "
                    "Use Market or adjust offset."
                ), None
        else:
            order_type = self._mt5.ORDER_TYPE_SELL_LIMIT
            if price <= float(tick.bid):
                return False, (
                    f"Sell limit price {price} must be above bid {tick.bid}. "
                    "Use Market or adjust offset."
                ), None

        volume = self._normalize_volume(sym_info, volume)
        if volume < float(sym_info.volume_min):
            return False, f"Volume {volume} below symbol minimum {sym_info.volume_min}.", None

        sl, tp, stop_err = self._prepare_sl_tp(sym_info, direction, price, sl, tp)
        if stop_err:
            sl, tp = self._coerce_stops_to_broker(sym_info, direction, price, sl, tp)
            sl, tp, stop_err = self._prepare_sl_tp(sym_info, direction, price, sl, tp)
            if stop_err:
                return False, stop_err, None

        filling_modes = self._filling_modes_for_symbol(sym_info)
        last_err = "No filling mode available"
        retcode_unsupported = getattr(self._mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
        retcode_invalid_stops = getattr(self._mt5, "TRADE_RETCODE_INVALID_STOPS", 10016)

        for type_filling in filling_modes:
            request = {
                "action": self._mt5.TRADE_ACTION_PENDING,
                "symbol": symbol,
                "volume": volume,
                "type": order_type,
                "price": price,
                "sl": float(sl),
                "tp": float(tp),
                "deviation": deviation,
                "magic": int(magic),
                "comment": comment[:31],
                "type_time": self._mt5.ORDER_TIME_GTC,
                "type_filling": type_filling,
            }
            result = self._mt5.order_send(request)
            if result is None:
                last_err = f"order_send failed: {self._mt5.last_error()}"
                continue
            if result.retcode == self._mt5.TRADE_RETCODE_DONE:
                order_id = int(getattr(result, "order", 0) or 0)
                return True, f"{label} order placed #{order_id} @ {price} vol={volume} SL={sl} TP={tp}", order_id or None
            last_err = f"{label} rejected: {result.retcode} — {result.comment}"
            if result.retcode == retcode_invalid_stops:
                sl2, tp2 = self._coerce_stops_to_broker(sym_info, direction, price, sl, tp)
                request["sl"] = float(sl2)
                request["tp"] = float(tp2)
                result2 = self._mt5.order_send(request)
                if result2 and result2.retcode == self._mt5.TRADE_RETCODE_DONE:
                    oid = int(getattr(result2, "order", 0) or 0)
                    return True, f"{label} placed #{oid} @ {price} (widened SL/TP)", oid or None
            if result.retcode != retcode_unsupported:
                return False, last_err, None

        return False, f"{last_err}. Check {label.lower()} price vs market.", None
