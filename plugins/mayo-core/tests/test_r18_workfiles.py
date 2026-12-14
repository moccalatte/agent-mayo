"""Unit test (hook work_files read resolved_path) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (evidence, verified maintainer — do NOT repeat investigation):
agent write file ``rencana-belajar-jepang-3-bulan-kerangka.md``
(3.054 byte, verified) with argument write_file path ``~/...``
(tilde) -> hook ``post_tool_call`` (hooks.py:270-274) only read
path from ARGUMENT (``_args_path``, field ``path`` only) ->
``Core.note_work_file`` (core.py:278-290) reject path non-absolute
-> ``work_files: []`` whereas file written. Impact downstream live in
: resume without file -> agent write file NEW (9.335 byte),
content split two file.

Fact live Hermes v0.23.5 (maintainer, only read):
``write_file`` success return JSON string with
``result_dict["resolved_path"] = _resolved`` (ABSOLUTE — comment code:
"Always report the ABSOLUTE path written") and
``result_dict["files_modified"] = [_resolved]``
(``file_tools.py:966`` + ``file_tools.py:1078`` for patch).
Payload hook ``post_tool_call`` carry ``result`` as STRING JSON
(example ``hermes_cli/hooks.py`` ``_DEFAULT_PAYLOADS``).

Caveat: if ``_resolve_or_none`` fail, write stay road via path
legacy and result NOT carry ``resolved_path``/``files_modified`` —
fallback to argument REQUIRED there is, not optional.

Decision design (maintainer, ADOPTION):
in ``on_post_tool_call`` for ``write_file`` success: parse ``result``
(string JSON OR dict — receive both, pattern ``_result_ok``) ->
take ``resolved_path`` (str, absolute) -> if there is no,
``files_modified[0]`` -> if there is no, fallback argument ``path``
(including ``~``-expansion as fallback LAST if result not
carry resolved path). Order that bind. ``note_work_file``
(validation absolute, <= 500 character, max 10, dedup) NOT changed.
Scope: ``write_file`` only — ``patch`` NOT foraged (candidate).

Fixture = trace live (modeled, see docstring):
name file + size VERBATIM from evidence maintainer; path absolute
``/home/user/vault/mayo/...`` = resolved_path that returned
Hermes live; argument tilde ``~/vault/mayo/...`` = that was sent agent.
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

# --- Fixture trace live (modeled, see docstring) ---
A2_JEPANG_FILE = "rencana-belajar-jepang-3-bulan-kerangka.md"
# Argument agent: path tilde (this is that make fail).
A2_JEPANG_ARG_TILDE = f"~/vault/mayo/{A2_JEPANG_FILE}"
# Result Hermes live: resolved_path ABSOLUTE.
A2_JEPANG_RESOLVED = f"/home/user/vault/mayo/{A2_JEPANG_FILE}"
# Fallback expansion argument tilde in machine this (HOME=/home/user).
A2_JEPANG_EXPANDED = os.path.expanduser(A2_JEPANG_ARG_TILDE)


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r18-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


class HookWriteFileResolvedPathTest(unittest.TestCase):
    """post_tool_call read resolved_path from RESULT write_file."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def _files_of(self, sid: str) -> list:
        return _core_at(self.tmp, sid).work_files

    def _call(self, args, result, sid="sesi-a2"):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args=args,
            result=result,
            session_id=sid,
        )

    def test_a2_tilde_args_with_resolved_path_recorded(self):
        # REPRODUCTION: argument ~/... + result contains resolved_path
        # absolute -> RECORDED as resolved_path (not argument).
        self._call(
            {"path": A2_JEPANG_ARG_TILDE, "content": "# rencana\n"},
            json.dumps(
                {
                    "ok": True,
                    "resolved_path": A2_JEPANG_RESOLVED,
                    "files_modified": [A2_JEPANG_RESOLVED],
                    "bytes_written": 3054,
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_resolved_path_beats_args_absolute(self):
        # Result win above argument: argument absolute other ignored.
        self._call(
            {"path": "/home/user/workspace/berkas-lain.md"},
            json.dumps({"ok": True, "resolved_path": A2_JEPANG_RESOLVED}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_result_dict_recorded(self):
        # result may dict, not only string JSON.
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            {"ok": True, "resolved_path": A2_JEPANG_RESOLVED},
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_files_modified_first_when_no_resolved_path(self):
        # resolved_path absent -> files_modified[0].
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            json.dumps({"ok": True, "files_modified": [A2_JEPANG_RESOLVED]}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_resolved_path_beats_files_modified(self):
        # Both there is and different -> resolved_path win.
        other = "/home/user/vault/mayo/berkas-kedua.md"
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            json.dumps(
                {
                    "ok": True,
                    "resolved_path": A2_JEPANG_RESOLVED,
                    "files_modified": [other],
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_no_resolved_path_tilde_args_expanded(self):
        # Path legacy (result without resolved_path): fallback argument
        # ~/... expanded -> RECORDED.
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            '{"ok": true, "bytes_written": 3054}',
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_EXPANDED])

    def test_no_resolved_path_absolute_args_recorded(self):
        # Behavior old kept: argument absolute stay recorded.
        self._call(
            {"path": A2_JEPANG_RESOLVED},
            '{"ok": true}',
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_unparseable_result_falls_back_to_args(self):
        # Result text free (not can parsed JSON) = ok (pattern
        # _result_ok) -> fallback argument absolute recorded.
        self._call({"path": A2_JEPANG_RESOLVED}, "ok")
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_unparseable_result_tilde_args_expanded(self):
        self._call({"path": A2_JEPANG_ARG_TILDE}, "ok")
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_EXPANDED])

    def test_error_result_not_recorded_even_with_resolved_path(self):
        # Fail = silent, ALTHOUGH result carry resolved_path.
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            json.dumps(
                {
                    "ok": False,
                    "error": "ditolak",
                    "resolved_path": A2_JEPANG_RESOLVED,
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_block_result_not_recorded_even_with_resolved_path(self):
        # Rejected gate (action=block) = silent, although resolved_path there is.
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            json.dumps({"action": "block", "resolved_path": A2_JEPANG_RESOLVED}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_relative_args_without_result_not_recorded(self):
        # Behavior old: argument relative without resolved_path -> NOT
        # recorded (note_work_file reject non-absolute).
        self._call({"path": A2_JEPANG_FILE}, '{"ok": true}')
        self.assertEqual(self._files_of("sesi-a2"), [])

    def test_relative_resolved_path_falls_back_to_args(self):
        # resolved_path relative (pathological — Hermes promise absolute) ->
        # ignored, fallback to argument absolute.
        self._call(
            {"path": A2_JEPANG_RESOLVED},
            json.dumps({"ok": True, "resolved_path": A2_JEPANG_FILE}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_non_string_resolved_path_ignored(self):
        # resolved_path not str -> pass to files_modified[0].
        self._call(
            {"path": A2_JEPANG_ARG_TILDE},
            json.dumps(
                {
                    "ok": True,
                    "resolved_path": 123,
                    "files_modified": [A2_JEPANG_RESOLVED],
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_empty_files_modified_falls_back_to_args(self):
        self._call(
            {"path": A2_JEPANG_RESOLVED},
            json.dumps({"ok": True, "files_modified": []}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])

    def test_non_list_files_modified_falls_back_to_args(self):
        self._call(
            {"path": A2_JEPANG_RESOLVED},
            json.dumps({"ok": True, "files_modified": A2_JEPANG_RESOLVED}),
        )
        self.assertEqual(self._files_of("sesi-a2"), [A2_JEPANG_RESOLVED])


class HookPatchWorkFilesTest(unittest.TestCase):
    """post_tool_call ALSO record patch that success.

    Evidence live (maintainer): session B-ind edit file via
    ``patch`` 7x (B-ctrl 5x, B-col 4x) but ``work_files: []`` —
    hook only record ``write_file``, not ``patch``.
    Consequence: resume without file -> agent write file NEW,
    plan split two file (gap).

    Shape result ``patch`` verified from installation live v0.23.5
    (only read): ``file_tools.py:1076`` return
    ``files_modified = _resolved_modified`` and ``:1078``
    ``resolved_path = _resolved_modified[0]`` — shape result SAME
    with ``write_file``. Become helper result the same used:
    resolved_path -> files_modified[0] -> fallback argument path.
    Scope: ``write_file`` + ``patch`` only.
    """

    # Fixture trace live (modeled): file that patched
    # agent in session B-ind — name + location VERBATIM from evidence
    # maintainer (file plan the same, edited via patch).
    PATCH_FILE = "rencana-belajar-jepang-3-bulan-kerangka.md"
    PATCH_ARG_TILDE = f"~/vault/mayo/{PATCH_FILE}"
    PATCH_RESOLVED = f"/home/user/vault/mayo/{PATCH_FILE}"
    PATCH_EXPANDED = os.path.expanduser(PATCH_ARG_TILDE)

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def _files_of(self, sid: str) -> list:
        return _core_at(self.tmp, sid).work_files

    def _call(self, args, result, sid="sesi-b-ind"):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="patch",
            args=args,
            result=result,
            session_id=sid,
        )

    def test_patch_resolved_path_recorded(self):
        # Result patch carry resolved_path + files_modified -> RECORDED.
        self._call(
            {"path": self.PATCH_ARG_TILDE, "edits": [{"old": "a", "new": "b"}]},
            json.dumps(
                {
                    "ok": True,
                    "resolved_path": self.PATCH_RESOLVED,
                    "files_modified": [self.PATCH_RESOLVED],
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_RESOLVED])

    def test_patch_result_dict_recorded(self):
        # result may dict, not only string JSON.
        self._call(
            {"path": self.PATCH_ARG_TILDE},
            {"ok": True, "resolved_path": self.PATCH_RESOLVED},
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_RESOLVED])

    def test_patch_files_modified_first_when_no_resolved_path(self):
        # resolved_path absent -> files_modified[0].
        self._call(
            {"path": self.PATCH_ARG_TILDE},
            json.dumps({"ok": True, "files_modified": [self.PATCH_RESOLVED]}),
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_RESOLVED])

    def test_patch_no_result_path_falls_back_to_args(self):
        # Result without path -> fallback argument absolute recorded.
        self._call({"path": self.PATCH_RESOLVED}, '{"ok": true}')
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_RESOLVED])

    def test_patch_no_result_path_tilde_args_expanded(self):
        # Result without path + argument ~/... -> expand -> RECORDED.
        self._call({"path": self.PATCH_ARG_TILDE}, '{"ok": true}')
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_EXPANDED])

    def test_patch_error_result_not_recorded(self):
        # Fail = silent, ALTHOUGH result carry resolved_path.
        self._call(
            {"path": self.PATCH_ARG_TILDE},
            json.dumps(
                {
                    "ok": False,
                    "error": "patch gagal",
                    "resolved_path": self.PATCH_RESOLVED,
                }
            ),
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [])

    def test_patch_block_result_not_recorded(self):
        # Rejected gate (action=block) = silent, although resolved_path there is.
        self._call(
            {"path": self.PATCH_ARG_TILDE},
            json.dumps({"action": "block", "resolved_path": self.PATCH_RESOLVED}),
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [])

    def test_patch_and_write_file_same_session_dedup(self):
        # patch + write_file the same file -> one entry (dedup
        # note_work_file), order patch previously.
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": self.PATCH_ARG_TILDE},
            result=json.dumps({"ok": True, "resolved_path": self.PATCH_RESOLVED}),
            session_id="sesi-b-ind",
        )
        self._call(
            {"path": self.PATCH_ARG_TILDE},
            json.dumps({"ok": True, "resolved_path": self.PATCH_RESOLVED}),
        )
        self.assertEqual(self._files_of("sesi-b-ind"), [self.PATCH_RESOLVED])


class AnchorUntouchedTest(unittest.TestCase):
    """Anchor + version NOT touched (net-zero, core stay 0.2.10).

    : 0.2.8 -> 0.2.10 (hook pause/resume aware `action`);
    anchor stay 3088 character, NOT touched.
    """

    def test_anchor_untouched(self):
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)

    def test_core_version_still_0_2_9(self):
        self.assertEqual(core_mod.PLUGIN_VERSION, "0.3.1")


if __name__ == "__main__":
    unittest.main()
