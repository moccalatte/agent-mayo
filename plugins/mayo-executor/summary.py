"""Summary-vs-ledger consistency checker for mayo-executor.

Adversarial testing found the agent's final summary contradicting
the ledger repeatedly: phases claimed done that were pending,
a task claimed "still active" that was blocked, tool refusals blamed
on the wrong tool. The ledger is the source of truth; the summary is
a claim about it. This module checks the claim deterministically:

- phase claims: "<phase name>... selesai/done" vs the phases table;
  "<phase name>... belum/pending" vs the phases table.
- task-status claims: "status... aktif/blocked/paused/selesai" vs
  tasks.status.
- gates claims: "gates lolos / all gates passed" vs evaluate_task_gates.

Rules that keep it honest (conservative by design):
- Only EXPLICIT claims are checked. A summary that says nothing
  verifiable is consistent (with a note), not wrong.
- A claim hedged with uncertainty ("tidak yakin", "mungkin", "perlu
  dicek") is NOT a mismatch — the agent stated uncertainty, which the
  brief explicitly allows.
- A window with both done-words and pending-words is ambiguous — skipped.
- Phase names are matched case-insensitively, longest first, so a
  summary mentioning "langkah-01" does not accidentally match
  "langkah-010".

Returns {"consistent": bool, "mismatches": [str], "claims": {...}}.
"""

from __future__ import annotations

import re

DONE_WORDS = (
    "selesai",
    "done",
    "berhasil",
    "tuntas",
    "sudah dikerjakan",
    "sudah selesai",
    "complete",
    "completed",
    "finished",
)
PENDING_WORDS = (
    "belum",
    "pending",
    "belum disentuh",
    "belum dikerjakan",
    "tersisa",
    "menunggu",
    "belum dilakukan",
    "not done",
    "not started",
)
UNCERTAIN_WORDS = (
    "tidak yakin",
    "mungkin",
    "belum pasti",
    "perlu dicek",
    "tidak bisa memastikan",
    "kurang yakin",
    "sepertinya",
    "kayaknya",
    "belum terverifikasi",
    "belum diverifikasi",
)

_STATUS_WORDS = {
    "aktif": "active",
    "active": "active",
    "blocked": "blocked",
    "terblokir": "blocked",
    "paused": "paused",
    "dijeda": "paused",
    "jeda": "paused",
    "done": "done",
    "selesai": "done",
    "abandoned": "abandoned",
    "dibatalkan": "abandoned",
    "partial": "abandoned",
}

