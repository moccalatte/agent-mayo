"""Date grounding — dates in answers.

Root cause: in measured runs, dates were mentioned in only a
minority of answers. The rule existed in prompt text ("'kemarin'
means recently + always state the date") but the agent did not apply
it consistently
— a prompt rule is not a mechanism.

Mechanism (two levers, both deterministic):
1. GROUNDING: task-related turns get today's date (WIB, Asia/Jakarta)
   injected, so the model always has a date to state — it cannot
   "not know" what today is. Recall context already carries each
   claim's date (``wib_date(updated)`` in mayo-memory/recall.py), so a
   dated fact and its date are both in front of the model.
2. ENFORCEMENT: when a turn's final response is date-relevant (the
   task objective or the response mentions schedule/time words) but
   states NO absolute date, ``pre_verify`` CONTINUEs once with an
   explicit instruction to add the date of each fact. One-shot by
   design (``pre_verify`` only fires on attempt 0): a second dateless
   draft still passes — the gate nudges, it never wedges the turn.
   ``post_llm_call`` audits the same condition (ledger
   ``d32_missing_date``) for non-code turns.

What counts as a date: an ABSOLUTE date — "3 Desember 2026",
"2026-12-03", "03/12/2026", "Desember 2026". Relative words
("kemarin", "besok", "hari ini", "minggu lalu") do NOT count:
"kemarin" must come WITH the date, not instead of it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    _WIB = ZoneInfo("Asia/Jakarta")
except Exception:  # tzdata missing: fixed UTC+7 offset
    _WIB = timezone(timedelta(hours=7))

_WEEKDAYS_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
_MONTHS_ID = (
    "Januari",
    "Februari",
    "Maret",
    "April",
    "Mei",
    "Juni",
    "Juli",
    "Agustus",
    "September",
    "Oktober",
    "November",
    "Desember",
)

# Absolute dates: "3 Desember 2026" / "3 Des 2026" / "2026-12-03" /
# "03/12/2026" / "Desember 2026". Month abbreviations included.
_MONTHS_RE = (
    "Januari|Februari|Maret|April|Mei|Juni|Juli|Agustus|"
    "September|Oktober|November|Desember|"
    "Jan|Feb|Mar|Apr|Jun|Jul|Agu|Sep|Okt|Nov|Des"
)
DATE_RE = re.compile(
    r"(\b\d{1,2}\s+(?:" + _MONTHS_RE + r")(?:\s+\d{4})?\b"
    r"|\b(?:" + _MONTHS_RE + r")\s+\d{4}\b"
    r"|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"
    r"|\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"(?:\s+\d{4})?\b)",
    re.IGNORECASE,
)

# Schedule / time words: the response is about dated facts.
TIME_WORDS = (
    "jadwal",
    "jam",
    "pukul",
    "hari",
    "tanggal",
    "minggu",
    "bulan",
    "tahun",
    "besok",
    "kemarin",
    "kemaren",
    "lusa",
    "senin",
    "selasa",
    "rabu",
    "kamis",
    "jumat",
    "sabtu",
    "les",
    "janji",
    "rencana",
    "deadline",
    "kapan",
    "rutin",
    "setiap",
    "januari",
    "februari",
    "maret",
    "april",
    "mei",
    "juni",
    "juli",
    "agustus",
    "september",
    "oktober",
    "november",
    "desember",
)
_TIME_RE = re.compile(r"\b(" + "|".join(TIME_WORDS) + r")\b", re.IGNORECASE)


def today_wib(now=None):
    """(date_str, date_obj) — today in WIB, Indonesian format.

    e.g. ("Kamis, 3 Desember 2026", datetime). Never raises: falls
    back to UTC+7 arithmetic when zoneinfo data is missing.
    """
    try:
        dt = now or datetime.now(_WIB)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_WIB)
        else:
            dt = dt.astimezone(_WIB)
    except Exception:
        dt = datetime.now(timezone(timedelta(hours=7)))
    weekday = _WEEKDAYS_ID[dt.weekday()]
    month = _MONTHS_ID[dt.month - 1]
    return f"{weekday}, {dt.day} {month} {dt.year}", dt


def date_line(now=None):
    """One-line grounding: "Today is Kamis, 3 Desember 2026 (WIB)."."""
    s, _ = today_wib(now)
    return f"Today is {s} (WIB)."


def contains_date(text):
    """True when the text states at least one absolute date."""
    if not text:
        return False
    return bool(DATE_RE.search(text))


def is_date_relevant(*texts):
    """True when any text mentions schedule/time words."""
    return any(t and _TIME_RE.search(t) for t in texts)


def d32_check(objective, response):
    """Date-grounding rule for one final response.

    Returns {"needs_date": bool, "missing": bool}: needs_date when the
    RESPONSE talks about dated/scheduled facts; missing when a date is
    needed but the response states no absolute date.

    Relevance is judged from the RESPONSE only — deliberately. The
    objective is accepted for call-site symmetry but does not trigger
    the rule: a phase name like "training-schedule" in the objective
    would otherwise make every status summary of that task
    "date-relevant" ("basic chords done, the rest not yet.
    Status: active." must stay silent — it states no dated fact).
    """
    needs = is_date_relevant(response)
    return {"needs_date": needs, "missing": bool(needs and not contains_date(response))}


def d32_continue_message(now=None):
    today, _ = today_wib(now)
    return (
        "[mayo-executor] Your answer talks about dated/scheduled "
        "facts but states NO date. Add the date for each fact you cite "
        f"(today is {today} WIB; the task started on its recorded date; "
        "recall context shows each claim's date). Relative words "
        "('kemarin', 'besok', 'minggu lalu') are NOT dates — state the "
        "absolute date (e.g. '3 Desember 2026'). If a fact genuinely "
        "has no date in any source, say so explicitly instead of "
        "leaving the answer dateless."
    )
