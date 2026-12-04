"""Context tab Standard | Custom (Hammer with candles / Hammer with candle 35%)."""

import hashlib
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import hammer_context_logic as hc
from live import engine as live
import trade_explain
from indicators.config import IndicatorStackConfig
from logic import Candle, TimeframeSetting, TradeDirection
from strategy import hammer_context_custom as custom
from strategy import hammer_with_candles_35_logic as hwc35
from strategy import hammer_with_candles_logic as hwc

T0 = datetime(2026, 9, 1, 0, 0)
TF = {"1h": TimeframeSetting(2.0, 500.0)}


def _bar(i, o, h, l, c):
    return Candle(T0 + timedelta(hours=i), o, h, l, c)


def _closes(closes):
    """Prior candles with the given closes (open a bit above, wicks around)."""
    return [_bar(i, c + 0.6, c + 1.0, c - 1.0, c) for i, c in enumerate(closes)]


def _ev(prior, signal, is_buy, **rule):
    candles = list(prior) + [signal]
    return custom.evaluate(candles, len(prior), len(prior), custom.SideRule(**rule), is_buy)


BUY_SIGNAL = _bar(99, 4330.0, 4333.5, 4320.0, 4332.0)    # signal low 4320
SELL_SIGNAL = _bar(99, 4342.0, 4350.0, 4339.6, 4340.0)   # signal high 4350

WORKED = [4340.0, 4338.0, 4339.0, 4334.0, 4331.0]


# ------------------------------------------------------------------ worked example

@pytest.mark.parametrize("allowed, ok", [(1, True), (0, False)])
def test_worked_example_buy_close_one_violation(allowed, ok):
    ev = _ev(_closes(WORKED), BUY_SIGNAL, True, hammer_check=False, chain=True,
             max_violations=allowed, min_net_move=3.0)
    assert ev["violations"] == 1
    assert ev["net_move"] == pytest.approx(9.0)
    assert [s[4] for s in ev["steps"]] == [True, False, True, True]
    assert ev["ok"] is ok
    if not ok:
        reason = custom.summary(ev)
        assert reason.startswith("Custom context BUY [close]")
        assert "1 violation(s) > allowed 0" in reason
        assert "-4→-3 4338.00→4339.00 up" in reason


# ------------------------------------------------------------------ strict staircase

@pytest.mark.parametrize("is_buy, closes, ok", [
    (True, [4340, 4338, 4336, 4334, 4331], True),     # lower and lower
    (True, [4340, 4338, 4338, 4334, 4331], True),     # equal step is fine
    (True, [4340, 4338, 4339, 4334, 4331], False),    # one step up
    (False, [4331, 4334, 4336, 4338, 4340], True),    # higher and higher
    (False, [4331, 4334, 4334, 4338, 4340], True),
    (False, [4331, 4334, 4333, 4338, 4340], False),   # one step down
])
def test_strict_staircase(is_buy, closes, ok):
    sig = BUY_SIGNAL if is_buy else SELL_SIGNAL
    ev = _ev(_closes(closes), sig, is_buy, hammer_check=False, chain=True)
    assert ev["ok"] is ok


# ------------------------------------------------------------------ price source

SOURCE_BARS = [  # BUY wants each source falling toward the signal
    _bar(0, 10.0, 20.0, 1.0, 9.0),
    _bar(1, 11.0, 19.0, 3.0, 7.0),
    _bar(2, 12.0, 18.0, 5.0, 5.0),
]


@pytest.mark.parametrize("source, ok", [
    ("open", False),      # 10 → 11 → 12 rises
    ("high", True),       # 20 → 19 → 18
    ("low", False),       # 1 → 3 → 5
    ("close", True),      # 9 → 7 → 5
    ("hl2", False),       # 10.5 → 11 → 11.5
    ("body_mid", True),   # 9.5 → 9 → 8.5
])
def test_each_price_source_changes_the_result(source, ok):
    sig = _bar(3, 4.0, 6.0, 0.0, 5.5)
    ev = _ev(SOURCE_BARS, sig, True, source=source, hammer_check=False, chain=True)
    assert ev["ok"] is ok
    assert ev["prices"] == [custom.price_of(b, source) for b in SOURCE_BARS]


# ------------------------------------------------------------------ tolerances at the edge

TWO_BAD = [100.0, 101.0, 99.0, 100.0, 98.0, 97.0]   # BUY: steps -6→-5 up, -4→-3 up


