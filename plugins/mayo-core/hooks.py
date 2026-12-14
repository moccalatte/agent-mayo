"""mayo-core hooks: observers and transforms, none of them blocking.

pre_llm_call assembles the per-turn context (phase plus active task,
only when not IDLE) and delivers any pending completion-claim hold
once. post_tool_call syncs executor events. pre_verify and
transform_llm_output hold completion claims made before VERIFY/REPORT.
Every hook is fail-soft and makes no model calls.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from . import compose
from . import persona as persona_mod
from . import verify as verify_mod
from .core import Core, _tasks_equivalent

logger = logging.getLogger(__name__)


def _core(plugin_dir: str | Path, session_id: str = "") -> Core:
    return Core(plugin_dir, session_id=session_id)


def _result_phase(result: Any) -> str:
    """Executor phase label from a tool result (``phase``), uppercased.

    Checkpoint result shape: ``{"ok": True, "phase": "IDLE", ...}`` —
    the label the agent gave ``mayo_task_checkpoint``. Not a string /
    no ``phase`` key = "" (no label). Used for: successful
    checkpoint labelled IDLE -> core IDLE transition.
    """
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (ValueError, TypeError):
        return ""
    if isinstance(parsed, dict):
        return str(parsed.get("phase") or "").strip().upper()
    return ""


def _result_ok(result: Any) -> bool:
    """True if an executor tool result signals success.

    Mirrors the executor's ``post_tool_call`` parsing: JSON
    (str/dict) with ``"error"`` or ``"ok": false`` = failure;
    ``{"action": "block"}`` (call blocked by observe) = failure;
    unparseable = counted as ok (the executor treats it that way —
    ordinary tool results are free text).
    """
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (ValueError, TypeError):
        return True
    if isinstance(parsed, dict):
        if parsed.get("action") == "block":
            return False
        if "error" in parsed:
            return False
        if "ok" in parsed:
            return bool(parsed["ok"])
    return True


#  resume nudge once per (this session, source session) —
# in-process only (mayo-council ``_NUDGED_SESSIONS`` pattern): a
# gateway restart may repeat a nudge once, harmless. Capped so the
# set does not grow unbounded in a long-lived gateway process.
_RESUME_NUDGED: set[tuple[str, str]] = set()
_RESUME_NUDGED_MAX = 5000

# Task-quote length in the nudge (saves per-turn context).
_RESUME_NUDGE_TASK_CHARS = 120


def resume_nudge(core: Core, user_message: str) -> str | None:
    """One resume-nudge line for ``pre_llm_call``, or None.

    Fires only when ALL hold: user message non-empty; this session
    has no core_task yet (fresh session with no task of its own —
    if a task exists, this session is working on that, not
    continuing the old one); a data dir exists (not memory-only);
    ``suggest_resume`` finds a resumable candidate for the message
    (suggestion gate, not the find threshold — see ``resume.py``);
    that candidate is NOT this session itself; the (this session,
    source session) pair has never been nudged. The nudge names
    the task + session + the exact next call, and stresses that
    work files are NOT a substitute for resume. Fail-soft: any
    failure -> None, the turn proceeds normally.
    """
    try:
        message = (user_message or "").strip()
        if not message:
            return None
        if core.memory_only or core.base is None:
            return None
        if str(core.task or "").strip():
            return None
        from . import resume as resume_mod

        cand = resume_mod.suggest_resume(core.base, topic=message)
        if cand is None:
            return None
        source_id = str(cand["session_id"])
        if not source_id or source_id == core.session_id:
            return None
        pair = (core.session_id, source_id)
        if pair in _RESUME_NUDGED:
            return None
        if len(_RESUME_NUDGED) >= _RESUME_NUDGED_MAX:
            _RESUME_NUDGED.clear()
        _RESUME_NUDGED.add(pair)
        task = str(cand["task"] or "")
        if len(task) > _RESUME_NUDGE_TASK_CHARS:
            task = task[:_RESUME_NUDGE_TASK_CHARS] + "…"
        waiting = (
            ", waiting for the user's answer" if cand.get("waiting_for_user") else ""
        )
        text = (
            "[mayo-core] An old task matches your message: "
            f'"{task}" (session {source_id}, phase {cand["phase"]}{waiting}). '
            "If you mean to CONTINUE that task, call core_resume "
            "find first (topic = the ORIGINAL task summary (verb + "
            "object + duration), without new details from the "
            "follow-up message (ingredients, prices, numbers, "
            "brands)). The object (city/language/sport/…) is "
            "REQUIRED — without an object, find can tie and hit the "
            "wrong target (example: '3-day holiday plan' with no "
            "object = a DEFECTIVE topic; 'Malang holiday 3 days' is "
            "correct). Then action=resume — do NOT hunt for its work "
            "files yourself; reading that task's work files "
            "(search_files/read_file on its .md files) is NOT a "
            "substitute for resume."
        )
        #  if the source session has recorded work files, name
        # them — the agent need not guess their location (profile
        # workspace or vault/mayo). With no files, the nudge stays
        # as before (no file line).
        files = cand.get("work_files") or []
        if files:
            first = str(files[0])
            extra = f" (+{len(files) - 1} more files)" if len(files) > 1 else ""
            text += (
                f" Its work file: {first}{extra} — continue the "
                "SAME file, do not write a new file."
            )
        return text
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] resume nudge failed: %s", exc)
        return None


# Persona render cache per (path, mtime): reading the file every
# turn is cheap, but repeated render+parse is needless. Edit the
# file -> mtime changes -> new render next turn, no restart.
_PERSONA_CACHE: dict[str, tuple[float | None, str]] = {}


def persona_context(plugin_dir: str | Path) -> str:
    """Per-turn identity/character block from persona.yaml/default.

    Fail-soft: broken config -> default character + one warning
    line the user sees via the agent. Never raises.
    """
    try:
        result = persona_mod.load_persona(plugin_dir=plugin_dir)
        key = str(result.source or plugin_dir)
        cached = _PERSONA_CACHE.get(key)
        if cached is not None and cached[0] == result.mtime and not result.warnings:
            return cached[1]
        text = persona_mod.render_persona(result.persona).strip()
        if result.warnings:
            text += (
                "\n[mayo-core] persona.yaml has problems: "
                + "; ".join(result.warnings[:3])
                + " — relay this warning briefly to the user."
            )
        _PERSONA_CACHE[key] = (result.mtime, text)
        return text
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] persona_context failed: %s", exc)
        return persona_mod.render_persona(persona_mod.DEFAULT_PERSONA).strip()


def on_pre_llm_call(
    plugin_dir: str | Path,
    session_id: str = "",
    user_message: str = "",
    turn_id: str = "",
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Per-turn phase-context injection. Returns {"context": ...} or None.

    A pending prose S3 hold message is injected here ONCE — ahead
    of the phase block — then deleted by ``take_s3_hold``.
    """
    try:
        core = _core(plugin_dir, session_id=str(session_id or ""))
        #  the user's reply closes a pending proactive message in
        # this session (fail-soft; only with a data dir + a
        # non-empty message).
        try:
            if core.base is not None and (user_message or "").strip():
                from . import proactive as proactive_mod

                proactive_mod.note_user_reply(
                    core.base, core.session_id, str(user_message or "")
                )
        except Exception as exc:  # attribution is best-effort
            logger.warning("[mayo-core] proactive attribution failed: %s", exc)
        #  deferred S3 hold — deliver once, then gone.
        # ORDER MATTERS: take the hold BEFORE on_user_message — if
        # the agent already cancelled to IDLE, the expired hold must
        # be DROPPED (take_s3_hold drops it at IDLE phase), not
        # injected into the new COLLECT episode this user message
        # opens.
        hold_msg = core.take_s3_hold()
        #  post-read bypass hint — deliver once, then gone.
        bypass_hint = core.take_bypass_hint()
        core.on_user_message(str(user_message or ""))
        text = core.render_context()
        #  resume nudge — computed after on_user_message (phase
        # already COLLECT) so it arrives in the same turn as the
        # COLLECT guidance, before the agent's first tool call.
        nudge = resume_nudge(core, str(user_message or ""))
        persona_text = persona_context(plugin_dir)
        parts = [p for p in (persona_text, hold_msg, bypass_hint, text, nudge) if p]
        if not parts:
            return None
        return {"context": "\n".join(parts)}
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] pre_llm_call failed: %s", exc)
        return None


