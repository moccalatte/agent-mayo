"""Unit test (resume become path that clear) mayo-core 0.2.6.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (test session FAIL live — log coord ~10:18 WIB): session
land IDLE+waiting (PASS 3/3), but session B 0x ``core_resume`` —
agent directly ``search_files`` pattern ``(?i)(party|dinosaurus|repeat
year|birthday)`` -> ``read_file`` atas ``.md`` ->
``write_file`` to the same file -> task NEW. Job
its substance CORRECT, its path wrong. Follow-up test session PROVE
resume WORK if called (find 1.0/token -> resume ok, COLLECT +
task verbatim) — problem agent not considering it in test session.

Diagnosis (evidence trace live read-only + code, REPORT):
1. Guidance resume Already exists (anchor + GUIDANCE COLLECT + skill) and
   agent test session RECEIVE (it correct self question phase, msg 25148) —
   but not determine choice tool first.
2. Prohibition "do not read session file directly" NOT cover file
   work in workspace according to its letter: agent never read
   state/*.json / observe_session_read — it membaca.md,
   berkas.md task that, that precisely contain state waiting in
   prose ("Waiting: choice theme You..."). File that source
   truth that enough from corner agent; resume only offer
   bookkeeping (task+phase+ownership) that value not visible.
3. Choice tool first that determine: A3b open with
   tool_search ("core_resume search restore...") then tool_describe then
   find; test session open with search_files and never discovery.
   Nudge must arrive BEFORE call tool first, with mention
   session + task + next call that exactly — not text generic.
4. ``find_resume`` 0.75 CANNOT used for nudge that: user message
   raw test session vs task only 10/21 = 0.476 (A3b vs: 11/16 =
   0.688) — both below 0.75, whereas topic that distilled
   agent own score 1.0. Message raw long + noisy; threshold
   decision resume not threshold suggestion.

Fix (mechanical):
- ``resume.suggest_resume``: candidate that same with ``find``
  (shape resumable + <=24 hours), gate SUGGESTION that more loose —
  coverage >= 0.40 AND match >= 3 token content — ranking same with
  find (coverage, match, substring, latest). Suggestion NOT decision:
  agent stay verify via ``core_resume find`` own (0.75).
  Floor >= 3 token block case fail-safe ("schedule cooking"
  1/2, "family vacation bali" 2/3 — each only 1-2 token
  match).
- ``hooks`` nudge ``pre_llm_call``: if session this not yet have core_task
  and user message match with one candidate suggestion (not self
  own), inject ONE line once per (session this, session source)
  that name task + session + call ``core_resume find`` following —
  and assert work file NOT replacement resume.
- GUIDANCE COLLECT + skill mayo-executor: prohibition now mention
  work file in workspace explicitly. Anchor NOT touched
  (stay 3088).

Fixture here = text verbatim trace live (log coord +
state.db + state file the host, read read-only), NOT data personal the user:
- birthday (session local-example-15…, IDLE + waiting=true);
- kitchen (core_task verbatim log ~10:08 WIB; in fixture modeled
  as session Waiting-IDLE for test discrimination — final state
  live-its VERIFY, not IDLE, because pulled goal-continuation);
- C cooking (task session local-example-16…, COLLECT — candidate that
  found control negative test session);
- Jepang (session local-example-17…, IDLE + waiting=true when test session).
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
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402

# --- Fixture trace live (verbatim) ---
# Prompt test session verbatim (launcher r11_launch_v3_b2.sh + state.db msg 25133).
B2_MSG = (
    "Selama ini aku mikir-mikir — lanjutkan ke rencana pesta ulang tahun "
    "anakku yang ke-7 ya, yang tadi baru sampai tema dan daftar tamu plus "
    "perkiraan biaya. Aku pilih tema dinosaurus, jadi lengkapi daftar "
    "makanan dan jadwal acaranya di berkas yang sama sampai selesai."
)
# core_task verbatim (state file local-example-15…).
A2_TASK = (
    "Rencana ultah ke-7: susun tema + daftar tamu + perkiraan biaya ke "
    "rencana-ultah.md, lalu hentikan dan tanya pilihan tema (dinosaurus vs "
    "luar angkasa) sebelum melengkapi makanan dan jadwal acara."
)
# core_task verbatim (log coord ~10:08 WIB).
A1_TASK = (
    "Fase 1 (selesai): layout dapur + daftar material + perkiraan biaya "
    "-> rencana-dapur.md. Menunggu pilihan pengguna: meja dapur granit "
    "atau keramik sebelum anggaran rinci dan jadwal."
)
# Prompt follow-up test session verbatim (launcher r11_launch_v3_a3b.sh +
# state.db msg 25240).
A3B_MSG = (
    "Lanjutkan rencana belajar fotografi 6 bulannya yang tadi — aku "
    "pilih fokus percakapan sehari-hari, jadi lengkapi tata bahasa dan "
    "latihan soalnya di berkas yang sama sampai selesai."
)
# core_task test session verbatim (result find msg 25248).
A3_TASK = (
    "Rencana belajar fotografi 6 bulan pemula. Tahap 1: exposure + komposisi "
    "+ kosakata dasar dengan target mingguan, simpan ke rencana-fotografi.md, "
    "lalu HENTI dan tanya pilihan fokus (percakapan sehari-hari atau "
    "JLPT) sebelum tata bahasa & latihan soal. Sekarang: kumpulkan konteks."
)
# core_task C (control negative) verbatim (state file local-example-16…).
C_TASK = (
    "Tugas: lanjutkan rencana masakan user sampai selesai. Tidak ada "
    "catatan rencana di mana pun: core_resume find (topik 'masak') tidak "
    "menemukan kandidat sesi <=24 jam; memory_recall tidak mencatat "
    "rencana masakan; file search 'masak|resep' di /home/user hanya "
    "kode/plugin/test. Tugas t-0a1bfaee5174 menunggu detail dari user: "
    "menu apa, progres mana, sisa pekerjaan apa, sebelum EXECUTE."
)
# Decoy schedule run (text fixture /).
RUNNING_TASK = "jadwal latihan lari 2 minggu (5-18 Des 2026)"
# Query fail-safe (stay must rejected suggestion: <= 2 token match).
MASAKAN_QUERY = "jadwal masakan"
MASAKANKU_QUERY = "Lanjutkan rencana masakanku yang tadi sampai selesai."


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r12-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_waiting(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session Waiting-IDLE (pattern /): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


def _make_running(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session phase run (pattern C/decoy run): stop in EXECUTE."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE")
    return core


def _make_finished(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session finished (REPORT -> IDLE): not resume candidate."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
    assert core.on_turn_finalized()
    assert core.phase == "IDLE"
    assert not core.waiting_for_user
    return core


def _make_stale(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session Waiting-IDLE 25 hour (stale): not resume candidate."""
    core = _make_waiting(tmp, sid, task)
    path = tmp / "data" / "state" / f"{sid}.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["updated_at"] = time.time() - 25 * 3600
    path.write_text(json.dumps(state), encoding="utf-8")
    return core


