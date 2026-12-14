"""Work-phase state machine: pure, deterministic, no I/O.

    IDLE -> COLLECT -> PLAN -> EXECUTE -> VERIFY -> REPORT -> IDLE

Explicit transition table, two automatic transitions (user message,
turn end), one guidance line per phase, the static anchor text, and
``plan_path`` (shortest legal route, used by sync). IDLE is reachable
from every phase as the cancel/finish exit.
"""

from __future__ import annotations

PHASES: tuple[str, ...] = (
    "IDLE",
    "COLLECT",
    "PLAN",
    "EXECUTE",
    "VERIFY",
    "REPORT",
)

# Allowed explicit transitions (agent via core_phase).
# IDLE is reachable from every non-IDLE phase (cancel/finish) — that
# is the always-available exit, not a hidden exception.
ALLOWED: dict[str, tuple[str, ...]] = {
    "IDLE": ("COLLECT",),
    "COLLECT": ("PLAN", "IDLE"),
    "PLAN": ("EXECUTE", "COLLECT", "IDLE"),
    "EXECUTE": ("VERIFY", "COLLECT", "IDLE"),
    "VERIFY": ("REPORT", "EXECUTE", "IDLE"),
    "REPORT": ("IDLE",),
}

# One guidance line per phase — static, no LLM. IDLE has no guidance
# because at IDLE there is no injection at all (frugal default).
# The waiting-reply rule lives in the four pre-IDLE phases that have
# a waiting branch: the closing reply is written in that phase,
# BEFORE core_phase IDLE — so that is where the reply-opening order
# must be spelled out. REPORT does not get it: a task that reached
# REPORT really is done.
# REPORT trap: VERIFY forbids moving to REPORT while still waiting
# (REPORT = done with no way back); REPORT itself is qualified
# done-only — a question awaiting the user's answer is NOT report
# content.
GUIDANCE: dict[str, str] = {
    "COLLECT": (
        "Gather context first; claim nothing before there is material. "
        "Questions about posts saved in the corpus -> load the "
        "mayo-social-search skill first (skill_view) BEFORE "
        "memory_recall; corpus answers come from social_search in "
        "both DBs, not from memory claims. If the user asks to "
        "continue an old task, search FIRST via core_resume find "
        "(by topic) BEFORE memory_recall/file reads — if found, "
        "continue with action=resume; do not read its files yourself "
        "(including that task's work files — they may be in the "
        "profile workspace or vault/mayo; the resume result carries "
        "the work-file paths, continue the SAME files, do not write "
        "a new file — search_files/read_file on its .md files is NOT "
        "a substitute for resume); match the old task's objective "
        "against the user's request before adopting/closing/"
        "abandoning it; if it does not match, ask the user. If the "
        "task needs more than one step, move to PLAN via core_phase. "
        "If partly done and you must wait for the user's answer/"
        "choice before continuing, do not advance to PLAN — return "
        "to IDLE via core_phase (the task is already recorded via "
        "core_task); waiting-IDLE is the legitimate place to wait. "
        "Correct order: evidenced checkpoint FIRST — record "
        "mayo_task_checkpoint with evidence of the work so far "
        "BEFORE returning to IDLE; a checkpoint after IDLE sets the "
        "phase to COLLECT and cancels the waiting. After a "
        "`core_resume` resume, do NOT `core_task` set again with "
        "your own summary — the verbatim task + work files are "
        "already carried over; set only if the task changed in "
        "substance (a new set = old work files reset). If a "
        "`core_resume` resume is REJECTED because this session is "
        "in COLLECT phase, call `core_phase` to IDLE first, then "
        "repeat the `core_resume` resume — do not read the source "
        "session's files instead. The closing reply while waiting "
        "MUST open with the blocker — what has NOT been made yet + "
        "what answer/choice is needed — only after that mention "
        "what already exists; do NOT open with 'Done'/'Selesai'/"
        "'already made'/'Partially done' while anything is still "
        "deferred."
    ),
    "PLAN": (
        "Break it into steps + the expected evidence for each step "
        "before executing; then move to EXECUTE via core_phase. If "
        "you need the user's answer/choice before executing, do not "
        "advance to EXECUTE — return to IDLE via core_phase (the "
        "task is already recorded via core_task); waiting-IDLE is "
        "the legitimate place to wait. The closing reply while "
        "waiting MUST open with the blocker — what has NOT been "
        "made yet + what answer/choice is needed — only after that "
        "mention what already exists; do NOT open with 'Done'/"
        "'Selesai'/'already made'/'Partially done' while anything "
        "is still deferred."
    ),
    "EXECUTE": (
        "Work step by step; record evidence for each step. Then "
        "move to VERIFY via core_phase. If you must wait for the "
        "user's answer/choice mid-work, do not advance to VERIFY — "
        "return to IDLE via core_phase (the task is already "
        "recorded via core_task); waiting-IDLE is the legitimate "
        "place to wait. The closing reply while waiting MUST open "
        "with the blocker — what has NOT been made yet + what "
        "answer/choice is needed — only after that mention what "
        "already exists; do NOT open with 'Done'/'Selesai'/"
        "'already made'/'Partially done' while anything is still "
        "deferred."
    ),
    "VERIFY": (
        "Check the evidence for each step before claiming done — a "
        "claim without evidence = retract. If the gates pass but "
        "you are still waiting for the user's answer/choice, do "
        "not claim done and do not claim to still be IDLE — the "
        "current phase is VERIFY, not IDLE; do NOT move to REPORT "
        "to report a partial result + question: REPORT means the "
        "task is done and there is no way back (from REPORT you "
        "can only go to IDLE = done, cannot be resumed); return "
        "to IDLE via core_phase (the evidenced checkpoint was "
        "recorded BEFORE IDLE; a checkpoint after IDLE sets the "
        "phase to COLLECT and cancels the waiting). If truly done, "
        "move to REPORT via core_phase. The closing reply while "
        "waiting MUST open with the blocker — what has NOT been "
        "made yet + what answer/choice is needed — only after "
        "that mention what already exists; do NOT open with "
        "'Done'/'Selesai'/'already made'/'Partially done' while "
        "anything is still deferred."
    ),
    "REPORT": (
        "Report the result + evidence + what is still open, "
        "concisely. Turn end -> IDLE automatically. REPORT is only "
        "for tasks that are truly done: a question/choice awaiting "
        "the user's answer is NOT report content — a report from "
        "REPORT lands as done (IDLE after REPORT = done, cannot "
        "be resumed); what awaits the user's answer is asked from "
        "IDLE — return to IDLE directly from the work phase, do "
        "not go through REPORT."
    ),
}


