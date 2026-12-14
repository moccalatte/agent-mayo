"""Unit test (continuity file) mayo-core 0.2.7.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (test session PARTLY 5/6 — log coord ~12:26 WIB):
resume SUCCEED live (core_resume FIRST, find session 1.0/token,
resume -> COLLECT + task A verbatim), BUT continuity file FAIL:
work file (/home/user/vault/mayo/.md, 1.813 byte,
half first) Not found — 20 operation file, search_files 48
result noisy (most dir.git), agent explore 9 directory and
NEVER enter vault/mayo -> file NEW 5.982 byte in workspace.
Now there is DUA.md (vault = half first, workspace =
complete).

Diagnosis (from CODE, REPORT):
1. State core NOT HAVE field work file: fresh_state/load_state
   (store.py) only phase/task/lessons/waiting_for_user/updated_at/
   transitions/s3_hold_* — resume.py _row + tools.py find/resume only
   return phase+task (+lessons). Resume NEVER carry
   path work file session source to new session.
2. search_files is tool CORE Hermes (policy.py mayo-observe:434 —
   "Tool core Hermes — schema verified from tools/*.py (0.23.5)"),
   NOT belonging repo Mayo: root default + ranking + noise.git-its
   cannot fixed from repo this.
3. Guidance NEVER mention vault/mayo as location file
   work: GUIDANCE COLLECT + skill mayo-executor only say
   "in workspace" — agent left guess location, and guess
   (workspace) WRONG for file in vault.

Fix (mechanical, — combination (i)+(ii) from brief):
- (i) Resume carry path work file: hook post_tool_call mayo-core
  observe write_file that success (args["path"], result ok) and
  record to state session (Core.note_work_file, max 10, dedup,
  only path absolute); set_task reset list if task CHANGE
  (new task = file new); find/resume/list return
  work_files; restore_snapshot copying it to new session.
- (ii) Guidance cover vault/mayo explicit: GUIDANCE COLLECT +
  skill mayo-executor + nudge resume + description core_resume now
  mention profile workspacee OR vault/mayo and command
  "continue the same file, do not write file new".
- Anchor NOT touched (stay 3088 — net-zero).

Fixture here = trace live (log coord + md5 the host,
read read-only), NOT data personal the user. Task -car MODELED
(log not quote core_task verbatim — only "task verbatim
prompt "); path its file VERBATIM from log + md5 verified
the host (vault, 1.813 byte; workspace, 5.982 byte).
"""

