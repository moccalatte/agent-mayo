"""Unit test (delivery ``take_*`` via
``transform_tool_result``) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD maintainer, code core Hermes v0.23.5 in the host):
``pre_llm_call`` only fire ONCE per turn message-user
(``agent/turn_context.py:912`` ``_collect_pre_llm_call_context``,
prologue turn) — iteration result-tool in the middle of session NEVER
trigger again. Mechanism ("deliver hint in pre_llm_call
turn following") dead by construction — evidence live:
``bypass_hint_pending`` hanging 7 state, ``s3_hold_pending``
24 state. Channel replacement official: ``transform_tool_result``
(VALID_HOOKS, ``hermes_cli/plugins_dispatch.py:44``); contract
``model_tools.py``: "plugins may replace the final result string.
Runs after post_tool_call and before the result enters context.
Fail-open; first string return wins." Order ``handle_function_call``
(line 1015): post_tool_call previously, NEW transform — hint from
post_tool_call can delivered IN RESULT THE SAME. ``post_tool_call``
own observer terminal (return ignored) — CANNOT modify
result.

Fix (decision design maintainer, ADOPTION):
(a) ``Core.take_pending_notes()`` (core.py) — consume SECOND
``take_bypass_hint()`` + ``take_s3_hold()`` (once send) and
combine that non-empty with "\\n". ``take_*`` individual
STILL EXISTS (path ``pre_llm_call`` stay as fallback — not
changed; consumption once means channel where also that fire first
win).
(b) ``on_transform_tool_result`` (hooks.py) — fit Core session that
(pattern ``_core`` the same); take ``take_pending_notes()``; if
empty -> return None (result not touched); if there is -> return
result WITH note pasted: if result parse as JSON dict ->
add field ``"mayo_core_note"`` (guard result stay valid JSON);
if result string usual -> paste ``"\\n\\n[mayo-core] <teks>"``;
if result not string -> return None (fail-soft). NEVER
raise; fail what also -> None (fail-open).
(c) ``plugin.yaml``: add ``transform_tool_result`` to
``provides_hooks``.
(d) ``_find_work_file_owner`` choose owner LATEST (max
``updated_at``), not first order ``list_states`` — caveat
Builder B.
(e) ``_result_ok`` for observation read_file — EVIDENCE PREVIOUSLY (see
below): THERE IS NO change.

Evidence sub-task (e) — result read_file FAIL in state live, read
read-only (mode=ro) from ``/home/user/.hermes/profiles/mayo/
state.db`` (skrip ``r22_ev4.py``/``r22_ev5.py``/
``r22_ev6.py`` in the host): 724 result read_file (role=tool) —
89 error, ALL OF IT JSON dict with key ``"error"`` (12 string
different: 78x "BLOCKED by mayo-observe [read]: path sensitive...",
8x "File not found:...", 1x binary, 1x device file); 0x
``"ok": false`` without ``"error"``; 0x ``"not_found"`` without
``"error"``. 40 result non-JSON ALL OF IT success: 29 pointer
pruned "[read_file] read... — full result: ~/.hermes/.../cache/
pruned/..." (all pointer there is in disk) + 11 JSON dict success that
cut in storage + warning "[Tool loop warning:
idempotent_no_progress_warning...]" (not error — 0 contain
word error). Become THERE IS NO shape error text-free in live —
``_result_ok`` that assume string not-terparse = success ALREADY
CORRECT for read_file; there is no change (decision (b)).

Under test:
1. hint pending + result JSON dict -> ``mayo_core_note`` + text hint
   + JSON stay valid + consumed (call second -> None);
2. hold S3 pending + result string usual -> pasted, once send;
3. both pending -> both in one result, both
   consumed;
4. without pending -> None (result intact);
5. order live: ``on_post_tool_call`` (read_file session file other)
   then ``on_transform_tool_result`` above result THE SAME -> hint
   delivered in result that;
6. read_file file OWN -> without hint -> None;
7. result not string -> None (note NOT consumed — still
   delivered in result string following); result string broken
   (not JSON) -> paste text without crash;
8. ``_find_work_file_owner``: two owner session path same -> that
   latest (max ``updated_at``) win, two direction.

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
from mayo_core import store as store_mod  # noqa: E402

OWNER_A7_ID = "sesi-a7-melukis"
OWNER_A7_TASK = "Belajar melukis dasar 2 bulan: sketsa, warna, komposisi."
CALLER_ID = "sesi-b4-baru"
HOLD_MESSAGE = "[mayo-core] Completion claim held: fase masih COLLECT."


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r22-"))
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
    """Owner session with one file kerja.md (pattern)."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT")
    path = str(tmp / filename)
    Path(path).write_text(f"# {task}\n", encoding="utf-8")
    assert core.note_work_file(path)
    return path


def _transform(
    tmp: Path, result, session_id: str = CALLER_ID, tool_name: str = "read_file"
):
    """Call handler transform like Hermes (result what existence)."""
    return hooks_mod.on_transform_tool_result(
        tmp, tool_name=tool_name, args={}, result=result, session_id=session_id
    )


