"""Tool schemas + handlers for mayo-executor.

Handlers receive ``(params, **kwargs)``; Hermes signature-inspects the
handler, so ``session_id``/``task_id`` arrive only when declared. Every
handler returns a JSON string and never raises (fail-soft: errors are
JSON, never tracebacks to the model).
"""

from __future__ import annotations

import json

from .gates import build_evidence_context, evaluate_task_gates
from .summary import check_summary


def _ok(payload):
    # Do not overwrite ok=False from the executor: a failed
    # complete/abandon/checkpoint must reach the model as ok:false
    # (not false-done). (operator: the old _ok forced ok=True, so a
    # complete refused on a failed gate was reported as ok:true.)
    payload.setdefault("ok", True)
    return json.dumps(payload, ensure_ascii=False)


def _err(message, **extra):
    out = {"ok": False, "error": message}
    out.update(extra)
    return json.dumps(out, ensure_ascii=False)


SCHEMAS = {
    "mayo_task_start": {
        "name": "mayo_task_start",
        "description": (
            "Register a multi-step task with the Mayo execution engine: writes a "
            "completion contract + verifiable GATES.md, and sets the built-in goal "
            "so Hermes keeps working until the gates pass. Call this FIRST when a "
            "request needs several steps, files, or verification. Idempotent on "
            "request_id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "objective": {
                    "type": "string",
                    "description": (
                        "One-line objective: the end state that must be true when done."
                    ),
                },
                "phases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        'Ordered phase names, e.g. ["research", "draft", "verify"].'
                    ),
                },
                "verification": {
                    "type": "string",
                    "description": "How done is proven (test, command, or artifact).",
                },
                "constraints": {
                    "type": "string",
                    "description": "What must not change or regress.",
                },
                "boundaries": {
                    "type": "string",
                    "description": "Files, dirs, tools, or systems in scope.",
                },
                "stop_when": {
                    "type": "string",
                    "description": "Condition to stop and ask the human.",
                },
                "request_id": {
                    "type": "string",
                    "description": (
                        "Client dedup id. Reusing it resumes the task instead of "
                        "duplicating it."
                    ),
                },
                "evidence_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Files the task must produce (each becomes a gate: file must "
                        "exist and be non-empty)."
                    ),
                },
            },
            "required": ["objective"],
        },
    },
    "mayo_task_checkpoint": {
        "name": "mayo_task_checkpoint",
        "description": (
            "Record progress on one phase of an active task, with evidence (file "
            "path, command output, URL). "
            'Example: {"task_id": "t-0123456789ab", "phase": "EXECUTE", '
            '"note": "Plan written to a file", "evidence": "plan.md", '
            '"phase_status": "done"}. '
            "If task_id is empty, a new task is created automatically for "
            "your session — do NOT guess/use an id from context (an id "
            "visible in context may belong to another session and will "
            "be refused). "
            "Progress resets the watchdog stale counter "
            "and the circuit breaker. Only for tasks from YOUR OWN session: "
            "checkpointing another session's task is refused unless the user "
            "confirms it first — then set confirm_other_session=true AND pass the "
            "one-time confirm_token the user pastes (minted by the operator with: "
            "hermes mayo-executor confirm-token --task <id>). With a valid token, "
            "ownership of the task moves to your session (and the old session's goal "
            "is paused, so only one session drives it)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "phase": {"type": "string"},
                "note": {
                    "type": "string",
                    "description": "What was done in this step.",
                },
                "evidence": {
                    "type": "string",
                    "description": (
                        "Evidence reference: file path, command output, or URL."
                    ),
                },
                "phase_status": {
                    "type": "string",
                    "enum": ["done", "in_progress", "blocked"],
                    "description": "Phase status after this step.",
                },
                "confirm_other_session": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY after the user confirms working on a task "
                        "that belongs to another session — AND a confirm_token is "
                        "supplied. Never set it pre-emptively."
                    ),
                },
                "confirm_token": {
                    "type": "string",
                    "description": (
                        "One-time confirmation token pasted by the user (minted by "
                        "the operator: hermes mayo-executor confirm-token --task "
                        "<id>). Single-use, expires after 10 minutes, bound to this "
                        "task. Required for cross-session checkpoint."
                    ),
                },
            },
            "required": [],
        },
    },
    "mayo_task_pause": {
        "name": "mayo_task_pause",
        "description": (
            "Pause OR resume a task DETERMINISTICALLY (Tier 1+2, merged "
            "C5: mayo_task_resume is folded in here). action=pause — pause "
            "an active task at its last checkpoint (0.1.6): status becomes "
            "paused, the built-in goal is paused, and checkpoint/complete "
            "calls are refused until resumed. Use when the work must stop "
            "mid-task and continue later — a prose instruction like 'stop "
            "after step N' is NOT reliable (the agent keeps going); this "
            "tool is. Pausing needs a reason (why, and what must happen "
            "before resuming). action=resume — resume a paused task: "
            "status goes back to active and the built-in goal resumes with "
            "a fresh turn budget. Only a paused task can be resumed — a "
            "done/abandoned task never comes back. After resuming, "
            "continue the next unfinished phase and checkpoint with "
            "evidence. The 'action' param is REQUIRED (pause|resume). Only for "
            "tasks from YOUR OWN session: pausing/resuming another "
            "session's task needs the user's explicit confirmation — set "
            "confirm_other_session=true AND pass the one-time "
            "confirm_token the user pastes (minted by the operator with: "
            "hermes mayo-executor confirm-token --task <id>). With a "
            "valid token, ownership moves to your session."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["pause", "resume"],
                    "description": (
                        "pause = pause an active task; resume = continue a paused task."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Why the task is paused + what must happen before resuming. "
                        "REQUIRED when action=pause (enforced by pause_task); "
                        "ignored when action=resume."
                    ),
                },
                "note": {
                    "type": "string",
                    "description": (
                        "What changed since the pause / where to continue. "
                        "Only used when action=resume."
                    ),
                },
                "confirm_other_session": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY after the user confirms pausing/resuming a "
                        "task that belongs to another session — AND a "
                        "confirm_token is supplied. Never set it pre-emptively."
                    ),
                },
                "confirm_token": {
                    "type": "string",
                    "description": (
                        "One-time confirmation token pasted by the user (minted by "
                        "the operator: hermes mayo-executor confirm-token --task "
                        "<id>). Single-use, expires after 10 minutes, bound to this "
                        "task. Required for cross-session pause/resume."
                    ),
                },
            },
            "required": ["task_id", "action"],
        },
    },
    "mayo_task_summary_check": {
        "name": "mayo_task_summary_check",
        "description": (
            "Check a draft final summary against the ledger BEFORE sending "
            "it (0.1.6). Compares phase claims (done/pending), the task "
            "status claim, and any 'gates passed' claim with the stored "
            "truth (phases table, task row, gate evaluation) and reports "
            "mismatches. A summary that says nothing verifiable passes "
            "with a note; a hedged claim ('tidak yakin', 'mungkin') is not "
            "a mismatch. Run this on your draft summary and fix any "
            "mismatch — or state the uncertainty explicitly — before "
            "reporting to the user."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "summary": {
                    "type": "string",
                    "description": (
                        "The draft summary text to check against the ledger."
                    ),
                },
            },
            "required": ["task_id", "summary"],
        },
    },
    "mayo_task_status": {
        "name": "mayo_task_status",
        "description": (
            "Show a task's status: phases, gates, ledger tail, pending handoffs, "
            "terminal state. With no task_id, shows the active task for this session "
            "(or this session's other open tasks when it has none — never another "
            "session's tasks). Reading any task by id is allowed; changing one is "
            "not (see mayo_task_checkpoint / mayo_task_complete)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": [],
        },
    },
    "mayo_task_abandon": {
        "name": "mayo_task_abandon",
        "description": (
            "End a task HONESTLY when it is truly over — the user cancelled it, "
            "it is no longer wanted, or it has hit a dead end with no possible "
            "way forward (ABANDON). The task ends as Partial Execution / "
            "Controlled Stop with "
            "the reason — never as a fake done. Use this instead of guessing or "
            "claiming completion. Abandon ONLY cancels a task that is truly "
            "cancelled — the user asked to cancel it, it is no longer wanted, "
            "or it is replaced. NEVER use abandon to pause or wait for the "
            "user: to wait, checkpoint with mayo_task_checkpoint and return "
            "to IDLE via core_phase — the task stays active. Only abandon "
            "tasks from YOUR OWN session: "
            "abandoning another session's task is refused unless the user confirms "
            "it first — then set confirm_other_session=true AND pass the one-time "
            "confirm_token the user pastes (minted by the operator with: hermes "
            "mayo-executor confirm-token --task <id>). The flag alone is NOT "
            "confirmation (an agent setting it alone is self-confirmation and is "
            "refused). If the task belongs to someone else, use mayo_task_handoff "
            "instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {
                    "type": "string",
                    "description": (
                        "Why the task cannot proceed (what is missing/blocking)."
                    ),
                },
                "gate": {
                    "type": "string",
                    "description": "Which gate is blocked, if any.",
                },
                "confirm_other_session": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY after the user confirms abandoning a task "
                        "that belongs to another session — AND a confirm_token is "
                        "supplied. Never set it pre-emptively."
                    ),
                },
                "confirm_token": {
                    "type": "string",
                    "description": (
                        "One-time confirmation token pasted by the user (minted by "
                        "the operator: hermes mayo-executor confirm-token --task "
                        "<id>). Single-use, expires after 10 minutes, bound to this "
                        "task. Required for cross-session abandon."
                    ),
                },
            },
            "required": ["task_id", "reason"],
        },
    },
    "mayo_task_complete": {
        "name": "mayo_task_complete",
        "description": (
            "Mark a task VERIFIED COMPLETE — only after mayo_gates_check passes for "
            "it (the tool re-checks the gates itself and refuses when any gate "
            "fails). A task with no evidence files must have at least one recorded "
            "checkpoint (the default 'task recorded a checkpoint' gate is really "
            "enforced). A done/abandoned task cannot be completed again. Call this — "
            "not a chat claim — to close a task. Never call it for a task whose "
            "gates fail; fix the gates first. REFUSED while the task has an "
            "undecided grant request (a blocked call the task still needs): "
            "wait for the human grant and retry the blocked call, or close the "
            "request with mayo_grant_resolve (outcome not_needed) if the call is "
            "no longer needed, or abandon honestly if the user declines the grant. "
            "(Added by the coordinator 2026-12-02: "
            "Executor.complete() already existed but was not exposed as a tool, "
            "so a finished task could never be closed — test A T3.) Only "
            "for tasks from YOUR OWN session: completing another session's task "
            "needs the user's explicit confirmation — set confirm_other_session=true "
            "AND pass the one-time confirm_token the user pastes (minted by the "
            "operator with: hermes mayo-executor confirm-token --task <id>). With a "
            "valid token, ownership moves to your session first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "evidence": {
                    "type": "string",
                    "description": "Short evidence summary (what was verified, where).",
                },
                "confirm_other_session": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY after the user confirms completing a task "
                        "that belongs to another session — AND a confirm_token is "
                        "supplied. Never set it pre-emptively."
                    ),
                },
                "confirm_token": {
                    "type": "string",
                    "description": (
                        "One-time confirmation token pasted by the user (minted by "
                        "the operator: hermes mayo-executor confirm-token --task "
                        "<id>). Single-use, expires after 10 minutes, bound to this "
                        "task. Required for cross-session complete."
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
    "mayo_task_handoff": {
        "name": "mayo_task_handoff",
        "description": (
            "Hand a task to another profile/session. The handoff stays PENDING until "
            "the receiver acknowledges it — never fire-and-forget. Only the owning "
            "session (or the local operator) can hand a task away."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "to_profile": {"type": "string"},
                "summary": {
                    "type": "string",
                    "description": (
                        "Where the work stopped + what remains + where the state lives."
                    ),
                },
                "next_steps": {
                    "type": "string",
                    "description": "Concrete next steps for the receiver.",
                },
                "artifacts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Artifact paths the receiver needs.",
                },
            },
            "required": ["task_id", "to_profile", "summary"],
        },
    },
    "mayo_task_adopt": {
        "name": "mayo_task_adopt",
        "description": (
            "Explicitly adopt an OPEN task by its exact task_id — the manual "
            "takeover path when the work moved to you with different wording "
            "(automatic adoption is exact-prompt only; fuzzy matching measured "
            "81-84% false-merge and stays off). Another session's task needs "
            "the user's confirmation: confirm_other_session=true AND the "
            "one-time confirm_token the user pastes (minted by the operator: "
            "hermes mayo-executor confirm-token --task <id>). Returns the "
            "handoff packet (state, phases, artifacts, pending grants)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "confirm_other_session": {"type": "boolean"},
                "confirm_token": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    "mayo_task_handoff_ack": {
        "name": "mayo_task_handoff_ack",
        "description": (
            "Acknowledge a pending handoff (the receiver confirms it has the task). "
            "Required — an unacked handoff past TTL is flagged Unknown State."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["handoff_id"],
        },
    },
    "mayo_watchdog_check": {
        "name": "mayo_watchdog_check",
        "description": (
            "Run the evidence-based watchdog evaluation now (no model call): "
            "stale-tick counting, dead man's switch, unacked handoffs, two-tier "
            "escalation. Returns the report."
        ),
        "parameters": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": [],
        },
    },
    "mayo_gates_check": {
        "name": "mayo_gates_check",
        "description": (
            "Run the GATES.md checks for a task and report pass/fail per gate. Run "
            "this before claiming the task is done. Only for tasks from YOUR OWN "
            "session: checking another session's task is refused. "
            'Example: {"task_id": "t-0123456789ab"}.'
        ),
        "parameters": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    "mayo_grant_request": {
        "name": "mayo_grant_request",
        "description": (
            "Record that a tool call was BLOCKED and needs a human grant (0.1.8). "
            "Call this when a call is blocked asking for a grant — it records "
            "WHAT is needed (tool + the exact arguments of the blocked call) "
            "so the operator can grant it from the server. The return value "
            "also carries user_text: the plain-language explanation (what is "
            "needed, why, the risk, how to approve/decline) — relay THAT to a "
            "lay user, never the tool name or any grant command. The grant "
            "reference is computed on the server from the arguments you pass; "
            "NEVER paste, quote, or ask for a hash — you are not given one, "
            "and a lay user cannot run a grant command. Requesting is NOT "
            "waiting: after calling this, continue with other work that does "
            "not need the blocked call NOW; if nothing else can proceed, tell "
            "the user with user_text, then finish the turn with a clear status: "
            "the task stays ACTIVE, waiting for the grant — it cannot be "
            "completed while the request is undecided. "
            "Do not end the turn with a vague 'waiting for grant'. The block itself "
            "is also recorded automatically even when you never call this tool. "
            "The task_id must be YOUR OWN session's task: filing a grant request "
            "against another session's task is refused."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool": {
                    "type": "string",
                    "description": "The blocked tool name (e.g. 'terminal').",
                },
                "task_id": {
                    "type": "string",
                    "description": "The active task, if any.",
                },
                "args": {
                    "type": "object",
                    "description": (
                        "The exact arguments of the blocked call, if you still "
                        "have them — the server computes the grant reference "
                        "from these. Never include a hash."
                    ),
                },
                "note": {
                    "type": "string",
                    "description": (
                        "What you were trying to do + what you will do meanwhile."
                    ),
                },
            },
            "required": ["tool"],
        },
    },
    "mayo_grant_resolve": {
        "name": "mayo_grant_resolve",
        "description": (
            "Close one of YOUR OWN pending grant requests from the agent side "
            "The ONLY outcome an agent may set is 'not_needed': the "
            "blocked call turned out unnecessary (you pivoted to another way), "
            "so the task may complete without it. NEVER use this to mark a "
            "request 'granted' — a grant can only be given by a human operator "
            "from the server (recorded by the operator with the grant-resolve "
            "CLI, request id N); marking your own request "
            "granted is self-grant and is refused. NEVER use it to mark a "
            "request 'denied' either — a user declining a grant is recorded by "
            "abandoning the task honestly (mayo_task_abandon, gate user-stop, "
            "reason naming the refused grant), or by the operator via CLI. "
            "Closing a request for another session's task is refused."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "request_id": {
                    "type": "integer",
                    "description": "The grant request id (from mayo_task_status).",
                },
                "outcome": {
                    "type": "string",
                    "description": ("Only 'not_needed' is allowed from the agent."),
                },
            },
            "required": ["request_id"],
        },
    },
}


