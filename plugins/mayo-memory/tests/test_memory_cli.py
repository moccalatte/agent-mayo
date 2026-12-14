#!/usr/bin/env python3
"""Tests for the mayo-memory plugin CLI.

Run: python3 test_memory_cli.py
(from plugins/mayo-memory/tests/; stdlib only. Temp vault + temp fake
profile plugin-data dir; nothing live is touched.)

Coverage:
  register() registers ONE CLI command named "mayo-memory" (the
      same pattern as mayo-executor) + tools/hooks stay registered.
  The Hermes parser (via _setup_argparse) parses the same 17
      subcommands as the script; --vault/--db are REFUSED (injected
      from config, not flags) — an argparse error.
  handle() status uses the config vault + the live DB from a fake
      plugin_storage (not the shadow, not --db) — the JSON envelope
      carries the right db path and the DB file is created there.
  handle() remember -> recall round-trip through the adapter path
      (the claim value comes back intact).
  The python3 cli.py --vault/--db script still runs after the
      refactor (script-path equivalence; same envelope + version).
  The script build_parser() and the Hermes parser register the
      SAME subcommands (no drift).
"""

import argparse
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import types
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


EXPECTED_CMDS = {
    "remember",
    "recall",
    "supersede",
    "revise",
    "merge",
    "status",
    "rebuild",
    "dream",
    "adopt",
    "review",
    "conflicts",
    "digest",
    "triage",
    "pin",
    "unpin",
    "confirm",
    "deprecate",
    "restore",
    "queue",
    "get",
    "dedupe",
    "cleanup-deleted",
}
assert len(EXPECTED_CMDS) == 22, len(EXPECTED_CMDS)


