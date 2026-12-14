#!/usr/bin/env python3
"""Diff a Hermes tool inventory against mayo-observe policy.json.

Why: mayo-observe denies any tool that is missing from policy.json
(unknown = deny, fail-closed). Every Hermes upgrade that adds tools
therefore makes those tools dead until a human maps them. This
script makes that mapping a checklist instead of a surprise:

  - UNMAPPED: in the inventory, absent from policy.json. Each gets a
    conservative suggested tier (never an auto-allow tier on a name
    guess alone, except a pure-read name pattern that still says
    "verify no side effects first").
  - MISSING: in policy.json, absent from the inventory. Usually MCP
    tools, Mayo plugin tools, or legacy aliases — listed so a human
    can tell "renamed upstream" from "expected", never auto-removed.
  - ABSENT BY DESIGN: names policy.json deliberately does not map
    because the decision is made from the call arguments (the
    built-in ``memory`` tool). Reported separately, not as unmapped.

Inventory sources (pick one):
  --inventory FILE   text (one tool name per line, ``#`` comments ok)
                     or JSON (list of names, or object whose keys are
                     names)
  --inventory -      same, from stdin
  --hermes-src DIR   best-effort scan of a Hermes checkout:
                     ``registry.register(name="...")`` calls under
                     tools/ and agent/. Labelled best-effort in the
                     output: tools registered other ways (schema
                     dicts, plugins, MCP) are missed, and a name in
                     source is not proof it is exposed to the agent.
                     For an exact answer, feed --inventory.

Mayo's own plugin tools (provides_tools in plugins/*/plugin.yaml)
are always added to the inventory, so MISSING only lists non-Mayo
names unless --no-mayo-tools is given.

Exit codes: 0 = nothing unmapped, 2 = unmapped tools found,
1 = usage/IO error. ``--json`` prints a machine-readable report.

Stdlib only. Read-only: this script never edits policy.json.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLICY = ROOT / "plugins" / "mayo-observe" / "policy.json"

# Names whose tier is decided from arguments, not the table.
ABSENT_BY_DESIGN = {
    "memory": "tier decided by the 'action' argument "
    "(read actions allow, non-read denied)",
}

# Conservative suggestion rules, first match wins. Every suggestion
# is an ask/deny tier except the pure-read pattern at the end, and
# even that is labelled verify-first. A name is not evidence: the
# human mapping the tool must read what it actually does.
_SUGGESTIONS: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"(delete|remove|destroy|purge|wipe|drop_|_drop)"),
        "delete",
        "name suggests destruction; ask-tier until proven otherwise",
    ),
    (
        re.compile(r"(purchase|pay|buy|checkout|order|billing|charge)"),
        "purchase",
        "name suggests spending money; ask-tier",
    ),
    (
        re.compile(
            r"(send|post|publish|message|dm_|reply|comment|share|"
            r"upload|email|notify|announce)"
        ),
        "send",
        "name suggests an external send; ask-tier, never auto-approve",
    ),
    (
        re.compile(
            r"(shell|exec|terminal|command|run_|_run|code|eval|"
            r"spawn|process|kill|sudo|install)"
        ),
        "shell",
        "name suggests arbitrary execution; ask-tier",
    ),
    (
        re.compile(r"(browser|computer|click|navigate|tab_|window)"),
        "send",
        "browser/computer control acts on logged-in accounts; ask-tier",
    ),
    (
        re.compile(
            r"(create|update|edit|write|set_|_set|add_|manage|"
            r"schedule|cron|delegate|start|stop|pause|resume)"
        ),
        "spin",
        "name suggests a state change; ask-tier (spin)",
    ),
    (
        re.compile(
            r"^(get|list|search|read|view|show|check|status|find|"
            r"fetch|lookup|describe|inspect)_"
        ),
        "read",
        "pure-read name pattern ONLY: verify the tool has no side "
        "effects (no writes, no sends, no spend) before mapping read",
    ),
]


def suggest_tier(name: str) -> tuple[str, str]:
    lowered = name.lower()
    for pattern, tier, why in _SUGGESTIONS:
        if pattern.search(lowered):
            return tier, why
    return (
        "unknown (keep deny)",
        "no pattern matched; keep deny until a human reads the tool",
    )


def load_policy(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    tools = data.get("tools")
    if not isinstance(tools, dict) or not tools:
        raise ValueError(f"{path}: no 'tools' table")
    return {str(k): str(v) for k, v in tools.items()}


def parse_inventory(text: str) -> set[str]:
    text = text.strip()
    if not text:
        return set()
    if text[0] in "[{":
        data = json.loads(text)
        if isinstance(data, dict):
            return {str(k) for k in data}
        return {str(x) for x in data}
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().strip(",")
        if line:
            names.add(line.split()[0])
    return names


def scan_hermes_src(src: Path) -> set[str]:
    """Best-effort: registry.register(name="...") in tools/ + agent/.

    Narrow on purpose: a bare ``name="..."`` scan also catches
    toolset names, context profiles, and other non-tools, which
    drowns the real unmapped tools in noise.
    """
    names: set[str] = set()
    pattern = re.compile(r'\.register\(\s*name\s*=\s*"([a-z][a-z0-9_]*)"')
    for base in ("tools", "agent"):
        folder = src / base
        if not folder.is_dir():
            continue
        for path in folder.rglob("*.py"):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            names.update(pattern.findall(text))
    return names


def mayo_plugin_tools(root: Path) -> set[str]:
    names: set[str] = set()
    for yaml_path in sorted((root / "plugins").glob("mayo-*/plugin.yaml")):
        match = re.search(
            r"^provides_tools:\n((?:  - .+\n)+)",
            yaml_path.read_text(encoding="utf-8"),
            re.M,
        )
        if match:
            names.update(
                line.strip()[2:].strip() for line in match.group(1).splitlines()
            )
    return names


def diff(policy: dict[str, str], inventory: set[str]) -> dict:
    unmapped = []
    absent_by_design = []
    for name in sorted(inventory - set(policy)):
        if name in ABSENT_BY_DESIGN:
            absent_by_design.append({"tool": name, "reason": ABSENT_BY_DESIGN[name]})
            continue
        tier, why = suggest_tier(name)
        unmapped.append({"tool": name, "suggested_tier": tier, "why": why})
    missing = [
        {"tool": name, "policy_tier": policy[name]}
        for name in sorted(set(policy) - inventory)
    ]
    return {
        "policy_tools": len(policy),
        "inventory_tools": len(inventory),
        "unmapped": unmapped,
        "absent_by_design": absent_by_design,
        "missing_from_inventory": missing,
    }


def render_text(report: dict, source_label: str) -> str:
    lines = [
        f"policy tools: {report['policy_tools']}  "
        f"inventory tools: {report['inventory_tools']}  "
        f"({source_label})",
        "",
    ]
    if report["unmapped"]:
        lines.append(
            f"UNMAPPED ({len(report['unmapped'])}) — denied by policy "
            "until a human maps them in policy.json:"
        )
        for item in report["unmapped"]:
            lines.append(
                f"  {item['tool']}: suggested tier "
                f"{item['suggested_tier']} — {item['why']}"
            )
    else:
        lines.append("UNMAPPED: none — every inventory tool is mapped.")
    if report["absent_by_design"]:
        lines.append("")
        lines.append("ABSENT BY DESIGN (not unmapped):")
        for item in report["absent_by_design"]:
            lines.append(f"  {item['tool']}: {item['reason']}")
    lines.append("")
    if report["missing_from_inventory"]:
        lines.append(
            f"MISSING FROM INVENTORY "
            f"({len(report['missing_from_inventory'])}) — in policy.json "
            "but not in the inventory (MCP tools, aliases, or renamed "
            "upstream; check, do not auto-remove):"
        )
        for item in report["missing_from_inventory"]:
            lines.append(f"  {item['tool']} (tier {item['policy_tier']})")
    else:
        lines.append("MISSING FROM INVENTORY: none.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--inventory", help="file path, or - for stdin")
    group.add_argument(
        "--hermes-src",
        type=Path,
        help="Hermes checkout to scan (best-effort name= scan)",
    )
    parser.add_argument(
        "--no-mayo-tools",
        action="store_true",
        help="do not add Mayo provides_tools to the inventory",
    )
    parser.add_argument("--json", action="store_true", help="JSON report")
    args = parser.parse_args(argv)

    try:
        policy = load_policy(args.policy)
        if args.hermes_src:
            inventory = scan_hermes_src(args.hermes_src)
            label = f"best-effort source scan of {args.hermes_src}"
            if not inventory:
                print(
                    f"error: no tool names found under {args.hermes_src} "
                    "(expected tools/ and/or agent/ with "
                    "registry.register(name=...) calls)",
                    file=sys.stderr,
                )
                return 1
        elif args.inventory == "-":
            inventory = parse_inventory(sys.stdin.read())
            label = "stdin inventory"
        else:
            inventory = parse_inventory(
                Path(args.inventory).read_text(encoding="utf-8")
            )
            label = f"inventory {args.inventory}"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not args.no_mayo_tools:
        inventory |= mayo_plugin_tools(ROOT)

    report = diff(policy, inventory)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_text(report, label))
    return 2 if report["unmapped"] else 0


if __name__ == "__main__":
    sys.exit(main())
