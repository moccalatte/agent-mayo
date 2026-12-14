"""Unit tests — skeleton-overwrite guard holes.

 catches DIRECT `write_file` with the C-contam repro (6,254 ->
4,321 bytes). This test proves TWO other write paths that escaped
the old guard:

  (A) a `tool_call` batch wrapping write_file/patch (array form) —
      the old guard only checked tool_name == "write_file";
  (B) a `patch` replacing the ENTIRE contents of a complete file with
      a skeleton — the old guard said "patch is NOT guarded (surgical
      by design)", though a full-replace patch = the same overwrite.

Small surgical patches still pass (surgical by design — only a patch
whose end result is a skeleton is refused). The V4A patch shape (the
`patch` argument as a blob) is NOT computed — the caller fails open
for that shape (a recorded residual).

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-wb-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402


def _fit(text: str, nbytes: int) -> str:
    blob = text.encode("utf-8")
    if len(blob) == nbytes:
        return text
    if len(blob) < nbytes:
        return text + "x" * (nbytes - len(blob))
    return blob[:nbytes].decode("utf-8")


def _old_full(nbytes: int = 6254, details: int = 40) -> str:
    title = "# Rencana Renovasi Dapur Kecil"
    base = len(title) + 2
    per = max(11, (nbytes - base) // details - 1)
    lines = [title, ""]
    for i in range(details):
        prefix = f"- P{i}: meja granit Rp 12.000.000. "
        lines.append(prefix + "x" * max(0, per - len(prefix)))
    return _fit("\n".join(lines) + "\n", nbytes)


def _new_skeleton(nbytes: int = 4321) -> str:
    lines = [
        "# Rencana Renovasi Dapur Kecil",
        "",
        "## Ringkasan",
        "",
        "TODO: akan diisi sesudah survei.",
        "",
        "## Anggaran",
        "",
        "[...]",
        "",
    ]
    return _fit("\n".join(lines) + "\n", nbytes)


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


def _make_engine(tmp: Path):
    home = _make_home(tmp)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    plugdir = tmp / "mayo-observe"
    shutil.copytree(
        _PLUGIN_SRC,
        plugdir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    eng = engine_mod.Engine(plugdir)
    return eng, home, old_home


class PatchReasonTest(unittest.TestCase):
    """Fungsi murni: (old_bytes, old_string, new_string) -> alasan / None."""

    def test_full_replace_to_skeleton_deny(self):
        old = _old_full(6254, 40)
        reason = policy_mod.patch_overwrite_reason(
            old.encode("utf-8"), old, _new_skeleton(4321)
        )
        self.assertIsNotNone(reason, "full-replace patch must DENY")
        self.assertIn("6254", reason)
        self.assertIn("4321", reason)
        self.assertIn("This patch replaces complete contents", reason)

    def test_surgical_patch_allow(self):
        old = _old_full(6254, 40)
        old_line = "- P0: meja granit Rp 12.000.000. "
        self.assertIn(old_line, old)
        reason = policy_mod.patch_overwrite_reason(
            old.encode("utf-8"),
            old_line,
            "- P0: meja granit Rp 12.000.000. (diperbarui)",
        )
        self.assertIsNone(reason)

    def test_old_string_absent_allow(self):
        old = _old_full(6254, 40)
        reason = policy_mod.patch_overwrite_reason(
            old.encode("utf-8"),
            "- a line that is not in the file.",
            _new_skeleton(4321),
        )
        self.assertIsNone(reason)

    def test_replace_all_full_deny(self):
        old = _old_full(6254, 40)
        reason = policy_mod.patch_overwrite_reason(
            old.encode("utf-8"), old, _new_skeleton(4321), replace_all=True
        )
        self.assertIsNotNone(reason)

    def test_same_content_allow(self):
        old = _old_full(6254, 40)
        reason = policy_mod.patch_overwrite_reason(
            old.encode("utf-8"),
            "- P0: meja granit Rp 12.000.000. ",
            "- P0: meja granit Rp 12.000.000. ",
        )
        self.assertIsNone(reason)

    def test_non_string_args_allow(self):
        old = _old_full(6254, 40).encode("utf-8")
        self.assertIsNone(policy_mod.patch_overwrite_reason(old, None, "x"))
        self.assertIsNone(policy_mod.patch_overwrite_reason(old, "x", None))
        self.assertIsNone(policy_mod.patch_overwrite_reason(old, "", "x"))


class OverwriteHolesEngineTest(unittest.TestCase):
    """Guard ujung-ke-ujung lewat Engine.decide (pre_tool_call)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-wb-engine-"))
        self.eng, self.home, self.old_home = _make_engine(self.tmp)
        self.ws = self.home / ".hermes" / "profiles" / "mayo" / "workspace"
        self.target = self.ws / "kerangka-rencana-renovasi-dapur-kecil.md"

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_old(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_tool_call_wrapped_write_skeleton_blocked(self):
        # (A) C-contam dibungkus tool_call batch -> tetap DENY.
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "write_file",
                        "arguments": {
                            "path": str(self.target),
                            "content": _new_skeleton(4321),
                        },
                    }
                ]
            },
            session_id="sess-wb-a1",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn("empty skeleton", (r or {}).get("message") or "", r)
        self.assertEqual(len(self.target.read_bytes()), 6254)

    def test_tool_call_second_entry_write_skeleton_blocked(self):
        # (A) a write_file entry that is NOT first is still checked.
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {"name": "read_file", "arguments": {"path": str(self.target)}},
                    {
                        "name": "write_file",
                        "arguments": {
                            "path": str(self.target),
                            "content": _new_skeleton(4321),
                        },
                    },
                ]
            },
            session_id="sess-wb-a2",
        )
        self.assertEqual((r or {}).get("action"), "block", r)

    def test_tool_call_legit_write_allow(self):
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "write_file",
                        "arguments": {
                            "path": str(self.target),
                            "content": _old_full(6300, 40),
                        },
                    }
                ]
            },
            session_id="sess-wb-a3",
        )
        self.assertIsNone(r, r)

    def test_tool_call_without_write_allow(self):
        r = self.eng.decide(
            "tool_call",
            {"calls": [{"name": "read_file", "arguments": {"path": str(self.target)}}]},
            session_id="sess-wb-a4",
        )
        self.assertIsNone(r, r)

    def test_patch_full_replace_blocked(self):
        # (B) patch old_string = seluruh isi lama -> kerangka -> DENY.
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "patch",
            {
                "path": str(self.target),
                "old_string": old,
                "new_string": _new_skeleton(4321),
            },
            session_id="sess-wb-b1",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn(
            "This patch replaces complete contents with a skeleton",
            (r or {}).get("message") or "",
            r,
        )
        self.assertEqual(len(self.target.read_bytes()), 6254)

    def test_patch_surgical_allow(self):
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "patch",
            {
                "path": str(self.target),
                "old_string": "- P0: meja granit Rp 12.000.000. ",
                "new_string": "- P0: meja granit Rp 12.000.000. (diperbarui)",
            },
            session_id="sess-wb-b2",
        )
        self.assertIsNone(r, r)

    def test_patch_old_string_absent_allow(self):
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "patch",
            {
                "path": str(self.target),
                "old_string": "- a line that is not in the file.",
                "new_string": _new_skeleton(4321),
            },
            session_id="sess-wb-b3",
        )
        self.assertIsNone(r, r)

    def test_patch_v4a_blob_not_computed(self):
        # The V4A shape (`patch` blob argument) is not computed — a
        # recorded fail-open, not a blind deny.
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "patch",
            {"path": str(self.target), "patch": "Update File: x\n..."},
            session_id="sess-wb-b4",
        )
        self.assertIsNone(r, r)

    def test_tool_call_wrapped_patch_blocked(self):
        # (A)+(B): a full-replace patch inside a tool_call batch -> DENY.
        old = _old_full(6254, 40)
        self._write_old(self.target, old)
        r = self.eng.decide(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "patch",
                        "arguments": {
                            "path": str(self.target),
                            "old_string": old,
                            "new_string": _new_skeleton(4321),
                        },
                    }
                ]
            },
            session_id="sess-wb-ab",
        )
        self.assertEqual((r or {}).get("action"), "block", r)

    def test_direct_write_still_blocked(self):
        # Regresi: jalur langsung tetap DENY.
        self._write_old(self.target, _old_full(6254, 40))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(4321)},
            session_id="sess-wb-reg",
        )
        self.assertEqual((r or {}).get("action"), "block", r)


if __name__ == "__main__":
    unittest.main()
