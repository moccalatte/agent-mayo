"""Unit tests (mayo-observe) — the built-in-memory deny forces a retry
with the right tool name.

Background (+, the operator log and): the agent called
the built-in `memory` tool (not `memory_remember`) for
"ingat ya", hit the built-in-memory deny, then GAVE UP without
retrying. Two defects in the deny text the agent reads as the result:
  (1) the deny reason ("... — use memory_remember") did not order a
      retry — the agent read it as a hand-off to a human;
  (2) the engine ADDED "Ask a human to run it manually if needed."
      to EVERY deny — that sentence is what the agent's reasoning
      quoted as its reason to give up.
The built-in-memory deny verdict carries a `retry_tool` flag
(precedent: the `first_call_deny` flag); the engine renders a block
message ordering "retry NOW with the 'memory_remember' tool... do
NOT ask a human to run it manually, do NOT give up, do NOT answer
yet." — WITHOUT the ask-human suffix. The ledger deny reason does
NOT change ("built-in memory is disabled..."), so the operator's
built-in-memory deny counts keep working.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r10d17-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

WRITE_ACTIONS = ("add", "append", "replace", "remove", "batch")
READ_ACTIONS = ("recall", "search", "list", "get")


def _policy():
    return policy_mod.Policy(POLICY_JSON, home=HOME)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


class D17RetryPolicyTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_memory_write_deny_names_retry_tool(self):
        # Core: the built-in-memory deny verdict names the right tool.
        for action in WRITE_ACTIONS:
            with self.subTest(action=action):
                v = self.pol.classify("memory", {"action": action})
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v.get("retry_tool"), "memory_remember", v)

    def test_memory_write_batch_deny_names_retry_tool(self):
        v = self.pol.classify("memory", {"operations": [{"action": "add"}]})
        self.assertEqual(v["decision"], "deny", v)
        self.assertEqual(v.get("retry_tool"), "memory_remember", v)

    def test_memory_write_deny_reason_unchanged(self):
        # The ledger reason is stable — the operator counts denies from
        # this text; only the agent-facing block message changes.
        v = self.pol.classify("memory", {"action": "add"})
        self.assertIn("built-in memory is disabled", v["reason"], v)
        self.assertIn("built-in memory is disabled", v["reason"], v)
        self.assertIn("memory_remember", v["reason"], v)

    def test_memory_read_still_allows_without_retry_flag(self):
        for action in READ_ACTIONS:
            with self.subTest(action=action):
                v = self.pol.classify("memory", {"action": action})
                self.assertEqual(v["decision"], "allow", v)
                self.assertNotIn("retry_tool", v, v)

    def test_other_denies_have_no_retry_tool(self):
        # The flag is ONLY for the built-in-memory deny — others unchanged.
        v = self.pol.classify("some_random_tool", {"query": "x"})
        self.assertEqual(v["decision"], "deny", v)
        self.assertNotIn("retry_tool", v, v)


class D17RetryEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r10d17-engine-"))
        self.home = _make_home(self.tmp)
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.plugdir = self.tmp / "mayo-observe"
        shutil.copytree(
            _PLUGIN_SRC,
            self.plugdir,
            ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
        )
        self.eng = engine_mod.Engine(self.plugdir)
        self.ledger = self.eng._ledger_or_raise()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_memory_write_block_orders_immediate_retry(self):
        # The message the agent reads: right name + NOW + bans on asking
        # a human / giving up / answering first.
        r = self.eng.decide("memory", {"action": "add"}, session_id="sess-d17-1")
        self.assertIsNotNone(r, r)
        self.assertEqual(r.get("action"), "block", r)
        msg = r.get("message") or ""
        self.assertIn("memory_remember", msg, msg)
        self.assertIn("retry NOW", msg, msg)
        self.assertIn("do NOT ask a human", msg, msg)
        self.assertIn("do NOT give up", msg, msg)
        self.assertIn("do NOT answer yet", msg, msg)
        self.assertIn("built-in memory is disabled", msg, msg)

    def test_memory_write_block_has_no_ask_human_suffix(self):
        # Defect (2): the generic "ask a human to run it manually"
        # suffix is the sentence the agent quoted to give up; the
        # built-in-memory deny must NOT carry it.
        r = self.eng.decide("memory", {"action": "add"}, session_id="sess-d17-2")
        msg = (r or {}).get("message") or ""
        # The prohibition itself is present; the generic-deny
        # "cannot be done this way" suffix must not be.
        self.assertIn("do NOT ask a human", msg, msg)
        self.assertNotIn("cannot be done this way", msg, msg)

    def test_memory_write_deny_recorded_with_stable_reason(self):
        r = self.eng.decide("memory", {"action": "append"}, session_id="sess-d17-3")
        self.assertEqual((r or {}).get("action"), "block", r)
        rows = self.ledger.count_decisions_for_session("sess-d17-3")
        self.assertEqual(rows, 1, rows)

    def test_generic_deny_still_has_ask_human_suffix(self):
        # Other denies are UNCHANGED: the ask-human suffix stays on the
        # generic deny (not the built-in-memory deny).
        r = self.eng.decide("some_random_tool", {"query": "x"}, session_id="sess-d17-4")
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        # Batch D: generic deny now carries the structured code +
        # a recovery path in English instead of the ask-human suffix.
        self.assertIn("[mayo-policy:deny]", msg, msg)
        self.assertIn("Recovery:", msg, msg)
        self.assertNotIn("retry NOW", msg, msg)

    def test_first_call_describe_deny_unchanged(self):
        # The precedent flag is undisturbed by the new flag.
        r = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall"]},
            session_id="sess-d17-5",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        self.assertIn("FIRST tool call of a session", msg, msg)
        self.assertNotIn("memory_remember", msg, msg)


if __name__ == "__main__":
    unittest.main()
