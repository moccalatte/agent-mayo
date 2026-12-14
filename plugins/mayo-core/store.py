"""mayo-core's own state: JSON/JSONL files, never the host state.db.

State lives in the official plugin data directory
(``<hermes home>/plugin-data/mayo-core/`` via the plugin_storage
helper), with a plugin-local fallback. Session ids are sanitised
against path traversal, writes are atomic, reads are fail-soft.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PLUGIN_NAME = "mayo-core"
STATE_VERSION = 1
MAX_TASK_CHARS = 500
MAX_LESSONS_CHARS = 1000
MAX_HISTORY_LINES = 500

# Session work files (file continuity): list of ABSOLUTE paths of
# files this session wrote (recorded by the post_tool_call hook from
# successful write_file calls). Max 10, each path max 500 characters —
# enough for vault/workspace paths; anything longer is cut on read
# (not silently rejected on write: note_work_file rejects over-long
# paths). Only absolute paths are recorded — relative paths are
# ambiguous across sessions (CWD may differ) and cannot be resumed.
MAX_WORK_FILES = 10
MAX_WORK_FILE_CHARS = 500

_SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def data_dir(plugin_dir: str | Path) -> Path:
    """Official plugin data dir; falls back to ``<plugin>/data/``."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir(PLUGIN_NAME)
    except Exception:
        fallback = Path(plugin_dir) / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def sanitize_session_id(session_id: str) -> str:
    """Validate ``session_id`` for use as a file name.

    ``""`` -> ``""`` (in-memory-only mode). Otherwise it must match
    the safe pattern; if not, ``ValueError``.
    """
    sid = (session_id or "").strip()
    if not sid:
        return ""
    if not _SESSION_RE.fullmatch(sid):
        raise ValueError(
            f"session_id unsafe as a file name: {sid!r} "
            "(allowed: letters/digits/_/./-, max 128 characters)"
        )
    return sid


def clean_work_files(value: Any) -> list[str]:
    """Clean a raw work-file list -> valid list[str].

    Rules: must be a list; each entry a non-empty str, absolute path,
    <= ``MAX_WORK_FILE_CHARS``; dedup preserving order; max
    ``MAX_WORK_FILES`` (tail excess dropped — the oldest go first
    when the list is built by appending). Dirty value -> [] / dirty
    entries skipped silently (fail-soft: old/broken state must not
    kill resume).
    """
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        path = item.strip()
        if not path or len(path) > MAX_WORK_FILE_CHARS:
            continue
        if not Path(path).is_absolute():
            continue
        if path in out:
            continue
        out.append(path)
        if len(out) >= MAX_WORK_FILES:
            break
    return out


def fresh_state(session_id: str) -> dict[str, Any]:
    """Fresh state (IDLE, no task, not waiting)."""
    return {
        "version": STATE_VERSION,
        "session_id": session_id,
        "phase": "IDLE",
        "task": "",
        "lessons": "",
        "waiting_for_user": False,
        "updated_at": time.time(),
        "transitions": 0,
        #  this session's work files (absolute paths, max 10) —
        # carried by resume into the new session so session B
        # continues the SAME files.
        "work_files": [],
        # Deferred S3: hold message not yet delivered to the agent
        # ("" = none) + count of holds ever issued this session.
        "s3_hold_pending": "",
        "s3_holds": 0,
        #  persistent post-resume flag — resume source session_id
        # ("" = not post-resume). The only resume-window guard
        # marker; the transition-log marker was REMOVED as a guard
        # source (deleted/broken log = guard silently dead).
        "resumed_from": "",
        #  post-read (bypass) hint not yet delivered to the agent
        # (None = none) — dict {source_session_id, task, path}.
        "bypass_hint_pending": None,
    }


def _state_path(base: Path, session_id: str) -> Path:
    return base / "state" / f"{session_id}.json"


def _log_path(base: Path, session_id: str) -> Path:
    return base / "transitions" / f"{session_id}.jsonl"


