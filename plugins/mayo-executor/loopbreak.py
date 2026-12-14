"""Runaway loop-break for mayo-executor.

Root cause: the agent called the built-in
``memory`` tool over a thousand times; every call was BLOCKED by
mayo-observe (built-in-memory deny) — yet the agent never
switched tools for the better part of an hour. Two gaps
made it possible:

1. The circuit breaker only watches tasks: ``pre_tool_call`` returns
   early when there is no active task, and the runaway turn never
   started one.
2. A blocked call was counted as a SUCCESS in ``post_tool_call`` (the
   block message is plain text, not JSON, so the ``"error"``-in-JSON
   check passed it as ok) — so even with a task, the breaker never saw
   a failure.

This module closes both, session-scoped (no task needed):

- ``is_blocked_result(result)``: a tool result is a deterministic
  block when it carries a block message (``BLOCKED by mayo-observe``,
  the executor's own circuit-breaker block, or a JSON ``{"error":}``
  mentioning a block). Best-effort string matching on the result the
  agent actually saw.
- ``LoopBreaker`` (store-backed): per-(session, tool, args-signature)
  consecutive identical blocks; trip after N (default 3) — the exact
  call is then refused in ``pre_tool_call`` and every following LLM
  call gets a hard-stop injection until the agent pivots (a successful
  call of the same tool, or a checkpoint, resets it). Per-tool trip:
  the same tool blocked M times with ANY args (default 10) trips the
  whole tool for the session. Session budget: total blocked calls >= B
  (default 50) injects the hard stop on every turn.
- Legitimate retries are untouched: a retry that changes an argument
  has a different signature; a retry that succeeds resets the counter.
  Only identical, deterministically-blocked repeats are stopped.

State is pure counts in the executor store (``blocked_calls`` table):
trip state is DERIVED (count >= threshold), never a stored flag, so
there is no stale-flag failure mode. ``reset_*`` deletes rows.
"""

from __future__ import annotations

import hashlib
import json
import re
import contextlib

# Substrings of the block messages the agent actually receives.
# Observe's ask->block and deny messages start with "BLOCKED by
# mayo-observe"; the executor's own breaker block starts with
# "[mayo-executor] Circuit breaker". A bare leading "BLOCKED" covers
# other hooks that block the same way.
BLOCK_MARKERS = (
    "BLOCKED by mayo-observe",
    "[mayo-executor] Circuit breaker",
)

_GRANT_HASH_RE = re.compile(r"--hash\s+([0-9a-f]{64})\b")


def is_blocked_result(result):
    """True when a tool result is a deterministic BLOCK (not a run)."""
    if result is None:
        return False
    if isinstance(result, dict):
        err = result.get("error", "")
        if err is None:
            return False
        text = str(err)
        return "BLOCKED" in text or "blocked" in text.lower()
    if isinstance(result, (bytes, bytearray)):
        try:
            result = bytes(result).decode("utf-8", errors="replace")
        except Exception:
            return False
    if isinstance(result, str):
        if result.startswith("BLOCKED"):
            return True
        return any(m in result for m in BLOCK_MARKERS)
    return False


