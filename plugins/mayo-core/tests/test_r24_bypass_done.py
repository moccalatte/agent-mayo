"""Unit test (hint only name session resumable +
instruction fallback) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE maintainer, + C-contam): ``core_resume`` reject
session with a task DONE as "stale" — ``tools.py:839-843`` (``session source
not found / stale``) because ``list_candidates`` (``resume.py``)
only return session ``_eligible``: ``_resumable_shape`` (task
non-empty; phase not IDLE -> yes; IDLE -> need ``waiting_for_user``
True) + age <= 24 hours. Session DONE = IDLE/waiting False -> not
candidate. Temporary hint name session WITHOUT check
resumability: ``hooks.py:445-463`` (``on_post_tool_call``, read_file
success atas.md not work_files session this -> ``_find_work_file_owner``
-> ``core.note_bypass_hint(owner_id, owner_task, path)``), text in
``core.py:654-682`` (``take_bypass_hint``) command ``core_resume
resume source_session_id=...``. Consequence: + C-contam follow
hint then resume REJECTED stale; in C-contam failure that trigger overwrite
deliberately (line 45).

Decision maintainer — ADOPTION (a)+(c), NOT (b): (a) when hint made,
check what owner there is in ``list_candidates`` (resumable); if NOT
resumable, DO NOT give instruction resume — (c) text hint for owner
non-resumable reads: session source already finished (task DONE) and
cannot be resumed; continue the same file what existence — DO NOT
overwrite its content with empty outline; if need add/change detail
use patch; if doubt, ask user. (b) resume receive session DONE
— NOT adopted (change guard resume; candidate if (a)+(c)
proven less).

Under test (TDD — test this Fails before the fix, green afterwards):
1. owner DONE (IDLE/waiting False) -> hint contains "cannot
   be resumed" + "do not overwrite" and NOT contains
   ``core_resume resume source_session_id=`` (unit Core + end-to-end
   hook read_file + channel transform);
2. owner resumable COLLECT/ACTIVE -> text old intact (command
   resume + "NOT resume" + "continue the same file");
3. owner resumable Waiting-IDLE -> text old intact;
4. owner not there is (file without owner) -> without hint (pin old);
5. hint non-resumable stay once send (take second -> "").

All tests only on temporary directories — NEVER on DB/state live.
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
from mayo_core import resume as resume_mod  # noqa: E402

OWNER_DONE_ID = "sesi-done-lari"
OWNER_DONE_TASK = "Rencana belajar lari 5K 6 minggu: kerangka, interval."
OWNER_ACTIVE_ID = "sesi-aktif-lukis"
OWNER_ACTIVE_TASK = "Belajar melukis dasar 2 bulan: sketsa, warna, komposisi."
OWNER_WAITING_ID = "sesi-menunggu-malang"
OWNER_WAITING_TASK = "Liburan Malang 3 hari: itinerary, penginapan, anggaran."
CALLER_ID = "sesi-caller-baru"

# Phrase pin (c) — text hint owner non-resumable (letter small exactly).
NONRESUMABLE_CANNOT = "cannot be resumed"
NONRESUMABLE_NO_OVERWRITE = "do not overwrite"
# Instruction resume that FORBIDDEN for owner non-resumable.
RESUME_INSTRUCTION = "core_resume resume source_session_id="


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r24-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_owner(tmp: Path, sid: str, task: str, filename: str, final: str) -> str:
    """Owner session with one file kerja.md; ``final`` determine
    final state: "done" (REPORT -> IDLE, waiting False),
    "active" (COLLECT), "waiting" (EXECUTE -> IDLE, waiting True)."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    if final == "done":
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        assert core.on_turn_finalized()
        assert core.phase == "IDLE"
        assert not core.waiting_for_user
    elif final == "active":
        _walk(core, "COLLECT")
        assert core.phase == "COLLECT"
    elif final == "waiting":
        _walk(core, "COLLECT", "PLAN", "EXECUTE")
        ok, err = core.set_phase("IDLE")
        assert ok, err
        assert core.waiting_for_user
    else:  # pragma: no cover - usage internal only
        raise ValueError(final)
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


