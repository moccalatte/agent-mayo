"""Unit tests (mayo-observe) — the forced "ingat ya" loop:
after the built-in-memory deny, ALL other tools are held until
`memory_remember` is called.

Background (the operator log 08:17): the built-in-memory deny fired
live with the RIGHT text (verbatim 337 characters, "retry NOW with
the 'memory_remember' tool... do NOT give up...") but the agent
repeated the same `memory` tool then gave up — 3/3 "ingat ya"
sessions failed to save in + (4/4 counting), 1/5 combined
succeeded. Deny text alone does not break it — this is a model
compliance failure, not a text failure.

Chosen alternative (from the official hook catalogue
`references/hermes-boleh-tidak-boleh-disentuh.md`): a FORCED LOOP via
`pre_tool_call` — the only hook that can block (588).
Candidate (a) "hide the `memory` tool from the agent's tool list"
REFUSED: no hook filters/hides tools; the toolset is a session
property that must not change mid-session (279-281), `check_fn` only
answers reachability/opt-in not per-session surface (90,:279-281),
and `pre_api_request` is an observer whose return is ignored (543).
Other (c) candidates also refused: `transform_llm_output` only
replaces the final response text (541) — it cannot force a tool
call, and rewriting the answer into a stored claim is false
completion (1053); `pre_verify` is only a code verification gate
(542); MCP filters only cover MCP tools (865), `memory` is built-in.
(see the design notes for the full candidate table)

Mechanism (mayo-observe 0.3.11): the built-in-memory deny arms a loop
episode for that session (derived from the decisions table — restart
proof, precedent `_is_first_tool_call`). While the episode is active,
`pre_tool_call` holds ALL tools except the exits:
`memory_remember` (saves — clears the episode),
`tool_describe` + `tool_search` (the path PROVEN live: describe first
to learn the schema, then remember), and a `tool_call` batch carrying
`memory_remember`. The loop block message echoes the refused
`memory` call contents (in-memory only, max 400 characters) so the
agent need not remember it itself.
Safeguard: max 5 loop blocks per episode then release (fail-open —
the agent already got 5 explicit orders); no session_id, fail-open;
`policy.enabled=false` switches the loop off (kill-switch); answering
without a tool CANNOT be held by any hook (the honest bound: the loop
raises the cost of evasion, it does not guarantee the save).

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

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r11loop-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import ledger as ledger_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

D17_REASON = (
    "built-in memory is disabled in Mayo (the vault is the only provider)"
    " — use memory_remember"
)
# Literal pin — a test below asserts the ledger constant equals this
# literal, so a pre- failure is per-test (not a module import error).
# (the prefix itself is stored-data matching; see ledger.py)
LOOP_PREFIX = "loop ingat-ya:"


class LoopPrefixConstantTest(unittest.TestCase):
    def test_ledger_prefix_matches_pin(self):
        self.assertEqual(ledger_mod.LOOP_BLOCK_REASON_PREFIX, LOOP_PREFIX)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


def _make_engine(tmp: Path, disable_policy: bool = False):
    home = _make_home(tmp)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    plugdir = tmp / "mayo-observe"
    shutil.copytree(
        _PLUGIN_SRC,
        plugdir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    if disable_policy:
        pj = plugdir / "policy.json"
        data = json.loads(pj.read_text())
        data["enabled"] = False
        pj.write_text(json.dumps(data))
    eng = engine_mod.Engine(plugdir)
    return eng, old_home


class PendingRememberLedgerTest(unittest.TestCase):
    """Loop episode derivation from the decisions table (durable)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r11loop-ledger-"))
        self.led = ledger_mod.Ledger(self.tmp / "mayo-observe.db")

    def tearDown(self):
        self.led.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _deny_d17(self, session_id, reason=D17_REASON):
        return self.led.append_decision(
            session_id=session_id,
            tool="memory",
            arg_names="action",
            args_hash="a" * 64,
            decision="deny",
            tier="write_local",
            reason=reason,
        )

    def _allow(self, session_id, tool, args_hash="b" * 64):
        return self.led.append_decision(
            session_id=session_id,
            tool=tool,
            arg_names="",
            args_hash=args_hash,
            decision="allow",
            tier="write_local",
            reason="tier write_local -> allow",
        )

    def test_no_decisions_means_no_pending(self):
        deny_id, loops = self.led.pending_remember_state("sess-kosong")
        self.assertIsNone(deny_id)
        self.assertEqual(loops, 0)

    def test_d17_deny_arms_pending(self):
        row = self._deny_d17("sess-1")
        deny_id, loops = self.led.pending_remember_state("sess-1")
        self.assertEqual(deny_id, row["id"])
        self.assertEqual(loops, 0)

    def test_remember_allow_clears_pending(self):
        self._deny_d17("sess-2")
        self._allow("sess-2", "memory_remember")
        deny_id, loops = self.led.pending_remember_state("sess-2")
        self.assertIsNone(deny_id)
        self.assertEqual(loops, 0)

    def test_allow_before_deny_does_not_clear(self):
        # A remember BEFORE the built-in-memory deny does not clear the
        # episode that deny opened.
        self._allow("sess-3", "memory_remember")
        self._deny_d17("sess-3")
        deny_id, _ = self.led.pending_remember_state("sess-3")
        self.assertIsNotNone(deny_id)

    def test_loop_blocks_counted_since_deny(self):
        row = self._deny_d17("sess-4")
        for _ in range(2):
            self.led.append_decision(
                session_id="sess-4",
                tool="write_file",
                arg_names="path",
                args_hash="c" * 64,
                decision="deny",
                tier="write_local",
                reason=LOOP_PREFIX + " penolakan memori bawaan belum di-retry",
            )
        deny_id, loops = self.led.pending_remember_state("sess-4")
        self.assertEqual(deny_id, row["id"])
        self.assertEqual(loops, 2)

    def test_new_deny_rearms_with_fresh_count(self):
        self._deny_d17("sess-5")
        self._allow("sess-5", "memory_remember")
        row2 = self._deny_d17("sess-5")
        deny_id, loops = self.led.pending_remember_state("sess-5")
        self.assertEqual(deny_id, row2["id"])
        self.assertEqual(loops, 0)

    def test_other_session_not_affected(self):
        self._deny_d17("sess-6")
        deny_id, _ = self.led.pending_remember_state("sess-lain")
        self.assertIsNone(deny_id)

    def test_empty_session_id_is_no_pending(self):
        deny_id, loops = self.led.pending_remember_state("")
        self.assertIsNone(deny_id)
        self.assertEqual(loops, 0)


class RememberLoopEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r11loop-engine-"))
        self.eng, self.old_home = _make_engine(self.tmp)
        self.ledger = self.eng._ledger_or_raise()

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _deny_d17(self, session_id, args=None):
        r = self.eng.decide(
            "memory",
            args or {"action": "add"},
            session_id=session_id,
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        return r

    def test_d17_deny_itself_is_retry_text_not_loop(self):
        # Panggilan `memory` pertama tetap built-in-memory deny (bukan loop).
        r = self.eng.decide("memory", {"action": "add"}, session_id="sess-e1")
        msg = (r or {}).get("message") or ""
        self.assertIn("retry NOW", msg, msg)
        self.assertNotIn("loop ingat-ya", msg, msg)

    def test_other_tool_blocked_after_d17(self):
        # The loop core: memory_recall (normally allow) is held after
        # the built-in-memory deny.
        self._deny_d17("sess-e2")
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e2")
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        self.assertIn("memory_remember", msg, msg)
        self.assertIn("do NOT call another tool first", msg, msg)
        self.assertNotIn("Minta manusia menjalankan manual", msg, msg)
        rows = self.ledger.filter(session_id="sess-e2", decision="deny", limit=10)
        self.assertTrue(
            any((row["reason"] or "").startswith(LOOP_PREFIX) for row in rows),
            rows,
        )

    def test_memory_recall_block_reason_is_not_d17(self):
        # The operator's built-in-memory deny counts (from the reason
        # text) are NOT polluted by loop rows.
        self._deny_d17("sess-e3")
        self.eng.decide("memory", {"action": "recall"}, session_id="sess-e3")
        rows = self.ledger.filter(session_id="sess-e3", decision="deny", limit=10)
        loop_rows = [
            row for row in rows if (row["reason"] or "").startswith(LOOP_PREFIX)
        ]
        self.assertEqual(len(loop_rows), 1, rows)
        self.assertNotIn("built-in memory is disabled", loop_rows[0]["reason"])

    def test_escape_tools_allowed_while_pending(self):
        # The live-proven path: describe/search allowed, then remember;
        # none of the three clears except remember.
        self._deny_d17("sess-e4")
        r = self.eng.decide(
            "tool_describe", {"names": ["memory_remember"]}, session_id="sess-e4"
        )
        self.assertIsNone(r, r)
        r = self.eng.decide(
            "tool_search", {"query": "memory_remember"}, session_id="sess-e4"
        )
        self.assertIsNone(r, r)
        # Still pending: recall stays held after the escape.
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e4")
        self.assertEqual((r or {}).get("action"), "block", r)

    def test_remember_clears_loop(self):
        self._deny_d17("sess-e5")
        r = self.eng.decide(
            "memory_remember",
            {
                "subject": "klien Arunika",
                "relation": "pakai_stack",
                "object": "Next.js + Neon",
                "evidence": "catatan klien",
            },
            session_id="sess-e5",
        )
        self.assertIsNone(r, r)
        # Loop clear: recall runs normally again.
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e5")
        self.assertIsNone(r, r)

    def test_memory_recall_while_pending_is_loop_not_d17(self):
        # Repeating `memory` while pending = a loop block (not a second
        # built-in-memory deny) — the agent cannot "repeat the same"
        # as if it had not read the loop order.
        self._deny_d17("sess-e6")
        r = self.eng.decide("memory", {"action": "add"}, session_id="sess-e6")
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        self.assertIn("loop ingat-ya", msg, msg)
        self.assertNotIn("retry NOW", msg, msg)

    def test_loop_block_echoes_denied_content(self):
        # The agent need not remember the contents itself: the loop
        # message echoes the refused `memory` call contents.
        self._deny_d17(
            "sess-e7",
            {"operations": [{"action": "add", "content": "klien Arunika"}]},
        )
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e7")
        msg = (r or {}).get("message") or ""
        self.assertIn("Arunika", msg, msg)

    def test_cap_five_blocks_then_fail_open(self):
        # Safeguard: after 5 loop blocks, the 6th call passes normally
        # (recall = allow) — the agent already got 5 explicit orders,
        # the loop must not burn turns endlessly.
        self._deny_d17("sess-e8")
        for i in range(5):
            r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e8")
            self.assertEqual((r or {}).get("action"), "block", (i, r))
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e8")
        self.assertIsNone(r, r)

    def test_tool_call_batch_with_remember_is_escape_and_clears(self):
        # A tool_call batch carrying memory_remember passes + clears the
        # episode (a synthetic allow row in the ledger).
        self._deny_d17("sess-e9")
        r = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "memory_remember",
                        "arguments": {
                            "subject": "klien Arunika",
                            "relation": "pakai_stack",
                            "object": "Next.js + Neon",
                            "evidence": "catatan klien",
                        },
                    }
                ]
            },
            session_id="sess-e9",
        )
        self.assertIsNone(r, r)
        rows = self.ledger.filter(session_id="sess-e9", tool="memory_remember", limit=5)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["decision"], "allow", rows)
        # Loop clear after the batch.
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-e9")
        self.assertIsNone(r, r)

    def test_tool_call_batch_without_remember_is_blocked(self):
        self._deny_d17("sess-e10")
        r = self.eng.decide(
            "tool_call",
            {"calls": [{"name": "memory", "arguments": {"action": "recall"}}]},
            session_id="sess-e10",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn("memory_remember", (r or {}).get("message") or "", r)

    def test_no_session_id_fails_open(self):
        # Without a session identity the loop cannot lock — fail-open
        # (precedent: the first-call gate).
        self.eng.decide("memory", {"action": "add"}, session_id="")
        r = self.eng.decide("memory", {"action": "recall"}, session_id="")
        self.assertIsNone(r, r)

    def test_other_session_not_looped(self):
        self._deny_d17("sess-e11")
        r = self.eng.decide("memory", {"action": "recall"}, session_id="sess-lain")
        self.assertIsNone(r, r)


class RememberLoopKillSwitchTest(unittest.TestCase):
    def test_policy_disabled_means_no_loop(self):
        tmp = Path(tempfile.mkdtemp(prefix="mo-r11loop-off-"))
        try:
            eng, old_home = _make_engine(tmp, disable_policy=True)
            try:
                r = eng.decide("memory", {"action": "add"}, session_id="sess-off")
                self.assertIsNone(r, r)
                r = eng.decide("memory", {"action": "recall"}, session_id="sess-off")
                self.assertIsNone(r, r)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