import json
import os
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
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture trace live (modeled, see docstring) ---
# Task -car (modeled from prompt + log coord ~12:19 WIB).
A2_MOBIL_TASK = (
    "Jadwal perawatan mobil bulanan: daftar cek + perkiraan biaya ke "
    "rencana-mobil.md, lalu hentikan dan tanya pilihan bengkel (resmi vs "
    "umum) sebelum jadwal servis dan estimasi biaya tahunan."
)
# Path work file — VERBATIM (log coord + md5 the host).
A2_MOBIL_FILE = "/home/user/vault/mayo/rencana-mobil.md"
A2_MOBIL_FILE_WS = "/home/user/.hermes/profiles/mayo/workspace/rencana-mobil.md"
# Prompt test session (paraphrase from log coord ~12:19 WIB).
B3_MSG = (
    "Selama ini aku mikir-mikir — lanjutkan ke jadwal perawatan mobilku "
    "yang bulanan ya, yang tadi baru sampai daftar cek dan perkiraan "
    "biaya. Aku pilih bengkel resmi, jadi lengkapi jadwal servis dan "
    "estimasi biaya tahunannya di berkas yang sama sampai selesai."
)
MOBIL_TOPIC = "jadwal perawatan mobil bulanan"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r13-"))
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
    """Session Waiting-IDLE (pattern): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


def _make_a2_mobil(tmp: Path) -> core_mod.Core:
    """Session: Waiting-IDLE + work file in vault/mayo."""
    core = _make_waiting(tmp, "sesi-a2-mobil", A2_MOBIL_TASK)
    assert core.note_work_file(A2_MOBIL_FILE), "note A2 vault file"
    return core


def _handlers(tmp: Path) -> dict:
    return tools_mod.make_handlers(tmp)


class StoreWorkFilesTest(unittest.TestCase):
    """State save list work file (store.py)."""

    def test_fresh_state_has_empty_work_files(self):
        self.assertEqual(store_mod.fresh_state("s1")["work_files"], [])

    def test_load_state_round_trips_work_files(self):
        tmp = _mk_tmp(self)
        core = _make_a2_mobil(tmp)
        again = _core_at(tmp, "sesi-a2-mobil")
        self.assertEqual(again.work_files, [A2_MOBIL_FILE])
        self.assertEqual(core.work_files, [A2_MOBIL_FILE])

    def test_load_state_cleans_dirty_work_files(self):
        tmp = _mk_tmp(self)
        base = tmp / "data"
        _make_waiting(tmp, "sesi-kotor", "tugas kotor")
        path = base / "state" / "sesi-kotor.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state["work_files"] = [
            "/home/user/vault/mayo/rencana-mobil.md",
            "relatif.md",  # not absolute -> discard
            "",  # empty -> discard
            123,  # not str -> discard
            "x" * 501,  # too long -> discard
            "/home/user/vault/mayo/rencana-mobil.md",  # duplicate -> one
        ]
        path.write_text(json.dumps(state), encoding="utf-8")
        again = _core_at(tmp, "sesi-kotor")
        self.assertEqual(again.work_files, [A2_MOBIL_FILE])

    def test_load_state_non_list_work_files_is_empty(self):
        tmp = _mk_tmp(self)
        base = tmp / "data"
        _make_waiting(tmp, "sesi-kotor2", "tugas kotor")
        path = base / "state" / "sesi-kotor2.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state["work_files"] = "/home/user/vault/mayo/rencana-mobil.md"
        path.write_text(json.dumps(state), encoding="utf-8")
        again = _core_at(tmp, "sesi-kotor2")
        self.assertEqual(again.work_files, [])

    def test_clean_work_files_caps_at_ten(self):
        files = [f"/tmp/f{i}.md" for i in range(12)]
        cleaned = store_mod.clean_work_files(files)
        self.assertEqual(len(cleaned), 10)
        self.assertEqual(cleaned, files[:10])


class CoreNoteWorkFileTest(unittest.TestCase):
    """Core.note_work_file: note, dedup, limit, reject that bad."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_note_absolute_path(self):
        core = _core_at(self.tmp, "s1")
        self.assertTrue(core.note_work_file(A2_MOBIL_FILE))
        self.assertEqual(core.work_files, [A2_MOBIL_FILE])

    def test_note_dedups_and_moves_to_end(self):
        core = _core_at(self.tmp, "s1")
        other = "/home/user/.hermes/profiles/mayo/workspace/lain.md"
        core.note_work_file(A2_MOBIL_FILE)
        core.note_work_file(other)
        core.note_work_file(A2_MOBIL_FILE)
        self.assertEqual(core.work_files, [other, A2_MOBIL_FILE])

    def test_note_caps_at_ten_dropping_oldest(self):
        core = _core_at(self.tmp, "s1")
        for i in range(12):
            core.note_work_file(f"/tmp/f{i}.md")
        self.assertEqual(len(core.work_files), 10)
        self.assertEqual(core.work_files[0], "/tmp/f2.md")
        self.assertEqual(core.work_files[-1], "/tmp/f11.md")

    def test_note_rejects_relative_empty_overlong(self):
        core = _core_at(self.tmp, "s1")
        self.assertFalse(core.note_work_file("relatif.md"))
        self.assertFalse(core.note_work_file(""))
        self.assertFalse(core.note_work_file("   "))
        self.assertFalse(core.note_work_file("/tmp/" + "x" * 500))
        self.assertEqual(core.work_files, [])

    def test_note_works_memory_only(self):
        core = core_mod.Core(self.tmp, session_id="")
        self.assertTrue(core.memory_only)
        self.assertTrue(core.note_work_file(A2_MOBIL_FILE))
        self.assertEqual(core.work_files, [A2_MOBIL_FILE])

    def test_set_task_keeps_files_written_before_task(self):
        # write file BEFORE core_task filled: its file stay
        # recorded when task recorded ("" -> T not replace task).
        core = _core_at(self.tmp, "s1")
        core.note_work_file(A2_MOBIL_FILE)
        ok, err = core.set_task("tugas baru")
        assert ok, err
        self.assertEqual(core.work_files, [A2_MOBIL_FILE])

    def test_set_task_clears_files_when_task_changes(self):
        core = _core_at(self.tmp, "s1")
        core.set_task("tugas satu")
        core.note_work_file(A2_MOBIL_FILE)
        ok, err = core.set_task("tugas dua yang berbeda")
        assert ok, err
        self.assertEqual(core.work_files, [])

    def test_set_task_same_summary_keeps_files(self):
        core = _core_at(self.tmp, "s1")
        core.set_task("tugas satu")
        core.note_work_file(A2_MOBIL_FILE)
        ok, err = core.set_task("tugas satu")
        assert ok, err
        self.assertEqual(core.work_files, [A2_MOBIL_FILE])

    def test_set_task_empty_clears_files(self):
        core = _core_at(self.tmp, "s1")
        core.set_task("tugas satu")
        core.note_work_file(A2_MOBIL_FILE)
        ok, err = core.set_task("")
        assert ok, err
        self.assertEqual(core.work_files, [])

    def test_status_includes_work_files(self):
        core = _make_a2_mobil(self.tmp)
        status = core.status()
        self.assertEqual(status["work_files"], [A2_MOBIL_FILE])