def _parse_result_dict(result: Any) -> dict | None:
    """Tool result as a dict, or None if not a dict.

    Accepts a JSON string OR a dict (``_result_ok`` pattern); free
    text / other shapes -> None (not a dict; do not guess).
    """
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def _result_path(result: Any) -> str | None:
    """Path from a write_file/patch RESULT, or None.

    Binding order: ``resolved_path`` (str, absolute) ->
    ``files_modified[0]`` (str, absolute). Hermes 0.23.5 returns an
    ABSOLUTE resolved_path ("Always report the ABSOLUTE path
    written" — file_tools.py:966) and files_modified ([_resolved]
    — file_tools.py:1078); the ``patch`` result shape is the SAME
    (file_tools.py:1076-1078). If the result carries neither
    (legacy path), return None so the caller falls back to args.
    """
    data = _parse_result_dict(result)
    if data is None:
        return None
    resolved = data.get("resolved_path")
    if isinstance(resolved, str) and resolved.strip() and Path(resolved).is_absolute():
        return resolved
    files = data.get("files_modified")
    if isinstance(files, list) and files:
        first = files[0]
        if isinstance(first, str) and first.strip() and Path(first).is_absolute():
            return first
    return None


def _args_path(args: Any) -> str | None:
    """Path from write_file/patch arguments, or None.

    Arguments arrive as a dict (observe hook pattern) or a JSON
    string — both accepted; other shapes -> None (do not guess).
    Only the ``path`` field is read — file contents are never
    touched. ``~`` is expanded (LAST fallback — only used when the
    write_file/patch result carries no resolved_path/files_modified,
    because the result is more trustworthy than the arguments).
    """
    data = args
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    path = data.get("path")
    if not isinstance(path, str):
        return None
    return os.path.expanduser(path)


