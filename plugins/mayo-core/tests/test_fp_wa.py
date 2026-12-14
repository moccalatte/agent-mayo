"""Unit tests for the mayo-core pre-write gate.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Item 14 (line 36+62) — gate pre-write ``pre_tool_call``:
write ``rencana-selada-pot-kerangka.md`` (duplicate to-3, 0x
``core_resume``) whereas two draft lettuce already exists. Guidance + hint
read not prevent write new — gate this hold write
``.md`` that its name similar work file other session (token name
together >= 2) if task caller not proven different, until
agent resume previously or record new task that different.

Item 15 (line 32) — trimming tail ``find``: replica
("kitchen renovation small table granite budget 12 million", 8 token, 5
match -> 0,625 < 0,75 -> found:false). ``find`` now try discard
1-2 token tail — Only if token that DETAIL (number / unit
money-size); word object object (Malang, Bali, granite, relaxed) not
may trimmed. Pass if coverage >= 0,75 AND match >= 3 —
fail-safe ("schedule cooking", "family vacation bali" without
Bali, "vacation Malang 3 day relaxed" vs Bandung) stay fail.

Item 16 (line 38) — remainder after root finished: agent not
resume after hint. One mechanism with (gate that
same force path resume in point write); line 53 (resume reject
session DONE) is DESIGN that closed — pin here: resume
source Non-waiting IDLE stay rejected, and text hint for
owner DONE stay without command resume.

Item 22 (line 46, 50, 55, 60) — repo-tested only:
- 46: action-optional ALREADY live in code (/) — pin in
  here that third tool inference action without ``action``.
- 50: hook checkpoint-IDLE stay (0x observed +) —
  pin path live-its stays green in repo (test); here only
  pin that phase stale (EXECUTE/waiting False) from checkpoint-IDLE
  pre- indeed pattern that fixed hook that.
- 55/60: hook parse string-form STAY — but parser DELIBERATELY strict:
  string ``calls`` with trash tail (``[{...}], "timeout": 60`` —
  shape dominant string-form live, 254/1270, NEVER
  executed: bridge/observe reject before hook) NOT parsed —
  observe call that does not executed as "happen"
  will break phase. Pin: trailing-junk -> None + without sync.
  Value live hook when this 0 (Path 1: bridge reject ALL shape
  batch — "Tool 'tool_call' does not exist", msg 34736 stand-in);
  hook kept as insurance for shape string VALID
  (2 inner call executed, hook pre- blind).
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
from mayo_core import tools as tools_mod  # noqa: E402

SELADA_TASK = "Rencana menanam selada di pot untuk pemula"
SELADA_QUERY = "lanjutkan rencana menanam selada di pot"
DAPUR_TASK = "Buatkan rencana renovasi dapur kecil di rumah, meja dan anggaran"
DAPUR_QUERY = "renovasi dapur kecil meja granit anggaran 12 juta"


def _seed_owner(base, vault, session_id="local-r23a8selada"):
    """Owner session: Waiting-IDLE + 2 draft lettuce (file THERE IS)."""
    draft1 = vault / "kerangka-rencana-selada-di-pot-pemula.md"
    draft2 = vault / "kerangka-rencana-menanam-selada-di-pot.md"
    draft1.write_text("draf selada 1", encoding="utf-8")
    draft2.write_text("draf selada 2", encoding="utf-8")
    core = core_mod.Core(str(_PLUGIN_SRC), session_id, data_dir=base)
    core.set_task(SELADA_TASK)  # IDLE + task first -> waiting
    core.note_work_file(str(draft1))
    core.note_work_file(str(draft2))
    return core, [str(draft1), str(draft2)]


class TestFpWaPreWriteGate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-fpwa-gate-"))
        self.base = self.tmp / "data"
        self.base.mkdir()
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        self.owner, self.drafts = _seed_owner(self.base, self.vault)

    def _try_write(self, caller_sid, target, task=None):
        if task is not None:
            caller = core_mod.Core(str(_PLUGIN_SRC), caller_sid, data_dir=self.base)
            caller.set_task(task)
        return hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(target)},
            session_id=caller_sid,
        )

    def test_a8_replica_blocked(self):
        """Replica: session fresh without task write
        rencana-selada-pot-kerangka.md -> BLOCK, name owner."""
        target = self.tmp / "rencana-selada-pot-kerangka.md"
        dec = self._try_write("local-a8baru", target)
        self.assertIsNotNone(dec)
        self.assertEqual(dec.get("action"), "block")
        self.assertIn("local-r23a8selada", dec.get("message", ""))
        self.assertIn("core_resume", dec.get("message", ""))
        self.assertIn(self.drafts[0], dec.get("message", ""))

    def test_after_resume_allowed(self):
        """Exit path 1: after resume from owner, write that
        same ALLOWED (resume copy work_files + flag)."""
        _caller = core_mod.Core(str(_PLUGIN_SRC), "local-a8lanjut", data_dir=self.base)
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": "local-r23a8selada"},
                session_id="local-a8lanjut",
            )
        )
        self.assertTrue(out.get("ok"), out)
        target = self.tmp / "rencana-selada-pot-kerangka.md"
        dec = hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(target)},
            session_id="local-a8lanjut",
        )
        self.assertIsNone(dec)

    def test_different_task_allowed(self):
        """Exit path 2: task caller proven different (piano vs
        lettuce) -> file new that is legitimate, ALLOWED."""
        target = self.tmp / "rencana-selada-pot-kerangka.md"
        dec = self._try_write(
            "local-piano", target, task="Rencana belajar piano dasar 2 bulan"
        )
        self.assertIsNone(dec)

    def test_same_path_allowed(self):
        """Write to path the same with file owner = continue
        file that, not duplicate -> ALLOWED."""
        dec = self._try_write("local-a8baru", self.drafts[0])
        self.assertIsNone(dec)

    def test_own_file_rewrite_allowed(self):
        """Rewrite work file session this own -> ALLOWED."""
        caller = core_mod.Core(str(_PLUGIN_SRC), "local-a8baru", data_dir=self.base)
        mine = self.tmp / "rencana-selada-pot-kerangka.md"
        mine.write_text("punyaku", encoding="utf-8")
        caller.note_work_file(str(mine))
        dec = hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(mine)},
            session_id="local-a8baru",
        )
        self.assertIsNone(dec)

    def test_non_md_and_other_tools_allowed(self):
        """Bukan.md / not write_file -> gate silent."""
        target = self.tmp / "rencana-selada-pot-kerangka.txt"
        self.assertIsNone(self._try_write("local-a8baru", target))
        dec = hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="read_file",
            args={"path": str(self.tmp / "rencana-selada-pot-kerangka.md")},
            session_id="local-a8baru",
        )
        self.assertIsNone(dec)

    def test_owner_file_gone_allowed(self):
        """Line 61: file owner missing from disk -> there is no
        duplicate that can prevented -> ALLOWED."""
        for d in self.drafts:
            os.remove(d)
        target = self.tmp / "rencana-selada-pot-kerangka.md"
        dec = self._try_write("local-a8baru", target)
        self.assertIsNone(dec)

    def test_one_shared_token_allowed(self):
        """Token name together < 2 -> too generic, ALLOWED."""
        owner2 = core_mod.Core(str(_PLUGIN_SRC), "local-lari", data_dir=self.base)
        owner2.set_task("Rencana belajar lari 5K untuk pemula 6 minggu")
        f = self.vault / "jadwal-lari-5k.md"
        f.write_text("lari", encoding="utf-8")
        owner2.note_work_file(str(f))
        target = self.tmp / "jadwal-pagi.md"  # together: {schedule} = 1
        dec = self._try_write("local-baru", target)
        self.assertIsNone(dec)

    def test_stale_owner_block_names_same_file_escape(self):
        """Owner stale (>24 hours, resume certain rejected) stay
        held — BUT message block give exit path that can
        road: write directly to the same file."""
        st = store_mod.load_state(self.base, "local-r23a8selada")
        st["updated_at"] = time.time() - 25 * 3600
        store_mod.save_state(self.base, "local-r23a8selada", st)
        target = self.tmp / "rencana-selada-pot-kerangka.md"
        dec = self._try_write("local-a8baru", target)
        self.assertIsNotNone(dec)
        self.assertEqual(dec.get("action"), "block")
        self.assertIn("write directly to the same file", dec["message"])
        self.assertIn(self.drafts[0], dec["message"])

    def test_gate_never_raises(self):
        """Fail-open: argument strange / without session -> None, not raise."""
        self.assertIsNone(
            hooks_mod.on_pre_tool_call(
                self.tmp, tool_name="write_file", args=None, session_id=""
            )
        )
        self.assertIsNone(
            hooks_mod.on_pre_tool_call(
                self.tmp,
                tool_name="write_file",
                args={"path": 123},
                session_id="local-x",
            )
        )


class TestFpWaFindTrim(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-fpwa-trim-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def _seed(self, sid, task, waiting=True, age_h=1):
        st = store_mod.fresh_state(sid)
        st.update(
            phase="IDLE",
            task=task,
            waiting_for_user=waiting,
            updated_at=time.time() - age_h * 3600,
        )
        store_mod.save_state(self.base, sid, st)

    def test_r19_replica_trimmed(self):
        """Replica: query 8 token (5 match) -> token-trimmed,
        dropped [12, million], score 5/6."""
        self._seed("local-dapur", DAPUR_TASK)
        found = resume_mod.find_resume(self.base, topic=DAPUR_QUERY, now=time.time())
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-dapur")
        self.assertEqual(found["match_method"], "token-trimmed")
        self.assertEqual(found["dropped_tokens"], ["12", "juta"])
        self.assertAlmostEqual(found["match_score"], 0.833, places=3)

    def test_trim_via_tool_handler(self):
        """Result find via tool carry dropped_tokens + next_step."""
        self._seed("local-dapur", DAPUR_TASK)
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": DAPUR_QUERY}, session_id="local-baru"
            )
        )
        self.assertTrue(out.get("found"), out)
        self.assertEqual(out.get("match_method"), "token-trimmed")
        self.assertEqual(out.get("dropped_tokens"), ["12", "juta"])

    def test_r10_pins_still_fail(self):
        """Fail-safe intact: 'schedule cooking' (1/2) and 'vacation
        family bali' without task Bali stay found:false."""
        self._seed("local-a", "Jadwal lari pagi mingguan")
        self._seed("local-b", "Liburan keluarga ke Yogyakarta 4 hari")
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="jadwal masakan", now=time.time())
        )
        self.assertIsNone(
            resume_mod.find_resume(
                self.base, topic="liburan keluarga bali", now=time.time()
            )
        )

    def test_malang_vs_bandung_not_trimmed(self):
        """Distinguisher topic must not trimmed: 'vacation Malang 3
        day relaxed' vs task Bandung stay None — tail 'relaxed'
        not token detail, become trimming stop before
        discard what also."""
        self._seed("local-bandung", "Liburan Bandung 3 hari bersama keluarga")
        self.assertIsNone(
            resume_mod.find_resume(
                self.base, topic="liburan Malang 3 hari santai", now=time.time()
            )
        )

    def test_clean_query_unchanged(self):
        """Query clean -> path normal, not trimmed, without field
        dropped_tokens."""
        self._seed("local-dapur", DAPUR_TASK)
        found = resume_mod.find_resume(
            self.base, topic="renovasi dapur kecil", now=time.time()
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["match_method"], "token")
        self.assertNotIn("dropped_tokens", found)


