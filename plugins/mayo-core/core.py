"""Core: one harness-core session (load state, transition, render).

One instance is one session, created fresh from disk on every hook or
tool call. There is deliberately no in-memory cache between calls: no
stale state across gateway processes and no leakage between profiles.

"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from . import compose
from . import phases
from . import resume as resume_mod
from . import store

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "0.3.1"


def _tasks_equivalent(old: str, new: str) -> bool:
    """True if the new summary is equivalent to the old task.

    One deterministic rule, using the same resume token engine
    (``resume.tokenize_topic`` / ``token_match`` — same stopwords +
    possessive stemming): content-token coverage in either
    direction >= ``TOKEN_MIN_COVERAGE`` (0.75, precedent) AND >=
    ``NUDGE_MIN_MATCHED`` (3, precedent) matched content tokens.
    Max direction: a new summary that shortens the old task (new
    tokens covered by old) AND one that extends it with new detail
    (old tokens covered by new) are both equivalent.

    Honest limits: a synonym rewrite with no shared content
    vocabulary is NOT caught (false negative -> old behaviour); a
    short subset of >= 3 content tokens counts as the same task
    narrowed (accepted false positive — the kept old task stays
    correct, and the agent can force a change via set_task after
    moving phase, once the guard has released).
    """
    old_tokens = resume_mod.tokenize_topic(old)
    new_tokens = resume_mod.tokenize_topic(new)
    if not old_tokens or not new_tokens:
        return False
    matched_new, _total_new, cov_new = resume_mod.token_match(new_tokens, old_tokens)
    if (
        cov_new >= resume_mod.TOKEN_MIN_COVERAGE
        and matched_new >= resume_mod.NUDGE_MIN_MATCHED
    ):
        return True
    matched_old, _total_old, cov_old = resume_mod.token_match(old_tokens, new_tokens)
    return (
        cov_old >= resume_mod.TOKEN_MIN_COVERAGE
        and matched_old >= resume_mod.NUDGE_MIN_MATCHED
    )


class Core:
    """Phase state + active task for one session."""

    def __init__(
        self,
        plugin_dir: str | Path,
        session_id: str = "",
        data_dir: Path | None = None,
    ) -> None:
        self.plugin_dir = Path(plugin_dir)
        self.session_id = store.sanitize_session_id(session_id)
        self.memory_only = not self.session_id
        self.base: Path | None = None
        if not self.memory_only:
            self.base = (
                data_dir if data_dir is not None else store.data_dir(self.plugin_dir)
            )
            self._state = store.load_state(self.base, self.session_id)
        else:
            self._state = store.fresh_state("")

    # -- accessors --------------------------------------------------------
    @property
    def phase(self) -> str:
        return str(self._state.get("phase", "IDLE"))

    @property
    def task(self) -> str:
        return str(self._state.get("task", ""))

    @property
    def lessons(self) -> str:
        """Executor lessons carried into COLLECT; "" if none."""
        return str(self._state.get("lessons", ""))

    @property
    def waiting_for_user(self) -> bool:
        """True if this session is waiting-IDLE: entered IDLE from a
        work phase with a non-empty task — waiting for the user's
        answer, NOT done. Also True if the FIRST task is recorded
        while already IDLE (gap case — IDLE + task = waiting).
        The only marker distinguishing IDLE "waiting for input"
        (resumable) from IDLE "no work" (not resumable)."""
        return bool(self._state.get("waiting_for_user", False))

    @property
    def work_files(self) -> list[str]:
        """This session's work files: absolute paths written by this
        session via write_file, in write order (oldest first). A
        copy — change via ``note_work_file`` / ``set_task`` / resume."""
        return list(store.clean_work_files(self._state.get("work_files")))

    @property
    def resumed_from(self) -> str:
        """Source session_id of the last resume ("" = not
        post-resume). Used by hooks: reading the already-resumed
        owner's files does NOT fire."""
        flag = self._state.get("resumed_from", "")
        return flag if isinstance(flag, str) else ""

    @property
    def transition_count(self) -> int:
        return int(self._state.get("transitions", 0))

    def _just_resumed(self) -> bool:
        """True if this session JUST resumed (flag).

        SINGLE marker: the persistent ``resumed_from`` flag in state
        (source session_id, "" = not post-resume). Checking the last
        transition-log row was REMOVED as a guard source: a deleted/
        broken log would kill the guard silently; the state flag
        survives as long as the state itself is intact. The
        ``event="resume"`` log row is still written as audit, not
        as a marker. Fail-safe: empty / non-str flag -> False (old
        behaviour). One dict read; only called when a non-empty
        task is about to be replaced or on context/status render.
        """
        flag = self._state.get("resumed_from", "")
        return isinstance(flag, str) and bool(flag)

    # -- persistence ------------------------------------------------------
    def _persist(self, frm: str, to: str, event: str, reason: str = "") -> None:
        """Save state + append a log row. Fail-soft if the disk fails.

        The waiting-IDLE marker is computed here, the ONLY place all
        phase transitions pass through (``set_phase``, ``apply_path``,
        ``on_user_message``, ``on_turn_finalized``). ``set_task``
        ALSO derives this marker (first task while IDLE, gap case);
        ``_persist`` remains the only place phase TRANSITIONS are
        computed:

        - landing in IDLE from REPORT = reported done -> not waiting
          (False); the task stays stored as history but is NOT
          resumable.
        - landing in IDLE from a work phase (COLLECT/PLAN/EXECUTE/
          VERIFY) with a non-empty task = waiting for the user's
          answer (True) — the agent asks a choice question, then
          IDLE, executor task stays ACTIVE.
        - landing in IDLE with no task = no work (False).
        - landing in a NON-IDLE phase = work in progress (False).
        """
        if to == "IDLE":
            self._state["waiting_for_user"] = bool(
                frm != "REPORT" and str(self._state.get("task", "")).strip()
            )
        else:
            self._state["waiting_for_user"] = False
        # Consumption path 2 (the FIRST phase transition after
        # resume closes the guard window): _persist is the ONLY
        # place all phase transitions pass through (set_phase,
        # apply_path, on_user_message, on_turn_finalized), so
        # clearing here also reaches set_phase — not only apply_path
        # (one pin uses set_phase; apply_path alone is not enough).
        # The "resume" event itself is EXEMPT: the resume apply_path
        # in restore_snapshot must not delete the just-set flag.
        if event != "resume" and self._state.get("resumed_from"):
            self._state["resumed_from"] = ""
        if self.memory_only or self.base is None:
            return
        self._state["updated_at"] = time.time()
        self._state["transitions"] = self.transition_count + 1
        try:
            store.save_state(self.base, self.session_id, self._state)
        except OSError as exc:
            logger.warning("[mayo-core] failed to save state: %s", exc)
            return
        try:
            store.append_transition(self.base, self.session_id, frm, to, event, reason)
        except OSError as exc:
            logger.warning("[mayo-core] failed to write transition log: %s", exc)

    # -- transitions ------------------------------------------------------
    def set_phase(self, target: str, reason: str = "") -> tuple[bool, str | None]:
        """Explicit transition (agent via core_phase).

        Returns (True, None) if legal (including IDLE->IDLE no-op),
        or (False, error message) if rejected. The error message
        names the legal destinations — the agent can self-correct.
        """
        target = (target or "").strip().upper()
        err = phases.validate_transition(self.phase, target)
        if err is not None:
            return False, err
        frm = self.phase
        if frm == target:
            return True, None
        self._state["phase"] = target
        self._persist(frm, target, "core_phase", reason or "")
        return True, None

    def set_task(self, summary: str) -> tuple[bool, str | None]:
        """Set the active task summary ("" = clear).

        Rejected if > MAX_TASK_CHARS (the agent must summarize
        itself, not be silently truncated). Filling/clearing the
        task means this session is being worked here — the waiting
        marker is cleared: a new task is not a waiting task. ONE
        exception (gap case): the FIRST task appearing while IDLE
        (old task empty -> non-empty summary) SETS waiting=True —
        IDLE + task = waiting for the user's answer. Replacing the
        task while already waiting, clearing the task, or filling
        the task outside IDLE still clears waiting.

        Work files follow the task: if the task CHANGES from one
        non-empty summary to a different one (or is cleared), the
        work-file list resets — those files belong to the old task.
        If a new task is recorded from empty ("" -> T), files
        written BEFORE core_task are kept (agents often write the
        file first, then record the task); if the same summary is
        re-recorded, the list is kept.

        One more exception, only in the post-resume window: if this
        session just resumed (``_just_resumed`` — non-empty
        ``resumed_from`` flag) and the new summary is EQUIVALENT to
        the resumed task (``_tasks_equivalent`` — a paraphrase, not
        a new task), the verbatim task is KEPT and work_files are
        NOT reset: set_task becomes a no-op returning True — EXCEPT
        the flag: a firing guard CONSUMES the window (one-shot,
        flag cleared + saved). Outside that window — or if the new
        summary really differs — old behaviour applies in full:
        task overwritten + work_files reset. Sessions that are NOT
        post-resume are untouched by this guard at all.

        Consumption path 3 (maintainer design decision): if the
        resumed task is REPLACED ENTIRELY (guard False — new
        summary non-equivalent, or task cleared), the
        ``resumed_from`` flag is CLEARED on this path — so a later
        paraphrase of the NEW task is not wrongly held. Before
        this, the flag hung here: a later firing guard held ONE
        new-task paraphrase verbatim, then consumed the flag. An
        IDENTICAL summary is not a task change: the flag STAYS
        (window not yet consumed).

        The FIRST task from empty (old task "" -> non-empty
        summary) while the flag is set ALSO clears the flag: a
        guard window with no old task is meaningless — there is no
        resumed task to protect — and a flag hanging here would
        wrongly hold a later first-task paraphrase. (Together with
        restore_snapshot no longer setting the flag when the
        restored task is empty; this branch closes the remaining
        gap — e.g. old state whose flag was already set with an
        empty task.)
        """
        summary = summary or ""
        if len(summary) > store.MAX_TASK_CHARS:
            return False, (
                f"task summary {len(summary)} characters, max "
                f"{store.MAX_TASK_CHARS} — summarize first"
            )
        old = str(self._state.get("task", ""))
        if (
            old.strip()
            and summary.strip()
            and summary != old
            and self._just_resumed()
            and _tasks_equivalent(old, summary)
        ):
            # Paraphrase of the resumed task — hold it.
            # Consumption path 1 (one-shot): a firing guard CLEARS
            # the flag + saves state — the next paraphrase passes
            # normally. Verbatim task + work_files are kept; only
            # the flag changes (waiting untouched).
            self._state["resumed_from"] = ""
            if not self.memory_only and self.base is not None:
                self._state["updated_at"] = time.time()
                try:
                    store.save_state(self.base, self.session_id, self._state)
                except OSError as exc:
                    logger.warning("[mayo-core] failed to save task: %s", exc)
            return True, None
        if old.strip() and summary != old:
            self._state["work_files"] = []
            # Consumption path 3: resumed task replaced (guard
            # False) -> window consumed, flag cleared. Saved
            # together with the new task at the end of this method.
            if self._just_resumed():
                self._state["resumed_from"] = ""
        if not old.strip() and summary.strip() and self._just_resumed():
            # FIRST task from empty while the flag is set: a guard
            # window with no old task is meaningless; clear the
            # flag so a later first-task paraphrase is not wrongly
            # held. Saved with the new task at the end of this
            # method. (waiting=True) untouched.
            self._state["resumed_from"] = ""
        self._state["task"] = summary
        # Gap case: first task while IDLE re-derives waiting
        # ("" -> T at IDLE = waiting). Not the naive version: an
        # old non-empty task (task change / already waiting) and
        # an empty new task stay False; outside IDLE also False.
        self._state["waiting_for_user"] = bool(
            self.phase == "IDLE" and not old.strip() and summary.strip()
        )
        if not self.memory_only:
            self._state["updated_at"] = time.time()
            try:
                assert self.base is not None
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to save task: %s", exc)
        return True, None

    def note_work_file(self, path: str) -> bool:
        """Record one work file for this session.

        Called by the ``post_tool_call`` hook for each successful
        ``write_file``. Only absolute paths (<= 500 characters) are
        recorded; duplicates move to the tail (newest); max 10
        (oldest dropped). Not a phase transition — does not bump
        the transition counter — but updates ``updated_at`` (file
        write = session activity). Disk save best-effort like
        ``set_task``. False if the path is rejected (relative/
        empty/too long); True if recorded (including memory-only).
        """
        clean = (path or "").strip()
        if (
            not clean
            or len(clean) > store.MAX_WORK_FILE_CHARS
            or not Path(clean).is_absolute()
        ):
            return False
        files = [f for f in self.work_files if f != clean]
        files.append(clean)
        self._state["work_files"] = files[-store.MAX_WORK_FILES :]
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to save work file: %s", exc)
        return True

    # -- executor sync + resume -----------------------------------
    def apply_path(self, target: str, event: str, reason: str = "") -> list[str]:
        """Walk multi-step from the current phase to ``target`` via
        ``phases.plan_path`` (each step legal + recorded). Returns
        the applied steps ([] if already at target / unreachable).
        """
        path = phases.plan_path(self.phase, target)
        if not path:
            return []
        applied: list[str] = []
        for step in path:
            frm = self.phase
            self._state["phase"] = step
            self._persist(frm, step, event, reason or "")
            applied.append(step)
        return applied

    def sync(
        self,
        event: str = "",
        task_status: str = "",
        checkpoints: int = 0,
        lessons: str = "",
        ok: bool = True,
    ) -> dict[str, Any]:
        """Align the phase with an executor task event/status.

        - ``ok=False`` (executor call failed/rejected) -> no-op.
        - Known ``event`` -> ``compose.phase_for_event``; if empty
          and ``task_status`` given -> ``compose.phase_for_status``.
        - ``lessons`` (executor lessons, max 1000 characters) are
          stored and shown ONLY in COLLECT phase (see
          ``render_context``).
        Returns a summary dict (ok, changed, phase, steps).
        """
        event = (event or "").strip()
        if not ok:
            return {
                "ok": True,
                "changed": False,
                "phase": self.phase,
                "steps": [],
                "note": "executor event failed — phase unchanged",
            }
        target: str | None = None
        if event:
            if event not in compose.KNOWN_EVENTS:
                return {
                    "ok": False,
                    "error": (
                        f"unknown event: {event!r} "
                        f"(known: {', '.join(compose.KNOWN_EVENTS)})"
                    ),
                    "phase": self.phase,
                }
            target = compose.phase_for_event(event, self.phase)
        elif task_status:
            target = compose.phase_for_status(
                task_status, max(0, int(checkpoints or 0)), self.phase
            )
        else:
            return {
                "ok": False,
                "error": "sync needs 'event' or 'task_status'",
                "phase": self.phase,
            }
        if lessons:
            self.set_lessons(lessons)
        if target is None:
            return {
                "ok": True,
                "changed": False,
                "phase": self.phase,
                "steps": [],
                "note": "staying (frozen / already there / no re-attach needed)",
            }
        # (gate-vs-IDLE): re-attach to COLLECT from IDLE ONLY when
        # core lost track. A waiting-IDLE session (waiting_for_user)
        # did NOT lose track — a checkpoint / active status while
        # waiting is progress recording for the waiting task, not
        # new work; pulling it to COLLECT erases the waiting state
        # (live evidence: a re-checkpoint 3 seconds after landing
        # in IDLE pulled the session to COLLECT). The executor
        # checkpoint is STILL recorded — only the core phase mirror
        # is held. task_start / task_resume from IDLE are NOT held
        # (new task / continuing work = legitimately starts COLLECT).
        if (
            target == "COLLECT"
            and self.phase == "IDLE"
            and self.waiting_for_user
            and (
                event == "task_checkpoint"
                or (not event and (task_status or "").strip().lower() == "active")
            )
        ):
            return {
                "ok": True,
                "changed": False,
                "phase": self.phase,
                "steps": [],
                "note": (
                    "staying (waiting-IDLE — checkpoint/status does "
                    "not pull out of waiting)"
                ),
            }
        steps = self.apply_path(target, f"sync:{event or 'status:' + task_status}")
        return {
            "ok": True,
            "changed": bool(steps),
            "phase": self.phase,
            "steps": steps,
            "note": f"sync {event or task_status} -> {target}",
        }

    def set_lessons(self, text: str) -> bool:
        """Store executor lessons (cut to 1000 characters). True if
        something was stored; False if text empty (changes nothing)."""
        text = compose.truncate_lessons(text or "")
        if not text:
            return False
        self._state["lessons"] = text
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to save lessons: %s", exc)
        return True

    def restore_snapshot(
        self,
        phase: str,
        task: str,
        lessons: str,
        source_session_id: str,
        waiting_for_user: bool = False,
        work_files: list[str] | None = None,
    ) -> tuple[bool, str | None]:
        """Restore phase+task from another session (via ``core_resume``).

        Only from IDLE (never overwrite work running in this
        session). Walks via ``apply_path`` from IDLE to the source
        phase; task + lessons are copied. Returns (True, None) or
        (False, error message).

        ``work_files`` (source session's work-file paths, from the
        find result) are copied AFTER ``set_task`` — ``set_task``
        resets the list when the task changes, so copying must come
        after. The new session now OWNS the same files in its
        state: its follow-up writes record into the same list, and
        the next resume carries those files again.

        Waiting-IDLE source (``waiting_for_user=True``): the source
        work phase was already frozen at IDLE, so there is no work
        phase to restore verbatim; restore as a re-attach to
        COLLECT (precedent ``compose.phase_for_event``:
        ``task_resume`` from IDLE -> COLLECT) with the source task
        verbatim — the agent re-orients from COLLECT, checks the
        task status in the ledger, then continues THAT task. A
        non-waiting IDLE source is still rejected (finished
        session, not an active task).
        """
        if self.phase != "IDLE":
            return False, (
                # The guard names the session it runs in — "this
                # session is in COLLECT phase" alone cannot
                # distinguish caller vs source (both COLLECT).
                f"session {self.session_id or '(no session)'} is in "
                f"phase {self.phase} — resume refuses to overwrite "
                "running work. Restore in 2 steps: (1) call "
                "core_phase to IDLE first, (2) then repeat "
                "core_resume resume. Or continue this work."
            )
        if phase not in phases.PHASES:
            return False, f"source phase cannot be resumed: {phase!r}"
        if phase == "IDLE":
            if not waiting_for_user:
                return False, f"source phase cannot be resumed: {phase!r}"
            phase = "COLLECT"
        if task:
            ok, err = self.set_task(task)
            if not ok:
                return False, err
        if lessons:
            self.set_lessons(lessons)
        # Copy work files AFTER set_task (set_task resets the list
        # when the task changes — copying before would be erased).
        # None = source has no files -> list stays [].
        if work_files is not None:
            self._state["work_files"] = store.clean_work_files(work_files)
            if not self.memory_only and self.base is not None:
                self._state["updated_at"] = time.time()
                try:
                    store.save_state(self.base, self.session_id, self._state)
                except OSError as exc:
                    logger.warning(
                        "[mayo-core] failed to save resume work files: %s", exc
                    )
        # Set the persistent post-resume flag BEFORE the resume
        # apply_path — after the internal set_task (the new
        # session's task is still empty then, and the flag is not
        # yet set, so the internal set_task does NOT trigger its
        # own guard) and after copying work_files.
        # apply_path(phase, "resume") does NOT delete this flag
        # (_persist exempts the "resume" event); _persist saves
        # state at apply_path's first step.
        # Flag ONLY if the restored task is non-empty — restoring
        # an empty task ("" / spaces only) does not set the flag:
        # the first set_task from empty passes every guard branch,
        # so the flag would hang and wrongly hold a later
        # first-task paraphrase.
        if (task or "").strip():
            self._state["resumed_from"] = source_session_id
        self.apply_path(phase, "resume", f"resume from session {source_session_id}")
        if self.phase != phase:
            return False, f"resume failed to reach phase {phase} (at {self.phase})"
        return True, None

    # -- deferred S3 hold -------------------------------------------
    def note_s3_hold(self, message: str, claim: str = "") -> bool:
        """Record an S3 hold issued by the transform.

        The hold message is stored as pending (delivered ONCE in
        the next turn's ``pre_llm_call`` via ``take_s3_hold``) +
        the session counter increments + one audit JSONL row. A new
        hold overwrites an undelivered old pending (the newest
        message reflects the newest phase). The state dict is the
        source of truth — disk persistence best-effort like
        ``set_task``.
        """
        self._state["s3_hold_pending"] = message or ""
        self._state["s3_holds"] = int(self._state.get("s3_holds", 0)) + 1
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to save S3 hold: %s", exc)
            try:
                store.append_s3_hold(self.base, self.session_id, self.phase, claim)
            except OSError as exc:
                logger.warning("[mayo-core] failed to write S3 hold audit: %s", exc)
        return True

    def take_s3_hold(self) -> str:
        """Take + delete the pending hold message (one delivery).

        "" if there is no hold. An expired hold is dropped silently
        (not delivered): phase already IDLE (agent already
        cancelled — episode over) or already VERIFY/REPORT (gate
        already released).
        """
        pending = str(self._state.get("s3_hold_pending", "") or "")
        if not pending:
            return ""
        self._state["s3_hold_pending"] = ""
        if self.phase == "IDLE" or self.phase in ("VERIFY", "REPORT"):
            pending = ""
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to delete S3 hold: %s", exc)
        return pending

    # -- post-read hint -------------------------------------------
    def note_bypass_hint(self, source_id: str, task: str, path: str) -> bool:
        """Record a post-read bypass hint.

        The pending hint is delivered ONCE in the next turn's
        ``pre_llm_call`` via ``take_bypass_hint``. First-wins: if a
        hint is already pending, the new one is REJECTED (False) —
        the first file the agent read is the intended one; a second
        hint only repeats the same message with a different owner.
        The state dict is the source of truth — disk persistence
        best-effort like ``note_s3_hold``. False also if the owner
        is empty (not a hint).
        """
        if not (source_id or "").strip():
            return False
        if self._state.get("bypass_hint_pending"):
            return False
        self._state["bypass_hint_pending"] = {
            "source_session_id": source_id,
            "task": task or "",
            "path": path or "",
        }
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to save bypass hint: %s", exc)
        return True

    def _owner_resumable(self, source_id: str) -> bool:
        """True if the hint owner is still a resume candidate.

        Uses ``resume.list_candidates`` — the SAME criteria as
        ``core_resume`` (resumable shape + age <= 24 hours). A DONE
        session (IDLE/waiting False) is NOT a candidate -> False.
        Two fail-softs (old text — prior behaviour): no data dir /
        list unreadable -> True; and an owner with NO state at all
        (hint recorded directly with no owner session, or its state
        deleted after the note — nothing to check) -> True. Only an
        owner whose state EXISTS but is not resumable gets the
        non-resumable text — that is the DONE case.
        """
        if self.memory_only or self.base is None:
            return True
        try:
            owner_exists = any(
                sid == source_id for sid, _ in store.list_states(self.base)
            )
            if not owner_exists:
                return True
            return any(
                str(c.get("session_id", "")) == source_id
                for c in resume_mod.list_candidates(self.base)
            )
        except Exception as exc:  # hint must never fail
            logger.warning("[mayo-core] owner resumable check failed: %s", exc)
            return True

    def take_bypass_hint(self) -> str:
        """Take + delete the pending bypass hint (one delivery).

        "" if there is no hint (or an ownerless hint — dropped
        silently so it does not block the next hint).

        The text DEPENDS on owner resumability (checked HERE, when
        the text is built — ``_owner_resumable``): resumable owner
        -> the old text (the exact ``core_resume resume`` order, so
        the agent restores task + phase + work files via resume
        instead of continuing to read files directly);
        NON-resumable owner (source session finished, task DONE —
        ``core_resume`` would reject it as stale) -> text (c): no
        resume instruction — continue the SAME file as-is, do not
        overwrite its contents with an empty skeleton; add/change
        detail with patch; if in doubt, ask the user.
        """
        pending = self._state.get("bypass_hint_pending")
        if not isinstance(pending, dict) or not pending:
            return ""
        self._state["bypass_hint_pending"] = None
        if not self.memory_only and self.base is not None:
            self._state["updated_at"] = time.time()
            try:
                store.save_state(self.base, self.session_id, self._state)
            except OSError as exc:
                logger.warning("[mayo-core] failed to delete bypass hint: %s", exc)
        source_id = str(pending.get("source_session_id", "") or "")
        if not source_id:
            return ""
        task = str(pending.get("task", "") or "")
        if self._owner_resumable(source_id):
            return (
                "[mayo-core] You just read session "
                f"{source_id}'s work file (task: '{task}') directly "
                "— that is NOT a resume. Call core_resume resume "
                f"source_session_id={source_id} to restore its task "
                "+ phase + work files; continue the SAME file."
            )
        # (c) — owner NOT resumable: do NOT order a resume.
        return (
            "[mayo-core] You just read session "
            f"{source_id}'s work file (task: '{task}') directly "
            "— that is NOT a resume. The source session is "
            "finished (task DONE) and cannot be resumed — do not "
            "call core_resume for this session. Continue the SAME "
            "file as-is — do not overwrite its contents with an "
            "empty skeleton; if you need to add/change detail, use "
            "patch; if in doubt, ask the user."
        )

    # -- combined pending notes -----------------------------------
    def take_pending_notes(self) -> str:
        """Take + delete ALL pending notes, one delivery.

        Consumes BOTH ``take_bypass_hint()`` + ``take_s3_hold()``
        and joins the non-empty ones with "\\n" (order: hold first,
        then hint — same as ``on_pre_llm_call``). "" if nothing is
        pending. Used by ``on_transform_tool_result`` to deliver
        notes IN THE SAME TOOL RESULT — ``pre_llm_call`` fires only
        once per user-message turn and is never triggered by
        tool-result iterations mid-session (maintainer evidence,
        Hermes core code v0.23.5), so that channel is dead by
        construction mid-session. The individual ``take_*`` methods
        REMAIN (the ``pre_llm_call`` path stays as fallback —
        one-time consumption means whichever channel fires first
        wins).
        """
        parts = [p for p in (self.take_s3_hold(), self.take_bypass_hint()) if p]
        return "\n".join(parts)

    # -- automatic events (hooks) -----------------------------------------
    def on_user_message(self, message: str) -> bool:
        """User message arrives: IDLE -> COLLECT. True if phase changed."""
        target = phases.auto_on_user_message(self.phase, message or "")
        if target is None:
            return False
        frm = self.phase
        self._state["phase"] = target
        self._persist(frm, target, "user_message")
        return True

    def on_turn_finalized(self) -> bool:
        """Turn finished: REPORT -> IDLE. True if phase changed."""
        target = phases.auto_on_turn_finalized(self.phase)
        if target is None:
            return False
        frm = self.phase
        self._state["phase"] = target
        self._persist(frm, target, "turn_finalized")
        return True

    # -- render -----------------------------------------------------------
    def render_context(self) -> str | None:
        """Per-turn context block for pre_llm_call; None at IDLE.

        Frugal default: no lines at IDLE. ~2 lines in an active
        phase — cheap, and the static anchor
        (register_system_prompt_section) carries the discipline in
        the system prompt.
        """
        if self.phase == "IDLE":
            return None
        guidance = phases.GUIDANCE.get(self.phase, "")
        lines = [f"[mayo-core] Phase: {self.phase} — {guidance}"]
        if self.task:
            lines.append(f"Active task: {self.task}")
            if self._just_resumed():
                # Tell the agent AT the decision point — this task
                # was just restored verbatim; do not rewrite it
                # with your own summary (the guard holds
                # paraphrases, but do not rely on the guard).
                lines.append(
                    "The task above came from resume (verbatim from "
                    "the source session, its work files already "
                    "carried over) — do NOT rewrite it via core_task "
                    "set unless the task CHANGED in substance."
                )
        else:
            # Task emptiness is made VISIBLE every turn (the agent
            # almost never filled core_task because its absence
            # never appeared anywhere). Without this line, empty
            # task = silence = never filled.
            lines.append(
                "No task summary yet — fill it via core_task set, "
                "so another session can find this task."
            )
        # Executor lessons only in COLLECT: after that they count
        # as consumed — not repeated every turn (frugal).
        if self.phase == "COLLECT" and self.lessons:
            lines.append(f"Past lessons (F): {self.lessons}")
        return "\n".join(lines)

    def status(self, limit: int = 10) -> dict[str, Any]:
        """Read-only snapshot for core_status / CLI / slash command."""
        history: list[dict[str, Any]] = []
        proactive: dict[str, Any] | None = None
        if not self.memory_only and self.base is not None:
            history = store.read_history(self.base, self.session_id, limit=limit)
            try:
                from . import proactive as proactive_mod

                proactive = proactive_mod.summary(self.base)
            except Exception as exc:  # status must not fail
                logger.warning("[mayo-core] proactive summary failed: %s", exc)
        return {
            "ok": True,
            "version": PLUGIN_VERSION,
            "session_id": self.session_id or "(no session — memory only)",
            "phase": self.phase,
            "waiting_for_user": self.waiting_for_user,
            "allowed_next": list(phases.allowed_next(self.phase)),
            "task": self.task,
            "has_lessons": bool(self.lessons),
            # Post-resume guard window — read live by maintainer.
            # Single marker = ``resumed_from`` flag (no longer the
            # last transition-log row).
            "just_resumed": self._just_resumed(),
            "transitions": self.transition_count,
            # This session's work files (absolute paths).
            "work_files": self.work_files,
            # Deferred S3: hold not yet delivered to the agent +
            # this session's hold count — read live by maintainer.
            "s3_hold_pending": bool(self._state.get("s3_hold_pending", "")),
            "s3_holds": int(self._state.get("s3_holds", 0)),
            "history": history,
            "proactive": proactive,
            "memory_only": self.memory_only,
        }