def _canonical_value(value):
    """Canonical form of one arg value — MUST stay identical to
    mayo-observe ``policy._canonical_value`` (same function, duplicated
    here so the executor never imports across plugins)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            str(k): _canonical_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(v) for v in value]
    return repr(value)


def observe_call_hash(tool, args):
    """SHA-256 hex (64) of a call, EXACTLY as mayo-observe computes it
        (``policy.canonical_call`` + ``policy.call_hash``): JSON of
        ``{"tool":..., "args": canonical}``, sorted keys, compact
        separators, ``ensure_ascii=False``.

    ,: the executor recomputes the grant hash from the
        blocked call's own args (which the hook already has) instead of
        reading it out of the block message — because the block message is
        agent-visible and MUST NOT carry the hash any more (the
        grant-hash leak incident:
        the
        agent quoted the hash + ``grant_cli.py`` command to the user
        verbatim from that message). The hash still lands in the same
        operator-only places (``grant_requests.args_hash`` in the DB,
        ``grants --summary`` / ``grant show`` CLI output); it just never
        transits agent-visible text. Any drift from observe's canonical
        form breaks grant binding (grant A would not open call A) — the
         test pins this against the two live grant-hash leak incident hashes.
    """
    payload = {"tool": tool, "args": _canonical_value(args)}
    blob = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def extract_grant_hash(result):
    """Grant hash (64 hex) from an observe ask->block message, else ''.

    TRANSITION ONLY: block messages no longer carry a hash
    the hook recomputes it with:func:`observe_call_hash` from the
    call args. This extractor stays as a fallback for old-format
    messages (live observe still on 0.3.9 during the deploy window, or
    a stored transcript): when the hook has NO args to recompute
    from, the hash embedded in the message is the only source. The
    extracted value goes to the DB only — never back into agent text.
    """
    if not isinstance(result, str):
        return ""
    m = _GRANT_HASH_RE.search(result)
    if m:
        return m.group(1)
    return ""


class LoopBreaker:
    """Session-scoped counting of deterministically blocked tool calls."""

    def __init__(self, store, settings):
        self.store = store
        self.settings = settings

    # -- thresholds (from settings, with safe defaults) ----------------
    @property
    def identical_after(self):
        try:
            return max(1, int(self.settings.get("loopbreak.after_identical_blocks", 3)))
        except Exception:
            return 3

    @property
    def tool_after(self):
        try:
            return max(1, int(self.settings.get("loopbreak.after_tool_blocks", 10)))
        except Exception:
            return 10

    @property
    def session_budget(self):
        try:
            return max(1, int(self.settings.get("loopbreak.session_budget", 50)))
        except Exception:
            return 50

    # -- recording -------------------------------------------------------
    def note_blocked(self, session_id, tool, args):
        """Record one blocked call. Returns the counts dict."""
        if not session_id or not tool:
            return {"identical": 0, "tool_total": 0, "session_total": 0}
        try:
            from .watchdog import args_signature
        except ImportError:
            from watchdog import args_signature
        sig = args_signature(tool, args or {})
        return self.store.note_blocked(session_id, tool, sig)

    def note_success(self, session_id, tool):
        """A successful call of this tool: the agent pivoted — reset it."""
        if not session_id or not tool:
            return
        with contextlib.suppress(Exception):
            self.store.reset_blocked_tool(session_id, tool)

    def reset_session(self, session_id):
        """Progress (checkpoint): the spiral is over — clear the session."""
        if not session_id:
            return
        with contextlib.suppress(Exception):
            self.store.reset_blocked_session(session_id)

    # -- queries ---------------------------------------------------------
    def counts(self, session_id, tool, args):
        if not session_id or not tool:
            return {
                "identical": 0,
                "tool_total": 0,
                "session_total": 0,
                "tripped_sig": False,
                "tripped_tool": False,
                "budget_exceeded": False,
            }
        try:
            from .watchdog import args_signature
        except ImportError:
            from watchdog import args_signature
        sig = args_signature(tool, args or {})
        try:
            c = self.store.blocked_counts(session_id, tool, sig)
        except Exception:
            return {
                "identical": 0,
                "tool_total": 0,
                "session_total": 0,
                "tripped_sig": False,
                "tripped_tool": False,
                "budget_exceeded": False,
            }
        c["tripped_sig"] = c["identical"] >= self.identical_after
        c["tripped_tool"] = c["tool_total"] >= self.tool_after
        c["budget_exceeded"] = c["session_total"] >= self.session_budget
        return c

    def is_tripped(self, session_id, tool, args):
        c = self.counts(session_id, tool, args)
        return bool(c["tripped_sig"] or c["tripped_tool"])

    def session_state(self, session_id):
        """Session-wide blocked totals (for the pre_llm_call injection)."""
        if not session_id:
            return {"session_total": 0, "budget_exceeded": False, "worst": None}
        try:
            total = self.store.blocked_session_total(session_id)
            worst = self.store.blocked_worst_tool(session_id)
        except Exception:
            return {"session_total": 0, "budget_exceeded": False, "worst": None}
        return {
            "session_total": total,
            "budget_exceeded": total >= self.session_budget,
            "worst": worst,
        }

    # -- stop message ----------------------------------------------------
    def stop_message(self, session_id, tool="", counts=None):
        c = counts or {}
        n = c.get("identical", 0)
        tool_total = c.get("tool_total", 0)
        session_total = c.get("session_total", 0)
        lines = [
            "[mayo-executor] LOOP-BREAK — STOP repeating this call.",
        ]
        if tool:
            lines.append(
                f"Tool '{tool}' was deterministically BLOCKED "
                f"{max(n, tool_total)}x in this session "
                f"({n}x identical, {tool_total}x total for the tool, "
                f"{session_total}x blocked overall) and every repeat "
                "returns the same block — retrying it cannot succeed."
            )
        else:
            lines.append(
                f"This session already has {session_total} blocked tool "
                "calls; repeating blocked calls cannot succeed."
            )
        lines.append(
            "Do NOT call that tool again with the same (or equivalent) "
            "arguments. Do one of these instead, in this order: (1) use a "
            "different tool that can do the job; (2) checkpoint what you "
            "learned so far with mayo_task_checkpoint (if a task is "
            "active); (3) if nothing else can proceed, tell the user "
            "EXACTLY what is blocked (tool + what you were trying to do) "
            "and what you need, then finish the turn — do not end the "
            "turn with a vague 'waiting'. If a grant is needed, report "
            "its request reference (req-N from mayo_task_status) — NEVER "
            "a hash or a grant command: the operator grants it from the "
            "server, a lay user cannot run it."
        )
        return " ".join(lines)
