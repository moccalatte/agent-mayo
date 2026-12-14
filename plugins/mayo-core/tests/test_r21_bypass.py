"""Unit test (nudge post-read / bypass hint) +
(strengthening nudge resume: object required) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live, + B-ind, reproduction maintainer
``coord/r21_nudge_repro.py``): nudge pre-call cannot
relied on for prompt follow-up that long — (22 token):
``suggest_resume`` name -PAINT (wrong, 0,455); B-ind (25 token):
below gate 0,40 (not fire). Guidance only ("Do not read
session file directly") already exists in nudge + GUIDANCE COLLECT +
description ``core_resume`` and stay not prevent bypass. Agent then
find file that exact via ``search_files`` and reading it
directly with ``read_file``.

Fix (decision design maintainer, ADOPTION): mechanism new
nudge post-read — catches the bypass At the read point, with owner
that CERTAIN (lookup exact via index ``work_files``, without matching
token, without dilution):
(a) ``on_post_tool_call`` (hooks.py) observe ``read_file`` that
success: path from argument (``_args_path``, already exists — ``~``-expansion);
Only if path ending ``.md`` AND There is no in ``work_files``
caller session own (check cheap previously, without scan) -> search owner
with scan ``store.list_states(base)`` (pattern the same used
``list_candidates`` in resume.py), match path exact with
``work_files`` other session. If found owner AND caller not yet
resume from owner that (``resumed_from`` != id owner) ->
``Core.note_bypass_hint(pemilik_id, tugas_pemilik, path)`` — first-wins
(if already exists hint pending, do not overwrite), stored in state
caller (pattern ``note_s3_hold``).
(b) ``pre_llm_call`` (hooks.py) inject hint ONCE via
``Core.take_bypass_hint()`` (consumed when taken, pattern
``take_s3_hold``): "[mayo-core] Kamu just now read work file
session <id> (task: '<task>') directly — that NOT resume. Call
core_resume resume source_session_id=<id> for restore task +
phase + file work; continue the same file."
(c) Method new in Core (core.py): ``note_bypass_hint(source_id,
task, path)`` dan ``take_bypass_hint()`` — save as field state
(``bypass_hint_pending``), persistence disk best-effort like
``note_s3_hold``/``take_s3_hold``. Fail-soft: what also that fail ->
silent (hook never raise — pattern all hook in file this).

Limit (decision design): only ``read_file`` (do not ``search_files``
— result query-its text free). Read post-resume that is legitimate (file
already copied to ``work_files`` caller) NOT fire. Read the file
without owner NOT fire. Nudge pre-call NOT changed.

 (half hooks.py — strengthening nudge resume): formula topic in
``resume_nudge`` added assertion object required + example negative:
"topic = task summary ORIGIN (word work + object + duration)" +
"object (city/language/sport/…) REQUIRED — without object, find can series
and wrong target (example: 'vacation plan 3 day' without object =
defective topic; 'vacation Malang 3 day' correct)". Anchor (CORE_ANCHOR in
phases.py) NOT touched — already say "word work + object +
duration".

Under test:
1. read_file work file other session (caller without task) -> hint
   pending -> ``pre_llm_call`` return text hint that name
   owner + ``source_session_id`` the correct one;
2. read_file work file OWN -> without hint;
3. read_file after resume from owner -> without hint (file already
   copied to ``work_files`` caller, AND variant resume without copy
   file — held check ``resumed_from``);
4. read_file file without owner -> without hint;
5. hint consumed once (``pre_llm_call`` second -> None);
6. two file owner different -> hint first win (first-wins).
Unit Core: ``note_bypass_hint`` first-wins + ``take_bypass_hint``
format text hint + consume.

Under test:
7. nudge resume contain assertion object required + example negative
   ('vacation plan 3 day' DEFECT vs 'vacation Malang 3 day' correct);
   formula old ("topic = task summary ORIGIN (word work + object +
   duration), without new details...") stay intact.

All tests only on temporary directories — NEVER on DB/state live.
"""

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

# --- Fixture: owner -paint (replica) + owner -run ---
OWNER_A7_ID = "sesi-a7-melukis"
OWNER_A7_TASK = "Belajar melukis dasar 2 bulan: sketsa, warna, komposisi."
OWNER_A5_ID = "sesi-a5-lari"
OWNER_A5_TASK = "Jadwal lari pagi 4 minggu: jarak, pace, istirahat."
CALLER_ID = "sesi-b4-baru"