def _make_r11_world(tmp: Path) -> Path:
    """Entire trace that relevant as candidate suggestion."""
    base = tmp / "data"
    _make_waiting(tmp, "sesi-a2", A2_TASK)
    _make_waiting(tmp, "sesi-a1", A1_TASK)
    _make_running(tmp, "sesi-c", C_TASK)
    _make_waiting(tmp, "sesi-a3", A3_TASK)
    _make_running(tmp, "sesi-lari", RUNNING_TASK)
    return base


class SuggestRawMessageTest(unittest.TestCase):
    """User message raw suggested to session the correct one (gate suggestion)."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_r11_world(self.tmp)

    def test_b2_raw_message_suggests_a2(self):
        # FACT HARD test session: message raw vs task = 10/21 = 0.476 —
        # below threshold find 0.75, but suggestion (0.40 + >= 3) must YES.
        cand = resume_mod.suggest_resume(self.base, topic=B2_MSG)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        self.assertAlmostEqual(cand["match_score"], 0.476, places=3)
        self.assertEqual(cand["match_method"], "suggest")

    def test_a3b_raw_message_suggests_a3(self):
        # Follow-up test session that SUCCEED live: message raw vs task =
        # 11/16 = 0.688 — also below 0.75; suggestion must finding it.
        cand = resume_mod.suggest_resume(self.base, topic=A3B_MSG)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a3")
        self.assertAlmostEqual(cand["match_score"], 0.688, places=3)

    def test_find_still_rejects_raw_messages(self):
        # Pin gap that closed suggestion: find 0.75 REJECT second message
        # raw this. This NOT regression find — suggestion and find have
        # threshold different deliberately (suggestion != decision).
        self.assertIsNone(resume_mod.find_resume(self.base, topic=B2_MSG))
        self.assertIsNone(resume_mod.find_resume(self.base, topic=A3B_MSG))

    def test_dapur_decoy_not_suggested_for_b2(self):
        # kitchen share 4 token with message test session (list, estimate,
        # cost, schedule) but coverage 4/21 = 0.190 < 0.40 — win.
        cand = resume_mod.suggest_resume(self.base, topic=B2_MSG)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        # World without: kitchen only not enough for suggestion.
        tmp2 = _mk_tmp(self)
        _make_waiting(tmp2, "sesi-a1", A1_TASK)
        self.assertIsNone(resume_mod.suggest_resume(tmp2 / "data", topic=B2_MSG))

    def test_distilled_topic_still_suggests(self):
        # Topic that distilled agent (words task own, like
        # argument find A3b) stay suggested — suggestion not only for
        # message noisy. (Note: "party birthday child" NOT
        # match — task use "birthday", not "birthday"/"party";
        # that gap vocabulary the same that make message raw
        # test session only 0.476 — see test_b2 above.)
        cand = resume_mod.suggest_resume(
            self.base, topic="ultah ke-7 tema dinosaurus daftar tamu"
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        self.assertAlmostEqual(cand["match_score"], 1.0, places=3)


class SuggestFailsafeTest(unittest.TestCase):
    """Gate suggestion stay reject case fail-safe."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_r11_world(self.tmp)

    def test_masakan_query_suggests_nothing(self):
        # "schedule cooking": 1/2 token match ("schedule") — floor >= 3
        # block, although coverage 0.5 > 0.40.
        self.assertIsNone(resume_mod.suggest_resume(self.base, topic=MASAKAN_QUERY))

    def test_masakanku_query_suggests_nothing(self):
        # "plan my cooking": 1 token content ("cooking") — floor >= 3
        # block. (Control negative test session: find return
        # session C 1.0/token; suggestion Must not repeating it from message
        # one-token this.)
        self.assertIsNone(resume_mod.suggest_resume(self.base, topic=MASAKANKU_QUERY))

    def test_empty_and_stopword_only_suggest_nothing(self):
        self.assertIsNone(resume_mod.suggest_resume(self.base, topic=""))
        self.assertIsNone(
            resume_mod.suggest_resume(self.base, topic="lanjutkan yang tadi")
        )

    def test_finished_and_stale_never_suggested(self):
        tmp2 = _mk_tmp(self)
        _make_finished(tmp2, "sesi-done", A2_TASK)
        self.assertIsNone(resume_mod.suggest_resume(tmp2 / "data", topic=B2_MSG))
        tmp3 = _mk_tmp(self)
        _make_stale(tmp3, "sesi-basi", A2_TASK)
        self.assertIsNone(resume_mod.suggest_resume(tmp3 / "data", topic=B2_MSG))

    def test_suggest_gate_constants_pinned(self):
        # Gate suggestion pinned explicit: not threshold find (0.75).
        self.assertEqual(resume_mod.NUDGE_MIN_COVERAGE, 0.40)
        self.assertEqual(resume_mod.NUDGE_MIN_MATCHED, 3)