class BypassHintNonResumableTest(unittest.TestCase):
    """: owner DONE -> hint without instruction resume + prohibition overwrite."""

    def test_done_owner_hint_has_no_resume_instruction(self):
        # CASE 1 (core): owner DONE (IDLE/waiting False, NOT
        # candidate list_candidates) -> hint contains "cannot
        # be resumed" + "do not overwrite", WITHOUT instruction resume.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(
            tmp, OWNER_DONE_ID, OWNER_DONE_TASK, "done-lari.md", "done"
        )
        # Pin prerequisite: owner DONE indeed NOT resume candidate.
        cands = resume_mod.list_candidates(tmp / "data")
        self.assertNotIn(OWNER_DONE_ID, [c["session_id"] for c in cands])
        core = _core_at(tmp, CALLER_ID)
        self.assertTrue(
            core.note_bypass_hint(OWNER_DONE_ID, OWNER_DONE_TASK, owner_file)
        )
        hint = _core_at(tmp, CALLER_ID).take_bypass_hint()
        self.assertIn(OWNER_DONE_ID, hint)
        self.assertIn(OWNER_DONE_TASK, hint)
        self.assertIn(NONRESUMABLE_CANNOT, hint)
        self.assertIn(NONRESUMABLE_NO_OVERWRITE, hint)
        self.assertNotIn(RESUME_INSTRUCTION, hint)
        self.assertNotIn(f"source_session_id={OWNER_DONE_ID}", hint)

    def test_done_owner_hint_via_read_file_hook(self):
        # CASE 1b (path live): read the file owner DONE via hook ->
        # hint the same (without instruction resume) in pre_llm_call.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(
            tmp, OWNER_DONE_ID, OWNER_DONE_TASK, "done-lari.md", "done"
        )
        _read_file(tmp, CALLER_ID, owner_file)
        out = hooks_mod.on_pre_llm_call(tmp, session_id=CALLER_ID, user_message="")
        self.assertIsNotNone(out)
        assert out is not None
        ctx = out["context"]
        self.assertIn(NONRESUMABLE_CANNOT, ctx)
        self.assertIn(NONRESUMABLE_NO_OVERWRITE, ctx)
        self.assertNotIn(RESUME_INSTRUCTION, ctx)

    def test_done_owner_hint_via_transform_channel(self):
        # CASE 1c (channel): hint owner DONE delivered IN RESULT
        # TOOL the same via transform — stay without instruction resume.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(
            tmp, OWNER_DONE_ID, OWNER_DONE_TASK, "done-lari.md", "done"
        )
        result = '{"content": "# Rencana belajar lari 5K", "total_lines": 1}'
        hooks_mod.on_post_tool_call(
            tmp,
            tool_name="read_file",
            args={"path": owner_file},
            result='{"ok": true}',
            session_id=CALLER_ID,
        )
        out = hooks_mod.on_transform_tool_result(
            tmp, tool_name="read_file", args={}, result=result, session_id=CALLER_ID
        )
        self.assertIsInstance(out, str)
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertIn(NONRESUMABLE_CANNOT, parsed["mayo_core_note"])
        self.assertIn(NONRESUMABLE_NO_OVERWRITE, parsed["mayo_core_note"])
        self.assertNotIn(RESUME_INSTRUCTION, parsed["mayo_core_note"])

    def test_done_hint_consumed_once(self):
        # CASE 5: hint non-resumable stay once send.
        tmp = _mk_tmp(self)
        _make_owner(tmp, OWNER_DONE_ID, OWNER_DONE_TASK, "done-lari.md", "done")
        core = _core_at(tmp, CALLER_ID)
        core.note_bypass_hint(OWNER_DONE_ID, OWNER_DONE_TASK, "/x/done.md")
        self.assertNotEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")
        self.assertEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")


class BypassHintResumableUnchangedTest(unittest.TestCase):
    """: owner resumable -> text old intact (pin anti-regression)."""

    def test_active_owner_keeps_old_text(self):
        # CASE 2: owner COLLECT (resumable) -> text old: command
        # resume + "NOT resume" + "continue the same file".
        tmp = _mk_tmp(self)
        owner_file = _make_owner(
            tmp, OWNER_ACTIVE_ID, OWNER_ACTIVE_TASK, "aktif-lukis.md", "active"
        )
        cands = resume_mod.list_candidates(tmp / "data")
        self.assertIn(OWNER_ACTIVE_ID, [c["session_id"] for c in cands])
        _read_file(tmp, CALLER_ID, owner_file)
        hint = _take_hint(tmp, CALLER_ID)
        self.assertIn(OWNER_ACTIVE_ID, hint)
        self.assertIn(f"source_session_id={OWNER_ACTIVE_ID}", hint)
        self.assertIn(RESUME_INSTRUCTION + OWNER_ACTIVE_ID, hint)
        self.assertIn("NOT a resume", hint)
        self.assertIn("continue the SAME file", hint)
        self.assertNotIn(NONRESUMABLE_CANNOT, hint)

    def test_waiting_owner_keeps_old_text(self):
        # CASE 3: owner Waiting-IDLE (resumable) -> text old intact.
        tmp = _mk_tmp(self)
        owner_file = _make_owner(
            tmp, OWNER_WAITING_ID, OWNER_WAITING_TASK, "menunggu-malang.md", "waiting"
        )
        cands = resume_mod.list_candidates(tmp / "data")
        self.assertIn(OWNER_WAITING_ID, [c["session_id"] for c in cands])
        _read_file(tmp, CALLER_ID, owner_file)
        hint = _take_hint(tmp, CALLER_ID)
        self.assertIn(RESUME_INSTRUCTION + OWNER_WAITING_ID, hint)
        self.assertIn("NOT a resume", hint)
        self.assertNotIn(NONRESUMABLE_CANNOT, hint)

    def test_unowned_file_no_hint(self):
        # CASE 4 (pin old): file without owner -> without hint.
        tmp = _mk_tmp(self)
        orphan = str(tmp / "catatan-bebas.md")
        Path(orphan).write_text("# bebas\n", encoding="utf-8")
        _read_file(tmp, CALLER_ID, orphan)
        self.assertEqual(_take_hint(tmp, CALLER_ID), "")

    def test_owner_without_any_state_keeps_old_text(self):
        # Pin fail-soft: hint recorded directly for owner that
        # NOT HAVE state at all (not there is that can checked)
        # -> text old (not claim "already finished"). This is that
        # guarded test ``test_note_then_take_formats_hint``.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        self.assertTrue(
            core.note_bypass_hint(OWNER_ACTIVE_ID, OWNER_ACTIVE_TASK, "/x/y.md")
        )
        hint = _core_at(tmp, CALLER_ID).take_bypass_hint()
        self.assertIn(RESUME_INSTRUCTION + OWNER_ACTIVE_ID, hint)
        self.assertNotIn(NONRESUMABLE_CANNOT, hint)


if __name__ == "__main__":
    unittest.main()
