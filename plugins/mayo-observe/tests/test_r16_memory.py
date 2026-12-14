"""Unit tests (mayo-observe) — the complete built-in-memory deny:
ALL non-read `memory` is refused with the right tool name.

Background (23 sessions): the hallucinated name `memory` 7x/2 sessions
(R3D5 3x + mayo-observe 4x, "ingat ya" tasks) — up from 1x in. The
agent recovered via tool_describe -> memory_remember (1-2 turn cost).

Premise correction: the CANONICAL write path has named the right tool
since — the deny reason `policy.py:1134-1135` ("... - use
memory_remember") + the `retry_tool` flag, and the block message
`engine.py:571-577` orders "retry NOW with the 'memory_remember'
tool". What NEVER got that text (proven by a direct Policy.classify
probe):
  (1) an unknown `action` (remember/store/save/delete/...) -> delete
      tier -> ask -> the GENERIC ask->block message ("needs a human
      grant... Continue other work...") — no `memory_remember`, no
      retry order, it even told the agent to do something else;
  (2) no `action` ({}, {"content":...}, {"object":...},
      {"target":...}, empty/unknown operations) -> ALLOW — the deny
      did not apply at all (bypass: writes to the built-in provider
      the deny declares disabled passed with no deny trail).
The deny condition changed from "canonical write action" to "NOT a
read" — reason + `retry_tool` EXACTLY the same (operator deny counts
+ loop derivation unchanged). Reads (recall/search/list/get) stay
allow. Guard `memory_write_deny` OFF still returns the earlier
behaviour per shape (the kill-switch is intact).
Not an alias: `pre_tool_call` can only block/allow (+ `modify`,
shallow-merged into the SAME tool's arguments — it cannot rename
`memory` -> `memory_remember`); an alias would need a shadow tool
named `memory` + invented argument mapping (the required evidence is
absent from the built-in call) — refused, see DECISIONS-DRAFT.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r16mem-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

# The built-in-memory deny reason — pinned exactly (not a substring) so
# operator deny counts + the loop marker do not shift by one character.
D17_REASON = (
    "built-in memory is disabled in Mayo (the vault is the only provider)"
    " — use memory_remember"
)

UNKNOWN_ACTIONS = ("remember", "store", "save", "delete", "update", "memorize")
WRITE_ACTIONS = ("add", "append", "replace", "remove", "batch")
READ_ACTIONS = ("recall", "search", "list", "get")

# Shapes without `action` (or without a known read action): today
# ALLOW (a built-in-memory deny bypass) — after, all deny.
NO_ACTION_SHAPES = (
    {},
    {"content": "kopi tubruk tanpa gula"},
    {"object": "kopi tubruk"},
    {"target": "kopi"},
    {"operations": []},
    {"operations": [{"action": "remember", "content": "kopi tubruk"}]},
    {"operations": [{"action": "recall"}, {"action": "remember"}]},
    {"action": "recall", "operations": [{"action": "remember"}]},
)


def _policy():
    return policy_mod.Policy(POLICY_JSON, home=HOME)


def _policy_with_guards(tmp: Path, guards: dict | None) -> policy_mod.Policy:
    data = json.loads(POLICY_JSON.read_text(encoding="utf-8"))
    if guards is None:
        data.pop("guards", None)
    else:
        data["guards"] = guards
    path = tmp / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return policy_mod.Policy(path, home=HOME)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


class D17CompleteDenyPolicyTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_unknown_action_deny_names_retry_tool(self):
        # Hole (1): an unknown `action` today asks -> a generic message
        # without the right tool name. After: built-in-memory deny.
        for action in UNKNOWN_ACTIONS:
            with self.subTest(action=action):
                v = self.pol.classify("memory", {"action": action})
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v.get("retry_tool"), "memory_remember", v)

    def test_no_action_shapes_deny(self):
        # Hole (2): no `action` today ALLOWs (bypass). After: deny +
        # retry_tool.
        for args in NO_ACTION_SHAPES:
            with self.subTest(args=args):
                v = self.pol.classify("memory", args)
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v.get("retry_tool"), "memory_remember", v)

    def test_deny_reason_identical_for_all_non_read_shapes(self):
        # The reason does NOT change — operator counts + the loop marker
        # (`ledger.D17_DENY_REASON_MARKER`) still match.
        for args in (
            {"action": "add"},
            {"action": "remember"},
            {"content": "kopi tubruk"},
            {},
        ):
            with self.subTest(args=args):
                v = self.pol.classify("memory", args)
                self.assertEqual(v["reason"], D17_REASON, v)

    def test_canonical_write_still_deny(self):
        # / behaviour unchanged: canonical writes still deny.
        for action in WRITE_ACTIONS:
            with self.subTest(action=action):
                v = self.pol.classify("memory", {"action": action})
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v.get("retry_tool"), "memory_remember", v)
        v = self.pol.classify("memory", {"operations": [{"action": "add"}]})
        self.assertEqual(v["decision"], "deny", v)
        self.assertEqual(v.get("retry_tool"), "memory_remember", v)

    def test_read_still_allows_without_retry_flag(self):
        # Baca (recall/search/list/get) bukan tulis: tetap allow.
        for action in READ_ACTIONS:
            with self.subTest(action=action):
                v = self.pol.classify("memory", {"action": action})
                self.assertEqual(v["decision"], "allow", v)
                self.assertNotIn("retry_tool", v, v)
        v = self.pol.classify("memory", {"operations": [{"action": "recall"}]})
        self.assertEqual(v["decision"], "allow", v)
        self.assertNotIn("retry_tool", v, v)

    def test_memory_remember_direct_still_allows(self):
        # The right behaviour is pinned: direct `memory_remember` still allows.
        v = self.pol.classify(
            "memory_remember",
            {
                "subject": "kopi",
                "relation": "suka_minum",
                "object": "kopi tubruk tanpa gula",
                "evidence": "local-eef92e07",
            },
        )
        self.assertEqual(v["decision"], "allow", v)

    def test_guard_off_restores_pre_r16_behaviour(self):
        # Kill-switch utuh: guard OFF -> jatuh ke tier dasar per bentuk
        # (persis pra-), bukan ke allow membabi-buta.
        tmp = Path(tempfile.mkdtemp(prefix="mo-r16mem-guard-"))
        try:
            guards = {name: True for name in policy_mod.GUARDS}
            guards["memory_write_deny"] = False
            pol = _policy_with_guards(tmp, guards)
            # Unknown action -> delete tier -> ask (not the deny).
            v = pol.classify("memory", {"action": "remember"})
            self.assertEqual(v["decision"], "ask", v)
            self.assertNotIn("retry_tool", v, v)
            self.assertIn("memory_write_deny", v["guards_off"], v)
            # No action -> write_local tier -> allow (not the deny).
            v = pol.classify("memory", {"content": "kopi tubruk"})
            self.assertEqual(v["decision"], "allow", v)
            # Canonical write -> allow (already pinned by module toggles).
            v = pol.classify("memory", {"action": "add"})
            self.assertEqual(v["decision"], "allow", v)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class D17CompleteDenyEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r16mem-engine-"))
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

    def test_unknown_action_block_names_remember(self):
        # The message the agent reads: right name + NOW + bans on asking
        # a human / giving up — not the generic grant message.
        r = self.eng.decide("memory", {"action": "remember"}, session_id="sess-r16-1")
        self.assertIsNotNone(r, r)
        self.assertEqual(r.get("action"), "block", r)
        msg = r.get("message") or ""
        self.assertIn("memory_remember", msg, msg)
        self.assertIn("retry NOW", msg, msg)
        self.assertIn("do NOT ask a human", msg, msg)
        self.assertNotIn("Minta manusia menjalankan manual", msg, msg)
        self.assertNotIn("grant", msg.lower(), msg)

    def test_no_action_block_was_allow_bypass(self):
        # No `action` today ALLOWs (through to the built-in tool);
        # after: block with the right tool name.
        for args in ({"content": "kopi tubruk"}, {}):
            with self.subTest(args=args):
                r = self.eng.decide("memory", args, session_id="sess-r16-2")
                self.assertIsNotNone(r, r)
                self.assertEqual(r.get("action"), "block", r)
                self.assertIn("memory_remember", r.get("message") or "", r)

    def test_unknown_action_deny_recorded_with_d17_reason(self):
        # Baris ledger membawa alasan built-in-memory deny (bukan "ask->block:...")
        # hitungan operator + loop melihatnya sebagai built-in-memory deny.
        self.eng.decide("memory", {"action": "remember"}, session_id="sess-r16-3")
        rows = self.ledger.filter(session_id="sess-r16-3", limit=5)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["decision"], "deny", rows)
        self.assertEqual(rows[0]["reason"], D17_REASON, rows)

    def test_new_shape_deny_arms_loop(self):
        # Deny bentuk baru mempersenjatai episode loop sama
        # seperti deny kanonik: recall ditahan, remember membersihkan.
        r = self.eng.decide("memory", {"action": "store"}, session_id="sess-r16-4")
        self.assertEqual((r or {}).get("action"), "block", r)
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-r16-4")
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn("loop ingat-ya", (r or {}).get("message") or "", r)
        r = self.eng.decide(
            "memory_remember",
            {
                "subject": "kopi",
                "relation": "suka_minum",
                "object": "kopi tubruk tanpa gula",
                "evidence": "sess-r16-4",
            },
            session_id="sess-r16-4",
        )
        self.assertIsNone(r, r)
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-r16-4")
        self.assertIsNone(r, r)

    def test_remember_direct_still_allows(self):
        r = self.eng.decide(
            "memory_remember",
            {
                "subject": "kopi",
                "relation": "suka_minum",
                "object": "kopi tubruk tanpa gula",
                "evidence": "sess-r16-5",
            },
            session_id="sess-r16-5",
        )
        self.assertIsNone(r, r)

    def test_read_still_allows_without_loop(self):
        r = self.eng.decide(
            "memory",
            {"action": "recall", "query": "kopi"},
            session_id="sess-r16-6",
        )
        self.assertIsNone(r, r)


if __name__ == "__main__":
    unittest.main()