@pytest.mark.parametrize("allowed, ok", [(2, True), (1, False), (3, True)])
def test_max_violations_edge(allowed, ok):
    ev = _ev(_closes(TWO_BAD), BUY_SIGNAL, True, hammer_check=False, chain=True, max_violations=allowed)
    assert ev["violations"] == 2 and ev["ok"] is ok


LAST_UP = [100.0, 99.0, 98.0, 97.0, 97.5]    # only the last step (-2→-1) goes up
THIRD_LAST_UP = [100.0, 99.0, 99.5, 98.0, 97.0]   # step -4→-3 is the 3rd from last


@pytest.mark.parametrize("closes, k, ok", [
    (LAST_UP, 0, True), (LAST_UP, 1, False),
    (THIRD_LAST_UP, 2, True), (THIRD_LAST_UP, 3, False),
    (THIRD_LAST_UP, 99, False),                 # K above N−1 = every step
])
def test_last_k_strict_edge(closes, k, ok):
    ev = _ev(_closes(closes), BUY_SIGNAL, True, hammer_check=False, chain=True,
             max_violations=1, last_k_strict=k)
    assert ev["violations"] == 1 and ev["ok"] is ok


@pytest.mark.parametrize("is_buy, closes, need, ok", [
    (True, WORKED, 9.0, True), (True, WORKED, 9.01, False), (True, WORKED, 0.0, True),
    (False, [4331.0, 4334.0, 4333.0, 4338.0, 4340.0], 9.0, True),
    (False, [4331.0, 4334.0, 4333.0, 4338.0, 4340.0], 9.01, False),
    (True, [2044.43, 2043.0, 2041.43], 3.0, True),   # 3.0000000000002 in floats
])
def test_min_net_move_edge(is_buy, closes, need, ok):
    sig = BUY_SIGNAL if is_buy else SELL_SIGNAL
    ev = _ev(_closes(closes), sig, is_buy, hammer_check=False, chain=True, max_violations=1, min_net_move=need)
    assert ev["ok"] is ok
    if not ok:
        assert f"< required {need:g}" in custom.summary(ev)


# ------------------------------------------------------------------ hammer check on/off

PIERCE = [4340.0, 4330.0, 4318.0, 4325.0, 4321.0]   # -3 close 4318 below signal low 4320; chain has 1 up step
STAIRS = [4340.0, 4335.0, 4330.0, 4325.0, 4321.0]   # clean chain, all above 4320


@pytest.mark.parametrize("closes, hammer, chain, ok", [
    (PIERCE, True, False, False), (PIERCE, False, False, True),
    (PIERCE, False, True, False), (PIERCE, True, True, False),
    (STAIRS, True, False, True), (STAIRS, False, True, True), (STAIRS, True, True, True),
])
def test_hammer_check_and_chain_combinations(closes, hammer, chain, ok):
    ev = _ev(_closes(closes), BUY_SIGNAL, True, hammer_check=hammer, chain=chain)
    assert ev["ok"] is ok
    if hammer and closes is PIERCE:
        assert "hammer low check: -3 close 4318.00 below signal low 4320.00" in custom.summary(ev)


def test_lookback_zero_and_one():
    assert _ev([], BUY_SIGNAL, True, chain=True, min_net_move=5.0)["ok"] is True
    one = _ev(_closes([4330.0]), BUY_SIGNAL, True, hammer_check=False, chain=True)
    assert one["ok"] and one["steps"] == []
    one_need = _ev(_closes([4330.0]), BUY_SIGNAL, True, hammer_check=False, chain=True, min_net_move=1.0)
    assert not one_need["ok"] and "net move -1→-1 0.00 < required 1" in custom.summary(one_need)


# ------------------------------------------------------------------ engine: synthetic series with hammers

def _series(seed, n=600):
    rng = random.Random(seed)
    out, x = [], 2000.0
    for i in range(n):
        if i % 7 == 6:
            if rng.random() < 0.5:
                o = x
                out.append(_bar(i, o, o + 3.5, o - 10.0, o + 2.0))      # classic green hammer
                x = o + 2.0
            else:
                o = x
                out.append(_bar(i, o, o + 6.0, o - 2.4, o - 2.0))       # inverted red hammer
                x = o - 2.0
            continue
        o = x
        c = o + rng.gauss(0, 2.0)
        out.append(_bar(i, o, max(o, c) + abs(rng.gauss(0, 1.0)), min(o, c) - abs(rng.gauss(0, 1.0)), c))
        x = c
    return out


def _fingerprint(sigs):
    rows = [(str(s.hammer_candle.timestamp), s.direction.value, round(s.entry_price, 6), round(s.stop_loss, 6),
             round(s.target, 6), bool(s.ignored), s.ignore_reason or "") for s in sigs]
    return hashlib.sha256(repr(rows).encode()).hexdigest()


