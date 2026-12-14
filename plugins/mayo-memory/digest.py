"""Daily review digest for mayo-memory (read-only).

Proposal files in the vault and claim rows in the index are disjoint
sets: a draft proposal is not a claim, and adopting a capture proposal
creates no claim by itself. This module reports the two backlogs
separately, flags likely test candidates, and prints the exact CLI
commands a human reviewer would run. It never approves, rejects,
confirms, or deletes anything; there is no bulk-decision flag.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # same import pattern as review.py
    from .store import parse_frontmatter
except ImportError:  # top-level import (CLI/tests)
    from store import parse_frontmatter

WIB = timezone(timedelta(hours=7))

_TEST_RE = re.compile(
    r"tesku|tes-|-tes\b|\btes\b|kopi tes|jam dinding tes|ikan cupang"
    r"|tes-mining|tes-jadwal",
    re.IGNORECASE,
)

_PAYLOAD_RE = re.compile(r"```json\n(.*?)\n```", re.S)


def is_test_candidate(text: str) -> bool:
    """True when the subject/id looks like Dec-2 test data (see module doc)."""
    return bool(text) and bool(_TEST_RE.search(text))


def _wib(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=WIB).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _proposal_rows(vault: Path) -> list[dict]:
    rows = []
    for path in sorted((vault / "proposals").glob("*.md")):
        try:
            fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        subject = str(fm.get("subject", "") or "")
        topic = str(fm.get("topic", "") or "")
        payload = {}
        m = _PAYLOAD_RE.search(body or "")
        if m:
            try:
                payload = json.loads(m.group(1))
            except (ValueError, TypeError):
                payload = {}
        rows.append(
            {
                "id": path.stem,
                "status": str(fm.get("status", "") or ""),
                "relation": str(fm.get("relation", "") or ""),
                "source": str(fm.get("source", "") or ""),
                "subject": subject[:120],
                "topic": topic[:120],
                "created": fm.get("created", ""),
                "created_wib": _wib(fm.get("created", "")),
                "test_candidate": is_test_candidate(subject + " " + path.stem),
                "session_id": str(payload.get("session_id", "") or ""),
                "claim_id": str(payload.get("claim_id", "") or ""),
            }
        )
    return rows


def review_digest(store) -> dict:
    """One-page review state: proposal files + draft claims, read-only."""
    proposals = _proposal_rows(store.vault)
    drafts = [p for p in proposals if p["status"] == "draft"]
    by_status: dict[str, int] = {}
    by_relation: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for p in proposals:
        by_status[p["status"]] = by_status.get(p["status"], 0) + 1
        by_relation[p["relation"]] = by_relation.get(p["relation"], 0) + 1
        by_source[p["source"]] = by_source.get(p["source"], 0) + 1
    draft_test = [p for p in drafts if p["test_candidate"]]
    draft_real = [p for p in drafts if not p["test_candidate"]]

    claims_by_status = dict(
        store._db.execute(
            "SELECT status, COUNT(*) FROM claims GROUP BY status"
        ).fetchall()
    )
    draft_claims = [
        {
            "id": r[0],
            "ckey": r[1],
            "subject": (r[2] or "")[:120],
            "scope": r[3],
            "created_wib": _wib(r[4]),
            "test_candidate": is_test_candidate((r[1] or "") + " " + (r[2] or "")),
        }
        for r in store._db.execute(
            "SELECT id, ckey, subject, scope, created FROM claims"
            " WHERE status='draft' ORDER BY created ASC"
        ).fetchall()
    ]
    draft_claims_test = [c for c in draft_claims if c["test_candidate"]]
    audit = dict(
        store._db.execute(
            "SELECT action, COUNT(*) FROM audit WHERE action IN"
            " ('ADOPT','REJECT') GROUP BY action"
        ).fetchall()
    )

    return {
        "proposals": {
            "total_files": len(proposals),
            "by_status": by_status,
            "by_relation": by_relation,
            "by_source": by_source,
            "drafts": len(drafts),
            "drafts_test_candidate": len(draft_test),
            "drafts_other": len(draft_real),
            "draft_list": drafts,
        },
        "claims": {
            "total": sum(claims_by_status.values()),
            "by_status": claims_by_status,
            "drafts": len(draft_claims),
            "drafts_test_candidate": len(draft_claims_test),
            "drafts_other": len(draft_claims) - len(draft_claims_test),
            "draft_list": draft_claims,
        },
        "audit": {"ADOPT": audit.get("ADOPT", 0), "REJECT": audit.get("REJECT", 0)},
        "queue_pending": len(store.queue_pending()),
        "note": (
            "Proposal files and claim rows are disjoint universes "
            "(proposal ids never equal claim ids); adopting a capture "
            "proposal creates NO claim. Suggested commands below are "
            "text only — run them by hand after reading each item."
        ),
        "suggested_reject_commands": [
            "review --proposal " + p["id"] + " --reviewer <REVIEWER>"
            ' --decision reject --reason "test data (subject: '
            + p["subject"][:60].replace('"', "'")
            + ')"'
            for p in draft_test
        ],
    }