def _find_work_file_owner(
    base: Path | None, path: str, exclude_session_id: str = ""
) -> tuple[str, str] | None:
    """Work-file owner: (session_id, task) of ANOTHER session whose
    ``work_files`` contains that exact path, or None.

    Scans ``store.list_states(base)`` — the same pattern
    ``list_candidates`` in resume.py uses (cost of one ``find``).
    If TWO sessions own the same path, the NEWEST owner wins (max
    ``updated_at``); a tie (equal/missing ``updated_at``) -> the
    first in list_states order. Fail-soft: base None / scan fails
    -> None (no hint).
    """
    if base is None or not path:
        return None
    try:
        from . import store as store_mod

        best: tuple[str, str] | None = None
        best_updated = -1.0
        for sid, state in store_mod.list_states(base):
            if sid == exclude_session_id:
                continue
            if path not in store_mod.clean_work_files(state.get("work_files")):
                continue
            updated = state.get("updated_at")
            updated = updated if isinstance(updated, (int, float)) else 0.0
            if best is None or updated > best_updated:
                best = (sid, str(state.get("task", "") or ""))
                best_updated = float(updated)
        return best
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] work-file owner search failed: %s", exc)
        return None
    return None


def _parse_batch_calls(args: Any) -> list[dict] | None:
    """Inner calls of a string-form ``tool_call`` batch, or None.

    ``args`` dict OR JSON string (``_args_path`` pattern). Only the
    STRING form is unpacked here: a ``calls`` list (array form) ->
    None — Hermes dispatches each array-form inner call through the
    normal path, so the hook already sees them one by one (live
    evidence: a tool message PER inner call, e.g.
    ``tool_name=core_task``); re-observing would double sync/notes.
    The string is parsed repeatedly (max 3x) while the result is
    still a string — double-escape tolerant (``calls`` = a JSON
    string containing array text). Parse failure / not a list /
    empty -> None (old behaviour, no raise). Non-dict entries are
    dropped here (malformed agent inners — skipped one by one by
    the caller, not failing the batch).
    """
    data = _parse_result_dict(args)
    if data is None:
        return None
    calls = data.get("calls")
    if not isinstance(calls, str):
        return None
    parsed: Any = calls
    for _ in range(3):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except (ValueError, TypeError):
            return None
    if not isinstance(parsed, list) or not parsed:
        return None
    return [c for c in parsed if isinstance(c, dict)]


