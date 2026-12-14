"""Unit test (hook parse ``calls`` string-form)
mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE, message raw session
``local-example-2...`` in state.db profile mayo, read read-only):
agent call checkpoint via batch ``tool_call`` with ``calls``
shaped STRING double-escaped — ``{"calls":"[{\\"arguments\\":
{...}, \\"name\\": \\"mayo_task_checkpoint\\"}]"}` — sedangkan
use ARRAY. Hook ``post_tool_call`` (``hooks.py:380-463``, sync
+ ``note_work_file`` + ``note_bypass_hint``) BLIND toward batch
string-form: inner tool executed Hermes (decision + ledger + result
ok) but hook never see name tool inside; checkpoint
success without transition sync. Evidence shape result batch actual (message
role=tool the same): result batch = result inner tool FLAT —
``{"ok": true, "task_id": "t-ca8daf292dd5", "phase": "COLLECT",
"status": "done"}`` for the checkpoint (msg 32846), ``{"ok": true,
"phase": "IDLE",...}`` for core_phase (msg 32848) — NOT list
result per-call. Batch multi-call (71x in history) ALL OF IT fail
as one unit (``{"error":...}`` single: bridge tool /
``calls[i] requires a 'name'``) — there is no one also example success
multi-call, become there is no shape "result per-call" that observed
live. That distinguish array vs string in live: batch ARRAY
produce message tool PER inner call (``tool_name`` = name inner,
mis. msg 32842 ``core_task``) — Hermes dispatch each inner via
path normal so hook already seeing it; batch STRING only
produce ONE message tool ``tool_name=tool_call`` — hook blind.

Fix (decision maintainer, ADOPTION): in ``on_post_tool_call``,
if ``tool_name == "tool_call"`` and ``args["calls"]`` in the form of string,
``json.loads`` (hold double-escaped — parse repeated during result
still string) then run logic observation the same for each
inner call (sync event + note_work_file + note_bypass_hint) seolah
shape array; result batch (``result``) also parsed if carry result
per-call (container ``results``/list along count inner — shape
defensive, not yet observed live; without container, result flat used what
existence for each inner — exactly shape success single-call that
observed). Fail-soft: string fail parse -> behavior old, without
raise (hook must not raise). NOT patch core Hermes. Shape array
NOT changed (Hermes already dispatch inner-its own — hook
not observe repeat).

Under test (TDD — test this Fails before the fix, green afterwards):
1. batch string-form contains checkpoint -> sync fire (COLLECT ->
   EXECUTE); contains checkpoint labeled IDLE -> core Waiting-IDLE
   (path via batch);
2. contains write_file -> work_files recorded (path from result flat,
   then fallback argument);
3. contains read_file session file other -> hint recorded (and delivered
   via transform in result batch the same);
4. shape array Unchanged (batch array only -> without observation
   from hook this; observation array is matter dispatch Hermes);
5. string malformed / calls not list / inner without name -> without
   crash + behavior old (without sync/work_files/hint);
6. string double-escaped (string-in-string) -> observed;
7. args arrive as string JSON + argument inner as string JSON
   -> observed;
8. result batch fail ({"error":...}) -> without observation;
9. result batch container per-call ({"results": [...]}) -> each inner
   paired with result own (attribution correct).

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

OWNER_ID = "sesi-a5-lari"
OWNER_TASK = "Jadwal lari pagi 4 minggu: jarak, pace, istirahat."
CALLER_ID = "sesi-a5-caller"
TASK = "Buatkan rencana belajar lari 5K 6 minggu."
CHECKPOINT_RESULT = json.dumps(
    {"ok": True, "task_id": "t-a5", "phase": "COLLECT", "status": "done"}
)
CHECKPOINT_IDLE_RESULT = json.dumps(
    {"ok": True, "task_id": "t-a5", "phase": "IDLE", "status": "done"}
)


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


def _caller_collect(tmp: Path) -> core_mod.Core:
    """Caller session: task + COLLECT (ready receive checkpoint)."""
    core = _core_at(tmp, CALLER_ID)
    core.on_user_message("Buatkan rencana belajar lari 5K 6 minggu")
    core.set_task(TASK)
    assert core.phase == "COLLECT"
    return core


def _batch(tmp: Path, calls, result, args_as_str: bool = False) -> None:
    """Simulate call tool_call batch via hook.

    ``calls`` = shape raw value ``args["calls"]`` (list OR
    string); ``args_as_str`` = entire args arrive as string JSON
    (not dict) — variant Hermes.
    """
    args: object = {"calls": calls}
    if args_as_str:
        args = json.dumps(args)
    hooks_mod.on_post_tool_call(
        tmp,
        tool_name="tool_call",
        args=args,
        result=result,
        session_id=CALLER_ID,
    )


def _make_owner_file(tmp: Path) -> str:
    """Owner session resumable (COLLECT) with one file kerja.md."""
    core = _core_at(tmp, OWNER_ID)
    core.set_task(OWNER_TASK)
    _walk(core, "COLLECT")
    path = str(tmp / "a5-lari.md")
    Path(path).write_text("# Jadwal lari pagi\n", encoding="utf-8")
    assert core.note_work_file(path)
    return path


class ToolCallStringCheckpointTest(unittest.TestCase):
    """: batch string-form contains checkpoint -> sync fire."""

    def test_string_batch_checkpoint_syncs(self):
        # CASE 1a (replica): checkpoint via batch string-form
        # -> phase COLLECT -> EXECUTE (before the fix: stay COLLECT).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [
            {
                "name": "mayo_task_checkpoint",
                "arguments": {
                    "task_id": "t-a5",
                    "phase": "COLLECT",
                    "evidence": "kerangka ditulis",
                },
            }
        ]
        _batch(tmp, json.dumps(inner), CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")

    def test_string_batch_checkpoint_idle_label_closes_session(self):
        # CASE 1b: checkpoint batch string-form labeled IDLE ->
        # path: core Waiting-IDLE (without core_phase).
        tmp = _mk_tmp(self)
        core = _caller_collect(tmp)
        _walk(core, "PLAN", "EXECUTE")
        inner = [
            {
                "name": "mayo_task_checkpoint",
                "arguments": {"task_id": "t-a5", "phase": "IDLE"},
            }
        ]
        _batch(tmp, json.dumps(inner), CHECKPOINT_IDLE_RESULT)
        st = store_mod.load_state(tmp / "data", CALLER_ID)
        self.assertEqual(st["phase"], "IDLE")
        self.assertTrue(st["waiting_for_user"])

    def test_double_escaped_string_batch_syncs(self):
        # CASE 6: calls string-in-string (double-escaped — string
        # JSON that its content text array) -> stay observed.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [{"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}}]
        double = json.dumps(json.dumps(inner))
        _batch(tmp, double, CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")

    def test_string_args_arrive_as_json_string(self):
        # CASE 7a: entire args arrive as string JSON.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [{"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}}]
        _batch(tmp, json.dumps(inner), CHECKPOINT_RESULT, args_as_str=True)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")

    def test_failed_batch_result_no_sync(self):
        # CASE 8: result batch {"error":...} (shape fail multi-call
        # live) -> checkpoint NOT sync (ok=False).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [{"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}}]
        _batch(
            tmp,
            json.dumps(inner),
            json.dumps({"error": "tool_call cannot invoke 'tool_search'"}),
        )
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")


class ToolCallStringWorkFileTest(unittest.TestCase):
    """: batch string-form contains write_file -> work_files recorded."""

    def test_string_batch_write_file_noted(self):
        # CASE 2a: write_file via batch string-form, path from RESULT
        # flat (resolved_path — pattern) -> work_files recorded.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [{"name": "write_file", "arguments": {"path": path}}]
        result = json.dumps(
            {"ok": True, "resolved_path": path, "files_modified": [path]}
        )
        _batch(tmp, json.dumps(inner), result)
        self.assertIn(path, _core_at(tmp, CALLER_ID).work_files)

    def test_string_batch_write_file_args_fallback(self):
        # CASE 2b: result batch without path (without resolved_path) ->
        # fallback argument inner (pattern).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [{"name": "write_file", "arguments": {"path": path}}]
        _batch(tmp, json.dumps(inner), json.dumps({"ok": True}))
        self.assertIn(path, _core_at(tmp, CALLER_ID).work_files)

    def test_string_batch_inner_args_as_json_string(self):
        # CASE 7b: argument inner arrive as string JSON, not dict.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [{"name": "write_file", "arguments": json.dumps({"path": path})}]
        _batch(tmp, json.dumps(inner), json.dumps({"ok": True}))
        self.assertIn(path, _core_at(tmp, CALLER_ID).work_files)

    def test_string_batch_patch_noted(self):
        # patch join observed (pattern) — via batch string-form.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [{"name": "patch", "arguments": {"path": path}}]
        result = json.dumps({"ok": True, "resolved_path": path})
        _batch(tmp, json.dumps(inner), result)
        self.assertIn(path, _core_at(tmp, CALLER_ID).work_files)


class ToolCallStringBypassHintTest(unittest.TestCase):
    """: batch string-form contains read_file -> hint recorded."""

    def test_string_batch_read_other_session_file_sets_hint(self):
        # CASE 3: read_file session file other via batch string-form ->
        # hint pending (owner resumable -> text old, command resume).
        tmp = _mk_tmp(self)
        owner_file = _make_owner_file(tmp)
        _caller_collect(tmp)
        inner = [{"name": "read_file", "arguments": {"path": owner_file}}]
        _batch(tmp, json.dumps(inner), json.dumps({"ok": True, "content": "# ..."}))
        hint = _core_at(tmp, CALLER_ID).take_bypass_hint()
        self.assertIn(OWNER_ID, hint)
        self.assertIn(f"source_session_id={OWNER_ID}", hint)

    def test_string_batch_hint_delivered_in_same_batch_result(self):
        # CASE 3b (channel): hint from batch string-form delivered
        # IN RESULT BATCH the same via transform_tool_result.
        tmp = _mk_tmp(self)
        owner_file = _make_owner_file(tmp)
        _caller_collect(tmp)
        inner = [{"name": "read_file", "arguments": {"path": owner_file}}]
        result = '{"content": "# Jadwal lari pagi", "total_lines": 1}'
        _batch(tmp, json.dumps(inner), json.dumps({"ok": True}))
        out = hooks_mod.on_transform_tool_result(
            tmp, tool_name="tool_call", args={}, result=result, session_id=CALLER_ID
        )
        self.assertIsInstance(out, str)
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertIn(OWNER_ID, parsed["mayo_core_note"])


class ToolCallArrayUnchangedTest(unittest.TestCase):
    """: shape array Unchanged (pin anti-regression)."""

    def test_array_batch_not_reobserved(self):
        # CASE 4: batch ARRAY only (without call hook per-inner)
        # -> hook this NOT observe repeat: phase stay COLLECT.
        # Observation array is matter dispatch Hermes (each inner
        # trigger post_tool_call own — evidence msg 32842 live).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [{"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}}]
        _batch(tmp, inner, CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")

    def test_array_batch_write_file_not_noted(self):
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [{"name": "write_file", "arguments": {"path": path}}]
        result = json.dumps({"ok": True, "resolved_path": path})
        _batch(tmp, inner, result)
        self.assertNotIn(path, _core_at(tmp, CALLER_ID).work_files)


class ToolCallStringFailSoftTest(unittest.TestCase):
    """: string malformed / shape strange -> without crash + behavior old."""

    def test_malformed_string_no_crash_no_observation(self):
        # CASE 5a: calls string not JSON -> silent (without raise).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        _batch(tmp, "[{bukan json", CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")
        _batch(tmp, "bukan json sama sekali", CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")

    def test_truncated_string_no_crash(self):
        # CASE 5b (artifact storage live): string cut in
        # middle (like 41x string-form in state.db that fail
        # parse because ter-truncate) -> silent, without raise.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [{"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}}]
        full = json.dumps(inner)
        _batch(tmp, full[: len(full) // 2], CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")

    def test_non_list_calls_no_crash(self):
        # CASE 5c: calls in the form of number/dict (not string/list) ->
        # silent, without raise.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        _batch(tmp, 42, CHECKPOINT_RESULT)
        _batch(tmp, {"name": "mayo_task_checkpoint"}, CHECKPOINT_RESULT)
        _batch(tmp, None, CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")

    def test_empty_list_string_no_crash(self):
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        _batch(tmp, "[]", CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "COLLECT")

    def test_inner_without_name_skipped(self):
        # CASE 5d: inner without "name" (shape malformed agent live,
        # mis. {"arguments": {"name": "core_phase",...}}) -> passed,
        # inner named stay road.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [
            {"arguments": {"name": "core_phase", "arguments": {"target": "IDLE"}}},
            {"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}},
        ]
        _batch(tmp, json.dumps(inner), CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")

    def test_inner_non_dict_skipped(self):
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = ["bukan-dict", {"name": "mayo_task_checkpoint", "arguments": {}}]
        _batch(tmp, json.dumps(inner), CHECKPOINT_RESULT)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")


class ToolCallBatchResultContainerTest(unittest.TestCase):
    """: result batch container per-call -> attribution per inner."""

    def test_results_container_pairs_each_inner(self):
        # CASE 9: result {"results": [...]} along count inner ->
        # checkpoint sync from result[0] (ok), write_file recorded from
        # result[1] (resolved_path-its own — not result[0]).
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        path = str(tmp / "kerangka-lari-5k.md")
        Path(path).write_text("# kerangka\n", encoding="utf-8")
        inner = [
            {"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}},
            {"name": "write_file", "arguments": {"path": path}},
        ]
        result = json.dumps(
            {
                "ok": True,
                "results": [
                    {"ok": True, "task_id": "t-a5", "phase": "COLLECT"},
                    {"ok": True, "resolved_path": path, "files_modified": [path]},
                ],
            }
        )
        _batch(tmp, json.dumps(inner), result)
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")
        self.assertIn(path, _core_at(tmp, CALLER_ID).work_files)

    def test_results_container_failed_inner_not_observed(self):
        # Container per-call: inner checkpoint FAIL (ok False) in
        # result[0] -> not sync, although batch-its own ok.
        tmp = _mk_tmp(self)
        _caller_collect(tmp)
        inner = [
            {"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}},
            {"name": "mayo_task_checkpoint", "arguments": {"task_id": "t-a5"}},
        ]
        result = json.dumps(
            {
                "ok": True,
                "results": [
                    {"ok": False, "error": "task tidak ditemukan"},
                    {"ok": True, "task_id": "t-a5", "phase": "COLLECT"},
                ],
            }
        )
        _batch(tmp, json.dumps(inner), result)
        # One checkpoint fail (no-op) + one success (EXECUTE).
        self.assertEqual(_core_at(tmp, CALLER_ID).phase, "EXECUTE")


if __name__ == "__main__":
    unittest.main()