def _load_package():
    """Load the plugin as the `mayo_memory` package (relative imports)."""
    if "mayo_memory" in sys.modules:
        return sys.modules["mayo_memory"]
    pkg = types.ModuleType("mayo_memory")
    pkg.__path__ = [str(PLUGIN)]
    sys.modules["mayo_memory"] = pkg
    spec = importlib.util.spec_from_file_location(
        "mayo_memory.__init__", PLUGIN / "__init__.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mayo_memory.__init__"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Minimal Hermes ctx: record every registration."""

    def __init__(self, vault=""):
        self.vault = vault
        self.tools = []
        self.hooks = []
        self.sections = []
        self.cli_commands = []

    def get_config(self, key, default=None):
        if key == "vault":
            return self.vault
        return default

    def register_tool(self, *a, **kw):
        self.tools.append((a, kw))

    def register_hook(self, *a, **kw):
        self.hooks.append((a, kw))

    def register_system_prompt_section(self, *a, **kw):
        self.sections.append((a, kw))

    def register_cli_command(self, **kw):
        self.cli_commands.append(kw)

    @property
    def dispatch_tool(self):
        return None


def _hermes_parser(cli_cmd):
    """Argparse parser as the Hermes host builds it for one CLI."""
    top = argparse.ArgumentParser(prog="hermes")
    subs = top.add_subparsers(dest="cli")
    p = subs.add_parser("mayo-memory")
    cli_cmd["setup_fn"](p)
    return top


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-memcli-"))
    vault = tmp / "vault"
    vault.mkdir()
    # Fake plugin_storage: plugin_data_dir -> temp profile dir.
    profile_data = tmp / "profiles" / "mayo" / "plugin-data" / "mayo-memory"
    profile_data.mkdir(parents=True)

    plugins_pkg = types.ModuleType("plugins")
    plugins_pkg.__path__ = []
    storage = types.ModuleType("plugins.plugin_storage")

    def _plugin_data_dir(name):
        return profile_data if name == "mayo-memory" else profile_data.parent / name

    storage.plugin_data_dir = _plugin_data_dir
    plugins_pkg.plugin_storage = storage
    sys.modules["plugins"] = plugins_pkg
    sys.modules["plugins.plugin_storage"] = storage

    mod = _load_package()
    from mayo_memory import memory_cli

    # ---: register() ---
    ctx = FakeCtx(vault=str(vault))
    mod.register(ctx)
    check(
        "C1 register_cli_command mayo-memory registered once",
        len([c for c in ctx.cli_commands if c.get("name") == "mayo-memory"]) == 1,
        str([c.get("name") for c in ctx.cli_commands]),
    )
    check(
        "C1 setup_fn = memory_cli._setup_argparse",
        [c for c in ctx.cli_commands if c.get("name") == "mayo-memory"][0]["setup_fn"]
        is memory_cli._setup_argparse,
    )
    check("C1 tools still registered (11)", len(ctx.tools) == 11, str(len(ctx.tools)))
    check("C1 hooks still registered (5)", len(ctx.hooks) == 5, str(len(ctx.hooks)))
    # --- memory_pin(action=pin|unpin, REQUIRED) ---
    # FakeCtx stores tools as a list of (args, kwargs); take the
    # handler from the register_tool kwargs.
    _pin = next(kw["handler"] for _a, kw in ctx.tools if kw.get("name") == "memory_pin")
    check(
        "C4 memory_unpin no longer registered",
        not any(kw.get("name") == "memory_unpin" for _a, kw in ctx.tools),
    )
    check(
        "C4 memory_pin without action refused",
        json.loads(_pin({"id": "x"}))["ok"] is False,
    )
    check(
        "C4 memory_pin unknown action refused",
        json.loads(_pin({"id": "x", "action": "bogus"}))["ok"] is False,
    )
    check(
        "C4 memory_pin unpin unknown id lenient (ok True)",
        json.loads(_pin({"id": "tidak-ada", "action": "unpin"}))["ok"] is True,
    )
    check(
        "C4 memory_pin pin unknown id strict (ok False)",
        json.loads(_pin({"id": "tidak-ada", "action": "pin"}))["ok"] is False,
    )
    cli_cmd = [c for c in ctx.cli_commands if c.get("name") == "mayo-memory"][0]

    # --- Hermes parser vs script ---
    from mayo_memory import cli as cli_mod

    top = _hermes_parser(cli_cmd)
    hermes_cmds = set()
    for act in top._actions:
        if isinstance(act, argparse._SubParsersAction):
            hermes_cmds |= set(act.choices)
    # Subparsers under "mayo-memory": take them from that parser
    mm_parser = None
    for act in top._actions:
        if isinstance(act, argparse._SubParsersAction):
            mm_parser = act.choices["mayo-memory"]
    sub_cmds = set()
    for act in mm_parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            sub_cmds |= set(act.choices)
    check(
        # 12 -> 11 tools (memory_unpin folded into memory_pin).
        # Pre-existing: "restore" was added to EXPECTED_CMDS — the
        # Hermes parser + script were already 22, the test still 21.
        "C6 Hermes parser = 22 subcommands",
        sub_cmds == EXPECTED_CMDS,
        f"diff={sub_cmds ^ EXPECTED_CMDS}",
    )
    script_cmds = set()
    sp = cli_mod.build_parser()
    for act in sp._actions:
        if isinstance(act, argparse._SubParsersAction):
            script_cmds |= set(act.choices)
    check(
        "C6 script parser = 22 subcommands",
        script_cmds == EXPECTED_CMDS,
        f"diff={script_cmds ^ EXPECTED_CMDS}",
    )
    check("C6 Hermes == script (no drift)", sub_cmds == script_cmds)

    def parse_ok(argv):
        try:
            top.parse_args(argv)
            return True
        except SystemExit:
            return False

    check("C2 parse status OK", parse_ok(["mayo-memory", "status"]))
    check(
        "C2 parse recall OK", parse_ok(["mayo-memory", "recall", "--query", "jadwal"])
    )
    check(
        "C2 parse remember OK",
        parse_ok(
            [
                "mayo-memory",
                "remember",
                "--subject",
                "s",
                "--relation",
                "r",
                "--object",
                "o",
                "--evidence",
                "e",
            ]
        ),
    )
    check(
        "C2 --vault REFUSED on the Hermes path",
        not parse_ok(["mayo-memory", "--vault", "/tmp/x", "status"]),
    )
    check(
        "C2 --db REFUSED on the Hermes path",
        not parse_ok(["mayo-memory", "--db", "/tmp/x.db", "status"]),
    )

    # --- handle() status uses the fake live DB ---
    handler = cli_cmd["handler_fn"]
    buf = io.StringIO()
    with redirect_stdout(buf):
        handler(top.parse_args(["mayo-memory", "status"]))
    out = json.loads(buf.getvalue())
    live_db = profile_data / "mayo-memory.db"
    check("C3 status ok", out.get("ok") is True, buf.getvalue()[:200])
    check(
        "C3 db = plugin_storage live DB",
        out.get("db") == str(live_db),
        str(out.get("db")),
    )
    check("C3 DB file created in the profile dir", live_db.is_file())
    check("C3 version 0.3.33", out.get("version") == "0.3.33", str(out.get("version")))

    # --- remember -> recall through the adapter ---
    buf = io.StringIO()
    with redirect_stdout(buf):
        handler(
            top.parse_args(
                [
                    "mayo-memory",
                    "remember",
                    "--subject",
                    "jadwal futsal",
                    "--relation",
                    "adalah",
                    "--object",
                    "Rabu pagi di lapangan A",
                    "--evidence",
                    "tes-r6-8c",
                ]
            )
        )
    out = json.loads(buf.getvalue())
    check("C4 remember ok", out.get("ok") is True, buf.getvalue()[:200])
    buf = io.StringIO()
    with redirect_stdout(buf):
        handler(top.parse_args(["mayo-memory", "recall", "--query", "jadwal futsal"]))
    out = json.loads(buf.getvalue())
    found = any(
        "Rabu pagi" in (r.get("claim") or r.get("snippet") or "")
        for r in out.get("results", [])
    )
    check("C4 recall finds the adapter claim", found, buf.getvalue()[:300])

    # --- the script path still runs ---
    db2 = tmp / "script.db"
    r = subprocess.run(
        [
            sys.executable,
            str(PLUGIN / "cli.py"),
            "--vault",
            str(vault),
            "--db",
            str(db2),
            "status",
        ],
        capture_output=True,
        text=True,
    )
    out = json.loads(r.stdout)
    check(
        "C5 script status exit 0 + ok",
        r.returncode == 0 and out.get("ok") is True,
        f"rc={r.returncode} {r.stdout[:150]} {r.stderr[:150]}",
    )
    check(
        "C5 script uses the given --db",
        out.get("db") == str(db2),
        str(out.get("db")),
    )
    check("C5 script version same 0.3.33", out.get("version") == "0.3.33")

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
