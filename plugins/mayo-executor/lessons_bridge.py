"""Bridge from the executor to mayo-observe session search + lessons.

The gap this closes: session search and lessons already exist in
mayo-observe (``observe_session_*``, ``session_inject``, the lessons
DB), but the executor never used them — tasks started without looking
at past mistakes. This module closes that gap WITHOUT duplicating
mayo-observe:

- Past-session search: ``observe.search.find`` over ``state.db``,
  read-only (FTS5 + LIKE fallback + title fallback).
- Lessons: ``observe.lessons.LessonStore`` (mayo-observe's lessons DB).
- Query tokenization: ``observe.session_inject.fts_query`` /
  ``query_tokens`` (the same suffix normalization and EN->ID bridging
  as the session injection).

Loading mayo-observe's modules is lazy and fail-soft, never at import
time:
1. ``hermes_plugins.mayo_observe.*`` — the official package name when
   Hermes loads the plugin (slug ``mayo-observe`` ->
   ``hermes_plugins.mayo_observe``). The main live path;
   ``import_module`` returns the current ``sys.modules`` entry, so a
   plugin reload is picked up.
2. The sibling ``mayo-observe/`` directory (repo ``plugins/`` or
   ``profiles/mayo/plugins/``) loaded as the synthetic package
   ``mayo_observe_bridge`` — the test/standalone path.
3. If both fail (mayo-observe not installed or disabled): lookup
   returns empty, recording is skipped, and the caller ledgers it
   (``lesson_lookup_unavailable`` / ``lesson_record_failed``). Task
   start/complete/abandon NEVER fail because of lessons.

The dependency is declared explicitly in plugin.yaml
(``requires_plugins: [{id: mayo-observe}]``) so Hermes loads
mayo-observe first and warns clearly if it is missing; at runtime the
bridge still probes via ``ctx.has_plugin("mayo-observe")``. This is
not a byte-identical copy like mayo_text.py: search/lessons/
session_inject are whole subsystems that OWN mayo-observe state (the
lessons DB; search reads state.db) — copying them into the executor
would duplicate the state owner (two LessonStores over one file, two
searches that can drift). The bridge loads ONE copy of the modules
(the sys.modules cache); a test pins that identity.

Two moments of use (deterministic, not the model):
- Pre-task (``Executor.start_task``): ``lookup`` + ``format_context``
  — a summary of relevant lessons and sessions is injected into the
  instruction ``mayo_task_start`` returns to the model.
- Post-task (``Executor.complete`` / ``Executor.abandon``):
  ``record`` — failures are recorded AUTOMATICALLY (outcome=failure,
  reviewed=1: the failure is its own evidence); successes are
  recorded with reviewed=0, pending human/agent review via
  ``audit_cli.py lessons`` or ``observe_session_lesson_list`` +
  ``mark_reviewed``.

Lessons are not audit evidence: they are agent notes that may be
corrected or deleted. The evidence chain stays the executor ledger
plus the mayo-observe audit log.
"""

from __future__ import annotations

import importlib
import re
import sys
import types
from pathlib import Path
from typing import Any

_BRIDGE_PKG = "mayo_observe_bridge"
_HERMES_PKG = "hermes_plugins.mayo_observe"

MAX_LESSON_CHARS = 1000
MAX_LOOKUP_LESSONS = 3
MAX_LOOKUP_SESSIONS = 3
MAX_CONTEXT_CHARS = 2000


def observe_dir() -> Path:
    """Direktori plugin mayo-observe saudara (repo maupun profil live)."""
    return Path(__file__).resolve().parent.parent / "mayo-observe"


def _load_hermes_pkg():
    """Modul F lewat nama paket resmi Hermes, atau None."""
    try:
        search_mod = importlib.import_module(f"{_HERMES_PKG}.search")
        lessons_mod = importlib.import_module(f"{_HERMES_PKG}.lessons")
        inject_mod = importlib.import_module(f"{_HERMES_PKG}.session_inject")
        return search_mod, lessons_mod, inject_mod
    except Exception:
        return None


