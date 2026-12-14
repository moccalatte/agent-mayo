"""Completion-claim gate (the ``s3_*`` state keys): pure, no I/O.

A strong completion claim is held while the phase is not VERIFY or
REPORT. The gate is one-shot and IDLE is exempt. It complements the
executor's receipt gate rather than duplicating it: the executor
checks evidence receipts, this gate checks that verification happened
at all before the claim was made.
"""

from __future__ import annotations

import re

from . import phases

# Strong completion-claim phrases (ID + EN). Deliberately narrow:
# only sentences stating work is DONE, not "trying" / "in progress".
_COMPLETION_RES = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bselesai\b",
        r"\bsudah\s+beres\b",
        r"\bberhasil\s+diselesaikan\b",
        r"\btelah\s+diselesaikan\b",
        r"\bsudah\s+selesai\b",
        r"\btugas\s+selesai\b",
        r"\bpekerjaan\s+selesai\b",
        r"\bcompleted\b",
        r"\bhas\s+been\s+completed\b",
        r"\btask\s+complete\b",
        r"\bwork\s+is\s+done\b",
        r"\ball\s+done\b",
        r"\bfinished\b",
    )
]

# Negation within 20 chars before a claim -> not a claim ("not done yet").
_NEGATION_RE = re.compile(r"(belum|not\s+yet|n't\s+done|belum\s+beres)", re.IGNORECASE)

# Phases ALLOWED to claim completion.
CLAIMABLE_PHASES: frozenset[str] = frozenset({"VERIFY", "REPORT"})


def _claim_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) spans of strong claims that are NOT negated — merged
    when overlapping (e.g. an Indonesian "already done" matches two
    patterns at once).

    The single source of truth for ``claims_completion`` and
    ``strip_completion_claim`` — the two must never diverge.
    """
    raw: list[tuple[int, int]] = []
    for rx in _COMPLETION_RES:
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 20) : m.start()]
            if not _NEGATION_RE.search(before):
                raw.append((m.start(), m.end()))
    raw.sort()
    merged: list[tuple[int, int]] = []
    for start, end in raw:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def claims_completion(text: str) -> bool:
    """True if the text claims work is done (heuristic, same patterns
    as executor.claims_completion — regex + negation guard)."""
    if not text:
        return False
    return bool(_claim_spans(text))


def first_claim_snippet(text: str) -> str:
    """Text of the first non-negated strong claim ("" if none).

    Used for hold logging/audit — not for the decision (that lives in
    ``claims_completion`` / ``gate_decision``).
    """
    if not text:
        return ""
    spans = _claim_spans(text)
    return text[spans[0][0] : spans[0][1]] if spans else ""


# Replacement when stripping the claim empties the reply (the reply
# was ONLY a claim, no content): a short system note, not a completion
# claim, not invented agent speech — the user must never receive a
# bare "Done." as the answer.
STRIPPED_EMPTY_FALLBACK = (
    "[mayo-core] Completion claim held — this reply has not been through VERIFY yet."
)


def strip_completion_claim(text: str) -> str | None:
    """Remove strong completion-claim phrases from ``text``.

    None = no strong claim (not a claim / a "not done yet" negation) —
    the reply is left intact. If there is a claim, return the text
    WITHOUT the claim phrases (reply content kept) + artifact cleanup
    (orphan punctuation, double spaces, empty lines). If what remains
    is empty (reply was only a claim), return
    ``STRIPPED_EMPTY_FALLBACK``. Pure, no I/O — the ``gate_decision``
    counterpart for the ``transform_llm_output`` hook.
    """
    if not text:
        return None
    spans = _claim_spans(text)
    if not spans:
        return None
    out = text
    for start, end in reversed(spans):
        e = end
        # Swallow one sentence punctuation mark directly after the
        # claim ("Done." -> "" not "."); right-to-left deletion keeps
        # the indexes of spans further left valid.
        if e < len(out) and out[e] in ".,;:!?":
            e += 1
        out = out[:start] + out[e:]
    out = _clean_stripped(out)
    if not out:
        return STRIPPED_EMPTY_FALLBACK
    return out


def _clean_stripped(text: str) -> str:
    """Artifact cleanup after claims are removed."""
    out = re.sub(r"[ \t]{2,}", " ", text)
    out = re.sub(r" ([.,;:!?])", r"\1", out)
    out = re.sub(r"([.!?])\1+", r"\1", out)
    lines = [ln.rstrip() for ln in out.splitlines()]
    lines = [ln for ln in lines if ln.strip(" \t.,;:!?—-")]
    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip(" \t\n,;:")


def gate_decision(
    phase: str, final_response: str, attempt: int = 0
) -> dict[str, str] | None:
    """Core pre_verify gate decision.

    None = silent (pass); dict ``{"action": "continue", "message":...}``
    = hold + tell it to fix. Silent when: attempt > 0 (one-shot),
    phase VERIFY/REPORT/IDLE, empty response, or not a completion
    claim.
    """
    if attempt:
        return None
    if phase in CLAIMABLE_PHASES or phase == "IDLE":
        return None
    if not claims_completion(final_response or ""):
        return None
    # The legal path to VERIFY is spelled out step by step —
    # core_phase allows only one strict step, so "move to VERIFY"
    # alone cannot be executed from COLLECT (3 steps) / PLAN (2
    # steps). The path comes from phases.plan_path (the same source
    # of truth as the machine); for an unknown phase, fall back to
    # the old generic wording.
    path = phases.plan_path(phase, "VERIFY")
    if path:
        chain = " → ".join([phase, *path])
        how_to_verify = (
            "move to VERIFY via core_phase step by step — "
            f"{chain} (one call per step; jumping straight to "
            "VERIFY is rejected). If your task runs through the "
            "executor, just run mayo_gates_check then "
            "mayo_task_complete — the phase follows on its own. "
        )
    else:
        how_to_verify = "move to VERIFY via core_phase, "
    return {
        "action": "continue",
        "message": (
            "[mayo-core] You are claiming the task is done while "
            f"the phase is still {phase} (not VERIFY/REPORT). Do "
            "not send a completion claim yet: "
            + how_to_verify
            + "Check the evidence for each step there, then move "
            "to REPORT and report. If it turns out not to be done, "
            "keep working, or return to IDLE if cancelled/waiting "
            "on the user's answer — do not claim completion from "
            "this phase."
        ),
    }


__all__ = [
    "CLAIMABLE_PHASES",
    "STRIPPED_EMPTY_FALLBACK",
    "claims_completion",
    "first_claim_snippet",
    "gate_decision",
    "strip_completion_claim",
]
