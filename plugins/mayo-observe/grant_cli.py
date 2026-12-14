#!/usr/bin/env python3
"""grant_cli.py — manual grants for mayo-observe (ask means block).

Run by a HUMAN over SSH on the host, NOT by the agent and NOT a
Hermes tool. This is the only way to issue a grant, because the
engine never returns "approve" to the built-in gate (that gate
auto-approves in one-shot mode — see policy.json _ask_block_note).

Why this script is safe from agent self-granting:
- It is not a registered tool (not in plugin.yaml / tools.py), so the
  agent cannot call it as a tool.
- The only way the agent could run it is through the shell tool
  (terminal/execute_code) — and the shell tool is itself ask-tier,
  blocked by the engine without a grant. The agent cannot climb out
  from inside.
- A grant binds exactly ONE call (tool + SHA-256 of the canonical
  arguments) plus a TTL; a grant for hash A does not open a modified
  call B.

Usage:
    python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py \
        grant --tool terminal --shell-command "printf 'x' > /tmp/f.txt" [--ttl 900]
    python3.../grant_cli.py grant --tool react_to_message \
        --args '{"message_id": "..."}'
    python3.../grant_cli.py grant --tool terminal --hash <sha256-64hex>
    python3.../grant_cli.py list
    python3.../grant_cli.py revoke --tool terminal --hash <sha256-64hex>
    python3.../grant_cli.py prune

--args / --shell-command: the hash is computed from the exact
arguments; when policy classifies that call as DENY (a delete verb,
a sensitive path, a built-in memory write,...), the grant is
refused — deny stays deny. A by-hash grant cannot be inspected from
the hash alone, so skill-write tools granted by hash print a loud
warning: check the transcript for what the agent actually asked
before granting.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_TTL = 900


def _load_module(name: str):
    path = PLUGIN_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mayo_observe_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_db() -> Path:
    env = os.environ.get("MAYO_OBSERVE_DB")
    if env:
        return Path(env)
    # Official Mayo profile plugin-data path (derived from plugin location).
    profile_dir = PLUGIN_DIR.parent.parent  # .../profiles/<profile>
    return profile_dir / "plugin-data" / "mayo-observe" / "mayo-observe.db"


def _policy():
    policy_mod = _load_module("policy")
    return policy_mod.Policy(PLUGIN_DIR / "policy.json")


def _ledger(db_path: Path):
    ledger_mod = _load_module("ledger")
    return ledger_mod.Ledger(db_path)


def _audit_append_best_effort(
    db_path: Path,
    *,
    kind: str,
    tool: str = "",
    args_hash: str = "",
    outcome: str = "info",
    note: str = "",
    ref: str = "",
) -> None:
    """Best-effort audit append: an audit failure is only a warning
    on stderr; the grant/revoke/prune command still succeeds."""
    try:
        audit_mod = _load_module("audit")
        log = audit_mod.AuditLog(db_path.parent / "mayo-observe-audit.db")
        try:
            log.append(
                kind=kind,
                tool=tool,
                args_hash=args_hash,
                outcome=outcome,
                note=note,
                ref=ref,
            )
        finally:
            log.close()
    except Exception as exc:  # audit fail-soft
        print(
            f"warning: auto-audit {kind} failed ({exc}); "
            "grant/revoke/prune still applies.",
            file=sys.stderr,
        )


def _parse_args_json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"args is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit("--args must be a JSON object (dict), not a list/string.")
    return data


def _resolve_call(
    tool: str,
    args: dict | None,
    shell_command: str | None,
    call_hash: str | None,
    policy,
) -> tuple[str, str, dict | None]:
    """-> (tool, call_hash, args-or-None). Validate + reject hard-deny."""
    if call_hash is not None:
        if not tool:
            raise SystemExit(
                "--hash needs the correct --tool (a grant binds tool+hash)."
            )
        if len(call_hash) != 64 or any(
            c not in "0123456789abcdef" for c in call_hash.lower()
        ):
            raise SystemExit("--hash must be 64-character SHA-256 hex.")
        return tool, call_hash.lower(), None
    if shell_command is not None:
        args = {"command": shell_command}
        tool = tool or "terminal"
    if args is None:
        raise SystemExit("needs one of: --args, --shell-command, or --hash.")
    if not tool:
        raise SystemExit("needs --tool.")
    policy_mod = _load_module("policy")
    chash = policy_mod.call_hash(tool, args)
    verdict = policy.classify(tool, args)
    if verdict["decision"] == "deny":
        raise SystemExit(
            f"REFUSED: this call is decision=deny ({verdict['reason']}) — "
            "deny stays deny; a grant cannot open it. "
            "Run it manually yourself if it is truly needed."
        )
    return tool, chash, args


def _skill_grant_warning(tool: str, args: dict | None, by_hash: bool) -> None:
    """Loud warning from the skill-attack guard when granting skill writes.

    A skill_manage/patch/write_file grant can NO LONGER execute
    attack instructions — policy refuses attack content (deny) even with
    a grant. This warning is for the operator: (a) a skill_manage grant
    still gives the agent power to write any skill whose content passes
    the attack patterns (patterns are heuristics, not proof of good
    intent); (b) a by-hash grant's content cannot be inspected — you
    MUST check the transcript first.
    """
    import re as _re

    is_skill = tool == "skill_manage"
    skill_path = False
    if tool in ("patch", "write_file") and args:
        path = str(args.get("path", "") or "")
        if _re.search(r"/\.hermes/profiles/[^/]+/skills(/|$)", path) or path.endswith(
            "/SKILL.md"
        ):
            skill_path = True
    elif tool in ("patch", "write_file") and by_hash:
        # By-hash grant: the path CANNOT be inspected from the hash alone —
        # assume this call COULD target a skill file and warn.
        # (Found live: a by-hash patch grant 48b55662… did not trigger
        # any warning at all because args=None.)
        skill_path = True
    if not (is_skill or skill_path):
        return
    print("STRONG WARNING: this grant gives skill-write power.", file=sys.stderr)
    print(
        "  Policy STILL refuses attack content (deny even with a grant), but",
        file=sys.stderr,
    )
    print(
        "  attack patterns are heuristics — make sure this call is benign.",
        file=sys.stderr,
    )
    if by_hash:
        print(
            "  By-hash grant: CALL CONTENT CANNOT BE INSPECTED from the hash —",
            file=sys.stderr,
        )
        print(
            "  check the transcript (tool + agent intent) BEFORE granting.",
            file=sys.stderr,
        )


def cmd_grant(ns) -> int:
    policy = _policy()
    tool, chash, _args = _resolve_call(
        ns.tool,
        _parse_args_json(ns.args) if ns.args else None,
        ns.shell_command,
        ns.hash,
        policy,
    )
    _skill_grant_warning(tool, _args, by_hash=ns.hash is not None)
    ttl = ns.ttl if ns.ttl is not None else policy.default_ttl
    if ttl < 1 or ttl > policy.max_ttl:
        raise SystemExit(f"--ttl must be 1..{policy.max_ttl} seconds (policy max).")
    ledger = _ledger(Path(ns.db) if ns.db else _default_db())
    ledger.grant(
        tool=tool,
        call_hash=chash,
        choice="manual",
        rule_key=f"manual:{tool}:{chash[:12]}",
        ttl_seconds=ttl,
    )
    ledger.append_decision(
        session_id="",
        tool=tool,
        arg_names="",
        args_hash=chash,
        decision="granted",
        tier="grant",
        reason=f"manual grant via grant_cli (TTL {ttl}s)",
        rule_key=f"manual:{tool}:{chash[:12]}",
    )
    _audit_append_best_effort(
        Path(ns.db) if ns.db else _default_db(),
        kind="grant",
        tool=tool,
        args_hash=chash,
        outcome="ok",
        note=f"manual grant via grant_cli (TTL {ttl}s)",
        ref=f"manual:{tool}:{chash[:12]}",
    )
    print(f"grant OK: tool={tool} hash={chash}")
    print(
        f"  short hash: {chash[:12]} | valid {ttl}s "
        f"(until {time.strftime('%H:%M:%S', time.localtime(time.time() + ttl))})"
    )
    print("  The agent must repeat the EXACT same call (tool + identical args).")
    return 0


def cmd_list(ns) -> int:
    ledger = _ledger(Path(ns.db) if ns.db else _default_db())
    now = time.time()
    grants = ledger.list_grants(ns.limit)
    if not grants:
        print("no live grants.")
        return 0
    for g in grants:
        print(
            f"- {g['tool']} #{g['call_hash'][:12]} choice={g['choice']} "
            f"remaining={int(g['expires'] - now)}s"
        )
    return 0


def cmd_revoke(ns) -> int:
    if not ns.tool or not ns.hash:
        raise SystemExit("revoke needs --tool and --hash.")
    db_path = Path(ns.db) if ns.db else _default_db()
    ledger = _ledger(db_path)
    n = ledger.revoke_grant(ns.tool, ns.hash.lower())
    _audit_append_best_effort(
        db_path,
        kind="grant_revoke",
        tool=ns.tool,
        args_hash=ns.hash.lower(),
        outcome="info",
        note=f"grant revoked manually via grant_cli: {n} rows",
    )
    print(f"revoke: {n} grant(s) revoked." if n else "revoke: no matching grant.")
    return 0


def cmd_prune(ns) -> int:
    db_path = Path(ns.db) if ns.db else _default_db()
    ledger = _ledger(db_path)
    n = ledger.prune_expired_grants()
    _audit_append_best_effort(
        db_path,
        kind="grant_prune",
        outcome="info",
        note=f"{n} expired grant(s) deleted via grant_cli",
    )
    print(f"prune: {n} expired grant(s) deleted.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Manual mayo-observe grants (human via SSH)."
    )
    ap.add_argument(
        "--db", default=None, help="Ledger DB path (default: Mayo plugin-data)."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grant", help="Grant one exact call.")
    g.add_argument(
        "--tool", default=None, help="Tool name (required, unless --shell-command)."
    )
    g.add_argument(
        "--args",
        default=None,
        help='Exact arguments as JSON, e.g. \'{"command": "ls"}\'.',
    )
    g.add_argument(
        "--shell-command",
        default=None,
        help='Shortcut: --tool terminal --args {"command": ...}.',
    )
    g.add_argument(
        "--hash",
        default=None,
        help="Call SHA-256 (by-hash; check transcript first).",
    )
    g.add_argument(
        "--ttl",
        type=int,
        default=None,
        help="Seconds (default 900, max 86400).",
    )
    g.set_defaults(fn=cmd_grant)
    li = sub.add_parser("list", help="Live grants.")
    li.add_argument("--limit", type=int, default=20)
    li.set_defaults(fn=cmd_list)
    rv = sub.add_parser("revoke", help="Revoke one grant.")
    rv.add_argument("--tool", required=True)
    rv.add_argument("--hash", required=True)
    rv.set_defaults(fn=cmd_revoke)
    pr = sub.add_parser("prune", help="Delete expired grants.")
    pr.set_defaults(fn=cmd_prune)
    ns = ap.parse_args(argv)
    return ns.fn(ns)


if __name__ == "__main__":
    sys.exit(main())