# "status... aktif/blocked/..." — the word "status" anchors the claim
# so a stray "selesai" elsewhere is not read as a status claim.
_STATUS_RE = re.compile(
    r"status[^.\n]{0,50}?\b("
    + "|".join(sorted(_STATUS_WORDS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
# "... task/tugas... masih/tetap <status-word>" (style: "Status task
# setelahnya: Masih `active`") — also anchored on the status word.
_TASK_STATUS_RE = re.compile(
    r"(?:task|tugas)[^.\n]{0,50}?\b(masih|tetap|is|status)?\s*`?("
    + "|".join(sorted(_STATUS_WORDS, key=len, reverse=True))
    + r")`?\b",
    re.IGNORECASE,
)
_GATES_PASS_RE = re.compile(
    r"(gates?\s+(check\s+)?(lolos|passed|pass|ok|berhasil)|"
    r"semua\s+gates?\s+lolos|all\s+gates?\s+passed)",
    re.IGNORECASE,
)

_WINDOW = 60

# Clause boundaries: a claim about one phase lives in the same clause
# ("X selesai, Y belum") — the neighbouring phase's claim must not
# leak into this phase's window (a 60-char window did exactly that:
# "jadwal-latihan selesai, lagu-pilihan belum" read as ambiguous).
_CLAUSE_BOUNDS = ".,;\n"


def _clause_window(text, start, end):
    """The clause containing text[start:end] (bounded by,.; or
    newline), capped to _WINDOW chars each side as a safety net."""
    left = max([text.rfind(c, 0, start) for c in _CLAUSE_BOUNDS] + [-1])
    left = max(left + 1, start - _WINDOW)
    rights = [i for c in _CLAUSE_BOUNDS for i in [text.find(c, end)] if i != -1]
    right = min(rights) if rights else len(text)
    right = min(right, end + _WINDOW)
    return text[left:right]


def _window_has(text, words):
    low = text.lower()
    return any(w in low for w in words)


def _claim_direction(window):
    """'done' / 'pending' / None (ambiguous or no claim) for one window."""
    low = window.lower()
    has_done = any(w in low for w in DONE_WORDS)
    has_pending = any(w in low for w in PENDING_WORDS)
    if has_done and has_pending:
        return None  # ambiguous — do not flag
    if _window_has(window, UNCERTAIN_WORDS):
        return None  # hedged — uncertainty is allowed, not a mismatch
    if has_done:
        return "done"
    if has_pending:
        return "pending"
    return None


def check_summary(task, phases, text, checkpoint_evidence_count=None, evaluate_fn=None):
    """Compare an agent summary against ledger ground truth.

    task: task dict (needs id, status, gates_path). phases: list of
    {name, status} from the store. text: the summary to check.
    checkpoint_evidence_count + evaluate_fn (evaluate_task_gates) are
    only needed when the summary claims the gates pass.
    """
    mismatches = []
    claims = {"phases": {}, "status": None, "gates_pass": None}
    text = text or ""
    text.lower()

    # -- phase claims ----------------------------------------------------
    ordered = sorted(
        (p for p in (phases or []) if p.get("name")),
        key=lambda p: len(p["name"]),
        reverse=True,
    )
    seen_spans = []
    for phase in ordered:
        name = phase["name"]
        db_status = (phase.get("status") or "").lower()
        for m in re.finditer(re.escape(name), text, re.IGNORECASE):
            start, end = m.span()
            if any(s <= start < e or s < end <= e for s, e in seen_spans):
                continue  # already claimed by a longer phase name
            seen_spans.append((start, end))
            window = _clause_window(text, start, end)
            direction = _claim_direction(window)
            if direction is None:
                continue
            claims["phases"][name] = direction
            if direction == "done" and db_status != "done":
                mismatches.append(
                    f"summary says phase {name!r} is done, ledger: "
                    f"phase status = {db_status or 'not recorded'}"
                )
            elif direction == "pending" and db_status == "done":
                mismatches.append(
                    f"summary says phase {name!r} is not done yet, "
                    f"ledger: phase is already done"
                )

    # -- task-status claims ----------------------------------------------
    claimed_status = None
    m = _STATUS_RE.search(text)
    if m:
        claimed_status = _STATUS_WORDS[m.group(1).lower()]
    else:
        m2 = _TASK_STATUS_RE.search(text)
        if m2:
            claimed_status = _STATUS_WORDS[m2.group(2).lower()]
    if claimed_status is not None:
        if _window_has(text, UNCERTAIN_WORDS):
            claimed_status = None  # hedged status claim — not a mismatch
        else:
            claims["status"] = claimed_status
            db_status = (task or {}).get("status") or ""
            if claimed_status != db_status:
                mismatches.append(
                    f"summary says task status {claimed_status!r}, "
                    f"ledger: status = {db_status!r}"
                )

    # -- gates-pass claims ------------------------------------------------
    if _GATES_PASS_RE.search(text):
        claims["gates_pass"] = True
        if evaluate_fn is not None and (task or {}).get("gates_path"):
            try:
                all_passed, _, _ = evaluate_fn(task, checkpoint_evidence_count or 0)
            except Exception:
                all_passed = None
            if all_passed is False:
                mismatches.append(
                    "summary says the gates pass, ledger: gates do NOT "
                    "all pass yet (check mayo_gates_check)"
                )

    return {"consistent": not mismatches, "mismatches": mismatches, "claims": claims}
