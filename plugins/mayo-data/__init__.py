"""mayo-data plugin: corpus, mining, profile scrape, Social Search.

One plugin with four parts: a verbatim post corpus filled by a
``post_tool_call`` hook from successful ``mining_collect`` calls, a
collect > synthesize > store > recall mining pipeline, a dormant
month-sliced X profile scrape, and the Social Search read end
(``data_status(subsystem=social)`` plus the ``_session_id`` guard
hook). Search itself lives in the separate ``mayo-social-search`` MCP
server; ``mcp_server.py`` in this directory is its source copy,
byte-identical to the deployed copy, and is not imported here.

Modules:
  corpus.py          verbatim corpus (posts + FTS5 + mining_claims)
  mining.py          collect > synthesize > store > recall pipeline
  platform_rules.py  hard per-platform rules (no off switch)
  profile_scrape.py  one X profile, month slices (DORMANT: do not run
                     a large scrape without explicit operator approval)
  corpus_store.py    adapter for the vendored v2 corpus schema (schema/)
                     (the only profile-scrape storage seam)
  guard.py           ``_session_id`` injection for the search guard

Frozen names (do not "tidy"):
  - The corpus data dir stays ``plugin-data/mayo-corpus/corpus.db``;
    the data-dir name is not the plugin name.
  - Profile-scrape manifests stay in
    ``plugin-data/mayo-profile-scrape/``.
  - The auto-capture hook matches the literal ``mining_collect`` tool
    name, guarded on ``/mining/raw/`` + ``.json``.
  - The profile-scrape v2 DB stays the sibling file
    ``corpus-v2-r42b-profile-scrape.db``; ``profile_scrape_store``
    refuses the v1 ``corpus.db``.
  - ``mcp_server.py`` here is byte-identical to the deployed MCP copy;
    never edit only one side.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

from . import corpus
from . import mining
from .mining import MiningError as MiningError
from . import profile_scrape as ps
from .corpus_store import R41SchemaStore, SchemaNotReadyError

try:
    # _session_id injection guard for the pre_tool_call hook. Imported
    # defensively: if it fails, the plugin still registers without the
    # hook and the MCP guard stays inactive (fail-open).
    from . import guard as _guard_mod
except Exception:  # optional injection hook
    _guard_mod = None

logger = logging.getLogger(__name__)

PLUGIN_NAME = "mayo-data"
PLUGIN_VERSION = "0.2.4"
# Frozen data-dir name: see the module docstring. Not the plugin name.
_CORPUS_DATA_DIR = "mayo-corpus"
LIVE_DB_FILENAME = "corpus.db"
_V2_DB_FILENAME = "corpus-v2-r42b-profile-scrape.db"
_VAULT_ENV = "MAYO_VAULT"

# ---- active-profile paths (no hardcoded profile name) ----
# Every live path derives from the profile this plugin is installed
# in, never from a baked-in name: installing into profile "work"
# must read/write work's corpus, not mayo's. Resolution order:
#   1. MAYO_PROFILE / HERMES_PROFILE env (explicit operator choice);
#   2. this file's layout (.../profiles/<p>/plugins/mayo-data/);
#   3. plugin_data_dir() layout (.../profiles/<p>/plugin-data/...);
#   4. HERMES_HOME pointing at a profile dir.
# When none resolves (e.g. a bare repo checkout), hints show the
# literal placeholder <profile> and write-path defaults fail loud
# instead of silently targeting some other profile's DB.
_PROFILE_ENV_VARS = ("MAYO_PROFILE", "HERMES_PROFILE")


def _profile_root() -> Path | None:
    for var in _PROFILE_ENV_VARS:
        name = os.environ.get(var, "").strip()
        if name and "/" not in name and name not in (".", ".."):
            return Path.home() / ".hermes" / "profiles" / name
    here = Path(__file__).resolve()
    # .../profiles/<p>/plugins/mayo-data/__init__.py
    if (
        len(here.parts) >= 5
        and here.parts[-2] == PLUGIN_NAME
        and here.parts[-3] == "plugins"
        and here.parts[-5] == "profiles"
    ):
        return Path(*here.parts[:-3])
    try:
        from plugins.plugin_storage import plugin_data_dir

        resolved = Path(plugin_data_dir(_CORPUS_DATA_DIR))
        parts = resolved.parts
        if "profiles" in parts:
            idx = parts.index("profiles")
            if idx + 1 < len(parts):
                return Path(*parts[: idx + 2])
    except Exception:  # no Hermes runtime: fall through
        pass
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidate = Path(hermes_home).expanduser()
        if candidate.parent.name == "profiles":
            return candidate
    return None


def _profile_path(*parts: str) -> Path:
    """Path under the active profile, or a <profile> placeholder path
    (for hints/status only) when the profile cannot be determined."""
    root = _profile_root()
    if root is None:
        return Path("~/.hermes/profiles/<profile>").joinpath(*parts)
    return root.joinpath(*parts)


def _require_profile_path(*parts: str) -> Path:
    """Write-path default: fail loud rather than guess a profile."""
    root = _profile_root()
    if root is None:
        raise ValueError(
            "mayo-data: active profile cannot be determined (plugin "
            "not installed under ~/.hermes/profiles/<profile>/plugins/ "
            "and MAYO_PROFILE is not set) — give an explicit path or "
            "set MAYO_PROFILE=<profile>. Refusing to guess another "
            "profile."
        )
    return root.joinpath(*parts)


def _live_db_hint() -> str:
    return str(_profile_path("plugin-data", _CORPUS_DATA_DIR, LIVE_DB_FILENAME))


def _v2_db_default() -> Path:
    # Default profile-scrape v2 DB: a sibling of the live v1 DB, a
    # different file. Never point this at corpus.db.
    return _require_profile_path("plugin-data", _CORPUS_DATA_DIR, _V2_DB_FILENAME)


def _live_v1_db() -> Path:
    return _profile_path("plugin-data", _CORPUS_DATA_DIR, LIVE_DB_FILENAME)


_CORPUS_ANCHOR = (
    "[mayo-corpus] The verbatim post corpus fills AUTOMATICALLY "
    "from every successful mining_collect (post_tool_call hook) — "
    "there is no manual import button for the agent any more (the "
    "corpus_import_batch tool was removed; manual import is only "
    "via the human CLI `corpus import-batch` over SSH). The corpus "
    "accepts only posts Mayo SAW ITSELF in the browser (live-dom "
    "provenance) or official platform exports the user requested "
    "themselves (export-*). Never claim a post is stored in the "
    "corpus without checking data_status(subsystem=corpus). If "
    "mining_collect succeeds but data_status(subsystem=corpus) "
    "does not grow, REPORT it to the user/operator (the hook may "
    "have failed silently) — do not import it yourself. Never "
    "import from a scraper extension, a digest, or services "
    "outside Hermes."
)


# ---- Social Search read end ----
# This plugin contains no search logic. Search lives in the
# `mayo-social-search` MCP server (mcp_server.py in this directory is
# its source copy, byte-identical to the deployed copy). What lives
# here: the system-prompt anchor, the status subsystem
# (`data_status(subsystem=social)`), and the `pre_tool_call` guard
# hook (`_session_id` injection, guard.py).

_SOCIAL_ANCHOR = (
    "[mayo-social] Before deciding anything about social posts "
    "(what was discussed, who said what, when it was posted), "
    "SEARCH the corpus FIRST via the mayo-social-search MCP — "
    "through the tool_call bridge, tools "
    "mcp__mayo_social_search__social_search / "
    "mcp__mayo_social_search__social_get_post / "
    "mcp__mayo_social_search__social_similar_post / "
    "mcp__mayo_social_search__social_stats. Results are dated "
    "verbatim quotes that can be verified (posting date + platform "
    "+ author + URL + corpus id), NOT memory claims: memory recall "
    "answers what the user knows, social search answers which "
    "posts were seen. Never present collected_at as the posting "
    "date — when the posting date is unknown, say so. The corpus "
    "is TWO side-by-side DBs: v2 (the default answering without "
    "db_path) + v1 corpus.db — when a question concerns the "
    "'corpus' in general, search BOTH DBs (explicit db_path to "
    "corpus.db for v1) before concluding anything, and use the "
    "same db_path for get_post/similar_post on that DB's hits. "
    "When the user asks for posts similar to one specific post: "
    "identify the source post via search, verify its identity with "
    "social_get_post (same db_path as its hit DB), then "
    "social_similar_post — never answer 'similar' from repeated "
    "keyword searches. "
    "Mechanical limit: at most two distinct phrases per DB per "
    "session — a 3rd distinct phrase in the same DB is REFUSED by "
    "the tool (search_stop error), telling you to continue to "
    "social_get_post / social_similar_post with the best hit so "
    "far; do not guess more keywords after that. If social_get_post "
    "/ social_similar_post without db_path finds the same id in "
    "both DBs, the tool refuses with an ambiguous_id error — give "
    "an explicit db_path. "
    "If the corpus is empty/absent, say the corpus is empty — "
    "never invent a post. This server is read-only and does not "
    "fill the corpus (ingest is the mining/scraping path, not "
    "this task)."
)

# Deployed MCP copy on the host (same layout as other local MCP
# servers under ~/.local/share/).
MCP_DEPLOY_PATH = "~/.local/share/social-tools/mayo-social-search-mcp.py"
MCP_REPO_RELATIVE = "mcp_server.py"
_DB_CANDIDATES = (
    "corpus-v2.db",
    "corpus-v2-r42b-profile-scrape.db",
    "corpus.db",
)


def _social_live_db_hint() -> str:
    """V2 DB hint for data_status(subsystem=social) (v1: _live_db_hint)."""
    return str(_profile_path("plugin-data", _CORPUS_DATA_DIR, _V2_DB_FILENAME))


def _live_db_dir() -> Path:
    return _profile_path("plugin-data", _CORPUS_DATA_DIR)


def _file_info(path: Path) -> dict:
    if not path.is_file():
        return {"path": str(path), "exists": False}
    try:
        st = path.stat()
        return {
            "path": str(path),
            "exists": True,
            "bytes": st.st_size,
            "mtime": st.st_mtime,
        }
    except OSError as exc:
        return {"path": str(path), "exists": False, "error": str(exc)}


def _guard_db_info() -> dict:
    """Location and existence of the persistent search-guard state
    file (it must survive across MCP processes). Override with the
    MAYO_SOCIAL_GUARD_DB environment variable; by default it sits
    beside the deployed MCP copy, not beside __init__.py, because the
    plugin and the MCP server can live in different places."""
    override = os.environ.get("MAYO_SOCIAL_GUARD_DB", "").strip()
    if override:
        return _file_info(Path(override).expanduser())
    return _file_info(
        Path(MCP_DEPLOY_PATH).expanduser().parent / "mayo-social-guard.sqlite3"
    )


def social_status_payload() -> dict:
    """File-existence check only — no DB read, no search."""
    mcp_repo = Path(__file__).resolve().parent / MCP_REPO_RELATIVE
    dbs = [_file_info(_live_db_dir() / name) for name in _DB_CANDIDATES]
    env_db = os.environ.get("MAYO_SOCIAL_CORPUS_DB", "")
    return {
        "plugin": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "mcp_server": "mayo-social-search",
        "mcp_deploy_path": _file_info(Path(MCP_DEPLOY_PATH).expanduser()),
        "mcp_repo_copy": _file_info(mcp_repo),
        "guard_db": _guard_db_info(),
        "corpus_db_env": env_db,
        "corpus_dbs": dbs,
        "corpus_db_hint": _social_live_db_hint(),
        "note": (
            "data_status(subsystem=social) only checks whether files "
            "exist (not corpus contents). For corpus contents use "
            "the MCP social_stats. If no DB has exists=true, the MCP "
            "fails loud (corpus_db_missing) — that is the correct "
            "answer, not an empty corpus. guard_db is the "
            "2-phrases-per-DB STOP state file: if absent, the guard "
            "is created at the first social_search carrying "
            "_session_id; if it cannot be written, the guard fails "
            "open with an honest guard_status in the search result."
        ),
    }


def _pre_tool_call(**kw: Any) -> dict[str, Any] | None:
    """pre_tool_call hook: inject ``_session_id`` into every
    ``social_search`` call (the two-phrases-per-DB guard itself lives
    in the MCP server; see guard.py). Both call shapes are handled:
    the bridge ``tool_call`` form and direct ``mcp__...`` calls from
    one-shot workers. Fail-open: any failure returns None (no
    modification); this hook never blocks, it only injects the
    session id."""
    if _guard_mod is None:
        return None
    try:
        return _guard_mod.inject_session_id(
            kw.get("tool_name", ""),
            kw.get("args"),
            kw.get("session_id", ""),
        )
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-social] inject _session_id failed: %s", exc)
        return None


def _vault() -> Path:
    return Path(os.environ.get(_VAULT_ENV, "~/vault/mayo")).expanduser()


def resolve_live_data_dir() -> Path:
    """The one way to determine the live data dir — the mayo-memory
    pattern (fail-loud, no silent fallback to <plugin>/data/). The
    FROZEN data dir is "mayo-corpus" (the live corpus.db location),
    not PLUGIN_NAME."""
    try:
        from plugins.plugin_storage import plugin_data_dir
    except Exception as exc:  # any import failure = fail loud
        raise corpus.CorpusError(
            "mayo-data: plugin_storage cannot be imported "
            f"({exc.__class__.__name__}: {exc}). The live DB cannot "
            "be determined without the Hermes runtime — give an "
            f"explicit --db to the live DB ({_live_db_hint()})."
        ) from exc
    try:
        resolved = Path(plugin_data_dir(_CORPUS_DATA_DIR))
    except Exception as exc:  # any resolution failure = fail loud
        raise corpus.CorpusError(
            "mayo-data: plugin_data_dir('mayo-corpus') failed "
            f"({exc.__class__.__name__}: {exc}). Give an explicit "
            f"--db to the live DB ({_live_db_hint()})."
        ) from exc
    if "profiles" not in resolved.parts:
        raise corpus.CorpusError(
            "mayo-data: plugin_data_dir resolved outside a profile "
            f"({resolved}) — probably the global "
            "~/.hermes/plugin-data/ (a DB with no profile scope). "
            f"Give an explicit --db to the live DB ({_live_db_hint()})."
        )
    return resolved


def resolve_live_db_path() -> Path:
    return resolve_live_data_dir() / LIVE_DB_FILENAME


def _json_ok(**kw):
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _json_err(exc: Exception):
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


def _on_post_tool_call(
    tool_name: str = "", result: Any = None, status: str = "", **kwargs: Any
) -> None:
    """Auto-capture: mining_collect success -> import the batch into
    the corpus. Fully fail-soft — the hook never raises and never
    blocks the turn. Hermes ignores the return (observer). Moved
    AS-IS from mayo-corpus (the literal "mining_collect" string +
    the /mining/raw/ + .json guard — do not change)."""
    try:
        if tool_name != "mining_collect":
            return
        if status and str(status).strip().lower() not in ("success", "ok", "completed"):
            return
        data = result
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return
        if not isinstance(data, dict) or not data.get("ok"):
            return
        batch_id = str(data.get("batch_id") or "")
        path = str(data.get("path") or "")
        if not batch_id or not path:
            return
        # Path guard BEFORE opening the DB: a refused import must not
        # leave an empty DB behind (connect() creates the file).
        norm = path.replace("\\", "/")
        if "/mining/raw/" not in norm or not norm.endswith(".json"):
            return
        if not Path(path).is_file():
            return
        db_path = resolve_live_db_path()
        conn = corpus.connect(db_path)
        try:
            # The path guard lives in import_batch_file; the path
            # from the tool result is used as-is only if it passes
            # that guard.
            out = corpus.import_batch_file(conn, path, batch_id=batch_id)
        finally:
            conn.close()
        logger.info(
            "[mayo-data] hook: batch %s -> corpus "
            "(stored %s, duplicates %s, rejected %s)",
            batch_id,
            out.get("stored"),
            out.get("duplicates"),
            out.get("rejected"),
        )
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-data] import hook failed: %s", exc)


def _resolve_db_path(params: dict, cfg_db: str | None) -> Path:
    """Profile-scrape write-target DB path: param > config > env >
    v2 default (default = active profile; undetected profile ->
    fail-loud)."""
    raw = (
        params.get("db")
        or cfg_db
        or os.environ.get("MAYO_PROFILE_SCRAPE_DB", "").strip()
    )
    if raw:
        return Path(str(raw)).expanduser()
    return _v2_db_default()


def _guard_v2_db(db_path: Path) -> None:
    """Refuse writes to the live v0.1.0 DB and to any non-v2 file.

    (1) Exact live v0.1.0 DB path -> refuse. (2) File exists -> open
    read-only, meta.schema_version MUST be '2'; missing meta table /
    other version / corrupt file -> refuse (do not write). A file
    that does not exist yet is safe: the v2 schema connect() creates
    it from schema_v2.sql (schema_version 2).
    """
    live_v1 = _live_v1_db().expanduser().resolve()
    try:
        resolved = db_path.resolve()
    except OSError:
        resolved = db_path.absolute()
    # Any profile's v1 corpus.db (plugin-data/mayo-corpus/corpus.db),
    # not just the active profile's: cross-profile writes stay refused
    # even when the active profile cannot be determined.
    is_any_v1 = (
        resolved.name == LIVE_DB_FILENAME
        and resolved.parent.name == _CORPUS_DATA_DIR
        and resolved.parent.parent.name == "plugin-data"
    )
    if resolved == live_v1 or is_any_v1:
        raise ValueError(
            "profile_scrape_store REFUSES the live v0.1.0 db "
            f"({resolved}): write only to the active profile's v2 DB "
            f"({_profile_path('plugin-data', _CORPUS_DATA_DIR, _V2_DB_FILENAME)})."
        )
    if db_path.is_file():
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise ValueError(
                f"profile_scrape_store REFUSES db {db_path}: cannot "
                f"verify schema_version (not a v2 DB?): {exc}"
            ) from exc
        if not row or str(row[0]) != "2":
            raise ValueError(
                f"profile_scrape_store REFUSES db {db_path}: "
                f"schema_version={row[0] if row else None}, not '2' — "
                "write only to a v2-schema corpus DB."
            )


def _find_schema_file(cfg_dir: str | None, cfg_file: str | None) -> Path | None:
    """Locate the v2 schema module: explicit config, then environment,
    then the vendored in-repo copy (schema/corpus_v2.py).

    An explicit config/env override that points nowhere returns None
    (fail-loud at the caller), never a silent fall-through to a
    different schema than the operator asked for.
    """
    from .corpus_store import find_r41_schema_file

    if cfg_file:
        p = Path(str(cfg_file)).expanduser()
        return p if p.is_file() else None
    if cfg_dir:
        for name in ("corpus_v2.py", "schema.py", "r41_schema.py"):
            p = Path(str(cfg_dir)).expanduser() / name
            if p.is_file():
                return p
        return None
    return find_r41_schema_file()  # env override, else vendored copy


def _default_manifest(job_id: str) -> Path:
    return (
        _require_profile_path("plugin-data", "mayo-profile-scrape", "manifests")
        / f"{job_id}.json"
    )


def register(ctx) -> None:
    def _cfg(key: str, default: Any) -> Any:
        try:
            return ctx.get_config(key, default)
        except Exception:  # fail-soft to defaults
            return default

    corpus_on = _cfg("modules.corpus", True)
    profile_on = _cfg("modules.profile_scrape", True)
    social_on = _cfg("modules.social", True)

    def _tool(name, desc, props, required, handler):
        ctx.register_tool(
            name=name,
            toolset="mayo-data",
            schema={
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
            },
            handler=handler,
        )

    # ---- data_status ----
    # One tool for the three subsystems that used to be separate
    # status tools. Each subsystem payload keeps its exact return
    # shape; a subsystem whose module is off refuses. Registered
    # unconditionally because the mining subsystem has no switch.
    def _data_status(params, **_):
        try:
            subsystem = str(params.get("subsystem", "") or "").strip()
            if subsystem == "corpus":
                if not corpus_on:
                    return _json_err(
                        ValueError(
                            "data_status(subsystem=corpus) refused: "
                            "corpus module disabled via modules.corpus"
                        )
                    )
                conn = corpus.connect(resolve_live_db_path())
                try:
                    out = corpus.stats(conn)
                finally:
                    conn.close()
                return json.dumps(out, ensure_ascii=False)
            if subsystem == "mining":
                out = mining.status(_vault())
                return json.dumps(out, ensure_ascii=False)
            if subsystem == "social":
                if not social_on:
                    return _json_err(
                        ValueError(
                            "data_status(subsystem=social) refused: "
                            "social module disabled via modules.social"
                        )
                    )
                return _json_ok(**social_status_payload())
            return _json_err(
                ValueError(
                    "data_status: 'subsystem' must be one of corpus|mining|social"
                )
            )
        except Exception as exc:  # tool must never raise
            return _json_err(exc)

    _tool(
        "data_status",
        "Status of one mayo-data subsystem: "
        "subsystem=corpus -> corpus snapshot (total posts, per "
        "platform/provenance, per date for the last 7 days, "
        "rejections, caps + remaining quota, FTS5 health — read "
        "this before claiming anything about corpus contents); "
        "subsystem=mining -> raw / synthesis / stored-claim counts "
        "(corpus); subsystem=social -> Social Search install file "
        "check (MCP server + corpus DBs + guard state), not corpus "
        "contents and not a search. 'subsystem' is REQUIRED. Tier "
        "write_local (strict, following mining_status).",
        {
            "subsystem": {
                "type": "string",
                "enum": ["corpus", "mining", "social"],
                "description": "Subsystem to report.",
            }
        },
        ["subsystem"],
        _data_status,
    )

    # ---- corpus (auto-capture hook + anchor; status is data_status) ----
    if corpus_on:
        ctx.register_hook("post_tool_call", _on_post_tool_call)
        try:
            ctx.register_system_prompt_section("mayo-corpus-collection", _CORPUS_ANCHOR)
        except Exception as exc:  # anchor is layer 2
            logger.warning("[mayo-data] system prompt anchor skipped: %s", exc)
    else:
        logger.info(
            "mayo-data: corpus module disabled via modules.corpus — "
            "corpus hook/tools not registered"
        )

    # ---- mining (4 tool + data_status) ----
    def _collect(params, **_):
        try:
            items = params.get("items", [])
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except ValueError as exc:
                    return _json_err(ValueError(f"items is not a JSON list: {exc}"))
            out = mining.collect(
                _vault(),
                params["platform"],
                params.get("action", "read"),
                items,
                topic=params.get("topic", ""),
                audience=params.get("audience", ""),
            )
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:  # tool must never raise
            return _json_err(exc)

    _tool(
        "mining_collect",
        "Collect raw mined items (read/post/comment/... as done in the "
        "browser) into a dated raw batch under vault/mining/raw/. "
        "DEFAULT COLLECT PATH for x / threads / facebook: first collect "
        "the items with browser_safe_collect (live DOM already rendered "
        "in the managed tab, provenance 'live-dom'), then pass those "
        "items here. For x the DOM-provenance gate is ON by default: "
        "items without provenance 'live-dom' are REJECTED, "
        "nothing is written. For threads/facebook web_search items are "
        "accepted but the result warns when a browser-platform batch has "
        "0 live-dom items — re-collect via the browser when it is "
        "available; web_search is only a fallback (browser cannot open / "
        "login wall / 0 items render) and the fallback must be stated. "
        "Enforces the user's per-platform rules BEFORE writing: a forbidden "
        "action (e.g. comment on X, any DM, LinkedIn post, Facebook "
        "post without audience only_me) is denied and writes nothing. "
        "Dedupes by normalised content hash. Returns batch_id.",
        {
            "platform": {
                "type": "string",
                "enum": ["facebook", "threads", "x", "reddit", "linkedin", "instagram"],
            },
            "action": {
                "type": "string",
                "enum": [
                    "read",
                    "post",
                    "comment",
                    "reply",
                    "quote",
                    "share",
                    "repost",
                    "dm",
                    "add_connection",
                    "join",
                ],
            },
            "audience": {
                "type": "string",
                "description": (
                    "Facebook only: 'only_me' required for post/quote/share/repost."
                ),
            },
            "topic": {"type": "string"},
            "items": {
                "type": "array",
                "items": {"type": "object"},
                "description": "List of {url, title, text} (text required).",
            },
        },
        ["platform", "items"],
        _collect,
    )

    def _synthesize(params, **_):
        try:
            out = mining.synthesize(_vault(), params["batch_id"])
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "mining_synthesize",
        "Synthesize one raw batch into a dated synthesis file "
        "(vault/mining/synth/) + draft claims (one per raw item, full "
        "coverage, nothing summarised away). Deterministic, no model. "
        "Returns the drafts; store them with mining_store.",
        {"batch_id": {"type": "string"}},
        ["batch_id"],
        _synthesize,
    )

    def _mining_store(params, **_):
        try:
            verdicts = params.get("verdicts")
            gate = params.get("council_gate")
            if gate is None:
                gate = _cfg("council_gate", True)
            out = mining.store(
                _vault(), params["batch_id"], verdicts=verdicts, council_gate=bool(gate)
            )
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "mining_store",
        "Store a synthesized batch's draft claims to the corpus SQLite "
        "(mining_claims table) — NOT to the vault: the vault no "
        "longer stores 'mining:*' claims. Only "
        "ADDs facts, never supersedes or rewrites live claims. GATE: "
        "call council_review for EACH draft claim BEFORE "
        "mining_store — store only claims with verdict APPROVE; a "
        "REVISE claim must be fixed and reviewed again first; NEVER "
        "store a claim with "
        "verdict REJECT or with no verdict at all. A batch whose claims "
        "were never reviewed is not ready to store. Pass the verdict "
        "ids in `verdicts` ({draft_number: "
        'verdict_id}, e.g. {"1": "c-20261204-..."}) — the store also '
        "falls back to a claim-hash lookup in the council ledger. A "
        "claim whose council verdict is still PROVISIONAL (fork "
        "running) is refused until council_verdict shows it final. "
        "Refused drafts are listed in the result (nothing written for "
        "them). Stable claim id: mining:<batch_id>#<n> — re-storing "
        "the same batch = duplicate, not a new row. Fails loud when "
        "mayo-data is unavailable — mining never keeps a second store.",
        {
            "batch_id": {"type": "string"},
            "verdicts": {
                "type": "object",
                "description": (
                    "Map draft number -> council verdict_id from council_review "
                    '(e.g. {"1": "c-20261204-090000-ab12cd34"}). Optional — the '
                    "store also looks verdicts up by claim hash in the council "
                    "ledger."
                ),
            },
            "council_gate": {
                "type": "boolean",
                "description": (
                    "Enforce the council gate (default true). Set false only when "
                    "the council plugin is disabled."
                ),
            },
        },
        ["batch_id"],
        _mining_store,
    )

    def _recall(params, **_):
        try:
            out = mining.recall(
                _vault(), params["query"], limit=int(params.get("limit", 10))
            )
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "mining_recall",
        "Recall mined claims from the corpus SQLite (mining_claims "
        "table — including migrated claims, not only new ones) "
        "with WIB dates attached in code. "
        "Results carry group_name/author_name when known. Every answer "
        "carries its date: the header states today's date and each claim "
        "its stored date. Quote the dates from the header/results, never "
        "from memory.",
        {"query": {"type": "string"}, "limit": {"type": "integer"}},
        ["query"],
        _recall,
    )

    # ---- profile scrape (4 tools; DORMANT: no large runs without
    # explicit operator approval) ----
    def _plan(params, **_):
        try:
            manifest = ps.plan_job(
                params["username"], params["start_month"], params["end_month"]
            )
            threshold = _cfg("split_threshold", ps.SPLIT_THRESHOLD)
            with contextlib.suppress(TypeError, ValueError):
                manifest["split_threshold"] = int(threshold)
            path = params.get("manifest") or str(_default_manifest(manifest["job_id"]))
            ps.save_manifest(manifest, path)
            return _json_ok(
                job_id=manifest["job_id"],
                slices=len(manifest["slices"]),
                first_slice=manifest["slices"][0]["slice_id"],
                last_slice=manifest["slices"][-1]["slice_id"],
                manifest=str(path),
            )
        except Exception as exc:  # tool must never raise
            return _json_err(exc)

    def _next(params, **_):
        try:
            manifest = ps.load_manifest(params["manifest"])
            nxt = ps.next_slice(manifest)
            if nxt is None:
                return _json_ok(next_slice=None, note="all slices done / capped")
            return _json_ok(
                slice_id=nxt["slice_id"],
                since=nxt["since"],
                until=nxt["until"],
                status=nxt["status"],
                search_url=ps.search_url(
                    manifest["username"], nxt["since"], nxt["until"]
                ),
            )
        except Exception as exc:
            return _json_err(exc)

    def _profile_store(params, **_):
        try:
            manifest = ps.load_manifest(params["manifest"])
            tweets = params.get("tweets", [])
            if isinstance(tweets, str):
                try:
                    tweets = json.loads(tweets)
                except ValueError as exc:
                    return _json_err(ValueError(f"tweets is not a JSON list: {exc}"))
            db_path = _resolve_db_path(params, _cfg("db", None))
            _guard_v2_db(db_path)
            schema_path = _find_schema_file(
                _cfg("schema_dir", None), _cfg("schema_file", None)
            )
            if schema_path is None:
                raise SchemaNotReadyError(
                    "v2 schema not available yet (the in-repo copy "
                    "plugins/mayo-data/schema/corpus_v2.py is missing, "
                    "or the MAYO_R41_SCHEMA_DIR/MAYO_R41_SCHEMA_FILE "
                    "override points nowhere) — corpus store REFUSED. "
                    "Do not write your own schema."
                )
            with R41SchemaStore(db_path, schema_path=schema_path) as store:
                result = ps.store_slice(manifest, params["slice_id"], tweets, store)
            ps.save_manifest(manifest, params["manifest"])
            return json.dumps(
                {"ok": True, **result, "db": str(db_path)}, ensure_ascii=False
            )
        except Exception as exc:
            return _json_err(exc)

    def _profile_status(params, **_):
        try:
            manifest = ps.load_manifest(params["manifest"])
            out = ps.status_report(manifest)
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return _json_err(exc)

    if profile_on:
        _tool(
            "profile_scrape_plan",
            "Create a scrape job manifest for 1 X profile in month "
            "slices (newest first, resumable): 1 slice per month "
            "from start_month to end_month. Save its JSON manifest; "
            "use profile_scrape_next for the next slice and "
            "profile_scrape_store after the agent captures that "
            "slice's tweets via browser tools "
            "(browser_open/scroll/safe_collect, live-dom "
            "provenance). This plugin does NOT touch the browser.",
            {
                "username": {
                    "type": "string",
                    "description": "X handle without @ (e.g. example_user).",
                },
                "start_month": {
                    "type": "string",
                    "description": "Start month 'YYYY-MM'.",
                },
                "end_month": {
                    "type": "string",
                    "description": "End month 'YYYY-MM'.",
                },
                "manifest": {
                    "type": "string",
                    "description": "JSON manifest path (optional; "
                    "default plugin-data/mayo-profile-scrape/"
                    "manifests/<job_id>.json).",
                },
            },
            ["username", "start_month", "end_month"],
            _plan,
        )

        _tool(
            "profile_scrape_next",
            "The next manifest slice to work on + its X search URL "
            "(from: + since:/until:, f=live). Open that URL in the "
            "browser, scroll to the end, collect the raw tweets "
            "(live-dom), then store via profile_scrape_store.",
            {"manifest": {"type": "string", "description": "Job JSON manifest path."}},
            ["manifest"],
            _next,
        )

        _tool(
            "profile_scrape_store",
            "Store one slice's raw tweets (browser capture) into "
            "the v2-schema corpus SQLite — idempotent (tweet ID "
            "dedup), manifest updated. Writes ONLY a v2 DB "
            "(default: plugin-data/mayo-corpus/"
            "corpus-v2-r42b-profile-scrape.db); REFUSES the live "
            "v0.1.0 db (corpus.db) and any non-v2-schema file. "
            "Fails hard when the v2 schema module is not found.",
            {
                "manifest": {
                    "type": "string",
                    "description": "Job JSON manifest path.",
                },
                "slice_id": {
                    "type": "string",
                    "description": "Slice ID (e.g. 2026-11).",
                },
                "tweets": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Raw tweets (list of dicts, as "
                    "from browser_safe_collect: url/text/id/...).",
                },
                "db": {
                    "type": "string",
                    "description": "v2 SQLite DB path (optional; "
                    "default the v2 DB). Do NOT put the live "
                    "corpus.db here.",
                },
            },
            ["manifest", "slice_id", "tweets"],
            _profile_store,
        )

        _tool(
            "profile_scrape_status",
            "Profile scrape job status: slice summary (per status "
            "+ stored/duplicate tweets) + the next slice.",
            {"manifest": {"type": "string", "description": "Job JSON manifest path."}},
            ["manifest"],
            _profile_status,
        )
    else:
        logger.info(
            "mayo-data: profile-scrape module disabled via "
            "modules.profile_scrape — 4 profile tools not registered"
        )

    # ---- social (anchor + guard hook; status is data_status) ----
    if social_on:
        try:
            ctx.register_system_prompt_section("mayo-social-search", _SOCIAL_ANCHOR)
        except Exception as exc:  # anchor is layer 2
            logger.warning("[mayo-data] system prompt anchor skipped: %s", exc)
        try:
            ctx.register_hook("pre_tool_call", _pre_tool_call)
        except Exception as exc:  # hook is layer 2
            logger.warning("[mayo-data] pre_tool_call hook skipped: %s", exc)
    else:
        logger.info(
            "mayo-data: social module disabled via modules.social — "
            "guard anchor/hook not registered (the MCP in "
            "config.yaml stays registered)"
        )

    logger.info(
        "mayo-data: registered (v%s; corpus v%s, mining_collect "
        "hook -> corpus, profile-scrape DORMANT, data_status + "
        "_session_id guard)",
        PLUGIN_VERSION,
        corpus.VERSION,
    )
