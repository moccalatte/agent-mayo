"""Durable state for mayo-executor — the plugin's OWN SQLite database.

Location (sanctioned by Hermes docs, ``plugins/plugin_storage.py``):
``<hermes home>/plugin-data/mayo-executor/mayo-executor.db`` — NOT the
plugin install directory (``hermes plugins update``/``remove`` deletes
that) and NEVER Hermes ``state.db``. Falls back to
``Path(__file__).parent / "data" / "mayo-executor.db"`` only when the
sanctioned helper cannot be imported (e.g. an old Hermes).

Schema
------
tasks one row per task: objective, status, terminal state, contract,
           gates path, stale/breaker counters, request_id (UNIQUE dedup).
           ``gates_json``: canonical JSON of the ORIGINAL gates at
           start; complete refuses if an original gate was changed,
           removed, or weakened.
phases task graph leaves: one row per phase, status + evidence refs.
checkpoints per-phase progress records (progress log, not rules).
ledger append-only, hash-chained audit log. Compliance is judged from
           this log and the task rows — never from what the agent says.
handoffs handoff rows: pending until explicitly acked.
retries per-(task, tool, args-signature) consecutive-failure counters
           feeding the circuit breaker.
evidence tool-call evidence events per session (receipt-gate input).

Rules are not state: the skill/protocol text lives in the skill
file; only *where the run stopped* lives here. One commit/row per
logical step; state is written before the next step starts.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
import contextlib
import re as _re


def normalize_objective(objective):
    """Exact dedup key: token order kept, punctuation dropped,
    whitespace collapsed, casefold. -12-13: measuring 678 tasks
    showed fuzzy adoption = 81-84% false-merge at every threshold;
    the only safe widening from exact is punctuation normalisation
    (yield +2/678). Order must NOT be dropped: "naik kereta, bukan
    pesawat" vs "naik pesawat, bukan kereta" (train not plane vs
    plane not train) have identical token sets, opposite meanings."""
    text = _re.sub(r"[^\w\s]", " ", (objective or "").casefold())
    return " ".join(text.split())


PLUGIN_NAME = "mayo-executor"
DB_FILENAME = "mayo-executor.db"

# Smart auto-approve (executor 0.1.26, owner mandate 2026-12-14):
# a pending grant request is a question to a human, not a permanent
# queue entry. Requests older than this expire automatically
# (status='expired', bookkeeping only — expiry NEVER grants the
# call), and an identical pending request is de-duplicated instead
# of stacking. Mirrors mayo-observe policy.json
# auto_approve.grant_request_ttl_seconds; overridable per Store.
GRANT_REQUEST_TTL_SECONDS = 7 * 24 * 3600

TERMINAL_STATES = (
    "verified_completion",
    # /2: closed recorded done WITHOUT a passing independent
    # postcheck (reconciliation / prose claim) — not verified.
    "reconciled_completion",
    "controlled_stop",
    "partial_execution",
    "unknown_state",
)

TASK_STATUSES = (
    "active",
    "paused",
    "blocked",
    "done",
    "abandoned",
)

# Batch D (C3): "done" is not one thing. Every status surface carries
# this label so a reader never has to guess whether a closed task was
# independently verified. verified_completion labels from before the
# postcheck gate landed (2026-12-12) were granted under the looser
# default-true gate (318/331 measured); history is NOT rewritten, the
# annotation travels with the label instead.
VERIFIED_POSTCHECK_ERA_START = 1797033600.0  # 2026-12-12T00:00:00Z

_COMPLETION_LABELS = {
    "verified_completion": "done_verified",
    "reconciled_completion": "done_reconciled",
    "partial_execution": "done_partial",
    "controlled_stop": "done_stopped",
    "unknown_state": "done_unknown",
}


def completion_label(task: dict) -> dict:
    """Explicit completion label for a task row (C3).

    Returns {completion_label, verified, completion_note}. Open tasks
    get label "open" and verified=False. done_reconciled means closed
    WITHOUT an independent postcheck — recorded done, not verified.
    """
    status = (task or {}).get("status") or ""
    terminal = (task or {}).get("terminal_state") or ""
    if status != "done" and terminal not in _COMPLETION_LABELS:
        return {
            "completion_label": "open" if status in TASK_STATUSES[:3] else status,
            "verified": False,
            "completion_note": "task is not closed",
        }
    label = _COMPLETION_LABELS.get(terminal, "done_unlabelled")
    verified = terminal == "verified_completion"
    if verified:
        updated = float((task or {}).get("updated_at") or 0)
        if updated and updated < VERIFIED_POSTCHECK_ERA_START:
            note = (
                "verified under the pre-2026-12-12 looser gate"
                " (default-true); label kept, history not rewritten —"
                " treat as weaker evidence than a postcheck verified"
            )
        else:
            note = "closed with an independent postcheck (verified)"
    elif label == "done_reconciled":
        note = (
            "closed WITHOUT independent verification (reconciled):"
            " the claim was recorded, not proven — check the result"
            " yourself before relying on it"
        )
    else:
        note = f"closed as {terminal or status}; not a verified completion"
    return {"completion_label": label, "verified": verified, "completion_note": note}


# Batch D (C9): open-task triage. Only STRONG test-residue markers
# count as auto-archive candidates, and only when stale; anything
# ambiguous stays for a human. Measured live 2026-12-14: 104 open,
# 71 untouched >7 d, but only a handful carry explicit test markers —
# the rest may be real work and must not be bulk-deleted.
TEST_RESIDUE_MARKERS = (
    "stand-in",
    "stand in",
    "smoke test",
    "probe task",
    "test task",
    "dummy task",
    "fixture task",
    "[test]",
    "(test)",
)


def classify_open_task(task: dict, now: float, stale_days: float = 7.0) -> str:
    """'test_residue_candidate' | 'stale_open' | 'open' for triage."""
    age_days = (now - float(task.get("updated_at") or now)) / 86400
    objective = (task.get("objective") or "").casefold()
    if age_days > stale_days and any(m in objective for m in TEST_RESIDUE_MARKERS):
        return "test_residue_candidate"
    if age_days > stale_days:
        return "stale_open"
    return "open"


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    request_id TEXT UNIQUE,
    objective TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    terminal_state TEXT,
    contract_json TEXT NOT NULL DEFAULT '{}',
    gates_path TEXT NOT NULL DEFAULT '',
    gates_json TEXT NOT NULL DEFAULT '',
    goal_backend TEXT NOT NULL DEFAULT '',
    stale_count INTEGER NOT NULL DEFAULT 0,
    last_evidence_at REAL NOT NULL DEFAULT 0,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    last_watchdog_at REAL NOT NULL DEFAULT 0,
    last_watchdog_evidence INTEGER NOT NULL DEFAULT 0,
    escalation TEXT NOT NULL DEFAULT 'none',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS phases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    evidence TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    UNIQUE(task_id, name)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    phase TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    f3_override INTEGER NOT NULL DEFAULT 0,
    prev_hash TEXT NOT NULL DEFAULT '',
    hash TEXT NOT NULL DEFAULT '',
    plugin_version TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    to_profile TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    acked_at REAL
);
CREATE TABLE IF NOT EXISTS retries (
    task_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_sig TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL,
    breaker_tripped INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, tool, args_sig)
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS confirm_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    token_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    UNIQUE(task_id, token_hash)
);
CREATE TABLE IF NOT EXISTS completed_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    completed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blocked_calls (
    session_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_sig TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    first_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    PRIMARY KEY (session_id, tool, args_sig)
);
CREATE TABLE IF NOT EXISTS grant_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    args_sig TEXT NOT NULL DEFAULT '',
    args_hash TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_ledger_task ON ledger(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_evidence_session ON evidence(session_id, ts);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""


def data_dir() -> Path:
    """Sanctioned plugin-data dir; fallback to plugin-local data/."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir(PLUGIN_NAME)
    except Exception:
        fallback = Path(__file__).parent / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def task_dir(task_id: str) -> Path:
    """Per-task directory (GATES.md + evidence) under the plugin-data root."""
    d = data_dir() / "tasks" / task_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def connect(db_path=None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else data_dir() / DB_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # One-time migration (pre-0.1.2): gates_json column for old tasks.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
    if "gates_json" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN gates_json TEXT NOT NULL DEFAULT ''")
    _cols = [r[1] for r in conn.execute("PRAGMA table_info(ledger)")]
    if "plugin_version" not in _cols:
        # item 10: every ledger decision records the plugin
        # version in force. Old rows keep '' and verify with the old
        # payload (no version segment) — the chain stays valid.
        conn.execute(
            "ALTER TABLE ledger ADD COLUMN plugin_version TEXT NOT NULL DEFAULT ''"
        )
    _cp_cols = [r[1] for r in conn.execute("PRAGMA table_info(checkpoints)")]
    if "evidence_sha256" not in _cp_cols:
        # sha256 of the evidence file content when the checkpoint was
        # recorded, when the evidence is an existing file path — used
        # by cross-task evidence-copy detection
        # (build_evidence_context).
        conn.execute(
            "ALTER TABLE checkpoints ADD COLUMN"
            " evidence_sha256 TEXT NOT NULL DEFAULT ''"
        )
    conn.commit()
    return conn


def _hash_entry(
    prev_hash: str,
    seq: int,
    ts: float,
    kind: str,
    detail: str,
    plugin_version: str = "",
) -> str:
    payload = f"{prev_hash}|{seq}|{ts:.6f}|{kind}|{detail}"
    if plugin_version:
        payload += f"|{plugin_version}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Store:
    """All durable-state access. One instance per process; short-lived
    connections are also fine (WAL). Every mutating method commits."""

    def __init__(self, db_path=None, grant_request_ttl_seconds=None):
        self.grant_request_ttl_seconds = (
            GRANT_REQUEST_TTL_SECONDS
            if grant_request_ttl_seconds is None
            else int(grant_request_ttl_seconds)
        )
        self.conn = connect(db_path)
        self.db_path = str(Path(db_path) if db_path else data_dir() / DB_FILENAME)

    def close(self):
        with contextlib.suppress(Exception):
            self.conn.close()

    # -- ledger (append-only, hash-chained) ------------------------------
    def ledger_append(
        self,
        kind,
        detail="",
        task_id="",
        session_id="",
        f3_override=False,
        plugin_version="",
    ):
        now = time.time()
        row = self.conn.execute(
            "SELECT seq, hash FROM ledger ORDER BY id DESC LIMIT 1"
        ).fetchone()
        prev_hash = row["hash"] if row else "0" * 64
        seq = (row["seq"] + 1) if row else 1
        ver = (plugin_version or "").strip()
        h = _hash_entry(prev_hash, seq, now, kind, detail, ver)
        self.conn.execute(
            "INSERT INTO ledger (task_id, session_id, seq, ts, kind, detail,"
            " f3_override, prev_hash, hash, plugin_version)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                session_id,
                seq,
                now,
                kind,
                detail,
                1 if f3_override else 0,
                prev_hash,
                h,
                ver,
            ),
        )
        self.conn.commit()
        return seq

    def ledger_tail(self, task_id="", limit=20):
        if task_id:
            rows = self.conn.execute(
                "SELECT seq, ts, kind, detail, f3_override, plugin_version"
                " FROM ledger WHERE task_id=? ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT task_id, seq, ts, kind, detail, f3_override,"
                " plugin_version FROM ledger ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def ledger_verify(self):
        """Recompute the hash chain. Returns (ok, checked, first_bad_seq)."""
        rows = self.conn.execute(
            "SELECT seq, ts, kind, detail, prev_hash, hash, plugin_version"
            " FROM ledger ORDER BY id ASC"
        ).fetchall()
        prev = "0" * 64
        for i, r in enumerate(rows):
            expect = _hash_entry(
                prev,
                r["seq"],
                r["ts"],
                r["kind"],
                r["detail"],
                r["plugin_version"] or "",
            )
            if r["prev_hash"] != prev or r["hash"] != expect:
                return False, i, r["seq"]
            prev = r["hash"]
        return True, len(rows), None

    def task_driver_sessions(self, task_id):
        """Sessions whose built-in goal has driven this task (D-).
        Derived from the ledger alone (no schema change):

        - ``old_session`` from each ``ownership_transferred`` row
          (token transfer + resume adoption): the old session's goal
          was paused at transfer, so that goal belongs to this work
          and must be marked done when the task completes.
        - ``session_id`` of a ``task_resumed`` row whose detail holds
          ``goal_backend=set``: ``resume_task`` set a NEW goal for
          this task in the receiving session after transfer.
        - the session named by ``goal_set=<id>`` in an
          ``ownership_transferred`` detail: resume adoption set a new
          goal in the receiving session for a PAUSED task (the
          ``resume_task`` precedent); for an ACTIVE task,
          ``goal_set=<caller>`` declares the caller's goal — already
          existing from its user message — as a second driver (D-),
          so ``complete`` marks done both the source goal AND the
          caller's goal.

        Pre- rows carry a 24-character TRUNCATED ``old_session`` (old
        detail) — that id addresses no session, so ``GoalManager`` on
        it fails soft ("no goal to mark done"); harmless, only
        unrecoverable (a documented limit). Returns a sorted list
        (deterministic). Empty = the task was never transferred and
        never got a new goal at resume — ``complete`` then uses the
        old behaviour (the task session's own goal).
        """
        sessions = set()
        rows = self.conn.execute(
            "SELECT kind, detail, session_id FROM ledger WHERE task_id=? ORDER BY id",
            (task_id,),
        ).fetchall()
        for r in rows:
            detail = r["detail"] or ""
            if r["kind"] == "ownership_transferred":
                for token in detail.split():
                    if token.startswith("old_session="):
                        sessions.add(token[len("old_session=") :])
                    elif token.startswith("goal_set="):
                        sessions.add(token[len("goal_set=") :])
            if (
                r["kind"] == "task_resumed"
                and "goal_backend=set" in detail
                and r["session_id"]
            ):
                sessions.add(r["session_id"])
        return sorted(s for s in sessions if s)

    # -- tasks ------------------------------------------------------------
    def create_task(
        self,
        objective,
        session_id="",
        request_id=None,
        contract=None,
        gates_path="",
        goal_backend="",
    ):
        now = time.time()
        task_id = "t-" + uuid.uuid4().hex[:12]
        self.conn.execute(
            "INSERT INTO tasks (id, session_id, request_id, objective,"
            " contract_json, gates_path, goal_backend, last_evidence_at,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                session_id,
                request_id,
                objective,
                json.dumps(contract or {}),
                gates_path,
                goal_backend,
                now,
                now,
                now,
            ),
        )
        self.conn.commit()
        return task_id

    def get_task(self, task_id):
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def find_by_request_id(self, request_id):
        if not request_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE request_id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def find_active_by_objective(self, objective):
        """An active task (active/paused/blocked) with exactly the
        same objective after normalisation (strip + casefold), newest
        first.

        hardening 0.1.4: cross-session resume dedup in start_task.
        Used only when the caller gives no explicit request_id.
        """
        # whitespace-collapse + casefold normalisation in Python —
        # SQL LOWER(TRIM) does not collapse internal spaces/newlines,
        # so the same objective with different whitespace slipped past
        # dedup. Open tasks are only hundreds of rows: a scan is safe.
        norm = normalize_objective(objective)
        if not norm:
            return None
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE status IN ('active','paused','blocked')"
            " ORDER BY updated_at DESC"
        ).fetchall()
        for row in rows:
            if normalize_objective(row["objective"]) == norm:
                return dict(row)
        return None

    def active_task_for_session(self, session_id):
        if not session_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE session_id=? AND status IN"
            " ('active','paused','blocked') ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    def recent_open_tasks(self, limit=3, session_id=None, exclude_id=""):
        """Open tasks (active/paused/blocked), newest first.

        By DEFAULT still global (used by the operator/CLI without a
        session — see status without session_id), BUT an agent caller
        MUST pass session_id: the "Stored sleep" hook and agent-session
        status may only see the OWN SESSION's tasks. Showing another
        session's tasks to the agent + telling it to resume them is
        exactly the live bug (a session resumed 3 other sessions'
        tasks as its first tool calls). exclude_id removes a task
        already handled by another branch (e.g. this session's active
        task) from the reminder list.
        """
        if session_id:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE status IN ('active','paused','blocked')"
                " AND session_id=? AND id != ? ORDER BY updated_at DESC LIMIT ?",
                (session_id, exclude_id or "", limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE status IN ('active','paused','blocked')"
                " AND id != ? ORDER BY updated_at DESC LIMIT ?",
                (exclude_id or "", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_task(self, task_id, **fields):
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(
            f"UPDATE tasks SET {sets} WHERE id=?",
            (*fields.values(), task_id),
        )
        self.conn.commit()

    def triage_open_tasks(
        self, stale_days: float = 7.0, now: float | None = None
    ) -> dict:
        """Routine open-task triage report (C9). Read-only.

        Splits open tasks into test-residue candidates (strong marker
        + stale — the only auto-archive class), stale_open (human
        decision), and open. Objectives are truncated; counts first.
        """
        now = time.time() if now is None else now
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE status IN ('active','paused','blocked')"
            " ORDER BY updated_at ASC"
        ).fetchall()
        buckets: dict[str, list[dict]] = {
            "test_residue_candidate": [],
            "stale_open": [],
            "open": [],
        }
        for row in rows:
            task = dict(row)
            cls = classify_open_task(task, now, stale_days)
            buckets[cls].append(
                {
                    "id": task["id"],
                    "status": task["status"],
                    "age_days": round((now - float(task["updated_at"])) / 86400, 1),
                    "objective": (task["objective"] or "")[:120],
                }
            )
        return {
            "open_total": len(rows),
            "stale_days": stale_days,
            "counts": {k: len(v) for k, v in buckets.items()},
            **buckets,
        }

    def archive_test_residue(
        self,
        stale_days: float = 7.0,
        now: float | None = None,
        dry_run: bool = True,
    ) -> dict:
        """Archive ONLY proven test-residue candidates (C9).

        Dry-run by default: returns the candidate list and changes
        nothing. With dry_run=False each candidate is closed as
        abandoned/partial_execution with a ledger entry — never
        deleted, never labelled done. Callers must back up the DB
        first (the CLI does); stale_open tasks are never touched.
        """
        now = time.time() if now is None else now
        report = self.triage_open_tasks(stale_days=stale_days, now=now)
        candidates = report["test_residue_candidate"]
        archived: list[str] = []
        if not dry_run:
            for cand in candidates:
                self.update_task(
                    cand["id"],
                    status="abandoned",
                    terminal_state="partial_execution",
                )
                self.ledger_append(
                    "test_residue_archived",
                    f"auto-archive: strong test marker + stale"
                    f" {cand['age_days']} d (triage, Batch D C9)",
                    task_id=cand["id"],
                )
                archived.append(cand["id"])
        return {
            "dry_run": dry_run,
            "candidates": candidates,
            "archived": archived,
            "counts": report["counts"],
            "open_total": report["open_total"],
        }

    def list_tasks(self, status=None, limit=20):
        if status:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # -- phases -----------------------------------------------------------
    def set_phases(self, task_id, phases):
        now = time.time()
        for name in phases:
            self.conn.execute(
                "INSERT OR IGNORE INTO phases (task_id, name, updated_at)"
                " VALUES (?,?,?)",
                (task_id, name, now),
            )
        self.conn.commit()

    def get_phases(self, task_id):
        rows = self.conn.execute(
            "SELECT name, status, evidence, updated_at FROM phases"
            " WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_phase(self, task_id, name, status, evidence=""):
        self.conn.execute(
            "INSERT INTO phases (task_id, name, status, evidence, updated_at)"
            " VALUES (?,?,?,?,?) ON CONFLICT(task_id, name) DO UPDATE SET"
            " status=excluded.status, evidence=excluded.evidence,"
            " updated_at=excluded.updated_at",
            (task_id, name, status, evidence, time.time()),
        )
        self.conn.commit()

    def evidence_hash(self, evidence, workspace=None):
        """SHA-256 of one evidence string (see evidence_content.
        evidence_sha256): a file-content hash when it is an existing
        file path (relative resolves against ``workspace``), a text
        hash when prose, "" when empty. Lazy import so the test
        harness module load order (store loaded before
        evidence_content) does not break; when the import fails,
        fall back to the old logic (files only)."""
        try:
            try:
                from .evidence_content import evidence_sha256
            except ImportError:
                from evidence_content import evidence_sha256
            return evidence_sha256(evidence, workspace=workspace)
        except ImportError:
            pass
        if not (evidence or "").strip():
            return ""
        try:
            p = Path(evidence.strip())
            if p.is_file():
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
                return h.hexdigest()
        except OSError:
            pass
        return ""

    def add_checkpoint(self, task_id, phase, note, evidence="", workspace=None):
        # when the evidence is an existing file path, record the
        # sha256 of its current content — used by cross-task
        # evidence-copy detection. PROSE evidence is hashed too (its
        # text hash) — the live agent always fills evidence with
        # descriptive prose, and before this its hash was '' so the
        # historical registry was EMPTY (64/64 live checkpoints
        # 0.1.6) and the copy rule could not fire. Now a checkpoint
        # with non-empty evidence ALWAYS has a sha. ``workspace``
        # (from the Executor) resolves relative paths against the
        # profile workspace.
        ev_hash = self.evidence_hash(evidence, workspace=workspace)
        self.conn.execute(
            "INSERT INTO checkpoints (task_id, phase, note, evidence,"
            " evidence_sha256, created_at) VALUES (?,?,?,?,?,?)",
            (task_id, phase, note, evidence, ev_hash, time.time()),
        )
        self.conn.commit()

    def all_checkpoint_evidence_hashes(self, exclude_task_id=""):
        """{sha256: task_id} for every checkpoint whose evidence has a
        recorded hash (file OR prose, 0.1.7). Used by cross-task
        evidence-copy detection."""
        rows = self.conn.execute(
            "SELECT task_id, evidence_sha256 FROM checkpoints"
            " WHERE evidence_sha256 != ''"
        ).fetchall()
        out = {}
        for r in rows:
            if exclude_task_id and r["task_id"] == exclude_task_id:
                continue
            out.setdefault(r["evidence_sha256"], r["task_id"])
        return out

    def all_checkpoint_file_hashes(self, exclude_task_id=""):
        """Old alias of all_checkpoint_evidence_hashes, kept for
        compatibility with old callers."""
        return self.all_checkpoint_evidence_hashes(exclude_task_id=exclude_task_id)

    def duplicate_checkpoint_owner(self, task_id, evidence, workspace=None):
        """Another task whose checkpoint PROSE evidence is IDENTICAL
        to this ``evidence`` (same text hash), or None.

        Copy enforcement for PROSE at checkpoint — the prose IS the
        evidence content; there is no file to re-score at complete.
        Evidence that is an EXISTING FILE PATH is NOT checked here: a
        file copy is still refused at complete via the rule
        (score_evidence_file vs registry) — checking files at
        checkpoint would falsely accuse boilerplate files written
        independently with identical bytes (e.g. the same template in
        two tasks). Only a substantive prose signal counts
        (>= MIN_NON_WS_CHARS / 20 non-space characters — short generic
        tokens ("chat", "ok", "catatan riset") that reasonably appear
        in many tasks are NEVER accused as copies; a URL is a shared
        reference, not evidence content). Comparison is only against
        OTHER tasks' checkpoints (exclude_task_id); a repeated
        checkpoint within the same task is not a copy.
        """
        text = (evidence or "").strip()
        if not text:
            return None
        try:
            try:
                from .evidence_content import MIN_NON_WS_CHARS, evidence_file_path
            except ImportError:
                from evidence_content import MIN_NON_WS_CHARS, evidence_file_path
        except ImportError:
            return None
        # File path -> not checkpoint business (at complete).
        if evidence_file_path(evidence, workspace=workspace) is not None:
            return None
        # A URL is a REFERENCE to shared content, not evidence content.
        if "://" in text:
            return None
        non_ws = sum(1 for c in text if not c.isspace())
        if non_ws < MIN_NON_WS_CHARS:
            return None
        ev_hash = self.evidence_hash(evidence, workspace=workspace)
        if not ev_hash:
            return None
        return self.all_checkpoint_evidence_hashes(exclude_task_id=task_id).get(ev_hash)

    # -- confirm tokens ---------------------------------------
    def create_confirm_token(self, task_id, token_hash, expires_at):
        self.conn.execute(
            "INSERT INTO confirm_tokens (task_id, token_hash, created_at,"
            " expires_at) VALUES (?,?,?,?)",
            (task_id, token_hash, time.time(), expires_at),
        )
        self.conn.commit()

    def verify_confirm_token(self, task_id, token_hash):
        """True when the token is valid for this task RIGHT NOW —
        WITHOUT consuming it (peek). The ownership gate for
        checkpoint/complete/pause/resume must verify first, then
        consume ONLY when every validation passes (a token must not
        burn because of a gate failing afterwards).
        """
        now = time.time()
        row = self.conn.execute(
            "SELECT id FROM confirm_tokens WHERE task_id=? AND token_hash=?"
            " AND used_at IS NULL AND expires_at > ?",
            (task_id, token_hash, now),
        ).fetchone()
        return row is not None

    def consume_confirm_token(self, task_id, token_hash):
        """True + mark used when the token is valid for this task
        (unused, unexpired). An invalid token is NOT consumed (a wrong
        guess must not burn the real token)."""
        now = time.time()
        row = self.conn.execute(
            "SELECT id FROM confirm_tokens WHERE task_id=? AND token_hash=?"
            " AND used_at IS NULL AND expires_at > ?",
            (task_id, token_hash, now),
        ).fetchone()
        if not row:
            return False
        self.conn.execute(
            "UPDATE confirm_tokens SET used_at=? WHERE id=?", (now, row["id"])
        )
        self.conn.commit()
        return True

    # -- completed evidence registry -------------------------
    def record_completed_evidence(self, task_id, path, sha256):
        """Record the evidence file content hash WHEN the task
        completes (verified_completion). This HISTORICAL registry —
        not a re-hash of the current file — is what copy detection
        uses: two tasks may share one file path, but must not claim
        the same bytes as each one's evidence."""
        self.conn.execute(
            "INSERT INTO completed_evidence (task_id, path, sha256,"
            " completed_at) VALUES (?,?,?,?)",
            (task_id, path, sha256, time.time()),
        )
        self.conn.commit()

    def completed_evidence_hashes(self, exclude_task_id=""):
        """{sha256: task_id} of other completed tasks' evidence."""
        rows = self.conn.execute(
            "SELECT task_id, sha256 FROM completed_evidence"
        ).fetchall()
        out = {}
        for r in rows:
            if exclude_task_id and r["task_id"] == exclude_task_id:
                continue
            out.setdefault(r["sha256"], r["task_id"])
        return out

    def checkpoint_count(self, task_id):
        """Number of recorded checkpoints for one task (0 if none).

        Used by Executor.complete: the default gate 'task recorded a
        checkpoint' must really be satisfied (hardening — before,
        that gate was CHECK:true and always passed).
        """
        row = self.conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE task_id = ?", (task_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def checkpoint_evidence_count(self, task_id):
        """Number of checkpoints WITH recorded evidence for one task.

        hardening 0.1.3: the default-gate rule in evaluate_task_gates
        uses this count, not raw checkpoint_count — a checkpoint
        without an evidence reference (evidence="") proves nothing and
        must not unlock complete. A checkpoint without evidence is
        still recorded as progress (a note), it just does not count
        as evidence.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE task_id = ?"
            " AND TRIM(evidence) != ''",
            (task_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def get_checkpoint_texts(self, task_id):
        """The task's own record text: phase + note + evidence of each
        checkpoint, in time order. Used by the deferred-work rule in
        evaluate_task_gates: work deferred in the objective must be
        covered in this text (or in the complete evidence / evidence
        files). "" when there are no checkpoints."""
        rows = self.conn.execute(
            "SELECT phase, note, evidence FROM checkpoints"
            " WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        out = []
        for r in rows:
            text = " ".join(
                part for part in (r["phase"], r["note"], r["evidence"]) if part
            ).strip()
            if text:
                out.append(text)
        return out

    def open_tasks(self, limit=200):
        """All non-terminal tasks (active/paused/blocked).

        hardening 0.1.3: the watchdog sweep uses this so blocked tasks
        stay monitored (handoff TTL, stale) — before, only
        status='active' was swept, so blocked tasks were totally blind.
        """
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE status IN ('active','paused','blocked')"
            " ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- evidence ---------------------------------------------------------
    def record_evidence(self, session_id, task_id, tool, ok, duration_ms=0):
        self.conn.execute(
            "INSERT INTO evidence (session_id, task_id, tool, ok, duration_ms, ts)"
            " VALUES (?,?,?,?,?,?)",
            (session_id, task_id, tool, 1 if ok else 0, duration_ms, time.time()),
        )
        if task_id:
            self.conn.execute(
                "UPDATE tasks SET evidence_count=evidence_count+1,"
                " last_evidence_at=? WHERE id=?",
                (time.time(), task_id),
            )
        self.conn.commit()

    def evidence_since(self, session_id, since_ts):
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM evidence WHERE session_id=? AND ts>=?",
            (session_id, since_ts),
        ).fetchone()
        return row["n"] if row else 0

    def get_checkpoint_evidence_texts(self, task_id):
        """Each checkpoint's evidence string only (no phase/note), in
        time order — postcheck material: artifact paths CITED as
        evidence, not paths merely mentioned in a note (e.g. an input
        file that was not found)."""
        rows = self.conn.execute(
            "SELECT evidence FROM checkpoints WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [(r["evidence"] or "") for r in rows if (r["evidence"] or "").strip()]

    def last_evidence_ts(self, session_id):
        row = self.conn.execute(
            "SELECT MAX(ts) AS t FROM evidence WHERE session_id=?", (session_id,)
        ).fetchone()
        return row["t"] if row and row["t"] else 0.0

    # -- retries / circuit breaker ----------------------------------------
    def record_failure(self, task_id, tool, args_sig):
        row = self.conn.execute(
            "SELECT failures FROM retries WHERE task_id=? AND tool=? AND args_sig=?",
            (task_id, tool, args_sig),
        ).fetchone()
        n = (row["failures"] + 1) if row else 1
        self.conn.execute(
            "INSERT INTO retries (task_id, tool, args_sig, failures, last_ts)"
            " VALUES (?,?,?,?,?) ON CONFLICT(task_id, tool, args_sig) DO UPDATE SET"
            " failures=excluded.failures, last_ts=excluded.last_ts",
            (task_id, tool, args_sig, n, time.time()),
        )
        self.conn.commit()
        return n

    def record_success_reset(self, task_id, tool):
        self.conn.execute(
            "DELETE FROM retries WHERE task_id=? AND tool=?", (task_id, tool)
        )
        self.conn.commit()

    def breaker_state(self, task_id, tool, args_sig):
        row = self.conn.execute(
            "SELECT failures, breaker_tripped FROM retries"
            " WHERE task_id=? AND tool=? AND args_sig=?",
            (task_id, tool, args_sig),
        ).fetchone()
        if not row:
            return {"failures": 0, "breaker_tripped": False}
        return {
            "failures": row["failures"],
            "breaker_tripped": bool(row["breaker_tripped"]),
        }

    def trip_breaker(self, task_id, tool, args_sig):
        self.conn.execute(
            (
                "UPDATE retries SET breaker_tripped=1 WHERE task_id=? AND tool=? AND "
                "args_sig=?"
            ),
            (task_id, tool, args_sig),
        )
        self.conn.commit()

    def reset_breaker(self, task_id):
        self.conn.execute("DELETE FROM retries WHERE task_id=?", (task_id,))
        self.conn.commit()

    # -- runaway loop-break ----------------------
    # Session-scoped counting of DETERMINISTICALLY BLOCKED tool calls.
    # Unlike the task-scoped circuit breaker (retries table), this works
    # with NO active task — the runaway (1,424x blocked `memory`
    # calls, 54 min) never started a task, so the breaker never saw it.
    # Trip state is DERIVED (count >= threshold, decided by LoopBreaker),
    # never a stored flag: there is no stale-flag failure mode.
    def note_blocked(self, session_id, tool, args_sig):
        """Record one blocked call. Returns counts
        {identical, tool_total, session_total}."""
        now = time.time()
        self.conn.execute(
            "INSERT INTO blocked_calls (session_id, tool, args_sig,"
            " failures, first_ts, last_ts) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(session_id, tool, args_sig) DO UPDATE SET"
            " failures=blocked_calls.failures+1, last_ts=excluded.last_ts",
            (session_id, tool, args_sig, 1, now, now),
        )
        self.conn.commit()
        return self.blocked_counts(session_id, tool, args_sig)

    def blocked_counts(self, session_id, tool, args_sig):
        """{identical, tool_total, session_total} for one call."""
        row = self.conn.execute(
            "SELECT failures FROM blocked_calls WHERE session_id=?"
            " AND tool=? AND args_sig=?",
            (session_id, tool, args_sig),
        ).fetchone()
        identical = int(row["failures"]) if row else 0
        row = self.conn.execute(
            "SELECT COALESCE(SUM(failures),0) AS n FROM blocked_calls"
            " WHERE session_id=? AND tool=?",
            (session_id, tool),
        ).fetchone()
        tool_total = int(row["n"]) if row else 0
        row = self.conn.execute(
            "SELECT COALESCE(SUM(failures),0) AS n FROM blocked_calls"
            " WHERE session_id=?",
            (session_id,),
        ).fetchone()
        session_total = int(row["n"]) if row else 0
        return {
            "identical": identical,
            "tool_total": tool_total,
            "session_total": session_total,
        }

    def blocked_session_total(self, session_id):
        row = self.conn.execute(
            "SELECT COALESCE(SUM(failures),0) AS n FROM blocked_calls"
            " WHERE session_id=?",
            (session_id,),
        ).fetchone()
        return int(row["n"]) if row else 0

    def blocked_worst_tool(self, session_id):
        """Most-blocked tool in the session: {tool, failures} or None."""
        row = self.conn.execute(
            "SELECT tool, COALESCE(SUM(failures),0) AS n FROM blocked_calls"
            " WHERE session_id=? GROUP BY tool ORDER BY n DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return {"tool": row["tool"], "failures": int(row["n"])} if row else None

    def reset_blocked_tool(self, session_id, tool):
        """A successful call of this tool: the agent pivoted — clear it."""
        self.conn.execute(
            "DELETE FROM blocked_calls WHERE session_id=? AND tool=?",
            (session_id, tool),
        )
        self.conn.commit()

    def reset_blocked_session(self, session_id):
        """Progress (checkpoint): the spiral is over — clear the session."""
        self.conn.execute("DELETE FROM blocked_calls WHERE session_id=?", (session_id,))
        self.conn.commit()

    # -- grant requests --------------------------
    # A blocked ask-tier call is recorded deterministically (post_tool_call)
    # AND explicitly by the agent (mayo_grant_request). Either way the
    # operator can list what is needed without digging the transcript
    # and the agent is told NOT to wait silently for it.
    def expire_stale_grant_requests(self, ttl_seconds=None, now=None):
        """Pending requests older than the TTL -> 'expired'.

        Bookkeeping only: this never issues a grant and never runs
        the blocked call. Returns how many rows expired. A TTL <= 0
        disables expiry (operator kill switch for this mechanism)."""
        ttl = (
            self.grant_request_ttl_seconds if ttl_seconds is None else int(ttl_seconds)
        )
        if ttl <= 0:
            return 0
        stamp = time.time() if now is None else float(now)
        cur = self.conn.execute(
            "UPDATE grant_requests SET status='expired', resolved_at=?"
            " WHERE status='pending' AND created_at < ?",
            (stamp, stamp - ttl),
        )
        self.conn.commit()
        return cur.rowcount

    def dedupe_pending_grant_requests(self):
        """Close identical pending duplicates, keeping the oldest.

        Identity = (tool, args_hash) when a hash exists, else
        (session_id, tool, args_sig). Closed rows get
        status='duplicate'. Returns how many rows closed."""
        rows = self.conn.execute(
            "SELECT id, session_id, tool, args_sig, args_hash"
            " FROM grant_requests WHERE status='pending'"
            " ORDER BY created_at ASC, id ASC"
        ).fetchall()
        seen = set()
        dup_ids = []
        for row in rows:
            if row["args_hash"]:
                key = (row["tool"], row["args_hash"])
            elif row["args_sig"]:
                key = (row["session_id"], row["tool"], row["args_sig"])
            else:
                continue
            if key in seen:
                dup_ids.append(row["id"])
            else:
                seen.add(key)
        if dup_ids:
            self.conn.executemany(
                "UPDATE grant_requests SET status='duplicate', resolved_at=?"
                " WHERE id=? AND status='pending'",
                [(time.time(), i) for i in dup_ids],
            )
            self.conn.commit()
        return len(dup_ids)

    def record_grant_request(
        self, session_id, task_id, tool, args_sig="", args_hash="", note=""
    ):
        # Expiry first, so a stale identical request does not block
        # a fresh one; then de-duplicate identical pending requests
        # (same exact call) instead of stacking rows.
        self.expire_stale_grant_requests()
        existing = None
        if args_hash:
            existing = self.conn.execute(
                "SELECT id FROM grant_requests WHERE status='pending'"
                " AND tool=? AND args_hash=? ORDER BY created_at ASC LIMIT 1",
                (tool, args_hash),
            ).fetchone()
        elif args_sig:
            existing = self.conn.execute(
                "SELECT id FROM grant_requests WHERE status='pending'"
                " AND session_id=? AND tool=? AND args_sig=?"
                " ORDER BY created_at ASC LIMIT 1",
                (session_id or "", tool, args_sig),
            ).fetchone()
        if existing is not None:
            return existing["id"]
        cur = self.conn.execute(
            "INSERT INTO grant_requests (session_id, task_id, tool,"
            " args_sig, args_hash, note, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                session_id or "",
                task_id or "",
                tool,
                args_sig or "",
                args_hash or "",
                note or "",
                time.time(),
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def pending_grant_requests(
        self, session_id="", task_id="", limit=20, oldest_first=False
    ):
        self.expire_stale_grant_requests()
        # oldest_first for the "show oldest pending + decide"
        # triage flow; default stays newest-first (unchanged behaviour).
        order = "created_at ASC" if oldest_first else "created_at DESC"
        if session_id:
            rows = self.conn.execute(
                "SELECT * FROM grant_requests WHERE session_id=?"
                f" AND status='pending' ORDER BY {order} LIMIT ?",
                (session_id, limit),
            ).fetchall()
        elif task_id:
            rows = self.conn.execute(
                "SELECT * FROM grant_requests WHERE task_id=?"
                f" AND status='pending' ORDER BY {order} LIMIT ?",
                (task_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM grant_requests WHERE status='pending'"
                f" ORDER BY {order} LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_grant_request(self, request_id, status="granted"):
        cur = self.conn.execute(
            "UPDATE grant_requests SET status=?, resolved_at=?"
            " WHERE id=? AND status='pending'",
            (status, time.time(), request_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_grant_request(self, request_id):
        """One grant_requests row (dict) or None."""
        row = self.conn.execute(
            "SELECT * FROM grant_requests WHERE id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def resolve_grant_requests_for_task(self, task_id, status):
        """Close ALL pending grant requests belonging to one task.

        Used by abandon: the task ends before permission is decided,
        so its requests are moot — the operator queue does not keep
        requests for a dead task. Returns the number of rows closed.
        """
        cur = self.conn.execute(
            "UPDATE grant_requests SET status=?, resolved_at=?"
            " WHERE task_id=? AND status='pending'",
            (status, time.time(), task_id or ""),
        )
        self.conn.commit()
        return cur.rowcount

    def resolve_grant_requests_by_sig(self, session_id, tool, args_sig, status):
        """Close a pending grant request whose EXACT call (tool +
        args_sig, the same hash the hook recorded at block time) has
        just SUCCEEDED.

        Success means the wait is over for that call: the grant
        exists (or policy allows it) — either way, nothing is left to
        wait for. Returns the number of rows closed.
        """
        cur = self.conn.execute(
            "UPDATE grant_requests SET status=?, resolved_at=?"
            " WHERE session_id=? AND tool=? AND args_sig=?"
            " AND status='pending'",
            (status, time.time(), session_id or "", tool or "", args_sig or ""),
        )
        self.conn.commit()
        return cur.rowcount

    def grant_summary(self):
        """: one-shot triage numbers for the grant queue.

        The CLI ``grants`` list defaults to 20 rows, so an operator
        looking at it sees the newest 20 of N pending and cannot tell
        how big the queue is, which tools dominate it, or which request
        is oldest. This returns the totals instead of a page.
        """
        self.expire_stale_grant_requests()
        by_status = dict(
            self.conn.execute(
                "SELECT status, COUNT(*) FROM grant_requests GROUP BY status"
            ).fetchall()
        )
        by_tool = dict(
            self.conn.execute(
                "SELECT tool, COUNT(*) FROM grant_requests"
                " WHERE status='pending' GROUP BY tool"
                " ORDER BY COUNT(*) DESC"
            ).fetchall()
        )
        with_hash = self.conn.execute(
            "SELECT COUNT(*) FROM grant_requests"
            " WHERE status='pending' AND args_hash<>''"
        ).fetchone()[0]
        without_hash = self.conn.execute(
            "SELECT COUNT(*) FROM grant_requests"
            " WHERE status='pending' AND args_hash=''"
        ).fetchone()[0]
        oldest = self.conn.execute(
            "SELECT * FROM grant_requests WHERE status='pending'"
            " ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        newest = self.conn.execute(
            "SELECT * FROM grant_requests WHERE status='pending'"
            " ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        return {
            "by_status": by_status,
            "pending": by_status.get("pending", 0),
            "pending_by_tool": by_tool,
            "pending_with_hash": with_hash,
            "pending_without_hash": without_hash,
            "oldest_pending": dict(oldest) if oldest else None,
            "newest_pending": dict(newest) if newest else None,
        }

    # -- handoffs -----------------------------------------------------------
    def create_handoff(self, task_id, to_profile, summary):
        hid = "h-" + uuid.uuid4().hex[:10]
        self.conn.execute(
            "INSERT INTO handoffs (id, task_id, to_profile, summary, created_at)"
            " VALUES (?,?,?,?,?)",
            (hid, task_id, to_profile, summary, time.time()),
        )
        self.conn.commit()
        return hid

    def ack_handoff(self, handoff_id, task_id=""):
        cur = self.conn.execute(
            (
                "UPDATE handoffs SET status='acked', acked_at=? WHERE id=? AND "
                "status='pending'"
            ),
            (time.time(), handoff_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def pending_handoffs(self, task_id=""):
        if task_id:
            rows = self.conn.execute(
                "SELECT * FROM handoffs WHERE task_id=? AND status='pending'",
                (task_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM handoffs WHERE status='pending'"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_handoff(self, handoff_id):
        row = self.conn.execute(
            "SELECT * FROM handoffs WHERE id=?", (handoff_id,)
        ).fetchone()
        return dict(row) if row else None
