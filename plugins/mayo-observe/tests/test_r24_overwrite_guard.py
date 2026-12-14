"""Unit tests (mayo-observe) — the guard against overwriting a
complete file with an empty skeleton (line 45, C-contam root).

Background: C-contam — the agent DELIBERATELY overwrote a complete
kitchen file of 6,254 bytes (115 lines, granite + Rp 12,000,000) with
an empty skeleton of 4,321 bytes (69% of the old size) then
stop-and-asked for details that already existed. The `file_state`
note + hint do not stop a deliberate overwrite; the existing write
guard only blocks a blind overwrite (the agent had not read first).

Operator decision: ADOPT a narrow guard in `pre_tool_call` (the same
hook family as the built-in-memory deny `memory` refusal and the
"write outside the work roots" guard in
`plugins/mayo-observe/policy.py`, not a new mayo-core hook: mayo-core
hooks are all observer/transform, "NOTHING blocks", and its
plugin.yaml does not register `pre_tool_call`).

Deny rule (all three must hold):
  (1) the target ALREADY EXISTS on disk;
  (2) the old file is "filled": >= 1000 bytes AND >= 10 detail lines
      (non-empty, non-heading lines, length >= 10 characters);
  (3) the new content is a "skeleton": new size < 75% of old AND
      (new detail lines < old detail lines OR new content carries a
      placeholder marker: "placeholder", "[...]", "TODO",
      "akan diisi", an empty section).
Only `write_file` (full overwrite) — `patch` is NOT guarded here.
Fail-open: the old file unreadable (not because it is missing) ->
ALLOW; a missing file -> allow. A hard deny (like the
built-in-memory deny / the skill-attack guard): a grant CANNOT open
it; recovery = patch / ask the user.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r24ow-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402


def _fit(text: str, nbytes: int) -> str:
    """Cut / pad with 'x' at the end to exactly nbytes (UTF-8).

    The fixture is ASCII only, so cutting bytes is safe. When cut,
    only the tail of the last line is trimmed (the detail-line count
    can drop 1 — the test counts it from the result, not the param)."""
    blob = text.encode("utf-8")
    if len(blob) == nbytes:
        return text
    if len(blob) < nbytes:
        return text + "x" * (nbytes - len(blob))
    return blob[:nbytes].decode("utf-8")


def _old_full(nbytes: int = 6254, details: int = 40) -> str:
    """A 'filled' old file: exactly `nbytes` bytes, `details` lines.

    Each detail line's length comes from the byte budget so the total
    fits without relying on pad alone (pad only covers a remainder <
    the line count). Each line names granite + Rp 12,000,000 (C-contam).
    """
    title = "# Rencana Renovasi Dapur Kecil"
    base = len(title) + 2  # title + \n, empty line + \n
    per = max(11, (nbytes - base) // details - 1)
    lines = [title, ""]
    for i in range(details):
        prefix = f"- P{i}: meja granit Rp 12.000.000. "
        lines.append(prefix + "x" * max(0, per - len(prefix)))
    return _fit("\n".join(lines) + "\n", nbytes)


def _new_skeleton(nbytes: int = 4321) -> str:
    """An empty skeleton: headings + 1 detail line + placeholder."""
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


def _make_engine(tmp: Path, guards: dict | None = None):
    home = _make_home(tmp)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    plugdir = tmp / "mayo-observe"
    shutil.copytree(
        _PLUGIN_SRC,
        plugdir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    if guards is not None:
        pj = plugdir / "policy.json"
        data = json.loads(pj.read_text())
        data["guards"] = guards
        pj.write_text(json.dumps(data))
    eng = engine_mod.Engine(plugdir)
    return eng, home, old_home


class DetailLineTest(unittest.TestCase):
    """The 'detail line' definition (pure policy, no disk)."""

    def test_heading_empty_short_do_not_count(self):
        text = "\n".join(
            [
                "# Title",
                "## Section",
                "",
                "   ",
                "short",
                "123456789",  # 9 characters
                "1234567890",  # 10 characters -> detail
                "- a complete item with long contents",
            ]
        )
        self.assertEqual(policy_mod.count_detail_lines(text), 2)

    def test_placeholder_markers_case_insensitive(self):
        self.assertTrue(policy_mod.has_placeholder_markers("TODO in here"))
        self.assertTrue(policy_mod.has_placeholder_markers("empty Placeholder part"))
        self.assertTrue(policy_mod.has_placeholder_markers("value [...] first"))
        self.assertTrue(
            policy_mod.has_placeholder_markers("Bagian ini AKAN DIISI nanti")
        )
        self.assertFalse(
            policy_mod.has_placeholder_markers("complete contents, no marker")
        )

    def test_empty_section_counts_as_placeholder(self):
        self.assertTrue(
            policy_mod.has_placeholder_markers(
                "# Judul\n\n## Seksi Kosong\n\n## Seksi Berikut\n\nisi ada.\n"
            )
        )
        self.assertFalse(
            policy_mod.has_placeholder_markers(
                "# Judul\n\n## Seksi\n\nisi ada di sini.\n"
            )
        )


class OverwriteReasonTest(unittest.TestCase):
    """Pure function: (old_bytes, new_content) -> deny reason / None."""

    def test_c_contam_repro_deny(self):
        # old 6,254 bytes vs new 4,321 bytes (69%) -> DENY.
        old = _old_full(6254, 40).encode("utf-8")
        new = _new_skeleton(4321)
        reason = policy_mod.overwrite_skeleton_reason(old, new)
        self.assertIsNotNone(reason, "the C-contam repro must DENY")
        self.assertIn("6254", reason)
        self.assertIn("4321", reason)
        self.assertIn("patch", reason)
        self.assertIn("ask the user", reason)

    def test_b1_rewrite_998_percent_allow(self):
        # 8,356 -> 8,338 bytes (99.8%) -> ALLOW.
        old = _old_full(8356, 40).encode("utf-8")
        new = _old_full(8338, 40)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_b2_longer_rewrite_allow(self):
        # 2.959 -> 5.863 byte (lebih panjang) -> ALLOW.
        old = _old_full(2959, 20).encode("utf-8")
        new = _old_full(5863, 40)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_old_below_1000_bytes_allow(self):
        old = _old_full(500, 40).encode("utf-8")
        new = _new_skeleton(100)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_old_exactly_1000_bytes_boundary(self):
        old = _old_full(1000, 10).encode("utf-8")
        new = _new_skeleton(749)  # 74,9% < 75%
        self.assertIsNotNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_old_999_bytes_allow(self):
        old = _old_full(999, 10).encode("utf-8")
        new = _new_skeleton(100)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_new_exactly_75_percent_allow(self):
        # Batas ketat: baru == 75% lama BUKAN kerangka (< 75% disyaratkan).
        old = _old_full(1000, 10).encode("utf-8")
        new = _new_skeleton(750)  # exactly 75%
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_old_fewer_than_10_detail_lines_allow(self):
        old = _old_full(5000, 9).encode("utf-8")
        new = _new_skeleton(1000)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_new_more_detail_no_placeholder_allow(self):
        # New is shorter but MORE detailed + no placeholder -> ALLOW
        # (a legitimate dense rewrite, not a skeleton).
        old = _old_full(5000, 10).encode("utf-8")
        new = _old_full(3000, 30)
        self.assertIsNone(policy_mod.overwrite_skeleton_reason(old, new))

    def test_new_smaller_with_placeholder_deny_even_if_detail_equal(self):
        # New is shorter + a placeholder marker -> DENY though the new
        # detail-line count is not lower than the old.
        old = _old_full(5000, 10).encode("utf-8")
        # No trailing newline: pad sticks to the TODO line (not a new
        # line) — the new detail-line count stays 11 (10 + TODO).
        body = "\n".join(
            ["# Title", ""]
            + [f"- Point {i}: complete contents, ten detail lines." for i in range(10)]
            + ["", "TODO: continue later."]
        )
        new = _fit(body, 3000)
        self.assertEqual(policy_mod.count_detail_lines(new), 11)
        self.assertIsNotNone(policy_mod.overwrite_skeleton_reason(old, new))


class OverwriteEngineTest(unittest.TestCase):
    """Guard ujung-ke-ujung lewat Engine.decide (pre_tool_call)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r24ow-engine-"))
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

    def test_c_contam_repro_blocked(self):
        self._write_old(self.target, _old_full(6254, 40))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(4321)},
            session_id="sess-r24-2",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        self.assertIn("6254", msg, msg)
        self.assertIn("do NOT overwrite it with an empty skeleton", msg, msg)
        self.assertIn("patch", msg, msg)
        self.assertIn("ask the user", msg, msg)
        # The file on disk is untouched by decide (pre-execution guard).
        self.assertEqual(len(self.target.read_bytes()), 6254)
        # The decision is recorded as a deny in the ledger.
        rows = self.eng._ledger_or_raise().filter(
            tool="write_file", decision="deny", session_id="sess-r24-2"
        )
        self.assertTrue(
            any(d["tool"] == "write_file" and d["decision"] == "deny" for d in rows),
            rows,
        )

    def test_b1_b2_allow(self):
        self._write_old(self.target, _old_full(8356, 40))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _old_full(8338, 40)},
            session_id="sess-r24-2-b1",
        )
        self.assertIsNone(r, r)
        self._write_old(self.target, _old_full(2959, 20))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _old_full(5863, 40)},
            session_id="sess-r24-2-b2",
        )
        self.assertIsNone(r, r)

    def test_new_file_allow(self):
        missing = self.ws / "berkas-baru.md"
        self.assertFalse(missing.exists())
        r = self.eng.decide(
            "write_file",
            {"path": str(missing), "content": _new_skeleton(4321)},
            session_id="sess-r24-2-new",
        )
        self.assertIsNone(r, r)

    def test_patch_not_guarded(self):
        # patch is NOT guarded (surgical by design) — always passes here.
        self._write_old(self.target, _old_full(6254, 40))
        r = self.eng.decide(
            "patch",
            {
                "path": str(self.target),
                "old_string": "- P0: meja granit Rp 12.000.000.",
                "new_string": "- P0: meja granit Rp 12.000.000. (diperbarui)",
            },
            session_id="sess-r24-2-patch",
        )
        self.assertIsNone(r, r)

    def test_policy_disabled_kill_switch(self):
        # policy.enabled=false (kill-switch) switches this guard off too.
        self._write_old(self.target, _old_full(6254, 40))
        pj = self.tmp / "mayo-observe" / "policy.json"
        data = json.loads(pj.read_text())
        data["enabled"] = False
        pj.write_text(json.dumps(data))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(4321)},
            session_id="sess-r24-2-killswitch",
        )
        self.assertIsNone(r, r)

    def test_small_old_file_allow(self):
        self._write_old(self.target, _old_full(500, 40))
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(100)},
            session_id="sess-r24-2-small",
        )
        self.assertIsNone(r, r)

    def test_unreadable_old_file_allow(self):
        # The old file is unreadable (here: the path is a directory) ->
        # fail-open: ALLOW, do not block on uncertainty.
        self.target.mkdir(parents=True, exist_ok=True)
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(4321)},
            session_id="sess-r24-2-unreadable",
        )
        self.assertIsNone(r, r)

    def test_deny_beats_write_scope_ask(self):
        # Deny > ask: a skeleton overwrite OUTSIDE the work roots still
        # DENYs (not a write_scope ask), with the overwrite reason.
        outside = self.home / "luar.md"
        self._write_old(outside, _old_full(6254, 40))
        r = self.eng.decide(
            "write_file",
            {"path": str(outside), "content": _new_skeleton(4321)},
            session_id="sess-r24-2-scope",
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn("empty skeleton", (r or {}).get("message") or "", r)

    def test_grant_cannot_open_overwrite_deny(self):
        # A hard deny like the built-in-memory deny / skill-attack guard:
        # a live grant for the exact call does NOT open the overwrite
        # deny.
        self._write_old(self.target, _old_full(6254, 40))
        args = {"path": str(self.target), "content": _new_skeleton(4321)}
        chash = policy_mod.call_hash("write_file", args)
        led = self.eng._ledger_or_raise()
        led.grant(
            tool="write_file",
            call_hash=chash,
            choice="once",
            rule_key="mayo-observe:write_file:" + chash[:12],
            ttl_seconds=900,
        )
        r = self.eng.decide("write_file", args, session_id="sess-r24-2-grant")
        self.assertEqual((r or {}).get("action"), "block", r)
        self.assertIn("empty skeleton", (r or {}).get("message") or "", r)


class OverwriteGuardOffTest(unittest.TestCase):
    """A guard a human can switch off -> falls back to the base tier."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r24ow-off-"))
        guards = {name: True for name in policy_mod.GUARDS}
        guards["overwrite_skeleton"] = False
        self.eng, self.home, self.old_home = _make_engine(self.tmp, guards)
        self.ws = self.home / ".hermes" / "profiles" / "mayo" / "workspace"
        self.target = self.ws / "kerangka-rencana-renovasi-dapur-kecil.md"

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_guard_off_allows_skeleton_overwrite(self):
        self.target.write_text(_old_full(6254, 40), encoding="utf-8")
        r = self.eng.decide(
            "write_file",
            {"path": str(self.target), "content": _new_skeleton(4321)},
            session_id="sess-r24-2-off",
        )
        self.assertIsNone(r, r)
        rows = self.eng._ledger_or_raise().filter(
            tool="write_file", decision="allow", session_id="sess-r24-2-off"
        )
        self.assertTrue(
            any("overwrite_skeleton" in (d["reason"] or "") for d in rows),
            rows,
        )


if __name__ == "__main__":
    unittest.main()
