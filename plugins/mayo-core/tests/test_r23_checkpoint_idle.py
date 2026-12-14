"""Unit test (checkpoint-IDLE not synced to file
state core) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (log maintainer 13:04 WIB): find piano ->, not
 . until IDLE via checkpoint executor (result checkpoint
phased "IDLE"/done), NOT via core_phase — file state core
left behind EXECUTE/waiting False, and not visible `find`.

Chain write/read (traced to code repo):
- Penulis file state core (`store.py`): ONLY `core.py`
  (`_persist`/`set_task`/etc) — triggered (i) tool core_phase/core_task
  agent, (ii) hook `on_post_tool_call` -> `core.sync(event)`,
  (iii) `on_user_message`/`on_turn_finalized`.
- Pembaca `find`: `resume.list_candidates` -> `store.list_states` /
  `load_state` — read the file FRESH each call, without cache /
  snapshot (checked: each `_core()` build Core new from disk).
- Point cut: `hooks.on_post_tool_call` (hooks.py:384) call
  `core.sync("task_checkpoint", ok=...)` — sync ONLY use name
  event + ok; label phase executor from RESULT checkpoint
  (`result["phase"] == "IDLE"`) NEVER read, and
  `compose.phase_for_event("task_checkpoint",...)` map to
  EXECUTE (or stay). Become "IDLE via checkpoint" only recorded in
  executor, never in file state core.
- Reproduction repo (script /tmp/r23_b2_repro.py): variant
  EXECUTE+task non-empty VISIBLE find and WIN (1,0, latest);
  that reproduce exactly is task core EMPTY (variant c) —
  consistent with that core_task-its once (like /
  that error "need 'summary'"). Diagnosis "EXECUTE not visible
  find" WRONG as mechanism general; phase stale is symptom,
  not cause invisibility.

Therefore fix the correct one there is in intersection hook
(`plugins/mayo-core/hooks.py`): `on_post_tool_call` must
translate result checkpoint success that label its phase "IDLE"
become transition core IDLE (`core.set_phase("IDLE")`, that set
waiting=True if task non-empty) — NOT in `store.py`/`resume.py`,
that never see result checkpoint. Test gap below
test PATH LIVE (via `hooks.on_post_tool_call`, not `core.sync`
directly — `sync` own indeed not read label result; version
initial test this wrong layer and already fixed maintainer).

Under test here (layer Builder B — store/resume):
- flow that determined (checkpoint sync then core_phase IDLE) ->
  find see IDLE + waiting True (criteria final);
- EXECUTE + task non-empty IS resume candidate and can win
  find (pin anti-: do not remove work phase);
- task empty -> NOT candidate (mechanism varian-c, pin);
- gap live (checkpoint only, without core_phase, via hook) ->
  find see Waiting-IDLE; label EXECUTE / checkpoint fail ->
  phase stay EXECUTE (pin).
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402

PIANO_TASK = "Rencana belajar piano dasar 2 bulan"
PIANO_QUERY = "lanjutkan rencana belajar piano 2 bulan"


def _a2_after_checkpoint(base, task_summary, session_id="local-a2piano"):
    """Wake state: user message -> COLLECT, core_task, then
    sync checkpoint (path the same with hooks.on_post_tool_call
    -> core.sync("task_checkpoint", ok=True)). Return Core."""
    core = core_mod.Core(str(_PLUGIN_SRC), session_id, data_dir=base)
    core.on_user_message("Buatkan kerangka rencana belajar piano dasar 2 bulan")
    if task_summary:
        core.set_task(task_summary)
    core.sync("task_checkpoint", ok=True)
    return core


class TestR23CheckpointIdle(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-r23-core-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def _seed_r20(self):
        """Session: Waiting-IDLE, task piano, ~6 hour then."""
        sid = "local-r20piano"
        st = store_mod.fresh_state(sid)
        st.update(
            phase="IDLE",
            task=PIANO_TASK,
            waiting_for_user=True,
            updated_at=time.time() - 6 * 3600,
        )
        store_mod.save_state(self.base, sid, st)

    def test_b2_end_state_via_core_phase(self):
        """Flow that determined: checkpoint then core_phase IDLE ->
        find see session as resume candidate (IDLE + waiting)."""
        core = _a2_after_checkpoint(self.base, PIANO_TASK)
        self.assertEqual(core.phase, "EXECUTE")
        ok, err = core.set_phase("IDLE")
        self.assertTrue(ok, err)
        st = store_mod.load_state(self.base, core.session_id)
        self.assertEqual(st["phase"], "IDLE")
        self.assertTrue(st["waiting_for_user"])
        found = resume_mod.find_resume(self.base, topic=PIANO_QUERY, now=time.time())
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], core.session_id)
        self.assertEqual(found["phase"], "IDLE")
        self.assertTrue(found["waiting_for_user"])

    def test_execute_plus_task_is_candidate(self):
        """Pin anti- (repro): EXECUTE + task
        non-empty VISIBLE find and win above Waiting-IDLE
        (1,0, latest). Work phase only not cause."""
        self._seed_r20()
        core = _a2_after_checkpoint(self.base, PIANO_TASK)
        self.assertEqual(core.phase, "EXECUTE")
        cands = resume_mod.list_candidates(self.base, now=time.time())
        self.assertIn(core.session_id, [c["session_id"] for c in cands])
        found = resume_mod.find_resume(self.base, topic=PIANO_QUERY, now=time.time())
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], core.session_id)
        self.assertEqual(found["match_score"], 1.0)

    def test_empty_task_not_candidate(self):
        """Pin mechanism varian-c (repro): state EXECUTE with
        task core EMPTY (core_task not ever land) NOT
        candidate — find fall to. This is that reproduce."""
        self._seed_r20()
        core = _a2_after_checkpoint(self.base, "")
        self.assertEqual(core.phase, "EXECUTE")
        cands = resume_mod.list_candidates(self.base, now=time.time())
        self.assertNotIn(core.session_id, [c["session_id"] for c in cands])
        found = resume_mod.find_resume(self.base, topic=PIANO_QUERY, now=time.time())
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-r20piano")

    def test_live_gap_checkpoint_only(self):
        """GAP LIVE — FIXED: agent until
        IDLE ONLY via checkpoint executor (result checkpoint phased
        "IDLE"), without core_phase — find MUST see session as
        Waiting-IDLE. Path live = via hook ``on_post_tool_call``
        (``core.sync`` directly NOT read label result)."""
        core = _a2_after_checkpoint(self.base, PIANO_TASK)
        self.assertEqual(core.phase, "EXECUTE")
        # Without core_phase — exactly live. Hook receive result
        # checkpoint labeled IDLE (shape result executor original).
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_checkpoint",
            args={"task_id": "t-a2piano", "phase": "IDLE"},
            result=json.dumps(
                {
                    "ok": True,
                    "task_id": "t-a2piano",
                    "phase": "IDLE",
                    "status": "done",
                }
            ),
            session_id="local-a2piano",
        )
        st = store_mod.load_state(self.base, "local-a2piano")
        self.assertEqual(st["phase"], "IDLE")
        self.assertTrue(st["waiting_for_user"])
        found = resume_mod.find_resume(self.base, topic=PIANO_QUERY, now=time.time())
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], core.session_id)
        self.assertEqual(found["phase"], "IDLE")
        self.assertTrue(found["waiting_for_user"])

    def test_checkpoint_label_non_idle_keeps_phase(self):
        """Pin anti-: checkpoint labeled work phase
        (EXECUTE) or checkpoint FAIL labeled IDLE NOT shift
        phase core — only label IDLE from result SUCCESS that close
        session to IDLE."""
        core = _a2_after_checkpoint(self.base, PIANO_TASK)
        self.assertEqual(core.phase, "EXECUTE")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_checkpoint",
            args={"task_id": "t-a2piano", "phase": "EXECUTE"},
            result=json.dumps(
                {
                    "ok": True,
                    "task_id": "t-a2piano",
                    "phase": "EXECUTE",
                    "status": "done",
                }
            ),
            session_id="local-a2piano",
        )
        self.assertEqual(
            store_mod.load_state(self.base, "local-a2piano")["phase"], "EXECUTE"
        )
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_checkpoint",
            args={"task_id": "t-a2piano", "phase": "IDLE"},
            result=json.dumps({"ok": False, "error": "task tidak ditemukan"}),
            session_id="local-a2piano",
        )
        self.assertEqual(
            store_mod.load_state(self.base, "local-a2piano")["phase"], "EXECUTE"
        )


if __name__ == "__main__":
    unittest.main()