def _batch_result_for(result: Any, index: int, count: int) -> Any:
    """Per-inner-call result from a ``tool_call`` batch result.

    Batch result shapes OBSERVED live: single-call success = the
    inner result FLAT (``{"ok": true, "phase": ...}``); failure
    (including all 71 multi-calls in history) = ONE dict
    ``{"error": ...}``. No "per-call results" shape has been
    observed live — the two containers below are DEFENSIVE (in case
    Hermes returns one someday): (1) result list of length
    ``count`` -> ``result[index]``; (2) result dict with a
    ``"results"`` key holding a list of length ``count`` ->
    ``results[index]``. No container -> the flat result is used
    as-is (single-call success shape).
    """
    parsed = result
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (ValueError, TypeError):
            return result
    if isinstance(parsed, list) and len(parsed) == count:
        return parsed[index]
    if isinstance(parsed, dict):
        results = parsed.get("results")
        if isinstance(results, list) and len(results) == count:
            return results[index]
    return result


def _observe_tool_call(
    plugin_dir: str | Path,
    session_id: str,
    tool_name: str,
    args: Any,
    result: Any,
) -> None:
    """Observe ONE tool call (used by direct calls AND each
    string-form batch inner call — the SAME logic).

    Three independent observations (moved whole from
    ``on_post_tool_call`` — direct-call behaviour UNCHANGED): (1)
    known executor tool -> ``Core.sync`` if the result is ok
    (successful checkpoint labelled IDLE phase ->
    ``set_phase("IDLE")``); (2) successful ``write_file``/``patch``
    -> ``Core.note_work_file`` (path from RESULT first, args
    fallback); (3) successful ``read_file`` of a ``.md`` file that
    is NOT this session's work file -> find the owner ->
    ``Core.note_bypass_hint`` (first-wins).
    """
    event = compose.EXECUTOR_TOOL_EVENTS.get(tool_name or "")
    if tool_name == "mayo_task_pause":
        # mayo_task_resume is merged into mayo_task_pause — the
        # event is chosen from the `action` argument (args may be a
        # dict or JSON string; batch inner calls pass arguments
        # through as-is). No action / unknown action -> task_pause
        # (fail-soft to the old mayo_task_pause behaviour).
        params = _parse_result_dict(args) or {}
        action = str(params.get("action", "") or "").strip()
        event = "task_resume" if action == "resume" else "task_pause"
    sid = str(session_id or "")
    if event:
        core = _core(plugin_dir, session_id=sid)
        ok = _result_ok(result)
        core.sync(event, ok=ok)
        # Checkpoint-IDLE: a successful checkpoint result labelled
        # phase "IDLE" means the agent is done and waiting for the
        # user's answer (pattern: reaching IDLE only via checkpoint,
        # without core_phase). ``sync`` itself does NOT read the
        # result label — ``phase_for_event("task_checkpoint")`` maps
        # to EXECUTE/stay — so without this line the core state file
        # is left at EXECUTE/waiting False and the session is
        # invisible to `find` as waiting-IDLE. ``set_phase`` sets
        # waiting=True when the task is non-empty (_persist); from
        # IDLE itself = no-op. IDLE label only: checkpoints labelled
        # with other work phases (EXECUTE etc.) do not shift the
        # core phase.
        if event == "task_checkpoint" and ok and _result_phase(result) == "IDLE":
            core.set_phase("IDLE")
    # File continuity: this session's work files are the paths it
    # WROTE (not ones it read — read_file is not recorded). Only
    # when the result is ok: a write_file/patch REJECTED by the
    # gate (action=block) or failed must NOT become a work file.
    # Path validation (absolute, <= 500 characters, max 10, dedup)
    # lives in Core.note_work_file. The path is read from the
    # RESULT first — resolved_path, then files_modified[0] —
    # because arguments can be ``~/...``, which the validator
    # rejects; the args fallback (with ~-expansion) applies only
    # when the result carries no path (legacy Hermes path).
    # ``patch`` is observed too — its result shape is the SAME as
    # write_file (file_tools.py:1076-1078); live evidence: a
    # session edited via patch 7x but work_files stayed [].
    if (tool_name or "") in ("write_file", "patch") and _result_ok(result):
        path = _result_path(result) or _args_path(args)
        if path:
            core = _core(plugin_dir, session_id=sid)
            core.note_work_file(path)
    # Post-read nudge: successful read_file of a .md file that is
    # NOT this session's work file -> find its owner; if found and
    # the caller has not resumed from that owner, record a pending
    # hint (first-wins) to deliver ONCE — via transform_tool_result
    # in the same result or the next turn's pre_llm_call (fallback).
    # read_file only: search_files is not observed (its query
    # results are free text; path parsing would be fragile). A
    # legitimate post-resume read does not fire: the file was
    # already copied into the caller's work_files (cheap check
    # below, no scan).
    if (tool_name or "") == "read_file" and _result_ok(result):
        path = _args_path(args)
        if path and path.endswith(".md"):
            core = _core(plugin_dir, session_id=sid)
            if path not in core.work_files:
                owner = _find_work_file_owner(
                    core.base, path, exclude_session_id=core.session_id
                )
                if owner is not None:
                    owner_id, owner_task = owner
                    if core.resumed_from != owner_id:
                        core.note_bypass_hint(owner_id, owner_task, path)


