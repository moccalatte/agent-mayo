"""mayo-core: a thin harness core for the Mayo agent.

Behaviour is packaged as hooks plus a phase state machine plus the
plugin's own per-session state store, instead of long system-prompt
instructions. Six tools (core_phase, core_task, core_status, core_sync,
core_resume, core_proactive), nine hooks, a short static anchor, and a
read-only offline CLI. Phases are work discipline, not tool permission:
tool gating stays with the observe plugin.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import hooks as hooks_mod
from . import persona as persona_mod
from .core import PLUGIN_VERSION
from .phases import CORE_ANCHOR, IDENTITY_ANCHOR, build_core_anchor
from .tools import TOOL_SCHEMAS, make_handlers

logger = logging.getLogger(__name__)


def _plugin_dir_from_ctx(ctx) -> Path:
    """Plugin dir from ctx.manifest.path; falls back to this file's dir."""
    try:
        manifest = getattr(ctx, "manifest", None)
        path = getattr(manifest, "path", None) if manifest is not None else None
    except Exception:
        path = None
    return Path(path) if path else Path(__file__).resolve().parent


def _persona_status_line(plugin_dir: Path) -> str:
    """One persona status line for /core (read-only, live)."""
    try:
        current = persona_mod.load_persona(plugin_dir=plugin_dir)
        source = str(current.source) if current.source else "built-in default"
        line = f"persona: {current.persona.name} (source: {source})"
        if current.warnings:
            line += "; warnings: " + "; ".join(current.warnings[:3])
        return line
    except Exception as exc:  # status must never crash
        return f"persona: could not be checked ({exc})"


def _slash_core(plugin_dir: Path, raw_args: str = "") -> str:
    """Slash command /core — read-only status (no arguments)."""
    from .core import Core

    session_id = (raw_args or "").strip().split()
    core = Core(plugin_dir, session_id=session_id[0] if session_id else "")
    status = core.status(limit=5)
    task = status["task"] or "—"
    return (
        f"mayo-core {status['version']}: phase {status['phase']} "
        f"(next: {', '.join(status['allowed_next']) or '—'}), "
        f"active task: {task}, {status['transitions']} transitions\n"
        + _persona_status_line(plugin_dir)
    )


def register(ctx) -> None:
    plugin_dir = _plugin_dir_from_ctx(ctx)
    handlers = make_handlers(plugin_dir)
    for name, schema in TOOL_SCHEMAS.items():
        ctx.register_tool(
            name=name, toolset="mayo-core", schema=schema, handler=handlers[name]
        )

    def _pre_llm(**kw: Any) -> dict[str, Any] | None:
        return hooks_mod.on_pre_llm_call(plugin_dir, **kw)

    def _session_start(**kw: Any) -> None:
        hooks_mod.on_session_start(plugin_dir, **kw)

    def _post_llm(**kw: Any) -> None:
        hooks_mod.on_post_llm_call(plugin_dir, **kw)

    def _session_end(**kw: Any) -> None:
        hooks_mod.on_session_end(plugin_dir, **kw)

    def _post_tool(**kw: Any) -> None:
        hooks_mod.on_post_tool_call(plugin_dir, **kw)

    def _pre_tool(**kw: Any) -> dict[str, Any] | None:
        return hooks_mod.on_pre_tool_call(plugin_dir, **kw)

    def _pre_verify(**kw: Any) -> dict[str, str] | None:
        return hooks_mod.on_pre_verify(plugin_dir, **kw)

    def _transform_llm_output(**kw: Any) -> str | None:
        return hooks_mod.on_transform_llm_output(plugin_dir, **kw)

    def _transform_tool_result(**kw: Any) -> str | None:
        return hooks_mod.on_transform_tool_result(plugin_dir, **kw)

    ctx.register_hook("pre_llm_call", _pre_llm)
    ctx.register_hook("on_session_start", _session_start)
    ctx.register_hook("post_llm_call", _post_llm)
    ctx.register_hook("on_session_end", _session_end)
    ctx.register_hook("pre_tool_call", _pre_tool)
    ctx.register_hook("post_tool_call", _post_tool)
    ctx.register_hook("pre_verify", _pre_verify)
    ctx.register_hook("transform_llm_output", _transform_llm_output)
    ctx.register_hook("transform_tool_result", _transform_tool_result)
    # Static anchor: fail-soft — if the section id is already taken,
    # the plugin must still load; pre_llm_call injection is the main
    # layer. Persona is injected per turn (hooks.persona_context) so
    # persona.yaml edits apply without a restart; the static anchor
    # covers phases only.
    persona_result = persona_mod.load_persona(plugin_dir=plugin_dir)
    for warning in persona_result.warnings:
        logger.warning("[mayo-core] %s", warning)
    try:
        ctx.register_system_prompt_section("mayo-core-phase", build_core_anchor())
    except Exception as exc:  # anchor is layer 2
        logger.warning("[mayo-core] system prompt anchor skipped: %s", exc)
    ctx.register_command(
        "core",
        handler=lambda raw_args: _slash_core(plugin_dir, raw_args),
        description="Mayo harness-core status (phase + active task).",
    )
    logger.info(
        "mayo-core: registered (phase state machine + per-turn "
        "injection + 6 tools + executor sync + pre_verify gate + "
        "deferred S3 hold via transform_llm_output + proactive "
        "metrics + pre-write gate) plugin_dir=%s version=%s",
        plugin_dir,
        PLUGIN_VERSION,
    )


__all__ = ["PLUGIN_VERSION", "CORE_ANCHOR", "IDENTITY_ANCHOR", "register"]
