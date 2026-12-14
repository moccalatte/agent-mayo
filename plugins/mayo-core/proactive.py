"""Proactive-message metrics: recording and hit-rate summary.

The number of proactive messages is not capped by a fixed quota; what
is measured is the hit rate (messages the user welcomed, i.e. replied
to in the same session within 24 hours without an explicit dismissal).
Rows live in an append-only JSONL ledger in the plugin data dir.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

# Reply-attribution window: 24 hours. Reasoning in module docstring.
REPLY_WINDOW_S = 24 * 3600

# Default summary: last 30 days.
DEFAULT_DAYS = 30

# Explicit dismissal phrases (ID + EN) — deliberately narrow.
_DISMISS_RES = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"jangan\s+ganggu",
        r"jangan\s+kirim",
        r"jangan\s+lagi",
        r"tolong\s+jangan",
        r"\bstop\b",
        r"\bberhenti\b",
        r"tidak\s+mau",
        r"nggak\s+mau",
        r"ga\s+mau",
        r"\bunsubscribe\b",
        r"do\s+not\s+message",
        r"don'?t\s+message",
        r"no\s+more\s+messages",
    )
]

MAX_TOPIC_CHARS = 200
MAX_SUMMARY_CHARS = 500


def _path(base: Path) -> Path:
    return base / "proactive.jsonl"


def _read_rows(base: Path) -> list[dict[str, Any]]:
    """All ledger rows (fail-soft: missing/broken file -> [])."""
    try:
        lines = _path(base).read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _write_rows(base: Path, rows: list[dict[str, Any]]) -> None:
    """Rewrite the ledger atomically (tmp + replace)."""
    path = _path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def is_dismissal(message: str) -> bool:
    """True if the user's reply is an explicit dismissal (narrow phrases)."""
    text = message or ""
    return any(rx.search(text) for rx in _DISMISS_RES)


def record_sent(
    base: Path,
    session_id: str,
    topic: str = "",
    summary_text: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Record one sent proactive message (initial status: pending).

    Returns the recorded row (including id). Fail-soft is the
    caller's job (raises OSError if the disk fails).
    """
    now = time.time() if now is None else now
    row = {
        "id": uuid.uuid4().hex[:12],
        "ts_sent": now,
        "session_id": session_id,
        "topic": (topic or "")[:MAX_TOPIC_CHARS],
        "summary": (summary_text or "")[:MAX_SUMMARY_CHARS],
        "status": "pending",
        "ts_outcome": None,
    }
    path = _path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return row


def note_user_reply(
    base: Path,
    session_id: str,
    message: str,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Close the newest pending message in this session with a reply.

    - If nothing is pending within the 24-hour window -> None.
    - If the reply contains an explicit dismissal -> ``dismissed``,
      otherwise -> ``welcomed``. Returns the resulting row, or None
      if nothing was closed.
    """
    now = time.time() if now is None else now
    if not session_id or not (message or "").strip():
        return None
    rows = _read_rows(base)
    pending = [
        r
        for r in rows
        if r.get("session_id") == session_id
        and r.get("status") == "pending"
        and isinstance(r.get("ts_sent"), (int, float))
        and 0 <= now - float(r["ts_sent"]) <= REPLY_WINDOW_S
    ]
    if not pending:
        return None
    target = max(pending, key=lambda r: float(r["ts_sent"]))
    target["status"] = "dismissed" if is_dismissal(message) else "welcomed"
    target["ts_outcome"] = now
    _write_rows(base, rows)
    return target


def summary(
    base: Path, days: int = DEFAULT_DAYS, now: float | None = None
) -> dict[str, Any]:
    """Hit-rate summary for the last N days.

    ``hit_rate`` = welcomed / decided (decided = welcomed + dismissed
    + expired); None when nothing has been decided yet. Pending rows
    past the window count as ``expired`` (virtual — not written back
    to the file here).
    """
    now = time.time() if now is None else now
    cutoff = now - max(0, days) * 86400
    counts = {"sent": 0, "welcomed": 0, "dismissed": 0, "expired": 0, "pending": 0}
    for row in _read_rows(base):
        ts = row.get("ts_sent")
        if not isinstance(ts, (int, float)) or float(ts) < cutoff:
            continue
        counts["sent"] += 1
        status = row.get("status")
        if status == "pending" and now - float(ts) > REPLY_WINDOW_S:
            status = "expired"
        if status in counts:
            counts[status] += 1
    decided = counts["welcomed"] + counts["dismissed"] + counts["expired"]
    hit_rate = (counts["welcomed"] / decided) if decided else None
    return {
        "days": days,
        "window_s": REPLY_WINDOW_S,
        **counts,
        "decided": decided,
        "hit_rate": hit_rate,
    }


__all__ = [
    "REPLY_WINDOW_S",
    "DEFAULT_DAYS",
    "is_dismissal",
    "record_sent",
    "note_user_reply",
    "summary",
]
