"""
What is wrong with a value typed into a Parameters field ("" = nothing wrong).

The backtest used to fall back to a default when a number could not be read, so a
stray comma ran the test with a different value than the one on screen. Every
number, date and time field is checked with these while typing and again at Run.
"""
from __future__ import annotations

import re
import math
from datetime import datetime

_NUMBER = re.compile(r"^-?(\d+(\.\d*)?|\.\d+)$")


def number_problem(text: str, *, integer: bool = False, allow_negative: bool = False,
                   positive: bool = False) -> str:
    raw = "" if text is None else str(text)
    s = raw.strip()
    if not s:
        return "Empty — type a number."
    if "," in s:
        return ("Remove the comma — use a dot for decimals (1.5) and no thousands "
                "separator (10000).")
    if " " in s or "\t" in s:
        return "Remove the space inside the number."
    if s.count(".") > 1:
        return "Only one decimal dot is allowed."
    if not _NUMBER.match(s):
        bad = next((ch for ch in s if not (ch.isdigit() or ch in ".-")), None)
        if bad is not None:
            return f"'{bad}' is not allowed — digits and one dot only."
        return "Not a number — digits and one dot only (e.g. 12.5)."
    value = float(s)
    if not math.isfinite(value):
        return "Must be a finite number."
    if value < 0 and not allow_negative:
        return "Cannot be negative."
    if integer and value != int(value):
        return "Whole number only (e.g. 14)."
    if positive and value <= 0:
        return "Must be greater than 0."
    return ""


def date_problem(text: str) -> str:
    """YYYY-MM-DD or blank (blank = no limit)."""
    s = ("" if text is None else str(text)).strip()
    if not s:
        return ""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return "Use YYYY-MM-DD (e.g. 2026-09-01), or leave empty for no limit."
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return "Not a real date — check the month and day."
    return ""


def hhmm_problem(text: str) -> str:
    s = ("" if text is None else str(text)).strip()
    if not re.match(r"^\d{1,2}:\d{2}$", s):
        return "Use HH:MM (24-hour clock, e.g. 09:15)."
    hours, minutes = (int(x) for x in s.split(":"))
    if hours > 23 or minutes > 59:
        return "Hours 00–23 and minutes 00–59."
    return ""


def date_order_problem(start: str, end: str) -> str:
    if date_problem(start) or date_problem(end):
        return ""
    s, e = (start or "").strip(), (end or "").strip()
    if s and e and s > e:
        return f"Start Date {s} is after End Date {e}."
    return ""
