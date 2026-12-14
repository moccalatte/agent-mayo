"""Composition with mayo-executor: pure, no I/O.

Core phases follow executor task events (start, checkpoint, gates,
complete, abandon, pause/resume) by event name only. This module does
not import the executor plugin or read its database, so there is no
code dependency between plugins; the mapping is forward-only and a
failed event is a no-op.
"""

from __future__ import annotations

# Executor tool name -> sync event name (executor's public surface).
# mayo_task_pause is NOT here: its event depends on the `action`
# argument (pause|resume) — resolved in hooks._observe_tool_call.
EXECUTOR_TOOL_EVENTS: dict[str, str] = {
    "mayo_task_start": "task_start",
    "mayo_task_checkpoint": "task_checkpoint",
    "mayo_gates_check": "gates_check",
    "mayo_task_complete": "task_complete",
    "mayo_task_abandon": "task_abandon",
}

# Event -> DIRECT target phase (before forward-only / IDLE rules).
# None = frozen (no target; phase is kept).
EVENT_TARGET: dict[str, str | None] = {
    "task_start": "COLLECT",
    "task_checkpoint": "EXECUTE",
    "gates_check": "VERIFY",
    "task_complete": "REPORT",
    "task_pause": None,
    "task_resume": None,
    "task_abandon": "REPORT",
}

# Executor task status -> target phase (fallback when no event).
STATUS_TARGET: dict[str, str | None] = {
    "done": "REPORT",
    "abandoned": "REPORT",
    "active": None,  # needs checkpoint count — see phase_for_status
    "paused": None,
    "blocked": None,
}

# Cap on executor lessons carried into COLLECT (same as the
# executor's lessons_bridge.MAX_LESSON_CHARS — one number, two
# places; matched deliberately, not imported, so core stays
# dependency-free).
MAX_LESSONS_CHARS = 1000

KNOWN_EVENTS: tuple[str, ...] = tuple(EVENT_TARGET)


def phase_for_event(event: str, current_phase: str) -> str | None:
    """Target phase for one executor event, or None (stay).

    Forward-only rules + IDLE re-attach (reasoning in module docstring):

    - ``task_pause`` / ``task_resume``: frozen; resume from IDLE ->
      COLLECT.
    - ``task_checkpoint`` from IDLE -> COLLECT (re-attach: core
      missed the start; begin from the start, do not claim EXECUTE).
    - ``task_checkpoint`` from EXECUTE/VERIFY/REPORT -> None (stay).
    - ``gates_check`` from IDLE -> None (core never collected
      anything; the agent must sync task_start first — no empty
      verification); from REPORT -> None (stay).
    - ``task_complete`` / ``task_abandon`` from IDLE -> None (the
      executor already closed the task; core stays IDLE, nothing to
      report in core).
    - ``task_start`` from any phase -> COLLECT (the walk closes the
      old phase via IDLE when needed).
    """
    if event not in EVENT_TARGET:
        return None
    target = EVENT_TARGET[event]
    if event == "task_resume":
        return "COLLECT" if current_phase == "IDLE" else None
    if event in ("task_pause",):
        return None
    if target is None:
        return None
    if current_phase == "IDLE":
        if event in ("task_checkpoint",):
            return "COLLECT"
        if event in ("task_complete", "task_abandon", "gates_check"):
            return None
        return target  # task_start -> COLLECT
    if event == "task_checkpoint" and current_phase in (
        "EXECUTE",
        "VERIFY",
        "REPORT",
    ):
        return None
    if event == "gates_check" and current_phase == "REPORT":
        return None
    if event in ("task_complete", "task_abandon") and current_phase == "REPORT":
        return None  # already in REPORT
    return target


def phase_for_status(
    task_status: str, checkpoints: int, current_phase: str
) -> str | None:
    """Target phase from task STATUS alone (fallback, no event).

    ``checkpoints`` = the task's checkpoint count (0 when unknown —
    then ``active`` counts as just started). Same forward-only rules:
    from IDLE, ``done``/``abandoned`` -> None (task already closed);
    ``active`` + 0 checkpoints -> COLLECT; ``active`` + checkpoints
    -> EXECUTE only from COLLECT/PLAN.
    """
    status = (task_status or "").strip().lower()
    if status not in STATUS_TARGET:
        return None
    if status in ("done", "abandoned"):
        if current_phase in ("IDLE", "REPORT"):
            return None
        return "REPORT"
    if status in ("paused", "blocked"):
        return None
    if status == "active":
        if current_phase == "IDLE":
            return "COLLECT"
        if checkpoints > 0 and current_phase in ("COLLECT", "PLAN"):
            return "EXECUTE"
        if checkpoints == 0 and current_phase in ("PLAN", "EXECUTE", "VERIFY"):
            return None
        return None
    return None


def truncate_lessons(text: str) -> str:
    """Executor lessons for COLLECT: cut to the cap, with no hidden
    silent truncation — the caller records the cut when it happens."""
    text = text or ""
    return text[:MAX_LESSONS_CHARS]


__all__ = [
    "EXECUTOR_TOOL_EVENTS",
    "EVENT_TARGET",
    "STATUS_TARGET",
    "MAX_LESSONS_CHARS",
    "KNOWN_EVENTS",
    "phase_for_event",
    "phase_for_status",
    "truncate_lessons",
]