def _standard_runs():
    blob = []
    for seed in (1, 2, 3):
        candles = _series(seed)
        for lb in range(0, 7):
            for wick in (True, False):
                cfg = hc.HammerContextConfig(lookback_candles=lb, buy_require_wick=wick, sell_require_wick=wick,
                                             timeframe_settings=dict(TF), enable_risk_limit=False)
                blob.append(_fingerprint(hc.run_strategy(candles, "1h", cfg)))
    return hashlib.sha256("|".join(blob).encode()).hexdigest()


# Computed with the pre-Custom engine (same series and configs). Standard must never change.
STANDARD_GOLDEN = "c58c5a22da44f9418c72238e01e77b17ce4d658af04ca0037afcf8b8b6dcae1a"


def test_standard_unchanged_golden_snapshot():
    assert _standard_runs() == STANDARD_GOLDEN


def _custom_cfg(**kw):
    base = dict(context_mode="custom", lookback_candles=5, timeframe_settings=dict(TF), enable_risk_limit=False,
                buy_ctx_hammer_check=False, buy_ctx_chain=True, buy_ctx_max_violations=1, buy_ctx_min_net_move=3.0,
                sell_ctx_hammer_check=False, sell_ctx_chain=True, sell_ctx_max_violations=1, sell_ctx_min_net_move=3.0)
    base.update(kw)
    return hc.HammerContextConfig(**base)


def test_custom_with_standard_settings_takes_the_same_trades():
    """Custom + close + hammer check + chain off = the Standard rule (only adds rejection rows)."""
    for seed in (1, 2, 3):
        candles = _series(seed)
        std = hc.HammerContextConfig(lookback_candles=4, timeframe_settings=dict(TF), enable_risk_limit=False)
        cus = _custom_cfg(lookback_candles=4, buy_ctx_hammer_check=True, buy_ctx_chain=False,
                          sell_ctx_hammer_check=True, sell_ctx_chain=False)
        a = [s for s in hc.run_strategy(candles, "1h", std) if not s.ignored]
        b = [s for s in hc.run_strategy(candles, "1h", cus) if not s.ignored]
        assert _fingerprint(a) == _fingerprint(b) and a


def test_standard_records_no_context_rejections_custom_records_them_with_numbers():
    candles = _series(4)
    std = hc.run_strategy(candles, "1h", hc.HammerContextConfig(lookback_candles=5, timeframe_settings=dict(TF),
                                                                 enable_risk_limit=False))
    assert not [s for s in std if s.ignored]
    sigs = hc.run_strategy(candles, "1h", _custom_cfg())
    rejected = [s for s in sigs if s.ignored]
    assert rejected and all(s.ignore_reason.startswith(custom.REASON_PREFIX) for s in rejected)
    for s in rejected:
        i = next(k for k, c in enumerate(candles) if c.timestamp == s.hammer_candle.timestamp)
        is_buy = s.direction == TradeDirection.BUY
        ev = custom.evaluate(candles, i, 5, custom.side_rule(_custom_cfg(), is_buy), is_buy)
        assert not ev["ok"] and s.ignore_reason == custom.summary(ev)
        assert "[close]" in s.ignore_reason and ("violation" in s.ignore_reason or "net move" in s.ignore_reason)


def test_hwc_and_hwc35_share_the_custom_decision():
    candles = _series(5)
    cfg = _custom_cfg()
    a = {(s.hammer_candle.timestamp, s.direction, s.ignored and s.ignore_reason or "")
         for s in hwc.run_strategy(candles, "1h", cfg) if not s.ignored or s.ignore_reason.startswith("Custom")}
    b = {(s.hammer_candle.timestamp, s.direction, s.ignored and s.ignore_reason or "")
         for s in hwc35.run_strategy(candles, "1h", cfg) if not s.ignored or s.ignore_reason.startswith("Custom")}
    assert a == b and a
    assert cfg.entry_pullback_pct == 0.0   # hwc35.prepare_config copied, did not mutate