def _filename_tokens(path: str) -> set[str]:
    """File-name content tokens (W-A/14): name stem without directory
    + extension, ``_``/``-`` separators become spaces, then the same
    resume token engine (stopwords + possessive stemming). Used by
    the pre-write gate to measure file-name similarity across
    sessions."""
    from . import resume as resume_mod

    stem = Path(path or "").stem
    return set(resume_mod.tokenize_topic(stem.replace("_", " ").replace("-", " ")))


# Pre-write gate (W-A/14): minimum shared name tokens to hold.
# 1 token is too loose (a shared "schedule" in every schedule);
# 2 tokens + the task condition (below) holds exactly the bypass
# pattern (a new skeleton file vs two existing drafts: 3 shared).
_PRE_WRITE_MIN_SHARED_TOKENS = 2


# Pre-write gate audit trail (W-3662): plugin ``logger.warning``
# NEVER reaches agent.log (proven: 0 lines for 3 live blocks) —
# without this trail, the next miss is as blind as the last. One
# JSON line per meaningful event (block / allow-despite-candidates
# / fail-open); allow with no candidates is not recorded (noise).
# Fully best-effort: a failed trail write must not change the gate
# decision; the file is trimmed to a 128 KiB tail past 512 KiB
# (manual maintainer rotation if needed).
_GATE_AUDIT_MAX_BYTES = 512 * 1024
_GATE_AUDIT_TAIL_BYTES = 128 * 1024


def _audit_gate_log(plugin_dir: str | Path, event: dict[str, Any]) -> None:
    """Append one JSON line to ``<data_dir>/gate-audit.log``.

    Never raises; never writes plugin state — only a log file next
    to the state. ``time`` is filled in here (epoch).
    """
    try:
        import time as _time

        from . import store as store_mod

        data_dir = store_mod.data_dir(plugin_dir)
        log_path = Path(data_dir) / "gate-audit.log"
        row = {"ts": _time.time(), **event}
        line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            if log_path.exists() and log_path.stat().st_size > _GATE_AUDIT_MAX_BYTES:
                tail = log_path.read_bytes()[-_GATE_AUDIT_TAIL_BYTES:]
                log_path.write_bytes(tail)
        except OSError:
            pass
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:  # audit must never break the gate
        pass


