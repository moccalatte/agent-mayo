"""Proposal review: approve or reject dreaming proposals.

A reviewer other than the proposal author can adopt a draft proposal
(applying it through the store) or reject it with a reason. Approval
checks staleness first: if the target claim changed since the proposal
was written, the proposal is refused instead of applied blindly.
"""

from __future__ import annotations

import json
import re

# Same import pattern as recall.py: relative when used as a plugin
# package, absolute when used top-level (CLI/tests).
try:  # top-level import, no parent package
    from .store import MemoryError, emit_frontmatter, now_epoch, parse_frontmatter
except ImportError:
    from store import MemoryError, emit_frontmatter, now_epoch, parse_frontmatter

_SELF_REVIEWERS = ("dream", "mayo-memory")


def _load_proposal(store, proposal_id: str):
    """(path, frontmatter, body) for a proposal id, or raise MemoryError."""
    path = store.vault / "proposals" / f"{proposal_id}.md"
    if not path.exists():
        cands = list((store.vault / "proposals").glob(f"{proposal_id}*"))
        if len(cands) != 1:
            raise MemoryError(f"review: proposal {proposal_id!r} not found")
        path = cands[0]
    text = path.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)
    return path, fm, body


def _check_reviewer(fm: dict, reviewer: str) -> None:
    if not reviewer or not reviewer.strip():
        raise MemoryError("review: reviewer is required")
    author = fm.get("source", "")
    if reviewer.strip() == author or reviewer.strip() in _SELF_REVIEWERS:
        raise MemoryError(
            "review: reviewer must differ from the proposal author "
            f"({author!r}); self-confirm is refused"
        )


def _check_draft(fm: dict, proposal_id: str) -> None:
    if fm.get("status") != "draft":
        raise MemoryError(f"review: proposal already {fm.get('status')!r}")


def _payload(body: str) -> dict:
    m = re.search(r"```json\n(.*?)\n```", body, re.S)
    return json.loads(m.group(1)) if m else {}


def _claim_status(store, cid: str):
    """Status of a claim id, or None when unknown."""
    row = store._db.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()
    return row[0] if row else None


def _stale_targets(store, fm: dict, body: str) -> list[str]:
    """Target claim ids of this proposal that are NOT active any more.

    capture: no claim target (the session pointer) — never stale here.
    reverify / confirm-or-deprecate / pin: the single claim_id.
    merge-candidates: every member claim_id.
    """
    payload = _payload(body)
    action = fm.get("relation", "")
    targets: list[str] = []
    if action in ("reverify", "confirm-or-deprecate", "pin"):
        cid = payload.get("claim_id", "")
        if cid:
            targets.append(cid)
    elif action == "merge-candidates":
        targets.extend(payload.get("claim_ids", []) or [])
    stale = []
    for cid in targets:
        st = _claim_status(store, cid)
        if st is None:
            stale.append(f"{cid} (unknown)")
        elif st == "superseded":
            stale.append(f"{cid} (superseded)")
    return stale


def reject_proposal(store, proposal_id: str, reviewer: str, reason: str = "") -> dict:
    """Reject a draft proposal. The file is kept as a record with status
    ``rejected`` (never deleted), the decision is audited, and — because
    ``existing_draft_proposals`` only counts ``draft`` files — the
    (kind, action, target) key is freed, so the same target CAN be
    proposed again later. Refuses self-review and non-draft proposals,
    exactly like adopt."""
    path, fm, body = _load_proposal(store, proposal_id)
    _check_reviewer(fm, reviewer)
    _check_draft(fm, proposal_id)
    fm["status"] = "rejected"
    fm["updated"] = now_epoch()
    record = f"\n\nRejected by {reviewer} at {now_epoch()}." + (
        f" Reason: {reason}" if reason and reason.strip() else ""
    )
    path.write_text(
        emit_frontmatter(fm) + "\n" + body.strip() + record + "\n", encoding="utf-8"
    )
    store._audit(
        reviewer,
        "REJECT",
        proposal_id,
        f"action={fm.get('relation', '')}"
        + (f" reason={reason[:120]}" if reason else ""),
    )
    store._db.commit()
    return {
        "rejected": proposal_id,
        "reviewer": reviewer,
        "action": fm.get("relation", ""),
    }


def review_proposal(
    store,
    proposal_id: str,
    reviewer: str,
    decision: str,
    reason: str = "",
    resolve: str | None = None,
) -> dict:
    """One review entry point: decision ``approve`` or ``reject``.

    Approve runs the staleness gate first: a proposal whose target claim
    is superseded (or unknown) is REFUSED with the stale ids listed —
    nothing is written, the proposal stays draft for a human to look at.
    On approve, the underlying ``store.adopt`` runs unchanged; the return
    value additionally says plainly what adopt does NOT do: for
    ``capture`` no claim is created — the reviewer must still apply the
    extracted facts by hand via ``memory_remember``.

    ``resolve`` (0.3.10): the decision for a ``confirm-or-deprecate``
    proposal — ``'confirm'`` or ``'deprecate'``. Adopting such a
    proposal without resolve is refused by ``store.adopt`` (it used to
    silently refresh last_verified and change nothing); resolve on any
    other action is refused too.
    """
    if decision not in ("approve", "reject"):
        raise MemoryError(f"review: bad decision {decision!r} (approve|reject)")
    if decision == "reject":
        return reject_proposal(store, proposal_id, reviewer, reason=reason)
    path, fm, body = _load_proposal(store, proposal_id)
    _check_reviewer(fm, reviewer)
    _check_draft(fm, proposal_id)
    stale = _stale_targets(store, fm, body)
    if stale:
        raise MemoryError(
            "review: proposal is stale — target claim(s) no longer active: "
            + "; ".join(stale)
            + ". Refusing approve; reject it or re-propose from the live claim."
        )
    out = store.adopt(proposal_id, reviewer, resolve=resolve, reason=reason)
    if fm.get("relation") == "capture":
        out["note"] = (
            "adopted as a pointer only: NO claim was created. "
            "Apply the extracted facts by hand via "
            "memory_remember."
        )
    return out
