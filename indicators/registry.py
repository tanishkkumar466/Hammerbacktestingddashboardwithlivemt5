"""Catalog of indicators — extend this dict when adding new ones."""

# Backtest filter behavior is implemented in indicators/filter.py
# (_supertrend_passes, _vwap_passes, _rolling_vwap_passes, _rsi_passes, _macd_passes, _adx_passes). Change rules
# there; keep this registry in sync so the dashboard shows the same text.

INDICATOR_REGISTRY = {
    "supertrend": {
        "label": "SuperTrend",
        "description": "ATR-based trend line; optional filter after hammer signals are found.",
        "config_key": "supertrend",
        "filter_rules": [
            "Every BUY: SuperTrend must be bullish (green) and close must be above the SuperTrend line.",
            "Every SELL: SuperTrend must be bearish (red) and close must be below the SuperTrend line.",
            "Applies to all shapes (classic, inverted, doji) — a SELL while SuperTrend is green is always rejected.",
        ],
        "filter_fn": "_supertrend_passes",
    },
    "vwap": {
        "label": "VWAP",
        "description": "Session VWAP (resets daily, like TradingView); optional trade filter vs price.",
        "config_key": "vwap",
        "filter_rules": [
            "Every BUY: close must be above VWAP; below VWAP → trade rejected.",
            "Every SELL: close must be below VWAP; above VWAP → trade rejected.",
            "Applies to all shapes (classic, inverted, doji). VWAP resets at the start of each day.",
        ],
        "filter_fn": "_vwap_passes",
    },
    "rolling_vwap": {
        "label": "Rolling VWAP",
        "description": (
            "VWAP over the last N bars (does not reset each day). "
            "Period is in bars of the timeframe you backtest or trade."
        ),
        "config_key": "rolling_vwap",
        "filter_rules": [
            "Every BUY: close must be above Rolling VWAP; at or below → trade rejected.",
            "Every SELL: close must be below Rolling VWAP; at or above → trade rejected.",
            "Applies to all shapes (classic, inverted, doji). First (period − 1) bars are warmup.",
        ],
        "filter_fn": "_rolling_vwap_passes",
    },
    "rsi": {
        "label": "RSI",
        "description": (
            "Wilder RSI on close (default 14). Set BUY if RSI is above a level "
            "and SELL if RSI is below a (separate) level."
        ),
        "config_key": "rsi",
        "filter_rules": [
            "Every BUY: RSI must be above the Buy-if-above level (default 50).",
            "Every SELL: RSI must be below the Sell-if-below level (default 60).",
            "Applies to all shapes. First `period` bars are warmup (no RSI yet).",
        ],
        "filter_fn": "_rsi_passes",
    },
    "macd": {
        "label": "MACD",
        "description": (
            "MACD on close (default 12 / 26 / 9). Pick the rule and whether values follow "
            "TradingView (signal = EMA) or MT5 (signal = SMA)."
        ),
        "config_key": "macd",
        "filter_rules": [
            "Rule “MACD line vs signal line”: BUY needs MACD above signal; SELL needs MACD below signal.",
            "Rule “MACD line vs zero”: BUY needs MACD above 0; SELL needs MACD below 0.",
            "Rule “Signal line AND zero”: both of the above must hold.",
            "Rule “Crossed signal line recently”: BUY needs MACD to have crossed above signal within the "
            "last N candles (and still be above); SELL is the mirror.",
            "Checked on the signal candle. First slow + signal − 1 bars are warmup (no MACD yet).",
        ],
        "filter_fn": "_macd_passes",
    },
    "adx": {
        "label": "ADX",
        "description": (
            "ADX (Wilder, default 14) measures trend strength (not direction); +DI / −DI show "
            "which side is stronger. Use it to skip hammers in strong trends, in dead markets, "
            "or to require the trend direction."
        ),
        "config_key": "adx",
        "filter_rules": [
            "Min ADX (0 = off): the trade needs ADX at or above this (skip dead, flat markets).",
            "Max ADX (0 = off): the trade needs ADX at or below this (skip hammers that fight a strong trend).",
            "DI rule “With the trade”: BUY needs +DI above −DI; SELL needs −DI above +DI.",
            "DI rule “Against the trade”: BUY needs −DI above +DI (reversal after a fall); SELL the mirror.",
            "Checked on the signal candle. First 2 × period − 1 bars are warmup (no ADX yet).",
        ],
        "filter_fn": "_adx_passes",
    },
}

INDICATOR_FILTER_LOGIC_FILE = "indicators/filter.py"
INDICATOR_COMBINE_HELP = (
    "When two or more indicators are added and “Apply trade filter” is on:\n"
    "• ALL — every enabled filter must pass.\n"
    "• ANY — at least one enabled filter must pass."
)


def list_indicator_ids():
    return list(INDICATOR_REGISTRY.keys())


def format_filter_rules_for_display(ind_id: str) -> str:
    meta = INDICATOR_REGISTRY.get(ind_id, {})
    lines = meta.get("filter_rules") or []
    fn = meta.get("filter_fn", "")
    body = "\n".join(f"• {line}" for line in lines)
    if fn:
        body += f"\n\n(Code: {INDICATOR_FILTER_LOGIC_FILE} → {fn})"
    return body
