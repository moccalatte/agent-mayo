#!/usr/bin/env python3
"""guard_cli.py — per-guard on/off switches for mayo-observe.

Run by a HUMAN over SSH on the host, NOT by the agent and NOT a
Hermes tool — like grant_cli.py. The agent must not switch off its
own oversight: no agent tool changes "guards", and the only way the
agent could run this script is through the shell tool (ask-tier,
blocked by the engine without a grant).

Off semantics (per guard, not all-or-nothing): a disabled guard is
skipped and the decision falls back to the tool's base tier — except
memory_write_deny, whose off state returns the write_local tier
(allow). A disabled guard is ALWAYS named in the ledger decision
reason ("guard <name> OFF"). ask_means_block CANNOT be switched off:
the built-in gate auto-approves in one-shot mode, so switching it
off would mean allow without a human.

Usage:
    python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/guard_cli.py list
    python3.../guard_cli.py set <guard> on|off --confirm <guard>
    python3.../guard_cli.py explain <guard>

Changes are written atomically to policy.json (tmp + rename) and
appended to the audit log (best-effort). --confirm MUST name the same
guard — it prevents a typo from disabling the wrong guard.
Standard library only. Never writes state.db or Hermes core files.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent


def _load_module(name: str):
    path = PLUGIN_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mayo_observe_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _policy_path(ns) -> Path:
    if getattr(ns, "policy", None):
        return Path(ns.policy).expanduser()
    return PLUGIN_DIR / "policy.json"


def _read_policy(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"guard_cli: policy unreadable ({path}): {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not isinstance(data, dict) or "tools" not in data:
        print(f"guard_cli: policy incomplete: {path}", file=sys.stderr)
        raise SystemExit(2)
    return data


def _audit_append_best_effort(kind: str, note: str, policy_path: Path) -> None:
    """Audit DB dir is derived from the policy file's location, so tests
    with --policy in a temp dir write their audit there, never into the
    repo. In production the policy lives in the plugin dir, so this
    resolves to the profile's plugin-data/mayo-observe/ as usual."""
    try:
        audit_mod = _load_module("audit")
        db = (
            policy_path.parent.parent.parent
            / "plugin-data"
            / "mayo-observe"
            / "mayo-observe-audit.db"
        )
        log = audit_mod.AuditLog(db)
        log.append(
            kind=kind, tool="guard_cli", actor="human", outcome="info", note=note[:280]
        )
    except Exception as exc:  # audit fail-soft
        print(
            f"warning: auto-audit {kind} failed ({exc}); command still succeeded",
            file=sys.stderr,
        )


def _guards(policy_mod, data: dict) -> dict:
    raw = data.get("guards", {}) or {}
    return {name: bool(raw.get(name, True)) for name in policy_mod.GUARDS}


def cmd_list(ns) -> int:
    policy_mod = _load_module("policy")
    data = _read_policy(_policy_path(ns))
    print(f"policy: {_policy_path(ns)} (enabled={bool(data.get('enabled', True))})")
    for name, desc in policy_mod.GUARDS.items():
        on = bool((data.get("guards", {}) or {}).get(name, True))
        print(f"  {'ON ' if on else 'OFF'}  {name}: {desc}")
    print(
        "  ON   ask_means_block: ask without a grant -> block; ALWAYS ON "
        "(cannot be switched off — built-in auto-approve gate in -z)."
    )
    print(
        "Change only as a human via: guard_cli.py set <guard> on|off --confirm <guard>"
    )
    return 0


def cmd_explain(ns) -> int:
    policy_mod = _load_module("policy")
    data = _read_policy(_policy_path(ns))
    if ns.guard == "ask_means_block":
        print(
            "ask_means_block: ask without a grant -> block. ALWAYS ON, cannot "
            "be switched off — built-in auto-approve gate in -z (f3-ask)."
        )
        return 0
    if ns.guard not in policy_mod.GUARDS:
        print(
            f"guard_cli: unknown guard: {ns.guard!r} "
            f"(choose: {', '.join(policy_mod.GUARDS)})",
            file=sys.stderr,
        )
        return 2
    on = bool((data.get("guards", {}) or {}).get(ns.guard, True))
    print(f"{ns.guard}: {'ON' if on else 'OFF'} — {policy_mod.GUARDS[ns.guard]}")
    if not on:
        print(
            "WARNING: this guard is OFF — decisions that used to "
            "deny/ask from it now fall back to the tool's base tier (see "
            "policy.py GUARDS). Switch it back on when done."
        )
    return 0


def cmd_set(ns) -> int:
    policy_mod = _load_module("policy")
    if ns.guard not in policy_mod.GUARDS:
        print(
            f"guard_cli: unknown guard: {ns.guard!r} "
            f"(choose: {', '.join(policy_mod.GUARDS)})",
            file=sys.stderr,
        )
        return 2
    if ns.confirm != ns.guard:
        print(
            "guard_cli: --confirm MUST name the same guard "
            f"({ns.guard!r}); got {ns.confirm!r}. Cancelled.",
            file=sys.stderr,
        )
        return 2
    target = ns.state == "on"
    path = _policy_path(ns)
    data = _read_policy(path)
    guards = _guards(policy_mod, data)
    if guards[ns.guard] == target:
        print(f"{ns.guard} already {'ON' if target else 'OFF'} — no change.")
        return 0
    print(
        "STRONG WARNING: "
        + (
            f"switching off guard {ns.guard!r} — {policy_mod.GUARDS[ns.guard]}. "
            "Decisions that used to deny/ask from it now fall back to the "
            "tool's base tier. Make sure this is what you want, and switch "
            "it back on when done."
            if not target
            else f"switching guard {ns.guard!r} back on — full oversight restored."
        )
    )
    data["guards"] = {**guards, ns.guard: target}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(path)
    _audit_append_best_effort(
        "guard_set",
        f"guard {ns.guard} -> {'on' if target else 'off'} (human via guard_cli)",
        path,
    )
    print(
        f"{ns.guard} -> {'ON' if target else 'OFF'} (policy.json updated; "
        "the engine reloads it when the mtime changes)."
    )
    return 0


def _dispatch(argv=None) -> int:
    p = argparse.ArgumentParser(prog="guard_cli")
    p.add_argument("--policy", default="", help="policy.json (default: plugin dir)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    e = sub.add_parser("explain")
    e.add_argument("guard")
    s = sub.add_parser("set")
    s.add_argument("guard")
    s.add_argument("state", choices=["on", "off"])
    s.add_argument("--confirm", required=True, help="must name the same guard")
    ns = p.parse_args(argv)
    return {"list": cmd_list, "explain": cmd_explain, "set": cmd_set}[ns.cmd](ns)


if __name__ == "__main__":
    raise SystemExit(_dispatch())
