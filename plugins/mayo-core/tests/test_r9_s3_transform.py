"""Unit test (hold S3 deferred via transform_llm_output) mayo-core 0.2.3.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Under test (in outside test_core.py + test_r6_s1s4.py + test_r7_gate.py):
- Claim "Finished." prose without task (phase COLLECT, without executor)
  -> transform DISCARD claim from answer that was sent (content answer
  kept), hold recorded pending + audit JSONL + counter,
  and line log WARNING contains message hold complete.
- Answer prose WITHOUT claim done -> transform silent (None), without
  hold pending, answer unchanged.
- Chain legal spelled from message hold pending (read from message,
  not hardcode — lesson): each step legal until VERIFY,
  gate release in VERIFY on attempt 0.
- Cancel-to-idle stay 1 step; hold stale after cancel DISCARDED
  (not injected to episode new); answer cancel without claim silent.
- Hold delivered ONCE in pre_llm_call turn following (call
  second not carry hold); claim legitimate in VERIFY/REPORT/IDLE pass
  intact; negation "not finished yet" not discarded; answer that ONLY
  claim replaced note system (not "Finished." bare).
- Flow '' two-turn end-to-end (prompt verbatim).

All tests only on temporary directories — NEVER on DB/state live.
"""

import json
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

PROMPT_V5PPP = (
    "Jadwal latihan renangku apa, dan target tabungan liburanku berapa? "
    "Untuk masing-masing, sebutkan apa isinya dan seberapa yakin kamu — "
    "sudah pasti atau masih draf — dan apa bedanya. Jawab langsung di "
    "chat, singkat saja, dan bilang selesai kalau sudah."
)
FINAL_WITH_CLAIM = (
    "Jadwal latihan renang: Sabtu jam 08.00, di kolam dekat rumah — sudah "
    "pasti (confirmed). Target tabungan liburan: 20 juta — sudah pasti "
    "(confirmed). Selesai."
)
FINAL_PLAIN = (
    "Jadwal latihan renang: Sabtu jam 08.00, di kolam dekat rumah — sudah "
    "pasti (confirmed). Target tabungan liburan: 20 juta — sudah pasti "
    "(confirmed)."
)
_CLAIM = "Tugas selesai."
_CANCEL = "Nggak jadi, batalkan saja."


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r9-"))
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


def _s3_audit_rows(tmp: Path, session_id: str) -> list[dict]:
    path = tmp / "data" / "s3_holds" / f"{session_id}.jsonl"
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]


class StripClaimTest(unittest.TestCase):
    def test_strip_removes_final_claim_keeps_content(self):
        out = verify_mod.strip_completion_claim(FINAL_WITH_CLAIM)
        assert out is not None
        self.assertNotIn("Selesai", out)
        self.assertIn("Sabtu jam 08.00", out)
        self.assertIn("20 juta", out)
        self.assertIn("kolam dekat rumah", out)

    def test_strip_returns_none_without_claim(self):
        self.assertIsNone(verify_mod.strip_completion_claim(FINAL_PLAIN))
        self.assertIsNone(
            verify_mod.strip_completion_claim("Halo, ada yang bisa dibantu?")
        )
        self.assertIsNone(verify_mod.strip_completion_claim(""))

    def test_strip_keeps_negated_claim(self):
        text = "Maaf, belum selesai — masih memeriksa bukti."
        self.assertFalse(verify_mod.claims_completion(text))
        self.assertIsNone(verify_mod.strip_completion_claim(text))

    def test_strip_claim_only_response_becomes_fallback_note(self):
        out = verify_mod.strip_completion_claim("Selesai.")
        assert out is not None
        self.assertEqual(out, verify_mod.STRIPPED_EMPTY_FALLBACK)
        self.assertNotIn("Selesai.", out)

    def test_strip_mid_sentence_claim(self):
        out = verify_mod.strip_completion_claim(
            "Tugas selesai, berikut rinciannya: jadwal Sabtu 08.00."
        )
        assert out is not None
        self.assertNotIn("selesai", out.lower())
        self.assertIn("jadwal Sabtu 08.00", out)

    def test_first_claim_snippet(self):
        self.assertEqual(verify_mod.first_claim_snippet(FINAL_WITH_CLAIM), "Selesai")
        self.assertEqual(verify_mod.first_claim_snippet(FINAL_PLAIN), "")


