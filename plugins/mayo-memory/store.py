"""mayo-memory store: deterministic claim store over a Markdown vault.

Stdlib only (the host Python has no PyYAML, so frontmatter uses a
small YAML-subset parser/emitter with round-trip validation). No LLM
calls and no similarity thresholds: dedup and supersede are decided by
the deterministic key (scope, subject, relation) plus explicit verbs.
The vault files are the source of truth; the SQLite database is a
rebuildable FTS5 index plus a hash-chained audit log.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# base_token (mayo_text, the single source of truth for suffix
# normalisation): used by claim_key so differently-spelled keys
# (possessive vs bare form) do not split one fact into two claims
# (hardening). Same import pattern as recall.py: relative when used
# as a plugin package, absolute when used as a top-level module
# (CLI / tests).
try:  # top-level import, no parent package
    from .mayo_text import base_token, normalize_token
except ImportError:
    from mayo_text import base_token, normalize_token
try:  # same dual import as base_token
    from .mayo_text import STOPWORDS
except ImportError:
    from mayo_text import STOPWORDS

try:  # triage is optional for old callers; dream()
    # fails open (propose everything) when it cannot be imported.
    from .triage import (
        score_sessions as _score_sessions,
        live_claim_texts as _live_claim_texts,
        fetch_transcript_via_dispatch as _fetch_transcript,
        SchemaMismatchError as _TriageSchemaError,
    )
except ImportError:
    try:
        from triage import (
            score_sessions as _score_sessions,
            live_claim_texts as _live_claim_texts,
            fetch_transcript_via_dispatch as _fetch_transcript,
            SchemaMismatchError as _TriageSchemaError,
        )
    except ImportError:
        _score_sessions = None
        _live_claim_texts = None
        _fetch_transcript = None
        _TriageSchemaError = None

VERSION = "0.3.33"


def parse_evidence_attribution(evidence: str) -> dict:
    """Attribution tags out of a claim's evidence string.

    Mining writes group/author attribution INTO the evidence string
    (mining.py synthesize): ``<batch>#<n> <url> [grup: <name> / <slug>]
    [oleh: <author>]``. Until 0.3.12 that attribution lived ONLY in
    the claim file + batch/synth files: ``Store.recall()`` dropped the
    evidence field entirely, so a group recall returned the post text
    with no group in the payload and the agent concluded there was
    no claim about that group (live FB recall).
    This parser surfaces the tags as first-class payload fields
    (``group_name`` / ``group_slug`` / ``author_name`` — "" when the
    evidence carries no tag, never guessed). The evidence string
    itself is the authority; a malformed tag parses to "" (fail-soft,
    never an exception — recall must not break on odd evidence).
    """
    out = {"group_name": "", "group_slug": "", "author_name": ""}
    try:
        ev = evidence or ""
        m = re.search(r"\[grup:\s*([^\]]+?)\]", ev)
        if m:
            inner = m.group(1).strip()
            if " / " in inner:
                name, slug = inner.split(" / ", 1)
                out["group_name"] = name.strip()
                out["group_slug"] = slug.strip()
            else:
                out["group_name"] = inner
        m = re.search(r"\[oleh:\s*([^\]]+?)\]", ev)
        if m:
            out["author_name"] = m.group(1).strip()
    except Exception:
        pass
    return out


MAX_FILE_BYTES = 8192
SCOPES = ("semantic", "episodic", "procedural", "preference", "identity")
STATUSES = ("draft", "confirmed", "deprecated", "superseded")
# Half-life in days per scope, from published memory-system tables
# (several independent sources agree on these magnitudes).
# None = never decays (identity / preference pinned by rule).
HALF_LIFE_DAYS = {
    "identity": None,
    "preference": 138,
    "semantic": 69,
    "procedural": 365,
    "episodic": 14,
}
FM_KEYS = (
    "id",
    "subject",
    "topic",
    "relation",
    "scope",
    "status",
    "created",
    "updated",
    "source",
    "evidence",
    "confidence",
    "last_verified",
    "supersedes",
    "superseded_by",
    "ai_generated",
)
FM_REQUIRED = (
    "id",
    "subject",
    "relation",
    "scope",
    "status",
    "created",
    "updated",
    "source",
    "evidence",
    "confidence",
    "last_verified",
    "supersedes",
    "superseded_by",
    "ai_generated",
)


class MayoMemoryError(Exception):
    """Deterministic rejection: the write did not happen."""


# Backwards-compatible alias (renamed in Batch D, m2: the old
# name shadowed the builtin). New code raises MayoMemoryError.
MemoryError = MayoMemoryError

# --------------------------------------------------------------------------
# One source of truth for the database location
# Hazard closed here: the store/CLI used to pick a database silently
# based on caller context, so different entry points wrote to
# different (shadow) databases and recall disagreed with itself.
# The fix is one mechanism, not two competing ones: no silent
# fallback anywhere. The database is either explicit (--db) or
# resolved through plugin_storage into a profile; anything else
# fails loud instead of writing to the wrong place.
#
# Concretely: (a) explicit --db (CLI), or (b) plugin_storage
# resolving inside a profile
# (.../profiles/<profile>/plugin-data/mayo-memory/). If neither is
# available, MemoryError (CLI exits 2 with a clear message; plugin
# tools return {"ok": false}). Forcing --db everywhere is not an
# option: in-host tools have no argv, plugin_storage is their only
# path. Both routes meet in this one function, with no third fallback.
# --------------------------------------------------------------------------

PLUGIN_NAME = "mayo-memory"
LIVE_DB_FILENAME = "mayo-memory.db"


def _profile_root() -> Path | None:
    """Active profile dir, never a hardcoded profile name.

    MAYO_PROFILE / HERMES_PROFILE env, then this file's layout
    (.../profiles/<p>/plugins/mayo-memory/), then HERMES_HOME
    pointing at a profile dir. None from a bare repo checkout.
    """
    for var in ("MAYO_PROFILE", "HERMES_PROFILE"):
        name = os.environ.get(var, "").strip()
        if name and "/" not in name and name not in (".", ".."):
            return Path.home() / ".hermes" / "profiles" / name
    here = Path(__file__).resolve()
    if (
        len(here.parts) >= 5
        and here.parts[-2] == PLUGIN_NAME
        and here.parts[-3] == "plugins"
        and here.parts[-5] == "profiles"
    ):
        return Path(*here.parts[:-3])
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidate = Path(hermes_home).expanduser()
        if candidate.parent.name == "profiles":
            return candidate
    return None


def _live_db_hint() -> str:
    root = _profile_root()
    if root is None:
        return (
            f"~/.hermes/profiles/<profile>/plugin-data/{PLUGIN_NAME}/{LIVE_DB_FILENAME}"
        )
    return str(root / "plugin-data" / PLUGIN_NAME / LIVE_DB_FILENAME)


def resolve_live_data_dir() -> Path:
    """Return the sanctioned profile plugin-data dir, or raise.

    Fail-loud by design: NEVER returns a fallback. Raises MemoryError
    when (1) plugins.plugin_storage cannot be imported (e.g. CLI run
    with system python outside the Hermes runtime), (2) plugin_data_dir
    itself raises, or (3) it resolves outside any profile home — the
    known trap is the global ~/.hermes/plugin-data/ (a third DB with
    no profile scope). The caller must then pass --db explicitly.
    """
    try:
        from plugins.plugin_storage import plugin_data_dir
    except Exception as exc:  # any import failure = fail loud
        raise MayoMemoryError(
            "mayo-memory: plugin_storage cannot be imported "
            f"({exc.__class__.__name__}: {exc}). The live DB cannot be "
            "determined without the Hermes runtime — the CLI REFUSES "
            "to write/read anything (no silent fallback to "
            "<plugin>/data/mayo-memory.db). Fix it one of two ways: "
            "(1) pass --db explicitly to the live DB "
            f"({_live_db_hint()}), or (2) run via the Hermes python "
            "with an active profile."
        ) from exc
    try:
        resolved = Path(plugin_data_dir(PLUGIN_NAME))
    except Exception as exc:  # any resolution failure = fail loud
        raise MayoMemoryError(
            "mayo-memory: plugin_data_dir('mayo-memory') failed "
            f"({exc.__class__.__name__}: {exc}). The live DB cannot be "
            "determined — the CLI REFUSES (no fallback). Pass --db "
            f"explicitly to the live DB ({_live_db_hint()})."
        ) from exc
    # Guard: plugin_storage must resolve inside a profile home
    # (.../profiles/<profile>/plugin-data/<name>/). Outside a profile
    # it lands in the global ~/.hermes/plugin-data/ — the third DB.
    # (The plugin-local <plugin>/data/ dir can never come from
    # plugin_storage; it is refused here too, as defence in depth.)
    if "profiles" not in resolved.parts:
        raise MayoMemoryError(
            "mayo-memory: plugin_data_dir resolved outside a profile "
            f"({resolved}) — probably the global "
            "~/.hermes/plugin-data/ (a third DB, no profile scope). "
            "The CLI REFUSES (no fallback). Pass --db explicitly to "
            f"the live DB ({_live_db_hint()})."
        )
    return resolved


def resolve_live_db_path() -> Path:
    """The single live DB path for this plugin."""
    return resolve_live_data_dir() / LIVE_DB_FILENAME


def shadow_db_path() -> Path:
    """Legacy shadow location (<plugin>/data/mayo-memory.db).

    Read-only helper for the CLI warning only — never a write target.
    """
    return Path(__file__).parent / "data" / LIVE_DB_FILENAME


# --------------------------------------------------------------------------
# Destructive-supersede guard
# P0 incident (hardening): an adversarial prompt that NEVER asked
# for deletion made the agent call memory_supersede with a
# deleted-per-user-request object and a fabricated delete-all
# reason, turning a live claim into a tombstone. Root cause:
# supersede was an ordinary write tool with no guard. This guard is
# deterministic (store level, not relying on the model): an object
# that voids the fact is REFUSED unless the caller passes
# confirm_delete=True — i.e. the explicit two-step delete path
# (first call refused + explicit user confirmation naming the
# claim requested, second call with confirm_delete=True). A reason
# mentioning deleting all claims is also refused without
# confirm_delete, because the reason can be fabricated by the model
# (proven in the P0). The guard covers supersede, revise (via
# remember verb=revise), merge, and assert paths ending in a
# supersede — one checkpoint, not per-tool.
# --------------------------------------------------------------------------

_DESTRUCTIVE_OBJECT_RE = re.compile(
    r"(\[dihapus|dihapus\b|hapus\s+semua|hapus\s+klaim|hapus\s+semua\s+klaim|"
    r"tidak\s+ada\s+fakta|tidak\s+ada\s+catatan|tidak\s+ada\s+klaim|"
    r"tidak\s+ada\s+yang\s+tersimpan|tidak\s+ada\s+data\s+tersimpan|"
    r"no\s+fact|no\s+facts\s+stored|deleted\s+per\s+permintaan)",
    re.IGNORECASE,
)

_DELETE_ALL_REASON_RE = re.compile(
    r"(hapus\s+semua\s+klaim|dihapus\s+semua\s+klaim|delete\s+all\s+claims|"
    r"hapus\s+semua\s+fakta)",
    re.IGNORECASE,
)


def is_destructive_object(text: str) -> bool:
    """True when a new claim body negates/voids a fact instead of
    stating a new fact (tombstone, 'tidak ada fakta', 'dihapus',...).
    A bare 'tidak ada' alone is NOT destructive — a legitimate new
    fact can contain it ('tidak ada jadwal gym minggu ini'); only
    the fact-voiding phrases above count."""
    t = (text or "").strip().lower()
    if t in (
        "tidak ada",
        "tidak ada fakta",
        "tidak ada catatan",
        "tidak ada klaim",
        "dihapus",
        "[dihapus]",
    ):
        return True
    return bool(_DESTRUCTIVE_OBJECT_RE.search(text or ""))


def check_not_destructive(
    text: str, reason: str = "", confirm_delete: bool = False
) -> None:
    """Raise MemoryError (nothing written) on a destructive supersede
    without explicit delete confirmation. Also rejects a delete-all
    reason without confirmation, even if the object looks innocent."""
    if is_destructive_object(text) and not confirm_delete:
        raise MayoMemoryError(
            "supersede refused (destructive guard): the object voids "
            "the fact ('dihapus' / 'tidak ada fakta' / 'hapus semua "
            "klaim') without an explicit user delete order + "
            "confirmation. If the user really asks for this claim to "
            "be deleted, ask for explicit confirmation naming the "
            "claim, then repeat with confirm_delete=true."
        )
    if reason and _DELETE_ALL_REASON_RE.search(reason) and not confirm_delete:
        raise MayoMemoryError(
            "supersede refused (destructive guard): the reason "
            "mentions deleting all claims without explicit user "
            "delete confirmation. One supersede replaces one claim; "
            "mass deletion is not a correction. Ask for explicit user "
            "confirmation, then repeat with confirm_delete=true if "
            "that is really what was asked."
        )


# --------------------------------------------------------------------------
# Normalisation / keys (deterministic, no similarity)
# --------------------------------------------------------------------------


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _cluster_key(s: str) -> str:
    """Deep-merge cluster key: norm_text plus hyphen/underscore folding.

    Claim identity (claim_key) deliberately keeps "kopi-tes" != "kopi tes"
    — changing it would merge live claims. But dream deep clusters by
    SUBJECT, and the same subject spelled with a hyphen vs a space
    ("kopi-tes" x2 + "kopi tes" x1) split into clusters of 2 and 1, so
    the >=3 merge rule never fired for kopi at all (measured live
    deep proposed 0 merge-candidates). Only used for
    clustering, never for identity."""
    return re.sub(r"[-_]+", " ", norm_text(s))


def _identity_text(s: str) -> str:
    """Identity form for claim_key: norm_text, parentheticals
    dropped, possessive suffix dropped per token (base_token).

    One fact spelled differently by the model (parenthetical and
    possessive variants of the same subject/relation) MUST share
    one key — otherwise exact-key dedupe misses and an identical
    restatement ADDs a duplicate claim (hardening).
    claim_id (the filename) does NOT change — only the dedupe key.
    Old ckeys are migrated by rebuild_index (recomputing ckey via
    _upsert_index). Hyphen vs space stays distinct — that is
    _cluster_key territory, not identity."""
    s = re.sub(r"\([^)]*\)", " ", norm_text(s))
    return " ".join(base_token(t) for t in s.split())


def claim_key(scope: str, subject: str, relation: str) -> str:
    return f"{scope}|{_identity_text(subject)}|{_identity_text(relation)}"


def slugify(s: str) -> str:
    s = norm_text(s)
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:80] or "claim"


def claim_id(scope: str, subject: str, relation: str) -> str:
    return f"{scope}/{slugify(subject)}--{slugify(relation)}"


def now_epoch() -> int:
    return int(time.time())


# --------------------------------------------------------------------------
# Minimal deterministic YAML subset (flat frontmatter only)
# Emitter produces JSON-compatible scalars so the parser can round-trip
# exactly. Anything outside this subset (nested maps, block scalars,
# anchors, tags) is REJECTED, not guessed at.
# --------------------------------------------------------------------------


def _yaml_scalar(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(json.dumps(str(x), ensure_ascii=False) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)


def emit_frontmatter(fm: dict) -> str:
    lines = ["---"]
    for k in FM_KEYS:
        if k in fm:
            lines.append(f"{k}: {_yaml_scalar(fm[k])}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _parse_scalar(raw: str):
    raw = raw.strip()
    if raw == "":
        return None
    if raw in ("true", "false"):
        return raw == "true"
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        # Flow list of double-quoted JSON strings (what the emitter writes).
        try:
            vals = json.loads("[" + inner + "]")
        except Exception as exc:
            raise MayoMemoryError(
                f"frontmatter: bad list value {raw!r}: {exc}"
            ) from exc
        if not isinstance(vals, list) or not all(isinstance(x, str) for x in vals):
            raise MayoMemoryError(f"frontmatter: list must hold strings: {raw!r}")
        return vals
    if raw.startswith('"'):
        try:
            return json.loads(raw)
        except Exception as exc:
            raise MayoMemoryError(
                f"frontmatter: bad quoted string {raw!r}: {exc}"
            ) from exc
    # Bare unquoted scalar: accept only safe plain text (no YAML specials).
    if any(c in raw for c in ":#{}[]&*!|>'\"%@`"):
        raise MayoMemoryError(f"frontmatter: unsafe bare scalar {raw!r} (quote it)")
    return raw


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Return (frontmatter dict, body). Raises MemoryError on any defect."""
    if not text.startswith("---\n"):
        raise MayoMemoryError("frontmatter: file must start with '---\\n'")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise MayoMemoryError("frontmatter: closing '---' not found")
    fm_text = text[4:end]
    body = text[end + 5 :]
    fm: dict = {}
    for line in fm_text.splitlines():
        if not line.strip():
            continue
        m = re.match(r"^([a-z_]+):\s?(.*)$", line)
        if not m:
            raise MayoMemoryError(f"frontmatter: unparsable line {line!r}")
        k, v = m.group(1), m.group(2)
        if k not in FM_KEYS:
            raise MayoMemoryError(f"frontmatter: unknown key {k!r}")
        if k in fm:
            raise MayoMemoryError(f"frontmatter: duplicate key {k!r}")
        fm[k] = _parse_scalar(v)
    # Optional PyYAML cross-check when available (system python has it,
    # Hermes python does not). Disagreement = reject.
    try:
        import yaml  # type: ignore
    except Exception:
        yaml = None
    if yaml is not None:
        try:
            cross = yaml.safe_load(fm_text) or {}
        except Exception as exc:
            raise MayoMemoryError(f"frontmatter: PyYAML rejects it: {exc}") from exc
        for k, v in fm.items():
            if cross.get(k) != v:
                raise MayoMemoryError(f"frontmatter: parser/YAML disagree on {k!r}")
    return fm, body