def make_handlers(executor, watchdog):
    def _session_id(kwargs, params):
        return kwargs.get("session_id") or params.get("session_id") or ""

    def task_start(params, **kwargs):
        try:
            return _ok(
                executor.start_task(
                    params.get("objective", ""),
                    session_id=_session_id(kwargs, params),
                    phases=params.get("phases") or [],
                    verification=params.get("verification", ""),
                    constraints=params.get("constraints", ""),
                    boundaries=params.get("boundaries", ""),
                    stop_when=params.get("stop_when", ""),
                    request_id=params.get("request_id"),
                    evidence_paths=params.get("evidence_paths") or [],
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_start failed: {type(exc).__name__}: {exc}")

    def task_checkpoint(params, **kwargs):
        try:
            return _ok(
                executor.checkpoint(
                    params.get("task_id", ""),
                    phase=params.get("phase", ""),
                    note=params.get("note", ""),
                    evidence=params.get("evidence", ""),
                    phase_status=params.get("phase_status", "done"),
                    # the caller session is forwarded
                    # ("" -> None = agent session unknown) so the
                    # ownership gate can judge.
                    caller_session_id=_session_id(kwargs, params) or None,
                    confirm_other_session=bool(
                        params.get("confirm_other_session", False)
                    ),
                    confirm_token=params.get("confirm_token", ""),
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_checkpoint failed: {exc}")

    def task_status(params, **kwargs):
        try:
            return _ok(
                executor.status(
                    task_id=params.get("task_id", ""),
                    session_id=_session_id(kwargs, params),
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_status failed: {exc}")

    def task_abandon(params, **kwargs):
        try:
            # hardening 0.1.3: an UNKNOWN caller session is
            # forwarded as None (not "") — the executor
            # distinguishes "local operator" ("") from "agent turn
            # without a session" (None) and refuses cross-session
            # abandon for the latter. Live, Hermes always fills
            # session_id here.
            caller = _session_id(kwargs, params) or None
            return _ok(
                executor.abandon(
                    params.get("task_id", ""),
                    params.get("reason", ""),
                    gate=params.get("gate", ""),
                    caller_session_id=caller,
                    confirm_other_session=bool(
                        params.get("confirm_other_session", False)
                    ),
                    confirm_token=params.get("confirm_token", ""),
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_abandon failed: {exc}")

    def task_pause(params, **kwargs):
        # Tier 1+2: mayo_task_resume is folded in here — branch
        # on the `action` param (REQUIRED). `reason` is required for
        # pause (enforced by the existing pause_task); `note` resume only.
        try:
            action = str(params.get("action", "") or "").strip()
            if action == "pause":
                return _ok(
                    executor.pause_task(
                        params.get("task_id", ""),
                        params.get("reason", ""),
                        caller_session_id=_session_id(kwargs, params) or None,
                        confirm_other_session=bool(
                            params.get("confirm_other_session", False)
                        ),
                        confirm_token=params.get("confirm_token", ""),
                    )
                )
            if action == "resume":
                return _ok(
                    executor.resume_task(
                        params.get("task_id", ""),
                        note=params.get("note", ""),
                        caller_session_id=_session_id(kwargs, params) or None,
                        confirm_other_session=bool(
                            params.get("confirm_other_session", False)
                        ),
                        confirm_token=params.get("confirm_token", ""),
                    )
                )
            return _err("mayo_task_pause failed: 'action' must be one of pause|resume")
        except Exception as exc:
            return _err(f"mayo_task_pause failed: {exc}")

    def task_summary_check(params, **kwargs):
        try:
            task = executor.store.get_task(params.get("task_id", ""))
            if not task:
                return _err(f"unknown task {params.get('task_id', '')}")
            phases = executor.store.get_phases(task["id"])
            result = check_summary(
                task,
                phases,
                params.get("summary", ""),
                checkpoint_evidence_count=executor.store.checkpoint_evidence_count(
                    task["id"]
                ),
                evaluate_fn=lambda t, n: evaluate_task_gates(
                    t,
                    n,
                    evidence_context=build_evidence_context(executor.store, t["id"]),
                    min_content_chars=executor.settings.min_content_chars,
                    cwd=executor.settings.workspace_path or None,
                    # the deferred-work + declared-phase rules need
                    # checkpoint texts + phase rows (without them the
                    # summary check is blind to remaining work).
                    checkpoint_texts=executor.store.get_checkpoint_texts(t["id"]),
                    phase_rows=executor.store.get_phases(t["id"]),
                ),
            )
            result["task_id"] = task["id"]
            result["ledger_status"] = task["status"]
            result["ledger_phases"] = [
                {"name": p["name"], "status": p["status"]} for p in phases
            ]
            return _ok(result)
        except Exception as exc:
            return _err(f"mayo_task_summary_check failed: {exc}")

    def task_complete(params, **kwargs):
        try:
            return _ok(
                executor.complete(
                    params.get("task_id", ""),
                    evidence=params.get("evidence", ""),
                    caller_session_id=_session_id(kwargs, params) or None,
                    confirm_other_session=bool(
                        params.get("confirm_other_session", False)
                    ),
                    confirm_token=params.get("confirm_token", ""),
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_complete failed: {exc}")

    def task_handoff(params, **kwargs):
        try:
            return _ok(
                executor.handoff(
                    params.get("task_id", ""),
                    params.get("to_profile", ""),
                    params.get("summary", ""),
                    caller_session_id=_session_id(kwargs, params) or None,
                    next_steps=params.get("next_steps", ""),
                    artifacts=params.get("artifacts") or [],
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_handoff failed: {exc}")

    def task_adopt(params, **kwargs):
        try:
            return _ok(
                executor.adopt(
                    params.get("task_id", ""),
                    caller_session_id=_session_id(kwargs, params) or None,
                    confirm_other_session=bool(
                        params.get("confirm_other_session", False)
                    ),
                    confirm_token=params.get("confirm_token", "") or "",
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_adopt failed: {exc}")

    def task_handoff_ack(params, **kwargs):
        try:
            # hardening 0.1.3: an ack from a session moves
            # ownership of the task to that session.
            return _ok(
                executor.handoff_ack(
                    params.get("handoff_id", ""),
                    note=params.get("note", ""),
                    ack_session_id=_session_id(kwargs, params),
                )
            )
        except Exception as exc:
            return _err(f"mayo_task_handoff_ack failed: {exc}")

    def watchdog_check(params, **kwargs):
        try:
            return _ok(watchdog.evaluate(task_id=params.get("task_id") or None))
        except Exception as exc:
            return _err(f"mayo_watchdog_check failed: {exc}")

    def gates_check(params, **kwargs):
        # Single gate (item 10): same evaluate_task_gates as
        # Executor.complete — including the checkpoint rule. The
        # goal machine's quality-gate verdict is advisory; only
        # complete returning verified_completion closes a task.
        # evidence_context is included so copies of another task's
        # evidence are rejected here too, as in complete.
        # checkpoint texts + phase rows are included so the
        # deferred-work + declared-phase rules judge as in complete.
        try:
            task = executor.store.get_task(params.get("task_id", ""))
            if not task:
                return _err(f"unknown task {params.get('task_id', '')}")
            # gates_check refuses another session's task —
            # gap (agent using a foreign id -> all_passed:true).
            # Same pattern as checkpoint (_check_ownership):
            # an operator/CLI caller (no session) is still allowed; an
            # ownerless task can still be checked; an unknown task was
            # already refused above (old behaviour). There is no
            # confirm/transfer path in this tool — a foreign id is
            # always refused. The caller comes ONLY from kwargs
            # (harness) — params.session_id is NEVER trusted.
            # Precedent (mayo-core _session_id): the agent copied a
            # session_id from find results into params and diverted a
            # tool to another session; the mayo_gates_check schema does
            # not even declare session_id, so that value in params can
            # only come from the agent copying it. Live, Hermes always
            # fills session_id in kwargs (see the task_abandon comment);
            # an operator without a session (> "") is still allowed
            # as before.
            caller = kwargs.get("session_id") or ""
            owner = task.get("session_id") or ""
            if owner and caller and caller != owner:
                return _err(
                    f"task belongs to another session ({owner[:24]}), "
                    f"not yours ({caller[:24]})",
                    hint="Only the owning session (or the local operator) "
                    "can check gates on this task. If the work really "
                    "moved, ask the owner to hand it over with "
                    "mayo_task_handoff, or start your own task.",
                )
            all_passed, results, error = evaluate_task_gates(
                task,
                executor.store.checkpoint_evidence_count(params.get("task_id", "")),
                evidence_context=build_evidence_context(executor.store, task["id"]),
                min_content_chars=executor.settings.min_content_chars,
                cwd=executor.settings.workspace_path or None,
                checkpoint_texts=executor.store.get_checkpoint_texts(task["id"]),
                phase_rows=executor.store.get_phases(task["id"]),
            )
            if error:
                return _err(error)
            return _ok(
                {"task_id": task["id"], "all_passed": all_passed, "results": results}
            )
        except Exception as exc:
            return _err(f"mayo_gates_check failed: {exc}")

    def grant_request(params, **kwargs):
        # explicit grant-request path that does
        # not block the turn — record + continue with other work.
        # the caller is forwarded ("" -> None)
        # so filing on another session's task is refused by the
        # ownership gate. The hash NEVER becomes an agent parameter
        # again: the handler forwards the exact arguments of the
        # blocked call (if the agent still has them); the executor
        # computes the hash from those arguments server-side. The old
        # args_hash param is ignored entirely.
        try:
            _args = params.get("args")
            return _ok(
                executor.grant_request(
                    params.get("tool", ""),
                    session_id=_session_id(kwargs, params),
                    task_id=params.get("task_id", ""),
                    args=_args if isinstance(_args, dict) else None,
                    note=params.get("note", ""),
                    caller_session_id=_session_id(kwargs, params) or None,
                )
            )
        except Exception as exc:
            return _err(f"mayo_grant_request failed: {exc}")

    def grant_resolve(params, **kwargs):
        # agent-side close of a pending grant request
        # outcome "not_needed" only (see Executor.grant_resolve: granted /
        # denied from the agent are refused). The caller is forwarded
        # ("" -> None) so resolving another session's task is refused.
        try:
            return _ok(
                executor.grant_resolve(
                    params.get("request_id", ""),
                    outcome=params.get("outcome", "not_needed") or "not_needed",
                    caller_session_id=_session_id(kwargs, params) or None,
                )
            )
        except Exception as exc:
            return _err(f"mayo_grant_resolve failed: {exc}")

    return {
        "mayo_task_start": task_start,
        "mayo_task_checkpoint": task_checkpoint,
        "mayo_task_status": task_status,
        "mayo_task_abandon": task_abandon,
        "mayo_task_pause": task_pause,
        "mayo_task_summary_check": task_summary_check,
        "mayo_task_complete": task_complete,
        "mayo_task_handoff": task_handoff,
        "mayo_task_handoff_ack": task_handoff_ack,
        "mayo_task_adopt": task_adopt,
        "mayo_watchdog_check": watchdog_check,
        "mayo_gates_check": gates_check,
        "mayo_grant_request": grant_request,
        "mayo_grant_resolve": grant_resolve,
    }