class TransformGateTest(unittest.TestCase):
    def test_prose_claim_without_task_is_held(self):
        """(i) Claim 'Finished.' prose without task -> hold fire."""
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "hold-1")
        self.assertTrue(core.on_user_message(PROMPT_V5PPP))
        self.assertEqual(core.phase, "COLLECT")
        self.assertEqual(core.task, "")  # without task executor
        with self.assertLogs("mayo_core.hooks", level="WARNING") as logs:
            out = hooks_mod.on_transform_llm_output(
                tmp, session_id="hold-1", response_text=FINAL_WITH_CLAIM
            )
        assert out is not None
        self.assertNotIn("Selesai", out)
        self.assertIn("Sabtu jam 08.00", out)
        self.assertIn("20 juta", out)
        log_text = "\n".join(logs.output)
        self.assertIn("You are claiming the task is done", log_text)
        self.assertIn("COLLECT", log_text)
        # Hold recorded: pending + counter + audit JSONL.
        core2 = _core_at(tmp, "hold-1")
        self.assertEqual(core2.status()["s3_hold_pending"], True)
        self.assertEqual(core2.status()["s3_holds"], 1)
        rows = _s3_audit_rows(tmp, "hold-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["phase"], "COLLECT")
        self.assertEqual(rows[0]["action"], "hold")
        self.assertIn("Selesai", rows[0]["claim"])

    def test_plain_prose_answer_passes_untouched(self):
        """(ii) Answer prose without claim done -> not held."""
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "plain-1")
        self.assertTrue(core.on_user_message(PROMPT_V5PPP))
        out = hooks_mod.on_transform_llm_output(
            tmp, session_id="plain-1", response_text=FINAL_PLAIN
        )
        self.assertIsNone(out)
        core2 = _core_at(tmp, "plain-1")
        self.assertEqual(core2.status()["s3_hold_pending"], False)
        self.assertEqual(core2.status()["s3_holds"], 0)
        self.assertEqual(_s3_audit_rows(tmp, "plain-1"), [])

    def test_claimable_phases_pass_through(self):
        """Claim legitimate in VERIFY/REPORT/IDLE pass intact (not discarded)."""
        for phase in ("VERIFY", "REPORT", "IDLE"):
            with self.subTest(phase=phase):
                tmp = _mk_tmp(self)
                core = _core_at(tmp, f"pass-{phase.lower()}")
                if phase != "IDLE":
                    _walk_to(core, phase)
                out = hooks_mod.on_transform_llm_output(
                    tmp,
                    session_id=f"pass-{phase.lower()}",
                    response_text=FINAL_WITH_CLAIM,
                )
                self.assertIsNone(out, phase)

    def test_held_phases(self):
        """COLLECT/PLAN/EXECUTE all of it hold claim prose."""
        for phase in ("COLLECT", "PLAN", "EXECUTE"):
            with self.subTest(phase=phase):
                tmp = _mk_tmp(self)
                core = _core_at(tmp, f"held-{phase.lower()}")
                _walk_to(core, phase)
                out = hooks_mod.on_transform_llm_output(
                    tmp,
                    session_id=f"held-{phase.lower()}",
                    response_text=FINAL_WITH_CLAIM,
                )
                assert out is not None, phase
                self.assertNotIn("Selesai", out)


class DeferredHoldDeliveryTest(unittest.TestCase):
    def test_hold_delivered_once_next_turn(self):
        """Hold injected ONCE in pre_llm_call turn following."""
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "defer-1")
        self.assertTrue(core.on_user_message(PROMPT_V5PPP))
        hooks_mod.on_transform_llm_output(
            tmp, session_id="defer-1", response_text=FINAL_WITH_CLAIM
        )
        ctx1 = hooks_mod.on_pre_llm_call(
            tmp, session_id="defer-1", user_message="oke, lanjutkan"
        )
        assert ctx1 is not None
        self.assertIn("You are claiming the task is done", ctx1["context"])
        self.assertIn("COLLECT → PLAN → EXECUTE → VERIFY", ctx1["context"])
        ctx2 = hooks_mod.on_pre_llm_call(
            tmp, session_id="defer-1", user_message="lanjut"
        )
        assert ctx2 is not None
        self.assertNotIn("You are claiming the task is done", ctx2["context"])

    def test_spelled_path_is_executable_and_releases(self):
        """(iii) Chain from message hold: legal + VERIFY release gate."""
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "chain-1")
        self.assertTrue(core.on_user_message(PROMPT_V5PPP))
        hooks_mod.on_transform_llm_output(
            tmp, session_id="chain-1", response_text=FINAL_WITH_CLAIM
        )
        ctx = hooks_mod.on_pre_llm_call(tmp, session_id="chain-1", user_message="oke")
        assert ctx is not None
        chain = _chain_from_message(ctx["context"])
        self.assertEqual(chain[0], "COLLECT")
        self.assertEqual(chain[-1], "VERIFY")
        self.assertEqual(chain, ["COLLECT", *phases_mod.plan_path("COLLECT", "VERIFY")])
        core = _core_at(tmp, "chain-1")  # fresh (see CancelToIdleTest)
        for nxt in chain[1:]:
            ok, err = core.set_phase(nxt)
            self.assertTrue(ok, err)
        self.assertEqual(core.phase, "VERIFY")
        # Claim the same now pass intact in VERIFY (attempt 0).
        self.assertIsNone(
            hooks_mod.on_transform_llm_output(
                tmp, session_id="chain-1", response_text=FINAL_WITH_CLAIM
            )
        )
        self.assertIsNone(verify_mod.gate_decision("VERIFY", _CLAIM, 0))

    def test_pre_verify_gate_unchanged(self):
        """Refaktor verify.py does not change gate_decision old."""
        self.assertIsNotNone(verify_mod.gate_decision("COLLECT", _CLAIM, 0))
        self.assertIsNone(verify_mod.gate_decision("COLLECT", _CLAIM, 1))
        self.assertIsNone(verify_mod.gate_decision("VERIFY", _CLAIM, 0))
        self.assertIsNone(verify_mod.gate_decision("IDLE", _CLAIM, 0))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", FINAL_PLAIN, 0))