# Phrase new in nudge resume (pin string). "Object" capital —
# initial sentence after formula topic.
NEW_OBJECT_PHRASE = (
    "The object (city/language/sport/…) is REQUIRED — without an object, find can "
    "tie and hit the wrong target"
)
NEW_NEGATIVE_EXAMPLE = "'3-day holiday plan' with no object = a DEFECTIVE topic"
NEW_POSITIVE_EXAMPLE = "'Malang holiday 3 days' is correct"
# Formula old (pin test_r20_find_query.py) — must stay intact.
OLD_FORMULA = (
    "topic = the ORIGINAL task summary (verb + object + duration), "
    "without new details from the follow-up message "
    "(ingredients, prices, numbers, brands)"
)


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r21-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_owner(tmp: Path, sid: str, task: str, filename: str) -> str:
    """Owner session with one file kerja.md (pattern).

    Return path absolute file (file written in disk so that
    world resemble live; that recorded hook is path-its).
    """
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT")
    path = str(tmp / filename)
    Path(path).write_text(f"# {task}\n", encoding="utf-8")
    assert core.note_work_file(path)
    return path


def _read_file(tmp: Path, session_id: str, path: str) -> None:
    """Simulate read_file success via hook (result ok)."""
    hooks_mod.on_post_tool_call(
        tmp,
        tool_name="read_file",
        args={"path": path, "content": ""},
        result='{"ok": true}',
        session_id=session_id,
    )


def _take_hint(tmp: Path, session_id: str) -> str:
    """Hint pending caller session ("" = there is no) — via Core fresh
    (prove hint survive in disk between call hook)."""
    return _core_at(tmp, session_id).take_bypass_hint()