def is_valid_phase(name: str) -> bool:
    """True if ``name`` is one of the known phases (case-sensitive)."""
    return name in PHASES


def allowed_next(phase: str) -> tuple[str, ...]:
    """Legal explicit destinations from ``phase``; () if phase unknown."""
    return ALLOWED.get(phase, ())


def validate_transition(frm: str, to: str) -> str | None:
    """Validate one explicit transition.

    Returns None if legal, or an error message (one sentence + the
    list of legal destinations) if not. IDLE -> IDLE = legal no-op.
    """
    if not is_valid_phase(frm):
        return f"unknown source phase: {frm!r} (known: {', '.join(PHASES)})"
    if not is_valid_phase(to):
        return f"unknown target phase: {to!r} (known: {', '.join(PHASES)})"
    if frm == to:
        if frm == "IDLE":
            return None
        return (
            f"transition {frm} -> {to} changes nothing; "
            f"legal destinations from {frm}: {', '.join(allowed_next(frm))}"
        )
    if to not in ALLOWED[frm]:
        return (
            f"transition {frm} -> {to} is not allowed; "
            f"legal destinations from {frm}: {', '.join(allowed_next(frm))}"
        )
    return None


def auto_on_user_message(phase: str, message: str) -> str | None:
    """Automatic transition when a user message arrives (pre_llm_call).

    IDLE + non-empty message -> COLLECT. Otherwise None (no change).
    Does not judge the message CONTENT — only whether it exists.
    """
    if phase == "IDLE" and message.strip():
        return "COLLECT"
    return None


def auto_on_turn_finalized(phase: str) -> str | None:
    """Automatic transition when a turn is finalized (post_llm_call).

    REPORT -> IDLE (report delivered, back to idle). Otherwise None.
    """
    if phase == "REPORT":
        return "IDLE"
    return None


def plan_path(frm: str, to: str) -> list[str] | None:
    """SHORTEST legal path from ``frm`` to ``to`` (BFS over ALLOWED).

    Returns the list of phases AFTER ``frm`` up to ``to``
    (inclusive); [] if ``frm == to``; None if either is unknown /
    unreachable. Used by composition sync, which MAY walk multiple
    steps — every step legal per the table, no jumps. The agent's
    ``core_phase`` stays one strict step.
    """
    if frm not in PHASES or to not in PHASES:
        return None
    if frm == to:
        return []
    seen = {frm}
    queue: list[tuple[str, list[str]]] = [(frm, [])]
    while queue:
        cur, path = queue.pop(0)
        for nxt in ALLOWED.get(cur, ()):
            if nxt in seen:
                continue
            npath = path + [nxt]
            if nxt == to:
                return npath
            seen.add(nxt)
            queue.append((nxt, npath))
    return None