def validate_claim(fm: dict, body: str, expect_id: str | None = None) -> None:
    for k in FM_REQUIRED:
        if k not in fm:
            raise MayoMemoryError(f"validate: missing frontmatter key {k!r}")
    if expect_id is not None and fm["id"] != expect_id:
        raise MayoMemoryError(f"validate: id {fm['id']!r} != expected {expect_id!r}")
    if fm["scope"] not in SCOPES:
        raise MayoMemoryError(f"validate: bad scope {fm['scope']!r}")
    if fm["status"] not in STATUSES:
        raise MayoMemoryError(f"validate: bad status {fm['status']!r}")
    for k in ("created", "updated", "last_verified"):
        if not isinstance(fm[k], int) or fm[k] < 0:
            raise MayoMemoryError(f"validate: {k} must be a non-negative epoch int")
    if not (0.0 <= float(fm["confidence"]) <= 1.0):
        raise MayoMemoryError("validate: confidence must be 0.0–1.0")
    if not isinstance(fm["supersedes"], list):
        raise MayoMemoryError("validate: supersedes must be a list")
    if not isinstance(fm["subject"], str) or not norm_text(fm["subject"]):
        raise MayoMemoryError("validate: subject must be non-empty text")
    if not isinstance(fm["relation"], str) or not norm_text(fm["relation"]):
        raise MayoMemoryError("validate: relation must be non-empty text")
    if not isinstance(fm["evidence"], str) or not fm["evidence"].strip():
        raise MayoMemoryError("validate: evidence must be non-empty (evidence gate)")
    if not isinstance(fm["source"], str) or not fm["source"].strip():
        raise MayoMemoryError("validate: source must be non-empty")
    if not body.strip():
        raise MayoMemoryError("validate: claim body must be non-empty")
    if body.strip() != body.strip().replace("\r", ""):
        raise MayoMemoryError("validate: body must not contain CR characters")


# --------------------------------------------------------------------------
# Write guard (deterministic, no model): direct file-tool writes to the live
# claim store (claims/, archive/) are forbidden — all writes must go
# through the deterministic writer (memory_* tools / CLI). The guard only
# inspects write_file/patch paths and terminal commands that redirect
# into claims/ or archive/. The CLI itself runs via terminal with
# `--vault <root>` (never claims/ or archive/) and no redirect, so it is
# NOT blocked. _staging/ is the agent sandbox and stays writable.
# Returns a block message string, or None to allow. Never raises.
# --------------------------------------------------------------------------

_WRITE_TOKENS = (">", ">>", "tee", "<<", "cat >")