def test_backtest_and_live_make_the_same_decision():
    candles = _series(6, n=300)
    for ptype, mod in ((hc.PATTERN_TYPE, hwc), (hc.PATTERN_TYPE_35, hwc35)):
        cfg = _custom_cfg()
        bt = {s.hammer_candle.timestamp: (s.direction, s.ignored, s.ignore_reason or "")
              for s in mod.run_strategy(candles, "1h", cfg)}
        lv = {}
        for k in range(6, len(candles) - 1):
            act, ign = live.find_bar_signal_outcome(
                candles[: k + 1], candles[k + 1], "1h", ptype, cfg, IndicatorStackConfig(),
                sessions_enabled=["Asian", "London", "US"],
            )
            for s in (act, ign):
                if s is not None:
                    lv[s.hammer_candle.timestamp] = (s.direction, s.ignored, s.ignore_reason or "")
        custom_bt = {t: v for t, v in bt.items() if not v[1] or v[2].startswith("Custom")}
        custom_lv = {t: v for t, v in lv.items() if not v[1] or v[2].startswith("Custom")}
        assert custom_bt == custom_lv and any(v[1] for v in custom_bt.values()) and any(not v[1] for v in custom_bt.values())


# ------------------------------------------------------------------ presets / config

def test_old_fields_load_as_standard_and_round_trip():
    assert hc.HammerContextConfig().context_mode == "standard"
    assert custom.kwargs_from_fields({})["context_mode"] == "standard"
    old = hc.HammerContextConfig(**custom.kwargs_from_fields({"context_lookback_candles": "5"}))
    assert old.context_mode == "standard" and old.buy_ctx_hammer_check and not old.buy_ctx_chain
    fields = {"context_mode": "custom", "context_buy_price_source": "high", "context_buy_hammer_check": False,
              "context_buy_chain": True, "context_buy_max_violations": "2", "context_buy_last_k_strict": "1",
              "context_buy_min_net_move": "3.5", "context_sell_price_source": "HL2 (high+low)/2"}
    cfg = hc.HammerContextConfig(**custom.kwargs_from_fields(fields))
    assert (cfg.context_mode, cfg.buy_ctx_price_source, cfg.buy_ctx_hammer_check, cfg.buy_ctx_chain,
            cfg.buy_ctx_max_violations, cfg.buy_ctx_last_k_strict, cfg.buy_ctx_min_net_move,
            cfg.sell_ctx_price_source) == ("custom", "high", False, True, 2, 1, 3.5, "hl2")
    block = custom.manifest_block(cfg)
    assert block["buy"]["price_source"] == "high" and block["mode"] == "custom"
    assert custom.manifest_label(block).startswith("Context: Custom lookback 5 — BUY high + chain ≤2 wrong")
    assert custom.manifest_label(custom.manifest_block(old)) == "Context: Standard (lookback 5)"


def test_api_live_slot_builder_reads_custom_and_defaults_to_standard():
    from API import runtime
    base = {"pattern": "Hammer with candles", "fields": {"context_lookback_candles": "5"}}
    assert runtime.build_hammer_context_strategy(base).context_mode == "standard"
    base["fields"].update({"context_mode": "custom", "context_sell_chain": True, "context_sell_max_violations": "1"})
    cfg = runtime.build_hammer_context_strategy(base)
    assert cfg.context_mode == "custom" and cfg.sell_ctx_chain and cfg.sell_ctx_max_violations == 1


def test_trade_details_mark_the_wrong_way_step():
    rows = [{"datetime": c.timestamp, "open": c.open, "high": c.high, "low": c.low, "close": c.close}
            for c in _closes(WORKED) + [BUY_SIGNAL]]
    cfg = _custom_cfg(buy_ctx_max_violations=0)
    rule, ctx = trade_explain.context_candles(rows, 5, 5, True, cfg)
    assert "lower and lower" in rule and "1 violation(s) > allowed 0" in rule
    assert [c["ok"] for c in ctx] == [True, True, False, True, True]
    assert ctx[2]["note"] == "step up"
    std_rule, std = trade_explain.context_candles(rows, 5, 5, True)
    assert std_rule.startswith("BUY: every close ≥ signal low") and all(c["ok"] for c in std)


def _worked_trade_explanation(cfg):
    import polars as pl
    entry = _bar(100, 4332.0, 4334.0, 4330.0, 4333.0)
    candles = pl.DataFrame([{"datetime": c.timestamp, "open": c.open, "high": c.high, "low": c.low, "close": c.close}
                            for c in _closes(WORKED) + [BUY_SIGNAL, entry]])
    trade = {"direction": "BUY", "signal_time": BUY_SIGNAL.timestamp, "entry_time": entry.timestamp,
             "exit_model": "worst_case", "outcome": "STILL_OPEN", "entry_order_type": "MARKET",
             "entry_price": 4332.0, "stop_loss": 4319.0, "target": 4360.0}
    return trade_explain.explain_trade(trade, candles, context_lookback=5, context_config=cfg)


