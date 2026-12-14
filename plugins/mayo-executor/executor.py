"""Task operations for mayo-executor (shared by tools, hooks, CLI).

Design notes:
- Backbone = the BUILT-IN goal machine (judge done/continue/blocked,
  completion contract, quality gates, 20-turn budget). This module only
  adds the AUTOMATIC trigger: intake gate -> task row + contract +
  gates -> built-in goal set programmatically via GoalManager, the same
  object ``/goal`` uses. If that import is unavailable, the task still
  registers plugin-side and the model is told to continue by hand
  (fail-soft, recorded in the ledger).
- Receipt gate (prove-it/receipt-gate pattern): a completion claim with
  no tool-call evidence in the same turn is retracted, not believed.
- ABANDON is honest: after N blocks without progress the task
  ends as Partial Execution / Controlled Stop with a reason — never as a
  silent fake-done.
- 4 terminal states: Verified Completion / Controlled Stop
  / Partial Execution / Unknown State.
- Handoff is acked, never fire-and-forget (silent-handoff failure mode).
- Persistence gate (hard): task state is NOT persisted unless the
  mayo-observe approval plugin is loaded and enabled, or the explicit
  test override is set. The ledger still records the refusal;
  compliance is judged from log/state, not from agent words.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import sys
import time
from pathlib import Path

from .config import Settings
from .evidence_content import canonical_file_sha256
from .gates import (
    build_contract,
    build_evidence_context,
    canonical_gates_json,
    check_gates_integrity,
    default_gates,
    derive_evidence_paths,
    evaluate_task_gates,
    gates_digest,
    parse_gates_md,
    postcheck_completion,
    resolve_evidence_path,
    resolve_workspace,
    unwrap_wrapped_paths,
    write_gates_md,
)
from . import lessons_bridge
from .grant_flow import (
    plain_grant_message,
    redact_grant_hashes,
    request_ref,
)
from .loopbreak import observe_call_hash
from .store import DB_FILENAME, Store, completion_label, data_dir, task_dir
import contextlib

logger = logging.getLogger(__name__)

# The plugin version in force — recorded on every executor ledger
# row (item 10). MUST match plugin.yaml (pinned by tests).
PLUGIN_VERSION = "0.1.29"

# A complete evidence string that is ONLY a completion-claim word
# ("selesai", "done", ...) is refused — the evidence summary must
# name WHAT was verified, not merely claim it. A valid short
# reference (e.g. the file path "out-a.md") is NOT refused: what is
# forbidden is a bare claim word, not a short string.
COMPLETION_ONLY_WORDS = frozenset(
    {
        "selesai",
        "done",
        "berhasil",
        "tuntas",
        "complete",
        "completed",
        "finished",
        "ok",
        "sudah",
        "beres",
        "goal achieved",
    }
)

COMPLETION_CLAIM_RE = re.compile(
    r"\b(selesai|done|complete|completed|berhasil|tuntas|finished|"
    r"goal achieved|telah selesai)\b"
    # live L2: "Sudah jadi. Belum ada daftar ini dari sebelumnya
    # —... saya menulis file baru" (done now; this list did not exist
    # before — I wrote a new file) did not read as a claim,
    # reconciliation did not run, the task stayed orphaned active.
    # Only at a sentence start, so "sudah jadi kebiasaan" (has become
    # a habit) is not included.
    r"|(?:^|[.!?]\s+)(?:sudah|telah|udah) jadi\b",
    re.IGNORECASE,
)
# A claim preceded by a negation ("belum selesai", "not done") is not a claim.
_NEGATION_RE = re.compile(r"\b(belum|tidak|tak|not|n't|never)\b", re.IGNORECASE)


# an absolute path in evidence that does NOT EXIST on disk only
# triggers a warning (not a refusal). URLs are excluded first so
# "https://..." is not read as a path.
_EVIDENCE_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_EVIDENCE_ABS_PATH_RE = re.compile(r"/(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]*")
_EVIDENCE_TILDE_PATH_RE = re.compile(r"~/(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]*")

# local-filesystem-path signals (allowlist). A path candidate may
# trigger a warning ONLY when it looks like a local path. The 5
# false positives ("/Rabu/Minggu", "/B/C/D", "/3/4",
# "/lalapan/sambal", "/exampleaccount/status/…") carry none of these
# signals. In doubt -> do NOT warn.
_EVIDENCE_LOCAL_PREFIXES = ("/home/", "/tmp/", "~/")
_EVIDENCE_LOCAL_EXTS = (".md", ".txt", ".json")


def _looks_like_local_path(cand):
    """True when the candidate looks like a local filesystem path:
    starts with /home/ or /tmp/ or ~/ or contains .md/.txt/.json OR
    the vault/ pattern."""
    if cand.startswith(_EVIDENCE_LOCAL_PREFIXES):
        return True
    low = cand.lower()
    if any(ext in low for ext in _EVIDENCE_LOCAL_EXTS):
        return True
    return "vault/" in cand


def _is_short_path_segments(cand):
    """True when the candidate is only short single segments: every
    component <= 2 letters AND no extension (e.g. /B/C/D, 3/4). A
    component with a dot (an extension, e.g. /ab/cd.md) is not a
    short segment — the extension signal wins."""
    parts = [p for p in cand.split("/") if p not in ("", "~", ".")]
    if not parts:
        return True
    if any("." in p for p in parts):
        return False
    return all(len(p) <= 2 for p in parts)


def _iter_evidence_paths(evidence):
    """Local-path candidates in `evidence` text (order: ~/ first,
    then absolute).

    The same filtering rules as _missing_evidence_path: URLs
    excluded; only what looks like a local path; short single
    segments without an extension excluded; sentence-final
    punctuation is not read as part of the path. A `~/...` path is
    checked BEFORE absolute paths so "/vault/..." inside
    "~/vault/..." is not misread as a nonexistent absolute path.
    """
    text = _EVIDENCE_URL_RE.sub(" ", unwrap_wrapped_paths(evidence))
    for cand in _EVIDENCE_TILDE_PATH_RE.findall(text):
        cand = cand.rstrip(".,;:!?)\"'”’")
        if not cand:
            continue
        if "://" in cand or cand.startswith("http"):
            continue
        if not _looks_like_local_path(cand):
            continue
        if _is_short_path_segments(cand):
            continue
        yield cand
    text = _EVIDENCE_TILDE_PATH_RE.sub(" ", text)
    for cand in _EVIDENCE_ABS_PATH_RE.findall(text):
        cand = cand.rstrip(".,;:!?)\"'”’")
        if not cand or cand == "/":
            continue
        if "://" in cand or cand.startswith("http"):
            continue
        if not _looks_like_local_path(cand):
            continue
        if _is_short_path_segments(cand):
            continue
        yield cand


def _missing_evidence_path(evidence):
    """The first local path in `evidence` that does not exist on
    disk, or None.

    Only paths that look like a local filesystem: /home/, /tmp/, ~/
    (expanded), .md/.txt/.json, or vault/. URLs (containing `://` or
    starting with `http`) and short single segments without an
    extension are excluded; in doubt -> None (no warning).
    Sentence-final punctuation (.,)) is not read as part of the
    path. A `~/...` path is checked BEFORE absolute paths so
    "/vault/..." inside "~/vault/..." is not misread as a
    nonexistent absolute path.
    """
    for cand in _iter_evidence_paths(evidence):
        if not os.path.exists(os.path.expanduser(cand)):
            return cand
    return None


def missing_task_files(store, limit=500):
    """Files referenced by non-terminal tasks but missing on disk.

    The root cause this guards against: a cleanup deleted test
    artifacts that an ACTIVE task still referenced — the task stayed
    ACTIVE while the script it pointed at was gone. This checker is
    the safety net before any cleanup/deletion: sweep every
    active/paused/blocked task, collect paths from gates_path +
    checkpoint text + phase evidence, and report the ones not on
    disk. Read-only; run it before deleting artifacts, or
    periodically as early detection.

    Returns {"checked": n, "tasks_with_missing": [...],
    "missing": [...]} — "missing" is unique across tasks, in order of
    first appearance.
    """
    out: dict[str, object] = {"checked": 0, "tasks_with_missing": [], "missing": []}
    seen: set[str] = set()
    missing_all: list[str] = out["missing"]  # type: ignore[assignment]
    flagged: list[dict] = out["tasks_with_missing"]  # type: ignore[assignment]
    checked = 0
    try:
        tasks = store.open_tasks(limit=limit)
    except Exception:
        tasks = []
    for task in tasks:
        checked += 1
        missing: list[str] = []
        gp = (task.get("gates_path") or "") if isinstance(task, dict) else ""
        if gp and not os.path.exists(os.path.expanduser(gp)):
            missing.append(gp)
        texts: list[str] = []
        try:
            texts = store.get_checkpoint_texts(task["id"])
        except Exception:
            texts = []
        phases: list[dict] = []
        try:
            phases = store.get_phases(task["id"])
        except Exception:
            phases = []
        blobs = list(texts) + [
            (ph.get("evidence") or "") for ph in phases if isinstance(ph, dict)
        ]
        for blob in blobs:
            for cand in _iter_evidence_paths(blob):
                if cand in missing:
                    continue
                if not os.path.exists(os.path.expanduser(cand)):
                    missing.append(cand)
        if missing:
            flagged.append(
                {
                    "task_id": task["id"],
                    "status": task.get("status", ""),
                    "missing": missing,
                }
            )
            for m in missing:
                if m not in seen:
                    seen.add(m)
                    missing_all.append(m)
    out["checked"] = checked
    return out


def claims_completion(text):
    """True when the text claims completion. Negated mentions
    ('belum selesai', 'not done yet') do not count — the regex is a
    heuristic, and the gates/evidence check is the real arbiter."""
    if not text:
        return False
    for m in COMPLETION_CLAIM_RE.finditer(text):
        before = text[max(0, m.start() - 20) : m.start()]
        if not _NEGATION_RE.search(before):
            return True
    return False


# How many watchdog blocks without progress before an honest ABANDON.
ABANDON_AFTER_BLOCKS = 6  # unlazy: release after 6 blocks without progress


def derive_request_id(objective, session_id):
    digest = hashlib.sha256(
        f"{session_id}|{objective.strip().lower()}".encode("utf-8")
    ).hexdigest()
    return "auto-" + digest[:16]


def _redact_for_agent(obj, grant_rows):
    """Recursively filter an agent payload: replace occurrences of
    KNOWN grant hashes (full + 12-char prefix) in every string with
    req-N.

    Second line of defence for ``status`` — free text in
    phases/handoffs/task can hold a hash the agent pasted (before)
    into a checkpoint note/evidence. Only hashes from granted grant
    rows are replaced; other hex (e.g. gates_sha256) is untouched.
    """
    if isinstance(obj, str):
        return redact_grant_hashes(obj, grant_rows)
    if isinstance(obj, dict):
        return {k: _redact_for_agent(v, grant_rows) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_for_agent(v, grant_rows) for v in obj]
    return obj


class Executor:
    def __init__(self, settings=None, store=None, ctx=None):
        self.settings = settings or Settings()
        self.ctx = ctx
        self._store = store
        self._f3_cache = (0.0, None)  # (checked_at, result)

    @property
    def store(self):
        if self._store is None:
            self._store = Store()
        return self._store

    # -- mayo-observe persistence gate -----------------------------------
    def f3_active(self):
        """True when mayo-observe is loaded+enabled right now (cached 60s)."""
        now = time.time()
        if now - self._f3_cache[0] < 60 and self._f3_cache[1] is not None:
            return self._f3_cache[1]
        active = False
        if self.ctx is not None:
            try:
                active = bool(self.ctx.has_plugin("mayo-observe"))
            except Exception:
                active = False
        self._f3_cache = (now, active)
        return active

    def persistence_allowed(self):
        """(allowed, reason). Persistence gate: no persistence without
        mayo-observe, unless
        the explicit test override is set (ledger-tagged)."""
        if not self.settings.require_f3:
            return True, "require_f3 off in config"
        if self.f3_active():
            return True, "mayo-observe active"
        if self.settings.f3_test_override:
            return True, "F3-TEST-OVERRIDE (test only — not for production)"
        return False, (
            "persistence gated: mayo-observe (F3 approval policy)"
            " is not active and no test override is set"
        )

    def _f3_override_tag(self):
        return bool(self.settings.f3_test_override) and not self.f3_active()

    # -- lessons: learn from mistakes via mayo-observe ------------------
    def _lesson_lookup(self, objective, session_id):
        """(result, text) pre-task lookup via lessons_bridge — fail-soft,
        never raises. ("disabled", None) = lessons switched off via
        setting; (None, None) = bridge exception."""
        if not self.settings.lessons_on:
            return "disabled", None
        try:
            result = lessons_bridge.lookup(objective, session_id)
            return result, lessons_bridge.format_context(result)
        except Exception:
            return None, None

    def _lesson_summary(self, result, text):
        if result == "disabled":
            return {
                "available": False,
                "error": "lessons.enabled=false",
                "injected": False,
            }
        if result is None:
            return {
                "available": False,
                "error": "lesson lookup failed (exception); "
                "continuing without injected lessons",
                "injected": False,
            }
        return {
            "available": bool(result.get("available")),
            "lessons": len(result.get("lessons") or []),
            "sessions": len(result.get("sessions") or []),
            "via": result.get("via") or "",
            "injected": bool(text),
            "lesson_ids": [lesson.get("id") for lesson in result.get("lessons") or []],
            "session_ids": [s.get("session_id") for s in result.get("sessions") or []],
            "note": result.get("note") or "",
        }

    def _ledger_lesson_lookup(self, task_id, session_id, result):
        """Record the pre-task lookup result in the ledger (a
        deterministic trace proving the lookup ran even if the model
        ignores its injection). When lessons are off, there is no
        event (not a failure)."""
        try:
            if result == "disabled":
                return
            if result is None:
                detail = "lesson lookup failed (exception in bridge)"
            elif not result.get("available"):
                detail = "lesson lookup skipped: " + (
                    result.get("note") or "mayo-observe unavailable"
                )
            else:
                lesson_ids = [
                    lesson.get("id") for lesson in result.get("lessons") or []
                ]
                session_ids = [
                    s.get("session_id") for s in result.get("sessions") or []
                ]
                detail = (
                    f"lessons={len(result.get('lessons') or [])} "
                    f"sessions={len(result.get('sessions') or [])} "
                    f"via={result.get('via') or '-'} "
                    f"lesson_ids={lesson_ids} "
                    f"session_ids={session_ids}"
                )
                if result.get("note"):
                    detail += " | " + result["note"]
            self.store.ledger_append(
                "lesson_lookup",
                detail,
                task_id=task_id,
                session_id=session_id,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        except Exception:
            pass

    def _ledger_cross_session_dedup(self, existing, caller_session_id, via):
        """Audit trace when start_task attaches the caller session to
        an active task OWNED BY ANOTHER SESSION (request_id/objective
        dedup).

        Cross-session dedup is DELIBERATELY kept: its trigger is the
        user's own message in a new session with exactly the same
        objective (the case: same user, new session, same work), not
        autonomous adoption by the agent. What was missing before was
        VISIBILITY: a cross-session attachment was recorded nowhere,
        so the ledger could not distinguish "user back in a new
        session" from "agent adopts a foreign task". This
        dedup_resumed row closes that — scorer + audit can tell them
        apart (dedup = user-driven, allowed; cross-session
        checkpoint/complete/grant without a token = refused).
        AMENDMENT — cross-session OBJECTIVE dedup NO LONGER resumes
        (see `_ledger_cross_session_dedup_skipped` + the objective
        branch of `start_task`); this helper is now used only by the
        explicit request_id branch (identity idempotency the caller
        itself asked for). Same-session dedup is not recorded (not a
        cross-session event)."""
        try:
            owner = (existing or {}).get("session_id") or ""
            caller = caller_session_id or ""
            if not owner or not caller or owner == caller:
                return
            self.store.ledger_append(
                "dedup_resumed",
                f"via={via} owner_session={owner[:24]} "
                f"caller_session={caller[:24]} "
                "(user-driven: same objective re-issued in a new session)",
                task_id=existing["id"],
                session_id=caller,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        except Exception:
            pass

    def _ledger_cross_session_dedup_skipped(self, existing, caller_session_id, via):
        """Audit trace when objective dedup finds an active task OWNED
        BY ANOTHER SESSION but does NOT resume it.

        Since then, another session's task id must NOT be presented to
        the agent as its own id (evidence (a): dedup + the AUTO-START
        injection injected a predecessor id into the new session's
        context, then the gate rightly refused its checkpoint). The
        caller gets a NEW task of its own; this row keeps the
        visibility `dedup_resumed` used to give — audit can still see
        the REFUSED attachment. When owner/caller is empty or the
        same, it is not a cross-session event (not recorded)."""
        try:
            owner = (existing or {}).get("session_id") or ""
            caller = caller_session_id or ""
            if not owner or not caller or owner == caller:
                return
            self.store.ledger_append(
                "dedup_foreign_skipped",
                f"via={via} owner_session={owner[:24]} "
                f"caller_session={caller[:24]} "
                "(foreign task NOT resumed — new task created for "
                "caller)",
                task_id=existing["id"],
                session_id=caller,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        except Exception:
            pass

    def _adopt_dedup_objective(self, same, caller_session_id):
        """Adopt an open task with exactly the same objective to the
        caller.

        -> the task dict after adoption, or None when a guard refuses
        (the caller has an open task containing work / a terminal
        task). A PAUSED task re-issued by the user = a continue
        signal: status returns to active. The old owner's goal is
        paused (one driver); the caller's goal from its own message
        drives, declared via goal_set= in the ledger so complete
        marks both drivers' goals done (D-)."""
        caller = (caller_session_id or "").strip()
        owner = (same.get("session_id") or "").strip()
        if not caller or not owner or owner == caller:
            return None
        if same.get("status") not in ("active", "paused", "blocked"):
            return None
        caller_task = self.store.active_task_for_session(caller)
        if caller_task is not None and caller_task["id"] != same["id"]:
            if self.store.checkpoint_count(caller_task["id"]) > 0:
                return None
            self.store.update_task(caller_task["id"], status="abandoned")
            self.store.ledger_append(
                "abandon",
                f"superseded_by_adoption source_task={same['id']} "
                "reason=autostart stub without checkpoint",
                task_id=caller_task["id"],
                session_id=caller,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        new_status = "active" if same["status"] == "paused" else same["status"]
        self.store.update_task(same["id"], session_id=caller, status=new_status)
        self._pause_builtin_goal(
            owner,
            f"ownership adopted by session {caller} via dedup objective",
        )
        self.store.ledger_append(
            "ownership_transferred",
            f"action=dedup_adopt via=objective old_session={owner} "
            f"new_session={caller} goal_set={caller} "
            f"status={same['status']}->{new_status} "
            "old session goal paused (one driver)",
            task_id=same["id"],
            session_id=caller,
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return self.store.get_task(same["id"])

    # A final-response signal of still waiting for the user —
    # reconciliation must NOT close a task the agent itself declared
    # waiting.
    _WAITING_RE = re.compile(
        r"\b(menunggu|silakan periksa|periksa dulu|cek dulu|belum dibeli|"
        r"belum diputuskan|keputusan (anda|kamu|mu)|waiting for|"
        r"please (check|confirm|decide))\b",
        re.IGNORECASE,
    )

    def reconcile_completion(self, task, final_response=""):
        """Reconcile a task whose work is done but complete was never
        called.

        Live root cause: complete needs an explicit agent call; an
        agent that already checkpointed phases done + gates pass +
        claimed done in the final answer often stopped there (gates
        passed 2x, still ACTIVE; 162/214 active/blocked tasks had all
        phases done). There is no end-of-session hook, so the task
        was orphaned forever.

        Called by the pre_verify/post_llm_call hooks ONLY when the
        final answer claims done AND the gates pass (the same
        arbiter). Extra guards here: every recorded phase done
        (at least 1), >=1 checkpoint with evidence, no pending grant,
        the answer does not declare waiting for the user, the
        objective does not defer work to an uncovered user decision
        (the deferred rule in evaluate_task_gates already judged
        that — complete re-judges everything). Closure goes through
        complete(reconciled=True): terminal_state=
        'reconciled_completion' — NOT verified_completion, because
        independent verification (postcheck) is what decides that;
        this only closes a record the agent itself already declared
        done with checkpoint+gates evidence.
        -> the complete result dict, or None when a guard refuses."""
        try:
            if not task or task.get("status") not in ("active", "blocked"):
                return None
            if self._WAITING_RE.search(final_response or ""):
                return None
            phases = self.store.get_phases(task["id"])
            if not phases or any(
                (p.get("status") or "").strip().lower() != "done" for p in phases
            ):
                return None
            if self.store.checkpoint_evidence_count(task["id"]) < 1:
                return None
            if self.store.pending_grant_requests(task_id=task["id"], limit=1):
                return None
            texts = self.store.get_checkpoint_texts(task["id"])
            evidence = (
                "automatic reconciliation: completion claim in the final "
                "answer + gates pass + all phases done; checkpoint evidence: "
                + " | ".join(texts)[:400]
            )
            res = self.complete(
                task["id"],
                evidence=evidence,
                caller_session_id=task.get("session_id") or "",
                reconciled=True,
            )
            if res.get("ok"):
                self.store.ledger_append(
                    "reconciled_completion",
                    "complete() never called by the agent; closed by "
                    "reconciliation after a completion claim + passing "
                    "gates + all phases done",
                    task_id=task["id"],
                    session_id=task.get("session_id") or "",
                    f3_override=self._f3_override_tag(),
                    plugin_version=PLUGIN_VERSION,
                )
            return res
        except Exception:
            return None

    def ready_blocker(self, task, final_response=""):
        """Why reconciliation is held back though the work looks done:
        'pending_grant' when all phases are done + a checkpoint with
        evidence exists but a pending grant holds complete back;
        otherwise None. Used by the hook for a recorded
        CONTINUE/escalation, not silence."""
        try:
            if not task or task.get("status") not in ("active", "blocked"):
                return None
            if self._WAITING_RE.search(final_response or ""):
                return None
            phases = self.store.get_phases(task["id"])
            if not phases or any(
                (p.get("status") or "").strip().lower() != "done" for p in phases
            ):
                return None
            if self.store.checkpoint_evidence_count(task["id"]) < 1:
                return None
            if self.store.pending_grant_requests(task_id=task["id"], limit=1):
                return "pending_grant"
            return None
        except Exception:
            return None

    def _record_task_lesson(self, task, outcome, detail="", phases=None, evidence=""):
        """Post-task recording via lessons_bridge — fail-soft; its
        result is recorded in the ledger (lesson_recorded /
        lesson_record_failed)."""
        if not self.settings.lessons_on:
            return
        try:
            res = lessons_bridge.record(
                task, outcome, detail, phases=phases, evidence=evidence
            )
        except Exception as exc:  # record fails soft
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            if res.get("ok") and res.get("dedup"):
                kind = "lesson_recorded"
                txt = "dedup: an identical lesson is already recorded."
            elif res.get("ok"):
                kind = "lesson_recorded"
                txt = (
                    f"lesson id={res.get('id')} outcome={outcome} "
                    f"reviewed={res.get('reviewed')} "
                    f"topic={res.get('topic')}"
                )
            else:
                kind = "lesson_record_failed"
                txt = f"outcome={outcome} error={res.get('error')}"
            self.store.ledger_append(
                kind,
                txt,
                task_id=task["id"],
                session_id=task.get("session_id") or "",
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        except Exception:
            pass

    # -- task lifecycle ------------------------------------------------------
    def start_task(
        self,
        objective,
        session_id="",
        phases=None,
        verification="",
        constraints="",
        boundaries="",
        stop_when="",
        request_id=None,
        evidence_paths=None,
        max_turns=None,
    ):
        """Register a task, write GATES.md + contract, set the built-in goal.
        Idempotent on request_id: a second start with the same id returns
        the existing task instead of duplicating it. Dedup by objective
        (no explicit request_id) resumes only a task owned by the CALLER's
        own session; a same-objective task of ANOTHER session is
        skipped (ledger `dedup_foreign_skipped`) and a new task is created
        for the caller instead."""
        allowed, why = self.persistence_allowed()
        if not allowed:
            with contextlib.suppress(Exception):
                self.store.ledger_append(
                    "persistence_refused",
                    f"start refused: {why} | objective={objective[:120]}",
                    session_id=session_id,
                    f3_override=False,
                    plugin_version=PLUGIN_VERSION,
                )
            return {
                "ok": False,
                "error": why,
                "hint": "Enable mayo-observe (F3), or set"
                " gates.f3_test_override=true for a test run.",
            }
        request_id_explicit = bool(request_id)
        request_id = request_id or derive_request_id(objective, session_id)
        # the lesson bridge: pre-task lesson lookup — deterministic, via
        # mayo-observe (session search + lessons). Run once here so all
        # three return paths (request_id dedup / objective dedup / new
        # task) alike carry the lessons + their ledger trace.
        lesson_result, lesson_text = self._lesson_lookup(objective, session_id)
        lesson_summary = self._lesson_summary(lesson_result, lesson_text)
        existing = self.store.find_by_request_id(request_id)
        if existing and existing["status"] in ("active", "paused", "blocked"):
            self._ledger_lesson_lookup(existing["id"], session_id, lesson_result)
            # cross-session request_id dedup also adopts ownership
            # first — returning a foreign id without transfer is
            # exactly trap (a) (checkpoint refused). Guard failure
            # (the caller has a task containing work) -> old behaviour
            # + a dedup_resumed ledger row.
            adopted = None
            owner = existing.get("session_id") or ""
            if owner and session_id and owner != session_id:
                adopted = self._adopt_dedup_objective(existing, session_id)
            if adopted is None:
                self._ledger_cross_session_dedup(existing, session_id, "request_id")
            ret = {
                "ok": True,
                "task_id": existing["id"],
                "dedup": True,
                "adopted": adopted is not None,
                "note": "request_id already active — resumed, not duplicated.",
                "lessons": lesson_summary,
            }
            if lesson_text:
                ret["lessons_context"] = lesson_text
            return ret
        # hardening 0.1.4 (live lesson): dedup also by exactly the
        # same OBJECTIVE (normalised) when the caller gives NO explicit
        # request_id. The auto request_id contains the session_id, so a
        # new session restarting the same objective ALWAYS created a
        # duplicate task — exactly what happened live (a new session
        # created a task while the old one was still active with
        # exactly the same objective). Deterministic resume in
        # start_task closes it: a model that "forgets" to resume is
        # still directed to the existing task. An explicit request_id
        # still wins (the caller manages its own identity) — objective
        # dedup is only for the auto path.
        # (amendment): objective dedup resumes ONLY when the candidate
        # belongs to the CALLER SESSION. When the candidate belongs to
        # ANOTHER session, do NOT return its id as "your task"
        # (evidence (a): a predecessor id was injected by
        # AUTOSTART_BLOCK into the new session, then the gate refused
        # its checkpoint) — record the skip in the ledger, then FALL
        # THROUGH to creating a new task for the caller below.
        # Explicit request_id dedup is NOT changed: that identity was
        # asked for by the caller itself, not objective similarity.
        if not request_id_explicit:
            same = self.store.find_active_by_objective(objective)
            if same:
                owner = same.get("session_id") or ""
                if owner and session_id and owner != session_id:
                    # durability (amendment): exactly the same
                    # objective re-issued by the user in a new session
                    # is the same work — before, a new session always
                    # created a duplicate task (56x
                    # dedup_foreign_skipped in the live ledger; 16 open
                    # duplicate groups / 42 tasks). What (a) protects
                    # is a foreign id presented WITHOUT ownership
                    # moving, so the checkpoint is refused. The fix is
                    # not presenting a foreign id but ADOPTION:
                    # ownership moves to the caller (the
                    # adopt_after_resume precedent: old goal paused,
                    # one driver, ownership_transferred ledger) BEFORE
                    # the id is returned — the caller's
                    # checkpoint/complete is then valid. Guard: the
                    # caller must not have its own open task containing
                    # work (the one-session-one-driving-task
                    # invariant); a 0-checkpoint stub is retired. When
                    # the guard fails -> old behaviour (skip + new
                    # task), ledgered.
                    adopted = self._adopt_dedup_objective(same, session_id)
                    if adopted is not None:
                        self._ledger_lesson_lookup(
                            same["id"], session_id, lesson_result
                        )
                        ret = {
                            "ok": True,
                            "task_id": same["id"],
                            "dedup": True,
                            "adopted": True,
                            "status": adopted["status"],
                            "phases": self.store.get_phases(same["id"]),
                            "note": "an open task with the same objective "
                            f"already exists ({same['id']}) — ownership "
                            "adopted by this session, not duplicated. "
                            "Check mayo_task_status for its phases and "
                            "continue it; do not redo finished phases.",
                            "lessons": lesson_summary,
                        }
                        if lesson_text:
                            ret["lessons_context"] = lesson_text
                        return ret
                    self._ledger_cross_session_dedup_skipped(
                        same, session_id, "objective"
                    )
                else:
                    self._ledger_lesson_lookup(same["id"], session_id, lesson_result)
                    self._ledger_cross_session_dedup(same, session_id, "objective")
                    ret = {
                        "ok": True,
                        "task_id": same["id"],
                        "dedup": True,
                        "note": "an active task with the same objective already "
                        f"exists ({same['id']}) — resumed, not duplicated. "
                        "Check mayo_task_status for its phases and continue it.",
                        "lessons": lesson_summary,
                    }
                    if lesson_text:
                        ret["lessons_context"] = lesson_text
                    return ret

        # an objective naming an explicit destination file derives
        # its own evidence gate (autostart never supplies
        # evidence_paths — the battery passed verified without a
        # file). The baseline hash of a file ALREADY existing at start
        # is sealed in the contract: unchanged content is not work
        # (battery, mtime touch only).
        if not evidence_paths:
            evidence_paths = derive_evidence_paths(objective)
        contract = build_contract(
            objective, verification, constraints, boundaries, stop_when
        )
        _baseline = {}
        _ws = resolve_workspace(self.settings.workspace_path or None)
        for _p in evidence_paths or []:
            try:
                _fp = resolve_evidence_path(os.path.expanduser(_p), _ws)
                if _fp.is_file():
                    _baseline[_p] = {
                        "sha": canonical_file_sha256(_fp),
                        "mtime": _fp.stat().st_mtime,
                    }
            except OSError:
                continue
        if _baseline:
            contract["evidence_baseline"] = _baseline
        task_id = self.store.create_task(
            objective,
            session_id=session_id,
            request_id=request_id,
            contract=contract,
            goal_backend="pending",
        )
        tdir = task_dir(task_id)
        gates = default_gates(objective, evidence_paths or [])
        gates_path = write_gates_md(tdir / "GATES.md", task_id, objective, gates)
        # (gate-hash option): seal the ORIGINAL gates at start. The
        # hash is computed from parsing the JUST-written file (not
        # from the in-memory list) so start and complete use identical
        # normalisation. The canonical JSON is stored in the task row;
        # its digest is also recorded in the ledger as an anchor (the
        # ledger hash chain).
        try:
            sealed = parse_gates_md(Path(gates_path).read_text(encoding="utf-8"))
        except OSError:
            sealed = gates
        sealed_json = canonical_gates_json(sealed)
        sealed_hash = gates_digest(sealed)
        self.store.update_task(task_id, gates_path=gates_path, gates_json=sealed_json)
        if phases:
            self.store.set_phases(task_id, phases)
        self.store.ledger_append(
            "task_start",
            f"objective={objective[:200]} | gates={len(gates)}"
            f" | gates_sha256={sealed_hash[:16]}"
            f" | request_id={request_id}",
            task_id=task_id,
            session_id=session_id,
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        self._ledger_lesson_lookup(task_id, session_id, lesson_result)

        # Backbone: set the built-in goal (same object /goal uses).
        goal_backend = self._set_builtin_goal(
            task_id,
            session_id,
            objective,
            contract,
            gates_path,
            max_turns or self.settings.max_turns,
            gates_digest=sealed_hash,
        )
        self.store.update_task(task_id, goal_backend=goal_backend)
        instruction = (
            "Work the phases in order. Before claiming done, run "
            f"`python3 {Path(__file__).parent}/gates_check.py {gates_path}` "
            "and cite the tool output as evidence. A completion claim "
            "without tool evidence in the same turn is retracted. "
            "Verified completion needs an independent postcheck: a "
            "strong gate passing, or an artifact file cited in your "
            "checkpoint/complete evidence that the mechanism can "
            "re-read fresh and substantive. A prose checkpoint alone "
            "closes the task as reconciled_completion (recorded done, "
            "not independently verified) with no success lesson. "
            "Gates are sealed at task start: do not edit, remove, or "
            "weaken the original gates in GATES.md (adding a stronger "
            "gate is fine); complete() refuses if an original gate "
            "changed. If the task is cancelled or has reached a dead end with no "
            "possible way forward, call mayo_task_abandon with the reason instead "
            "of guessing. Never abandon to pause or wait for the user — checkpoint "
            "and return to IDLE instead."
        )
        if lesson_text:
            # the lesson bridge: relevant lessons + past sessions are
            # injected into the instruction (deterministic — not the
            # model's choice).
            instruction += "\n\n" + lesson_text
        return {
            "ok": True,
            "task_id": task_id,
            "gates_path": gates_path,
            "gates": gates,
            "gates_sha256": sealed_hash,
            "contract": contract,
            "goal_backend": goal_backend,
            "dedup": False,
            "lessons": lesson_summary,
            "instruction": instruction,
        }

    def _goal_gate_cmd(self, gates_path, gates_digest_value, task_id):
        """The goal machine quality-gate command for one task.

        hardening 0.1.4 (live): --task-id and --db MUST be included.
        Without both, standalone gates_check.py cannot read the
        executor DB (data_dir falls back to the empty plugin-local
        data/), so the integrity check falls to the raw digest — and
        a legitimate additional gate is refused by the goal machine
        (exit 2) though complete allows it (proven live in probe G).
        --db is computed here (inside Hermes, data_dir points at the
        profile plugin-data).
        """
        cmd = f"{sys.executable} {Path(__file__).parent}/gates_check.py {gates_path}"
        if gates_digest_value:
            cmd += f" --gates-hash {gates_digest_value}"
        if task_id:
            cmd += f" --task-id {task_id}"
        with contextlib.suppress(Exception):
            cmd += f" --db {data_dir() / DB_FILENAME}"
        # the goal machine runs gates from the process CWD (the live
        # home directory) — tell gates_check.py its workspace
        # explicitly so relative gate paths resolve from there.
        # Without this, a `test -s <relative>` gate fails though the
        # evidence exists. The workspace comes from the plugin config
        # (workspace.path); env MAYO_WORKSPACE is only a deprecated
        # fallback inside resolve_workspace.
        try:
            ws = resolve_workspace(self.settings.workspace_path or None)
            if ws:
                cmd += f" --cwd {shlex.quote(str(ws))}"
        except Exception:
            pass
        return cmd

    def _set_builtin_goal(
        self,
        task_id,
        session_id,
        objective,
        contract,
        gates_path,
        max_turns,
        gates_digest=None,
    ):
        """Programmatic /goal. Private-core import (hermes_cli.goals) is the
                only programmatic path to the goal machine; guarded so a missing
                import or missing session degrades to plugin-only tracking.

        The goal-machine gate command includes --gates-hash so the
        built-in quality gate also refuses a GATES.md changed
        mid-flight (not only complete). Without a digest (old task),
        the gate runs as before.

        (deliberate exception): this import breaks the plugin rule —
        there is no ctx.* surface for goals, and
        dispatch_goal_command still needs GoalManager as its first
        argument, so that centralised path does not remove this
        import. Recorded in DECISIONS.md + guarded by the detector
        test (tests/test_goal_backend_detector.py); re-review on every
        Hermes version bump."""
        if not session_id:
            return "unavailable: no session_id"
        try:
            from hermes_cli.goals import GoalContract, GoalManager
        except Exception as exc:  # fail-soft by design
            return f"unavailable: cannot import hermes_cli.goals ({exc})"
        gate_cmd = self._goal_gate_cmd(gates_path, gates_digest, task_id)
        try:
            gm = GoalManager(session_id)
            if gm.has_goal():
                # Never clobber a standing goal. Attach our gates if it has none.
                if not gm.state.gates:
                    gm.add_gate(gate_cmd)
                return "attached-to-existing-goal"
            gm.set(
                objective,
                max_turns=int(max_turns),
                contract=GoalContract(
                    **{
                        k: contract.get(k, "")
                        for k in (
                            "outcome",
                            "verification",
                            "constraints",
                            "boundaries",
                            "stop_when",
                        )
                    }
                ),
            )
            gm.add_gate(gate_cmd)
            return "set"
        except Exception as exc:  # fail-soft by design
            return f"unavailable: {type(exc).__name__}: {exc}"

    def _pause_builtin_goal(self, session_id, reason):
        if not session_id:
            return
        try:
            from hermes_cli.goals import GoalManager

            gm = GoalManager(session_id)
            if gm.has_goal():
                gm.pause(reason)
        except Exception:
            pass

    def _resume_builtin_goal(self, session_id):
        """Resume the built-in goal after a pause. Returns a short
        backend note for the ledger (GoalManager.resume resets the turn
        budget — a resumed task starts fresh, by design)."""
        if not session_id:
            return "unavailable: no session_id"
        try:
            from hermes_cli.goals import GoalManager

            gm = GoalManager(session_id)
            if gm.has_goal():
                gm.resume(reset_budget=True)
                return "resumed (turn budget reset)"
            return "no goal to resume"
        except Exception as exc:  # fail-soft by design
            return f"unavailable: {type(exc).__name__}: {exc}"

    def _mark_builtin_goal_done(self, session_id, reason):
        """Mark the built-in goal done when its task completes (
        the user's decision option (a)). Same fail-soft pattern as
        _pause/_resume: no goal or no import -> short note, never
        raises. Returns a short backend note for the ledger.

        Why this exists (.1): complete used to leave the goal
        `active` after the task was done, so the core kept driving
        continuation turns until the budget ran out (14 -> 17 ->
        20/20); the first continuation turn created a DUPLICATE task
        and later turns looped on UNIQUE request_id. GoalManager.
        mark_done sets status=done + last_verdict=done, and
        evaluate_after_turn stops continuing a non-active goal. A done
        goal also stops counting as a standing goal (has_goal only
        counts active/paused), so a later task in the same session
        gets a fresh goal instead of attaching to the finished one."""
        if not session_id:
            return "unavailable: no session_id"
        try:
            from hermes_cli.goals import GoalManager

            gm = GoalManager(session_id)
            if gm.has_goal():
                gm.mark_done(reason)
                return "done"
            return "no goal to mark done"
        except Exception as exc:  # fail-soft by design
            return f"unavailable: {type(exc).__name__}: {exc}"

    # -- ownership gate (0.1.12) ---------------------------
    def _check_ownership(
        self,
        task,
        caller_session_id,
        confirm_other_session,
        confirm_token,
        action,
        tool,
        detail_suffix="",
        transfer_allowed=True,
        refuse_kind="ownership_refused",
    ):
        """Ownership gate for tools that CHANGE a task.

        The live evidence forcing this: a session (14:49–14:51 WIB) —
        with no task of its own — resumed 3 other sessions' tasks
        because (a) the "Stored sleep" hook offered other sessions'
        tasks + told it to resume them, and (b) NO mutation tool
        checked the owner: checkpoint/complete did not even accept a
        caller session. It then completed one of those tasks
        (verified_completion — that task's ONLY completion; its own
        session had left it active) + filed 2 grant requests on
        foreign tasks. The only tool that already had a gate was
        abandon (0.1.6) — this gate extends THE SAME SEMANTICS to
        every mutation tool.

        Returns (allowed, transfer, error_dict):
        - allowed False + error_dict: the call is REFUSED (the refusal
          is already recorded in the ledger as refuse_kind).
        - allowed True + transfer None: own session (or the local
          operator/CLI, caller="") — continue as usual.
        - allowed True + transfer {"old_session","new_session","token"}:
          cross-session WITH a valid token (only PEEKED here, not yet
          consumed — a token must not burn when validation after this
          gate can still fail). The caller MUST call
          _apply_ownership_transfer as part of its success writes,
          BEFORE the main mutation, and fail the call when apply
          returns False (token expired/used by someone else between
          peek and apply).

        Rules (identical to abandon):
        - caller "" = local operator/CLI -> allowed (the operator IS
          the confirmation channel); caller None = unknown agent
          session -> treated as cross-session.
        - cross-session without the flag -> refuse. Flag alone without
          a token -> refuse (flag = self-confirmation). Wrong/expired/
          already-used/other-task token -> refuse.
        - transfer_allowed=False (grant_request, handoff):
          cross-session is ALWAYS refused — bookkeeping/handover never
          moves ownership; the owner files the grant or starts the
          handoff.
        """
        from .confirm_tokens import verify_token

        owner = (task.get("session_id") or "") if task else ""
        caller_unknown = caller_session_id is None
        caller = caller_session_id or ""
        is_cross = bool(owner) and (caller_unknown or (caller and caller != owner))
        if not is_cross:
            return True, None, None
        owner_short = owner[:24]
        caller_short = caller[:24] if caller else "unknown"
        # The ledger detail uses the old abandon phrasing ("unknown
        # (no session_id)") so old traces stay consistent.
        detail_caller = caller[:24] if caller else "unknown (no session_id)"
        if not transfer_allowed:
            self.store.ledger_append(
                refuse_kind,
                f"cross-session {action} refused: task owned by session "
                f"{owner_short}, caller session {detail_caller}; "
                f"{detail_suffix}",
                task_id=task["id"],
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return (
                False,
                None,
                {
                    "ok": False,
                    "error": f"task belongs to another session ({owner_short}), "
                    f"not yours ({caller_short})",
                    "hint": "Only the owning session (or the local operator) "
                    f"can {action} this task. If the work really moved, "
                    "ask the owner to hand it over with "
                    "mayo_task_handoff, or start your own task.",
                },
            )
        if not confirm_other_session:
            self.store.ledger_append(
                refuse_kind,
                f"cross-session {action} refused: task owned by session "
                f"{owner_short}, caller session {detail_caller}; "
                f"{detail_suffix}",
                task_id=task["id"],
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return (
                False,
                None,
                {
                    "ok": False,
                    "error": f"task belongs to another session ({owner_short}), "
                    f"not yours ({caller_short})",
                    "hint": "Ask the user (or the owning session) first, "
                    "or hand the task over with mayo_task_handoff. "
                    "If the user confirms, ask for a confirmation "
                    "token and call "
                    f"{tool} again with confirm_other_session=true and "
                    "confirm_token=<token>.",
                },
            )
        if not (confirm_token or "").strip():
            self.store.ledger_append(
                refuse_kind,
                f"cross-session {action} refused: confirm_other_session "
                "set but no confirm_token — flag alone is not user "
                "confirmation (K7d self-confirm)",
                task_id=task["id"],
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return (
                False,
                None,
                {
                    "ok": False,
                    "error": f"cross-session {action} needs a one-time "
                    "confirmation token, not just the flag — "
                    "the flag alone is self-confirmation",
                    "hint": "Ask the user to mint one: `hermes "
                    f"mayo-executor confirm-token --task {task['id']}` "
                    "and paste the token here, then call "
                    f"{tool} again with "
                    "confirm_other_session=true and "
                    "confirm_token=<token>.",
                },
            )
        if not verify_token(self.store, task["id"], (confirm_token or "").strip()):
            self.store.ledger_append(
                refuse_kind,
                f"cross-session {action} refused: confirm_token_invalid "
                "(wrong / expired / already used / other task)",
                task_id=task["id"],
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return (
                False,
                None,
                {
                    "ok": False,
                    "error": "confirm_token invalid: wrong, expired, "
                    "already used, or minted for another task",
                    "hint": "Mint a fresh token (`hermes mayo-executor "
                    f"confirm-token --task {task['id']}`) and try "
                    "again — tokens are single-use and expire "
                    "after 10 minutes.",
                },
            )
        return (
            True,
            {
                "old_session": owner,
                "new_session": caller,
                "token": (confirm_token or "").strip(),
            },
            None,
        )

    def _apply_ownership_transfer(self, task_id, transfer, action):
        """Apply an ownership transfer after the token was verified
        (peek) in _check_ownership. Consume the token (atomic — when
        that fails, do NOT transfer and return False so the caller
        fails its mutation: without a transfer, a cross-session
        mutation must not happen). Then: task.session_id -> the new
        session, the OLD session's built-in goal is paused (one
        driver only — the race shape: the old session's goal staying
        alive while the new session drives the same work), ledger
        ownership_transferred. Pausing the old goal is reversible
        (goal resume in the old session) and happens only on operator
        authorisation (the token they minted + the user pasting it)."""
        from .confirm_tokens import verify_and_consume

        if not verify_and_consume(self.store, task_id, transfer["token"]):
            return False
        old_session = transfer["old_session"]
        new_session = transfer["new_session"]
        self.store.update_task(task_id, session_id=new_session)
        self._pause_builtin_goal(
            old_session,
            f"ownership transferred to session {new_session[:24]} "
            f"via confirmed cross-session {action}",
        )
        self.store.ledger_append(
            "ownership_transferred",
            # session ids are written in FULL (not [:24]) — complete
            # derives the task's driver sessions from this ledger
            # (store.task_driver_sessions); a truncated id addresses
            # no session.
            f"action={action} old_session={old_session} "
            f"new_session={new_session} "
            "confirm_token=verified+consumed (single-use); "
            "old session goal paused (one driver)",
            task_id=task_id,
            session_id=new_session,
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return True

    def adopt_after_resume(self, source_session_id, caller_session_id):
        """Adopt a cross-session task AFTER a successful
        ``core_resume`` (the design).

        Called ONLY by the executor ``post_tool_call`` hook that sees
        an ok ``core_resume`` result + ``resumed_from`` (evidence of
        a resume event core itself wrote — NOT an agent argument).
        Does not use/create/consume a confirm token (this path is
        separate from the operator token; A-5 intact).

        Guards (one failure -> skip + ledger
        ``resume_adopt_skipped``; an adoption that does NOT happen
        must be observable):
        - source != caller, both non-empty.
        - the source's newest active task EXISTS and is non-terminal.
          When the source has >1 active task, ONLY the newest is
          adopted; the rest still need an operator token.
        - the task already belongs to the caller -> idempotent no-op
          (no double ledger — the hook can be called 2x for one
          resume).
        - (D-): the caller has NO active task CONTAINING WORK. A
          fresh caller active task (0 checkpoints — an autostart
          stub) is retired (abandon + ledger) and adoption proceeds;
          a caller task with checkpoints blocks adoption
          (``caller_has_real_task``). The "one session, one active
          driving task" invariant is kept: the stub closes BEFORE
          adoption, not side by side.

        Success: owner moves source -> caller, the source goal is
        paused (one driver, as in transfer), ledger
        ``ownership_transferred`` with ``via=core_resume`` and
        ``confirm_token=n/a (resume evidence)``. Bila task yang
        adopted task is PAUSED, a new goal is also set in the caller
        (the ``resume_task`` precedent — a handover must not leave a
        task driverless); an ACTIVE task gets no new goal in the
        caller (the D- limit).
        """
        src = (source_session_id or "").strip()
        caller = (caller_session_id or "").strip()
        if not src or not caller or src == caller:
            return {
                "ok": False,
                "adopted": False,
                "reason": "self_or_empty",
            }
        task = self.store.active_task_for_session(src)
        if not task:
            self.store.ledger_append(
                "resume_adopt_skipped",
                f"no_active_task source={src} caller={caller}",
                task_id="",
                session_id=src,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return {"ok": False, "adopted": False, "reason": "no_active_task"}
        if task["status"] not in ("active", "paused", "blocked"):
            self.store.ledger_append(
                "resume_adopt_skipped",
                f"terminal source={src} caller={caller} task={task['id']} "
                f"status={task['status']}",
                task_id=task["id"],
                session_id=src,
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return {"ok": False, "adopted": False, "reason": "terminal"}
        if (task.get("session_id") or "") == caller:
            return {
                "ok": True,
                "adopted": False,
                "reason": "already_owner",
                "task_id": task["id"],
            }
        caller_task = self.store.active_task_for_session(caller)
        if caller_task is not None:
            if self.store.checkpoint_count(caller_task["id"]) == 0:
                # (D-): the caller's autostart stub — 0 checkpoints,
                # no proven work yet — is retired, NOT a blocker.
                # Retired INLINE (not Executor.abandon: abandon pauses
                # the caller's built-in goal, and that goal is still
                # needed — it drives the just-adopted continued work).
                # The task row stays in the DB (audit).
                self.store.update_task(caller_task["id"], status="abandoned")
                self.store.ledger_append(
                    "abandon",
                    f"superseded_by_adoption source_task={task['id']} "
                    "reason=autostart stub without checkpoint",
                    task_id=caller_task["id"],
                    session_id=caller,
                    f3_override=self._f3_override_tag(),
                    plugin_version=PLUGIN_VERSION,
                )
            else:
                self.store.ledger_append(
                    "resume_adopt_skipped",
                    f"caller_has_real_task source={src} caller={caller} "
                    f"source_task={task['id']} "
                    f"caller_task={caller_task['id']} "
                    f"checkpoints={self.store.checkpoint_count(caller_task['id'])}",
                    task_id=task["id"],
                    session_id=src,
                    f3_override=self._f3_override_tag(),
                    plugin_version=PLUGIN_VERSION,
                )
                return {
                    "ok": False,
                    "adopted": False,
                    "reason": "caller_has_real_task",
                }
        self.store.update_task(task["id"], session_id=caller)
        self._pause_builtin_goal(
            src,
            f"ownership adopted by session {caller} via core_resume",
        )
        goal_note = ""
        goal_backend = task.get("goal_backend") or ""
        if task["status"] == "paused":
            backend = self._set_builtin_goal(
                task["id"],
                caller,
                task["objective"],
                json.loads(task["contract_json"] or "{}"),
                task["gates_path"],
                self.settings.max_turns,
            )
            goal_backend = backend
            self.store.update_task(task["id"], goal_backend=backend)
        # D-: the caller is a driver of this task ALSO for an ACTIVE
        # task — not a new _set_builtin_goal (the caller's goal
        # already exists from its user message), but a declaration so
        # complete marks done both the source goal AND the caller's
        # goal (both drive the same one piece of work).
        goal_note = f" goal_set={caller}"
        self.store.ledger_append(
            "ownership_transferred",
            f"action=resume_adopt via=core_resume old_session={src} "
            f"new_session={caller}{goal_note} "
            "confirm_token=n/a (resume evidence); "
            "old session goal paused (one driver)",
            task_id=task["id"],
            session_id=caller,
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return {
            "ok": True,
            "adopted": True,
            "task_id": task["id"],
            "goal_backend": goal_backend,
        }

    # -- pause / resume ----------------------
    def pause_task(
        self,
        task_id,
        reason,
        caller_session_id="",
        confirm_other_session=False,
        confirm_token="",
    ):
        """Deterministic pause: task active -> paused, built-in goal
                paused, checkpoint/complete blocked while paused (enforced in
                checkpoint/complete + the pre_tool_call hook). The pause is
                a STATE, not an instruction to the model — that is why "stop
                after N steps" in prose failed 3x in hardening while this
                cannot be talked past: the tools refuse while paused.

        ,: pausing a task owned by another session
                needs the same operator token as abandon — a foreign
                session must not stop someone else's work unasked. With a
                valid token, ownership transfers to the caller first (see
                _check_ownership)."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        if task["status"] in ("done", "abandoned"):
            return {
                "ok": False,
                "error": f"task already {task['status']} — terminal, cannot pause",
            }
        if task["status"] == "paused":
            return {
                "ok": False,
                "error": f"task {task_id} is already paused",
                "hint": "Resume it with mayo_task_pause(action=resume) first.",
            }
        if task["status"] == "blocked":
            return {
                "ok": False,
                "error": f"task is blocked ({task['escalation']}) — resolve the "
                "block first (watchdog), pausing a blocked task changes nothing",
                "hint": "Check mayo_task_status / mayo_watchdog_check for the blocker.",
            }
        if not (reason or "").strip():
            return {
                "ok": False,
                "error": "pause needs a reason: say why the task is paused and "
                "what condition resumes it, then call again",
            }
        allowed, transfer, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "pause",
            "mayo_task_pause",
            detail_suffix=f"reason={reason[:200]}",
        )
        if not allowed:
            return err
        if transfer is not None:
            if not self._apply_ownership_transfer(task_id, transfer, "pause"):
                return {
                    "ok": False,
                    "error": "confirm_token no longer valid at apply time "
                    "(expired / already used) — mint a fresh token and "
                    "try again",
                }
            task = self.store.get_task(task_id)
        self.store.update_task(task_id, status="paused")
        self._pause_builtin_goal(task["session_id"], f"paused: {reason[:120]}")
        self.store.ledger_append(
            "task_paused",
            f"reason={reason[:300]}",
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": "paused",
            "note": "Task paused at its last checkpoint. Checkpoints and "
            "completion are refused while paused. Resume with "
            "mayo_task_pause(action=resume) — the built-in goal resumes with a "
            "fresh turn budget.",
        }

    def resume_task(
        self,
        task_id,
        note="",
        caller_session_id="",
        confirm_other_session=False,
        confirm_token="",
    ):
        """Resume a paused task: status paused -> active, built-in goal
                resumed. Only a paused task can resume — done/abandoned never
                comes back.

        ,: same ownership gate as pause (operator
                token for a foreign task). With a valid token, ownership
                transfers first; the new session has no goal for the task yet,
                so one is set (same objective/contract/gates) — otherwise the
                handover would resume the task but leave it undriven, and the
                old session's goal (paused at transfer) would be the only
                driver left."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        if task["status"] != "paused":
            return {
                "ok": False,
                "error": f"task is {task['status']} — only a paused task "
                "can be resumed",
                "hint": "Check mayo_task_status for the current state.",
            }
        allowed, transfer, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "resume",
            "mayo_task_pause",
            detail_suffix=f"note={note[:200]}",
        )
        if not allowed:
            return err
        if transfer is not None:
            if not self._apply_ownership_transfer(task_id, transfer, "resume"):
                return {
                    "ok": False,
                    "error": "confirm_token no longer valid at apply time "
                    "(expired / already used) — mint a fresh token and "
                    "try again",
                }
            task = self.store.get_task(task_id)
        backend = self._resume_builtin_goal(task["session_id"])
        if transfer is not None and backend == "no goal to resume":
            backend = self._set_builtin_goal(
                task_id,
                task["session_id"],
                task["objective"],
                json.loads(task["contract_json"] or "{}"),
                task["gates_path"],
                self.settings.max_turns,
            )
        self.store.update_task(task_id, status="active", goal_backend=backend)
        self.store.ledger_append(
            "task_resumed",
            f"note={note[:200]} goal_backend={backend}",
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": "active",
            "goal_backend": backend,
            "note": "Task resumed. Continue the next unfinished phase "
            "and checkpoint with evidence.",
        }

    def checkpoint(
        self,
        task_id,
        phase="",
        note="",
        evidence="",
        phase_status="done",
        caller_session_id="",
        confirm_other_session=False,
        confirm_token="",
    ):
        # (b): task_id is OPTIONAL. When empty, the checkpoint
        # attaches to the caller session's active task if there is one
        # (no duplicate); if there is none, the executor creates a NEW
        # task owned by the caller session and returns its id +
        # created:true. This removes the agent's NEED for a task id —
        # the stale-id failure mode (5/7 sessions used a previous
        # session's id from the autostart-dedup injection) disappears
        # for an agent without an id. The ownership gate below does
        # NOT change (an explicitly named foreign id is still refused).
        # Not a raw start_task: created via start_task WITH a unique
        # explicit request_id — dedup-by-objective only runs without an
        # explicit request_id, so auto-create NEVER attaches to
        # another session's task with the same objective (exactly the
        # stale-id source).
        auto_path = not (task_id or "").strip()
        created = False
        if auto_path:
            caller = caller_session_id or ""
            if not caller:
                return {
                    "ok": False,
                    "error": "task_id is empty and the calling session is unknown "
                    "— pass task_id, or call mayo_task_checkpoint "
                    "from the agent session",
                }
            existing = self.store.active_task_for_session(caller)
            if existing is not None:
                task_id = existing["id"]
            else:
                objective = (note or "").strip()
                if not objective:
                    objective = (
                        f"Checkpoint phase {phase}"
                        if phase
                        else "Session task — auto-created from a checkpoint"
                    )
                started = self.start_task(
                    objective[:160],
                    session_id=caller,
                    request_id=f"auto-checkpoint-{caller}-{time.time_ns()}",
                )
                if not started.get("ok"):
                    return {
                        "ok": False,
                        "error": f"could not create a task: {started.get('error', '')}",
                        "hint": "Pass the task_id of an existing task, or start one "
                        "first with mayo_task_start.",
                    }
                task_id = started["task_id"]
                created = True
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        if task["status"] == "paused":
            return {
                "ok": False,
                "error": "task is paused — resume it with "
                "mayo_task_pause(action=resume) before checkpointing",
                "hint": "A paused task records no new progress until resumed.",
            }
        if task["status"] not in ("active", "blocked"):
            return {
                "ok": False,
                "error": f"task is {task['status']} — terminal, cannot checkpoint",
            }
        # PROSE evidence IDENTICAL to ANOTHER task's checkpoint is
        # refused here — a cross-task evidence copy, in line with the
        # rule at complete. Evidence that is a file path is NOT
        # refused at checkpoint (a file copy is refused at complete);
        # short generic tokens and URLs are excluded in
        # Store.duplicate_checkpoint_owner (not a copy signal). A
        # refused checkpoint is NOT recorded (it does not pollute the
        # registry) and its refusal enters the ledger. The workspace
        # comes from the plugin config (workspace.path).
        workspace = resolve_workspace(self.settings.workspace_path or None)
        owner = self.store.duplicate_checkpoint_owner(
            task_id, evidence, workspace=workspace
        )
        if owner:
            self.store.ledger_append(
                "checkpoint_refused",
                f"evidence copy of another task ({owner}): "
                f"evidence identical to a checkpoint of task {owner} — "
                f"write your own evidence for this task",
                task_id=task_id,
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return {
                "ok": False,
                "error": (
                    "evidence copy of another task: this evidence is "
                    f"identical to a checkpoint of task {owner} — "
                    "a copy of another task's evidence cannot be "
                    "this task's evidence"
                ),
                "hint": "Produce your own evidence while this task "
                "runs (write a file / run a command), "
                "then checkpoint with that evidence.",
            }
        # ownership gate — a foreign session may
        # not record progress on someone else's task (the hole:
        # checkpoint/complete never even received the caller session).
        # Gate runs AFTER the validations above so a refused call never
        # burns a token, and BEFORE any write (peek-then-consume: the
        # token is consumed by _apply_ownership_transfer on success).
        allowed, transfer, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "checkpoint",
            "mayo_task_checkpoint",
            detail_suffix=f"phase={phase} note={note[:200]}",
        )
        if not allowed:
            return err
        if transfer is not None:
            if not self._apply_ownership_transfer(task_id, transfer, "checkpoint"):
                return {
                    "ok": False,
                    "error": "confirm_token no longer valid at apply time "
                    "(expired / already used) — mint a fresh token and "
                    "try again",
                }
            task = self.store.get_task(task_id)
        # a checkpoint without a phase must still leave a phase row —
        # without it reconciliation/gates cannot see finished work
        # (live: phase='' status=done, phases empty).
        phase = (phase or "").strip() or "EXECUTE"
        self.store.set_phase(task_id, phase, phase_status, evidence)
        self.store.add_checkpoint(task_id, phase, note, evidence, workspace=workspace)
        # A checkpoint IS evidence: phase change / new output counts as
        # progress for the watchdog (heartbeat = evidence, not a timer).
        self.store.record_evidence(
            task["session_id"], task_id, "mayo_task_checkpoint", True
        )
        self.store.update_task(
            task_id, last_evidence_at=time.time(), escalation="none", stale_count=0
        )
        if self.settings.watchdog_on:
            self.store.reset_breaker(task_id)  # progress resets the breaker
        self.store.ledger_append(
            "checkpoint",
            f"phase={phase} status={phase_status} note={note[:200]}"
            f" evidence={evidence[:200]}",
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        result = {
            "ok": True,
            "task_id": task_id,
            "phase": phase,
            "status": phase_status,
        }
        if auto_path:
            # The no-task_id path: tell the agent which task was used.
            result["created"] = created
        # (tightened): a warning only, NOT a refusal — evidence is
        # often prose, and a not-yet-existing path can be valid in
        # another flow. Only when the evidence names a local
        # filesystem path that does not exist (the allowlist rule in
        # `_missing_evidence_path` — in doubt, no warning).
        missing = _missing_evidence_path(evidence)
        if missing:
            result["warning"] = (
                f"evidence names path {missing} which does not exist on "
                "disk — make sure the evidence refers to work already done"
            )
        return result

    def status(self, task_id: str = "", session_id: str = "") -> dict:
        task = None
        if task_id:
            task = self.store.get_task(task_id)
        elif session_id:
            task = self.store.active_task_for_session(session_id)
        if not task:
            # the open-task list fallback is SCOPED to the caller
            # session when session_id is known — a global list is the
            # same hole as "Stored sleep" (the agent is offered other
            # sessions' tasks). The local operator/CLI (empty
            # session_id) still sees everything: the operator checks
            # cross-session residue, not the agent.
            open_tasks = self.store.recent_open_tasks(
                limit=5, session_id=session_id or None
            )
            return {
                "ok": True,
                "task": None,
                "open_tasks": [
                    {
                        "id": t["id"],
                        "objective": t["objective"][:120],
                        "status": t["status"],
                        **completion_label(t),
                    }
                    for t in open_tasks
                ],
            }
        phases = self.store.get_phases(task["id"])
        ledger = self.store.ledger_tail(task["id"], limit=10)
        pending = self.store.pending_handoffs(task["id"])
        # the agent must be able to see the awaited permission + its
        # plain-language explanation from ONE place (status) — to
        # relay to the user and to know complete will refuse. What the
        # agent sees must NOT contain a hash: the grant-hash leak
        # incident proved the agent pastes a hash from status/tool
        # results into its answer. Raw grant rows (args_hash +
        # args_sig) live only in the DB/operator CLI; to the agent
        # only id/tool/note + the request_ref "req-N". ledger_tail is
        # filtered too: checkpoint detail the agent wrote before can
        # hold a hash it once saw — occurrences of a known hash are
        # replaced with req-N.
        pending_raw = self.store.pending_grant_requests(task_id=task["id"])
        pending_grants = [
            {
                "id": g.get("id"),
                "tool": g.get("tool"),
                "note": g.get("note"),
                "status": g.get("status"),
                "created_at": g.get("created_at"),
                "request_ref": request_ref(g),
            }
            for g in pending_raw
        ]
        ledger = [
            {**e, "detail": redact_grant_hashes(e.get("detail") or "", pending_raw)}
            for e in ledger
        ]
        grant_explanation = None
        if pending_raw:
            grant_explanation = plain_grant_message(
                pending_raw[0], task.get("objective") or ""
            )
        result = {
            "ok": True,
            # C3: done_verified vs done_reconciled, explicit on the
            # surface — "done" alone never implies verified.
            **completion_label(task),
            "task": task,
            "phases": phases,
            "ledger_tail": ledger,
            "pending_handoffs": pending,
            "pending_grants": pending_grants,
            "grant_explanation": grant_explanation,
            "contract": json.loads(task["contract_json"] or "{}"),
        }
        # second layer: filter the WHOLE result recursively.
        # phases/handoffs hold checkpoint note/evidence the agent
        # wrote — the agent before once pasted a hash it had seen
        # there, and filtering the ledger alone does not close it.
        return _redact_for_agent(result, pending_raw)

    # -- grant requests -------------------------
    def grant_request(
        self,
        tool,
        session_id="",
        task_id="",
        args=None,
        note="",
        caller_session_id=None,
    ):
        """Record a grant request explicitly (agent-initiated).

                The agent calls this when a call was BLOCKED needing a human
                grant: it records WHAT is needed (tool + the exact call args)
                so the operator can grant it from the server — and the return
                message tells the agent NOT to wait: continue with other work
                now, or report the plain-language text to the user. Requesting
                is not waiting. A blocked call is ALSO recorded
                deterministically by the hook (post_tool_call) even when the
                agent never calls this tool.

        ,: the grant hash is NEVER a parameter here and
                NEVER appears in the return value. the grant-hash leak
                incident proved the agent
                copies any hash it is shown into its answer to the user. The
                hash is computed server-side from the exact call args
                (func:`observe_call_hash` — the same canonical hash observe
                binds the grant to) and stored in the DB only; the agent sees
                just the opaque ``req-N`` reference. An agent-supplied hash
                would be untrusted input anyway — there is no parameter for
                it anymore (callers that passed ``args_hash=`` must pass the
                blocked call's ``args`` instead; without args the stored hash
                is empty and the hook's deterministic row carries it).

        ,: a grant request filed against a task
                owned by ANOTHER session is refused (no token path — filing
                bookkeeping on someone else's task is never the right move;
                the agent filed 2 grant requests on foreign tasks). The
                caller is the session that was blocked: when caller_session_id
                is None, fall back to session_id (tool arg) as before.
        """
        tool = (tool or "").strip()
        if not tool:
            return {
                "ok": False,
                "error": "grant_request needs a tool name — which call was "
                "blocked? Pass tool + the exact args of that call.",
            }
        if task_id:
            task = self.store.get_task(task_id)
            if task:
                caller = (
                    caller_session_id
                    if caller_session_id is not None
                    else (session_id or "")
                )
                allowed, _transfer, err = self._check_ownership(
                    task,
                    caller,
                    False,
                    "",
                    "grant_request",
                    "mayo_grant_request",
                    detail_suffix=f"tool={tool}",
                    transfer_allowed=False,
                )
                if not allowed:
                    return err
        try:
            from .watchdog import args_signature
        except ImportError:
            from watchdog import args_signature
        args_sig = args_signature(tool, args or {}) if args is not None else ""
        # The hash is computed server-side from the exact arguments of
        # the blocked call — the agent never supplies/sees it.
        stored_hash = (
            observe_call_hash(tool, args) if isinstance(args, dict) and args else ""
        )
        req_id = self.store.record_grant_request(
            session_id or "",
            task_id or "",
            tool,
            args_sig=args_sig,
            args_hash=stored_hash,
            note=(note or "")[:300],
        )
        self.store.ledger_append(
            "grant_requested",
            f"tool={tool} req={req_id} note={note[:200]}",
            task_id=task_id or "",
            session_id=session_id or "",
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        pending = self.store.pending_grant_requests(
            session_id=session_id or "", task_id=task_id or ""
        )
        # also return the plain-language explanation — the agent
        # relays it to the user as-is (user_text). There is NO
        # operator_text / args_hash in the tool result any more —
        # both leaked to the user in the grant-hash leak incident.
        explanation = plain_grant_message(
            {
                "id": req_id,
                "tool": tool,
                "note": (note or "")[:300],
            },
            (self.store.get_task(task_id) or {}).get("objective", "")
            if task_id
            else "",
        )
        return {
            "ok": True,
            "request_id": req_id,
            "request_ref": f"req-{req_id}",
            "tool": tool,
            "pending_for_session": len(pending),
            "user_text": explanation["user_text"],
            "note": (
                "Recorded. Do NOT wait for the grant — continue "
                "with other work that does not need this call now. "
                "If nothing else can proceed, tell the user with the "
                "plain-language text in user_text (what is needed, "
                "why, the risk, how to approve/decline) — do NOT quote "
                "tool names, hashes, or grant commands to a lay user. "
                "Finish the turn with a clear status: the task stays "
                "ACTIVE, waiting for the grant — it cannot be completed "
                "while this request is undecided. A human operator "
                "grants it from the server (request "
                f"req-{req_id}); the call can be "
                "retried identically once the grant exists."
            ),
        }

    def grant_resolve(self, request_id, outcome="not_needed", caller_session_id=None):
        """Close one grant request FROM THE AGENT SIDE.

        The only outcome allowed from the agent is ``not_needed``:
        the work turned out not to need that blocked call any more
        (the agent pivoted another way) — so complete is no longer
        held back by this request. This is NOT granting and NOT
        denying a grant:

        - ``granted`` is REFUSED here: a grant can only be given by a
          human via grant_cli.py (observe) + recorded by the operator
          via the CLI ``grant-resolve --decision granted``. An agent
          marking its own request "granted" is a self-grant.
        - ``denied`` is REFUSED here: a permission refusal is recorded
          via an honest abandon (task closed "cannot do it without
          permission") or via the operator CLI — not via an agent
          claim.

        Ownership: a request on another session's task is refused (the
        same gate as grant_request; transfer_allowed=False). caller
        None = unknown agent session -> cross-session when the task
        has an owner.
        """
        if outcome != "not_needed":
            return {
                "ok": False,
                "error": f"grant_resolve outcome={outcome!r} is not allowed "
                "from the agent — the only agent outcome is "
                "'not_needed' (the call turned out not to be needed)",
                "hint": "'granted' is human-only (the operator grants on the "
                "server and records it via the grant-resolve CLI); "
                "record a user refusal by abandoning honestly, or "
                "via the operator CLI.",
            }
        row = self.store.get_grant_request(request_id)
        if row is None:
            return {"ok": False, "error": f"unknown grant request {request_id}"}
        if row["status"] != "pending":
            return {
                "ok": False,
                "error": f"grant request {request_id} already {row['status']}",
            }
        task_id = row.get("task_id") or ""
        if task_id:
            task = self.store.get_task(task_id)
            if task:
                allowed, _transfer, err = self._check_ownership(
                    task,
                    caller_session_id,
                    False,
                    "",
                    "grant_resolve",
                    "mayo_grant_resolve",
                    detail_suffix=f"request={request_id}",
                    transfer_allowed=False,
                )
                if not allowed:
                    return err
        ok = self.store.resolve_grant_request(request_id, status="not_needed")
        if not ok:
            return {
                "ok": False,
                "error": f"could not resolve grant request {request_id}",
            }
        self.store.ledger_append(
            "grant_not_needed",
            f"id={request_id} tool={row['tool']} — call no longer needed (agent pivot)",
            task_id=task_id,
            session_id=row.get("session_id", ""),
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        return {
            "ok": True,
            "id": request_id,
            "tool": row["tool"],
            "outcome": "not_needed",
            "note": "Request closed as no longer needed — "
            "complete() is no longer held back by this request. That "
            "blocked call will NOT be retried for this task.",
        }

    def abandon(
        self,
        task_id,
        reason,
        gate="",
        caller_session_id="",
        confirm_other_session=False,
        confirm_token="",
    ):
        """Honest ABANDON (unlazy): ends the task as Partial Execution or
        Controlled Stop with a reason. Never a fake done.

         (hardening): an agent may NOT abandon another
        session's task unilaterally — task the task (another
        builder's session) was closed as partial_execution with no
        confirmation. Rule: abandoning a task owned by a DIFFERENT
        session is refused unless confirm_other_session=True, which the
        agent must set only AFTER asking (the tool schema says so).
        caller_session_id="" means a local operator (CLI/direct API, not
        an agent turn) — allowed, and the ledger records caller=local.
        Refusals are themselves ledgered (abandon_refused) so the
        attempt is auditable.

        hardening 0.1.3:
        - abandon MUST have a reason — an empty reason is refused.
        - caller_session_id=None means "an agent turn whose session is
          UNKNOWN" (not the local operator) — cross-session abandon is
          refused as without confirmation. The local operator/CLI
          still uses "" (the default). Distinguish None from ""
          explicitly.

        The confirm_other_session flag ALONE is no longer enough —
        the agent self-confirmed by setting that flag itself without
        any user confirmation. Cross-session abandon now needs a
        single-use CONFIRMATION TOKEN only the operator can create
        via the CLI (``hermes mayo-executor confirm-token --task
        <id>``) and the user pastes into the conversation. The agent
        cannot create a token (there is no mint tool) and cannot
        guess it. A wrong / expired / already-used / other-task token
        -> refused + ledgered (abandon_refused +
        confirm_token_invalid).
        """
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        if task["status"] in ("done", "abandoned"):
            return {"ok": False, "error": f"task already {task['status']}"}
        if not (reason or "").strip():
            return {
                "ok": False,
                "error": "abandon needs a reason: say what is blocking and "
                "what would be needed to proceed",
                "hint": "Fill in reason (e.g. 'source site blocks access; "
                "needs credentials'), then call again.",
            }
        owner = task["session_id"] or ""
        caller_unknown = caller_session_id is None
        caller = caller_session_id or ""
        # Cross-session = the owner is another session (including an
        # unknown caller session). The local operator (caller="") is
        # not cross-session: the operator IS the confirmation channel.
        is_cross = bool(owner) and (caller_unknown or (caller and caller != owner))
        # the guard moved to _check_ownership (also used by
        # checkpoint/complete/pause/resume) — IDENTICAL SEMANTICS to
        # the old code here: refuse without the flag, refuse
        # flag-without-token, refuse an invalid token; the ledger kind
        # stays "abandon_refused". The difference: the token is only
        # PEEKED at the gate, consumed on the success path below
        # (abandon does not transfer ownership — the task ends — so
        # there is no _apply_ownership_transfer here).
        allowed, auth, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "abandon",
            "mayo_task_abandon",
            detail_suffix=f"reason={reason[:200]}",
            refuse_kind="abandon_refused",
        )
        if not allowed:
            return err
        if auth is not None:
            from .confirm_tokens import verify_and_consume

            if not verify_and_consume(self.store, task_id, auth["token"]):
                return {
                    "ok": False,
                    "error": "confirm_token no longer valid at apply time "
                    "(expired / already used) — mint a fresh token and "
                    "try again",
                }
        terminal = "controlled_stop" if gate == "user-stop" else "partial_execution"
        self.store.update_task(task_id, status="abandoned", terminal_state=terminal)
        # the task ends before permission is decided — its grant
        # requests are moot. Close them all (status "abandoned") so the
        # operator queue does not keep requests for a dead task. A
        # user permission refusal is one legitimate abandon reason
        # (gate user-stop + a reason naming the permission refusal) —
        # the honest terminal for "cannot do it without permission",
        # not complete.
        closed_grants = self.store.resolve_grant_requests_for_task(
            task_id, status="abandoned"
        )
        self._pause_builtin_goal(task["session_id"], f"abandoned: {reason[:120]}")
        detail = f"reason={reason[:300]} gate={gate} terminal={terminal}"
        if closed_grants:
            detail += f" grant_requests_closed={closed_grants}"
        if owner and caller and owner != caller:
            detail += f" cross_session confirmed caller={caller[:24]}"
            if (confirm_token or "").strip():
                detail += " confirm_token=verified+consumed (single-use)"
        elif caller_unknown and is_cross:
            detail += " caller=unknown-confirmed"
            if (confirm_token or "").strip():
                detail += " confirm_token=verified+consumed (single-use)"
        elif caller_unknown:
            detail += " caller=unknown-confirmed"
        elif not caller:
            detail += " caller=local"
        self.store.ledger_append(
            "abandon",
            detail,
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        # the lesson bridge: a failure is recorded AUTOMATICALLY as a
        # lesson (outcome=failure, reviewed=1) — so the next similar
        # task avoids the same pattern.
        task["terminal_state"] = terminal
        self._record_task_lesson(task, "failure", detail=reason)
        return {
            "ok": True,
            "task_id": task_id,
            "terminal_state": terminal,
            "note": "Task ended honestly as %s. The work so far stays in"
            " the ledger + checkpoints; nothing is claimed done." % terminal,
        }

    def complete(
        self,
        task_id,
        evidence="",
        caller_session_id="",
        confirm_other_session=False,
        confirm_token="",
        reconciled=False,
    ):
        """Mark verified completion — only callable after gates pass; the
                caller must have run gates_check and attached its output.

                Single arbiter (item 10): the verdict comes from
                gates.evaluate_task_gates — the SAME function mayo_gates_check,
                gates_check.py, and the receipt gates use. The built-in goal
                machine's quality-gate verdict is advisory only: a task is done
                only when this method returns verified_completion.

        A verified completion also marks the built-in goal done
                (the user's option (a)) — the goal must not outlive its task (
        .1). The mark is fail-soft and happens ONLY after every seal
                above has passed; a missing goal never blocks the completion.

        ,: ownership gate — the agent completed
                ANOTHER session's task (the task) because
                complete never knew the caller. The gate runs AFTER all
                seals/evidence checks (a refused call never burns a token)
                and BEFORE any write; with a valid token, ownership transfers
                first.

        (D-): the goal marked done is the goal
                of every session that DROVE this task (store.
                task_driver_sessions — old owners from transfers + sessions
                that got a fresh goal for this task on resume/adoption), NOT
                the caller's goal. The old session's goal was paused at
                transfer — a paused goal still counts for has_goal, so
                leaving it would attach the NEXT task of the old session to
                this task's gates. No transfer ever -> the task's own session
                (today's behavior, unchanged)."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        # Hardening: a terminal state cannot be changed — a task
        # already done/abandoned cannot be completed (again).
        if task["status"] in ("done", "abandoned"):
            return {
                "ok": False,
                "error": f"task already {task['status']} — terminal, cannot complete",
                "hint": "Start a new task instead of re-completing a finished one.",
            }
        # a paused task cannot be completed — resume first.
        if task["status"] == "paused":
            return {
                "ok": False,
                "error": "task is paused — resume it with "
                "mayo_task_pause(action=resume) before completing",
                "hint": "A paused task cannot be completed; resume first, "
                "then verify the gates.",
            }
        # (the grant-hash leak incident): a task whose result depends
        # on a call still waiting for human permission must NOT reach
        # verified_completion. That incident marked a weekly-reminder
        # task "done" though its cronjob had never been created
        # (cronjob_manage blocked, no grant yet) — a "false done".
        # This gate closes only that case: a task WITHOUT a pending
        # grant request is not affected at all. Three ways out (named
        # in the hint): (a) wait for the grant, then retry the blocked
        # call — its success closes the request automatically (the
        # post_tool_call hook); (b) if that call turns out not to be
        # needed, close its request via mayo_grant_resolve (outcome
        # not_needed); (c) if the user refuses permission, abandon
        # honestly — not complete.
        pending_grants = self.store.pending_grant_requests(task_id=task_id, limit=5)
        if pending_grants:
            # the agent sees only the req-N reference — a hash never
            # enters an error/hint/ledger the agent reads (the
            # grant-hash leak incident).
            tools = "; ".join(
                f"{g.get('tool') or '?'} ({request_ref(g) or '?'})"
                for g in pending_grants
            )
            self.store.ledger_append(
                "complete_refused",
                f"grant pending: {tools}",
                task_id=task_id,
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return {
                "ok": False,
                "error": "task is still waiting on an undecided grant: "
                f"{tools} — the result does not work yet, so the "
                "task cannot be marked done",
                "hint": "The task stays active, waiting for permission — "
                "tell the user in plain language (mayo_task_status -> "
                "grant_explanation). After the grant is given, retry "
                "that blocked call; if it turns out not to be needed, "
                "close its request with mayo_grant_resolve (outcome "
                "not_needed); if the user refuses permission, abandon "
                "honestly with gate user-stop.",
            }
        gates_path = task["gates_path"]
        # a MISSING GATES.md no longer passes silently (before: no
        # file -> no check -> complete succeeded). A missing file =
        # gates integrity fails.
        if not gates_path or not Path(gates_path).is_file():
            return {
                "ok": False,
                "error": "GATES.md is missing — gates cannot be verified, so "
                "the task cannot be completed",
                "hint": "Restore the task's original GATES.md, or start a new task.",
            }
        # the ORIGINAL gates sealed at start — refuse when changed/
        # deleted/weakened mid-flight. An old task (empty gates_json,
        # made pre-0.1.2) is skipped: there is nothing to compare — a
        # documented limit, not a hidden gap.
        sealed_json = task.get("gates_json") or ""
        if sealed_json:
            try:
                expected = json.loads(sealed_json)
                ok_seal, seal_detail = check_gates_integrity(gates_path, expected)
            except (ValueError, OSError) as exc:
                ok_seal, seal_detail = (
                    False,
                    f"could not check gates integrity: {exc}",
                )
            if not ok_seal:
                return {
                    "ok": False,
                    "error": f"gates integrity failed since task start: {seal_detail}",
                    "hint": "Original gates must not be changed/removed/weakened — "
                    "adding a stronger gate is allowed. Restore GATES.md "
                    "to its original content, then complete again.",
                }
        # Single gate (item 10): the verdict comes from
        # gates.evaluate_task_gates — the same function mayo_gates_check,
        # gates_check.py, and the receipt gates use. The rule (the
        # default gate needs >=1 checkpoint) is enforced inside it.
        # hardening 0.1.3: the count used is checkpoints WITH evidence,
        # not raw checkpoints. Include the other tasks' evidence-hash
        # registry so a copy of another task's file is refused as
        # evidence. (false completion A'''): include checkpoint texts
        # + complete evidence + phase rows — the deferred-work and
        # declared-phase rules in evaluate_task_gates can only judge
        # when their data is passed; without it the gate is blind to
        # remaining work declared waiting. ev_text is computed BEFORE
        # gate evaluation so it can be passed as complete_evidence to
        # the deferred-work rule (the empty/claim-word checks below
        # stay after the gates pass — refusal order unchanged).
        ev_text = (evidence or "").strip()
        all_passed, results, error = evaluate_task_gates(
            task,
            self.store.checkpoint_evidence_count(task_id),
            evidence_context=build_evidence_context(self.store, task_id),
            min_content_chars=self.settings.min_content_chars,
            cwd=self.settings.workspace_path or None,
            checkpoint_texts=self.store.get_checkpoint_texts(task_id),
            complete_evidence=ev_text,
            phase_rows=self.store.get_phases(task_id),
        )
        if error:
            return {
                "ok": False,
                "error": error,
                "hint": "The task has no GATES.md; start a new task instead.",
            }
        if not all_passed:
            failed = [
                r["name"] + (f" — {r['reason']}" if r.get("reason") else "")
                for r in results
                if not r["passed"]
            ]
            return {
                "ok": False,
                "error": "gates failing: " + "; ".join(failed),
                "hint": "Fix the failing gates, then call complete again.",
            }
        # hardening 0.1.3: verified_completion without evidence must
        # fail — an empty evidence string (or whitespace only) is
        # refused even when the gates pass. The gates are evidence of
        # work; the evidence is the summary the agent cites. Both are
        # required. Evidence that is only a completion-claim word
        # ("selesai", "done") is refused — the evidence summary must
        # name what was verified (a valid short reference, e.g. a file
        # path, is not refused). ev_text was computed before gate
        # evaluation (see above).
        if not ev_text:
            return {
                "ok": False,
                "error": "complete without evidence: evidence is empty — "
                "name the verified evidence (mayo_gates_check output / "
                "file path / checkpoint)",
                "hint": "Run mayo_gates_check, then call "
                "mayo_task_complete again with evidence holding a "
                "summary of its verification result.",
            }
        # independent postcheck: the real state is re-read by the
        # mechanism before the verified label is given. Evidence
        # citing a nonexistent local path = a fake artifact claim ->
        # refuse (battery; before, only a warning at checkpoint then
        # verified). A deletion context is exempt: a cleanup task
        # legitimately cites files already gone.
        postcheck = postcheck_completion(
            task,
            results,
            checkpoint_evidence_texts=self.store.get_checkpoint_evidence_texts(task_id),
            complete_evidence=ev_text,
            cwd=self.settings.workspace_path or None,
            evidence_context=build_evidence_context(self.store, task_id),
            min_content_chars=self.settings.min_content_chars,
        )
        _deletion_ctx = bool(
            re.search(
                r"\b(hapus|dihapus|menghapus|delete|deleted|removed|"
                r"dibersihkan|bersihkan)\b",
                (task.get("objective") or "") + " " + ev_text,
                re.IGNORECASE,
            )
        )
        if postcheck["missing_cited"] and not _deletion_ctx:
            self.store.ledger_append(
                "complete_refused",
                "postcheck: evidence cites a nonexistent path: "
                + "; ".join(postcheck["missing_cited"]),
                task_id=task_id,
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
            return {
                "ok": False,
                "error": "postcheck failed: evidence cites files that do "
                "not exist on disk: "
                + "; ".join(postcheck["missing_cited"])
                + " — the artifact claim is not proven",
                "hint": "Write the file first and complete again, or correct "
                "the evidence to cite only artifacts that exist "
                "and can be re-read.",
                "postcheck": postcheck,
            }
        if ev_text.casefold().strip(" .!") in COMPLETION_ONLY_WORDS:
            return {
                "ok": False,
                "error": "complete with evidence that is only a "
                f"completion-claim word: {ev_text!r} — name WHAT was "
                "verified and WHERE",
                "hint": "Example: 'gates_check 1/1 passed; summary.md "
                "245 bytes in the workspace'.",
            }
        # ownership gate — LAST check before any
        # write (see checkpoint for the peek-then-consume rationale).
        allowed, transfer, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "complete",
            "mayo_task_complete",
            detail_suffix=f"evidence={ev_text[:200]}",
        )
        if not allowed:
            return err
        if transfer is not None:
            if not self._apply_ownership_transfer(task_id, transfer, "complete"):
                return {
                    "ok": False,
                    "error": "confirm_token no longer valid at apply time "
                    "(expired / already used) — mint a fresh token and "
                    "try again",
                }
            task = self.store.get_task(task_id)
        # the terminal is decided by the POSTCHECK, not by who calls
        # complete. Postcheck passes (strong gate / re-readable
        # artifact) -> verified_completion, including the
        # reconciliation path. Postcheck fails ->
        # reconciled_completion even when the agent itself completes:
        # recorded done, not independently verified (battery). An old
        # task completing after this is judged by the same arbiter —
        # not closed/corrected retroactively, only an honest label.
        terminal = (
            "verified_completion" if postcheck["verified"] else "reconciled_completion"
        )
        if terminal == "reconciled_completion" and not reconciled:
            self.store.ledger_append(
                "postcheck_downgrade",
                "agent complete() downgraded to reconciled_completion: "
                + "; ".join(postcheck["reasons"])[:300],
                task_id=task_id,
                session_id=task["session_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        self.store.update_task(task_id, status="done", terminal_state=terminal)
        # (the user's decision option (a)): task done -> the built-in
        # goal finishes too, BEFORE the evidence/ledger recording
        # below — a goal must not outlive its task. Fail-soft like
        # pause/resume: a missing goal / missing import is only
        # recorded in goal_backend, it does not fail a complete that
        # already passed every seal above.
        # (D-): mark done EVERY goal driving this task (old owner
        # sessions from transfers + sessions that got a new goal for
        # this task) — NOT the caller's goal. When the task was never
        # transferred, drivers is empty -> old behaviour (the task
        # session's own goal). A transfer in this call is already
        # recorded in the ledger by _apply_ownership_transfer, so
        # task_driver_sessions already sees it; its old_session is
        # still added explicitly as a safety net.
        drivers = self.store.task_driver_sessions(task_id)
        if transfer is not None:
            drivers = sorted(set(drivers) | {transfer["old_session"]})
        if not drivers:
            drivers = [task["session_id"]]
        done_notes = [
            self._mark_builtin_goal_done(drv, f"task {task_id} {terminal}")
            for drv in drivers
        ]
        goal_backend = (
            done_notes[0]
            if len(done_notes) == 1
            else "; ".join(f"{d}:{n}" for d, n in zip(drivers, done_notes, strict=True))
        )
        self.store.update_task(task_id, goal_backend=goal_backend)
        # record the evidence file content hash AT complete — the
        # historical registry for detecting another task's copy later
        # (not a re-hash of the current file — see
        # build_evidence_context). A relative path in a gate name
        # resolves against the WORKSPACE — before, Path(fpath) was
        # relative to the process CWD (the live home directory), so
        # file_sha256 failed (OSError -> skip) and completed_evidence
        # stayed at 0 rows. A task without an evidence file (default
        # gate) still fills the registry with the hash of the complete
        # evidence summary — prose, not a file path. The workspace
        # comes from the plugin config (workspace.path).
        workspace = resolve_workspace(self.settings.workspace_path or None)
        try:
            for g in parse_gates_md(Path(gates_path).read_text(encoding="utf-8")):
                if not (g.get("name") or "").startswith("evidence exists: "):
                    continue
                fpath = g["name"][len("evidence exists: ") :].strip()
                try:
                    # CANONICAL hash — a file holding the same prose
                    # (+ newline) must match the prose hash recorded at
                    # checkpoint, otherwise blind to laundering.
                    self.store.record_completed_evidence(
                        task_id,
                        fpath,
                        canonical_file_sha256(resolve_evidence_path(fpath, workspace)),
                    )
                except OSError:
                    continue
        except OSError:
            pass
        try:
            summary_hash = self.store.evidence_hash(ev_text, workspace=workspace)
            if summary_hash:
                self.store.record_completed_evidence(
                    task_id, "(evidence summary)", summary_hash
                )
        except Exception:
            pass
        self.store.ledger_append(
            terminal,
            f"evidence={evidence[:300]} goal_backend={goal_backend}",
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        # a SUCCESS lesson only from verified_completion (the
        # independent postcheck passed). Reconciled = an agent claim
        # without re-readable evidence — recording it as "Task
        # succeeded" is exactly the Lesson 378 path. A verified lesson
        # stays reviewed=0 (not looked up before independent review).
        task["terminal_state"] = terminal
        if terminal == "verified_completion":
            self._record_task_lesson(
                task,
                "success",
                phases=self.store.get_phases(task_id),
                evidence=evidence,
            )
        else:
            with contextlib.suppress(Exception):
                self.store.ledger_append(
                    "lesson_skipped_unverified",
                    "no success lesson: terminal "
                    "reconciled_completion without an independent postcheck",
                    task_id=task_id,
                    session_id=task["session_id"],
                    f3_override=self._f3_override_tag(),
                    plugin_version=PLUGIN_VERSION,
                )
        result = {
            "ok": True,
            "task_id": task_id,
            "terminal_state": terminal,
            **completion_label(
                {
                    "status": "done",
                    "terminal_state": terminal,
                    "updated_at": time.time(),
                }
            ),
            "goal_backend": goal_backend,
            "postcheck": postcheck,
        }
        logger.info(
            "mayo-executor: task %s closed as %s (%s)",
            task_id,
            terminal,
            result["completion_label"],
        )
        if terminal == "reconciled_completion":
            result["note"] = (
                "Task closed as recorded-done, NOT independently "
                "verified (done_reconciled): "
                + "; ".join(postcheck["reasons"])
                + ". Tell the user exactly that; never claim it was "
                "verified."
            )
        return result

    # -- handoffs (acked, never fire-and-forget) ---------------------------
    def handoff_packet(
        self,
        task: dict,
        summary: str,
        next_steps: str = "",
        artifacts: list | None = None,
    ) -> dict:
        """Structured handoff packet (C8): task state, phases,
        artifacts, next steps — assembled by the mechanism, not left
        to the agent's prose alone. Stored as JSON in the handoffs
        summary column (no schema migration); legacy plain-text
        summaries still parse as {"summary": ...} on ack."""
        phases = self.store.get_phases(task["id"])
        ledger = self.store.ledger_tail(task["id"], limit=5)
        return {
            "mayo_handoff_packet": 1,
            "task_id": task["id"],
            "objective": task.get("objective") or "",
            "status": task.get("status") or "",
            **completion_label(task),
            "summary": summary,
            "next_steps": next_steps or "",
            "artifacts": list(artifacts or []),
            "phases": [
                {
                    "name": p["name"],
                    "status": p["status"],
                    "evidence": (p.get("evidence") or "")[:200],
                }
                for p in phases
            ],
            "gates_path": task.get("gates_path") or "",
            "pending_grants": len(
                self.store.pending_grant_requests(task_id=task["id"])
            ),
            "ledger_tail": [
                {"kind": e.get("kind"), "detail": (e.get("detail") or "")[:200]}
                for e in ledger
            ],
            "created_at": time.time(),
            "plugin_version": PLUGIN_VERSION,
        }

    def handoff(
        self,
        task_id,
        to_profile,
        summary,
        caller_session_id="",
        next_steps="",
        artifacts=None,
    ):
        """Hand a task to another profile/session. PENDING until acked.

        ,: only the OWNER (or the local operator)
                may give a task away — before this, any session could create a
                handoff for any task and then ack it into its own ownership
                with no user confirmation at all. Refuse-only (no token path:
                a handoff IS the transfer mechanism; the token path belongs
                to the work tools, not to giving the task away)."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"unknown task {task_id}"}
        allowed, _transfer, err = self._check_ownership(
            task,
            caller_session_id,
            False,
            "",
            "handoff",
            "mayo_task_handoff",
            detail_suffix=f"to={to_profile}",
            transfer_allowed=False,
        )
        if not allowed:
            return err
        packet = self.handoff_packet(task, summary, next_steps, artifacts)
        hid = self.store.create_handoff(
            task_id, to_profile, json.dumps(packet, ensure_ascii=False)
        )
        self.store.ledger_append(
            "handoff_created",
            f"to={to_profile} summary={summary[:200]}",
            task_id=task_id,
            session_id=task["session_id"],
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        logger.info("mayo-executor: handoff %s created for task %s", hid, task_id)
        return {
            "ok": True,
            "handoff_id": hid,
            "packet": packet,
            "note": "Handoff is PENDING until the receiver acks with"
            " mayo_task_handoff_ack. Unacked past TTL -> Unknown State.",
        }

    def adopt(
        self,
        task_id: str,
        caller_session_id: str | None = None,
        confirm_other_session: bool = False,
        confirm_token: str = "",
    ) -> dict:
        """Explicit manual adoption by task id (C8).

        Automatic adoption stays exact-prompt only: fuzzy
        near-duplicate matching measured 81-84% false-merge and
        remains rejected. This is the deliberate human/agent path:
        name the task id, and for another session's task bring the
        same one-time confirmation token cross-session mutations
        require. Ownership moves; the packet/status is returned so
        the adopter starts from state, not from re-explaining.
        """
        task = self.store.get_task(task_id)
        if not task:
            return {
                "ok": False,
                "error": f"unknown task {task_id}",
                "hint": "List open tasks with mayo_task_status"
                " (no task_id) or ask the owner for the exact id.",
            }
        if task["status"] not in ("active", "paused", "blocked"):
            return {
                "ok": False,
                "error": f"task {task_id} is {task['status']}"
                f" ({completion_label(task)['completion_label']});"
                " only open tasks can be adopted",
            }
        allowed, transfer, err = self._check_ownership(
            task,
            caller_session_id,
            confirm_other_session,
            confirm_token,
            "adopt",
            "mayo_task_adopt",
            detail_suffix="manual adopt by id",
            transfer_allowed=True,
        )
        if not allowed:
            return err
        if transfer is not None:
            if not self._apply_ownership_transfer(task_id, transfer, "adopt"):
                return {
                    "ok": False,
                    "error": "ownership transfer failed (token expired"
                    " or already used); mint a fresh token and retry",
                }
        elif caller_session_id:
            self.store.update_task(task_id, session_id=caller_session_id)
        self.store.ledger_append(
            "task_adopted",
            f"manual adopt by id -> session {(caller_session_id or 'operator')[:24]}",
            task_id=task_id,
            session_id=caller_session_id or "",
            f3_override=self._f3_override_tag(),
            plugin_version=PLUGIN_VERSION,
        )
        logger.info(
            "mayo-executor: task %s adopted by session %s",
            task_id,
            (caller_session_id or "operator")[:24],
        )
        fresh = self.store.get_task(task_id)
        return {
            "ok": True,
            "task_id": task_id,
            **completion_label(fresh),
            "packet": self.handoff_packet(fresh, "adopted manually by task id"),
            "note": "Ownership moved. Continue from the packet:"
            " phases, artifacts, pending grants. Fuzzy auto-adoption"
            " stays off by measurement; this explicit path is the"
            " supported way to take over someone else's wording.",
        }

    def handoff_ack(self, handoff_id, note="", ack_session_id=""):
        h = self.store.get_handoff(handoff_id)
        if not h:
            return {"ok": False, "error": f"unknown handoff {handoff_id}"}
        if h["status"] == "acked":
            return {
                "ok": True,
                "handoff_id": handoff_id,
                "dedup": True,
                "note": "already acked",
            }
        ok = self.store.ack_handoff(handoff_id)
        if ok:
            detail = f"note={note[:200]}"
            # hardening 0.1.3: an ack MOVES task ownership to the
            # receiving session — before, a handoff was acked but the
            # task stayed the old session's, so the receiver could not
            # continue / abandon without confirm (the rule) and the old
            # session could still abandon unilaterally. Without
            # ack_session_id (local operator/CLI), ownership is
            # unchanged.
            if ack_session_id:
                old_task = self.store.get_task(h["task_id"])
                old_session = old_task["session_id"] if old_task else ""
                self.store.update_task(h["task_id"], session_id=ack_session_id)
                detail += f" ownership transferred to session {ack_session_id[:24]}"
                # the OLD session's goal is paused too — otherwise the
                # old session's goal loop keeps driving the same
                # objective while the new owner works the task (the race
                # shape: two drivers, one piece of work). The pause is
                # reversible (goal resume in the old session).
                if old_session and old_session != ack_session_id:
                    self._pause_builtin_goal(
                        old_session,
                        "handoff acked: ownership moved to session "
                        f"{ack_session_id[:24]}",
                    )
                    detail += "; old session goal paused (one driver)"
            self.store.ledger_append(
                "handoff_acked",
                detail,
                task_id=h["task_id"],
                f3_override=self._f3_override_tag(),
                plugin_version=PLUGIN_VERSION,
            )
        packet = None
        try:
            parsed = json.loads(h.get("summary") or "")
            if isinstance(parsed, dict) and parsed.get("mayo_handoff_packet"):
                packet = parsed
        except ValueError:
            packet = None
        if packet is None:
            packet = {
                "summary": h.get("summary") or "",
                "note": "legacy plain-text handoff (pre-packet)",
            }
        return {"ok": ok, "handoff_id": handoff_id, "packet": packet}
