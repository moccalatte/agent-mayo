#!/usr/bin/env python3
"""Offline CLI for mayo-core (operator tool, not an agent tool).

Read-only status snapshot for one session, an internal consistency
check (``validate``), and the proactive hit-rate summary. Runs from
the plugin directory or anywhere with an absolute path.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent


def _load_package():
    """Load the plugin dir as package ``mayo_core`` (so relative imports
    ``from .core import ...`` in sibling modules work when cli.py runs
    as a standalone script — the audit_cli importlib pattern, no
    symlink)."""
    if "mayo_core" in sys.modules:
        return sys.modules["mayo_core"]
    spec = importlib.util.spec_from_loader("mayo_core", loader=None)
    if spec is None:
        raise RuntimeError("could not create the mayo_core package")
    pkg = importlib.util.module_from_spec(spec)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules["mayo_core"] = pkg
    return pkg


_load_package()

import mayo_core.compose as compose_mod  # noqa: E402
import mayo_core.core as core_mod  # noqa: E402
import mayo_core.persona as persona_mod  # noqa: E402
import mayo_core.phases as phases_mod  # noqa: E402
import mayo_core.proactive as proactive_mod  # noqa: E402
import mayo_core.resume as resume_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402
from mayo_core.tools import TOOL_SCHEMAS  # noqa: E402

# Static anchor — single source of truth in phases.CORE_ANCHOR
# (__init__.py and cli.py both import from there).
CORE_ANCHOR = phases_mod.CORE_ANCHOR


def cmd_status(args: argparse.Namespace) -> int:
    plugin_dir = Path(__file__).resolve().parent
    data_dir = Path(args.data_dir) if args.data_dir else None
    core = core_mod.Core(plugin_dir, session_id=args.session_id, data_dir=data_dir)
    print(json.dumps(core.status(limit=args.limit), ensure_ascii=False, indent=2))
    return 0


def cmd_proactive(args: argparse.Namespace) -> int:
    plugin_dir = Path(__file__).resolve().parent
    if args.data_dir:
        base = Path(args.data_dir)
    else:
        base = store_mod.data_dir(plugin_dir)
    print(
        json.dumps(
            proactive_mod.summary(base, days=args.days),
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_persona(args: argparse.Namespace) -> int:
    """Effective persona + config warnings (read-only)."""
    plugin_dir = Path(__file__).resolve().parent
    result = persona_mod.load_persona(plugin_dir=plugin_dir, path=args.path or None)
    persona = result.persona
    print(f"source: {result.source or 'built-in default (no persona.yaml)'}")
    for field_name in (
        "name",
        "user_address",
        "register",
        "language",
        "humor",
        "self_reference",
        "verbosity",
        "traits",
        "custom_instructions",
    ):
        print(f"{field_name}: {getattr(persona, field_name)!r}")
    for warning in result.warnings:
        print(f"WARNING: {warning}")
    rendered = persona_mod.render_persona(persona)
    print(f"render: {len(rendered)} characters")
    if args.show:
        print(rendered)
    return 0


def cmd_validate(_args: argparse.Namespace) -> int:
    errors: list[str] = []

    # 1. Transition table: every phase target is known.
    for frm, targets in phases_mod.ALLOWED.items():
        if frm not in phases_mod.PHASES:
            errors.append(f"ALLOWED: unknown source phase: {frm!r}")
        for to in targets:
            if to not in phases_mod.PHASES:
                errors.append(f"ALLOWED: {frm} -> unknown target: {to!r}")
    # 2. Every phase is reachable from IDLE (walk the ALLOWED graph).
    seen = {"IDLE"}
    frontier = ["IDLE"]
    while frontier:
        cur = frontier.pop()
        for nxt in phases_mod.ALLOWED.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                frontier.append(nxt)
    for phase in phases_mod.PHASES:
        if phase not in seen:
            errors.append(f"phase unreachable from IDLE: {phase}")
    # 3. Every phase can return to IDLE (no dead ends).
    for phase in phases_mod.PHASES:
        if phase == "IDLE":
            continue
        if "IDLE" not in phases_mod.ALLOWED.get(phase, ()):
            errors.append(f"phase with no exit to IDLE: {phase}")
    # 4. GUIDANCE covers every non-IDLE phase, and IDLE has none.
    for phase in phases_mod.PHASES:
        if phase == "IDLE":
            if phase in phases_mod.GUIDANCE:
                errors.append("GUIDANCE must not have an IDLE entry")
        elif phase not in phases_mod.GUIDANCE or not phases_mod.GUIDANCE[phase]:
            errors.append(f"GUIDANCE empty for phase: {phase}")
    # 5. Anchor <= 4000 characters (register_system_prompt_section cap).
    if len(CORE_ANCHOR) > 4000:
        errors.append(f"anchor {len(CORE_ANCHOR)} characters, max 4000")
    if "mayo-core" not in CORE_ANCHOR:
        errors.append("anchor does not mention mayo-core")
    # 6. Tool schemas are valid JSON + have the required fields.
    for name, schema in TOOL_SCHEMAS.items():
        try:
            json.dumps(schema, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            errors.append(f"schema {name} is not valid JSON: {exc}")
            continue
        for field in ("name", "description", "parameters"):
            if field not in schema:
                errors.append(f"schema {name} missing field: {field}")
        if schema.get("name") != name:
            errors.append(f"schema {name}: inner name != key")
        params = schema.get("parameters", {})
        if params.get("type") != "object" or "properties" not in params:
            errors.append(f"schema {name}: parameters not object+properties")
    # 7. Executor composition: every event/status target phase is known.
    for event, target in compose_mod.EVENT_TARGET.items():
        if target is not None and target not in phases_mod.PHASES:
            errors.append(f"compose: {event} -> unknown target: {target!r}")
    for status, target in compose_mod.STATUS_TARGET.items():
        if target is not None and target not in phases_mod.PHASES:
            errors.append(f"compose: status {status} -> unknown target: {target!r}")
    for tool, event in compose_mod.EXECUTOR_TOOL_EVENTS.items():
        if event not in compose_mod.KNOWN_EVENTS:
            errors.append(f"compose: tool {tool} -> unknown event: {event!r}")
    # 8. Multi-step paths: plan_path exists for every phase pair.
    for frm in phases_mod.PHASES:
        for to in phases_mod.PHASES:
            path = phases_mod.plan_path(frm, to)
            if path is None:
                errors.append(f"plan_path: no path {frm} -> {to}")
            elif path and path[-1] != to:
                errors.append(f"plan_path: path {frm} -> {to} does not end at {to}")
    # 9. Resume + proactive constants are sane.
    if resume_mod.RESUME_MAX_AGE_S <= 0:
        errors.append("resume: RESUME_MAX_AGE_S must be > 0")
    if proactive_mod.REPLY_WINDOW_S <= 0:
        errors.append("proactive: REPLY_WINDOW_S must be > 0")
    if proactive_mod.DEFAULT_DAYS <= 0:
        errors.append("proactive: DEFAULT_DAYS must be > 0")
    if compose_mod.MAX_LESSONS_CHARS <= 0:
        errors.append("compose: MAX_LESSONS_CHARS must be > 0")

    if errors:
        print(f"validate FAILED ({len(errors)} problems):")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(
        f"validate OK: {len(phases_mod.PHASES)} phases, "
        f"{sum(len(v) for v in phases_mod.ALLOWED.values())} legal transitions, "
        f"{len(TOOL_SCHEMAS)} tools, anchor {len(CORE_ANCHOR)} characters, "
        f"compose {len(compose_mod.KNOWN_EVENTS)} events, "
        f"resume stale after {resume_mod.RESUME_MAX_AGE_S // 3600} hours, "
        f"proactive window {proactive_mod.REPLY_WINDOW_S // 3600} hours"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="mayo-core offline CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    p_status = sub.add_parser("status", help="read-only snapshot of one session")
    p_status.add_argument("--session-id", required=True)
    p_status.add_argument("--data-dir", default=None)
    p_status.add_argument("--limit", type=int, default=10)
    p_status.set_defaults(func=cmd_status)
    p_persona = sub.add_parser(
        "persona", help="effective persona + persona.yaml warnings"
    )
    p_persona.add_argument("--path", default=None)
    p_persona.add_argument("--show", action="store_true")
    p_persona.set_defaults(func=cmd_persona)
    p_validate = sub.add_parser("validate", help="internal consistency check")
    p_validate.set_defaults(func=cmd_validate)
    p_proactive = sub.add_parser(
        "proactive", help="proactive hit-rate summary (read-only)"
    )
    p_proactive.add_argument("--data-dir", default=None)
    p_proactive.add_argument("--days", type=int, default=proactive_mod.DEFAULT_DAYS)
    p_proactive.set_defaults(func=cmd_proactive)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
