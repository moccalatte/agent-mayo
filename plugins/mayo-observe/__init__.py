"""mayo-observe — approval policy, session search, and audit log.

Three separate modules in one plugin, each with its own store and
failure path:

- Approval policy: the ``pre_tool_call`` hook (the only hook that can
  block) enforces a small JSON policy decision point in
  ``policy.json`` (OPA-style, without an OPA server). ``ask`` is NEVER
  forwarded to the built-in Hermes approval gate — that gate
  auto-approves in one-shot (``-z``) mode, so an ``ask`` without a
  live manual grant is a ``block`` and ``deny`` is blocked outright
  and cannot be granted. Manual grants are issued only through
  ``grant_cli.py`` (run by a human over SSH, not an agent tool). A
  grant binds the exact call hash plus a TTL, not a session, and is
  recorded only from the engine's own decisions — there is no grant
  path from a tool.
- Session search: thin tools over the FTS5 index in ``state.db``
  (read-only, mode=ro) — see ``search.py``. The primary path is the
  built-in ``session_search`` tool via ``ctx.dispatch_tool``; without
  a dispatcher it falls back to the legacy SQL path, fail-loud.
  Session lessons live in
  ``plugin-data/mayo-observe/mayo-observe-lessons.db``. Search and
  lesson failures are fail-soft (JSON error, the turn continues).
- Audit log: ``plugin-data/mayo-observe/mayo-observe-audit.db`` —
  file, connection, and failure path SEPARATE from the decision
  ledger. Append-only with a SHA-256 hash chain, tamper-evident (not
  tamper-proof). Audit write/read failures are fail-soft, unlike the
  approval module's fail-closed. See ``audit.py``.

A ``pre_llm_call`` hook in ``session_inject.py`` injects relevant
session snippets (labelled ``SESSION:``) when the user asks about a past
conversation — the mirror of mayo-memory's recall injection, in the
plugin that owns session search — plus a system-prompt anchor that
separates conversation history (session search) from stored facts
(memory_recall). Fail-soft; never writes state.db.

The engine is cached PER PLUGIN DIRECTORY (not a first-wins global
singleton) and bound at register(ctx) from ctx.manifest.path, so a
second profile never reuses the first profile's policy, ledger, or
audit log.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .engine import Engine
from .session_inject import build_session_context, default_log_path, log_injection
from .tools import (
    TOOL_SCHEMAS,
    TOOL_SCHEMAS_FASE3,
    make_handlers,
    make_handlers_dispatch,
    slash_observe,
)
import contextlib

logger = logging.getLogger(__name__)

# Short static anchor (official register_system_prompt_section surface):
# routing rule for conversation history, present in every session prompt,
# independent of skill loading. Worded together with the mayo-memory
# anchor (narrowed in v0.3.1): facts/preferences/goals -> memory_recall;
# what was talked about in a past session -> observe_session_*.
# + one tool-discovery sentence — tool_search first, tool_describe
# only for full parameter schemas (bounded allow, observe 0.3.8).
# + one sentence — tool_describe as the session's FIRST tool call
# is DENIED by the observe gate (mechanism, not just text); the anchor
# only tells the agent the rule up front so the deny is not a surprise.
# the first-call rule moves to the FRONT of the anchor (it was
# the last sentence — tail position) + states retry-is-denied too;
# net -4 chars (tool_call example shortened) — anchor net-zero
# (total anchors 9.775 -> 9.771, still above the 8.000 cap).
_OBSERVE_ANCHOR = (
    "[mayo-observe] tool_describe as the FIRST tool call of a session "
    "is DENIED — retrying is also denied until you call another tool "
    "first; call tool_search first, then describe after that. If the user "
    "asks what was talked about / discussed in a past session or "
    "conversation, search first via observe_session_find (or "
    "observe_session_read with a session_id) BEFORE answering — do not "
    "answer from empty memory and do not use memory_recall for "
    "conversation history. State the date of the quoted session in the "
    'answer; "kemarin" (yesterday) means "recently" (newest session / '
    "last 7 days), not literally 24 hours. If a session mentions an "
    "updated file, check the file's current contents — the newest "
    "contents beat the old ones in the transcript. Stored facts / "
    "preferences / goals remain memory_recall's job (see the "
    "mayo-memory anchor). `tool_call` needs `calls` as a JSON ARRAY, "
    'not a string — e.g. {"calls":[…]}. Tool discovery: tool_search '
    "gives a short description + required arguments — that is enough "
    "for most calls, do NOT call tool_describe first in every session. "
    "tool_describe only when you need a tool's FULL parameter schema "
    "(max 10 registered tool names per call, one batch), after "
    "tool_search finds its name."
)

# Engine cache PER PLUGIN DIRECTORY.
# The old global singleton (_ENGINE) bound the engine to the profile
# that first imported the module — under host isolation (one process
# per profile) that is practically safe, but if the module is reused
# across profiles (in-process multi-profile load), the second profile
# silently uses the first profile's policy + ledger + audit. This cache
# keys on the resolved plugin dir; register binds the engine
# from ctx.manifest.path (Hermes 0.23.5, PluginManifest.path).
_ENGINES: dict[Path, Engine] = {}

# ctx.dispatch_tool, captured at register —
# the same pattern as _DISPATCH_TOOL in mayo-memory. Used by
# _on_pre_llm_call (a module-level function; ctx is not in its scope).
_DISPATCH_TOOL = None


def _engine_for(plugin_dir: str | Path) -> Engine:
    """Engine for one plugin directory (get-or-create per dir)."""
    key = Path(plugin_dir).resolve()
    engine = _ENGINES.get(key)
    if engine is None:
        engine = Engine(Path(plugin_dir))
        _ENGINES[key] = engine
    return engine


def _plugin_dir_from_ctx(ctx) -> Path | None:
    """Plugin dir from ctx (PluginContext.manifest.path); None if
    ctx does not provide it (tests without ctx / old Hermes)."""
    try:
        manifest = getattr(ctx, "manifest", None)
        path = getattr(manifest, "path", None) if manifest is not None else None
    except Exception:
        return None
    return Path(path) if path else None


def _engine() -> Engine:
    """Compatibility accessor — delegates to the default per-dir cache."""
    return _engine_for(Path(__file__).parent)


def _on_pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    _engine: Engine | None = None,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Enforcer. Return None = proceed; an action-block dict = hold.

        Since v0.2.0 the engine never returns "approve" (the built-in
        gate auto-approves in -z). A callback that raises or times out
        is fail-closed by Hermes itself.

    The tool_call repair branch is at the VERY TOP, before
        engine.decide. The pre_tool_call hook runs before the tool_call
        bridge is normalized (agent/tool_executor.py:_dispatch_authorized_once),
        so a modify directive here rewrites args["calls"] from a
        malformed string into an array before normalize_tool_call_entries
        sees it. Any failure -> None (fail-open, proceed to decide).
    """
    if tool_name == "tool_call":
        try:
            from .toolcall_repair import toolcall_repair_directive

            directive = toolcall_repair_directive(
                tool_name, args if isinstance(args, dict) else {}
            )
        except Exception as exc:  # repair fail-open
            logger.warning("[mayo-observe] toolcall-repair unavailable: %s", exc)
            directive = None
        if directive is not None:
            logger.info(
                "[mayo-observe] toolcall-repair session=%s action=%s",
                session_id or "",
                directive.get("action"),
            )
            return directive
    eng = _engine if _engine is not None else _engine()
    return eng.decide(
        tool_name,
        args if isinstance(args, dict) else {},
        session_id=session_id or "",
        task_id=task_id or "",
        _hook_kwargs=kwargs,
    )


