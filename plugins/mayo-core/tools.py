"""mayo-core tools: six thin, fail-soft tools over Core.

core_phase (read/move phase, validated transitions), core_task
(read/set/clear the active task summary), core_status (snapshot),
core_sync (follow executor events), core_resume (find/resume a task
from another session), core_proactive (record sent messages, hit-rate
status). Illegal requests return ok:false with the legal options.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from . import phases
from .core import Core
from .store import MAX_TASK_CHARS

logger = logging.getLogger(__name__)

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "core_phase": {
        "name": "core_phase",
        "description": (
            "Read or move Mayo's work phase (IDLE -> COLLECT -> PLAN -> "
            "EXECUTE -> VERIFY -> REPORT -> IDLE). Set the phase when "
            "starting / moving work stages; VERIFY must check evidence "
            "before claiming done. Illegal transitions are rejected "
            "with the list of legal destinations. "
            'Example: {"action": "set", "phase": "EXECUTE", '
            '"reason": "starting step 1"}. Without "action": '
            "phase/target_phase/fase present -> set; none of the "
            "three -> error."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["get", "set"],
                    "description": "'get' = read current phase; 'set' = move phase.",
                },
                "phase": {
                    "type": "string",
                    "description": "Target phase (required if action=set).",
                },
                "reason": {
                    "type": "string",
                    "description": "Short reason for moving (logged).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID; empty = memory only (no disk writes).",
                },
            },
            "required": [],
        },
    },
    "core_task": {
        "name": "core_task",
        "description": (
            "Read / set / clear Mayo's active task summary (Active "
            "Focus: what the user asked for). REQUIRED when starting a "
            "multi-step task (together with mayo_task_start): without "
            "this summary, another session cannot find this task via "
            "core_resume. Max 500 characters; longer is rejected. "
            'Example: {"action": "set", "summary": "Picnic plan: item '
            'list + costs to a file, then ask location choice"}. '
            'Without "action": summary/task_summary present -> set; '
            'neither -> error; "objective" is not an alias.'
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["get", "set", "clear"],
                    "description": "'get' = read; 'set' = store; 'clear' = empty.",
                },
                "summary": {
                    "type": "string",
                    "description": "Task summary (required if set, max 500).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID; empty = memory only (no disk writes).",
                },
            },
            "required": [],
        },
    },
    "core_status": {
        "name": "core_status",
        "description": (
            "Read-only harness-core snapshot: current phase, legal "
            "next destinations, active task, transition count, last "
            "N transitions, and the proactive hit-rate summary."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Recent transitions (default 10, max 50).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID; empty = memory only (no disk writes).",
                },
            },
            "required": [],
        },
    },
    "core_sync": {
        "name": "core_sync",
        "description": (
            "Align the phase with a mayo-executor task event/status: "
            "task_start->COLLECT, task_checkpoint->EXECUTE, "
            "gates_check->VERIFY, task_complete/task_abandon->REPORT, "
            "task_pause/task_resume=frozen. A failed event does not "
            "change the phase. 'lessons' = executor lessons (max 1000 "
            "characters) carried into COLLECT."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "event": {
                    "type": "string",
                    "enum": [
                        "task_start",
                        "task_checkpoint",
                        "gates_check",
                        "task_complete",
                        "task_pause",
                        "task_resume",
                        "task_abandon",
                    ],
                    "description": "Executor event (empty if using task_status).",
                },
                "task_status": {
                    "type": "string",
                    "enum": ["active", "paused", "blocked", "done", "abandoned"],
                    "description": "Executor task status (fallback, no event).",
                },
                "checkpoints": {
                    "type": "integer",
                    "description": "Task checkpoint count (for active status).",
                },
                "lessons": {
                    "type": "string",
                    "description": "Executor lessons for COLLECT (max 1000).",
                },
                "ok": {
                    "type": "boolean",
                    "description": "False = event failed -> phase unchanged.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID; empty = memory only (no disk writes).",
                },
            },
            "required": [],
        },
    },
    "core_resume": {
        "name": "core_resume",
        "description": (
            "Find / restore an old session's phase+task into this "
            "session (explicit — no automatic resume). Correct "
            'example: {"action": "find", "topic": "running training '
            'schedule", "mode": "topic"} then {"action": "resume", '
            '"source_session_id": "<id from the find result>"}. '
            'Without "action": source_session_id present -> resume; '
            "topic present or mode=latest -> find; neither -> error. "
            "Find/resume results carry work_files — the source "
            "session's work-file paths; continue the SAME files, do "
            "not write new files. Call this FIRST when the user in a "
            "new session says 'continue'/'lanjutkan' about an old "
            "task, BEFORE "
            "memory_recall or file reads — old memory/files may hold "
            "a DIFFERENT, already-finished task. 'find' searches "
            "candidates by topic (default) or latest session "
            "(mode=latest); 'resume' restores a candidate; 'list' "
            "shows eligible + stale candidates (read-only, aging "
            "observation). Stale candidates >24 hours are not used. "
            "Resume is rejected while this session has an active "
            "phase. Find alone is not resume, and reading session "
            "files directly is NOT a substitute for resume. Topic = "
            "the ORIGINAL task summary (verb + object + duration), "
            "without new details from the follow-up message "
            "(ingredients, prices, numbers, brands). The object is "
            "REQUIRED — a topic without an object is DEFECTIVE: topic "
            '"3-day holiday plan" is wrong (1.0-vs-1.0 tie, city may '
            'be wrong); topic "Malang holiday 3 days" is correct. '
            'Example: topic "small kitchen renovation" is correct; '
            'topic "small kitchen renovation granite table budget '
            '12 million" is wrong — new detail is not part of the '
            "original topic (find only helps when that detail is a "
            "number/unit at the tail — see token-trimmed below). If "
            "the topic already contains new detail, find can trim up "
            "to 2 tail words that are numbers/units (match_method "
            "'token-trimmed', trimmed words reported in "
            "dropped_tokens) — check those words before resuming; "
            "detail other than numbers/units still makes find fail "
            "(found:false)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["find", "resume", "list"],
                    "description": (
                        "'find' = search candidates; 'resume' = restore; "
                        "'list' = eligible + stale candidates "
                        "(read-only, for aging observation)."
                    ),
                },
                "topic": {
                    "type": "string",
                    "description": "Task topic (for mode=topic).",
                },
                "mode": {
                    "type": "string",
                    "enum": ["topic", "latest"],
                    "description": "Recovery key: 'topic' (default) or 'latest'.",
                },
                "source_session_id": {
                    "type": "string",
                    "description": "Source session ID (for direct action=resume).",
                },
                "max_age_hours": {
                    "type": "number",
                    "description": "Candidate staleness limit in hours (default 24).",
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "Target session ID (this session). The harness "
                        "caller identity wins when present — this field "
                        "is only a fallback when the harness gives no "
                        "session_id."
                    ),
                },
            },
            "required": [],
        },
    },
    "core_proactive": {
        "name": "core_proactive",
        "description": (
            "Proactive metrics: welcomed-message hit rate. "
            "'sent' records a sent proactive message; 'status' is the "
            "hit-rate summary (welcomed = user replies in the same "
            "session within 24 hours, not an explicit dismissal); "
            "'list' shows pending candidates. Replies are recorded "
            "automatically by the pre_llm_call hook."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["sent", "status", "list"],
                    "description": "Record sent / summary / pending.",
                },
                "topic": {
                    "type": "string",
                    "description": "Proactive message topic (for sent).",
                },
                "summary": {
                    "type": "string",
                    "description": "Message summary (for sent, max 500).",
                },
                "days": {
                    "type": "integer",
                    "description": "Summary window in days (default 30).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Proactive message session ID.",
                },
            },
            "required": ["action"],
        },
    },
}


def _ok(**kw: Any) -> str:
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


# File-state note: size of each work_files entry via
# ``os.path.getsize`` — fail-soft: a missing file -> the entry is
# dropped from the list, not an error. Used by find results
# (found:true) + resume (ok:true).
def _file_state(work_files: list[str]) -> tuple[list[dict[str, Any]], int]:
    """``(file_state, total_bytes)`` for a work_files list."""
    state: list[dict[str, Any]] = []
    total = 0
    for path in work_files or []:
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        state.append({"path": path, "bytes": size})
        total += size
    return state, total


def _file_filled_warning(total_bytes: int) -> str:
    """Warning when a file is already filled (strengthened)."""
    return (
        f"The file is already filled ({total_bytes} bytes) — its "
        "contents exist; continue/add from its contents, do NOT "
        "rewrite from zero or discard filled-in detail. If your "
        "task is 'make a skeleton' over an ALREADY FILLED file, "
        "put that skeleton INTO the existing file (add the empty "
        "sections) — do NOT delete/overwrite filled-in detail with "
        "an empty skeleton."
    )


# Fail-soft alias ``topik`` -> ``topic``: a note naming the correct
# schema name, attached to the response when the alias is used —
# the agent learns without having to fail first. Not part of the
# schema (the alias is not declared — declaring it would teach the
# wrong name as canonical).
_TOPIK_ALIAS_NOTE = (
    "parameter 'topik' accepted as 'topic' — the correct schema name is 'topic'."
)


# Fail-soft alias ``find`` -> ``topic``: same pattern — the
# parameter name the agent used in a live call was ``find`` (the
# action name), not ``topic``.
_FIND_ALIAS_NOTE = (
    "parameter 'find' accepted as 'topic' — the correct schema name is 'topic'."
)


# Fail-soft aliases ``fase``/``target_phase`` -> ``phase`` and
# ``task_summary`` -> ``summary``: same pattern — aliases are not
# declared in the schema (declaring them would teach the wrong
# name as canonical); a note is attached to the response so the
# agent learns the canonical name.
_FASE_ALIAS_NOTE = (
    "parameter 'fase' accepted as 'phase' — the correct schema name is 'phase'."
)
_TARGET_PHASE_ALIAS_NOTE = (
    "parameter 'target_phase' accepted as 'phase' — the correct schema name is 'phase'."
)
_TASK_SUMMARY_ALIAS_NOTE = (
    "parameter 'task_summary' accepted as 'summary' — "
    "the correct schema name is 'summary'."
)


def _session_id(params: dict[str, Any], kwargs: dict[str, Any]) -> str:
    """Caller session identity: kwargs (harness) beats params (agent).

    ``params.session_id`` must not redirect a state-changing tool
    to another session — a test-session agent copied the find
    result's ``session_id`` (the SOURCE id) into the resume call,
    so ``restore_snapshot`` ran on the source, not the caller.
    Legitimate-use audit: NO tool targets another session via
    ``params.session_id`` — all six tools work on "this session";
    ``core_resume``'s cross-session target is
    ``source_session_id``; the ``list`` action reads the data
    directory regardless of session_id. ONE exception, outside
    this function: ``core_proactive`` action ``sent`` records
    against the TARGET session (``params.session_id`` — the
    session the proactive message was sent to; the caller is the
    scheduling cron); see the ``sent`` branch in the ``proactive``
    handler + the ``test_r7_multiday.ProactiveTargetSessionTest``
    pin. ``params`` is only a fallback when the harness gives no
    kwargs (direct calls/tests).
    """
    return str(kwargs.get("session_id", "") or params.get("session_id", "") or "")


def make_handlers(plugin_dir: str | Path) -> dict[str, Any]:
    """Tool handlers; ``plugin_dir`` bound at register() (pattern)."""

    def _core(params: dict[str, Any], kwargs: dict[str, Any]) -> Core:
        return Core(plugin_dir, session_id=_session_id(params, kwargs))

    def _data_dir(core: Core) -> Path | None:
        if core.memory_only or core.base is None:
            return None
        return core.base

    def phase(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            action = str(params.get("action", "") or "").strip().lower()
            core = _core(params, kwargs)
            # Fail-soft aliases ``target_phase``/``fase`` ->
            # ``phase``: normalization sits here, BEFORE action
            # branching AND action inference, so get/set AND
            # inference get it. Order: phase > target_phase > fase;
            # aliases only fill a gap.
            target = str(params.get("phase", "") or "")
            target_phase_alias = False
            fase_alias = False
            if not target.strip() and params.get("target_phase"):
                target = str(params.get("target_phase") or "")
                target_phase_alias = True
            if not target.strip() and params.get("fase"):
                target = str(params.get("fase") or "")
                fase_alias = True
            alias_note = (
                _TARGET_PHASE_ALIAS_NOTE
                if target_phase_alias
                else _FASE_ALIAS_NOTE
                if fase_alias
                else ""
            )
            # ``action`` optional — default inference WHEN empty:
            # phase/target_phase/fase present -> set; none of the
            # three -> the error below (with a correct example). An
            # unknown explicit action still errors.
            if not action and target.strip():
                action = "set"
            if action == "get":
                return _ok(
                    phase=core.phase,
                    allowed_next=list(phases.allowed_next(core.phase)),
                    task=core.task,
                )
            if action == "set":
                if not target.strip():
                    return _err("need 'phase' when action=set")
                frm = core.phase
                ok, err = core.set_phase(
                    target, reason=str(params.get("reason", "") or "")
                )
                if not ok:
                    return _err(err or "transition rejected")
                # Task-filling nudge — advancing phase without a
                # task summary is allowed (not blocked) but noted in
                # the response so the agent sees the emptiness.
                # Without core_task, another session cannot find
                # this task via core_resume.
                # The same nudge EXTENDS to transitions into IDLE —
                # that is exactly where task emptiness becomes
                # fatal. Live trace: the nudge fired on entering
                # PLAN, the agent ignored it, then entered IDLE
                # with no task and NO nudge at all (IDLE was not in
                # the tuple) and render_context at IDLE = None —
                # the waiting marker never fired
                # (waiting_for_user=false) and that session could
                # not be resumed. So entering IDLE from a work
                # phase carries a note both ways: no task -> fill it
                # BEFORE stopping; with a task -> confirm
                # waiting-IDLE was recorded (so the agent sees its
                # correct behaviour, not only its mistakes). From
                # REPORT there is no note: the task there is
                # finished history, not waiting.
                extra: dict[str, Any] = {}
                if not core.task and core.phase in (
                    "PLAN",
                    "EXECUTE",
                    "VERIFY",
                    "REPORT",
                ):
                    extra["note"] = (
                        "task not recorded yet — fill it via core_task "
                        "set, so another session can find this task"
                    )
                elif core.phase == "IDLE" and frm in (
                    "COLLECT",
                    "PLAN",
                    "EXECUTE",
                    "VERIFY",
                ):
                    if not core.task:
                        extra["note"] = (
                            "task not recorded yet — fill it via "
                            "core_task set BEFORE stopping, so another "
                            "session can find this task; IDLE with no "
                            "task = done, not waiting"
                        )
                    else:
                        extra["note"] = (
                            "waiting-IDLE recorded — this task awaits "
                            "the user's answer; another session can "
                            "continue it via core_resume find"
                        )
                # Alias note (if used) merged into the note — the
                # agent sees the canonical name.
                if alias_note:
                    extra["note"] = (
                        f"{extra['note']} {alias_note}"
                        if "note" in extra
                        else alias_note
                    )
                return _ok(
                    phase=core.phase,
                    allowed_next=list(phases.allowed_next(core.phase)),
                    transitions=core.transition_count,
                    **extra,
                )
            return _err(
                f"unknown action: {action!r} (known: get, set). "
                'Correct example: {"action": "set", "phase": "EXECUTE"} — '
                "without action: phase/target_phase/fase present -> set; "
                "none of the three -> this error."
            )
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_phase failed: %s", exc)
            return _err(str(exc))

    def task(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            action = str(params.get("action", "") or "").strip().lower()
            core = _core(params, kwargs)
            # Fail-soft alias ``task_summary`` -> ``summary``:
            # normalization BEFORE action branching AND action
            # inference. Order: summary > task_summary; the alias
            # only fills a gap. ``objective`` is REJECTED as an
            # alias (different semantics — not a task summary).
            summary = str(params.get("summary", "") or "")
            task_summary_alias = False
            if not summary.strip() and params.get("task_summary"):
                summary = str(params.get("task_summary") or "")
                task_summary_alias = True
            alias_note = _TASK_SUMMARY_ALIAS_NOTE if task_summary_alias else ""
            # ``action`` optional — default inference WHEN empty:
            # summary/task_summary present (non-empty) -> set;
            # neither -> the error below (with a correct example).
            if not action and summary.strip():
                action = "set"
            if action == "get":
                return _ok(task=core.task, phase=core.phase)
            if action == "set":
                if not summary.strip():
                    return _err("need a non-empty 'summary' when action=set")
                ok, err = core.set_task(summary)
                if not ok:
                    return _err(err or "task rejected")
                return _ok(
                    task=core.task,
                    phase=core.phase,
                    **({"note": alias_note} if alias_note else {}),
                )
            if action == "clear":
                ok, err = core.set_task("")
                if not ok:
                    return _err(err or "failed to clear the task")
                return _ok(task="", phase=core.phase)
            err = (
                f"unknown action: {action!r} "
                "(known: get, set, clear). "
                'Correct example: {"action": "set", "summary": "<summary>"} — '
                "without action: summary/task_summary present -> set; "
                "neither -> this error."
            )
            if params.get("objective"):
                err += " 'objective' is not an alias for 'summary'."
            return _err(err)
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_task failed: %s", exc)
            return _err(str(exc))

    def status(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            limit = params.get("limit", 10)
            try:
                limit = int(limit)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                limit = 10
            limit = max(0, min(50, limit))
            core = _core(params, kwargs)
            return json.dumps(core.status(limit=limit), ensure_ascii=False)
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_status failed: %s", exc)
            return _err(str(exc))

    def sync(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            from . import compose as compose_mod

            core = _core(params, kwargs)
            event = str(params.get("event", "") or "").strip()
            task_status = str(params.get("task_status", "") or "").strip()
            try:
                checkpoints = int(params.get("checkpoints", 0) or 0)
            except (TypeError, ValueError):
                checkpoints = 0
            ok = params.get("ok", True)
            ok = bool(ok) if not isinstance(ok, str) else ok.strip().lower() != "false"
            lessons = str(params.get("lessons", "") or "")
            if lessons and len(lessons) > compose_mod.MAX_LESSONS_CHARS:
                return _err(
                    f"lessons {len(lessons)} characters, max "
                    f"{compose_mod.MAX_LESSONS_CHARS} — summarize first"
                )
            res = core.sync(
                event=event,
                task_status=task_status,
                checkpoints=checkpoints,
                lessons=lessons,
                ok=ok,
            )
            if not res.get("ok"):
                return _err(str(res.get("error", "sync rejected")))
            return _ok(
                phase=res["phase"],
                changed=res["changed"],
                steps=res.get("steps", []),
                note=res.get("note", ""),
            )
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_sync failed: %s", exc)
            return _err(str(exc))

    def resume(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            from . import resume as resume_mod

            core = _core(params, kwargs)
            action = str(params.get("action", "") or "").strip().lower()
            mode = str(params.get("mode", "topic") or "topic").strip().lower()
            topic = str(params.get("topic", "") or "")
            # Fail-soft aliases ``topik`` -> ``topic`` and
            # ``find`` -> ``topic``: normalization sits here, BEFORE
            # action branching AND action inference, so find,
            # resume, AND inference get it. Order: topic > topik >
            # find; aliases only fill a gap.
            topik_alias = False
            find_alias = False
            if not topic and params.get("topik"):
                topic = str(params.get("topik") or "")
                topik_alias = True
            if not topic and params.get("find"):
                topic = str(params.get("find") or "")
                find_alias = True
            # Alias note attached to the response (only one — the
            # two aliases are mutually exclusive because each only
            # fills in while topic is still empty).
            alias_note = (
                _FIND_ALIAS_NOTE
                if find_alias
                else _TOPIK_ALIAS_NOTE
                if topik_alias
                else ""
            )
            src_id = str(params.get("source_session_id", "") or "").strip()
            # ``action`` optional — default inference WHEN empty:
            # source_session_id present -> resume; topic present
            # (after alias normalization) OR mode=latest -> find;
            # neither -> the error below (with a correct example).
            # An unknown explicit action still errors.
            if not action:
                if src_id:
                    action = "resume"
                elif topic or mode == "latest":
                    action = "find"
            if action not in ("find", "resume", "list"):
                return _err(
                    f"unknown action: {action!r} "
                    "(known: find, resume, list). Correct example: "
                    '{"action": "find", "topic": "<topic>", '
                    '"mode": "topic"} — without action: '
                    "source_session_id present -> resume; topic "
                    "present or mode=latest -> find; neither -> this "
                    "error."
                )
            base = _data_dir(core)
            if base is None:
                return _err("core_resume needs a session_id (not memory-only mode)")
            try:
                max_age_h = float(params.get("max_age_hours", 24) or 24)
            except (TypeError, ValueError):
                max_age_h = 24
            max_age_s = int(max(max_age_h, 0) * 3600)
            if action == "list":
                # Read-only: eligible candidates + stale candidates.
                # No topic/mode arguments — observation, not recovery.
                def _pub(c: dict[str, Any]) -> dict[str, Any]:
                    return {
                        # A candidate entry is the SOURCE session —
                        # its name is source_session_id, not
                        # session_id (that name belongs to the
                        # calling session).
                        "source_session_id": c["session_id"],
                        "phase": c["phase"],
                        "waiting_for_user": c["waiting_for_user"],
                        "task": c["task"],
                        "work_files": list(c.get("work_files") or []),
                        "age_s": round(c["age_s"], 1),
                    }

                return _ok(
                    candidates=[
                        _pub(c)
                        for c in resume_mod.list_candidates(base, max_age_s=max_age_s)
                    ],
                    stale=[
                        _pub(c)
                        for c in resume_mod.list_stale(base, max_age_s=max_age_s)
                    ],
                )
            if action == "find":
                cand = resume_mod.find_resume(
                    base,
                    topic=topic,
                    mode=mode,
                    max_age_s=max_age_s,
                    # W-A/14 (live finding): the caller must not
                    # find itself — find without exclusion returned
                    # its own session (1.0, newest), then resumed
                    # from itself.
                    exclude_session_id=core.session_id,
                )
                if cand is None:
                    # A negative result carries an explicit next
                    # step: an agent once got "no candidate" via
                    # another path, then closed an old file as done.
                    # Do not close via files.
                    # If an alias was used, the alias note is still
                    # attached — the agent knows its spelling was
                    # ACCEPTED (not silently rejected) and what is
                    # missing is the candidate.
                    note = "no resume candidate"
                    if alias_note:
                        note += ". " + alias_note
                    # A negative result carries the CLOSEST
                    # candidate if one is above the suggestion gate
                    # (0.40/3, the existing ``suggest_resume`` gate)
                    # — a topic polluted with new detail (coverage
                    # 0.625 < 0.75) still fails find, but the agent
                    # sees the closest task and can verify + resume
                    # explicitly. ``closest`` = a hint, not a
                    # decision: found stays False; the 0.75 gate
                    # does NOT change. No candidate above the
                    # suggestion gate -> the old negative result
                    # (no closest).
                    suggest = resume_mod.suggest_resume(
                        base,
                        topic=topic,
                        max_age_s=max_age_s,
                        exclude_session_id=core.session_id,
                    )
                    if suggest is not None:
                        closest_step = (
                            "Closest candidate is below the 0.75 "
                            "threshold — match the task above against "
                            "the user's request; if it matches, resume "
                            "explicitly with that source_session_id; "
                            "if it does not match, say there is none "
                            "and ask."
                        )
                        return _ok(
                            found=False,
                            note=note,
                            next_step=closest_step,
                            closest={
                                "source_session_id": suggest["session_id"],
                                "task": suggest["task"],
                                "work_files": list(suggest.get("work_files") or []),
                                "match_score": suggest.get("match_score"),
                                # Method is always "suggest" in
                                # closest (not rescue's
                                # "suggest-fresh") — suggestion-gate
                                # marker.
                                "match_method": "suggest",
                                "next_step": closest_step,
                            },
                        )
                    return _ok(
                        found=False,
                        note=note,
                        next_step=(
                            "No resume candidate — honestly say no "
                            "old task matches and ask the user which "
                            "task they mean; do NOT close a task via "
                            "an old file."
                        ),
                    )
                # The find result carries the waiting-IDLE marker —
                # the agent (and maintainer) can see WHY this IDLE
                # session is resumable: its task awaits the user's
                # answer; it is not a finished session. Find alone
                # is not resume.
                # The find result carries match_score + match_method
                # — the agent (and maintainer) can see WHY this
                # candidate was chosen (query token coverage).
                # The find result carries work_files — the source
                # session's work-file paths (FACT from its state,
                # not a guessed location): the agent continues the
                # SAME files.
                next_step = (
                    "Next step: core_resume action=resume "
                    f"source_session_id={cand['session_id']} — "
                    "do NOT read the session files directly; first "
                    "match the task above against the user's request "
                    "and check the old task's status in the ledger — "
                    "if the objective does not match OR its status "
                    "is not done/verified, do NOT resume/adopt/"
                    "close/abandon; ask the user; if it matches, "
                    "resume and continue THAT task."
                )
                work_files = list(cand.get("work_files") or [])
                if work_files:
                    next_step += (
                        " Source session work file: "
                        f"{work_files[0]} — continue the SAME file, "
                        "do not write a new file."
                    )
                # Source session file state (byte sizes, fail-soft)
                # + a warning if any file is filled.
                file_state, total_bytes = _file_state(work_files)
                if total_bytes > 0:
                    next_step += " " + _file_filled_warning(total_bytes)
                return _ok(
                    found=True,
                    # The find result returns the SOURCE id as
                    # source_session_id — the name session_id here
                    # once collided with the core_resume schema's
                    # session_id field ("this session") and made a
                    # test-session agent self-restore onto the
                    # source.
                    # Alias note if "topik"/"find" was used.
                    **({"note": alias_note} if alias_note else {}),
                    source_session_id=cand["session_id"],
                    phase=cand["phase"],
                    waiting_for_user=cand["waiting_for_user"],
                    task=cand["task"],
                    work_files=work_files,
                    **({"file_state": file_state} if work_files else {}),
                    age_s=round(cand["age_s"], 1),
                    match_score=cand.get("match_score"),
                    match_method=cand.get("match_method"),
                    # W-A/15: trimmed tail words when match_method
                    # == "token-trimmed" (the agent checks those
                    # words before resuming — if one turns out to be
                    # distinguishing, do not resume).
                    **(
                        {"dropped_tokens": list(cand.get("dropped_tokens") or [])}
                        if cand.get("dropped_tokens")
                        else {}
                    ),
                    next_step=next_step,
                )
            # action == "resume"
            cand = None
            if src_id:
                # W-A/14: resuming from your own session is
                # meaningless — reject with a clear message (live
                # finding: the agent resumed itself after find
                # returned its own session).
                if src_id == core.session_id:
                    return _err(
                        "cannot resume from your own session "
                        f"({src_id!r} is this session) — search for "
                        "the old task via core_resume find (topic = "
                        "the ORIGINAL task summary), then resume from "
                        "ANOTHER session."
                    )
                for c in resume_mod.list_candidates(base, max_age_s=max_age_s):
                    if c["session_id"] == src_id:
                        cand = c
                        break
                if cand is None:
                    return _err(f"source session not found / stale: {src_id!r}")
            else:
                cand = resume_mod.find_resume(
                    base,
                    topic=topic,
                    mode=mode,
                    max_age_s=max_age_s,
                    exclude_session_id=core.session_id,
                )
                if cand is None:
                    return _err("no resume candidate for that topic/mode")
            ok, err = core.restore_snapshot(
                cand["phase"],
                cand["task"],
                cand.get("lessons", ""),
                cand["session_id"],
                waiting_for_user=bool(cand.get("waiting_for_user", False)),
                # Copy the source session's work files to this session.
                work_files=cand.get("work_files"),
            )
            if not ok:
                return _err(err or "resume rejected")
            # Resumed file state (byte sizes, fail-soft) + a
            # warning if any file is filled.
            resumed_files = list(core.work_files)
            file_state, total_bytes = _file_state(resumed_files)
            return _ok(
                phase=core.phase,
                task=core.task,
                resumed_from=cand["session_id"],
                work_files=resumed_files,
                **({"file_state": file_state} if resumed_files else {}),
                **(
                    {"file_warning": _file_filled_warning(total_bytes)}
                    if total_bytes > 0
                    else {}
                ),
                # Alias note if "topik"/"find" was used.
                **({"note": alias_note} if alias_note else {}),
            )
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_resume failed: %s", exc)
            return _err(str(exc))

    def proactive(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            from . import proactive as proactive_mod

            core = _core(params, kwargs)
            action = str(params.get("action", "") or "").strip().lower()
            if action not in ("sent", "status", "list"):
                return _err(f"unknown action: {action!r} (known: sent, status, list)")
            base = _data_dir(core)
            if base is None:
                return _err("core_proactive needs a session_id (not memory-only mode)")
            if action == "sent":
                # Deliberate exception to kwargs-win: a proactive
                # message is recorded against the TARGET session
                # (params.session_id, where it was delivered), not
                # the calling session (kwargs, e.g. the scheduling
                # cron). Otherwise the user's reply in the target
                # session could never close the row. Core identity
                # itself stays kwargs-win (used only for the data
                # directory, which is the same for every session).
                target = (
                    str(params.get("session_id", "") or "").strip() or core.session_id
                )
                row = proactive_mod.record_sent(
                    base,
                    target,
                    topic=str(params.get("topic", "") or ""),
                    summary_text=str(params.get("summary", "") or ""),
                )
                return _ok(id=row["id"], status=row["status"])
            if action == "status":
                try:
                    days = int(params.get("days", proactive_mod.DEFAULT_DAYS) or 30)
                except (TypeError, ValueError):
                    days = proactive_mod.DEFAULT_DAYS
                return _ok(**proactive_mod.summary(base, days=max(1, days)))
            rows = proactive_mod._read_rows(base)
            pending = [
                r
                for r in rows
                if r.get("status") == "pending"
                and (not core.session_id or r.get("session_id") == core.session_id)
            ]
            return _ok(
                pending=[
                    {
                        "id": r.get("id"),
                        "session_id": r.get("session_id"),
                        "topic": r.get("topic"),
                        "ts_sent": r.get("ts_sent"),
                    }
                    for r in pending[-10:]
                ]
            )
        except Exception as exc:  # tool must fail soft
            logger.warning("[mayo-core] core_proactive failed: %s", exc)
            return _err(str(exc))

    return {
        "core_phase": phase,
        "core_task": task,
        "core_status": status,
        "core_sync": sync,
        "core_resume": resume,
        "core_proactive": proactive,
    }


__all__ = ["TOOL_SCHEMAS", "MAX_TASK_CHARS", "make_handlers"]