class BypassHintCoreTest(unittest.TestCase):
    """Unit Core: note/take_bypass_hint (pattern note/take_s3_hold)."""

    def test_note_then_take_formats_hint(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        self.assertTrue(core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md"))
        # Core fresh from disk: hint survive (persistence best-effort).
        fresh = _core_at(tmp, CALLER_ID)
        hint = fresh.take_bypass_hint()
        self.assertIn(OWNER_A7_ID, hint)
        self.assertIn(f"source_session_id={OWNER_A7_ID}", hint)
        self.assertIn(OWNER_A7_TASK, hint)
        self.assertIn("NOT a resume", hint)
        self.assertIn("continue the SAME file", hint)

    def test_take_consumes_once(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        self.assertNotEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")
        self.assertEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")

    def test_note_first_wins(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        self.assertTrue(core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/a.md"))
        # Hint second (owner other) REJECTED — first win.
        self.assertFalse(core.note_bypass_hint(OWNER_A5_ID, OWNER_A5_TASK, "/x/b.md"))
        hint = _core_at(tmp, CALLER_ID).take_bypass_hint()
        self.assertIn(OWNER_A7_ID, hint)
        self.assertNotIn(OWNER_A5_ID, hint)

    def test_take_empty_without_note(self):
        tmp = _mk_tmp(self)
        self.assertEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")


class BypassHintHookTest(unittest.TestCase):
    """End-to-end hook: read_file -> hint pending -> pre_llm_call."""

    def test_read_other_session_file_sets_hint(self):
        # CASE 1 (core): caller without task read file
        # work other session -> pre_llm_call return text hint that
        # name owner + source_session_id the correct one.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        _read_file(tmp, CALLER_ID, owner_file)
        out = hooks_mod.on_pre_llm_call(tmp, session_id=CALLER_ID, user_message="")
        self.assertIsNotNone(out)
        assert out is not None
        ctx = out["context"]
        self.assertIn(OWNER_A7_ID, ctx)
        self.assertIn(f"source_session_id={OWNER_A7_ID}", ctx)
        self.assertIn(OWNER_A7_TASK, ctx)
        self.assertIn("NOT a resume", ctx)
        self.assertIn("continue the SAME file", ctx)

    def test_read_own_file_no_hint(self):
        # CASE 2: work file OWN (already in work_files caller)
        # -> without hint; pre_llm_call silent (IDLE, without task).
        tmp = _mk_tmp(self)
        own_file = str(tmp / "b4-sendiri.md")
        Path(own_file).write_text("# kerja sendiri\n", encoding="utf-8")
        _core_at(tmp, CALLER_ID).note_work_file(own_file)
        _read_file(tmp, CALLER_ID, own_file)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")
        # D10: persona per-turn always there is; hint bypass must absent.
        out = hooks_mod.on_pre_llm_call(tmp, session_id=CALLER_ID, user_message="")
        self.assertIsNotNone(out)
        assert out is not None
        self.assertIn("[mayo-identity]", out["context"])
        self.assertNotIn("NOT a resume", out["context"])

    def test_read_after_resume_no_hint(self):
        # CASE 3a: after resume from owner (file copied to
        # work_files caller) -> read the file that NOT fire.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        caller = _core_at(tmp, CALLER_ID)
        ok, err = caller.restore_snapshot(
            phase="COLLECT",
            task=OWNER_A7_TASK,
            lessons="",
            source_session_id=OWNER_A7_ID,
            work_files=[owner_file],
        )
        self.assertTrue(ok, err)
        self.assertIn(owner_file, caller.work_files)
        _read_file(tmp, CALLER_ID, owner_file)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_read_after_resume_without_file_copy_no_hint(self):
        # CASE 3b: resume from owner WITHOUT copy file (work_files
        # caller stay []) -> check resumed_from hold hint.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        caller = _core_at(tmp, CALLER_ID)
        ok, err = caller.restore_snapshot(
            phase="COLLECT",
            task=OWNER_A7_TASK,
            lessons="",
            source_session_id=OWNER_A7_ID,
            work_files=None,
        )
        self.assertTrue(ok, err)
        self.assertEqual(caller.work_files, [])
        _read_file(tmp, CALLER_ID, owner_file)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_read_unowned_file_no_hint(self):
        # CASE 4: berkas.md without owner (not work_files session
        # where also) -> without hint.
        tmp = _mk_tmp(self)
        orphan = str(tmp / "catatan-bebas.md")
        Path(orphan).write_text("# bebas\n", encoding="utf-8")
        _read_file(tmp, CALLER_ID, orphan)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_hint_consumed_once_via_pre_llm_call(self):
        # CASE 5: hint injected ONCE — pre_llm_call second without
        # hint again (persona per-turn D10 still exists).
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        _read_file(tmp, CALLER_ID, owner_file)
        first = hooks_mod.on_pre_llm_call(tmp, session_id=CALLER_ID, user_message="")
        self.assertIsNotNone(first)
        assert first is not None
        self.assertIn(OWNER_A7_ID, first["context"])
        second = hooks_mod.on_pre_llm_call(tmp, session_id=CALLER_ID, user_message="")
        self.assertIsNotNone(second)
        assert second is not None
        self.assertNotIn(OWNER_A7_ID, second["context"])

    def test_first_hint_wins_across_owners(self):
        # CASE 6: two file owner different read sequential -> hint
        # first win, not the last.
        tmp = _mk_tmp(self)
        file_a7 = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        file_a5 = _make_owner(tmp, OWNER_A5_ID, OWNER_A5_TASK, "a5-lari.md")
        _read_file(tmp, CALLER_ID, file_a7)
        _read_file(tmp, CALLER_ID, file_a5)
        hint = _take_hint(tmp, CALLER_ID)
        self.assertIn(OWNER_A7_ID, hint)
        self.assertNotIn(OWNER_A5_ID, hint)

    def test_read_non_md_file_no_hint(self):
        # Limit: hanya.md — file non-.md belonging other session not
        # fire (check cheap before scan owner).
        tmp = _mk_tmp(self)
        owner = _core_at(tmp, OWNER_A7_ID)
        owner.set_task(OWNER_A7_TASK)
        _walk(owner, "COLLECT")
        txt_file = str(tmp / "a7-data.txt")
        Path(txt_file).write_text("data\n", encoding="utf-8")
        assert owner.note_work_file(txt_file)
        _read_file(tmp, CALLER_ID, txt_file)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_read_file_failed_no_hint(self):
        # Limit: read_file FAIL (result error) -> without hint.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        hooks_mod.on_post_tool_call(
            tmp,
            tool_name="read_file",
            args={"path": owner_file},
            result='{"ok": false, "error": "tidak ditemukan"}',
            session_id=CALLER_ID,
        )
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_search_files_not_observed(self):
        # Limit: search_files NOT observed — result query-its text
        # free, parsing path-its fragile.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        hooks_mod.on_post_tool_call(
            tmp,
            tool_name="search_files",
            args={"path": owner_file},
            result='{"ok": true}',
            session_id=CALLER_ID,
        )
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")


class ResumeNudgeObjectTest(unittest.TestCase):
    """: nudge resume assert object required + example negative."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        # Source resumable for nudge (topic vacation Malang).
        src = _core_at(self.tmp, "sesi-malang")
        src.set_task("Liburan Malang 3 hari: itinerary, penginapan, anggaran.")
        _walk(src, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
        ok, err = src.set_phase("IDLE", reason="menunggu jawaban user")
        assert ok, err
        assert src.waiting_for_user
        hooks_mod._RESUME_NUDGED.clear()

    def test_nudge_names_object_mandatory_and_negative_example(self):
        core = _core_at(self.tmp, "sesi-b-ind")
        nudge = hooks_mod.resume_nudge(core, "lanjutkan liburan Malang 3 hari")
        assert nudge is not None
        self.assertIn(NEW_OBJECT_PHRASE, nudge)
        self.assertIn(NEW_NEGATIVE_EXAMPLE, nudge)
        self.assertIn(NEW_POSITIVE_EXAMPLE, nudge)

    def test_nudge_keeps_old_formula_intact(self):
        # Pin test_r20_find_query.py: formula old must stay intact —
        # strengthening ADD, not replace.
        core = _core_at(self.tmp, "sesi-b-ind")
        nudge = hooks_mod.resume_nudge(core, "lanjutkan liburan Malang 3 hari")
        assert nudge is not None
        self.assertIn(OLD_FORMULA, nudge)
        # Order: assertion object after formula topic (not before).
        self.assertLess(
            nudge.index(OLD_FORMULA),
            nudge.index(NEW_OBJECT_PHRASE),
        )


if __name__ == "__main__":
    unittest.main()
