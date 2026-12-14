"""Unit test (gate S3) mayo-core 0.2.1 — stdlib unittest only.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Under test (in outside test_core.py + test_r6_s1s4.py):
- Message hold spell path legal to VERIFY one step for the sake of one step
  (COLLECT: 3 step, PLAN: 2, EXECUTE: 1) + mention road executor
  (gates_check then complete); path that spelled in message REALLY
  can run (each step legal) and end in VERIFY that
  release gate on attempt 0 — test read its path FROM message,
  not hardcode.
- Cancel-to-idle: from each phase held, one core_phase to IDLE
  legal; answer cancel (without claim done) not held and not
  loop (attempt 1/2 silent); sentence cancel "not finished yet" not
  counted claim.
- Phase not known: gate stay hold with wording generic old
  (fallback, without chain).

All tests only on temporary directories — NEVER on DB/state live.
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import verify as verify_mod  # noqa: E402

_CLAIM = "Tugas selesai."
_CANCEL = "Dibatalkan, tidak jadi saya kerjakan."


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r7-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data (base the same used hook)."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk_to(core: core_mod.Core, target: str) -> None:
    """Run core to phase target via plan_path (step legal)."""
    for nxt in phases_mod.plan_path(core.phase, target) or []:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _chain_from_message(message: str) -> list[str]:
    """Take chain phase 'A → B → C' first from message hold."""
    m = re.search(r"[A-Z]+(?: → [A-Z]+)+", message)
    assert m is not None, f"no chain in message: {message!r}"
    return m.group(0).split(" → ")


class GateMessagePathTest(unittest.TestCase):
    def test_path_from_collect_is_three_steps(self):
        dec = verify_mod.gate_decision("COLLECT", _CLAIM, 0)
        assert dec is not None
        self.assertIn("COLLECT → PLAN → EXECUTE → VERIFY", dec["message"])
        self.assertIn("one call per step", dec["message"])
        self.assertIn("VERIFY", dec["message"])
        self.assertIn("COLLECT", dec["message"])

    def test_path_from_plan_is_two_steps(self):
        dec = verify_mod.gate_decision("PLAN", _CLAIM, 0)
        assert dec is not None
        self.assertIn("PLAN → EXECUTE → VERIFY", dec["message"])
        self.assertNotIn("COLLECT →", dec["message"])

    def test_path_from_execute_is_one_step(self):
        dec = verify_mod.gate_decision("EXECUTE", _CLAIM, 0)
        assert dec is not None
        self.assertIn("EXECUTE → VERIFY", dec["message"])
        self.assertNotIn("PLAN", dec["message"])

    def test_message_names_executor_path(self):
        dec = verify_mod.gate_decision("EXECUTE", _CLAIM, 0)
        assert dec is not None
        self.assertIn("mayo_gates_check", dec["message"])
        self.assertIn("mayo_task_complete", dec["message"])

    def test_spelled_path_is_executable_and_releases(self):
        """Path that spelled message: each step legal + VERIFY release.

        Test NOT hardcode its path — it read chain from
        message hold, run via set_phase, then check
        gate silent on attempt 0 in VERIFY.
        """
        for phase in ("COLLECT", "PLAN", "EXECUTE"):
            with self.subTest(phase=phase):
                dec = verify_mod.gate_decision(phase, _CLAIM, 0)
                assert dec is not None
                chain = _chain_from_message(dec["message"])
                self.assertEqual(chain[0], phase)
                self.assertEqual(chain[-1], "VERIFY")
                self.assertEqual(
                    chain,
                    [phase, *phases_mod.plan_path(phase, "VERIFY")],
                )
                tmp = _mk_tmp(self)
                core = _core_at(tmp, f"walk-{phase.lower()}")
                _walk_to(core, phase)
                for nxt in chain[1:]:
                    ok, err = core.set_phase(nxt)
                    self.assertTrue(ok, f"{phase}: {err}")
                self.assertEqual(core.phase, "VERIFY")
                self.assertIsNone(verify_mod.gate_decision("VERIFY", _CLAIM, 0))

    def test_unknown_phase_falls_back_to_generic_wording(self):
        dec = verify_mod.gate_decision("BOGUS", _CLAIM, 0)
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec["action"], "continue")
        self.assertIn("move to VERIFY via core_phase", dec["message"])
        self.assertNotIn("→", dec["message"])


class CancelToIdleTest(unittest.TestCase):
    def test_cancel_to_idle_legal_from_each_held_phase(self):
        for phase in ("COLLECT", "PLAN", "EXECUTE"):
            with self.subTest(phase=phase):
                tmp = _mk_tmp(self)
                core = _core_at(tmp, f"cancel-{phase.lower()}")
                _walk_to(core, phase)
                dec = hooks_mod.on_pre_verify(
                    tmp,
                    session_id=core.session_id,
                    final_response=_CLAIM,
                    attempt=0,
                )
                self.assertIsNotNone(dec, phase)  # held previously
                ok, err = core.set_phase("IDLE")
                self.assertTrue(ok, err)
                self.assertEqual(core.phase, "IDLE")
                # IDLE freed: claim also pass (cancel = exit).
                self.assertIsNone(verify_mod.gate_decision("IDLE", _CLAIM, 0))

    def test_cancel_flow_end_to_end_no_loop(self):
        """Flow complete: hold -> cancel to IDLE -> answer cancel.

        Without loop: after hold (attempt 0), all inspection
        following (attempt 1/2) silent.
        """
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "cancel-flow")
        self.assertTrue(core.on_user_message("kerjakan tugas X"))
        self.assertEqual(core.phase, "COLLECT")
        dec = hooks_mod.on_pre_verify(
            tmp,
            session_id="cancel-flow",
            final_response=_CLAIM,
            attempt=0,
        )
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec["action"], "continue")
        ok, err = core.set_phase("IDLE")
        self.assertTrue(ok, err)
        self.assertFalse(verify_mod.claims_completion(_CANCEL))
        for attempt in (1, 2):
            self.assertIsNone(
                hooks_mod.on_pre_verify(
                    tmp,
                    session_id="cancel-flow",
                    final_response=_CANCEL,
                    attempt=attempt,
                ),
                f"attempt {attempt} must stay silent (no loop)",
            )
        # Answer cancel without claim also silent on attempt 0 from IDLE.
        self.assertIsNone(
            hooks_mod.on_pre_verify(
                tmp,
                session_id="cancel-flow",
                final_response=_CANCEL,
                attempt=0,
            )
        )

    def test_cancel_wording_with_belum_selesai_is_not_a_claim(self):
        text = "Maaf, belum selesai — saya batalkan saja."
        self.assertFalse(verify_mod.claims_completion(text))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", text, 0))
        self.assertFalse(verify_mod.claims_completion(_CANCEL))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", _CANCEL, 0))

    def test_hold_then_verify_walk_releases_at_attempt_zero(self):
        """Flow complete: hold -> road according to message -> pass.

        Pelepasan proven on attempt 0 in VERIFY (not because
        one-shot attempt 1) — this is distinguisher phase vs attempt.
        """
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "hold-release")
        self.assertTrue(core.on_user_message("kerjakan tugas X"))
        dec = hooks_mod.on_pre_verify(
            tmp,
            session_id="hold-release",
            final_response=_CLAIM,
            attempt=0,
        )
        self.assertIsNotNone(dec)
        assert dec is not None
        chain = _chain_from_message(dec["message"])
        for nxt in chain[1:]:
            ok, err = core.set_phase(nxt)
            self.assertTrue(ok, err)
        dec2 = hooks_mod.on_pre_verify(
            tmp,
            session_id="hold-release",
            final_response=_CLAIM,
            attempt=0,
        )
        self.assertIsNone(dec2, "VERIFY + attempt 0 must release")
        # And there is no loop afterwards although claim repeated.
        self.assertIsNone(
            hooks_mod.on_pre_verify(
                tmp,
                session_id="hold-release",
                final_response=_CLAIM,
                attempt=1,
            )
        )


if __name__ == "__main__":
    unittest.main()