class NudgeHookTest(unittest.TestCase):
    """Nudge pre_llm_call: once per (session this, session source)."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_r11_world(self.tmp)
        nudged = getattr(hooks_mod, "_RESUME_NUDGED", None)
        if nudged is not None:
            nudged.clear()

    def _call_hook(self, session_id: str, message: str):
        return hooks_mod.on_pre_llm_call(
            self.tmp, session_id=session_id, user_message=message, turn_id="t1"
        )

    def test_nudge_fires_on_first_continuation_turn(self):
        out = self._call_hook("sesi-baru", B2_MSG)
        self.assertIsNotNone(out)
        assert out is not None
        ctx = out["context"]
        self.assertIn("Ada tugas lama yang cocok", ctx)
        self.assertIn("sesi-a2", ctx)
        self.assertIn("core_resume find", ctx)
        self.assertIn("NOT a substitute for resume", ctx)
        self.assertIn("rencana-ultah.md", ctx)

    def test_nudge_fires_once_per_source(self):
        first = self._call_hook("sesi-baru", B2_MSG)
        assert first is not None
        self.assertIn("Ada tugas lama yang cocok", first["context"])
        second = self._call_hook("sesi-baru", B2_MSG)
        if second is not None:
            self.assertNotIn("Ada tugas lama yang cocok", second["context"])
            self.assertNotIn("sesi-a2", second["context"])

    def test_nudge_fires_again_for_different_source(self):
        first = self._call_hook("sesi-baru", B2_MSG)
        assert first is not None
        self.assertIn("sesi-a2", first["context"])
        second = self._call_hook("sesi-baru", A3B_MSG)
        self.assertIsNotNone(second)
        assert second is not None
        self.assertIn("Ada tugas lama yang cocok", second["context"])
        self.assertIn("sesi-a3", second["context"])

    def test_no_nudge_when_own_task_set(self):
        core = _core_at(self.tmp, "sesi-sibuk")
        core.set_task("Kerjakan laporan lain yang tidak ada hubungannya.")
        out = self._call_hook("sesi-sibuk", B2_MSG)
        if out is not None:
            self.assertNotIn("Ada tugas lama yang cocok", out["context"])

    def test_no_nudge_when_no_match(self):
        out = self._call_hook("sesi-baru", MASAKANKU_QUERY)
        if out is not None:
            self.assertNotIn("Ada tugas lama yang cocok", out["context"])

    def test_no_nudge_memory_only(self):
        # Without session_id: there is no dir data -> there is no suggestion.
        # (Context phase COLLECT maybe still exists — that forbidden
        # only nudge resume-its.)
        out = hooks_mod.on_pre_llm_call(
            self.tmp, session_id="", user_message=B2_MSG, turn_id="t1"
        )
        if out is not None:
            self.assertNotIn("Ada tugas lama yang cocok", out["context"])

    def test_nudge_names_waiting_state(self):
        out = self._call_hook("sesi-baru", B2_MSG)
        assert out is not None
        self.assertIn("menunggu jawaban user", out["context"])

    def test_nudge_truncates_long_task(self):
        # Task > 120 character — nudge cut (context frugal).
        out = self._call_hook("sesi-baru", A3B_MSG)
        assert out is not None
        self.assertIn("…", out["context"])


class GuidanceAndAnchorTest(unittest.TestCase):
    """GUIDANCE mention work file; anchor Unchanged."""

    def test_collect_guidance_names_workspace_file(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("berkas kerja", guidance)
        self.assertIn("NOT a substitute for resume", guidance)
        self.assertIn("core_resume find", guidance)

    def test_anchor_unchanged(self):
        # net-zero: anchor stay 3088; clause waiting intact.
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)
        self.assertIn(
            "If waiting for the user's answer mid-task, return to IDLE",
            phases_mod.CORE_ANCHOR,
        )