class RestoreSnapshotWorkFilesTest(unittest.TestCase):
    """Resume copy work file session source to new session."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_a2_mobil(self.tmp)

    def test_restore_copies_work_files(self):
        cand = resume_mod.find_resume(self.base, topic=MOBIL_TOPIC)
        assert cand is not None
        new = _core_at(self.tmp, "sesi-b-baru")
        ok, err = new.restore_snapshot(
            cand["phase"],
            cand["task"],
            cand.get("lessons", ""),
            cand["session_id"],
            waiting_for_user=bool(cand.get("waiting_for_user", False)),
            work_files=cand.get("work_files"),
        )
        assert ok, err
        self.assertEqual(new.phase, "COLLECT")
        self.assertEqual(new.task, A2_MOBIL_TASK)
        self.assertEqual(new.work_files, [A2_MOBIL_FILE])

    def test_restore_without_work_files_is_empty(self):
        new = _core_at(self.tmp, "sesi-b-baru")
        ok, err = new.restore_snapshot(
            "IDLE", A2_MOBIL_TASK, "", "sesi-a2-mobil", waiting_for_user=True
        )
        assert ok, err
        self.assertEqual(new.work_files, [])


class ResumeRowWorkFilesTest(unittest.TestCase):
    """find/suggest/list return work_files session source."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_a2_mobil(self.tmp)

    def test_find_returns_work_files(self):
        cand = resume_mod.find_resume(self.base, topic=MOBIL_TOPIC)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2-mobil")
        self.assertAlmostEqual(cand["match_score"], 1.0, places=3)
        self.assertEqual(cand["match_method"], "token")
        self.assertEqual(cand["work_files"], [A2_MOBIL_FILE])

    def test_suggest_returns_work_files(self):
        cand = resume_mod.suggest_resume(self.base, topic=B3_MSG)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2-mobil")
        self.assertEqual(cand["match_method"], "suggest")
        self.assertEqual(cand["work_files"], [A2_MOBIL_FILE])

    def test_list_candidates_include_work_files(self):
        cands = resume_mod.list_candidates(self.base)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["work_files"], [A2_MOBIL_FILE])

    def test_session_without_files_returns_empty_list(self):
        _make_waiting(self.tmp, "sesi-tanpa-berkas", "tugas tanpa berkas kerja bulanan")
        cand = resume_mod.find_resume(
            self.base, topic="tugas tanpa berkas kerja bulanan"
        )
        assert cand is not None
        self.assertEqual(cand["work_files"], [])


