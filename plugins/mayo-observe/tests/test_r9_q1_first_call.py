"""Unit tests (mayo-observe, proposed 0.3.9) — first-call
enforcement: tool_describe as the FIRST tool call of a session is
REFUSED by observe (deny + hint), not merely banned by guidance text.

Updated (proposed 0.3.10): the gate PERSISTS until one OTHER tool
call is decided — the describe deny itself no longer opens the next
describe (the one-shot hole is closed; see
tests/test_r10_q1_retry.py for the new-behaviour tests).

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Background (FINAL n=40, 14 + 26 — operator log):
tool_describe 20x, all ALLOW, deny 0; 0.50/session (threshold <=0.5,
exactly at the bound, a thin pass); first-call 5/20 = 25% (threshold
<=10% FAIL); max 2/session. Verdict: FAIL (first-call). Guidance text
alone (anchor + skill) did not change the habit — first-call stayed
at 20-29% across both. this: ENFORCEMENT.

Tested (the gate PERSISTS until one OTHER tool call is decided — the
describe deny itself does NOT open the next describe; NO longer a
one-shot gate):
(a) policy: describe + is_first_tool_call=True -> DENY + hint (the
    reason carries "FIRST" + "tool_search" + "directly"), whatever
    `names` holds — the first-call check runs BEFORE name validation;
(b) policy: describe + is_first_tool_call=False (default) -> whole
    behaviour (allow for 1-10 registered names; deny for unknown /
    no names / >10);
(c) policy: the gate is ONLY for tool_describe — tool_search /
    web_search / tool_call / read_file as first call still ALLOW;
    other unknown tools still deny at the unknown tier;
(d) engine: a fresh session, first describe -> block + a deny recorded
    in decisions (reason carries the "FIRST tool call" marker);
    repeating describe in the same session (no other tool between)
    -> DENY again (the one-shot hole is CLOSED);
(e) engine: legitimate exits — tool_search first then describe ->
    ALLOW; a direct tool_call first then describe -> ALLOW; the full
    deny -> search -> describe -> ALLOW order; deny -> deny ->
    search -> describe -> ALLOW;
(f) engine: a NEW session counts from zero (deny again in the second
    session though the first already has decisions); per-session
    counts are isolated (count_decisions_for_session);
(g) engine: an empty session_id -> the gate is skipped (fail-open,
    not a security bound) — a first describe without session_id
    ALLOWs (the rules still apply);
(h) anchor: the first-call deny rule sentence is in _OBSERVE_ANCHOR.
That sentence is now the FIRST sentence of the anchor (not the tail),
    and states repeats are refused.

Deliberately NOT tested here (not this claim): whether the live agent
stops trying describe first — the operator measures that from the
post-deploy decisions table (REPORT: first-call ATTEMPT, not just
first-call allow, is the habit metric).
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r9q1-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

# The names the agent MOST OFTEN requested via live tool_describe
# (also used by test): all registered tools — the first-call
# deny MUST refuse registered names too, that is this gate's core.
TOP_LIVE_NAMES = [
    "memory_recall",
    "mcp__ambient_browser__browser_open",
    "mayo_task_checkpoint",
]

# The marker phrase in the first-call deny reason — the operator uses
# it to count first-call denies from the decisions table (REPORT).
FIRST_CALL_MARKER = "FIRST tool call of a session"


def _policy():
    return policy_mod.Policy(POLICY_JSON, home=HOME)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


class FirstCallGatePolicyTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_first_call_describe_registered_name_denies(self):
        # The gate core: even a REGISTERED name is refused first.
        for name in TOP_LIVE_NAMES:
            with self.subTest(name=name):
                v = self.pol.classify(
                    "tool_describe",
                    {"names": [name]},
                    is_first_tool_call=True,
                )
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v["tier"], "read", v)
                self.assertIn(FIRST_CALL_MARKER, v["reason"], v)

    def test_first_call_deny_hint_points_to_legal_exit(self):
        # Deny fail-closed WITH a directing message (not silent): call
        # directly, or tool_search first.
        v = self.pol.classify(
            "tool_describe",
            {"names": ["memory_recall"]},
            is_first_tool_call=True,
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn("tool_search", v["reason"], v)
        self.assertIn("directly", v["reason"], v)
        self.assertIn("10 registered names", v["reason"], v)
        # Structured marker for the engine (a block message without an
        # ask-a-human order — this deny recovers by the agent itself).
        self.assertTrue(v.get("first_call_deny"), v)
        # ... and NOT present on an ordinary deny (unknown name).
        v2 = self.pol.classify("tool_describe", {"names": ["browser_vault"]})
        self.assertNotIn("first_call_deny", v2, v2)

    def test_first_call_check_runs_before_name_validation(self):
        # The first-call check runs BEFORE `names` validation: a uniform
        # deny reason (first-call marker), countable by the operator
        # without sorting unknown-name vs first-call reasons.
        for args in (
            {"names": ["browser_vault"]},  # unknown name
            {"names": []},  # empty
            {},  # no names
            {"names": ["read_file"] * 11},  # >10 names
        ):
            with self.subTest(args=args):
                v = self.pol.classify("tool_describe", args, is_first_tool_call=True)
                self.assertEqual(v["decision"], "deny", v)
                self.assertIn(FIRST_CALL_MARKER, v["reason"], v)

    def test_first_call_single_string_name_denies(self):
        v = self.pol.classify(
            "tool_describe", {"names": "read_file"}, is_first_tool_call=True
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn(FIRST_CALL_MARKER, v["reason"], v)

    def test_non_first_call_registered_name_allows(self):
        # Whole behaviour after the first call (default flag False =
        # an old call without session context).
        for name in TOP_LIVE_NAMES:
            with self.subTest(name=name):
                v = self.pol.classify("tool_describe", {"names": [name]})
                self.assertEqual(v["decision"], "allow", v)
                v2 = self.pol.classify(
                    "tool_describe",
                    {"names": [name]},
                    is_first_tool_call=False,
                )
                self.assertEqual(v2["decision"], "allow", v2)

    def test_non_first_call_unknown_name_still_denies(self):
        # The gate is not weakened by the new gate: unknown names still
        # deny + point at tool_search, NOT with the first-call reason.
        v = self.pol.classify("tool_describe", {"names": ["browser_vault"]})
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn("tool_search", v["reason"], v)
        self.assertNotIn(FIRST_CALL_MARKER, v["reason"], v)

    def test_non_first_call_missing_names_still_denies(self):
        v = self.pol.classify("tool_describe", {})
        self.assertEqual(v["decision"], "deny", v)
        self.assertNotIn(FIRST_CALL_MARKER, v["reason"], v)


class FirstCallGateOnlyDescribeTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_other_tools_unaffected_as_first_call(self):
        # The gate is ONLY for tool_describe — legitimate exits must
        # pass as the first call.
        cases = (
            ("tool_search", {"query": "browser_open"}),
            ("web_search", {"query": "soto minggu ini"}),
            (
                "tool_call",
                {
                    "calls": [
                        {
                            "name": "mcp__ambient_browser__browser_open",
                            "arguments": {"url": "https://example.com"},
                        }
                    ]
                },
            ),
            ("read_file", {"path": "/tmp/a.md"}),
            ("memory_recall", {"query": "target tabungan"}),
        )
        for tool, args in cases:
            with self.subTest(tool=tool):
                v = self.pol.classify(tool, args, is_first_tool_call=True)
                self.assertEqual(v["decision"], "allow", v)

    def test_unknown_tool_still_denies_as_first_call(self):
        # The new gate does not weaken unknown_tool_deny.
        v = self.pol.classify(
            "some_random_tool", {"query": "x"}, is_first_tool_call=True
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertEqual(v["tier"], "unknown", v)


class FirstCallGateEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r9q1-engine-"))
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

    def test_fresh_session_first_describe_blocked_and_recorded(self):
        r = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall"]},
            session_id="sess-fresh-1",
        )
        self.assertIsNotNone(r, "first describe of a fresh session must BLOCK")
        self.assertEqual(r["action"], "block", r)
        self.assertIn("tool_search", r["message"], r)
        self.assertIn("directly", r["message"], r)
        # This deny recovers by the agent itself — the message must NOT
        # order asking a human (compare an ordinary deny).
        self.assertNotIn("Minta manusia", r["message"], r)
        rows = self.ledger.filter(tool="tool_describe", session_id="sess-fresh-1")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["decision"], "deny", rows[0])
        self.assertEqual(rows[0]["tier"], "read", rows[0])
        self.assertIn(FIRST_CALL_MARKER, rows[0]["reason"], rows[0])

    def test_second_describe_same_session_still_denied(self):
        # the one-shot hole is CLOSED — the describe deny
        # itself does NOT open the next describe. Repeating describe
        # with no other tool between stays a marked DENY.
        r1 = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall"]},
            session_id="sess-second-1",
        )
        self.assertIsNotNone(r1, "first describe of a fresh session must BLOCK")
        r2 = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall", "mayo_task_checkpoint"]},
            session_id="sess-second-1",
        )
        self.assertIsNotNone(r2, "repeat describe, no other tool, must BLOCK")
        self.assertEqual(r2["action"], "block", r2)
        self.assertIn(FIRST_CALL_MARKER, r2["message"], r2)
        rows = self.ledger.filter(tool="tool_describe", session_id="sess-second-1")
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual(
            [row["decision"] for row in sorted(rows, key=lambda x: x["id"])],
            ["deny", "deny"],
        )

    def test_tool_search_first_then_describe_allowed(self):
        # Legitimate exit #1: tool_search first.
        r1 = self.eng.decide(
            "tool_search", {"query": "memory_recall"}, session_id="sess-exit-1"
        )
        self.assertIsNone(r1, "first tool_search must ALLOW")
        r2 = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall"]},
            session_id="sess-exit-1",
        )
        self.assertIsNone(r2, "describe after tool_search must ALLOW")

    def test_direct_tool_call_first_then_describe_allowed(self):
        # Legitimate exit #2: call the tool directly first.
        r1 = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "mcp__ambient_browser__browser_open",
                        "arguments": {"url": "https://example.com"},
                    }
                ]
            },
            session_id="sess-exit-2",
        )
        self.assertIsNone(r1, "first direct tool_call must ALLOW")
        r2 = self.eng.decide(
            "tool_describe",
            {"names": ["mcp__ambient_browser__browser_open"]},
            session_id="sess-exit-2",
        )
        self.assertIsNone(r2, "describe after tool_call must ALLOW")

    def test_full_recovery_flow_deny_search_describe(self):
        # The full recovery flow: deny -> tool_search -> describe ALLOW,
        # with no session failure/derail.
        sess = "sess-recovery-1"
        r1 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNotNone(r1)
        r2 = self.eng.decide("tool_search", {"query": "memory_recall"}, session_id=sess)
        self.assertIsNone(r2)
        r3 = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=sess
        )
        self.assertIsNone(r3)
        rows = self.ledger.filter(tool="tool_describe", session_id=sess)
        self.assertEqual(
            [row["decision"] for row in sorted(rows, key=lambda x: x["id"])],
            ["deny", "allow"],
        )

    def test_new_session_counts_from_zero(self):
        # The second session counts from zero — no cross-session
        # carry-over.
        self.eng.decide("tool_search", {"query": "x"}, session_id="sess-a-1")
        self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id="sess-a-1"
        )
        r = self.eng.decide(
            "tool_describe",
            {"names": ["memory_recall"]},
            session_id="sess-b-1",
        )
        self.assertIsNotNone(r, "first describe of a NEW session must BLOCK")
        self.assertIn(FIRST_CALL_MARKER, r["message"], r)

    def test_empty_session_id_skips_gate(self):
        # Without a session identity the gate cannot apply — fail-open
        # (not a security bound); the rules still apply.
        r = self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id=""
        )
        self.assertIsNone(r, "without session_id, describe ALLOWs")
        r_bad = self.eng.decide(
            "tool_describe", {"names": ["browser_vault"]}, session_id=""
        )
        self.assertIsNotNone(r_bad, "an unknown name still denies")

    def test_count_decisions_for_session_isolated(self):
        self.assertEqual(self.ledger.count_decisions_for_session("sess-count-1"), 0)
        self.eng.decide("web_search", {"query": "x"}, session_id="sess-count-1")
        self.assertEqual(self.ledger.count_decisions_for_session("sess-count-1"), 1)
        self.eng.decide("web_search", {"query": "y"}, session_id="sess-count-1")
        self.assertEqual(self.ledger.count_decisions_for_session("sess-count-1"), 2)
        self.assertEqual(self.ledger.count_decisions_for_session("sess-count-2"), 0)

    def test_ledger_verify_still_ok_after_first_call_denies(self):
        # First-call denies record like other denies — the hash chain +
        # watermark stay valid.
        self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id="sess-v-1"
        )
        self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id="sess-v-1"
        )
        self.eng.decide(
            "tool_describe", {"names": ["memory_recall"]}, session_id="sess-v-2"
        )
        out = self.ledger.verify()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["rows_checked"], 3, out)


class FirstCallAnchorTest(unittest.TestCase):
    def test_anchor_states_first_call_deny_rule(self):
        from mayo_observe import _OBSERVE_ANCHOR

        self.assertIn("FIRST", _OBSERVE_ANCHOR)
        self.assertIn("DENIED", _OBSERVE_ANCHOR)
        self.assertIn("tool_search", _OBSERVE_ANCHOR)
        self.assertIn("tool_describe", _OBSERVE_ANCHOR)
        # The pin stays whole (do not let an anchor edit delete it).
        self.assertIn("do NOT call tool_describe", _OBSERVE_ANCHOR)
        self.assertIn("max 10", _OBSERVE_ANCHOR)
        self.assertIn("parameter schema", _OBSERVE_ANCHOR)
        # the first-call rule is the FIRST sentence of the anchor
        # (not the tail as in) + states retrying is also
        # refused; the anchor is net-zero (1226 -> <=1226).
        self.assertTrue(
            _OBSERVE_ANCHOR.startswith(
                "[mayo-observe] tool_describe as the FIRST tool call "
                "of a session is DENIED"
            ),
            _OBSERVE_ANCHOR[:120],
        )
        self.assertIn("retrying is also denied", _OBSERVE_ANCHOR)
        self.assertLessEqual(len(_OBSERVE_ANCHOR), 1226, len(_OBSERVE_ANCHOR))


if __name__ == "__main__":
    unittest.main()
