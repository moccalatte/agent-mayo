"""Unit tests (mayo-observe, proposed 0.3.10) — first-call gate
tightening: the tool_describe deny PERSISTS until one OTHER tool call
is decided in that session.

Background (FINAL n=20 NEW — operator log, WIB):
rate 0.45/session (a thin PASS); first-call ATTEMPT 2/11 = 18.2%
(FAIL, threshold <=10%); first-call ALLOW 0 (the gate works);
registered-name NON-first-call deny 0; max 2/session; discovery =
3/4. Two sessions opened with tool_describe (' a live session + the
grant-hash leak incident a live session), both DENY — the gate HOLDS

Evidence of the hole this closes ('): the session's first decision =
tool_describe DENY id 10298, then 1x allow (4 names) — the agent
repeated describe right after the deny, without tool_search first,
and PASSED: the one-shot gate counted ALL decisions, so the recorded
deny itself opened the next describe. The old hint ("after any one
tool call, tool_describe is allowed") could even be read by the agent
as "my own deny already satisfies the condition" — text and mechanism
both let the retry through.

Tested here (the NEW behaviour):
(a) engine: repeating describe after the deny (no other tool between)
    -> DENY again, first-call marked, first_call_deny; the 2nd, 3rd
    deny stays deny while no other tool call exists — not a lockout,
    because tool_search / a direct tool_call always ALLOWs as the
    opener and immediately opens describe;
(b) engine: the full recovery flow deny -> deny -> tool_search ->
    describe ALLOW (describe decisions [deny, deny, allow]);
(c) engine: a NON-describe decision that DENYs also opens describe
    (the agent already tried something besides describe — e.g. an
    unknown tool refused at the unknown tier, then describe ALLOW);
(d) ledger: count_non_describe_decisions_for_session — 0 after
    describe denies only, 1 after one non-describe decision, isolated
    per session; the old count_decisions_for_session still counts all;
    (see the ledger tests below)
(e) policy: the new deny hint — states the repeat ban explicitly
    ("do NOT repeat... repeats are refused"), puts tool_search as
    the single, ordered next step, and NO longer carries the loophole
    clause ("after any one tool call");
    (the old clause is pinned absent below);
(f) engine: the first-call deny block message carries the new hint
    whole (not just the decisions reason).

Deliberately NOT tested here (not this claim): whether the live agent
stops trying describe first — the operator measures that from the
post-deploy decisions table (the design notes: first-call ATTEMPT,
counted per SESSION because one session can now have >1 first-call
deny).
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r10q1-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

FIRST_CALL_MARKER = "FIRST tool call of a session"


def _policy():
    return policy_mod.Policy(POLICY_JSON, home=HOME)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


class RetryStillDeniedPolicyTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_hint_states_retry_is_denied(self):
        # The new hint is honest about the new gate: repeating describe
        # is refused too — and tool_search is named as the single,
        # ordered next step.
        v = self.pol.classify(
            "tool_describe",
            {"names": ["memory_recall"]},
            is_first_tool_call=True,
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn(FIRST_CALL_MARKER, v["reason"], v)
        self.assertIn("do NOT repeat", v["reason"], v)
        self.assertIn("repeats are refused", v["reason"], v)
        self.assertIn("tool_search first", v["reason"], v)
        self.assertTrue(v.get("first_call_deny"), v)

    def test_hint_no_longer_advertises_the_loophole(self):
        # The loophole clause ("after any one tool call, tool_describe
        # is allowed") is GONE from the hint — that sentence let the
        # agent read its own deny as the unlock condition.
        # syarat buka kunci.
        v = self.pol.classify(
            "tool_describe",
            {"names": ["memory_recall"]},
            is_first_tool_call=True,
        )
        self.assertNotIn("after any one tool call", v["reason"], v)
        # ... but the legitimate exit is still named (max 10 names).
        self.assertIn("10 registered names", v["reason"], v)


class RetryStillDeniedEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r10q1-engine-"))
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

    def test_retry_describe_denied_twice_then_search_unlocks(self):
        # Replay of the ' hole: deny -> repeat describe -> MUST stay
        # deny (allow here); then tool_search opens it.
        sess = "sess-r10-retry-1"
        r1 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNotNone(r1)
        self.assertIn(FIRST_CALL_MARKER, r1["message"], r1)
        r2 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNotNone(r2, "repeated describe must stay BLOCK")
        self.assertEqual(r2["action"], "block", r2)
        self.assertIn(FIRST_CALL_MARKER, r2["message"], r2)
        # The block message carries the new hint whole.
        self.assertIn("do NOT repeat", r2["message"], r2)
        self.assertIn("tool_search first", r2["message"], r2)
        self.assertNotIn("Minta manusia", r2["message"], r2)
        r3 = self.eng.decide("tool_search", {"query": "memory_recall"}, session_id=sess)
        self.assertIsNone(r3, "tool_search must ALLOW")
        r4 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNone(r4, "describe after tool_search must ALLOW")
        rows = self.ledger.filter(tool="tool_describe", session_id=sess)
        self.assertEqual(
            [row["decision"] for row in sorted(rows, key=lambda x: x["id"])],
            ["deny", "deny", "allow"],
        )
        # Kedua deny bermarker first-call (partisi metrik operator
        # stays whole — counted per SESSION, see REPORT).
        ordered = sorted(rows, key=lambda x: x["id"])
        self.assertTrue(
            all(FIRST_CALL_MARKER in row["reason"] for row in ordered[:2]),
            ordered,
        )

    def test_third_retry_still_denied(self):
        # The deny persists: 3x describe with no other tool = 3x deny.
        sess = "sess-r10-retry-3"
        for _ in range(3):
            r = self.eng.decide(
                "tool_describe", {"names": ["memory_recall"]}, session_id=sess
            )
            self.assertIsNotNone(r)
            self.assertIn(FIRST_CALL_MARKER, r["message"], r)
        rows = self.ledger.filter(tool="tool_describe", session_id=sess)
        self.assertEqual(len(rows), 3, rows)
        self.assertTrue(all(row["decision"] == "deny" for row in rows), rows)

    def test_non_describe_deny_unlocks_describe(self):
        # The agent already tried something besides describe — though
        # that call itself was REFUSED (unknown tool, unknown tier) —
        # describe after it is allowed.
        sess = "sess-r10-deny-unlock"
        r1 = self.eng.decide("some_random_tool", {"query": "x"}, session_id=sess)
        self.assertIsNotNone(r1, "an unknown tool must BLOCK")
        self.assertEqual(r1["action"], "block", r1)
        r2 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNone(r2, "describe after a non-describe deny must ALLOW")

    def test_non_describe_deny_does_not_count_as_first_call_attempt(self):
        # A session opened by an unknown tool is NOT a first-call
        # describe attempt: its first decision is not tool_describe.
        sess = "sess-r10-not-attempt"
        self.eng.decide("some_random_tool", {"query": "x"}, session_id=sess)
        self.eng.decide("tool_describe", {"names": ["memory_recall"]}, session_id=sess)
        rows = self.ledger.filter(session_id=sess)
        first = sorted(rows, key=lambda x: x["id"])[0]
        self.assertEqual(first["tool"], "some_random_tool", first)


class NonDescribeCounterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r10q1-ledger-"))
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

    def test_count_non_describe_ignores_describe_denies(self):
        sess = "sess-r10-count-1"
        self.assertEqual(self.ledger.count_non_describe_decisions_for_session(sess), 0)
        # Two describe denies: the non-describe counter stays 0...
        self.eng.decide("tool_describe", {"names": ["memory_recall"]}, session_id=sess)
        self.eng.decide("tool_describe", {"names": ["memory_recall"]}, session_id=sess)
        self.assertEqual(self.ledger.count_non_describe_decisions_for_session(sess), 0)
        # ... while the old counter (all decisions) = 2.
        self.assertEqual(self.ledger.count_decisions_for_session(sess), 2)
        # One tool_search: non-describe 0 -> 1 (other sessions stay 0).
        self.eng.decide("tool_search", {"query": "x"}, session_id=sess)
        self.assertEqual(self.ledger.count_non_describe_decisions_for_session(sess), 1)
        self.assertEqual(
            self.ledger.count_non_describe_decisions_for_session("sess-r10-count-2"),
            0,
        )


if __name__ == "__main__":
    unittest.main()
