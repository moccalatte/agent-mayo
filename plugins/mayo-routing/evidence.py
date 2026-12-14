"""Session-evidence collection for the curator, read-only over sources.

Evidence sources, all read-only:
1. The observe ledger (``plugin-data/mayo-observe/mayo-observe.db``,
   table ``decisions``): tool name, decision, timestamp, session id.
   Argument values are never read; they are redacted at the source.
2. The profile ``state.db`` (tables ``messages`` / ``sessions``):
   user/assistant message text and tool names per message, opened
   with ``mode=ro`` plus ``PRAGMA query_only=ON`` and never written.
3. The profile skills directory: a SKILL.md inventory with
   frontmatter.

Honest note on evidence that does not exist: the host records no
skill-load table or log anywhere, so skill usage is inferred from the
families of tools called (``TOOL_FAMILY_SKILL`` in curator.py) and
user-prompt keywords, never measured directly. The curator works from
those real patterns, not invented ones; when evidence is thin, few
candidates result and that is reported as-is.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

try:  # as a package module (Hermes plugin): relative import
    from .curator import parse_frontmatter
except ImportError:  # as a flat module (cli.py / tests): top-level import
    from curator import parse_frontmatter

_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# Session sources hidden by the built-in tool (session-search parity).
_HIDDEN_SOURCES = ("kanban", "subagent", "tool")


class EvidenceError(Exception):
    pass


def _derive_profile_name(explicit: str | None = None) -> str:
    """Active profile: explicit > MAYO_PROFILE/HERMES_PROFILE env >
    this file's layout (.../profiles/<p>/plugins/mayo-routing/) >
    legacy default "mayo" for a bare repo checkout. An installed
    plugin always resolves from its own layout, so profile "work"
    reads work's state/ledger, never mayo's."""
    import os

    for cand in (
        explicit or "",
        os.environ.get("MAYO_PROFILE", ""),
        os.environ.get("HERMES_PROFILE", ""),
    ):
        name = str(cand).strip()
        if name and "/" not in name and name not in (".", ".."):
            return name
    here = Path(__file__).resolve()
    if (
        len(here.parts) >= 5
        and here.parts[-2] == "mayo-routing"
        and here.parts[-3] == "plugins"
        and here.parts[-5] == "profiles"
    ):
        return here.parts[-4]
    return "mayo"


def default_paths(
    home: str | Path | None = None, profile: str | None = None
) -> dict[str, Path]:
    """Canonical active-profile paths under the operator home directory."""
    base = Path(home) if home is not None else Path.home()
    profile = base / ".hermes" / "profiles" / _derive_profile_name(profile)
    return {
        "profile": profile,
        "state_db": profile / "state.db",
        "ledger_db": profile / "plugin-data" / "mayo-observe" / "mayo-observe.db",
        "skills_dir": profile / "skills",
        "data_dir": profile / "plugin-data" / "mayo-routing",
        "scripts_dir": profile / "scripts",
    }


def resolve_state_db(
    profile: str | None = None, home: str | Path | None = None
) -> Path:
    prof = _derive_profile_name(profile)
    if not _PROFILE_RE.match(prof):
        raise EvidenceError(f"invalid profile name: {prof!r}")
    base = Path(home) if home is not None else Path.home()
    db = base / ".hermes" / "profiles" / prof / "state.db"
    if not db.is_file():
        raise EvidenceError(f"state.db for profile '{prof}' not found")
    return db


def _open_ro(db_path: str | Path) -> sqlite3.Connection:
    try:
        con = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=5.0, check_same_thread=False
        )
        con.execute("PRAGMA query_only=ON")
        return con
    except sqlite3.Error as exc:
        raise EvidenceError(f"DB cannot be opened read-only: {exc}") from exc


def collect_ledger(ledger_db: str | Path) -> list[tuple[str, str, int]]:
    """(tool, decision, n) from the mayo-observe ledger. Fail-soft:
    missing/corrupt DB -> empty list (no exception to the cron
    caller)."""
    path = Path(ledger_db)
    if not path.is_file():
        return []
    try:
        con = _open_ro(path)
        try:
            return [
                (t, d, n)
                for t, d, n in con.execute(
                    "SELECT tool, decision, count(*) FROM decisions "
                    "GROUP BY tool, decision ORDER BY 3 DESC"
                )
            ]
        finally:
            con.close()
    except (sqlite3.Error, EvidenceError):
        return []


def collect_ledger_rows(ledger_db: str | Path) -> list[tuple[float, str, str, str]]:
    """Raw rows (ts, session_id, tool, decision) to store in the
    curator evidence store. No argument values — the source does not
    store argument values at all."""
    path = Path(ledger_db)
    if not path.is_file():
        return []
    try:
        con = _open_ro(path)
        try:
            return [
                (float(ts), sid, tool, dec)
                for ts, sid, tool, dec in con.execute(
                    "SELECT ts, session_id, tool, decision FROM decisions ORDER BY id"
                )
            ]
        finally:
            con.close()
    except (sqlite3.Error, EvidenceError):
        return []


def collect_sessions(state_db: str | Path) -> dict[str, Any]:
    """Session summary: (session_id, user text) list + per-session
    aggregates. Tool/kanban/subagent messages are excluded
    (session-search parity); text is cut at 2000 chars per
    message."""
    path = Path(state_db)
    if not path.is_file():
        raise EvidenceError(f"state.db not found: {path}")
    con = _open_ro(path)
    try:
        sessions: dict[str, dict[str, Any]] = {}
        for sid, role, content, tool_name, ts in con.execute(
            "SELECT m.session_id, m.role, m.content, m.tool_name, m.timestamp "
            "FROM messages m JOIN sessions s ON s.id = m.session_id "
            "WHERE s.source NOT IN ('kanban','subagent','tool') "
            "ORDER BY m.id"
        ):
            slot = sessions.setdefault(
                sid,
                {
                    "n_user": 0,
                    "n_tool": 0,
                    "first_ts": ts,
                    "last_ts": ts,
                    "user_texts": [],
                    "tools": [],
                },
            )
            slot["last_ts"] = ts
            if role == "user":
                slot["n_user"] += 1
                if content:
                    slot["user_texts"].append(content[:2000])
            elif role == "tool":
                slot["n_tool"] += 1
                if tool_name:
                    slot["tools"].append(tool_name)
        user_prompts = [
            (sid, t) for sid, s in sessions.items() for t in s["user_texts"]
        ]
        return {
            "sessions": sessions,
            "user_prompts": user_prompts,
            "n_sessions": len(sessions),
            "n_user_msgs": sum(s["n_user"] for s in sessions.values()),
            "n_tool_msgs": sum(s["n_tool"] for s in sessions.values()),
        }
    finally:
        con.close()


def inventory_skills(skills_dir: str | Path) -> list[dict[str, Any]]:
    """SKILL.md inventory of the profile skills directory.
    Provenance:
    - managed: mayo-* names in profile skills (guarded apply OK).
    - plugin-bundled: mayo-* living inside a plugin directory
      (e.g. mayo-executor) — observed, never applied (upstream
      provenance-gate parity: plugin-provided is skipped).
    - external: not mayo-* (official/hub/other) — skipped entirely.
    Skills inside plugins are not read here; that mapping is
    recorded in ``plugin_bundled`` by the caller when needed."""
    out: list[dict[str, Any]] = []
    base = Path(skills_dir)
    if not base.is_dir():
        return out
    for skill_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.is_file():
            continue
        name = skill_dir.name
        provenance = "managed" if name.startswith("mayo-") else "external"
        text = skill_file.read_text(encoding="utf-8", errors="replace")
        fm, _body, fm_errors = parse_frontmatter(text)
        out.append(
            {
                "name": name,
                "path": str(skill_file),
                "provenance": provenance,
                "frontmatter": fm,
                "frontmatter_errors": fm_errors,
                "chars": len(text),
                "description": str(fm.get("description", ""))[:200],
                "tags": fm.get("tags", []) if isinstance(fm.get("tags"), list) else [],
            }
        )
    return out


def read_skill_text(skills_dir: str | Path, name: str) -> str | None:
    path = Path(skills_dir) / name / "SKILL.md"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")