# Static anchor for register_system_prompt_section (max 4000
# characters/section; this was 3088 after identity 0.2.10).
# The single source — __init__.py and cli.py both import from here
# so they cannot drift.
# The "task" definition here is deliberately explicit: the old
# anchor only said "when starting a task" without defining a task,
# so the agent framed lookups as one-shot answers and never called
# core_phase (a failure).
# The resume trigger here is deliberately explicit: the old anchor
# only said "you may resume via core_resume" with no trigger — the
# agent never called core_resume (failed, 0x in 3 sessions) and
# instead closed the wrong old file.
# The resume order + match-objective rule here is deliberately
# explicit: one session called find but NEVER resumed (read the
# session files directly + new task), and another read a router
# test file as a "finished cooking plan" and abandoned on a false
# premise — find alone is not resume, and a file is not evidence
# of objective/status. The anchor now spells out: find -> resume
# (not file reading), and match objective + status before
# adopting/closing/abandoning.
# The corpus-first rule here is deliberately explicit: a corpus
# question was answered from memory_recall + vault (6 posts) even
# though it was a corpus question (ground truth 10) — the router
# HAD routed mayo-social-search (required, score 6.0, simulated),
# but the skill was never loaded and the old anchor never mentioned
# the corpus at all. So the anchor now orders loading the skill
# first BEFORE memory_recall — the most responsible point is the
# anchor (always injected every turn), not the router rule (already
# correct).
# The waiting clause here is deliberately IMPERATIVE: it used to be
# written passively ("IDLE with a task still waiting... can still
# be continued... via resume") — that describes a state, it does
# not order an action. Live traces prove the agent did not infer
# the order: one session wrote the reason "task waiting for the
# user's decision" BUT chose PLAN (the next step in the chain),
# and another session entered IDLE correctly but without core_task.
# The clause now orders: if waiting mid-task, return to IDLE —
# waiting-IDLE is legitimate, not a cancellation. The clause length
# was EXACTLY the same as the one it replaced (179 characters), so
# the phase-anchor total stayed put (identity 0.2.10 added 606).
# The direct-count fan-out point here is deliberately explicit:
# "more than one source" counted fan-out — the same read tool
# repeated on v1+v2 — as a task, even though that is not a new
# reasoning step (proven live both ways).
# Identity + character (D10, core 0.3.0): rendered from persona.py —
# built-in default (right hand, calm/clear/concise, honest
# capability claims, language follows the user) or the user's
# persona.yaml at the profile root. NOT the 5 profile files.
# Persona = style, not permission.
from . import persona as _persona_mod  # noqa: E402

IDENTITY_ANCHOR = _persona_mod.render_persona(_persona_mod.DEFAULT_PERSONA)


def build_core_anchor(persona=None) -> str:
    """Static anchor: phase discipline only.

    Identity/character is NOT here: persona is injected per turn
    via pre_llm_call (hooks.persona_context) so persona.yaml edits
    apply from the next message without a gateway restart. The
    persona argument is accepted for old-caller compatibility and
    deliberately ignored.
    """
    return PHASE_ANCHOR


PHASE_ANCHOR = (
    "[mayo-core] Mayo works in phases: IDLE -> COLLECT -> PLAN -> "
    "EXECUTE -> VERIFY -> REPORT -> IDLE. A task = a request needing "
    "more than one tool call, more than one source, or "
    "search-then-read-then-report — including a corpus lookup that "
    "needs search then reading posts then reporting. A direct "
    "answer from one tool call is NOT a task and needs no phase — "
    "do not force the phase chain onto a one-shot lookup. "
    "Direct-count fan-out is also NOT a task: calling social_stats "
    "on v1+v2 is answered directly with no phase. What makes "
    "something a task is a reasoning step beyond tool output: "
    "search-then-read-then-report, an absence claim, synthesis "
    "across posts, writing a file. Starting a task, record its "
    "summary via core_task (required — without this another "
    "session cannot find your task), then set the phase via "
    "core_phase (COLLECT, then PLAN, EXECUTE, VERIFY, REPORT); "
    "when done/cancelled, return to IDLE. If waiting for the "
    "user's answer mid-task, return to IDLE; waiting-IDLE is "
    "legitimate, not a cancellation; resume will find it. IDLE "
    "after REPORT means done and cannot be resumed. The VERIFY "
    "phase must check the evidence for each step before claiming "
    "done — a claim without evidence = retract. Phases are only "
    "work discipline, not tool permission; every tool stays gated "
    "by mayo-observe. Phases follow the executor task (core_sync: "
    "start->COLLECT, checkpoint->EXECUTE, gates_check->VERIFY, "
    "complete->REPORT). If the user in a new session says "
    "'lanjutkan'/'teruskan'/'continue' about an old task, search "
    "FIRST via core_resume find (topic = the ORIGINAL task summary "
    "(verb + object + duration), without new details from the "
    "follow-up message (ingredients, prices, numbers, brands)) "
    "BEFORE memory_recall or file reads — old files/memory may be "
    "a different, already-finished task; if found, continue with "
    "action=resume (session_id from find) — do NOT stop at find "
    "and do NOT read the session files directly; resume restores "
    "phase+task into this session, then continue THAT task. "
    "Before adopting/closing/abandoning an old task, match its "
    "objective against the user's request and check its status in "
    "the ledger: if the objective does not match OR its status is "
    "not done/verified, do NOT adopt, do NOT close, do NOT "
    "abandon — ask the user; if not found, say there is none and "
    "ask. Completion claims are held while the phase is not yet "
    "VERIFY/REPORT. Questions about posts saved in the corpus "
    "('ada berapa postingan X di simpananmu') -> load the "
    "mayo-social-search skill first (skill_view) BEFORE "
    "memory_recall; corpus answers come from social_search in "
    "both DBs, not from memory claims."
)


CORE_ANCHOR = build_core_anchor()