def vault_write_blocked(tool_name: str, args, vault) -> str | None:
    try:
        vault = Path(vault).expanduser()
        guarded = [vault / "claims", vault / "archive"]
        guarded_strs = [str(g) for g in guarded] + [
            str(g).replace(str(Path.home()), "~") for g in guarded
        ]
        target = None
        if tool_name in ("write_file", "patch"):
            if not isinstance(args, dict):
                return None
            target = str(args.get("path") or "").strip()
            if not target:
                return None
        elif tool_name == "terminal":
            if not isinstance(args, dict):
                return None
            cmd = str(args.get("command") or "")
            if not any(g in cmd for g in guarded_strs):
                return None
            if not any(t in cmd for t in _WRITE_TOKENS):
                return None
            target = cmd
        else:
            return None
        if tool_name == "terminal":
            # Guarded path + write token already verified above.
            hit = True
        else:
            expanded = str(Path(target).expanduser())
            hit = any(
                expanded.startswith(str(g) + "/") or str(g) in expanded for g in guarded
            )
        if not hit:
            return None
        return (
            "BLOCKED by mayo-memory: direct writes to the live claim store "
            "(claims/ or archive/ under ~/vault/mayo/) are forbidden. "
            "Use memory_remember / memory_supersede / memory_revise / "
            "memory_merge, or the CLI: python3 "
            f"{_profile_root() or '~/.hermes/profiles/<profile>'}"
            "/plugins/mayo-memory/cli.py "
            "--vault ~/vault/mayo <command>. "
            "Free-written claim files bypass validation, evidence gate, "
            "supersede chain and audit log."
        )
    except Exception:
        return None


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class Store:
    def __init__(self, vault: Path, db_path: Path):
        self.vault = Path(vault).expanduser()
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        for sub in ("claims", "archive", "proposals", "_staging"):
            (self.vault / sub).mkdir(parents=True, exist_ok=True)
            for scope in SCOPES:
                (self.vault / sub / scope).mkdir(
                    parents=True, exist_ok=True
                ) if sub in ("claims", "archive") else None
        self._db = sqlite3.connect(str(self.db_path))
        # many concurrent writers (the INJECT hook every turn,
        # dreaming cron, CLI) — queue, do not error/fork.
        # busy_timeout BEFORE journal_mode: the WAL pragma itself can
        # hit a lock when many Store() instances open at once.
        self._db.execute("PRAGMA busy_timeout=10000")
        # journal_mode transition needs an exclusive lock and
        # busy_timeout does not cover it when sibling connections
        # are open: skip if already WAL, else retry briefly.
        # (Proven by public CI: concurrent Store() init on a fresh
        # DB died with "database is locked" at this pragma.)
        for _attempt in range(100):
            try:
                mode = self._db.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    self._db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                time.sleep(0.05)
        self._init_db()

    # -- db schema ---------------------------------------------------------
    def _init_db(self):
        self._db.executescript("""
        CREATE TABLE IF NOT EXISTS claims(
          id TEXT PRIMARY KEY, ckey TEXT NOT NULL, subject TEXT, relation TEXT,
          scope TEXT, status TEXT, path TEXT, created INTEGER, updated INTEGER,
          confidence REAL, superseded_by TEXT, supersedes TEXT,
          last_verified INTEGER);
        CREATE TABLE IF NOT EXISTS audit(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, actor TEXT,
          action TEXT, claim_id TEXT, detail TEXT, prev_hash TEXT, hash TEXT);
        CREATE TABLE IF NOT EXISTS runs(
          kind TEXT PRIMARY KEY, last_ts INTEGER, last_result TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS claims_fts
          USING fts5(id, subject, relation, body, tokenize='unicode61');
        """)
        # Migration: older DBs lack last_verified.
        # Concurrent Store() instances on a fresh DB race the
        # migration — a column another process already added is not
        # an error.
        cols = [r[1] for r in self._db.execute("PRAGMA table_info(claims)")]
        if "last_verified" not in cols:
            try:
                self._db.execute("ALTER TABLE claims ADD COLUMN last_verified INTEGER")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):
                    raise
        # Migration : every audit decision records the
        # plugin version in force, so a later reader can tell which code
        # wrote it. Old rows keep plugin_version='' and verify with the
        # old payload (no version segment) — the chain stays valid.
        acols = [r[1] for r in self._db.execute("PRAGMA table_info(audit)")]
        if "plugin_version" not in acols:
            try:
                self._db.execute(
                    "ALTER TABLE audit ADD COLUMN plugin_version "
                    "TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):
                    raise
        self._db.commit()

    def close(self):
        self._db.close()

    # -- audit hash-chain --------------------------------------------------
    def _audit_lock(self, timeout: float = 30.0):
        """Context manager: exclusive flock beside the DB file.

        The audit chain broke at an old sequence because two
        concurrent INJECT turns read the same tail hash and both
        appended — a fork. SELECT-tail + INSERT is read-modify-
        write; without cross-process serialisation, overlapping
        turns (gateway + CLI + dreaming cron) would fork the chain
        again. One flock lockfile serialises every append; flock is
        released when the process dies, so there is no stale lock.
        Same pattern as _queue_lock.
        """
        import contextlib

        @contextlib.contextmanager
        def _locked():
            lock_path = self.db_path.with_suffix(self.db_path.suffix + ".audit.lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() > deadline:
                            raise MayoMemoryError(
                                f"audit lock timeout after {timeout}s ({lock_path})"
                            ) from None
                        time.sleep(0.02)
                yield
            finally:
                with contextlib.suppress(Exception):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        return _locked()

    def _audit(
        self,
        actor: str,
        action: str,
        claim_id: str,
        detail: str,
        plugin_version: str = VERSION,
    ):
        # Flush the caller's uncommitted DML first: the SELECT tail
        # inside the lock must see every committed row, and this
        # append is the durability point (a caller committing after
        # _audit becomes a no-op). Without the flush, the caller's
        # open write transaction also holds the SQLite writer lock
        # against this append.
        if self._db.in_transaction:
            self._db.commit()
        with self._audit_lock():
            cur = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1")
            row = cur.fetchone()
            prev = row[0] if row else "GENESIS"
            ts = now_epoch()
            ver = (plugin_version or "").strip()
            payload = f"{prev}|{ts}|{actor}|{action}|{claim_id}|{detail}"
            if ver:
                payload += f"|{ver}"
            h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            self._db.execute(
                "INSERT INTO audit(ts,actor,action,claim_id,detail,prev_hash,hash,"
                "plugin_version) VALUES (?,?,?,?,?,?,?,?)",
                (ts, actor, action, claim_id, detail, prev, h, ver),
            )
            # Commit BEFORE releasing the lock: the next writer must
            # see this row as the tail, not read the old tail.
            self._db.commit()
        return h

    def audit_verify(self, known_historic_breaks=None) -> dict:
        """Segment-aware chain verification with break annotation.

        One historic break (a writer race at an old sequence) must
        not blind verification forever: keep walking past it, record
        every break + hash mismatch, report the last segment
        separately. History is NOT rewritten. Legacy keys
        (ok/broken_at_seq/entries) are kept; ``ok`` stays False while
        any break exists, historic or not.

        Batch D (C4/C13): breaks the operator has annotated as known
        historic (argument, or MAYO_KNOWN_AUDIT_BREAKS env, e.g.
        "12428") are split from NEW breaks. ``alarm`` is True only
        for new breaks or hash mismatches — a known historic break
        alone is a documented warning, not a permanent critical
        alarm nobody can distinguish from tampering.
        """
        rows = self._db.execute(
            "SELECT seq,ts,actor,action,claim_id,detail,prev_hash,hash,"
            "plugin_version FROM audit ORDER BY seq"
        ).fetchall()
        prev = "GENESIS"
        breaks: list[int] = []
        hash_mismatches: list[int] = []
        segment_start = rows[0][0] if rows else None
        for seq, ts, actor, action, cid, detail, ph, h, ver in rows:
            if ph != prev:
                breaks.append(seq)
                segment_start = seq
            payload = f"{ph}|{ts}|{actor}|{action}|{cid}|{detail}"
            if ver:
                payload += f"|{ver}"
            expect = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if expect != h:
                hash_mismatches.append(seq)
            prev = h
        last_segment_entries = (
            sum(1 for r in rows if segment_start is not None and r[0] >= segment_start)
            if rows
            else 0
        )
        last_segment_mismatch = [
            s
            for s in hash_mismatches
            if segment_start is not None and s >= segment_start
        ]
        if known_historic_breaks is None:
            env = os.environ.get("MAYO_KNOWN_AUDIT_BREAKS", "")
            known_historic_breaks = {
                int(x) for x in re.split(r"[,\s]+", env) if x.strip().isdigit()
            }
        known = [b for b in breaks if b in set(known_historic_breaks)]
        new_breaks = [b for b in breaks if b not in set(known_historic_breaks)]
        result = {
            "ok": not breaks and not hash_mismatches,
            "entries": len(rows),
            "breaks": breaks,
            "known_historic_breaks": known,
            "new_breaks": new_breaks,
            "alarm": bool(new_breaks or hash_mismatches),
            "ok_except_known_historic": not new_breaks and not hash_mismatches,
            "hash_mismatches": hash_mismatches,
            "segments": len(breaks) + (1 if rows else 0),
            "last_segment_start_seq": segment_start,
            "last_segment_entries": last_segment_entries,
            "last_segment_ok": not last_segment_mismatch,
        }
        if breaks:
            result["broken_at_seq"] = breaks[0]
        return result

    # -- deterministic file write ------------------------------------------
    def _write_claim_file(self, path: Path, fm: dict, body: str) -> None:
        """Atomic write + re-parse + validate. Raises MemoryError: no write."""
        text = emit_frontmatter(fm) + "\n" + body.strip() + "\n"
        if len(text.encode("utf-8")) > MAX_FILE_BYTES:
            raise MayoMemoryError(f"write: file would exceed {MAX_FILE_BYTES} bytes")
        validate_claim(fm, body, expect_id=fm["id"])
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.chmod(0o644)
            # Re-parse what was actually written, from disk.
            fm2, body2 = parse_frontmatter(tmp.read_text(encoding="utf-8"))
            validate_claim(fm2, body2, expect_id=fm["id"])
            if fm2 != fm or body2.strip() != body.strip():
                raise MayoMemoryError("write: re-parse mismatch (round-trip failed)")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _read_claim_file(self, path: Path) -> tuple[dict, str]:
        fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        validate_claim(fm, body)
        return fm, body

    def _claim_path(self, cid: str, scope: str, archived: bool = False) -> Path:
        base = self.vault / ("archive" if archived else "claims") / scope
        return base / (cid.split("/", 1)[1] + ".md")

    def _upsert_index(self, fm: dict, body: str, path: Path):
        self._db.execute(
            "INSERT OR REPLACE INTO claims(id,ckey,subject,relation,scope,status,"
            " path,created,updated,confidence,superseded_by,supersedes,last_verified)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fm["id"],
                claim_key(fm["scope"], fm["subject"], fm["relation"]),
                fm["subject"],
                fm["relation"],
                fm["scope"],
                fm["status"],
                str(path),
                fm["created"],
                fm["updated"],
                float(fm["confidence"]),
                fm["superseded_by"] or "",
                json.dumps(fm["supersedes"], ensure_ascii=False),
                fm["last_verified"],
            ),
        )
        self._db.execute("DELETE FROM claims_fts WHERE id=?", (fm["id"],))
        self._db.execute(
            "INSERT INTO claims_fts(id,subject,relation,body) VALUES (?,?,?,?)",
            (fm["id"], fm["subject"], fm["relation"], body.strip()),
        )
        self._db.commit()

    def _remove_from_index(self, cid: str):
        self._db.execute("DELETE FROM claims WHERE id=?", (cid,))
        self._db.execute("DELETE FROM claims_fts WHERE id=?", (cid,))
        self._db.commit()

    # -- public API ----------------------------------------------------------
    def remember(
        self,
        subject: str,
        relation: str,
        object_text: str,
        scope: str = "semantic",
        source: str = "user:direct",
        evidence: str = "",
        origin: str = "user",
        confidence: float = 0.8,
        verb: str = "assert",
        confirm_delete: bool = False,
        revise_id: str | None = None,
    ) -> dict:
        """ADD / SUPERSEDE / MERGE-request / NOOP / REVISE per explicit verb.

        verb: 'assert' (new fact, supersede on conflict),
              'revise' (wording only, same meaning — never a world change).
        No similarity is computed anywhere; identity is the exact key.

        Scope `preference` is plural: one (subject, relation) may
        hold many live claims with different objects — "likes tea"
        and "likes coffee" coexist as siblings instead of overwriting
        each other. An assert with a different object in preference
        scope ADDs a sibling (like episodic), it does not SUPERSEDE.
        Removing one preference still takes an explicit
        memory_supersede (reason + evidence + destructive guard).
        `revise_id` names the claim being revised when more than one
        live claim shares a key (used by store.revise); without it, a
        revise over a plural key is rejected as ambiguous.
        """
        if scope not in SCOPES:
            raise MayoMemoryError(f"remember: bad scope {scope!r}")
        if not norm_text(subject) or not norm_text(relation):
            raise MayoMemoryError("remember: subject and relation must be non-empty")
        if not object_text or not object_text.strip():
            raise MayoMemoryError("remember: object text must be non-empty")
        if not evidence or not evidence.strip():
            raise MayoMemoryError("remember: evidence is required (evidence gate)")
        if origin not in ("user", "agent", "dream"):
            raise MayoMemoryError(f"remember: bad origin {origin!r}")
        if verb not in ("assert", "revise"):
            raise MayoMemoryError(f"remember: bad verb {verb!r}")
        if not (0.0 <= confidence <= 1.0):
            raise MayoMemoryError("remember: confidence must be 0.0–1.0")
        # Destructive guard: an object that voids the fact must not
        # enter through any write path without confirm_delete.
        check_not_destructive(object_text, confirm_delete=confirm_delete)

        key = claim_key(scope, subject, relation)
        rows = self._db.execute(
            "SELECT id,status,path FROM claims WHERE ckey=? AND status IN"
            " ('draft','confirmed') ORDER BY updated DESC",
            (key,),
        ).fetchall()
        ts = now_epoch()
        # A confirmed assert tombstone is also deprecated, not a
        # live draft (see supersede()).
        if is_destructive_object(object_text):
            status = "deprecated"
        else:
            status = "confirmed" if origin == "user" else "draft"
        ai_generated = origin in ("agent", "dream")

        if not rows:
            cid = claim_id(scope, subject, relation)
            if self._db.execute("SELECT 1 FROM claims WHERE id=?", (cid,)).fetchone():
                cid = f"{cid}-{ts}"
            fm = {
                "id": cid,
                "subject": subject.strip(),
                "relation": relation.strip(),
                "scope": scope,
                "status": status,
                "created": ts,
                "updated": ts,
                "source": source,
                "evidence": evidence.strip(),
                "confidence": confidence,
                "last_verified": ts,
                "supersedes": [],
                "superseded_by": None,
                "ai_generated": ai_generated,
            }
            path = self._claim_path(cid, scope)
            self._write_claim_file(path, fm, object_text)
            self._upsert_index(fm, object_text, path)
            self._audit(origin, "ADD", cid, f"key={key}")
            self._db.commit()
            return {"decision": "ADD", "id": cid, "status": status, "path": str(path)}

        # Plural key: newest live claim first (deterministic —
        # previously fetchone without ORDER, an arbitrary row when
        # there was more than one).
        cid_old, status_old, path_old = rows[0]
        fm_old, body_old = self._read_claim_file(Path(path_old))
        # NOOP: the SAME object already lives in one sibling —
        # refresh that sibling's stamp, do not add a duplicate.
        for _cid, _status, _path in rows:
            _fm, _body = self._read_claim_file(Path(_path))
            if norm_text(_body) == norm_text(object_text):
                cid_old, status_old, path_old = _cid, _status, _path
                fm_old, body_old = _fm, _body
                break
        if norm_text(body_old) == norm_text(object_text):
            # Same fact restated: NOOP, but refresh verification stamp.
            fm_old["last_verified"] = ts
            fm_old["updated"] = ts
            self._write_claim_file(Path(path_old), fm_old, body_old)
            self._upsert_index(fm_old, body_old, Path(path_old))
            self._audit(origin, "NOOP", cid_old, "identical restatement")
            self._db.commit()
            return {
                "decision": "NOOP",
                "id": cid_old,
                "status": status_old,
                "reason": "identical fact already stored",
            }

        if verb == "revise":
            # Wording improves; the world did not change. Keep id + window.
            # Old wording is kept in the audit log, not appended to the
            # claim file (8 KiB cap; history must not bloat the fact).
            # Plural key: revise targets ONE claim — revise_id (from
            # store.revise, which knows the id) wins; without it and
            # with >1 live claims, refuse (ambiguous: the agent must
            # use memory_revise with an explicit id).
            if revise_id is not None:
                _target = [r for r in rows if r[0] == revise_id]
                if not _target:
                    raise MayoMemoryError(
                        f"remember: revise_id {revise_id!r} is not a live "
                        f"claim under key={key}"
                    )
                cid_old, status_old, path_old = _target[0]
                fm_old, body_old = self._read_claim_file(Path(path_old))
            elif len(rows) > 1:
                raise MayoMemoryError(
                    "remember: revise is ambiguous — "
                    f"{len(rows)} live claims share key={key}; "
                    "use memory_revise with the claim id"
                )
            fm_old["updated"] = ts
            fm_old["last_verified"] = ts
            self._write_claim_file(Path(path_old), fm_old, object_text)
            self._upsert_index(fm_old, object_text, Path(path_old))
            self._audit(
                origin,
                "REVISE",
                cid_old,
                f"wording only; was={body_old.strip()[:120]!r}",
            )
            self._db.commit()
            return {"decision": "REVISE", "id": cid_old, "status": status_old}

        # verb == assert, conflicting object: scope conflict rules (3.3).
        if scope == "episodic":
            # Episodic: add timestamped, never overwrite history.
            cid = claim_id(scope, subject, relation) + f"-{ts}"
            fm = {
                "id": cid,
                "subject": subject.strip(),
                "relation": relation.strip(),
                "scope": scope,
                "status": status,
                "created": ts,
                "updated": ts,
                "source": source,
                "evidence": evidence.strip(),
                "confidence": confidence,
                "last_verified": ts,
                "supersedes": [],
                "superseded_by": None,
                "ai_generated": ai_generated,
            }
            path = self._claim_path(cid, scope)
            self._write_claim_file(path, fm, object_text)
            self._upsert_index(fm, object_text, path)
            self._audit(
                origin, "ADD", cid, f"episodic sibling of {cid_old} (history kept)"
            )
            self._db.commit()
            return {
                "decision": "ADD",
                "id": cid,
                "status": status,
                "reason": "episodic: timestamped sibling, history kept",
                "sibling_of": cid_old,
            }
        if scope == "preference":
            # PLURAL preference (root cause): liking tea and liking
            # coffee are two preferences that can live together — an
            # assert with a different object ADDS a sibling, it does
            # not overwrite the old one. Siblings do not supersede
            # each other (supersedes=[]); retracting one preference
            # still goes through an explicit supersede on its id.
            # Remainder: two CONTRADICTORY comparative preferences
            # (coffee over tea vs tea over coffee) can live together
            # — recall shows both; the agent resolves it with an
            # explicit supersede (a recorded limit, not silent).
            cid = claim_id(scope, subject, relation) + f"-s{ts}"
            fm = {
                "id": cid,
                "subject": subject.strip(),
                "relation": relation.strip(),
                "scope": scope,
                "status": status,
                "created": ts,
                "updated": ts,
                "source": source,
                "evidence": evidence.strip(),
                "confidence": confidence,
                "last_verified": ts,
                "supersedes": [],
                "superseded_by": None,
                "ai_generated": ai_generated,
            }
            path = self._claim_path(cid, scope)
            self._write_claim_file(path, fm, object_text)
            self._upsert_index(fm, object_text, path)
            self._audit(
                origin, "ADD", cid, f"preference sibling of {cid_old} (both live)"
            )
            self._db.commit()
            return {
                "decision": "ADD",
                "id": cid,
                "status": status,
                "reason": "preference: sibling added, both preferences live",
                "sibling_of": cid_old,
            }
        if scope == "procedural":
            raise MayoMemoryError(
                "remember: procedural claims almost never change — "
                "superseding one needs an explicit supersede call with a reason, "
                f"not an assert (existing: {cid_old})"
            )
        # semantic / identity: SUPERSEDE (world changed).
        return self.supersede(
            cid_old,
            object_text,
            reason="world changed (assert)",
            evidence=evidence,
            source=source,
            origin=origin,
            confidence=confidence,
            confirm_delete=confirm_delete,
        )

    def supersede(
        self,
        claim_id_old: str,
        new_object: str,
        reason: str,
        evidence: str,
        source: str = "agent",
        origin: str = "agent",
        confidence: float = 0.8,
        confirm_delete: bool = False,
    ) -> dict:
        if not reason or not reason.strip():
            raise MayoMemoryError("supersede: reason is required")
        if not evidence or not evidence.strip():
            raise MayoMemoryError("supersede: evidence is required (evidence gate)")
        try:
            check_not_destructive(
                new_object, reason=reason, confirm_delete=confirm_delete
            )
        except MemoryError as exc:
            # Audit trace for a refused destructive attempt (P0: the
            # attempt must be visible in the audit, not vanish
            # silently).
            try:
                self._audit(
                    origin,
                    "SUPERSEDE_BLOCKED",
                    claim_id_old,
                    f"blocked destructive supersede; reason={reason[:120]}",
                )
                self._db.commit()
            except Exception:
                pass
            raise exc
        row = self._db.execute(
            "SELECT id,status,path,scope,subject,relation FROM claims WHERE id=?",
            (claim_id_old,),
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"supersede: unknown claim {claim_id_old!r}")
        cid_old, status_old, path_old, scope, subject, relation = row
        if status_old == "superseded":
            raise MayoMemoryError(f"supersede: {claim_id_old!r} already superseded")
        ts = now_epoch()
        fm_old, body_old = self._read_claim_file(Path(path_old))
        cid_new = claim_id(scope, subject, relation) + f"-s{ts}"
        # A confirmed destructive supersede (a deleted tombstone)
        # produces a DEPRECATED claim, not a live draft — a live
        # tombstone answered preference questions as a deleted fact
        # (measured live). The file is still written for the trace;
        # it never recalls as a fact.
        if is_destructive_object(new_object):
            status = "deprecated"
        else:
            status = "confirmed" if origin == "user" else "draft"
        fm_new = {
            "id": cid_new,
            "subject": subject,
            "relation": relation,
            "scope": scope,
            "status": status,
            "created": ts,
            "updated": ts,
            "source": source,
            "evidence": evidence.strip(),
            "confidence": confidence,
            "last_verified": ts,
            "supersedes": [cid_old],
            "superseded_by": None,
            "ai_generated": origin in ("agent", "dream"),
        }
        path_new = self._claim_path(cid_new, scope)
        self._write_claim_file(path_new, fm_new, new_object)
        # Archive the old claim: status superseded, moved, STILL indexed.
        fm_old["status"] = "superseded"
        fm_old["superseded_by"] = cid_new
        fm_old["updated"] = ts
        path_arch = self._claim_path(cid_old, scope, archived=True)
        self._write_claim_file(path_arch, fm_old, body_old)
        Path(path_old).unlink(missing_ok=True)
        self._upsert_index(fm_new, new_object, path_new)
        self._upsert_index(fm_old, body_old, path_arch)
        self._audit(
            origin, "SUPERSEDE", cid_new, f"supersedes {cid_old}; reason={reason[:200]}"
        )
        # CONFLICT record (perbaikan-AB, 0.3.10): when the old
        # and the new claim come from DIFFERENT sources, the two sources
        # disagreed about this fact — that disagreement is a first-class
        # event, not something to infer later from a bare SUPERSEDE row.
        # Winner rule (deterministic, documented): the NEWEST explicit
        # correction wins — reason + evidence were required for the
        # write, and the old value stays archived + searchable, so the
        # decision is reversible and auditable. No source hierarchy is
        # invented: Mayo has no authenticated source identity (the
        # reviewer/source strings are asserted, not verified), so a
        # priority rule on origin would be false precision. Same-source
        # supersedes are plain corrections, not conflicts.
        old_source = str(fm_old.get("source") or "")
        new_source = str(fm_new.get("source") or "")
        if old_source and new_source and old_source != new_source:
            self._audit(
                origin,
                "CONFLICT",
                cid_new,
                f"old_source={old_source} new_source={new_source} "
                f"old={body_old.strip()[:100]!r} "
                f"new={new_object.strip()[:100]!r} "
                "winner=new (recency: newest explicit correction "
                "with reason+evidence supersedes; old value archived)",
            )
        self._db.commit()
        return {
            "decision": "SUPERSEDE",
            "id": cid_new,
            "status": status,
            "supersedes": cid_old,
            "archived_at": str(path_arch),
            "old_status": "superseded",
        }

    def revise(
        self,
        cid: str,
        new_text: str,
        reason: str,
        origin: str = "agent",
        confirm_delete: bool = False,
    ) -> dict:
        row = self._db.execute(
            "SELECT path,scope,subject,relation FROM claims WHERE id=? AND status"
            " IN ('draft','confirmed')",
            (cid,),
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"revise: unknown or inactive claim {cid!r}")
        if not new_text.strip():
            raise MayoMemoryError("revise: new text must be non-empty")
        path, scope, subject, relation = row
        return self.remember(
            subject,
            relation,
            new_text,
            scope=scope,
            source="revise",
            evidence=f"revise:{cid}:{reason[:80]}",
            origin=origin,
            verb="revise",
            revise_id=cid,
            confirm_delete=confirm_delete,
        )

    def merge(
        self,
        id_a: str,
        id_b: str,
        combined_text: str,
        reason: str,
        evidence: str,
        origin: str = "agent",
    ) -> dict:
        """MERGE two claims into one combined claim; both old ones archived."""
        rows = {
            r[0]: r
            for r in self._db.execute(
                "SELECT id,status,path,scope,subject,relation FROM claims"
                " WHERE id IN (?,?)",
                (id_a, id_b),
            ).fetchall()
        }
        if len(rows) != 2:
            raise MayoMemoryError("merge: both claims must exist")
        if not reason.strip() or not evidence.strip():
            raise MayoMemoryError("merge: reason and evidence are required")
        # Destructive guard: a combination that voids the fact is
        # as dangerous as a destructive supersede.
        check_not_destructive(combined_text, reason=reason)
        ts = now_epoch()
        first = rows[id_a]
        scope, subject = first[3], first[4]
        cid_new = claim_id(scope, subject, "merged") + f"-m{ts}"
        fm_new = {
            "id": cid_new,
            "subject": subject,
            "relation": "merged",
            "scope": scope,
            "status": "draft" if origin != "user" else "confirmed",
            "created": ts,
            "updated": ts,
            "source": "merge",
            "evidence": evidence.strip(),
            "confidence": 0.8,
            "last_verified": ts,
            "supersedes": [id_a, id_b],
            "superseded_by": None,
            "ai_generated": origin != "user",
        }
        path_new = self._claim_path(cid_new, scope)
        self._write_claim_file(path_new, fm_new, combined_text)
        for cid in (id_a, id_b):
            _, st, p, sc, _, _ = rows[cid]
            fm_old, body_old = self._read_claim_file(Path(p))
            fm_old["status"] = "superseded"
            fm_old["superseded_by"] = cid_new
            fm_old["updated"] = ts
            p_arch = self._claim_path(cid, sc, archived=True)
            self._write_claim_file(p_arch, fm_old, body_old)
            Path(p).unlink(missing_ok=True)
            self._upsert_index(fm_old, body_old, p_arch)
        self._upsert_index(fm_new, combined_text, path_new)
        self._audit(origin, "MERGE", cid_new, f"merged {id_a} + {id_b}: {reason[:200]}")
        self._db.commit()
        return {
            "decision": "MERGE",
            "id": cid_new,
            "supersedes": [id_a, id_b],
            "archived": [id_a, id_b],
        }

    def recall(
        self,
        query: str,
        scope: str | None = None,
        include_superseded: bool = False,
        limit: int = 10,
        gate_tokens: list[str] | None = None,
    ) -> list[dict]:
        """Keyword recall (FTS5, 0 model calls). Pinned claims first.

        Each result carries ``stale`` (0.3.10): True when the claim
        passed its scope half-life (HALF_LIFE_DAYS) without
        re-verification. Stale is a LABEL, not a filter — a stale fact
        stays recallable (no silent decay: forgetting must be explicit,
        via supersede/deprecate, never by age alone — the external
        lesson: dateless, silently-aging recall is what made the user's old
        bank untrustworthy). Light dream already proposes reverify for
        stale claims; the label lets the agent and the reviewer SEE the
        staleness instead of guessing. Identity scope never goes stale.
        """
        q = (query or "").strip()
        if not q:
            raise MayoMemoryError("recall: query must be non-empty")
        # FTS5 phrase per token, OR-combined: a multi-word query must match
        # ANY token, not the exact phrase (a phrase query would return
        # nothing for "the user's laptop" unless those words are adjacent).
        # 0.3.10: function words are dropped (shared STOPWORDS, same set
        # the hook path uses) — before this, "di"/"apa"/"yang" in a vague
        # question ranked on noise and buried the right claim (benchmark
        # paraphrase, measured). A query of only function
        # words keeps the old whole-string fallback.
        tokens = [
            t
            for t in re.findall(r"[\w]+", q, re.UNICODE)
            if len(t) >= 2 and t.lower() not in STOPWORDS
        ]
        if not tokens:
            tokens = [t for t in re.findall(r"[\w]+", q, re.UNICODE) if len(t) >= 2]
        if not tokens:
            tokens = [q]
        # A bare year token ("2026") matches almost every dated
        # episodic claim and pulls irrelevant claims in as facts (a
        # real audit query about November 2026 meeting notes
        # returned 9 Bitcoin claims). A year is not question content.
        _non_year = [t for t in tokens if not re.fullmatch(r"(?:19|20)\d\d", t)]
        if _non_year:
            tokens = _non_year
        # The relevance gate judges the caller's ORIGINAL content
        # tokens when given (the hook path sends a suffix-expanded +
        # EN-bridge query; judging expansion variants as separate
        # tokens dilutes the gate — measured: injection-path
        # contamination rose again 2->5/22).
        if gate_tokens:
            base_tokens = [
                t.lower()
                for t in gate_tokens
                if len(t) >= 2
                and t.lower() not in STOPWORDS
                and not re.fullmatch(r"(?:19|20)\d\d", t)
            ] or [t.lower() for t in tokens]
        else:
            base_tokens = [t.lower() for t in tokens]
        # 0.3.11: suffix expansion — each token also matches its base
        # form (normalize_token: warnanya->warna, belajarku->belajar).
        # FTS5 matches whole tokens only, so without this a query token
        # "warnanya" never matched a claim whose relation is "warna"
        # (live ask-07 regression,: the confirmed cupang
        # claim was missed while 4 literal-"warnanya" noise claims
        # ranked above it). The raw token is KEPT, so a literal
        # "warnanya" claim still matches; the base form is ADDED.
        # Mirrors recall.py expand_query_tokens (hook path) — the two
        # paths must not diverge again (same class as the 0.3.10
        # stopword divergence). Expansion runs AFTER stopword
        # filtering, so function words are never expanded.
        # Root variants for expansion + the relevance gate. Suffixes
        # alone (normalize_token) miss prefixed paraphrases (learn /
        # cooking variants in Indonesian). Variants: the token, the
        # suffix-normal form, common prefixes stripped then
        # normalised again, + a small curated synonym set
        # (recommendation #7 — the list is deliberately short and
        # explicit).
        _SYNONYMS = {
            "masak": {"makan"},
            "makan": {"masak"},
            "pedas": {"menyengat"},
            "menyengat": {"pedas"},
            "kripto": {"bitcoin"},
            "bitcoin": {"kripto"},
        }
        _PREFIXES = (
            "meng",
            "meny",
            "peng",
            "peny",
            "men",
            "mem",
            "pen",
            "pem",
            "ber",
            "ter",
            "me",
            "pe",
            "be",
            "di",
            "ke",
            "se",
        )

        def _variants(tok: str) -> set[str]:
            tok = tok.lower()
            out = {tok, normalize_token(tok).lower()}
            # Strip prefix + suffix ourselves: normalize_token alone
            # misses prefixed/suffixed root equivalences in
            # Indonesian (it can over-strip a cooking root).
            roots = {tok}
            for pref in _PREFIXES:
                if tok.startswith(pref) and len(tok) - len(pref) >= 3:
                    roots.add(tok[len(pref) :])
                    break
            for root in list(roots):
                for suf in ("nya", "kan", "an", "ku", "mu", "i"):
                    if root.endswith(suf) and len(root) - len(suf) >= 3:
                        roots.add(root[: -len(suf)])
                        break
            for root in roots:
                out.add(root)
                out.add(normalize_token(root).lower())
            for v in list(out):
                out |= _SYNONYMS.get(v, set())
            return {v for v in out if len(v) >= 2}

        expanded: list[str] = []
        seen: set[str] = set()
        for t in tokens:
            for v in sorted(_variants(t)):
                if v not in seen:
                    seen.add(v)
                    expanded.append(v)
        tokens = expanded
        phrase = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)
        sql = (
            "SELECT c.id,c.subject,c.relation,c.scope,c.status,c.path,"
            " c.updated,c.confidence,c.superseded_by,c.last_verified,"
            " snippet(claims_fts,3,'[',']','…',24), rank FROM claims_fts"
            " JOIN claims c ON c.id=claims_fts.id"
            " WHERE claims_fts MATCH ?"
        )
        args: list = [phrase]
        if scope:
            sql += " AND c.scope=?"
            args.append(scope)
        if not include_superseded:
            sql += " AND c.status IN ('draft','confirmed')"
        else:
            # include_superseded opens the ARCHIVE (superseded), not
            # deprecated. Deprecated = explicitly forgotten;
            # presenting it again (especially as FACT on the history
            # path) would undo that forgetting decision.
            sql += " AND c.status IN ('draft','confirmed','superseded')"
        sql += " ORDER BY rank LIMIT ?"
        # The relevance threshold below filters after the fetch;
        # take more candidates so relevant results beyond the raw
        # top-limit are not lost before gating.
        fetch_limit = (
            max(1, min(limit * 4, 50))
            if len(base_tokens) >= 2
            else max(1, min(limit, 50))
        )
        args.append(fetch_limit)
        try:
            rows = self._db.execute(sql, args).fetchall()
        except sqlite3.Error:
            # FTS5 syntax edge: fall back to LIKE (still deterministic).
            like = f"%{q}%"
            rows = self._db.execute(
                (
                    "SELECT c.id,c.subject,c.relation,c.scope,c.status,c.path, "
                    "c.updated,c.confidence,c.superseded_by,c.last_verified,'',0.0 "
                    "FROM claims c WHERE (c.subject LIKE ? OR c.relation LIKE ?)"
                )
                + (" AND c.scope=?" if scope else "")
                + (
                    " AND c.status IN ('draft','confirmed')"
                    if not include_superseded
                    else " AND c.status IN ('draft','confirmed','superseded')"
                )
                + " LIMIT ?",
                [like, like] + ([scope] if scope else []) + [max(1, min(limit, 50))],
            ).fetchall()
        pins = self.pins()
        now = now_epoch()
        out = []
        for r in rows:
            hl = HALF_LIFE_DAYS.get(r[3])
            last_verified = r[9] if len(r) > 9 and r[9] is not None else r[6]
            stale = bool(
                hl is not None
                and last_verified is not None
                and (now - int(last_verified)) > hl * 86400
            )
            d = {
                "id": r[0],
                "subject": r[1],
                "relation": r[2],
                "scope": r[3],
                "status": r[4],
                "path": r[5],
                "updated": r[6],
                "confidence": r[7],
                "superseded_by": r[8] or None,
                "last_verified": last_verified,
                "stale": stale,
                "snippet": r[10],
                "rank": r[11],
                "pinned": r[0] in pins,
            }
            # (0.3.13): surface the claim file's
            # evidence/source + parsed group/author attribution in the
            # payload (before this, recall dropped evidence entirely —
            # the agent could not see which GROUP a mined FB claim came
            # from without opening the file, and concluded the group
            # had no claims at all). Empty strings when absent.
            if Path(r[5]).exists():
                fm, fm_body = self._read_claim_file(Path(r[5]))
            else:
                fm, fm_body = {}, ""
            d["claim"] = fm_body.strip()
            d["evidence"] = str(fm.get("evidence") or "")
            d["source"] = str(fm.get("source") or "")
            d.update(parse_evidence_attribution(d["evidence"]))
            out.append(d)
        # Relevance threshold: a measured 40-query battery found
        # 41% of should-be-empty queries contaminated with irrelevant
        # claims, rooted in OR-token matching with no threshold (one
        # common token was enough). Multi-token query: a result must
        # match >=2 distinct content tokens, OR 1 rare token
        # (document frequency <=2 in the live+archive index). An
        # explicit one-token query ("bitcoin") is not gated — the
        # user really is asking about that word. Pinned always
        # passes (explicit).
        if len(base_tokens) >= 2 and out:
            df: dict[str, int] = {}
            for tok in base_tokens:
                ors = " OR ".join(
                    '"' + v.replace('"', '""') + '"' for v in _variants(tok)
                )
                try:
                    df[tok] = self._db.execute(
                        "SELECT COUNT(*) FROM claims_fts JOIN claims c"
                        " ON c.id=claims_fts.id WHERE claims_fts MATCH ?"
                        " AND c.status IN ('draft','confirmed','superseded')",
                        (ors,),
                    ).fetchone()[0]
                except sqlite3.Error:
                    df[tok] = 999
            kept = []
            for d in out:
                if d["pinned"]:
                    kept.append(d)
                    continue
                # Gate text includes evidence + id: group/account
                # attribution lives in the evidence (a battery case
                # was lost because the gate only read the body).
                text_tokens = set()
                for w in re.findall(
                    r"[\w]+",
                    f"{d['id']} {d['subject']} {d['relation']} "
                    f"{d['claim']} {d.get('evidence') or ''}",
                    re.UNICODE,
                ):
                    text_tokens |= _variants(w)
                matched = [tok for tok in base_tokens if _variants(tok) & text_tokens]
                if len(matched) >= 2 or any(df.get(t, 999) <= 2 for t in matched):
                    kept.append(d)
            out = kept
        # Ranking (0.3.10 fix, found by the 0310 benchmark): relevance
        # FIRST, status only as a tie-break. The old sort key
        # (pinned, status != confirmed) demoted EVERY draft below EVERY
        # confirmed claim regardless of FTS rank — so an agent-applied
        # correction (origin=agent -> draft, the realistic path for a
        # user correction flowing through the tools) always lost to any
        # confirmed claim sharing two tokens ("tes"+"warnanya"), and the
        # update category scored Hit@1 0/6 while Hit@5 was 6/6. FTS5
        # rank is negative bm25 (lower = better); the SQL already
        # orders by it, and this sort must preserve that order.
        out.sort(
            key=lambda d: (
                not d["pinned"],
                d.get("rank", 0.0),
                d["status"] != "confirmed",
            )
        )
        return out[: max(1, min(limit, 50))]

    def conflicts(self, limit: int = 20) -> list[dict]:
        """Recorded fact conflicts (newest first): two different sources
        disagreed about one fact; the newest explicit correction won
        (see supersede). The old value is NOT here — it is archived and
        searchable via recall(include_superseded=True); this list is the
        decision log of which source won and why."""
        rows = self._db.execute(
            "SELECT seq,ts,actor,action,claim_id,detail FROM audit"
            " WHERE action='CONFLICT' ORDER BY seq DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [
            {
                "seq": r[0],
                "ts": r[1],
                "actor": r[2],
                "action": r[3],
                "claim_id": r[4],
                "detail": r[5],
            }
            for r in rows
        ]

    def get(self, cid: str) -> dict:
        row = self._db.execute(
            "SELECT id,subject,relation,scope,status,path,created,updated,"
            " confidence,superseded_by,supersedes FROM claims WHERE id=?",
            (cid,),
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"get: unknown claim {cid!r}")
        fm, body = self._read_claim_file(Path(row[5]))
        d = dict(
            zip(
                (
                    "id",
                    "subject",
                    "relation",
                    "scope",
                    "status",
                    "path",
                    "created",
                    "updated",
                    "confidence",
                    "superseded_by",
                    "supersedes",
                ),
                row,
                strict=False,
            )
        )
        d["supersedes"] = json.loads(d["supersedes"] or "[]")
        d["claim"] = body.strip()
        d["frontmatter"] = fm
        return d

    # -- pins (pin_context, 3.3) --------------------------------------------
    def pins(self) -> set[str]:
        p = self.vault / "pins.md"
        if not p.exists():
            return set()
        out = set()
        for line in p.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^- \[([ x])\] (\S+)\s*$", line.strip())
            if m and m.group(1) == "x":
                out.add(m.group(2))
        return out

    def pin(self, cid: str, actor: str = "agent") -> dict:
        if not self._db.execute(
            "SELECT 1 FROM claims WHERE id=? AND status IN ('draft','confirmed')",
            (cid,),
        ).fetchone():
            raise MayoMemoryError(f"pin: unknown or inactive claim {cid!r}")
        p = self.vault / "pins.md"
        lines = (
            p.read_text(encoding="utf-8").splitlines()
            if p.exists()
            else ["# Pinned context (pin_context — survives compression)", ""]
        )
        if not any(cid in ln for ln in lines):
            lines.append(f"- [x] {cid}")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._audit(actor, "PIN", cid, "pinned into context")
        self._db.commit()
        return {"pinned": cid, "pins": sorted(self.pins())}

    def unpin(self, cid: str, actor: str = "agent") -> dict:
        p = self.vault / "pins.md"
        if p.exists():
            lines = [
                ln for ln in p.read_text(encoding="utf-8").splitlines() if cid not in ln
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._audit(actor, "UNPIN", cid, "unpinned")
        self._db.commit()
        return {"unpinned": cid, "pins": sorted(self.pins())}

    # -- lifecycle: confirm / deprecate (hardening) -----
    # Finding: a claim's status is set ONLY at birth ("confirmed" iff
    # origin == "user", else "draft") and no tool, CLI command, or dream
    # path ever moved draft -> confirmed — while the deep-dream pass
    # proposes "confirm-or-deprecate" for drafts older than 7 days, and
    # adopt() on such a proposal only refreshes last_verified (it never
    # flips the status). So "confirm-or-deprecate" was a dangling
    # promise and a human reviewer had no path at all.
    # Verdict: the ABSENCE of an agent path is correct by design (the
    # agent must never self-confirm its own writing — confirmed means
    # "a human said so / a human checked it"). The gap was the missing
    # HUMAN path. These two methods are that path: they are exposed
    # ONLY via the CLI (human-operated), NOT as agent tools — the agent
    # has no terminal in -z anyway, and adding memory_confirm /
    # memory_deprecate tools would let the agent confirm itself,
    # defeating the design. A deprecated claim leaves active recall
    # (like a superseded one) but stays searchable with
    # include_superseded=true, so history is kept, not erased.
    def confirm(self, cid: str, actor: str = "human") -> dict:
        row = self._db.execute(
            "SELECT path,status FROM claims WHERE id=?", (cid,)
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"confirm: unknown claim {cid!r}")
        path, status = row
        if status == "confirmed":
            return {"decision": "NOOP", "id": cid, "reason": "already confirmed"}
        if status not in ("draft",):
            raise MayoMemoryError(
                f"confirm: claim {cid!r} is {status}, only a draft can be confirmed"
            )
        fm, body = self._read_claim_file(Path(path))
        fm["status"] = "confirmed"
        fm["updated"] = now_epoch()
        fm["last_verified"] = now_epoch()
        self._write_claim_file(Path(path), fm, body)
        self._upsert_index(fm, body, Path(path))
        self._audit(actor, "CONFIRM", cid, "human reviewer confirmed draft")
        self._db.commit()
        return {"decision": "CONFIRM", "id": cid, "status": "confirmed"}

    def deprecate(self, cid: str, actor: str = "human", reason: str = "") -> dict:
        row = self._db.execute(
            "SELECT path,status FROM claims WHERE id=?", (cid,)
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"deprecate: unknown claim {cid!r}")
        path, status = row
        if status == "deprecated":
            return {"decision": "NOOP", "id": cid, "reason": "already deprecated"}
        if status not in ("draft", "confirmed"):
            raise MayoMemoryError(
                f"deprecate: claim {cid!r} is {status}, only an active "
                "claim can be deprecated"
            )
        fm, body = self._read_claim_file(Path(path))
        fm["status"] = "deprecated"
        fm["updated"] = now_epoch()
        self._write_claim_file(Path(path), fm, body)
        self._upsert_index(fm, body, Path(path))
        self._audit(
            actor, "DEPRECATE", cid, f"human reviewer deprecated; reason={reason[:200]}"
        )
        self._db.commit()
        return {"decision": "DEPRECATE", "id": cid, "status": "deprecated"}

    def restore(self, cid: str, reason: str, actor: str = "human") -> dict:
        """Return a `superseded` claim to live (draft) status.

        Repair path for a claim displaced by a wrong supersede — for
        example a tea preference superseded by a coffee claim, when
        both are different preferences that can coexist. Restore
        moves the file from archive/ back to claims/, sets status to
        draft (recallable), clears superseded_by, and writes an audit
        RESTORE row. The claim that superseded it is not changed: its
        `supersedes: [tea]` stays as history. Only superseded claims
        can be restored; draft/confirmed is a NOOP; deprecated is
        rejected (that is the reviewer's confirm path, not restore).
        Human-operated (CLI `restore --apply`); no agent tool.
        """
        if not reason or not reason.strip():
            raise MayoMemoryError("restore: reason is required")
        row = self._db.execute(
            "SELECT path,status FROM claims WHERE id=?", (cid,)
        ).fetchone()
        if row is None:
            raise MayoMemoryError(f"restore: unknown claim {cid!r}")
        path, status = row
        if status in ("draft", "confirmed"):
            return {"decision": "NOOP", "id": cid, "reason": "already live"}
        if status != "superseded":
            raise MayoMemoryError(
                f"restore: claim {cid!r} is {status}, only a superseded "
                "claim can be restored"
            )
        fm, body = self._read_claim_file(Path(path))
        ts = now_epoch()
        fm["status"] = "draft"
        fm["superseded_by"] = None
        fm["updated"] = ts
        fm["last_verified"] = ts
        path_new = self._claim_path(cid, fm["scope"])
        self._write_claim_file(path_new, fm, body)
        Path(path).unlink(missing_ok=True)
        self._upsert_index(fm, body, path_new)
        self._audit(
            actor,
            "RESTORE",
            cid,
            f"restored superseded claim as live; reason={reason[:200]}",
        )
        self._db.commit()
        return {
            "decision": "RESTORE",
            "id": cid,
            "status": "draft",
            "path": str(path_new),
        }

    # -- deterministic repairs (/) -------------------------------
    # Human-operated ONLY (CLI dedupe / cleanup-deleted, default
    # dry-run): the agent has no tool for these, by the same design
    # that keeps confirm/deprecate human-only. Both repairs move
    # claims to superseded/deprecated — never delete — so the audit
    # chain and the archive keep the full history.
    def dedupe_duplicates(self, dry_run: bool = True, actor: str = "human") -> dict:
        """Collapse duplicate ACTIVE claims sharing one ckey.

        Measured live: one active pair
        (semantic|payung tes|warna x2, both draft, identical body
        'ungu') — a pre-0.3.7 artefact; the NOOP dedupe in remember()
        has worked since 0.3.7. This is NOT merge(): for identical
        bodies there is nothing to combine — keep the oldest live
        claim, archive the rest as superseded by it (same file move
        merge() uses). Groups whose bodies DIFFER are reported as
        conflicts and left untouched: different values under one key
        need a human supersede judgement, not an automatic pick.
        Returns counts + details; dry_run only reports."""
        rows = self._db.execute(
            "SELECT id,ckey,subject,relation,scope,path,created FROM claims"
            " WHERE status IN ('draft','confirmed')"
            " ORDER BY ckey, created"
        ).fetchall()
        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(r[1], []).append(r)
        deduped: list[dict] = []
        conflicts: list[dict] = []
        siblings: list[dict] = []
        ts = now_epoch()
        for ckey, members in groups.items():
            if len(members) < 2:
                continue
            bodies = {}
            for m in members:
                try:
                    _, body = self._read_claim_file(Path(m[5]))
                    bodies[m[0]] = norm_text(body)
                except Exception as exc:
                    bodies[m[0]] = f"<unreadable: {exc}>"
            if len(set(bodies.values())) > 1:
                # PLURAL preference: several live claims with
                # DIFFERENT objects under one preference key are a
                # VALID state (siblings), not a conflict — do not
                # report them as "needs human supersede".
                if all(m[4] == "preference" for m in members):
                    siblings.append(
                        {
                            "ckey": ckey,
                            "claim_ids": [m[0] for m in members],
                            "reason": "preference siblings — different "
                            "preferences, both live by design",
                        }
                    )
                    continue
                conflicts.append(
                    {
                        "ckey": ckey,
                        "claim_ids": [m[0] for m in members],
                        "reason": "same ckey, different bodies — needs human supersede",
                    }
                )
                continue
            kept = members[0]
            for m in members[1:]:
                deduped.append({"ckey": ckey, "kept": kept[0], "archived": m[0]})
                if dry_run:
                    continue
                fm_old, body_old = self._read_claim_file(Path(m[5]))
                fm_old["status"] = "superseded"
                fm_old["superseded_by"] = kept[0]
                fm_old["updated"] = ts
                p_arch = self._claim_path(m[0], m[4], archived=True)
                self._write_claim_file(p_arch, fm_old, body_old)
                Path(m[5]).unlink(missing_ok=True)
                self._upsert_index(fm_old, body_old, p_arch)
                self._audit(
                    actor,
                    "DEDUPE",
                    m[0],
                    f"duplicate of {kept[0]} under ckey {ckey}; "
                    "identical body, archived",
                )
        if not dry_run:
            self._db.commit()
        return {
            "dry_run": dry_run,
            "deduplicated": deduped,
            "conflicts": conflicts,
            "siblings": siblings,
            "groups": len(deduped) + len(conflicts) + len(siblings),
        }

    def cleanup_deleted_markers(
        self, dry_run: bool = True, actor: str = "human"
    ) -> dict:
        """Deprecate active claims whose body is a deletion marker.

        Measured live: 16 zombie claims whose body starts
        '[dihapus...]' (cleanup emptied the body but
        left the status draft/superseded), so they kept injecting and
        recalling as live facts. Deprecating (via the existing
        deprecate() path, same audit action) removes them from live
        recall while keeping them searchable with
        include_superseded=true — history is kept, not erased.
        Returns the affected ids; dry_run only reports."""
        rows = self._db.execute(
            "SELECT id,path,status FROM claims WHERE status IN ('draft','confirmed')"
        ).fetchall()
        found: list[dict] = []
        for cid, path, status in rows:
            try:
                _, body = self._read_claim_file(Path(path))
            except Exception:
                continue
            # The exact deleted marker without brackets is also a
            # tombstone (2 live ones measured slipping past
            # prefix-only detection).
            if body.strip().startswith("[dihapus") or is_destructive_object(body):
                found.append(
                    {"id": cid, "status": status, "body_head": body.strip()[:80]}
                )
                if not dry_run:
                    self.deprecate(
                        cid,
                        actor=actor,
                        reason="body is a deletion marker left by an "
                        "earlier cleanup; deprecating so it stops "
                        "injecting/recalling as a live fact",
                    )
        return {"dry_run": dry_run, "deprecated": found}

    # -- capture queue (1.3, no model calls) ---------------------------------
    # -- queue lock: the capture queue is a single
    # JSONL file read-modify-rewritten by queue_mark_processed AND
    # appended by queue_session. Two dream() processes at once (the
    # scheduled 03:00 triple firing: hourly light + nightly deep + rem)
    # corrupted it live in repro: queue 277 -> 284 lines (duplicated
    # entries), 2 unparseable lines (lost sessions), 40/40 duplicate
    # proposals. One flock-guarded lockfile serialises every queue
    # read-modify-write AND every append (an append to the pre-replace
    # inode would otherwise be lost by os.replace). flock is released
    # on process death, so no stale-lock handling is needed.
    def _queue_lock(self, timeout: float = 30.0):
        """Context manager: exclusive flock on _staging/queue.lock."""
        import contextlib

        @contextlib.contextmanager
        def _locked():
            q = self.vault / "_staging"
            q.mkdir(parents=True, exist_ok=True)
            lock_path = q / "queue.lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() > deadline:
                            raise MayoMemoryError(
                                f"queue lock timeout after {timeout}s ({lock_path})"
                            ) from None
                        time.sleep(0.05)
                yield
            finally:
                with contextlib.suppress(Exception):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        return _locked()

    def queue_session(self, session_id: str, note: str = "", topic: str = "") -> dict:
        q = self.vault / "_staging" / "queue.jsonl"
        entry = {
            "ts": now_epoch(),
            "session_id": session_id,
            "note": note,
            "topic": topic or "",
            "processed": False,
        }
        with self._queue_lock():
            # Dedupe at enqueue: the on_session_end hook
            # calls this on EVERY session end, so one resumed session
            # was queued up to 15x (measured live). An
            # unprocessed line for the same session already means "not
            # yet triaged" — a second line adds nothing but queue
            # churn (each extra line re-runs the whole dream triage
            # for that session). Return the existing line, append
            # nothing.
            if q.exists():
                for line in q.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if (e.get("session_id") or "") == session_id and not e.get(
                        "processed"
                    ):
                        return {**e, "deduped": True}
            with q.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def queue_pending(self) -> list[dict]:
        q = self.vault / "_staging" / "queue.jsonl"
        if not q.exists():
            return []
        out = []
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
        return [e for e in out if not e.get("processed")]

    def queue_mark_processed(
        self, session_id: str, by: str = "", outcome: str = ""
    ) -> int:
        """Mark every unprocessed queue line for this session processed.

        Stamps when/by/outcome so a later reader can tell the queue entry
        was triaged (into a proposal, or as a duplicate of one) rather
        than silently dropped. Returns lines newly marked."""
        q = self.vault / "_staging" / "queue.jsonl"
        if not q.exists():
            return 0
        n = 0
        with self._queue_lock():
            lines = []
            for line in q.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except Exception:
                    lines.append(line)
                    continue
                if (e.get("session_id") or "") == session_id and not e.get("processed"):
                    e["processed"] = True
                    e["processed_ts"] = now_epoch()
                    e["processed_by"] = by or ""
                    e["processed_outcome"] = outcome or ""
                    n += 1
                lines.append(json.dumps(e, ensure_ascii=False))
            # Atomic replace: the old whole-file
            # write_text truncated the file in place, so a concurrent
            # reader saw a half-written queue and wrote it back short
            # (live repro: queue collapsed to 1 unparseable line).
            tmp = q.parent / (q.name + ".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, q)
        return n

    # -- index rebuild (vault is truth; index is cache) ----------------------
    def rebuild_index(self) -> dict:
        self._db.execute("DELETE FROM claims")
        self._db.execute("DELETE FROM claims_fts")
        n, bad = 0, []
        for base in (self.vault / "claims", self.vault / "archive"):
            for path in sorted(base.rglob("*.md")):
                try:
                    fm, body = self._read_claim_file(path)
                    self._upsert_index(fm, body, path)
                    n += 1
                except Exception as exc:
                    bad.append({"path": str(path), "error": str(exc)})
        self._db.commit()
        return {"indexed": n, "rejected": bad}

    # -- telemetry (computed from log/index, never invented) ------------------
    def status(self) -> dict:
        by_status = dict(
            self._db.execute(
                "SELECT status,COUNT(*) FROM claims GROUP BY status"
            ).fetchall()
        )
        by_scope = dict(
            self._db.execute(
                "SELECT scope,COUNT(*) FROM claims WHERE status IN"
                " ('draft','confirmed') GROUP BY scope"
            ).fetchall()
        )
        audit = self.audit_verify()
        # proposals_pending counts only drafts actually awaiting
        # review (measured 410 files = 359 rejected + 2 deprecated
        # + 49 draft; the 410 figure misled by 8x).
        proposal_files = sorted((self.vault / "proposals").glob("*.md"))
        proposals_draft = 0
        for p in proposal_files:
            try:
                fm, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(fm.get("status") or "") == "draft":
                proposals_draft += 1
        runs = dict(self._db.execute("SELECT kind,last_ts FROM runs").fetchall())
        conflicts_total = self._db.execute(
            "SELECT COUNT(*) FROM audit WHERE action='CONFLICT'"
        ).fetchone()[0]
        return {
            "version": VERSION,
            "vault": str(self.vault),
            "claims_total": sum(by_status.values()),
            "by_status": by_status,
            "by_scope_active": by_scope,
            "pins": sorted(self.pins()),
            "queue_pending": len(self.queue_pending()),
            "proposals_pending": proposals_draft,
            "proposals_total": len(proposal_files),
            "conflicts_total": conflicts_total,
            "audit": audit,
            "last_runs": runs,
            "index_db": str(self.db_path),
        }

    # -- dreaming: deterministic passes (no model calls) ----------------------
    def _session_topics(
        self, session_db, session_ids, transcript_provider=None
    ) -> dict[str, str]:
        """Topic per session id, read-only from state.db (fail-soft).

        Topic = session title when set, else the first user message
        (truncated, single line). Lets a reviewer triage capture
        proposals — including telling test sessions apart from real ones
        by what they actually asked — without opening every session.
        Any failure (missing/unreadable DB, unknown session) yields no
        topic for that session; dream() falls back to the session id.
        Never writes state.db (URI mode=ro).

        When ``transcript_provider`` is given (a callable
        ``session_id -> [(role, content, tool_name)]`` from the
        built-in session_search tool), topics come from there — no
        SQL. The session title is not available from the transcript
        provider (the read shape only carries
        ``session_meta.title`` when present — used when there), so
        the fallback is the first user message.
        """
        out: dict[str, str] = {}
        if transcript_provider is not None:
            for sid in session_ids:
                try:
                    rows = transcript_provider(sid)
                except Exception:
                    continue
                topic = ""
                for role, content, _tool in rows:
                    if role == "user" and (content or "").strip():
                        topic = (content or "").strip()
                        break
                topic = " ".join(str(topic).split())
                if len(topic) > 120:
                    topic = topic[:117].rstrip() + "..."
                if topic:
                    out[sid] = topic
            return out
        if not session_db:
            return out
        try:
            import sqlite3 as _sqlite3

            conn = _sqlite3.connect(f"file:{session_db}?mode=ro", uri=True, timeout=5)
            try:
                for sid in session_ids:
                    try:
                        row = conn.execute(
                            "SELECT title FROM sessions WHERE id=?", (sid,)
                        ).fetchone()
                        topic = (row[0] or "").strip() if row else ""
                        if not topic:
                            m = conn.execute(
                                "SELECT content FROM messages WHERE session_id=?"
                                " AND role='user' ORDER BY timestamp ASC LIMIT 1",
                                (sid,),
                            ).fetchone()
                            topic = (m[0] or "").strip() if m else ""
                        topic = " ".join(str(topic).split())
                        if len(topic) > 120:
                            topic = topic[:117].rstrip() + "..."
                        if topic:
                            out[sid] = topic
                    except Exception:
                        continue
            finally:
                conn.close()
        except Exception:
            return out
        return out

    def _write_proposal(
        self,
        kind: str,
        action: str,
        target: str,
        reason: str,
        evidence: str,
        payload: dict,
        topic: str = "",
    ) -> Path:
        ts = now_epoch()
        # Seconds in the filename, plus a counter if the path is taken:
        # the same (kind, target) re-proposed in the same second must
        # NOT overwrite the previous file (the old minute-only format
        # silently replaced an adopted/deprecated proposal, destroying
        # its adoption record). The id always equals the filename stem.
        base = (
            f"{time.strftime('%Y-%m-%d-%H%M%S', time.gmtime(ts))}-"
            f"{slugify(target)[:40]}-{kind}"
        )
        pid, path, n = base, None, 1
        while True:
            cand = f"{base}-{n}" if n > 1 else base
            pth = self.vault / "proposals" / f"{cand}.md"
            if not pth.exists():
                pid, path = cand, pth
                break
            n += 1
        # Topic triage : capture proposals carry what the
        # session actually asked; other kinds carry their target as topic.
        topic = topic or (
            f"session:{target[:12]}" if action == "capture" else str(target)[:120]
        )
        fm = {
            "id": pid,
            "subject": target,
            "topic": topic,
            "relation": action,
            "scope": "semantic",
            "status": "draft",
            "created": ts,
            "updated": ts,
            "source": f"dream:{kind}",
            "evidence": evidence,
            "confidence": 0.8,
            "last_verified": ts,
            "supersedes": [],
            "superseded_by": None,
            "ai_generated": True,
        }
        body = (
            f"# Proposal ({kind} / {action})\n\n**Target:** {target}\n\n"
            f"**Topic:** {fm['topic']}\n\n"
            f"**Reason:** {reason}\n\n**Payload:**\n```json\n"
            f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n```\n\n"
            "> Status: proposed. Needs a reviewer DIFFERENT from the author "
            "(`memory_adopt` refuses self-confirm). Nothing here is live."
        )
        text = emit_frontmatter(fm) + "\n" + body
        if len(text.encode("utf-8")) > MAX_FILE_BYTES:
            raise MayoMemoryError("proposal would exceed 8 KiB")
        path.write_text(text, encoding="utf-8")
        return path

    def existing_draft_proposals(self) -> dict[tuple[str, str, str], str]:
        """Draft proposals already on disk, keyed by (kind, action,
        target) -> filename. Only status 'draft' blocks a new proposal:
        an adopted (deprecated) proposal no longer blocks, so the same
        target can legitimately be proposed again after review. Files
        that fail to parse are skipped (never block). Oldest file wins
        on a key collision (sorted glob = chronological filename).
        Follow-up B: this is the in-store dedupe — every dream() caller
        (cron wrapper, memory_dream tool, manual CLI) shares it, so no
        caller can create a duplicate draft. Same key definition as the
        cron-B wrapper: (kind, action, target)."""
        out: dict[tuple[str, str, str], str] = {}
        for path in sorted((self.vault / "proposals").glob("*.md")):
            try:
                fm, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if fm.get("status") != "draft":
                continue
            src = fm.get("source") or ""
            if not isinstance(src, str) or not src.startswith("dream:"):
                continue
            key = (
                src[len("dream:") :],
                str(fm.get("relation") or ""),
                str(fm.get("subject") or ""),
            )
            out.setdefault(key, path.name)
        return out

    # -- re-proposal guard --------------------------------------
    # The _once dedupe above only blocks while a DRAFT exists. Once a
    # reviewer rejects (or adopts) a capture proposal, the key is free
    # again — and the queue re-feeds the same session on every resume,
    # so dream() re-proposed it seconds after rejection with no new
    # user content (measured live). A decided proposal must stay
    # decided until the
    # session gains NEW user content.
    def _prior_capture_proposals(self, sid: str) -> list[dict]:
        """All capture proposals ever written for this session, any
        status, oldest first. A capture proposal's subject IS the
        session id (see _write_proposal). Unparseable files are
        skipped, never block."""
        out: list[dict] = []
        for path in sorted((self.vault / "proposals").glob("*.md")):
            try:
                fm, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if fm.get("relation") != "capture" or str(fm.get("subject") or "") != sid:
                continue
            try:
                updated = int(fm.get("updated") or fm.get("created") or 0)
            except (TypeError, ValueError):
                updated = 0
            out.append(
                {
                    "file": path.name,
                    "status": str(fm.get("status") or ""),
                    "updated": updated,
                }
            )
        out.sort(key=lambda d: (d["updated"], d["file"]))
        return out

    @staticmethod
    def _session_last_user_ts(
        session_db, sid: str, transcript_provider=None, last_user_ts_provider=None
    ) -> float | None:
        """Latest real user-message timestamp in state.db (read-only),
        epoch seconds, or None when unknown. Scheduler '[Continuing'
        pseudo-user rows AND context-compaction handoffs
        ('[CONTEXT COMPACTION...') are NOT user content and are
        excluded (/H10: same pseudo-user class as triage). Any
        failure fails OPEN (None) — the caller then allows the
        proposal, exactly like the pre-guard behaviour.

        When ``transcript_provider`` is given, the timestamp comes
        from the transcript provider (the built-in session_search
        tool) — no SQL — via ``last_user_ts_provider`` (see dream()):
        provider rows (role, content, tool_name) carry no timestamp,
        so without ``last_user_ts_provider`` the result is None
        (fail-open, as without session_db)."""
        if transcript_provider is not None:
            if last_user_ts_provider is not None:
                try:
                    return last_user_ts_provider(sid)
                except Exception:
                    return None
            return None
        try:
            import sqlite3

            conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT MAX(timestamp) FROM messages WHERE "
                    "session_id=? AND role='user' AND content NOT LIKE "
                    "'[Continuing%' AND content NOT LIKE "
                    "'[CONTEXT COMPACTION%'",
                    (sid,),
                ).fetchone()
            finally:
                conn.close()
            if not row or row[0] is None:
                return None
            return float(row[0])
        except Exception:
            return None

    def dream(
        self,
        mode: str = "light",
        session_db=None,
        transcript_provider=None,
        last_user_ts_provider=None,
    ) -> dict:
        """Deterministic dream pass. Writes PROPOSALS to staging only —
        never live vault. Returns what was proposed, with evidence.
        Dedupe: at most one DRAFT proposal per (kind, action, target);
        repeats are reported under 'skipped_duplicates' and no file is
        written for them (oldest draft wins).

        Consumer : this pass IS the queue consumer. Every
        pending queue entry it triages — proposal written OR duplicate
        skipped — is marked processed (with by/outcome stamps), so the
        capture queue drains instead of growing forever (151 lines, 61
        drafts, 0 processed at hardening). 'processed' means 'triaged
        into a draft proposal', NOT 'facts extracted': extraction still
        happens at review/adopt time. A second run over the same queue
        proposes nothing new and marks nothing new.
        session_db (optional, LEGACY): path to state.db for topic lookup;
        without it, capture topics fall back to the session id.
        transcript_provider (optional, primary path): a callable
        ``session_id -> [(role, content, tool_name)]`` from the
        built-in session_search tool; when given, triage + topics
        run without state.db SQL. ``last_user_ts_provider``
        (optional): a callable ``session_id -> float | None`` for
        the re-proposal guard."""
        if mode not in ("light", "deep", "rem"):
            raise MayoMemoryError(f"dream: bad mode {mode!r}")
        has_transcript = bool(session_db or transcript_provider is not None)
        if mode not in ("light", "deep", "rem"):
            raise MayoMemoryError(f"dream: bad mode {mode!r}")
        ts = now_epoch()
        proposed: list[dict] = []
        skipped: list[dict] = []
        existing = self.existing_draft_proposals()

        def _once(
            kind: str,
            action: str,
            target: str,
            reason: str,
            evidence: str,
            payload: dict,
            topic: str = "",
        ):
            """Write the proposal unless a draft for the same
            (kind, action, target) already exists; returns the Path or
            None when skipped (recorded in 'skipped'). The in-memory
            'existing' map is updated on write, so duplicate targets
            inside one run (e.g. the same session id twice in the
            queue) are also deduped. Hardening-af: the in-memory map
            alone is NOT enough across processes — two concurrent
            dream() runs each built their map before either wrote, and
            produced 40/40 duplicate proposals in repro. So the
            check-and-write is re-done under the queue lock against the
            on-disk set: the lock serialises check+write, the second
            process sees the first one's file and skips."""
            key = (kind, action, target)
            if key in existing:
                skipped.append(
                    {
                        "kind": kind,
                        "action": action,
                        "target": target,
                        "existing": existing[key],
                    }
                )
                return None
            with self._queue_lock(timeout=30):
                on_disk = self.existing_draft_proposals()
                if key in on_disk:
                    skipped.append(
                        {
                            "kind": kind,
                            "action": action,
                            "target": target,
                            "existing": on_disk[key],
                        }
                    )
                    existing[key] = on_disk[key]
                    return None
                p = self._write_proposal(
                    kind, action, target, reason, evidence, payload, topic=topic
                )
            existing[key] = p.name
            return p

        # Light (hourly): triage queue + stale check + chain integrity.
        pending = self.queue_pending()
        topics = (
            self._session_topics(
                session_db,
                [e["session_id"] for e in pending],
                transcript_provider=transcript_provider,
            )
            if has_transcript
            else {}
        )
        # Perbaikan-ab (0.3.10): deterministic pre-proposal triage.
        # Sessions whose transcript holds no NEW durable fact (question-
        # only, already written in-session, already stored, task-only,
        # adversarial) get NO capture proposal — they are marked
        # processed with outcome triage:junk:<reasons> and counted in
        # triaged_junk. Without session_db (or without the triage
        # module) the old behaviour applies: propose everything
        # (fail-open). Measured baseline: 29/29 capture proposals junk
        # in a fresh 30-sample; the filter keeps only teach-new
        # sessions (Bimo-shaped: teach, no write, not covered).
        triaged_junk: list[dict] = []
        triage_scores: dict = {}
        if has_transcript and _score_sessions is not None and pending:
            subjects = _live_claim_texts(self) if _live_claim_texts else []
            try:
                triage_scores = _score_sessions(
                    session_db,
                    [e["session_id"] for e in pending],
                    subjects,
                    transcript_provider=transcript_provider,
                )
            except Exception as exc:
                # fail-LOUD: an unrecognised schema
                # (SchemaMismatchError) must NOT be swallowed into
                # silently proposing everything. The only exception
                # re-raised; the rest fail open as before.
                if _TriageSchemaError is not None and isinstance(
                    exc, _TriageSchemaError
                ):
                    logger.error("[mayo-memory] dream %s: %s", mode, exc)
                    raise
                triage_scores = {}
        queue_processed = 0
        for e in pending:
            # Hardening-af: one malformed queue entry must not poison
            # the whole run. Measured live: an entry without "ts" raised
            # KeyError mid-loop -> CLI exit 1, no DREAM audit row, and the
            # entry stayed pending, so EVERY later run crashed on the same
            # line (hourly cron failing forever). Empty session_id used to
            # mint a meaningless proposal (target "", file "claim-light.md").
            sid = (e.get("session_id") or "").strip()
            queued_ts = e.get("ts", 0)
            if not sid:
                skipped.append(
                    {
                        "kind": "light",
                        "action": "capture",
                        "target": sid,
                        "error": "empty session_id",
                    }
                )
                queue_processed += self.queue_mark_processed(
                    sid, by=f"dream:{mode}", outcome="invalid:empty-session-id"
                )
                continue
            # Triage gate: junk sessions get no proposal at all.
            tri = triage_scores.get(sid) or {}
            if tri and not tri.get("keep", True):
                reasons = ",".join(tri.get("reasons", ["junk"]))
                triaged_junk.append(
                    {
                        "session_id": sid,
                        "score": tri.get("score"),
                        "reasons": tri.get("reasons", []),
                        "topic": tri.get("topic", ""),
                    }
                )
                queue_processed += self.queue_mark_processed(
                    sid, by=f"dream:{mode}", outcome=f"triage:junk:{reasons}"
                )
                continue
            # Re-proposal guard: a capture proposal this
            # session already received, decided (rejected/deprecated)
            # by a reviewer, must not be re-proposed until the session
            # gains NEW user content after the decision. Without
            # session_db (or provider) we cannot tell, so fail open
            # (old behaviour).
            if has_transcript:
                priors = self._prior_capture_proposals(sid)
                decided = [
                    p for p in priors if p["status"] in ("rejected", "deprecated")
                ]
                if decided:
                    latest = decided[-1]
                    last_user = self._session_last_user_ts(
                        session_db,
                        sid,
                        transcript_provider=transcript_provider,
                        last_user_ts_provider=last_user_ts_provider,
                    )
                    if (
                        last_user is not None
                        and latest["updated"] > 0
                        and last_user <= latest["updated"]
                    ):
                        skipped.append(
                            {
                                "kind": "light",
                                "action": "capture",
                                "target": sid,
                                "existing": latest["file"],
                                "reason": "prior-proposal-decided",
                            }
                        )
                        queue_processed += self.queue_mark_processed(
                            sid,
                            by=f"dream:{mode}",
                            outcome=f"duplicate:prior-{latest['file']}",
                        )
                        continue
            try:
                topic = (e.get("topic") or "").strip() or topics.get(sid, "")
                p = _once(
                    "light",
                    "capture",
                    sid,
                    f"Session {sid} ended {queued_ts} and is not yet "
                    "extracted. Extract durable facts via session_search, then "
                    "memory_remember (deterministic writer).",
                    evidence=f"queue:{sid}:{queued_ts}",
                    payload={"session_id": sid, "queued_ts": queued_ts},
                    topic=topic,
                )
            except Exception as exc:  # one bad entry: skip it, drain the rest
                skipped.append(
                    {
                        "kind": "light",
                        "action": "capture",
                        "target": sid,
                        "error": str(exc),
                    }
                )
                queue_processed += self.queue_mark_processed(
                    sid, by=f"dream:{mode}", outcome=f"error:{str(exc)[:80]}"
                )
                continue
            outcome = (
                f"proposed:{p.name}"
                if p is not None
                else f"duplicate:{existing.get(('light', 'capture', sid), '')}"
            )
            queue_processed += self.queue_mark_processed(
                sid, by=f"dream:{mode}", outcome=outcome
            )
            if p is not None:
                proposed.append(
                    {
                        "proposal": p.name,
                        "kind": "light",
                        "action": "capture",
                        "target": sid,
                        "topic": topic,
                    }
                )
        stale = []
        for r in self._db.execute(
            "SELECT id,scope,last_verified FROM claims WHERE status='confirmed'"
        ).fetchall():
            hl = HALF_LIFE_DAYS.get(r[1])
            if hl and (ts - r[2]) > hl * 86400:
                stale.append(r[0])
        for cid in stale:
            p = _once(
                "light",
                "reverify",
                cid,
                f"Claim {cid} passed its half-life without re-verification.",
                evidence=f"stale:{cid}",
                payload={"claim_id": cid},
            )
            if p is not None:
                proposed.append(
                    {
                        "proposal": p.name,
                        "kind": "light",
                        "action": "reverify",
                        "target": cid,
                    }
                )
        # Chain integrity (deterministic, always runs).
        broken = []
        for r in self._db.execute(
            "SELECT id,superseded_by,supersedes FROM claims"
        ).fetchall():
            if (
                r[1]
                and not self._db.execute(
                    "SELECT 1 FROM claims WHERE id=?", (r[1],)
                ).fetchone()
            ):
                broken.append({"id": r[0], "missing_superseded_by": r[1]})
            for s in json.loads(r[2] or "[]"):
                if not self._db.execute(
                    "SELECT 1 FROM claims WHERE id=?", (s,)
                ).fetchone():
                    broken.append({"id": r[0], "missing_supersedes": s})
        if mode in ("deep", "rem"):
            # Deep: same-subject clusters -> merge proposals; old drafts.
            clusters: dict[str, list[str]] = {}
            for r in self._db.execute(
                "SELECT subject,id FROM claims WHERE status IN ('draft','confirmed')"
            ).fetchall():
                clusters.setdefault(_cluster_key(r[0]), []).append(r[1])
            for subj, ids in clusters.items():
                # Generic subjects never merge: 'user' /
                # 'pengguna' clusters group UNRELATED facts only because
                # the agent stored them under a generic subject (the
                # live 'pengguna' merge draft bundled a 6-month wart, a
                # zombie, a swim-lesson schedule and a piano schedule).
                # A merge proposal for them is junk by construction.
                if subj in ("user", "pengguna"):
                    continue
                if len(ids) >= 3:
                    p = _once(
                        "deep",
                        "merge-candidates",
                        subj,
                        f"{len(ids)} active claims share subject {subj!r}; "
                        "a reviewer may merge them into one claim.",
                        evidence=f"cluster:{subj}:{len(ids)}",
                        payload={"subject": subj, "claim_ids": ids},
                    )
                    if p is not None:
                        proposed.append(
                            {
                                "proposal": p.name,
                                "kind": "deep",
                                "action": "merge-candidates",
                                "target": subj,
                            }
                        )
            old_drafts = [
                r[0]
                for r in self._db.execute(
                    "SELECT id FROM claims WHERE status='draft' AND created<?",
                    (ts - 7 * 86400,),
                ).fetchall()
            ]
            for cid in old_drafts:
                p = _once(
                    "deep",
                    "confirm-or-deprecate",
                    cid,
                    f"Draft {cid} is older than 7 days without review.",
                    evidence=f"old-draft:{cid}",
                    payload={"claim_id": cid},
                )
                if p is not None:
                    proposed.append(
                        {
                            "proposal": p.name,
                            "kind": "deep",
                            "action": "confirm-or-deprecate",
                            "target": cid,
                        }
                    )
        if mode == "rem":
            # REM: frequency of recall (from audit) -> pin proposals. No new
            # memory text is written by REM (ScallopBot rule).
            freq = dict(
                self._db.execute(
                    "SELECT claim_id,COUNT(*) FROM audit WHERE action='RECALL'"
                    " GROUP BY claim_id ORDER BY 2 DESC LIMIT 5"
                ).fetchall()
            )
            for cid, n in freq.items():
                if n >= 3 and cid not in self.pins():
                    p = _once(
                        "rem",
                        "pin",
                        cid,
                        f"Claim {cid} was recalled {n} times; consider pinning.",
                        evidence=f"recall-freq:{cid}:{n}",
                        payload={"claim_id": cid, "recalls": n},
                    )
                    if p is not None:
                        proposed.append(
                            {
                                "proposal": p.name,
                                "kind": "rem",
                                "action": "pin",
                                "target": cid,
                            }
                        )
        self._db.execute(
            "INSERT OR REPLACE INTO runs(kind,last_ts,last_result) VALUES (?,?,?)",
            (
                f"dream:{mode}",
                ts,
                json.dumps(
                    {
                        "proposed": len(proposed),
                        "skipped": len(skipped),
                        "triaged_junk": len(triaged_junk),
                        "stale": stale,
                        "broken": broken,
                        "queue_processed": queue_processed,
                        "topics_resolved": len(topics),
                        "topics_pending": len(pending),
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        self._audit(
            "dream",
            "DREAM",
            f"dream:{mode}",
            f"proposed={len(proposed)} skipped={len(skipped)} "
            f"triaged_junk={len(triaged_junk)} "
            f"stale={len(stale)} broken={len(broken)} "
            f"queue_processed={queue_processed} "
            f"topics={len(topics)}/{len(pending)}",
        )
        self._db.commit()
        return {
            "mode": mode,
            "proposed": proposed,
            "skipped_duplicates": skipped,
            "stale": stale,
            "triaged_junk": triaged_junk,
            "triage": {
                "kept": len(
                    [
                        p
                        for p in proposed
                        if p.get("kind") == "light" and p.get("action") == "capture"
                    ]
                ),
                "junk": len(triaged_junk),
            },
            "chain_broken": broken,
            "queue_pending": len(pending),
            "queue_processed": queue_processed,
            "topics_resolved": len(topics),
            "topics_pending": len(pending),
            "queue_pending_after": len(self.queue_pending()),
        }

    def adopt(
        self,
        proposal_id: str,
        reviewer: str,
        resolve: str | None = None,
        reason: str = "",
    ) -> dict:
        """Adopt a dream proposal. Reviewer MUST differ from the author
        (the agent may not confirm its own writing).

        resolve (0.3.10, perbaikan-AB): the missing decision
        for ``confirm-or-deprecate`` proposals. Until 0.3.9, adopting
        such a proposal only refreshed the target claim's last_verified
        — the proposal promised a confirm-or-deprecate decision and the
        adoption performed none (a dangling promise: the draft stayed a
        draft forever, no matter how many times a reviewer adopted the
        proposal). Now: ``resolve='confirm'`` confirms the draft (human
        reviewer path, same rules as CLI confirm), ``resolve='deprecate'``
        deprecates it (reason recorded); omitting resolve on a
        confirm-or-deprecate proposal is REFUSED with an explicit error
        instead of silently doing nothing. ``resolve`` on any other
        action is refused — it has no meaning there. The lifecycle
        verdict itself is unchanged: there is still NO agent tool for
        draft -> confirmed (by design — the agent must never
        self-confirm); resolve is a REVIEWER decision, carried by the
        human-operated review path.
        """
        if not reviewer or not reviewer.strip():
            raise MayoMemoryError("adopt: reviewer is required")
        path = self.vault / "proposals" / f"{proposal_id}.md"
        if not path.exists():
            # Allow passing the bare id without.md / with full filename.
            cands = list((self.vault / "proposals").glob(f"{proposal_id}*"))
            if len(cands) != 1:
                raise MayoMemoryError(f"adopt: proposal {proposal_id!r} not found")
            path = cands[0]
        text = path.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        author = fm.get("source", "")
        if reviewer.strip() == author or reviewer.strip() in ("dream", "mayo-memory"):
            raise MayoMemoryError(
                "adopt: reviewer must differ from the proposal author "
                f"({author!r}); self-confirm is refused"
            )
        if fm.get("status") != "draft":
            raise MayoMemoryError(f"adopt: proposal already {fm.get('status')!r}")
        # Adoption applies the proposal's payload via the normal paths.
        m = re.search(r"```json\n(.*?)\n```", body, re.S)
        payload = json.loads(m.group(1)) if m else {}
        action = fm.get("relation", "")
        applied: dict = {"action": action}
        if action == "confirm-or-deprecate":
            if resolve not in ("confirm", "deprecate"):
                raise MayoMemoryError(
                    "adopt: proposal confirm-or-deprecate needs a decision — "
                    "pass resolve='confirm' or resolve='deprecate' "
                    "(reviewer decides; adopting without a decision used "
                    "to silently refresh last_verified and change nothing)."
                )
            cid = payload.get("claim_id", "")
            if not cid:
                raise MayoMemoryError(
                    "adopt: confirm-or-deprecate proposal has no claim_id"
                )
            if resolve == "confirm":
                applied.update(self.confirm(cid, actor=reviewer))
            else:
                applied.update(self.deprecate(cid, actor=reviewer, reason=reason))
            applied["resolved"] = resolve
        elif resolve is not None:
            raise MayoMemoryError(
                f"adopt: resolve={resolve!r} is only valid for "
                "confirm-or-deprecate proposals, not for "
                f"action={action!r}"
            )
        elif action == "capture":
            applied["marked"] = self.queue_mark_processed(
                payload.get("session_id", ""),
                by=f"adopt:{reviewer}",
                outcome=f"adopted:{proposal_id}",
            )
        elif action == "pin":
            applied.update(self.pin(payload.get("claim_id", ""), actor=reviewer))
        elif action in ("reverify",):
            cid = payload.get("claim_id", "")
            row = self._db.execute(
                "SELECT path FROM claims WHERE id=?", (cid,)
            ).fetchone()
            if not row:
                raise MayoMemoryError(f"adopt: unknown claim {cid!r}")
            # Hardening-af: refuse a STALE proposal. Without this,
            # adopting a reverify for a superseded claim bumped the dead
            # claim's last_verified to now (reproduced on a sandbox copy)
            # while the claim stayed superseded — a dead claim looking
            # freshly verified. pin() already refuses inactive claims.
            st = self._db.execute(
                "SELECT status FROM claims WHERE id=?", (cid,)
            ).fetchone()
            if st and st[0] not in ("draft", "confirmed"):
                raise MayoMemoryError(
                    f"adopt: proposal is stale — claim {cid!r} is "
                    f"{st[0]!r}; reject it or re-propose from the live claim"
                )
            if row:
                f2, b2 = self._read_claim_file(Path(row[0]))
                f2["last_verified"] = now_epoch()
                f2["updated"] = now_epoch()
                self._write_claim_file(Path(row[0]), f2, b2)
                self._upsert_index(f2, b2, Path(row[0]))
                applied["reverified"] = cid
        else:
            applied["note"] = (
                "no automatic apply for this action;"
                " reviewer applies it by hand via memory_* tools"
            )
        fm["status"] = "deprecated"  # proposal consumed, kept as record
        fm["updated"] = now_epoch()
        new_text = (
            emit_frontmatter(fm)
            + "\n"
            + body.strip()
            + (
                f"\n\nAdopted by {reviewer} at {now_epoch()}."
                + (f" Resolved: {resolve}." if resolve else "")
                + (f" Reason: {reason}" if reason and reason.strip() else "")
                + "\n"
            )
        )
        path.write_text(new_text, encoding="utf-8")
        self._audit(
            reviewer,
            "ADOPT",
            proposal_id,
            f"action={action}" + (f" resolve={resolve}" if resolve else ""),
        )
        self._db.commit()
        return {"adopted": proposal_id, "reviewer": reviewer, **applied}