class TestFpWaSelfExclusion(unittest.TestCase):
    """W-A/14 finding live WA-: find return caller session
    own (1,0, latest) -> agent "resume" from self own.
    Search (find/suggest) now remove caller session;
    resume explicit from self own rejected."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-fpwa-self-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def _seed(self, sid, task, age_s=3600):
        st = store_mod.fresh_state(sid)
        st.update(
            phase="IDLE",
            task=task,
            waiting_for_user=True,
            updated_at=time.time() - age_s,
        )
        store_mod.save_state(self.base, sid, st)

    def test_find_excludes_caller(self):
        self._seed("local-lain", SELADA_TASK, age_s=7200)
        self._seed("local-saya", SELADA_TASK, age_s=60)
        found = resume_mod.find_resume(
            self.base,
            topic=SELADA_QUERY,
            now=time.time(),
            exclude_session_id="local-saya",
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-lain")
        # Without exception, behavior old: self own win
        # (latest) — pin documentation, not behavior that desired.
        found_self = resume_mod.find_resume(
            self.base, topic=SELADA_QUERY, now=time.time()
        )
        self.assertEqual(found_self["session_id"], "local-saya")

    def test_suggest_excludes_caller(self):
        self._seed("local-lain", SELADA_TASK, age_s=7200)
        self._seed("local-saya", SELADA_TASK, age_s=60)
        cand = resume_mod.suggest_resume(
            self.base, topic=SELADA_QUERY, exclude_session_id="local-saya"
        )
        self.assertIsNotNone(cand)
        self.assertEqual(cand["session_id"], "local-lain")

    def test_handler_find_and_self_resume(self):
        self._seed("local-lain", SELADA_TASK, age_s=7200)
        self._seed("local-saya", SELADA_TASK, age_s=60)
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": SELADA_QUERY}, session_id="local-saya"
            )
        )
        self.assertTrue(out.get("found"), out)
        self.assertEqual(out["source_session_id"], "local-lain")
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": "local-saya"},
                session_id="local-saya",
            )
        )
        self.assertFalse(out.get("ok"), out)
        self.assertIn("your own session", out.get("error", ""))


class TestFpWaBaris53And46(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-fpwa-53-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def test_resume_rejects_done_is_design(self):
        """Line 53 (DESIGN, closed): source Non-waiting IDLE
        (DONE) stay rejected resume; hint for owner DONE stay
        without command resume."""
        st = store_mod.fresh_state("local-done")
        st.update(
            phase="IDLE",
            task="Rencana belajar piano dasar 2 bulan",
            waiting_for_user=False,
            updated_at=time.time() - 3600,
        )
        store_mod.save_state(self.base, "local-done", st)
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": "local-done"},
                session_id="local-baru",
            )
        )
        self.assertFalse(out.get("ok"), out)
        core = core_mod.Core(str(_PLUGIN_SRC), "local-pembaca", data_dir=self.base)
        self.assertTrue(
            core.note_bypass_hint(
                "local-done", "Rencana belajar piano dasar 2 bulan", "/tmp/x.md"
            )
        )
        hint = core.take_bypass_hint()
        self.assertIn("cannot be resumed", hint)
        self.assertNotIn("core_resume resume", hint)

    def test_action_optional_all_three(self):
        """Line 46: action-optional ALREADY live (/) —
        core_phase, core_task, core_resume inference without 'action'."""
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_phase"]({"phase": "COLLECT"}, session_id="local-a46")
        )
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("phase"), "COLLECT")
        out = json.loads(
            handlers["core_task"](
                {"summary": "Rencana belajar piano dasar 2 bulan"},
                session_id="local-a46",
            )
        )
        self.assertTrue(out.get("ok"), out)
        out = json.loads(
            handlers["core_resume"](
                {"topic": "rencana belajar piano 2 bulan"}, session_id="local-a46"
            )
        )
        self.assertIn("found", out)  # find without action -> inference find


class TestFpWaStringFormStrict(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-fpwa-str-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def test_trailing_junk_not_parsed(self):
        """Line 55/60 — pin strictness: string 'calls' with trash
        tail (', "timeout": 60' — shape dominant live that does not
        EVER executed) NOT parsed; observe will
        record phase for call that does not road."""
        junk = (
            '[{"arguments": {"task_id": "t-1"}, "name": "mayo_gates_check"}], '
            '"timeout": 60'
        )
        self.assertIsNone(hooks_mod._parse_batch_calls({"calls": junk}))

    def test_valid_string_still_parsed(self):
        """Shape string VALID (executed, hook pre-
        blind) stay parsed — insurance hook this."""
        valid = '[{"arguments": {"task_id": "t-1"}, "name": "mayo_task_checkpoint"}]'
        parsed = hooks_mod._parse_batch_calls({"calls": valid})
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0]["name"], "mayo_task_checkpoint")

    def test_trailing_junk_batch_no_sync(self):
        """Batch trailing-junk via post_tool_call -> phase stay
        (there is no sync for call that does not executed)."""
        core = core_mod.Core(str(_PLUGIN_SRC), "local-s55", data_dir=self.base)
        core.on_user_message("Buatkan rencana belajar piano dasar 2 bulan")
        self.assertEqual(core.phase, "COLLECT")
        junk = (
            '[{"arguments": {"task_id": "t-1"}, "name": "mayo_task_checkpoint"}], '
            '"timeout": 60'
        )
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="tool_call",
            args={"calls": junk},
            result=json.dumps({"error": "bridge menolak string-form"}),
            session_id="local-s55",
        )
        self.assertEqual(
            store_mod.load_state(self.base, "local-s55")["phase"], "COLLECT"
        )


if __name__ == "__main__":
    unittest.main()