class HookWriteFileTest(unittest.TestCase):
    """post_tool_call observe write_file -> state session."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def _files_of(self, sid: str) -> list:
        return _core_at(self.tmp, sid).work_files

    def test_write_file_ok_dict_args_recorded(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": A2_MOBIL_FILE, "content": "# x\n"},
            result='{"ok": true, "bytes_written": 1813, "verified": true}',
            session_id="sesi-a2",
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_MOBIL_FILE])

    def test_write_file_ok_json_string_args_recorded(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args=json.dumps({"path": A2_MOBIL_FILE, "content": "# x\n"}),
            result='{"ok": true}',
            session_id="sesi-a2",
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_MOBIL_FILE])

    def test_write_file_denied_not_recorded(self):
        # Case: write_file first DENY (path in outside root
        # work) — rejection observe Must not become work file.
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": "/home/user/workspace/rencana-mobil.md"},
            result='{"action": "block"}',
            session_id="sesi-a2",
        )
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_write_file_failed_not_recorded(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": A2_MOBIL_FILE},
            result='{"ok": false, "error": "ditolak"}',
            session_id="sesi-a2",
        )
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_read_file_not_recorded(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="read_file",
            args={"path": A2_MOBIL_FILE},
            result='{"ok": true}',
            session_id="sesi-a2",
        )
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_executor_sync_still_works(self):
        # Restruktur on_post_tool_call must not break.
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_start",
            result='{"ok": true}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "COLLECT")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": A2_MOBIL_FILE},
            result='{"ok": true}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "COLLECT")
        self.assertEqual(self._files_of("h1"), [A2_MOBIL_FILE])

    def test_unknown_tool_silent(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="tool_tak_dikenal",
            result='{"ok": true}',
            session_id="s1",
        )
        self.assertEqual(self._files_of("s1"), [])


class NudgeWorkFileTest(unittest.TestCase):
    """Nudge resume name work file session source."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_a2_mobil(self.tmp)
        hooks_mod._RESUME_NUDGED.clear()

    def test_nudge_names_work_file(self):
        core = _core_at(self.tmp, "sesi-b-baru")
        nudge = hooks_mod.resume_nudge(core, B3_MSG)
        assert nudge is not None
        self.assertIn("Its work file:", nudge)
        self.assertIn(A2_MOBIL_FILE, nudge)
        self.assertIn("SAME", nudge)

    def test_nudge_without_work_files_has_no_file_line(self):
        _make_waiting(self.tmp, "sesi-tanpa-berkas", "tugas tanpa berkas kerja bulanan")
        core = _core_at(self.tmp, "sesi-b-lain")
        nudge = hooks_mod.resume_nudge(
            core, "lanjutkan tugas tanpa berkas kerja bulanan"
        )
        assert nudge is not None
        self.assertNotIn("Its work file:", nudge)

    def test_nudge_names_first_of_many_files(self):
        core = _core_at(self.tmp, "sesi-a2-mobil")
        core.note_work_file(A2_MOBIL_FILE_WS)
        hooks_mod._RESUME_NUDGED.clear()
        new = _core_at(self.tmp, "sesi-b-baru")
        nudge = hooks_mod.resume_nudge(new, B3_MSG)
        assert nudge is not None
        self.assertIn(A2_MOBIL_FILE, nudge)
        self.assertIn("+1 more files", nudge)


class ToolResultWorkFilesTest(unittest.TestCase):
    """Result tool core_resume carry work_files (end-to-end handler)."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_a2_mobil(self.tmp)
        self.handlers = _handlers(self.tmp)

    def test_find_result_carries_work_files_and_next_step(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": MOBIL_TOPIC},
                session_id="sesi-b-baru",
            )
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["found"])
        self.assertEqual(out["work_files"], [A2_MOBIL_FILE])
        self.assertIn(A2_MOBIL_FILE, out["next_step"])
        self.assertIn("SAME", out["next_step"])

    def test_resume_result_carries_work_files_and_state(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "source_session_id": "sesi-a2-mobil"},
                session_id="sesi-b-baru",
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], A2_MOBIL_TASK)
        self.assertEqual(out["work_files"], [A2_MOBIL_FILE])
        # New session now HAS file in its own state.
        self.assertEqual(_core_at(self.tmp, "sesi-b-baru").work_files, [A2_MOBIL_FILE])

    def test_list_result_carries_work_files(self):
        out = json.loads(
            self.handlers["core_resume"]({"action": "list"}, session_id="sesi-b-baru")
        )
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["candidates"]), 1)
        self.assertEqual(out["candidates"][0]["work_files"], [A2_MOBIL_FILE])

    def test_find_without_files_returns_empty_list(self):
        _make_waiting(self.tmp, "sesi-tanpa-berkas", "tugas tanpa berkas kerja bulanan")
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "tugas tanpa berkas kerja bulanan"},
                session_id="sesi-b-baru",
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["work_files"], [])


class GuidanceAndAnchorTest(unittest.TestCase):
    """Guidance mention vault/mayo; anchor NOT touched (3088)."""

    def test_guidance_collect_names_vault_mayo(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("vault/mayo", guidance)
        self.assertIn("profile workspace", guidance)
        self.assertIn("the SAME files", guidance)
        self.assertIn("NOT a substitute for resume", guidance)

    def test_anchor_untouched(self):
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)
        self.assertIn("do NOT read the session files directly", phases_mod.CORE_ANCHOR)

    def test_core_resume_description_names_work_files_early(self):
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertIn("work_files", desc)
        # In 500 character first (window truncation tool_search,
        # lesson) so that agent seeing it when discovery.
        self.assertIn("work_files", desc[:500])
        self.assertIn("SAME", desc[:500])


if __name__ == "__main__":
    unittest.main()