def load_state(base: Path, session_id: str) -> dict[str, Any]:
    """Read session state; missing/broken -> fresh state (fail-soft).

    Broken state is still logged (warning) and NOT deleted.
    """
    path = _state_path(base, session_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh_state(session_id)
    except (OSError, ValueError) as exc:
        logger.warning("[mayo-core] broken state, using fresh: %s: %s", path, exc)
        return fresh_state(session_id)
    if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
        logger.warning("[mayo-core] unknown state version, fresh: %s", path)
        return fresh_state(session_id)
    state = fresh_state(session_id)
    phase = raw.get("phase")
    if isinstance(phase, str) and phase in (
        "IDLE",
        "COLLECT",
        "PLAN",
        "EXECUTE",
        "VERIFY",
        "REPORT",
    ):
        state["phase"] = phase
    task = raw.get("task")
    if isinstance(task, str):
        state["task"] = task[:MAX_TASK_CHARS]
    lessons = raw.get("lessons")
    if isinstance(lessons, str):
        state["lessons"] = lessons[:MAX_LESSONS_CHARS]
    #  old state (no field) reads as False — fail-safe: an IDLE
    # session + task from before the fix is NOT resurrected as
    # waiting (counted as done, not resumable).
    if isinstance(raw.get("waiting_for_user"), bool):
        state["waiting_for_user"] = raw["waiting_for_user"]
    #  old state (no field) reads as "" — fail-safe: a pre-fix
    # session that was resumed and has not moved phase loses the
    # log guard (honest limit, see REPORT); non-str values also
    # become "" (no crash).
    if isinstance(raw.get("resumed_from"), str):
        state["resumed_from"] = raw["resumed_from"]
    if isinstance(raw.get("transitions"), int):
        state["transitions"] = max(0, raw["transitions"])
    #  work files — old state (no field) reads as [] (fail-safe:
    # pre-fix sessions carry no files; their resume behaves as
    # before).
    state["work_files"] = clean_work_files(raw.get("work_files"))
    if isinstance(raw.get("updated_at"), (int, float)):
        state["updated_at"] = raw["updated_at"]
    hold = raw.get("s3_hold_pending")
    if isinstance(hold, str):
        state["s3_hold_pending"] = hold
    if isinstance(raw.get("s3_holds"), int):
        state["s3_holds"] = max(0, raw["s3_holds"])
    #  post-read bypass hint — old state (no field) reads as None
    # (no hint); an ownerless dict is dropped in take_bypass_hint,
    # not here.
    hint = raw.get("bypass_hint_pending")
    if isinstance(hint, dict):
        state["bypass_hint_pending"] = {
            "source_session_id": str(hint.get("source_session_id", "") or ""),
            "task": str(hint.get("task", "") or ""),
            "path": str(hint.get("path", "") or ""),
        }
    return state


def list_states(base: Path) -> list[tuple[str, dict[str, Any]]]:
    """All session states under ``base`` (fail-soft: no dir -> []).

    Used by cross-session resume: the only candidate source is the
    plugin's own state files — no separate index. Broken files are
    skipped silently here (``load_state`` is already fail-soft;
    broken state = fresh IDLE = not a candidate).
    """
    out: list[tuple[str, dict[str, Any]]] = []
    state_dir = base / "state"
    try:
        files = sorted(state_dir.glob("*.json"))
    except OSError:
        return []
    for path in files:
        session_id = path.name[: -len(".json")]
        if not _SESSION_RE.fullmatch(session_id):
            continue
        out.append((session_id, load_state(base, session_id)))
    return out


def save_state(base: Path, session_id: str, state: dict[str, Any]) -> None:
    """Write state atomically (tmp + replace). Raises OSError on failure."""
    path = _state_path(base, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    os.replace(tmp, path)


def append_transition(
    base: Path,
    session_id: str,
    frm: str,
    to: str,
    event: str,
    reason: str = "",
) -> None:
    """Append one row to the transition log (append-only)."""
    path = _log_path(base, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": time.time(),
        "from": frm,
        "to": to,
        "event": event,
        "reason": reason or "",
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def append_s3_hold(base: Path, session_id: str, phase: str, claim: str) -> None:
    """Append one row to the S3 hold audit (append-only).

    A trail the maintainer can read live: when the transform issued
    a hold (phase + the claim phrase removed). Not audit evidence
    (that is mayo-observe's job); this is the hold trail for
    ``core_status`` + live verification.
    """
    path = base / "s3_holds" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": time.time(),
        "phase": phase,
        "claim": (claim or "")[:200],
        "action": "hold",
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def read_history(base: Path, session_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """Last N transitions (at most ``MAX_HISTORY_LINES`` read).

    Missing/broken file -> [] (fail-soft).
    """
    path = _log_path(base, session_id)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    rows: list[dict[str, Any]] = []
    for line in lines[-MAX_HISTORY_LINES:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    if limit > 0:
        return rows[-limit:]
    return rows