class TakePendingNotesCoreTest(unittest.TestCase):
    """Unit Core: take_pending_notes() consume both."""

    def test_hint_only(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        notes = _core_at(tmp, CALLER_ID).take_pending_notes()
        self.assertIn(OWNER_A7_ID, notes)
        self.assertEqual(_core_at(tmp, CALLER_ID).take_pending_notes(), "")

    def test_hold_only(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        _walk(core, "COLLECT")  # hold discarded if phase IDLE (take_s3_hold)
        core.note_s3_hold(HOLD_MESSAGE, "selesai")
        notes = _core_at(tmp, CALLER_ID).take_pending_notes()
        self.assertIn(HOLD_MESSAGE, notes)
        self.assertEqual(_core_at(tmp, CALLER_ID).take_pending_notes(), "")

    def test_both_joined_with_newline(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        _walk(core, "COLLECT")
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        core.note_s3_hold(HOLD_MESSAGE, "selesai")
        notes = _core_at(tmp, CALLER_ID).take_pending_notes()
        self.assertIn(OWNER_A7_ID, notes)
        self.assertIn(HOLD_MESSAGE, notes)
        self.assertIn("\n", notes)
        # Both consumed at once.
        self.assertEqual(_core_at(tmp, CALLER_ID).take_pending_notes(), "")

    def test_empty_without_pending(self):
        tmp = _mk_tmp(self)
        self.assertEqual(_core_at(tmp, CALLER_ID).take_pending_notes(), "")

    def test_individual_take_still_works(self):
        # take_* individual STILL EXISTS — path pre_llm_call fallback intact.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        self.assertIn(OWNER_A7_ID, _core_at(tmp, CALLER_ID).take_bypass_hint())
        self.assertEqual(_core_at(tmp, CALLER_ID).take_bypass_hint(), "")


class TransformToolResultTest(unittest.TestCase):
    """Handler on_transform_tool_result: paste note to result tool."""

    def test_hint_json_dict_result(self):
        # CASE 1: hint pending + result JSON dict -> mayo_core_note +
        # text hint + JSON stay valid + consumed (second -> None).
        tmp = _mk_tmp(self)
        _core_at(tmp, CALLER_ID).note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        result = '{"content": "isi berkas", "total_lines": 3}'
        out = _transform(tmp, result)
        self.assertIsInstance(out, str)
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertEqual(parsed["content"], "isi berkas")
        self.assertEqual(parsed["total_lines"], 3)
        self.assertIn(OWNER_A7_ID, parsed["mayo_core_note"])
        self.assertIn("NOT a resume", parsed["mayo_core_note"])
        self.assertIsNone(_transform(tmp, result))

    def test_hold_plain_string_result(self):
        # CASE 2: hold S3 pending + result string usual -> pasted,
        # once send.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        _walk(core, "COLLECT")
        core.note_s3_hold(HOLD_MESSAGE, "selesai")
        out = _transform(tmp, "isi berkas biasa")
        assert isinstance(out, str)
        self.assertTrue(out.startswith("isi berkas biasa"))
        self.assertIn("\n\n[mayo-core] ", out)
        self.assertIn(HOLD_MESSAGE, out)
        self.assertIsNone(_transform(tmp, "isi berkas biasa"))

    def test_both_pending_one_result(self):
        # CASE 3: both pending -> both in one result,
        # both consumed.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, CALLER_ID)
        _walk(core, "COLLECT")
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        core.note_s3_hold(HOLD_MESSAGE, "selesai")
        out = _transform(tmp, '{"ok": true}')
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertIn(OWNER_A7_ID, parsed["mayo_core_note"])
        self.assertIn(HOLD_MESSAGE, parsed["mayo_core_note"])
        self.assertIsNone(_transform(tmp, '{"ok": true}'))
        self.assertEqual(_core_at(tmp, CALLER_ID).take_pending_notes(), "")

    def test_no_pending_returns_none(self):
        # CASE 4: without pending -> None (result intact).
        tmp = _mk_tmp(self)
        self.assertIsNone(_transform(tmp, '{"ok": true}'))
        self.assertIsNone(_transform(tmp, "teks biasa"))

    def test_live_order_post_then_transform_same_result(self):
        # CASE 5 (order live): on_post_tool_call (read_file file
        # other session) then on_transform_tool_result above result THAT
        # SAME -> hint delivered in result that (not turn following).
        tmp = _mk_tmp(self)
        owner_file = _make_owner(tmp, OWNER_A7_ID, OWNER_A7_TASK, "a7-melukis.md")
        result = '{"content": "# Belajar melukis dasar", "total_lines": 1}'
        hooks_mod.on_post_tool_call(
            tmp,
            tool_name="read_file",
            args={"path": owner_file},
            result='{"ok": true}',
            session_id=CALLER_ID,
        )
        out = _transform(tmp, result)
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertIn(OWNER_A7_ID, parsed["mayo_core_note"])
        self.assertIn(f"source_session_id={OWNER_A7_ID}", parsed["mayo_core_note"])

    def test_read_own_file_no_hint(self):
        # CASE 6: read_file file OWN -> without hint -> None.
        tmp = _mk_tmp(self)
        own_file = str(tmp / "b4-sendiri.md")
        Path(own_file).write_text("# kerja sendiri\n", encoding="utf-8")
        _core_at(tmp, CALLER_ID).note_work_file(own_file)
        hooks_mod.on_post_tool_call(
            tmp,
            tool_name="read_file",
            args={"path": own_file},
            result='{"ok": true}',
            session_id=CALLER_ID,
        )
        self.assertIsNone(_transform(tmp, '{"content": "# kerja sendiri"}'))

    def test_non_string_result_returns_none_and_keeps_notes(self):
        # CASE 7a: result not string -> None; note NOT
        # consumed (still delivered in result string following).
        tmp = _mk_tmp(self)
        _core_at(tmp, CALLER_ID).note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        self.assertIsNone(_transform(tmp, {"ok": True}))
        self.assertIsNone(_transform(tmp, 42))
        self.assertIsNone(_transform(tmp, None))
        out = _transform(tmp, "teks berikut")
        assert isinstance(out, str)
        self.assertIn(OWNER_A7_ID, out)

    def test_malformed_string_result_appended_without_crash(self):
        # CASE 7b: result string broken (not JSON) -> paste text
        # without crash.
        tmp = _mk_tmp(self)
        _core_at(tmp, CALLER_ID).note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        out = _transform(tmp, "{bukan json")
        assert isinstance(out, str)
        self.assertTrue(out.startswith("{bukan json"))
        self.assertIn(OWNER_A7_ID, out)
        # JSON list (not dict) also pasted as text usual.
        _core_at(tmp, CALLER_ID).note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        out2 = _transform(tmp, '["a", "b"]')
        assert isinstance(out2, str)
        self.assertTrue(out2.startswith('["a", "b"]'))
        self.assertIn(OWNER_A7_ID, out2)

    def test_json_dict_result_without_pending_untouched(self):
        # Result JSON dict without pending -> None (not dict the same
        # returned without field addition).
        tmp = _mk_tmp(self)
        self.assertIsNone(_transform(tmp, '{"a": 1}'))


class FindWorkFileOwnerTest(unittest.TestCase):
    """(a): _find_work_file_owner choose owner LATEST."""

    def _set_updated_at(self, tmp: Path, sid: str, value: float) -> None:
        base = tmp / "data"
        state = store_mod.load_state(base, sid)
        state["updated_at"] = value
        store_mod.save_state(base, sid, state)

    def test_newest_owner_wins(self):
        # CASE 8: two owner session path same -> the latest win.
        tmp = _mk_tmp(self)
        shared = str(tmp / "bersama.md")
        Path(shared).write_text("# bersama\n", encoding="utf-8")
        old = _core_at(tmp, "sesi-lama")
        old.set_task("Tugas lama.")
        _walk(old, "COLLECT")
        assert old.note_work_file(shared)
        new = _core_at(tmp, "sesi-baru")
        new.set_task("Tugas baru.")
        _walk(new, "COLLECT")
        assert new.note_work_file(shared)
        # updated_at explicit: old=1000, new=2000.
        self._set_updated_at(tmp, "sesi-lama", 1000.0)
        self._set_updated_at(tmp, "sesi-baru", 2000.0)
        owner = hooks_mod._find_work_file_owner(
            tmp / "data", shared, exclude_session_id=CALLER_ID
        )
        assert owner is not None
        self.assertEqual(owner[0], "sesi-baru")
        self.assertEqual(owner[1], "Tugas baru.")
        # Direction reverse: the old one made more new -> old win.
        self._set_updated_at(tmp, "sesi-lama", 3000.0)
        owner2 = hooks_mod._find_work_file_owner(
            tmp / "data", shared, exclude_session_id=CALLER_ID
        )
        assert owner2 is not None
        self.assertEqual(owner2[0], "sesi-lama")

    def test_excluded_session_not_returned(self):
        tmp = _mk_tmp(self)
        shared = str(tmp / "milik-caller.md")
        Path(shared).write_text("# milik caller\n", encoding="utf-8")
        caller = _core_at(tmp, CALLER_ID)
        caller.set_task("Tugas caller.")
        _walk(caller, "COLLECT")
        assert caller.note_work_file(shared)
        self.assertIsNone(
            hooks_mod._find_work_file_owner(
                tmp / "data", shared, exclude_session_id=CALLER_ID
            )
        )


class PluginYamlTest(unittest.TestCase):
    """plugin.yaml register transform_tool_result."""

    def test_hook_registered(self):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            self.skipTest("PyYAML not installed (CI installs it)")

        data = yaml.safe_load((_PLUGIN_SRC / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertIn("transform_tool_result", data["provides_hooks"])
        self.assertEqual(data["version"], "0.3.1")


if __name__ == "__main__":
    unittest.main()