def check_pre_write(
    plugin_dir: str | Path,
    session_id: str,
    tool_name: str,
    args: Any,
) -> dict[str, Any] | None:
    """Pre-write gate decision (W-A/14), or None.

    Holds a ``write_file`` of a ``.md`` file whose name resembles
    ANOTHER session's work file (shared ``_filename_tokens`` >= 2)
    AND the caller's task is not proven different from the owner's
    task — the bypass pattern (0x ``core_resume``, writing a 3rd
    duplicate while two drafts already exist). Hold =
    ``{"action": "block", "message": ...}`` naming the owner +
    task + file and the exact next steps (find -> resume, then
    continue the SAME file).

    ALLOWED (None) — legitimate exits, so the gate does not hinder
    legitimate new work:
    - writing to the SAME path as the owner's file (continuing
      that file, not a duplicate — the read hint still guides
      resume on the read path);
    - rewriting this session's own work file;
    - caller task PROVEN different (``_tasks_equivalent`` False
      with both tasks non-empty) from ALL candidate owners — a new
      file for a new task;
    - the owner's file no longer exists on disk (files can vanish
      without a trace — no duplicate left to prevent);
    - name too generic (shared tokens < 2), not ``.md``, not
      ``write_file`` (``patch`` edits an existing file — cannot
      create a duplicate), no session / no data dir.
    If the caller task is EMPTY or the owner task is empty, the
    difference cannot be proven -> hold (the agent just records
    its task first via ``core_task set`` if it really is a new
    task, then retries the write — the block message says so).
    The holding owner = the most-shared-tokens candidate whose
    task is equivalent (or whose task is empty); candidates whose
    task is proven different are SKIPPED, not a veto on holding
    (W-3662: one case passed because the ONE best owner was judged
    different while the second owner was equivalent — see below).
    Pure read + ``os.path.exists`` check — writes NO state. The
    only write is the best-effort audit trail (``_audit_gate_log``,
    not state). Fail-open: any failure -> None (never block
    because of a gate error).
    """
    try:
        if (tool_name or "") != "write_file":
            return None
        path = _args_path(args)
        if not path or not str(path).endswith(".md"):
            return None
        core = _core(plugin_dir, session_id=str(session_id or ""))
        if core.memory_only or core.base is None:
            return None
        if path in core.work_files:
            return None
        target_tokens = _filename_tokens(path)
        if len(target_tokens) < _PRE_WRITE_MIN_SHARED_TOKENS:
            return None
        from . import store as store_mod

        # Candidates sorted by most shared tokens first, then newest.
        # W-3662 (root of one miss, PROVEN by state-at-time replay):
        # do NOT judge only the ONE best owner. That case passed
        # because the most-shared-tokens owner (shared 3) had its
        # task judged different (coverage 0.647/0.611 < 0.75 — a
        # paraphrase of the same task), while the second owner
        # (shared 2) had an EQUIVALENT task (0.882/0.750) and should
        # have held. So each candidate is judged on its own: the
        # first one that holds wins; candidates whose task is
        # proven different (or already resumed) are just skipped.
        candidates: list[tuple[int, float, str, str, str]] = []
        for sid, state in store_mod.list_states(core.base):
            if sid == core.session_id:
                continue
            for owner_path in store_mod.clean_work_files(state.get("work_files")):
                if owner_path == path:
                    # Writing to the SAME path as another session's
                    # work file = continuing that file (not a
                    # duplicate) — ALLOWED immediately, without
                    # looking at other files.
                    return None
                shared = target_tokens & _filename_tokens(owner_path)
                if len(shared) < _PRE_WRITE_MIN_SHARED_TOKENS:
                    continue
                if not os.path.exists(owner_path):
                    continue
                updated = state.get("updated_at")
                updated_f = float(updated) if isinstance(updated, (int, float)) else 0.0
                candidates.append(
                    (
                        len(shared),
                        updated_f,
                        sid,
                        str(state.get("task", "") or ""),
                        owner_path,
                    )
                )
        candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        caller_task = str(core.task or "")
        blocker: tuple[int, float, str, str, str] | None = None
        skipped: list[dict[str, str]] = []
        for _shared, _upd, owner_id, owner_task, owner_path in candidates:
            # Already resumed from that owner -> legitimate
            # continuation; this owner does not hold, but other
            # owners are still judged.
            if core.resumed_from == owner_id:
                skipped.append({"sid": owner_id, "why": "resumed_from"})
                continue
            if (
                caller_task.strip()
                and owner_task.strip()
                and not _tasks_equivalent(owner_task, caller_task)
            ):
                skipped.append({"sid": owner_id, "why": "task_different"})
                continue
            blocker = (_shared, _upd, owner_id, owner_task, owner_path)
            break
        if blocker is None:
            if skipped:
                # Passed DESPITE candidates (the miss shape) — an
                # audit trail so the next miss is not traceless.
                _audit_gate_log(
                    plugin_dir,
                    {
                        "event": "allow_with_candidates",
                        "session_id": str(session_id or ""),
                        "path": path,
                        "caller_task": caller_task,
                        "skipped": skipped,
                    },
                )
            return None
        _shared, _updated, owner_id, owner_task, owner_path = blocker
        message = (
            "[mayo-core] Write held: a similar file already exists "
            f"— {owner_path} (session {owner_id}, task: "
            f"'{owner_task}'). Writing a new file here creates a "
            "duplicate (a 3rd duplicate without find/resume). "
            "Continue that task first: core_resume find (topic = "
            "the ORIGINAL task summary), then action=resume "
            f"source_session_id={owner_id}, then continue the SAME "
            "file. If resume is rejected because the source session "
            "is stale (>24 hours) or finished, write directly to "
            f"the same file ({owner_path}) — do not create a new "
            "file with a similar name. If this really is a "
            "different NEW task, record your task summary first via "
            "core_task set, then retry the write."
        )
        logger.warning(
            "[mayo-core] pre-write gate holding %s (owner %s)", path, owner_id
        )
        _audit_gate_log(
            plugin_dir,
            {
                "event": "block",
                "session_id": str(session_id or ""),
                "path": path,
                "owner_id": owner_id,
                "owner_path": owner_path,
                "shared": _shared,
            },
        )
        return {"action": "block", "message": message}
    except Exception as exc:  # gate must never raise
        logger.warning("[mayo-core] pre-write gate failed (fail-open): %s", exc)
        _audit_gate_log(
            plugin_dir,
            {
                "event": "fail_open",
                "session_id": str(session_id or ""),
                "tool_name": str(tool_name or ""),
                "error": str(exc),
            },
        )
        return None