def _on_approval_response(_engine: Engine | None = None, **kwargs: Any) -> None:
    """Observer: record grants from human decisions. Return ignored."""
    eng = _engine if _engine is not None else _engine()
    eng.on_approval_response(**kwargs)


def _on_pre_llm_call(
    session_id: str = "",
    user_message: str = "",
    turn_id: str = "",
    _engine: Engine | None = None,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Session injection: when the user asks about a past
    conversation, search relevant session snippets (FTS5, read-only)
    and inject them into this turn's user message. Returns
    {"context": ...} or None. Fail-soft: session_search module off,
    unreadable DB, or no relevant snippet -> None, the turn proceeds
    normally. Never raises.

    Search goes through the built-in session_search tool via the
    dispatcher captured at register (_DISPATCH_TOOL); without a
    dispatcher, build_session_context falls back to the legacy SQL
    path, fail-loud.
    """
    try:
        eng = _engine if _engine is not None else _engine()
        if not eng.module_enabled("session_search"):
            return None
        text, results = build_session_context(
            None,
            str(user_message or ""),
            session_id=str(session_id or ""),
            dispatch=_DISPATCH_TOOL,
        )
        if text is None:
            return None
        with contextlib.suppress(Exception):
            log_injection(default_log_path(), str(user_message or ""), results)
        return {"context": text}
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-observe] session injection failed: %s", exc)
        return None


def register(ctx) -> None:
    # bind the engine to this profile's plugin dir (ctx.manifest.path);
    # the hook closures below capture this engine, not a global.
    # capture ctx.dispatch_tool for the primary session-search path.
    global _DISPATCH_TOOL
    plugin_dir = _plugin_dir_from_ctx(ctx) or Path(__file__).parent
    engine = _engine_for(plugin_dir)
    try:
        _DISPATCH_TOOL = ctx.dispatch_tool
    except Exception:
        _DISPATCH_TOOL = None
    handlers = make_handlers(engine)
    handlers.update(make_handlers_dispatch(engine, dispatch_tool=_DISPATCH_TOOL))
    for name, schema in {**TOOL_SCHEMAS, **TOOL_SCHEMAS_FASE3}.items():
        ctx.register_tool(
            name=name, toolset="mayo-observe", schema=schema, handler=handlers[name]
        )

    def _pre_tool(**kw: Any) -> dict[str, Any] | None:
        return _on_pre_tool_call(_engine=engine, **kw)

    def _approval(**kw: Any) -> None:
        _on_approval_response(_engine=engine, **kw)

    def _pre_llm(**kw: Any) -> dict[str, Any] | None:
        return _on_pre_llm_call(_engine=engine, **kw)

    ctx.register_hook("pre_tool_call", _pre_tool)
    ctx.register_hook("post_approval_response", _approval)
    ctx.register_hook("pre_llm_call", _pre_llm)
    # Static anchor: fail-soft on purpose — if the section id is ever
    # taken, the plugin must still load; session injection above is the
    # primary layer.
    try:
        ctx.register_system_prompt_section(
            "mayo-observe-session-routing", _OBSERVE_ANCHOR
        )
    except Exception as exc:  # anchor is layer 2, not load-bearing
        logger.warning("[mayo-observe] system prompt anchor skipped: %s", exc)
    ctx.register_command(
        "observe",
        handler=lambda raw_args: slash_observe(engine, raw_args),
        description="Review mayo-observe approvals (tail/verify/grants/policy).",
    )
    logger.info(
        (
            "mayo-observe: registered (approval policy + session "
            "search + audit log + session injection) plugin_dir=%s dispatch=%s"
        ),
        plugin_dir,
        "on" if _DISPATCH_TOOL is not None else "off",
    )
