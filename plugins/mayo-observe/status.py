"""observe_status — one read-only call answering "is it healthy?".

Before this tool, checking observability meant calling several
separate status tools, and in practice the agent did not call them
because a grant was blocked — even though status itself worked. This
tool combines everything in one read-tier call (no grant needed):
plugin versions, policy, guards, ledger, audit, anchors, hooks, and
the plugin list.

Read-only, fail-soft per section: one failing source (e.g. an
unreadable config) does not fail the whole status — that section is
reported {"available": False, "reason":...} and the turn continues.
It NEVER changes a switch: there is no write path here and no
set-guard tool; switches change only by a human via guard_cli.py
(SSH), ``hermes plugins disable``, or editing config.yaml.

Sources (all read-only):
- engine: policy (enabled/modules/guards), ledger verify + grants,
  audit verify + anchors.
- <profile>/config.yaml: enabled/disabled plugin list + registered
  hooks (a minimal line parser for that file's shape — not general
  YAML; a parse failure reports the section unavailable).
- <profile>/shell-hooks-allowlist.json: approved (event, command)
  pairs — a registered hook that is not allowlisted is reported
  allowlisted=False (that hook will not run).
- <profile>/plugins/<name>/plugin.yaml|plugin.json: each plugin's
  version.

Standard library only. Never writes state.db, Hermes core, or
profile files.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .engine import PLUGIN_VERSION


def _profile_dir(engine) -> Path:
    """Profile directory from the plugin location — no hardcoded profile name.

    No .resolve: if the plugin dir is a symlink, resolve returns
    the real target and profile derivation fails.
    """
    return Path(engine.plugin_dir).parent.parent


def _read_text(path: Path, limit: int = 200_000) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > limit:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# -- minimal config.yaml parser (the shape the Mayo profile uses) --------
def _parse_config(text: str) -> dict[str, Any]:
    """Take plugins.enabled/disabled + hooks from config.yaml.

    Recognized shape (2-space indent, as Hermes writes it):
        plugins:
          enabled:
            - heartbeat2
          disabled: []
        hooks:
          pre_tool_call:
            - matcher: "..."
              command: "/path/hook.py"
              timeout: 30
          post_llm_call:
            - command: "/path/hook.py"
    Other values are ignored. Not a general YAML parser — if the
    shape changes, return what parsed + "parse_note".
    """
    plugins: dict[str, list[str]] = {"enabled": [], "disabled": []}
    hooks: list[dict[str, Any]] = []
    section = None  # 'plugins' | 'hooks' | None
    plugin_list = None  # 'enabled' | 'disabled' | None
    hook_event = None  # current event name
    cur_hook: dict[str, Any] | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0 and line.endswith(":"):
            section = line[:-1]
            plugin_list = None
            hook_event = None
            cur_hook = None
            continue
        if section == "plugins" and indent == 2:
            if line in ("enabled:", "disabled:"):
                plugin_list = line[:-1]
                if line.endswith("[]"):
                    plugin_list = None
                continue
            m = re.fullmatch(r"(enabled|disabled): \[(.*)\]", line)
            if m:
                plugin_list = None
                names = [
                    n.strip().strip("'\"") for n in m.group(2).split(",") if n.strip()
                ]
                plugins[m.group(1)] = names
                continue
            plugin_list = None
        if (
            section == "plugins"
            and indent == 4
            and plugin_list
            and line.startswith("- ")
        ):
            plugins[plugin_list].append(line[2:].strip().strip("'\""))
            continue
        if section == "hooks" and indent == 2 and line.endswith(":"):
            hook_event = line[:-1]
            cur_hook = None
            continue
        if section == "hooks" and hook_event and line.startswith("- "):
            cur_hook = {"event": hook_event, "command": None, "matcher": None}
            hooks.append(cur_hook)
            rest = line[2:].strip()
            if rest.startswith("command:"):
                cur_hook["command"] = rest[len("command:") :].strip().strip("'\"")
            elif rest.startswith("matcher:"):
                cur_hook["matcher"] = rest[len("matcher:") :].strip().strip("'\"")
            continue
        if section == "hooks" and cur_hook is not None and indent >= 4:
            if line.startswith("command:"):
                cur_hook["command"] = line[len("command:") :].strip().strip("'\"")
            elif line.startswith("matcher:"):
                cur_hook["matcher"] = line[len("matcher:") :].strip().strip("'\"")
    return {"plugins": plugins, "hooks": hooks}


def _allowlist_pairs(profile_dir: Path) -> set[tuple[str, str]] | None:
    """Approved (event, command) pairs — from both lists in the
    allowlist file (allowlist = active gate, approvals = history; both
    are read, because live entries sit in approvals). None = no file."""
    path = profile_dir / "shell-hooks-allowlist.json"
    text = _read_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    pairs: set[tuple[str, str]] = set()
    if isinstance(data, dict):
        for key in ("allowlist", "approvals"):
            rows = data.get(key)
            if isinstance(rows, list):
                for row in rows:
                    if (
                        isinstance(row, dict)
                        and row.get("event")
                        and row.get("command")
                    ):
                        pairs.add((str(row["event"]), str(row["command"])))
    return pairs


def _plugin_version(profile_dir: Path, name: str) -> str:
    """Plugin version from plugin.yaml (or plugin.json) — 'unknown' if
    unreadable. Never raises."""
    pdir = profile_dir / "plugins" / name
    text = _read_text(pdir / "plugin.yaml", limit=50_000)
    if text is not None:
        m = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", text, re.MULTILINE)
        if m:
            return m.group(1)
    text = _read_text(pdir / "plugin.json", limit=50_000)
    if text is not None:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("version"):
            return str(data["version"])
    return "unknown"


def _section_ledger(engine) -> dict[str, Any]:
    try:
        ledger = engine._ledger_or_raise()
        v = ledger.verify()
        now = time.time()
        alive = [g for g in ledger.list_grants(100) if float(g.get("expires", 0)) > now]
        return {
            "available": True,
            "verify": {
                "ok": bool(v.get("ok")),
                "rows_checked": v.get("rows_checked"),
                "first_bad_id": v.get("first_bad_id"),
                "grants_checked": v.get("grants_checked"),
            },
            "decisions": ledger.count_decisions(),
            "grants_alive": len(alive),
        }
    except Exception as exc:  # fail-soft per section
        return {"available": False, "reason": str(exc)}


def _section_audit(engine) -> dict[str, Any]:
    out: dict[str, Any] = {"available": False}
    try:
        log = engine._audit_or_raise()
        v = log.verify()
        out = {
            "available": True,
            "verify": {
                "ok": bool(v.get("ok")),
                "rows_checked": v.get("rows_checked"),
                "first_bad_id": v.get("first_bad_id"),
            },
        }
    except Exception as exc:  # fail-soft per section
        out = {"available": False, "reason": str(exc)}
    # Newest anchor (if any): cross-verify, fail-soft.
    try:
        anchors_dir = Path(engine.audit_db_path).parent / "anchors"
        files = (
            sorted(anchors_dir.glob("anchor-*.json")) if anchors_dir.is_dir() else []
        )
        if not files:
            out["anchor"] = {"checked": False, "reason": "no anchor"}
            return out
        latest = files[-1]
        record = json.loads(latest.read_text(encoding="utf-8"))
        export = record.get("export_path") or record.get("export")
        log = engine._audit_or_raise()
        if export:
            res = log.verify_against_anchor(latest, export)
            out["anchor"] = {
                "checked": True,
                "file": latest.name,
                "event_count": record.get("event_count"),
                "ok": bool(res.get("ok")),
                "db_event_count": res.get("db_event_count"),
            }
        else:
            out["anchor"] = {
                "checked": False,
                "file": latest.name,
                "reason": "anchor record without export_path",
            }
    except Exception as exc:  # fail-soft per section
        out["anchor"] = {"checked": False, "reason": str(exc)}
    return out


def collect_status(engine) -> dict[str, Any]:
    """One observability snapshot. Never raises (fail-soft)."""
    profile_dir = _profile_dir(engine)
    status: dict[str, Any] = {
        "plugin": "mayo-observe",
        "version": PLUGIN_VERSION,
        "profile": profile_dir.name,
    }
    # -- policy: enabled / modules / guards --------------------------------
    try:
        policy = engine._policy_or_raise()
        status["policy"] = {
            "available": True,
            "enabled": bool(policy.enabled),
            "modules": {
                "session_search": engine.module_enabled("session_search"),
                "audit_log": engine.module_enabled("audit_log"),
            },
            "guards": policy.guard_status(),
            # Batch D (C6/C17): the live registry surface — how many
            # tools this policy knows, and the standing auto-approve
            # rules with expiry. A tool missing here is unknown-deny
            # until the gateway restarts with a newer policy.
            "registry": {
                "policy_tools": len(policy.tools),
                "note": "tools not in this registry are denied"
                " (fail-closed); new plugin tools appear only after"
                " a gateway restart loads the new policy",
            },
            "auto_approve": policy.auto_approve_status(),
        }
    except Exception as exc:  # fail-soft per section
        status["policy"] = {"available": False, "reason": str(exc)}
    # -- ledger + audit ----------------------------------------------------
    status["ledger"] = _section_ledger(engine)
    status["audit"] = _section_audit(engine)
    # -- config.yaml: plugin + hook ----------------------------------------
    cfg_text = _read_text(profile_dir / "config.yaml")
    if cfg_text is None:
        status["config"] = {"available": False, "reason": "config.yaml unreadable"}
        status["plugins"] = {"available": False, "reason": "config.yaml unreadable"}
        status["hooks"] = {"available": False, "reason": "config.yaml unreadable"}
        return status
    parsed = _parse_config(cfg_text)
    status["config"] = {"available": True, "version": None}
    m = re.search(r"^_config_version:\s*(\S+)", cfg_text, re.MULTILINE)
    if m:
        status["config"]["version"] = m.group(1)
    pairs = _allowlist_pairs(profile_dir)
    status["plugins"] = {
        "available": True,
        "enabled": [
            {"name": n, "version": _plugin_version(profile_dir, n)}
            for n in parsed["plugins"]["enabled"]
        ],
        "disabled": [
            {"name": n, "version": _plugin_version(profile_dir, n)}
            for n in parsed["plugins"]["disabled"]
        ],
        "toggle_via": "hermes -p <profile> plugins disable|enable <name>",
    }
    hook_rows = []
    for h in parsed["hooks"]:
        cmd = h.get("command") or ""
        allowlisted = None
        if pairs is not None and cmd:
            allowlisted = (str(h["event"]), cmd) in pairs
        hook_rows.append(
            {
                "event": h["event"],
                "command": Path(cmd).name if cmd else None,
                "matcher": h.get("matcher"),
                "allowlisted": allowlisted,
            }
        )
    status["hooks"] = {
        "available": True,
        "count": len(hook_rows),
        "allowlist_present": pairs is not None,
        "items": hook_rows,
        "toggle_via": (
            "delete/comment out the entry in config.yaml hooks: "
            "(+ delete the pair in shell-hooks-allowlist.json); "
            "a gateway restart is needed for already-wired hooks"
        ),
    }
    status["toggle_help"] = {
        "guards": "guard_cli.py set <guard> on|off --confirm <guard> (human via SSH)",
        "modules": "'modules' key in policy.json (session_search/audit_log)",
        "kill_switch": (
            "'enabled' key in policy.json (false = policy fully off, all allow)"
        ),
        "ask_means_block": (
            "ALWAYS ON — not a switch (built-in auto-approve gate in -z)"
        ),
    }
    return status
