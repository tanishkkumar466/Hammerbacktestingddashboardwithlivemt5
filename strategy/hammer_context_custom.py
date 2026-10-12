"""
hammer_context_custom.py (strategy/hammer_context_custom.py)
===========================================================
Context tab → Custom mode for Hammer with candles / Hammer with candle 35%.

Standard mode (the default) never reaches this module: it keeps the original
"every prior close ≥ signal low (BUY) / ≤ signal high (SELL)" check in
hammer_context_core.prior_closes_ok_for_buy/sell.

Custom, per side (BUY and SELL have separate settings), over the N prior candles
-N … -1 (N = Prior candles to check):

  price source     open / high / low / close / hl2 / body_mid replaces "close".
  hammer check     every price(-k) ≥ signal low (BUY) / ≤ signal high (SELL).
  chain            staircase toward the signal candle:
                     BUY  price(-N) ≥ … ≥ price(-1)   (lower and lower)
                     SELL price(-N) ≤ … ≤ price(-1)   (higher and higher)
                   a step that moves the wrong way is a violation (equal is fine).
    max_violations   wrong-way steps allowed out of the N−1 steps.
    last_k_strict    the last K steps before the signal allow no violation
                     (K above N−1 means every step).
    min_net_move     BUY price(-N) − price(-1) / SELL price(-1) − price(-N) must be
                     ≥ this price distance (0 = off). N = 1 has no move (0).

N = 0 → no context check, same as Standard.

Example (BUY, N=5, close, max_violations=1, min_net_move=3):
  closes 4340, 4338, 4339, 4334, 4331 → one wrong-way step (-4→-3: 4338→4339)
  ≤ 1 allowed, net move 4340 − 4331 = 9 ≥ 3 → pass. max_violations=0 → fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

MODE_STANDARD = "standard"
MODE_CUSTOM = "custom"
MODES = (MODE_STANDARD, MODE_CUSTOM)

PRICE_SOURCES = ("close", "open", "high", "low", "hl2", "body_mid")
PRICE_SOURCE_LABELS = {
    "close": "Close", "open": "Open", "high": "High", "low": "Low",
    "hl2": "HL2 (high+low)/2", "body_mid": "Body mid (open+close)/2",
}

REASON_PREFIX = "Custom context"
EPS = 1e-9

SIDE_DEFAULTS: Dict[str, Any] = {
    "ctx_price_source": "close",
    "ctx_hammer_check": True,
    "ctx_chain": False,
    "ctx_max_violations": 0,
    "ctx_last_k_strict": 0,
    "ctx_min_net_move": 0.0,
}
FIELD_NAMES = ("context_mode",) + tuple(
    f"{side}_{name}" for side in ("buy", "sell") for name in SIDE_DEFAULTS
)
# Preset / session / live-slot "fields" key → HammerContextConfig attribute.
# Missing keys load as the defaults above, i.e. Standard.
PRESET_FIELDS: Dict[str, str] = {"context_mode": "context_mode"}
PRESET_FIELDS.update({
    f"context_{side}_{name[4:]}": f"{side}_{name}" for side in ("buy", "sell") for name in SIDE_DEFAULTS
})


def kwargs_from_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """HammerContextConfig kwargs from saved preset fields (normalize() coerces types)."""
    out: Dict[str, Any] = {"context_mode": MODE_STANDARD}
    for side in ("buy", "sell"):
        for name, default in SIDE_DEFAULTS.items():
            out[f"{side}_{name}"] = default
    for key, attr in PRESET_FIELDS.items():
        if fields.get(key) not in (None, ""):
            out[attr] = fields[key]
    return out


@dataclass(frozen=True)
class SideRule:
    source: str = "close"
    hammer_check: bool = True
    chain: bool = False
    max_violations: int = 0
    last_k_strict: int = 0
    min_net_move: float = 0.0


def coerce_mode(raw) -> str:
    text = str(getattr(raw, "value", raw) or "").strip().lower()
    return text if text in MODES else MODE_STANDARD


def coerce_source(raw) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text.startswith("hl2"):
        return "hl2"
    if text.startswith("body"):
        return "body_mid"
    return text if text in PRICE_SOURCES else "close"


def _bool(raw, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _non_neg_int(raw) -> int:
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return 0


def _non_neg_float(raw) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return val if val == val and val > 0 else 0.0


def normalize(config) -> None:
    """Coerce the Custom fields on a HammerContextConfig in place (called from __post_init__)."""
    config.context_mode = coerce_mode(getattr(config, "context_mode", MODE_STANDARD))
    for side in ("buy", "sell"):
        setattr(config, f"{side}_ctx_price_source", coerce_source(getattr(config, f"{side}_ctx_price_source", "close")))
        for name in ("ctx_hammer_check", "ctx_chain"):
            key = f"{side}_{name}"
            setattr(config, key, _bool(getattr(config, key, SIDE_DEFAULTS[name]), SIDE_DEFAULTS[name]))
        for name in ("ctx_max_violations", "ctx_last_k_strict"):
            key = f"{side}_{name}"
            setattr(config, key, _non_neg_int(getattr(config, key, 0)))
        key = f"{side}_ctx_min_net_move"
        setattr(config, key, _non_neg_float(getattr(config, key, 0.0)))


def is_custom(config) -> bool:
    return coerce_mode(getattr(config, "context_mode", MODE_STANDARD)) == MODE_CUSTOM


def side_rule(config, is_buy: bool) -> SideRule:
    side = "buy" if is_buy else "sell"
    g = lambda name: getattr(config, f"{side}_{name}", SIDE_DEFAULTS[name])
    return SideRule(
        source=coerce_source(g("ctx_price_source")),
        hammer_check=_bool(g("ctx_hammer_check"), True),
        chain=_bool(g("ctx_chain"), False),
        max_violations=_non_neg_int(g("ctx_max_violations")),
        last_k_strict=_non_neg_int(g("ctx_last_k_strict")),
        min_net_move=_non_neg_float(g("ctx_min_net_move")),
    )


def price_of(candle, source: str) -> float:
    o, h, l, c = float(candle.open), float(candle.high), float(candle.low), float(candle.close)
    if source == "open":
        return o
    if source == "high":
        return h
    if source == "low":
        return l
    if source == "hl2":
        return (h + l) / 2.0
    if source == "body_mid":
        return (o + c) / 2.0
    return c


def evaluate(candles: Sequence, signal_index: int, lookback: int, rule: SideRule, is_buy: bool) -> Dict[str, Any]:
    """Every number behind the Custom decision for one side on one signal bar."""
    n = max(0, min(int(lookback), signal_index))
    signal = candles[signal_index]
    level = float(signal.low if is_buy else signal.high)
    idx = list(range(signal_index - n, signal_index))
    prices = [price_of(candles[j], rule.source) for j in idx]
    out: Dict[str, Any] = {
        "is_buy": is_buy, "rule": rule, "lookback": n, "level": level,
        "indices": idx, "offsets": [j - signal_index for j in idx], "prices": prices,
        "hammer_fails": [], "steps": [], "violations": 0, "last_k": 0,
        "last_k_fails": [], "net_move": 0.0, "ok": True, "failures": [],
    }
    if n <= 0:
        return out
    if rule.hammer_check:
        for off, p in zip(out["offsets"], prices):
            if (p < level) if is_buy else (p > level):
                out["hammer_fails"].append((off, p))
    if rule.chain:
        steps = []
        for k in range(1, n):
            a, b = prices[k - 1], prices[k]
            ok = (b <= a) if is_buy else (b >= a)
            steps.append((out["offsets"][k - 1], out["offsets"][k], a, b, ok))
        out["steps"] = steps
        out["violations"] = sum(1 for s in steps if not s[4])
        k_strict = min(rule.last_k_strict, len(steps))
        out["last_k"] = k_strict
        out["last_k_fails"] = [s for s in steps[len(steps) - k_strict:] if not s[4]] if k_strict else []
        out["net_move"] = (prices[0] - prices[-1]) if is_buy else (prices[-1] - prices[0])
    fails: List[str] = []
    src = rule.source
    if out["hammer_fails"]:
        word, cmp_word = ("low", "below") if is_buy else ("high", "above")
        bad = ", ".join(f"{o} {src} {p:.2f}" for o, p in out["hammer_fails"])
        fails.append(f"hammer {word} check: {bad} {cmp_word} signal {word} {level:.2f}")
    if rule.chain:
        wrong = "up" if is_buy else "down"
        bad_steps = [s for s in out["steps"] if not s[4]]
        if out["violations"] > rule.max_violations:
            detail = ", ".join(f"{a}→{b} {pa:.2f}→{pb:.2f} {wrong}" for a, b, pa, pb, _ in bad_steps)
            fails.append(f"chain {out['violations']} violation(s) > allowed {rule.max_violations} ({detail})")
        if out["last_k_fails"]:
            detail = ", ".join(f"{a}→{b} {pa:.2f}→{pb:.2f} {wrong}" for a, b, pa, pb, _ in out["last_k_fails"])
            fails.append(f"last {out['last_k']} step(s) must be strict: {detail}")
        if rule.min_net_move > 0 and out["net_move"] + EPS < rule.min_net_move:
            first, last = out["offsets"][0], out["offsets"][-1]
            fails.append(
                f"net move {first}→{last} {out['net_move']:.2f} < required {rule.min_net_move:g}"
            )
    out["failures"] = fails
    out["ok"] = not fails
    return out


def summary(ev: Dict[str, Any]) -> str:
    """One line: what passed, with the numbers (used in rejection reasons and logs)."""
    rule: SideRule = ev["rule"]
    name = "BUY" if ev["is_buy"] else "SELL"
    parts = [f"{REASON_PREFIX} {name} [{rule.source}]"]
    if ev["lookback"] <= 0:
        return parts[0] + ": no prior candles (lookback 0)"
    if ev["failures"]:
        parts.append("FAIL " + "; ".join(ev["failures"]))
    checks = []
    if rule.hammer_check and not ev["hammer_fails"]:
        checks.append(f"hammer {'low' if ev['is_buy'] else 'high'} ok")
    if rule.chain:
        checks.append(f"chain {ev['violations']}/{rule.max_violations} violation(s)")
        if rule.min_net_move > 0:
            checks.append(f"net move {ev['net_move']:.2f} vs {rule.min_net_move:g}")
    if not rule.hammer_check and not rule.chain:
        checks.append("no checks on (hammer check and chain both off)")
    if checks:
        parts.append(" | ".join(checks))
    return ": ".join(parts[:2]) + ((" | " + parts[2]) if len(parts) > 2 else "")


def check(candles: Sequence, signal_index: int, config, is_buy: bool) -> Tuple[bool, str]:
    """Custom context decision for one side. Reason is '' on pass."""
    ev = evaluate(candles, signal_index, int(getattr(config, "lookback_candles", 0) or 0),
                  side_rule(config, is_buy), is_buy)
    return (True, "") if ev["ok"] else (False, summary(ev))


def describe_side(config, is_buy: bool) -> str:
    """Plain-English Custom rule for one side (Preview, run log, info text)."""
    n = int(getattr(config, "lookback_candles", 0) or 0)
    if n <= 0:
        return "no prior-candle context (lookback=0)"
    r = side_rule(config, is_buy)
    src = PRICE_SOURCE_LABELS.get(r.source, r.source).split(" ")[0].lower()
    parts = []
    if r.hammer_check:
        parts.append(f"each of {n} prior {src}(s) {'≥ signal low' if is_buy else '≤ signal high'}")
    if r.chain:
        trend = "lower and lower" if is_buy else "higher and higher"
        chain = f"{src} {trend} from -{n} to -1 (max {r.max_violations} wrong-way step(s)"
        if r.last_k_strict:
            chain += f", last {min(r.last_k_strict, max(0, n - 1))} strict"
        if r.min_net_move > 0:
            chain += f", net move ≥ {r.min_net_move:g}"
        parts.append(chain + ")")
    if not parts:
        return f"Custom: no prior-candle checks on ({n} candles, hammer check and chain off)"
    return f"Custom lookback={n}: " + " + ".join(parts)


def manifest_label(block: Dict[str, Any]) -> str:
    """'Context: Standard (lookback 5)' / 'Context: Custom lookback 5 — BUY close chain … | SELL …'."""
    if not block:
        return ""
    n = block.get("lookback_candles", 0)
    if block.get("mode") != MODE_CUSTOM:
        return f"Context: Standard (lookback {n})"
    sides = []
    for side in ("buy", "sell"):
        s = block.get(side) or {}
        bits = [s.get("price_source", "close")]
        if s.get("hammer_check"):
            bits.append("hammer " + ("low" if side == "buy" else "high"))
        if s.get("chain"):
            chain = f"chain ≤{s.get('max_violations', 0)} wrong"
            if s.get("last_k_strict"):
                chain += f", last {s['last_k_strict']} strict"
            if s.get("min_net_move"):
                chain += f", net ≥{s['min_net_move']:g}"
            bits.append(chain)
        sides.append(f"{side.upper()} " + " + ".join(bits))
    return f"Context: Custom lookback {n} — " + " | ".join(sides)


def manifest_block(config) -> Dict[str, Any]:
    """What Context mode a run used (run manifest / run details)."""
    block: Dict[str, Any] = {"mode": coerce_mode(getattr(config, "context_mode", MODE_STANDARD)),
                             "lookback_candles": int(getattr(config, "lookback_candles", 0) or 0)}
    if block["mode"] == MODE_CUSTOM:
        for side, is_buy in (("buy", True), ("sell", False)):
            r = side_rule(config, is_buy)
            block[side] = {
                "price_source": r.source, "hammer_check": r.hammer_check, "chain": r.chain,
                "max_violations": r.max_violations, "last_k_strict": r.last_k_strict,
                "min_net_move": r.min_net_move,
            }
    return block
