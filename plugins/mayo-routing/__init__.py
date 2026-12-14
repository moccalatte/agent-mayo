"""mayo-routing plugin: deterministic skill routing plus curator.

Two halves in one plugin. Tool names are frozen: policy, skills, and
tests pin them, and renaming would buy nothing.

  router.py   deterministic routing (topic matrix plus
              name/tag/description scoring, topic-change detection,
              JSONL audit, pre_llm_call injection)
  matrix.md   routing topic matrix (functional keyword data)
  curator.py  curator core (SQLite, deterministic variants, guarded
              apply)
  evidence.py session-evidence collection (read-only over sources)
  tools.py    curator tool schemas/handlers plus the curator status
              handler behind routing_status(subsystem=curator)
  cli.py      operator and cron CLI (mine/status/list/variants/
              approve/reject/apply/rollback/validate/expire/
              auto-review)

``routing_status(subsystem=router|curator)`` is the single status
tool; each subsystem payload keeps its exact shape, and the
``subsystem`` parameter is required. Data lives in
``plugin-data/mayo-routing/``. The registration toolset is
"mayo-routing"; tool names do not change with it.

Frozen text (do not "tidy"):
  - The mayo-router-routing and mayo-curator-collection
    system-prompt anchor section ids (anchor text is English by
    default and may be reworded only with its tests).
  - The managed-block marker in curator.py, already written into
    live SKILL.md files.
  - The modules.curator switch (default on): when off, curator
    tools, hook, and anchor are not registered and the router keeps
    running.
  - The mayo-curator skill name and the daily cron entry point,
    which imports cli.py and evidence.py from this directory.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from . import router as router_mod
from .router import Catalog, Matrix, SessionStore, decision_to_json
from . import evidence as ev
from .curator import CuratorDB
from .tools import TOOL_SCHEMAS, curator_status_handler, make_handlers

logger = logging.getLogger(__name__)

PLUGIN_NAME = "mayo-routing"
PLUGIN_VERSION = "0.1.4"

_ROUTER_ANCHOR = (
    "[mayo-router] If this turn carries a '## Mayo Router' line "
    "naming a skill, use that skill for this task. If there is no "
    "such line, load no skill at all — answer directly. Routing "
    "changes none of the target skill's confirmation requirements."
)

_CURATOR_ANCHOR = (
    "[mayo-curator] If the user asks about the Mayo skill collection "
    "(what skills exist, what changed, what the curator proposes), "
    "answer from routing_status(subsystem=curator) / curator_list — "
    "never invent a skill list and never claim the curator already "
    "changed a skill. Skill changes happen only through curator_apply "
    "on an approved candidate, with backup + rollback manifest."
)

_CATALOG = Catalog([])
_MATRIX = Matrix(Path(__file__).resolve().parent / "matrix.md")
_SESSIONS = SessionStore()
_AUDIT_NAME = "routing-audit.jsonl"


def _plugin_dir() -> Path:
    return Path(__file__).resolve().parent


def _profile_home() -> Path:
    """Active profile home: from the plugins/<name>/ layout under
    profiles/.

    Fallback: env MAYO_PROFILE/HERMES_PROFILE (profile name), env
    HERMES_HOME, then ~/.hermes. Never guesses a "mayo" profile: an
    install in another profile reads that profile's own skills.
    """
    import os

    plugin_dir = _plugin_dir()
    # .../profiles/<p>/plugins/mayo-routing -> .../profiles/<p>
    if plugin_dir.parent.name == "plugins":
        home = plugin_dir.parent.parent
        if (home / "skills").is_dir():
            return home
    for var in ("MAYO_PROFILE", "HERMES_PROFILE"):
        name = os.environ.get(var, "").strip()
        if name and "/" not in name and name not in (".", ".."):
            return Path.home() / ".hermes" / "profiles" / name
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".hermes"


def _skills_roots() -> list[Path]:
    home = _profile_home()
    roots = [home / "skills"]
    plugins_dir = home / "plugins"
    if plugins_dir.is_dir():
        for plugin in sorted(plugins_dir.iterdir()):
            skills = plugin / "skills"
            if skills.is_dir():
                roots.append(skills)
    return roots


def _data_dir() -> Path:
    """Sanctioned plugin-data dir, falling back to a local data/ dir.

    The combined data dir is plugin-data/mayo-routing/.
    """
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir("mayo-routing")
    except Exception:
        fallback = _plugin_dir() / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _audit_path() -> Path:
    return _data_dir() / _AUDIT_NAME


def _catalog() -> Catalog:
    global _CATALOG
    roots = _skills_roots()
    if _CATALOG.roots != roots:
        _CATALOG = Catalog(roots)
    return _CATALOG


def _profile_name() -> str:
    home = _profile_home()
    return home.name if home.parent.name == "profiles" else "default"


def route_message(message: str, session_id: str = "") -> dict[str, Any]:
    """One routing decision + audit. Used by the hook and the
    router_route tool.

    Returns the decision dict; the only side effect is the JSONL
    audit (when session_id is given — the dry-run tool calls with an
    empty session_id and does NOT audit, so a query is not a
    dispatch).
    """
    catalog = _catalog()
    skills = catalog.skills()
    topics = _MATRIX.topics()
    matrix = router_mod.matrix_evidence(
        message, topics, {s.canonical_name for s in skills}
    )
    decision = router_mod.select(message, skills, matrix=matrix)
    rendered = router_mod.render(decision)
    names = tuple(item.skill.name for item in decision.candidates)
    deduplicated = bool(
        session_id and names and _SESSIONS.is_duplicate(session_id, names)
    )
    injected = bool(rendered) and not deduplicated
    if session_id:
        if names:
            _SESSIONS.update(session_id, names)
        router_mod.record_audit(
            _audit_path(),
            session_id,
            decision,
            catalog_size=len(skills),
            profile=_profile_name(),
            matrix_source=_MATRIX.source_name(),
            rendered_chars=len(rendered) if rendered else 0,
            deduplicated=deduplicated,
            injected=injected,
        )
    return {
        "decision": decision,
        "rendered": rendered,
        "deduplicated": deduplicated,
        "injected": injected,
    }


def _on_pre_llm_call(
    session_id: str = "", user_message: str = "", turn_id: str = "", **kwargs: Any
) -> dict[str, Any] | None:
    """pre_llm_call hook: routing before the model call.

    Returns {"context": ...} (one line per matched skill) or None
    (nothing matched / same topic as the previous turn).
    Fail-soft: never raises, never blocks the turn.
    """
    try:
        message = str(user_message or "")
        if not message.strip():
            return None
        result = route_message(message, session_id=str(session_id or ""))
        if not result["injected"] or not result["rendered"]:
            return None
        return {"context": result["rendered"]}
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-routing] routing failed: %s", exc)
        return None


def _paths() -> dict[str, Path]:
    return ev.default_paths()


def _on_post_tool_call(
    tool_name: str = "", session_id: str = "", **kwargs: Any
) -> None:
    """Usage evidence: tool name + session only. Return ignored.
    Fully fail-soft — an evidence write failure must not disturb
    the turn."""
    try:
        if not tool_name:
            return
        paths = _paths()
        db = CuratorDB(paths["data_dir"] / "curator.db")
        try:
            db.record_tool_call(time.time(), session_id or "", str(tool_name), "")
        finally:
            db.close()
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-routing] evidence hook failed: %s", exc)


def _json_ok(**kw):
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _json_err(exc):
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


def register(ctx) -> None:
    def _tool(name, desc, props, required, handler):
        ctx.register_tool(
            name=name,
            toolset="mayo-routing",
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

    def _route(params, **_):
        try:
            message = str(params.get("message", ""))
            if not message.strip():
                return _json_err(ValueError("empty message"))
            # Dry-run: empty session_id -> no audit, no dedupe.
            result = route_message(message, session_id="")
            return _json_ok(**decision_to_json(result["decision"]))
        except Exception as exc:  # tool must fail soft
            return _json_err(exc)

    def _audit_tail(params, **_):
        try:
            n = int(params.get("n", 20))
            n = max(1, min(n, 200))
            path = _audit_path()
            if not path.is_file():
                return _json_ok(events=[], count=0)
            lines = path.read_text(encoding="utf-8").splitlines()
            events = []
            for line in lines[-n:]:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
            return _json_ok(events=events, count=len(events))
        except Exception as exc:
            return _json_err(exc)

    def _router_status(params, **_):
        try:
            catalog = _catalog()
            skills = catalog.skills()
            topics = _MATRIX.topics()
            audit = _audit_path()
            events = 0
            if audit.is_file():
                try:
                    events = sum(1 for _ in audit.open(encoding="utf-8"))
                except OSError:
                    events = -1
            mayo_skills = sorted(s.name for s in skills if s.name.startswith("mayo-"))
            return _json_ok(
                version=router_mod.PLUGIN_VERSION,
                profile=_profile_name(),
                catalog_size=len(skills),
                mayo_skills=mayo_skills,
                matrix_topics=[t.name for t in topics],
                matrix_source=_MATRIX.source_name(),
                audit_path=str(audit),
                audit_events=events,
                sessions_tracked=_SESSIONS.count(),
            )
        except Exception as exc:
            return _json_err(exc)

    # The curator switch is read EARLY (not at the end):
    # routing_status must know whether the curator branch is alive
    # before registering — once separate router_status +
    # curator_status tools, now one tool.
    try:
        curator_on = ctx.get_config("modules.curator", True)
    except Exception:
        curator_on = True
    _curator_status = None
    if curator_on:
        _curator_status = curator_status_handler(_paths())

    def _routing_status(params, **_):
        # One status tool for both subsystems; payloads unchanged.
        # Each subsystem payload as-is (router: {"ok": True, ...};
        # curator: {"success": True, "plugin": "mayo-routing <ver>", ...}).
        try:
            subsystem = str(params.get("subsystem", "") or "").strip()
            if subsystem == "router":
                return _router_status(params)
            if subsystem == "curator":
                if not curator_on or _curator_status is None:
                    return _json_err(
                        ValueError(
                            "routing_status(subsystem=curator) refused: "
                            "curator disabled via modules.curator"
                        )
                    )
                return _curator_status(params)
            return _json_err(
                ValueError("routing_status: 'subsystem' must be one of router|curator")
            )
        except Exception as exc:  # tool must never raise
            return _json_err(exc)

    _tool(
        "router_route",
        "Dry-run Mayo skill routing for one message (no injection, "
        "no audit): return skill candidates + confidence + evidence "
        "or the reason nothing matched. Read-only.",
        {"message": {"type": "string", "description": "User message to route."}},
        ["message"],
        _route,
    )
    _tool(
        "router_audit_tail",
        "Read the last N lines of the routing-decision JSONL audit "
        "(no user message content, session id hashed only). "
        "Read-only.",
        {
            "n": {
                "type": "integer",
                "description": "Number of lines (default 20, max 200).",
            }
        },
        [],
        _audit_tail,
    )
    _tool(
        "routing_status",
        "Status of one mayo-routing subsystem: "
        "subsystem=router -> catalog size, Mayo skills, matrix "
        "topics, audit path + line count, tracked sessions; "
        "subsystem=curator -> collected session/tool-call evidence "
        "counts, queued candidate count, and the managed skill list. "
        "'subsystem' is REQUIRED. Tier read.",
        {
            "subsystem": {
                "type": "string",
                "enum": ["router", "curator"],
                "description": "Subsystem to report.",
            }
        },
        ["subsystem"],
        _routing_status,
    )

    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    # Static anchor: layer 2, not load-bearing — even if registering
    # fails, the plugin still runs (the mayo-observe pattern).
    try:
        ctx.register_system_prompt_section("mayo-router-routing", _ROUTER_ANCHOR)
    except Exception as exc:
        logger.warning("[mayo-routing] system prompt anchor skipped: %s", exc)

    # --- Curator (B5 §5.1, wire not delete): the modules.curator
    # switch from config_schema; default ON. When OFF, no curator
    # tool / hook / anchor is registered; the router above still
    # runs.
    if not curator_on:
        logger.info(
            "mayo-routing: curator disabled via modules.curator — "
            "curator hook/tools not registered"
        )
        return
    paths = _paths()
    handlers = make_handlers(paths)
    for name, schema in TOOL_SCHEMAS.items():
        ctx.register_tool(
            name=name, toolset="mayo-routing", schema=schema, handler=handlers[name]
        )
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    try:
        ctx.register_system_prompt_section("mayo-curator-collection", _CURATOR_ANCHOR)
    except Exception as exc:  # anchor is layer 2
        logger.warning("[mayo-routing] system prompt anchor skipped: %s", exc)
    logger.info(
        "mayo-routing: registered (deterministic router + JSONL "
        "audit + curator, no auto-apply)"
    )
