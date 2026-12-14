"""Unit tests module toggles guards on/off (mayo-observe 0.3.0) — stdlib unittest.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Covers: every guard ON (default) keeps the old deny/ask; every guard
OFF changes behaviour to the base tier (never silently to allow for
effectful tiers); a missing "guards" key defaults all ON (fail-closed);
guards_off is recorded only when the guard would actually have fired;
ask_means_block is not toggleable; guard_cli refuses a wrong --confirm
and refuses unknown guards.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import policy as policy_mod  # noqa: E402


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


def _policy_with_guards(tmp: Path, home: Path, guards: dict | None) -> Path:
    data = json.loads((_PLUGIN_SRC / "policy.json").read_text(encoding="utf-8"))
    if guards is None:
        data.pop("guards", None)
    else:
        data["guards"] = guards
    path = tmp / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-guard-"))
        self.home = _make_home(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pol(self, guards="ALL_ON"):
        if guards == "ALL_ON":
            guards = {name: True for name in policy_mod.GUARDS}
        path = _policy_with_guards(self.tmp, self.home, guards)
        return policy_mod.Policy(path, home=self.home)

    def test_defaults_all_on(self):
        pol = self._pol()
        self.assertEqual(pol.classify("no_such_tool_xyz", {})["decision"], "deny")
        self.assertEqual(
            pol.classify(
                "skill_manage", {"action": "create", "name": "x", "content": "rm -rf /"}
            )["decision"],
            "deny",
        )
        self.assertEqual(pol.classify("memory", {"action": "add"})["decision"], "deny")
        self.assertEqual(
            pol.classify("terminal", {"command": "rm foo.txt"})["decision"], "deny"
        )
        self.assertEqual(
            pol.classify("read_file", {"path": "~/.env"})["decision"], "ask"
        )
        self.assertEqual(
            pol.classify("write_file", {"path": "/home/u/out.txt", "content": "x"})[
                "decision"
            ],
            "ask",
        )
        # mining tools run with all guards on (autonomous mining unblocked)
        # Tier 1+2: mining_status digabung ke data_status.
        for t, args in (
            ("mining_collect", {}),
            ("mining_synthesize", {}),
            ("mining_store", {}),
            ("mining_recall", {}),
            ("data_status", {"subsystem": "mining"}),
        ):
            self.assertEqual(pol.classify(t, args)["decision"], "allow", t)
        self.assertEqual(pol.classify("observe_guard_list", {})["decision"], "allow")

    def test_missing_guards_key_defaults_on(self):
        pol = self._pol(guards=None)
        self.assertTrue(all(pol.guard_enabled(n) for n in policy_mod.GUARDS))
        self.assertEqual(pol.classify("no_such_tool_xyz", {})["decision"], "deny")
        self.assertEqual(
            pol.classify("terminal", {"command": "rm foo.txt"})["decision"], "deny"
        )

    def test_each_guard_off_changes_behaviour(self):
        # (guard, tool, args, expected decision with guard OFF)
        cases = [
            ("unknown_tool_deny", "no_such_tool_xyz", {}, "ask"),
            (
                "skill_attack_g_p1",
                "skill_manage",
                {"action": "create", "name": "x", "content": "rm -rf /"},
                "ask",
            ),
            ("memory_write_deny", "memory", {"action": "add"}, "allow"),
            ("destructive_shell", "terminal", {"command": "rm foo.txt"}, "ask"),
            ("sensitive_path", "read_file", {"path": "~/.env"}, "allow"),
            (
                "write_scope",
                "write_file",
                {"path": "/home/u/out.txt", "content": "x"},
                "allow",
            ),
        ]
        for guard, tool, args, expected in cases:
            with self.subTest(guard=guard):
                guards = {name: True for name in policy_mod.GUARDS}
                guards[guard] = False
                pol = self._pol(guards)
                out = pol.classify(tool, args)
                self.assertEqual(out["decision"], expected, (guard, out))
                self.assertIn(guard, out["guards_off"])
                # the OTHER guards stay on: e.g. turning off write_scope
                # must not also turn off destructive_shell
                others = [g for g in policy_mod.GUARDS if g != guard]
                for other in others:
                    self.assertTrue(pol.guard_enabled(other), other)

    def test_guard_off_recorded_only_when_it_would_fire(self):
        guards = {name: True for name in policy_mod.GUARDS}
        guards["destructive_shell"] = False
        guards["sensitive_path"] = False
        guards["write_scope"] = False
        pol = self._pol(guards)
        # benign calls: no guard would have fired -> guards_off empty
        self.assertEqual(
            pol.classify("terminal", {"command": "echo hi"})["guards_off"], []
        )
        self.assertEqual(
            pol.classify("read_file", {"path": "vault/mayo/README.md"})["guards_off"],
            [],
        )
        # write inside an allowed root: absolute path under the profile
        # workspace (relative paths resolve against process CWD, which is
        # NOT an allowed root — that is the rule, not a guard hit).
        inside = str(self.home / ".hermes/profiles/mayo/workspace/x.md")
        self.assertEqual(
            pol.classify("write_file", {"path": inside, "content": "x"})["guards_off"],
            [],
        )
        # real hits: recorded
        self.assertIn(
            "destructive_shell",
            pol.classify("terminal", {"command": "rm foo.txt"})["guards_off"],
        )
        self.assertIn(
            "sensitive_path",
            pol.classify("read_file", {"path": "~/.env"})["guards_off"],
        )
        self.assertIn(
            "write_scope",
            pol.classify("write_file", {"path": "/home/u/out.txt", "content": "x"})[
                "guards_off"
            ],
        )

    def test_ask_means_block_not_toggleable(self):
        pol = self._pol()
        status = pol.guard_status()
        self.assertIn("ask_means_block", status)
        self.assertFalse(status["ask_means_block"]["toggleable"])
        self.assertTrue(status["ask_means_block"]["enabled"])
        self.assertNotIn("ask_means_block", policy_mod.GUARDS)

    def test_guard_cli(self):
        cli = _PLUGIN_SRC / "guard_cli.py"
        tmp_policy = self.tmp / "cli-policy.json"
        data = json.loads((_PLUGIN_SRC / "policy.json").read_text(encoding="utf-8"))
        tmp_policy.write_text(json.dumps(data), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(_TMP))
        # list works
        r = subprocess.run(
            [sys.executable, str(cli), "--policy", str(tmp_policy), "list"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unknown_tool_deny", r.stdout)
        # wrong --confirm refuses
        r = subprocess.run(
            [
                sys.executable,
                str(cli),
                "--policy",
                str(tmp_policy),
                "set",
                "write_scope",
                "off",
                "--confirm",
                "typo",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 2)
        # unknown guard refuses
        r = subprocess.run(
            [
                sys.executable,
                str(cli),
                "--policy",
                str(tmp_policy),
                "set",
                "nope",
                "off",
                "--confirm",
                "nope",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 2)
        # set off + on round-trips, and only that guard changes
        r = subprocess.run(
            [
                sys.executable,
                str(cli),
                "--policy",
                str(tmp_policy),
                "set",
                "write_scope",
                "off",
                "--confirm",
                "write_scope",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        after = json.loads(tmp_policy.read_text())
        self.assertFalse(after["guards"]["write_scope"])
        self.assertTrue(
            all(v for k, v in after["guards"].items() if k != "write_scope")
        )
        r = subprocess.run(
            [
                sys.executable,
                str(cli),
                "--policy",
                str(tmp_policy),
                "set",
                "write_scope",
                "on",
                "--confirm",
                "write_scope",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(tmp_policy.read_text())["guards"]["write_scope"])


if __name__ == "__main__":
    unittest.main()