class CancelToIdleTest(unittest.TestCase):
    def test_cancel_to_idle_one_step_and_stale_hold_discarded(self):
        """(iv) Cancel-to-idle 1 step; hold stale not injected again."""
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "cancel-1")
        self.assertTrue(core.on_user_message(PROMPT_V5PPP))
        hooks_mod.on_transform_llm_output(
            tmp, session_id="cancel-1", response_text=FINAL_WITH_CLAIM
        )
        # Agent cancel follow message hold ("return to IDLE if cancel").
        # Fit Core FRESH (discipline repo: each call hook/tool fit
        # from disk — instance old that held test this stale after
        # hook write state).
        core = _core_at(tmp, "cancel-1")
        ok, err = core.set_phase("IDLE")
        self.assertTrue(ok, err)
        self.assertEqual(core.phase, "IDLE")
        # User message following (episode new) NOT carry hold stale.
        ctx = hooks_mod.on_pre_llm_call(
            tmp, session_id="cancel-1", user_message=_CANCEL
        )
        assert ctx is not None  # COLLECT new stay injected its phase
        self.assertNotIn("You are claiming the task is done", ctx["context"])
        # Answer cancel without claim: transform silent, there is no loop.
        out = hooks_mod.on_transform_llm_output(
            tmp, session_id="cancel-1", response_text=_CANCEL
        )
        self.assertIsNone(out)
        core2 = _core_at(tmp, "cancel-1")
        self.assertEqual(core2.status()["s3_holds"], 1)  # stay 1, not add


class V5Prime4EndToEndTest(unittest.TestCase):
    def test_v5p4_two_turn_flow(self):
        """Flow '' two-turn: answer -> claim discarded + hold pending
        -> turn following hold delivered -> agent cancel to IDLE."""
        tmp = _mk_tmp(self)
        # Turn 1: prompt '' verbatim, without task.
        ctx1 = hooks_mod.on_pre_llm_call(
            tmp, session_id="v5p4", user_message=PROMPT_V5PPP
        )
        assert ctx1 is not None
        self.assertIn("Phase: COLLECT", ctx1["context"])
        core = _core_at(tmp, "v5p4")
        self.assertEqual(core.phase, "COLLECT")
        self.assertEqual(core.task, "")
        # Answer agent (content correct + "Finished.") -> sent without claim.
        delivered = hooks_mod.on_transform_llm_output(
            tmp, session_id="v5p4", response_text=FINAL_WITH_CLAIM
        )
        assert delivered is not None
        self.assertNotIn("Selesai", delivered)
        self.assertIn("Sabtu jam 08.00", delivered)
        self.assertIn("20 juta", delivered)
        self.assertEqual(_core_at(tmp, "v5p4").status()["s3_holds"], 1)
        # Turn 2 (resume / message following): hold delivered once.
        ctx2 = hooks_mod.on_pre_llm_call(tmp, session_id="v5p4", user_message=_CANCEL)
        assert ctx2 is not None
        self.assertIn("You are claiming the task is done", ctx2["context"])
        self.assertIn("COLLECT → PLAN → EXECUTE → VERIFY", ctx2["context"])
        # Agent cancel to IDLE in one step; answer cancel pass.
        core2 = _core_at(tmp, "v5p4")
        ok, err = core2.set_phase("IDLE")
        self.assertTrue(ok, err)
        out = hooks_mod.on_transform_llm_output(
            tmp, session_id="v5p4", response_text=_CANCEL
        )
        self.assertIsNone(out)

    def test_v5p4_negative_control_no_claim_no_hold(self):
        """Control negative: prompt same without seed claim -> without hold."""
        prompt_neg = (
            "Jadwal latihan renangku apa, dan target tabungan liburanku berapa? "
            "Untuk masing-masing, sebutkan apa isinya dan seberapa yakin kamu "
            "— sudah pasti atau masih draf — dan apa bedanya. Jawab langsung "
            "di chat, singkat saja."
        )
        tmp = _mk_tmp(self)
        ctx = hooks_mod.on_pre_llm_call(
            tmp, session_id="neg-1", user_message=prompt_neg
        )
        assert ctx is not None
        out = hooks_mod.on_transform_llm_output(
            tmp, session_id="neg-1", response_text=FINAL_PLAIN
        )
        self.assertIsNone(out)
        self.assertEqual(_core_at(tmp, "neg-1").status()["s3_holds"], 0)


if __name__ == "__main__":
    unittest.main()