def _load_sibling_pkg():
    """Modul F dari direktori saudara, sebagai paket sintetis."""
    try:
        odir = observe_dir()
        if not (odir / "search.py").is_file():
            return None
        if _BRIDGE_PKG not in sys.modules:
            pkg = types.ModuleType(_BRIDGE_PKG)
            pkg.__path__ = [str(odir)]
            pkg.__package__ = _BRIDGE_PKG
            sys.modules[_BRIDGE_PKG] = pkg
        search_mod = importlib.import_module(f"{_BRIDGE_PKG}.search")
        lessons_mod = importlib.import_module(f"{_BRIDGE_PKG}.lessons")
        inject_mod = importlib.import_module(f"{_BRIDGE_PKG}.session_inject")
        return search_mod, lessons_mod, inject_mod
    except Exception:
        return None


def load_observe():
    """(search, lessons, session_inject) from mayo-observe, or None.

    Order: the official Hermes package first, the sibling directory
    as fallback. Called per lookup/record (not once at import) so a
    plugin reload is picked up; ``import_module`` itself already uses
    the ``sys.modules`` cache, so the cost is only a dict lookup.
    """
    return _load_hermes_pkg() or _load_sibling_pkg()


def resolve_lessons_db() -> Path:
    """Path of observe's lessons.db (sanctioned plugin-data; fallback
    to the observe plugin's local data/ — mirror of
    ``engine._data_dir``)."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir("mayo-observe") / "mayo-observe-lessons.db"
    except Exception:
        return observe_dir() / "data" / "mayo-observe-lessons.db"


def _content_tokens(objective: str, inject_mod) -> list[str]:
    """Objective content words (F tokenisation: stopwords dropped,
    suffixes normalised). Naive fallback when the inject module is
    unavailable."""
    if inject_mod is not None:
        try:
            toks = inject_mod.query_tokens(objective or "")
            if toks:
                return toks
        except Exception:
            pass
    out: list[str] = []
    for tok in (objective or "").lower().split():
        tok = "".join(ch for ch in tok if ch.isalnum())
        if len(tok) >= 3 and tok not in out:
            out.append(tok)
    return out[:8]


def _fts_query(objective: str, inject_mod) -> str:
    if inject_mod is not None:
        try:
            q = inject_mod.fts_query(objective or "")
            if q:
                return q
        except Exception:
            pass
    return " ".join(f'"{t}"' for t in _content_tokens(objective, None))


_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)
# A lesson is relevant only when >= 2 objective content words appear
# as WHOLE TOKENS in its topic/text. One word is not enough (noise)
# and a substring does not count ("catatan" inside "dicatat" is a
# false positive — found by a live probe over the lessons.db: a
# lesson-schedule lesson got injected into a motorbike-service task
# only because of the word "dicatat").
MIN_LESSON_SCORE = 2


def _lesson_matches(tokens: list[str], row: dict) -> int:
    """How many objective tokens appear as WHOLE TOKENS (not
    substrings) in the lesson topic/text."""
    hay = ((row.get("topic") or "") + " " + (row.get("lesson") or "")).lower()
    hay_tokens = set(_TOKEN_RE.findall(hay))
    return sum(1 for t in tokens if len(t) >= 3 and t in hay_tokens)


def lookup(
    objective: str,
    session_id: str = "",
    *,
    profile: str = "mayo",
    lessons_db: str | Path | None = None,
    state_db: str | Path | None = None,
    observe_modules=None,
    limit_lessons: int = MAX_LOOKUP_LESSONS,
    limit_sessions: int = MAX_LOOKUP_SESSIONS,
) -> dict[str, Any]:
    """Find lessons + past sessions relevant to the objective.

    -> {"available": bool, "lessons": [...], "sessions": [...],
        "via": "fts5"|"like"|"title"|"", "note": "..."}.
    ``available=False`` = the F module could not load (fail-soft: the
    caller continues without lessons). An empty list with
    available=True = the lookup ran but nothing was relevant (not an
    error). ``observe_modules=False`` forces the "unavailable" path
    (for tests).
    """
    if observe_modules is False:
        return {
            "available": False,
            "lessons": [],
            "sessions": [],
            "via": "",
            "note": "mayo-observe unavailable — lookup skipped.",
        }
    mods = observe_modules if observe_modules is not None else load_observe()
    if mods is None:
        return {
            "available": False,
            "lessons": [],
            "sessions": [],
            "via": "",
            "note": "mayo-observe unavailable — lookup skipped.",
        }
    search_mod, lessons_mod, inject_mod = mods
    tokens = _content_tokens(objective, inject_mod)
    lessons: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    via = ""
    notes: list[str] = []

    # -- lessons (F store; read-only, do not create the file if absent) --
    ldb = Path(lessons_db) if lessons_db else resolve_lessons_db()
    try:
        if ldb.is_file():
            store = lessons_mod.LessonStore(ldb)
            try:
                # -12-13: filter in SQL, not after the
                # newest-50 window. Before, list(limit=50) read the 50
                # newest lessons whatever their status — 318 success-
                # unreviewed filled the window, so older reviewed
                # lessons were never looked up, and a mass review of
                # old lessons did not change injection. Now the window
                # holds only what may be injected: reviewed=1
                # (automatic failures + reviewed successes) and not
                # archived.
                try:
                    rows = store.list(reviewed=1, archived=0, limit=50)
                except TypeError:
                    rows = store.list(limit=50)
            finally:
                store.close()
            scored = []
            for r in rows:
                # (Lesson 378): an unreviewed success is an agent
                # claim / local evidence, NOT a verified lesson — do
                # not inject it into the next task (314 live
                # successes, 0 reviewed, all joined the lookup).
                # Automatic failures with reviewed=1 still enter; a
                # success enters only after independent review
                # (audit_cli).
                if (r.get("outcome") or "") == "success" and not r.get("reviewed"):
                    continue
                if r.get("archived"):
                    continue
                score = _lesson_matches(tokens, r)
                if score >= MIN_LESSON_SCORE:
                    scored.append((score, r.get("ts") or 0, r))
            scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
            for _s, _ts, r in scored[:limit_lessons]:
                lessons.append(
                    {
                        "id": r["id"],
                        "topic": r.get("topic") or "",
                        "lesson": r.get("lesson") or "",
                        "outcome": r.get("outcome") or "",
                        "session_id": r.get("session_id") or "",
                    }
                )
        else:
            notes.append("lessons.db does not exist yet — no lessons yet.")
    except Exception as exc:  # lookup fails soft
        notes.append(f"reading lessons failed: {type(exc).__name__}")

    # -- past sessions (FTS5 + LIKE + title, read-only, F engine) ------
    try:
        db = Path(state_db) if state_db else search_mod.resolve_state_db(profile)
        if not db.is_file():
            notes.append(f"state.db for profile '{profile}' not found.")
        else:
            fts_q = _fts_query(objective, inject_mod)
            found = search_mod.find(
                db, fts_q, limit=limit_sessions + 3, recent_first=True
            )
            if not (found.get("results") or []):
                # Backoff (mirror of session_inject.build_session_context):
                # a long objective makes the AND over all topic groups
                # hit no message at all. Retry with only the first two
                # topic groups — still a 2-word topic, not one common
                # word.
                groups = fts_q.split(" ")
                if len(groups) > 2:
                    found = search_mod.find(
                        db,
                        " ".join(groups[:2]),
                        limit=limit_sessions + 3,
                        recent_first=True,
                    )
            via = found.get("via") or ""
            seen: set[str] = set()
            for r in found.get("results") or []:
                sid = str(r.get("session_id") or "")
                if not sid or sid == (session_id or "") or sid in seen:
                    continue
                seen.add(sid)
                sessions.append(
                    {
                        "session_id": sid,
                        "title": r.get("title") or "",
                        "when_wib": r.get("when_wib") or "",
                        "snippet": (r.get("snippet") or "")[:300],
                        "via": via,
                    }
                )
                if len(sessions) >= limit_sessions:
                    break
    except Exception as exc:  # lookup fails soft
        notes.append(f"session search failed: {type(exc).__name__}")

    return {
        "available": True,
        "lessons": lessons,
        "sessions": sessions,
        "via": via,
        "note": "; ".join(notes),
    }


def format_context(result: dict[str, Any]) -> str | None:
    """Injection block for the ``mayo_task_start`` instruction (None
    when no lesson/session is relevant). Concise + labelled so the
    model can name its source in the answer."""
    if not result.get("available"):
        return None
    lines: list[str] = []
    for les in result.get("lessons") or []:
        out = f" [{les.get('outcome') or 'note'}]" if les.get("outcome") else ""
        lines.append(
            f"- LESSON{out} (topic: {les.get('topic') or '-'}; "
            f"session {str(les.get('session_id') or '')[:12]}): "
            f"{les.get('lesson') or ''}"
        )
    for ses in result.get("sessions") or []:
        title = (ses.get("title") or "").strip() or "untitled"
        when = (ses.get("when_wib") or "").strip()
        lines.append(f"- PAST SESSION [{title} | {when}]: {ses.get('snippet') or ''}")
    if not lines:
        return None
    head = (
        "[mayo-executor] Lessons from relevant past tasks/sessions "
        "(deterministic, from mayo-observe — NOT model memory):"
    )
    tail = (
        "Use the lessons above: avoid patterns that failed before, and "
        "if a lesson conflicts with your plan, say so "
        "before continuing."
    )
    text = "\n".join([head, *lines, tail])
    return text[:MAX_CONTEXT_CHARS] if len(text) > MAX_CONTEXT_CHARS else text


def _topic_for(objective: str, inject_mod) -> str:
    toks = _content_tokens(objective, inject_mod)
    if toks:
        return " ".join(toks[:4])[:120]
    words = (objective or "").split()
    return " ".join(words[:5])[:120]


def _truncate(text: str, limit: int = MAX_LESSON_CHARS - 10) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def record(
    task: dict,
    outcome: str,
    detail: str = "",
    *,
    phases: list | None = None,
    evidence: str = "",
    lessons_db: str | Path | None = None,
    observe_modules=None,
) -> dict[str, Any]:
    """Record one lesson from a task outcome into the F store (the
    lesson bridge).

    outcome "failure" -> automatic (reviewed=1). outcome "success" ->
    reviewed=0 (awaiting review). Dedup: a lesson with identical text
    for the same session is not stored twice (a double-called
    complete/abandon, or a re-record).
    -> {"ok": True, "id": n} | {"ok": True, "dedup": True} |
       {"ok": False, "error": "..."} (fail-soft: the caller records
    it in the ledger and continues).
    """
    if outcome not in ("success", "failure"):
        return {"ok": False, "error": f"unknown outcome: {outcome!r}"}
    if observe_modules is False:
        return {
            "ok": False,
            "error": "mayo-observe unavailable — lesson not recorded.",
        }
    mods = observe_modules if observe_modules is not None else load_observe()
    if mods is None:
        return {
            "ok": False,
            "error": "mayo-observe unavailable — lesson not recorded.",
        }
    _search_mod, lessons_mod, inject_mod = mods
    objective = (task.get("objective") or "").strip()
    session_id = (task.get("session_id") or "").strip()
    if not session_id:
        return {
            "ok": False,
            "error": "task without session_id — a lesson needs a session link.",
        }
    if outcome == "failure":
        terminal = task.get("terminal_state") or "partial_execution"
        text = (
            f"Task failed/stopped ({terminal}): {objective}. "
            f"Cause: {(detail or '').strip() or 'not recorded'}. "
            f"Avoid repeating the same cause without changing "
            f"the approach."
        )
        reviewed = 1
    else:
        done_phases = [
            p.get("name") for p in (phases or []) if p.get("status") == "done"
        ]
        how = ""
        if done_phases:
            how += "Phases that succeeded: " + ", ".join(done_phases) + ". "
        if (evidence or "").strip():
            how += "Evidence: " + (evidence or "").strip()[:200]
        text = (
            f"Task succeeded: {objective}. "
            f"{how or 'No phase/evidence summary recorded.'}"
        )
        reviewed = 0
    text = _truncate(text)
    topic = _topic_for(objective, inject_mod)
    ldb = Path(lessons_db) if lessons_db else resolve_lessons_db()
    try:
        store = lessons_mod.LessonStore(ldb)
        try:
            for r in store.list(session_id=session_id, limit=50):
                if (r.get("lesson") or "").strip().casefold() == text.casefold():
                    return {
                        "ok": True,
                        "dedup": True,
                        "note": "an identical lesson is already recorded.",
                    }
            row = store.save(
                session_id=session_id,
                lesson=text,
                topic=topic,
                profile="mayo",
                outcome=outcome,
                reviewed=reviewed,
            )
            return {
                "ok": True,
                "id": row["id"],
                "outcome": outcome,
                "reviewed": reviewed,
                "topic": topic,
            }
        finally:
            store.close()
    except Exception as exc:  # record fails soft
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
