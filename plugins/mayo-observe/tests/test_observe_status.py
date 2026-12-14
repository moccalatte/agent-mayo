"""Unit tests observe_status (mayo-observe 0.3.1) — stdlib unittest.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Covers: one snapshot with policy/guards/modules + ledger verify +
audit verify + hooks (included) + allowlist + plugin list +
version; OFF guards/modules reflected in status; missing config ->
that section fail-soft (not a total failure); tool registered in
TOOL_SCHEMAS, policy.json (read tier), and plugin.yaml; version match.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import status as status_mod  # noqa: E402
from mayo_observe import tools as tools_mod  # noqa: E402

CONFIG = """_config_version: 55
plugins:
  enabled:
    - heartbeat2
    - mayo-mining
    - mayo-observe
    - obsidian
  disabled:
    - mayo-router
hooks:
  pre_tool_call:
    - matcher: "terminal|execute_code"
      command: "/home/user/.hermes/agent-hooks/chrome-guard.py"
      timeout: 10
  post_llm_call:
    - command: "/home/user/.hermes/agent-hooks/mayo-tab-claim-guard.py"
      timeout: 10
  pre_llm_call:
    - command: "/home/user/.hermes/agent-hooks/mayo-tab-claim-guard.py"
      timeout: 10
"""

ALLOWLIST = {
    "approvals": [
        {
            "event": "pre_tool_call",
            "command": "/home/user/.hermes/agent-hooks/chrome-guard.py",
        },
        {
            "event": "post_llm_call",
            "command": "/home/user/.hermes/agent-hooks/mayo-tab-claim-guard.py",
        },
    ],
    "allowlist": [],
}


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-status-"))
        self.profile = self.tmp / "mayo"
        self.plugdir = self.profile / "plugins" / "mayo-observe"
        shutil.copytree(
            _PLUGIN_SRC,
            self.plugdir,
            ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
        )
        (self.profile / "config.yaml").write_text(CONFIG, encoding="utf-8")
        (self.profile / "shell-hooks-allowlist.json").write_text(
            json.dumps(ALLOWLIST), encoding="utf-8"
        )
        (self.profile / "plugins" / "mayo-mining").mkdir(parents=True)
        (self.profile / "plugins" / "mayo-mining" / "plugin.yaml").write_text(
            'name: mayo-mining\nversion: "0.1.1"\n', encoding="utf-8"
        )
        (self.profile / "plugins" / "obsidian").mkdir(parents=True)
        (self.profile / "plugins" / "obsidian" / "plugin.json").write_text(
            json.dumps({"name": "obsidian", "version": "1.2.3"}), encoding="utf-8"
        )
        self.eng = engine_mod.Engine(self.plugdir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _status(self):
        return status_mod.collect_status(self.eng)

    def test_shape(self):
        s = self._status()
        self.assertEqual(s["plugin"], "mayo-observe")
        self.assertEqual(s["version"], engine_mod.PLUGIN_VERSION)
        self.assertEqual(s["profile"], "mayo")
        pol = s["policy"]
        self.assertTrue(pol["available"])
        self.assertTrue(pol["enabled"])
        self.assertEqual(pol["modules"], {"session_search": True, "audit_log": True})
        guards = pol["guards"]
        self.assertEqual(len(guards), 8)  # 7 guard + ask_means_block
        self.assertIn("overwrite_skeleton", guards)  #
        self.assertTrue(all(g["enabled"] for g in guards.values()))
        self.assertFalse(guards["ask_means_block"]["toggleable"])
        self.assertTrue(s["ledger"]["available"])
        self.assertTrue(s["ledger"]["verify"]["ok"])
        self.assertEqual(s["ledger"]["decisions"], 0)
        self.assertEqual(s["ledger"]["grants_alive"], 0)
        self.assertTrue(s["audit"]["available"])
        self.assertTrue(s["audit"]["verify"]["ok"])
        self.assertFalse(s["audit"]["anchor"]["checked"])
        self.assertEqual(s["config"]["version"], "55")

    def test_plugins_and_versions(self):
        s = self._status()
        enabled = {p["name"]: p["version"] for p in s["plugins"]["enabled"]}
        self.assertEqual(enabled["mayo-observe"], engine_mod.PLUGIN_VERSION)
        self.assertEqual(enabled["mayo-mining"], "0.1.1")
        self.assertEqual(enabled["obsidian"], "1.2.3")
        self.assertEqual(enabled["heartbeat2"], "unknown")  # no such dir
        disabled = [p["name"] for p in s["plugins"]["disabled"]]
        self.assertEqual(disabled, ["mayo-router"])

    def test_hooks_allowlist(self):
        s = self._status()
        hooks = s["hooks"]
        self.assertTrue(hooks["available"])
        self.assertTrue(hooks["allowlist_present"])
        self.assertEqual(hooks["count"], 3)
        by_pair = {(h["event"], h["command"]): h for h in hooks["items"]}
        self.assertTrue(by_pair[("pre_tool_call", "chrome-guard.py")]["allowlisted"])
        # registered on TWO events; only post_llm_call is allowlisted
        # in this fixture — both reported separately (not merged).
        self.assertTrue(
            by_pair[("post_llm_call", "mayo-tab-claim-guard.py")]["allowlisted"]
        )
        self.assertFalse(
            by_pair[("pre_llm_call", "mayo-tab-claim-guard.py")]["allowlisted"]
        )
        events = sorted(h["event"] for h in hooks["items"])
        self.assertEqual(events, ["post_llm_call", "pre_llm_call", "pre_tool_call"])

    def test_hook_not_allowlisted_reported(self):
        data = json.loads((self.profile / "shell-hooks-allowlist.json").read_text())
        data["approvals"] = data["approvals"][:1]  # only chrome-guard
        (self.profile / "shell-hooks-allowlist.json").write_text(json.dumps(data))
        s = self._status()
        by_pair = {(h["event"], h["command"]): h for h in s["hooks"]["items"]}
        self.assertFalse(
            by_pair[("post_llm_call", "mayo-tab-claim-guard.py")]["allowlisted"]
        )
        self.assertFalse(
            by_pair[("pre_llm_call", "mayo-tab-claim-guard.py")]["allowlisted"]
        )
        self.assertTrue(by_pair[("pre_tool_call", "chrome-guard.py")]["allowlisted"])

    def test_guard_off_reflected(self):
        pol_path = self.plugdir / "policy.json"
        data = json.loads(pol_path.read_text())
        data["guards"]["destructive_shell"] = False
        pol_path.write_text(json.dumps(data))
        eng = engine_mod.Engine(self.plugdir)
        s = status_mod.collect_status(eng)
        self.assertFalse(s["policy"]["guards"]["destructive_shell"]["enabled"])
        self.assertTrue(s["policy"]["guards"]["write_scope"]["enabled"])

    def test_module_off_reflected(self):
        pol_path = self.plugdir / "policy.json"
        data = json.loads(pol_path.read_text())
        data["modules"] = {"session_search": False, "audit_log": True}
        pol_path.write_text(json.dumps(data))
        eng = engine_mod.Engine(self.plugdir)
        s = status_mod.collect_status(eng)
        self.assertFalse(s["policy"]["modules"]["session_search"])
        self.assertTrue(s["policy"]["modules"]["audit_log"])

    def test_config_missing_fail_soft(self):
        (self.profile / "config.yaml").unlink()
        (self.profile / "shell-hooks-allowlist.json").unlink()
        s = self._status()
        self.assertFalse(s["config"]["available"])
        self.assertFalse(s["plugins"]["available"])
        self.assertFalse(s["hooks"]["available"])
        # the core F section stays available — status does not fail wholly
        self.assertTrue(s["policy"]["available"])
        self.assertTrue(s["ledger"]["available"])

    def test_handler_registered_and_read_only(self):
        handlers = tools_mod.make_handlers(self.eng)
        self.assertIn("observe_status", handlers)
        out = json.loads(handlers["observe_status"]({}))
        self.assertTrue(out["success"])
        self.assertEqual(out["plugin"], "mayo-observe")
        self.assertIn("observe_status", tools_mod.TOOL_SCHEMAS)
        self.assertEqual(
            tools_mod.TOOL_SCHEMAS["observe_status"]["name"], "observe_status"
        )
        # read tier in policy.json (no grant)
        data = json.loads((_PLUGIN_SRC / "policy.json").read_text())
        self.assertEqual(data["tools"]["observe_status"], "read")
        # registered in plugin.yaml
        text = (_PLUGIN_SRC / "plugin.yaml").read_text()
        self.assertIn("observe_status", text)
        self.assertIn(f'version: "{engine_mod.PLUGIN_VERSION}"', text)


if __name__ == "__main__":
    unittest.main()