@pytest.mark.parametrize("allowed", [1, 0])
def test_trade_inspect_shows_every_custom_number(allowed):
    cfg = _custom_cfg(buy_ctx_hammer_check=True, buy_ctx_max_violations=allowed)
    ex = _worked_trade_explanation(cfg)
    assert [c["step"] for c in ex.context] == [None, pytest.approx(-2.0), pytest.approx(1.0),
                                               pytest.approx(-5.0), pytest.approx(-3.0)]
    check = dict(ex.context_check)
    assert check["Mode"] == "Custom — BUY settings"
    assert "wrong-way steps allowed " + str(allowed) in check["Settings"] and "min net move 3" in check["Settings"]
    assert check["Hammer low check"] == "lowest close 4,331.00 at -1 ≥ signal low 4,320.00 (by 11.00) → OK"
    assert check["Net move"] == "close(-5) 4,340.00 − close(-1) 4,331.00 = 9.00 ≥ 3 → OK"
    assert "1 wrong-way of 4 step(s) (-4→-3 4338.00→4339.00)" in check["Chain (lower and lower)"]
    ctx_math = ex.checks[0]
    assert ctx_math[1].startswith("Context rule (Custom, 5 candles) passes")
    if allowed:
        assert check["Result"].startswith("PASS") and ctx_math[0]
        assert ex.context[2]["ok"] and ex.context[2]["allowed"] and "allowed: 1 of 1" in ex.context[2]["note"]
    else:
        assert check["Result"].startswith("FAIL — chain 1 violation(s) > allowed 0") and not ctx_math[0]
        assert not ex.context[2]["ok"] and not ex.context[2]["allowed"]
    text, html = ex.to_text(), ex.to_html()
    assert "Context check:" in text and "step +1.00" in text
    assert "<th>Step</th>" in html and "Net move" in html and "+1.00" in html


def test_trade_inspect_standard_context_check_unchanged_table():
    ex = _worked_trade_explanation(None)
    check = dict(ex.context_check)
    assert check["Mode"] == "Standard" and check["Result"].startswith("PASS")
    assert "Every close ≥ signal low" in check and "Chain (lower and lower)" not in check
    assert all(c["step"] is None for c in ex.context) and "<th>Step</th>" not in ex.to_html()
    assert ex.checks[0] == (True, "Context rule (Standard, 5 candles) passes on the candles before the signal "
                                  "— required for any trade in the ledger")


def test_dashboard_custom_settings_save_load_and_old_preset_is_standard():
    import copy
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    import dashboard

    dashboard.BacktestDashboard._restore_session_state = lambda self: None
    dashboard.BacktestDashboard._save_session_state = lambda self, force=False: None
    app = QApplication.instance() or QApplication([])
    w = dashboard.BacktestDashboard()
    try:
        w.pattern_combo.setCurrentText("Hammer with candles")
        app.processEvents()
        fw = w.field_widgets
        assert w._build_hammer_context_strategy_config().context_mode == "standard"
        fw["context_mode"].setCurrentIndex(fw["context_mode"].findData("custom"))
        fw["context_buy_chain"].setChecked(True)
        fw["context_buy_max_violations"].setText("1")
        fw["context_buy_min_net_move"].setText("3")
        fw["context_sell_price_source"].setCurrentIndex(fw["context_sell_price_source"].findData("low"))
        app.processEvents()
        cfg = w._build_hammer_context_strategy_config()
        assert (cfg.context_mode, cfg.buy_ctx_chain, cfg.buy_ctx_max_violations, cfg.buy_ctx_min_net_move,
                cfg.sell_ctx_price_source) == ("custom", True, 1, 3.0, "low")
        assert not w._context_custom_box.isHidden()
        assert "Active mode: CUSTOM" in w._context_info._info_button.toolTip()
        snap = w._collect_preset_snapshot()
        old = copy.deepcopy(snap)
        for key in custom.PRESET_FIELDS:
            old["fields"].pop(key, None)
        w._apply_preset_snapshot(old)
        app.processEvents()
        assert w._build_hammer_context_strategy_config().context_mode == "standard"
        assert w._context_custom_box.isHidden()
        assert w._preset_snapshot_differences(old, w._collect_preset_snapshot()) == []
        w._apply_preset_snapshot(snap)
        app.processEvents()
        back = w._build_hammer_context_strategy_config()
        assert all(getattr(back, a) == getattr(cfg, a) for a in custom.PRESET_FIELDS.values())
    finally:
        w.deleteLater()
        app.processEvents()
