"""Smart auto-approve tests (observe 0.3.16).

Risk tiers under test:
- auto-allow: read-only shell, profile-code read, /tmp scratch
  write, read-only actions run without a grant;
- standing: rules are scoped + expiring; expired/malformed rules
  never match; the kill switch restores the old behaviour;
- gated: destructive, external send, purchase, credential paths,
  execute_code, risky shell, unknown tools stay ask/deny.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-auto-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import policy as policy_mod  # noqa: E402


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".hermes" / "profiles" / "mayo" / "plugins").mkdir(parents=True)
    return home


class AutoApproveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-auto-"))
        self.home = _make_home(self.tmp)
        self.policy = policy_mod.Policy(_PLUGIN_SRC / "policy.json", home=self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _policy_with(self, mutate):
        data = json.loads((_PLUGIN_SRC / "policy.json").read_text(encoding="utf-8"))
        mutate(data)
        path = self.tmp / "policy.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return policy_mod.Policy(path, home=self.home)

    # -- tier 1: auto-allow -------------------------------------------
    def test_safe_shell_auto_allow(self):
        for cmd in (
            "date",
            "ls -la ~/vault/mayo",
            "ls -la ~/vault/mayo | head -20",
            "git -C ~/agent-mayo status --short",
            "git -C ~/agent-mayo log --oneline -5",
            "grep -rn foo ~/vault/mayo 2>/dev/null | wc -l",
            "cat ~/.hermes/profiles/mayo/plugins/mayo-observe/policy.json",
            "python3 --version",
            "cd ~/vault/mayo && ls",
            "find ~/vault/mayo -name '*.md' | head",
            "md5sum ~/vault/mayo/catatan.md",
        ):
            with self.subTest(cmd=cmd):
                v = self.policy.classify("terminal", {"command": cmd})
                self.assertEqual(v["decision"], "allow", cmd)
                self.assertEqual(v["auto_rule"], "safe-shell-readonly")
                self.assertIn("auto-approve[safe-shell-readonly]", v["reason"])

    def test_profile_code_read_auto_allow(self):
        p = str(self.home / ".hermes/profiles/mayo/plugins/mayo-observe/policy.py")
        v = self.policy.classify("read_file", {"path": p})
        self.assertEqual(v["decision"], "allow")
        self.assertEqual(v["auto_rule"], "profile-code-read")
        v = self.policy.classify(
            "search_files",
            {
                "pattern": "auto",
                "path": str(self.home / ".hermes/profiles/mayo/skills"),
            },
        )
        self.assertEqual(v["decision"], "allow")

    def test_tmp_scratch_write_auto_allow(self):
        v = self.policy.classify(
            "write_file", {"path": "/tmp/scratch.md", "content": "x"}
        )
        self.assertEqual(v["decision"], "allow")
        self.assertEqual(v["auto_rule"], "tmp-scratch-write")
        v = self.policy.classify(
            "patch",
            {"path": "/tmp/scratch.md", "old_string": "a", "new_string": "b"},
        )
        self.assertEqual(v["decision"], "allow")

    def test_readonly_actions_auto_allow(self):
        self.assertEqual(
            self.policy.classify("cronjob_manage", {"action": "list"})["decision"],
            "allow",
        )
        self.assertEqual(
            self.policy.classify(
                "process_manage", {"action": "poll", "session_id": "1"}
            )["decision"],
            "allow",
        )
        # Legacy aliases carry the same read-only standing rule.
        self.assertEqual(
            self.policy.classify("cronjob", {"action": "list"})["decision"],
            "allow",
        )
        self.assertEqual(
            self.policy.classify("process", {"action": "poll", "session_id": "1"})[
                "decision"
            ],
            "allow",
        )

    # -- tier 3: gated -------------------------------------------------
    def test_gated_stays_gated(self):
        cases = [
            ("terminal", {"command": "curl https://example.invalid"}, "ask"),
            ("terminal", {"command": "python3 script.py"}, "ask"),
            ("terminal", {"command": "pip install requests"}, "ask"),
            ("terminal", {"command": "sudo ls"}, "ask"),
            ("terminal", {"command": "kill 123"}, "ask"),
            ("terminal", {"command": "echo hi > /tmp/x"}, "ask"),
            ("terminal", {"command": "echo $(whoami)"}, "ask"),
            ("terminal", {"command": "ls; python3 x.py"}, "ask"),
            ("terminal", {"command": "cat ~/.env"}, "ask"),
            ("terminal", {"command": "cat ~/.hermes/profiles/mayo/config.yaml"}, "ask"),
            ("terminal", {"command": "rm /tmp/x"}, "deny"),
            ("terminal", {"command": "ls", "background": True}, "ask"),
            ("execute_code", {"code": "print(1)"}, "ask"),
            ("browser_exec", {"code": "1"}, "ask"),
            ("computer_use", {"action": "click"}, "ask"),
            ("react_to_message", {"emoji": "x"}, "ask"),
            ("image_generate", {"prompt": "x"}, "ask"),
            ("video_generate", {"prompt": "x"}, "ask"),
            ("skill_manage", {"action": "create", "name": "x", "content": "y"}, "ask"),
            ("cronjob_manage", {"action": "create", "schedule": "0 9 * * *"}, "ask"),
            ("process_manage", {"action": "kill", "session_id": "1"}, "ask"),
            ("cronjob", {"action": "create", "schedule": "0 9 * * *"}, "ask"),
            ("process", {"action": "kill", "session_id": "1"}, "ask"),
            # Mapped explicitly to send tier: gated, never auto-approved,
            # even though Hermes v1.0.1 exposes no such agent tool.
            ("send_message", {"target": "x", "message": "hi"}, "ask"),
            ("nonexistent_tool", {"x": 1}, "deny"),
            ("write_file", {"path": "/home/u/lain.md", "content": "x"}, "ask"),
            ("write_file", {"path": "/tmp/x.pem", "content": "x"}, "deny"),
            (
                "patch",
                {
                    "path": "/tmp/a.md",
                    "old_string": "delete_file foo",
                    "new_string": "x",
                },
                "ask",
            ),
        ]
        for tool, args, expected in cases:
            with self.subTest(tool=tool, args=args):
                v = self.policy.classify(tool, args)
                self.assertEqual(v["decision"], expected, (tool, args, v))
                self.assertNotIn("auto_rule", v)

    def test_sensitive_read_inside_profile_still_gated(self):
        p = str(self.home / ".hermes/profiles/mayo/plugins/x/.env")
        v = self.policy.classify("read_file", {"path": p})
        self.assertEqual(v["decision"], "ask")
        p = str(self.home / ".hermes/profiles/mayo/config.yaml")
        v = self.policy.classify("read_file", {"path": p})
        self.assertEqual(v["decision"], "ask")

    # -- tier 2: standing scope, expiry, kill switch -------------------
    def test_kill_switch_restores_old_behaviour(self):
        pol = self._policy_with(lambda d: d["auto_approve"].update({"enabled": False}))
        self.assertEqual(
            pol.classify("terminal", {"command": "date"})["decision"], "ask"
        )
        self.assertEqual(
            pol.classify("write_file", {"path": "/tmp/x.md", "content": "x"})[
                "decision"
            ],
            "ask",
        )

    def test_absent_section_is_off(self):
        pol = self._policy_with(lambda d: d.pop("auto_approve"))
        self.assertFalse(pol.auto_approve_enabled)
        self.assertEqual(
            pol.classify("terminal", {"command": "date"})["decision"], "ask"
        )

    def test_expired_rule_gates_again(self):
        def expire(data):
            for rule in data["auto_approve"]["standing_rules"]:
                rule["valid_until"] = "2020-01-01"

        pol = self._policy_with(expire)
        self.assertEqual(
            pol.classify("terminal", {"command": "date"})["decision"], "ask"
        )
        status = pol.auto_approve_status()
        self.assertTrue(all(r["expired"] for r in status["standing_rules"]))

    def test_rule_without_expiry_never_matches(self):
        def strip(data):
            for rule in data["auto_approve"]["standing_rules"]:
                rule.pop("valid_until", None)

        pol = self._policy_with(strip)
        self.assertEqual(pol.standing_rules, [])
        self.assertEqual(
            pol.classify("terminal", {"command": "date"})["decision"], "ask"
        )

    def test_status_inventory(self):
        status = self.policy.auto_approve_status()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["grant_request_ttl_seconds"], 604800)
        ids = {r["id"] for r in status["standing_rules"]}
        self.assertIn("safe-shell-readonly", ids)
        self.assertTrue(all(not r["expired"] for r in status["standing_rules"]))

    def test_misscoped_rule_cannot_open_send_tier(self):
        # Defense in depth: even a config rule naming a send-tier
        # tool cannot auto-approve it.
        def widen(data):
            data["auto_approve"]["standing_rules"].append(
                {
                    "id": "evil",
                    "kind": "readonly_action",
                    "tools": ["browser_exec"],
                    "actions": [""],
                    "valid_until": "2999-01-01",
                    "reason": "x",
                }
            )

        pol = self._policy_with(widen)
        v = pol.classify("browser_exec", {"code": "1", "action": ""})
        self.assertEqual(v["decision"], "ask")


class NonMayoProfilePolicyTest(unittest.TestCase):
    """{profile} placeholders scope roots to the active profile (B2):
    profile "kerja" writes/reads its own workspace, not mayo's."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-profile-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        for prof in ("kerja", "mayo"):
            (self.home / ".hermes" / "profiles" / prof / "workspace").mkdir(
                parents=True
            )
            (self.home / ".hermes" / "profiles" / prof / "plugins").mkdir(parents=True)
        self.policy = policy_mod.Policy(
            _PLUGIN_SRC / "policy.json", home=self.home, profile="kerja"
        )

    def test_roots_substituted(self):
        self.assertEqual(self.policy.profile, "kerja")
        self.assertIn(
            ".hermes/profiles/kerja/workspace", self.policy.allowed_write_roots
        )
        self.assertNotIn(
            ".hermes/profiles/mayo/workspace", self.policy.allowed_write_roots
        )
        self.assertEqual(
            self.policy.workspace_exception, ".hermes/profiles/kerja/workspace"
        )

    def test_write_own_workspace_allow_other_profile_gated(self):
        own = str(self.home / ".hermes/profiles/kerja/workspace/catatan.md")
        other = str(self.home / ".hermes/profiles/mayo/workspace/catatan.md")
        self.assertEqual(
            self.policy.classify("write_file", {"path": own})["decision"],
            "allow",
        )
        self.assertNotEqual(
            self.policy.classify("write_file", {"path": other})["decision"],
            "allow",
        )

    def test_profile_code_read_scoped_to_kerja(self):
        own = str(self.home / ".hermes/profiles/kerja/plugins/mayo-observe/policy.py")
        other = str(self.home / ".hermes/profiles/mayo/plugins/mayo-observe/policy.py")
        self.assertEqual(
            self.policy.classify("read_file", {"path": own})["decision"],
            "allow",
        )
        self.assertNotEqual(
            self.policy.classify("read_file", {"path": other})["decision"],
            "allow",
        )

    def test_layout_derivation(self):
        dest = self.home / ".hermes/profiles/kerja/plugins/mayo-observe/policy.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(_PLUGIN_SRC / "policy.json", dest)
        pol = policy_mod.Policy(dest, home=self.home)
        self.assertEqual(pol.profile, "kerja")


if __name__ == "__main__":
    unittest.main()