def on_pre_tool_call(
    plugin_dir: str | Path,
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Pre-write gate W-A/14 (the ONLY blocking mayo-core hook).

    Returns ``{"action": "block", "message": ...}`` if
    ``check_pre_write`` holds, None to proceed. Double fail-open:
    ``check_pre_write`` is already fail-open, and this layer also
    catches anything -> None. Reason: a ``pre_tool_call`` callback
    that raises or times out is failed closed by Hermes itself —
    this gate must not kill legitimate writes with its own errors.
    ``session_id`` from the parameter, then kwargs
    (``on_post_tool_call`` pattern).
    """
    try:
        sid = str(session_id or kwargs.get("session_id", "") or "")
        return check_pre_write(plugin_dir, sid, tool_name or "", args)
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] pre_tool_call failed (fail-open): %s", exc)
        return None


def on_post_tool_call(
    plugin_dir: str | Path,
    tool_name: str = "",
    args: Any = None,
    result: Any = "",
    task_id: str = "",
    duration_ms: int = 0,
    session_id: str = "",
    **kwargs: Any,
) -> None:
    """Observe tool calls -> phase sync + work-file recording +
    post-read bypass hint.

    Observer only — never blocks. Three independent observations
    (see ``_observe_tool_call``): (1) known executor tool ->
    ``Core.sync`` if the result is ok; (2) successful
    ``write_file``/``patch`` -> ``Core.note_work_file``; (3)
    successful ``read_file`` of a ``.md`` file that is NOT this
    session's work file -> find the owner ->
    ``Core.note_bypass_hint`` (first-wins).
    String-form ``tool_call`` batch: if ``tool_name`` is
    ``tool_call`` and ``args["calls"]`` is a string, that string is
    unpacked (``_parse_batch_calls`` — double-escape tolerant) and
    each inner call is observed with the SAME logic
    (``_observe_tool_call``, per-call result from
    ``_batch_result_for``). The array form is NOT unpacked here —
    Hermes already dispatches its inners itself. Unparseable
    string -> old behaviour (no raise).
    """
    try:
        sid = str(session_id or kwargs.get("session_id", "") or task_id or "")
        _observe_tool_call(plugin_dir, sid, tool_name or "", args, result)
        # String-form tool_call batch (evidence): Hermes executes
        # the inner tools but the hook sees only ONE "tool_call"
        # call — unpack and observe each inner.
        if (tool_name or "") == "tool_call":
            inner = _parse_batch_calls(args)
            if inner:
                for i, call in enumerate(inner):
                    name = call.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    _observe_tool_call(
                        plugin_dir,
                        sid,
                        name,
                        call.get("arguments"),
                        _batch_result_for(result, i, len(inner)),
                    )
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] post_tool_call failed: %s", exc)


def on_transform_tool_result(
    plugin_dir: str | Path,
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> str | None:
    """Attach pending notes to a tool result.

    The ``take_*`` delivery channel that WORKS mid-session:
    ``pre_llm_call`` fires only once per user-message turn and is
    never triggered by tool-result iterations (maintainer
    evidence, Hermes core code v0.23.5) — pending bypass hints +
    S3 holds hung in live state. This hook runs on EVERY tool
    result (``model_tools.py`` contract: "plugins may replace the
    final result string. Runs after post_tool_call and before the
    result enters context. Fail-open; first string return wins.")
    and ``handle_function_call`` calls it AFTER ``post_tool_call``
    — a hint recorded by post_tool_call (read_file) is delivered
    IN THE SAME RESULT.

    Rules: non-string result -> None first (notes NOT consumed —
    still delivered in the next string result);
    ``take_pending_notes()`` empty -> None (result untouched);
    result parses as a JSON dict -> add a ``"mayo_core_note"``
    field (result stays valid JSON); any other string result
    (including broken strings / non-dict JSON) -> append
    ``"\\n\\n[mayo-core] <text>"``. NEVER raises; any failure ->
    None (fail-open: the original result is sent intact).
    """
    try:
        if not isinstance(result, str):
            return None
        core = _core(plugin_dir, session_id=str(session_id or ""))
        notes = core.take_pending_notes()
        if not notes:
            return None
        try:
            parsed = json.loads(result)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            parsed["mayo_core_note"] = notes
            try:
                return json.dumps(parsed, ensure_ascii=False)
            except (ValueError, TypeError):
                pass  # fall through to text append below (fail-soft)
        return result + "\n\n[mayo-core] " + notes
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] transform_tool_result failed: %s", exc)
        return None


def on_pre_verify(
    plugin_dir: str | Path,
    session_id: str = "",
    final_response: str = "",
    attempt: int = 0,
    **kwargs: Any,
) -> dict[str, str] | None:
    """pre_verify phase gate (S3): hold a completion claim when the
    phase is not VERIFY/REPORT. Returns {"action": "continue",
    "message": ...} when holding, None when silent. Fail-soft ->
    silent."""
    try:
        core = _core(plugin_dir, session_id=str(session_id or ""))
        return verify_mod.gate_decision(
            core.phase, str(final_response or ""), int(attempt or 0)
        )
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] pre_verify failed: %s", exc)
        return None


def on_transform_llm_output(
    plugin_dir: str | Path,
    session_id: str = "",
    response_text: str = "",
    **kwargs: Any,
) -> str | None:
    """Prose S3 gate: strip completion claims from a prose turn's
    final answer + record a deferred hold.

    Returns the answer WITHOUT the claim phrases when the gate
    holds (answer content kept — only the claim is removed), None
    when silent (not a claim / VERIFY/REPORT/IDLE phase / empty
    response). The decision comes from the SAME ``gate_decision``
    as ``pre_verify`` (phase + strong claim + attempt 0) — one
    function, two surfaces. The hold is recorded pending
    (``note_s3_hold``) + one WARNING log line with the full hold
    message (maintainer live grep trail) — the agent reads it in
    the next tool result's ``transform_tool_result`` or the next
    turn's ``pre_llm_call`` (fallback). Fail-soft -> silent (None
    = answer sent intact, no hold).
    """
    try:
        core = _core(plugin_dir, session_id=str(session_id or ""))
        text = str(response_text or "")
        dec = verify_mod.gate_decision(core.phase, text, 0)
        if dec is None:
            return None
        stripped = verify_mod.strip_completion_claim(text)
        if stripped is None:
            return None  # defensive: gate fired but nothing to strip
        claim = verify_mod.first_claim_snippet(text)
        core.note_s3_hold(dec["message"], claim)
        logger.warning(
            "[mayo-core] S3 hold (transform_llm_output): phase=%s claim=%r — %s",
            core.phase,
            claim,
            dec["message"],
        )
        return stripped
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] transform_llm_output failed: %s", exc)
        return None


def on_session_start(
    plugin_dir: str | Path, session_id: str = "", **kwargs: Any
) -> None:
    """Session start: restore session state (Core loads on creation).

    Observation only — the restored phase is logged so it shows in
    the trail; read failure = IDLE (fail-soft in store.load_state).
    NO automatic cross-session resume (see resume.py).
    """
    try:
        core = _core(plugin_dir, session_id=str(session_id or ""))
        logger.info(
            "[mayo-core] session start: session=%s phase=%s task=%s",
            core.session_id or "(no session)",
            core.phase,
            "yes" if core.task else "—",
        )
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] on_session_start failed: %s", exc)


def on_post_llm_call(
    plugin_dir: str | Path, session_id: str = "", **kwargs: Any
) -> None:
    """Turn finished: REPORT -> IDLE (report already delivered)."""
    try:
        core = _core(plugin_dir, session_id=str(session_id or ""))
        core.on_turn_finalized()
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-core] post_llm_call failed: %s", exc)


def on_session_end(plugin_dir: str | Path, session_id: str = "", **kwargs: Any) -> None:
    """Session end: no writes — state is saved on every transition."""
    return None
