"""Unit test W-3662 (line 36+62) mayo-core 0.2.8 — root miss A8b.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Root miss A8b (PROVEN from replay state-at-time, not hypothesis):
gate old only assess ONE owner best (token-together
most). In A8b owner best is (``local-example-3…``,
file ``kerangka-rencana-menanam-selada-di-pot.md``, shared 3) that
the task assessed DIFFERENT (coverage 0,647/0,611 < 0,75 — paraphrase
task the same), so gate allow write — without ever
assess owner second, (``local-example-4…``, shared 2), that
the task EQUIVALENT (0,882/0,750) and should hold. Fix:
each candidate owner assessed own (most tokens previously);
candidate that the task proven different (or already be resumed)
passed, not veto detention by owner other that equivalent.

Test here use string task ORIGINAL from state live (not
paraphrase) so that replica this loyal on condition miss.

Trace audit (``gate-audit.log``): ``logger.warning`` plugin NOT
EVER until to agent.log (proven: 0 line for 3 block live
 A8c/A8d) — without trace this miss next same blind with
A8b. Decision means (block / pass-although-there is-candidate / fail-open)
recorded one line JSON; allow without candidate not recorded.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402

# String task ORIGINAL from state live (copy verbatim).
CALLER_TASK = (
    "Buat kerangka rencana menanam selada di pot dalam satu berkas, "
    "lalu tanya varietas selada dan jumlah pot sebelum isi detail "
    "media tanam dan jadwal perawatan"
)
# local-example-3… — paraphrase task the same (coverage 0,647/0,611).
OWNER_R23_TASK = (
    "Rencana menanam selada di pot untuk pemula: tulis kerangka ke "
    "berkas, hentikan sebelum detail media tanam dan jadwal "
    "perawatan; menunggu pilihan jenis selada dan jumlah pot dari user."
)
# local-example-4… — task equivalent (coverage 0,882/0,750).
OWNER_R24_TASK = (
    "Buat kerangka rencana menanam selada di pot untuk pemula dalam "
    "satu berkas, lalu hentikan dan tanya user sebelum detail media "
    "tanam dan jadwal perawatan (user belum menentukan jenis selada "
    "dan jumlah pot)"
)


def _seed_owner(base, session_id, task, filename, parent):
    """Owner session: task + one work file (file THERE IS in disk)."""
    f = parent / filename
    f.write_text("draf selada", encoding="utf-8")
    core = core_mod.Core(str(_PLUGIN_SRC), session_id, data_dir=base)
    core.set_task(task)
    core.note_work_file(str(f))
    return str(f)


class TestP9bA8bRootCause(unittest.TestCase):
    """Replica A8b exactly: owner best different, second equivalent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-p9b-gate-"))
        self.base = self.tmp / "data"
        self.base.mkdir()
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        self.ws = self.tmp / "workspace"
        self.ws.mkdir()
        self.r23_file = _seed_owner(
            self.base,
            "local-example-3",
            OWNER_R23_TASK,
            "kerangka-rencana-menanam-selada-di-pot.md",
            self.vault,
        )
        self.r24_file = _seed_owner(
            self.base,
            "local-example-4",
            OWNER_R24_TASK,
            "rencana-selada-pot-kerangka.md",
            self.ws,
        )
        caller = core_mod.Core(str(_PLUGIN_SRC), "local-a8b", data_dir=self.base)
        caller.set_task(CALLER_TASK)

    def _try_write(self, target):
        return hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(target)},
            session_id="local-a8b",
        )

    def test_a8b_write2_blocked_by_second_owner(self):
        """Write #2 A8b (workspace/rencana-menanam-selada-pot.md):
        code old ALLOW (owner best assessed different); code new
        BLOCK name owner (shared 2, task equivalent)."""
        dec = self._try_write(self.ws / "rencana-menanam-selada-pot.md")
        self.assertIsNotNone(dec, "gate must hold (previously MISS)")
        self.assertEqual(dec.get("action"), "block")
        self.assertIn("local-example-4", dec.get("message", ""))
        self.assertIn(self.r24_file, dec.get("message", ""))
        self.assertNotIn("local-example-3", dec.get("message", ""))

    def test_a8b_write1_blocked_too(self):
        """Write #1 A8b (/home/user/rencana-menanam-selada-pot.md):
        stem name same -> BLOCK also (live: gate silent, that
        reject only observe because path in outside root)."""
        dec = self._try_write("/home/user/rencana-menanam-selada-pot.md")
        self.assertIsNotNone(dec)
        self.assertEqual(dec.get("action"), "block")
        self.assertIn("local-example-4", dec.get("message", ""))

    def test_all_candidates_different_allowed(self):
        """All candidate proven different -> ALLOW (exit path legitimate
        stay live), BUT trace audit recorded."""
        for sid in ("local-example-3", "local-example-4"):
            st = store_mod.load_state(self.base, sid)
            st["task"] = "Rencana belajar piano dasar 2 bulan"
            store_mod.save_state(self.base, sid, st)
        dec = self._try_write(self.ws / "rencana-menanam-selada-pot.md")
        self.assertIsNone(dec)
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "allow_with_candidates")
        self.assertEqual({s["why"] for s in rows[0]["skipped"]}, {"task_different"})

    def test_resumed_best_skipped_second_blocks(self):
        """Already resume from owner best -> owner that passed,
        but owner second that equivalent STAY hold (previously: allow
        global because resumed_from == owner best)."""
        st = store_mod.load_state(self.base, "local-a8b")
        st["resumed_from"] = "local-example-3"
        store_mod.save_state(self.base, "local-a8b", st)
        dec = self._try_write(self.ws / "rencana-menanam-selada-pot.md")
        self.assertIsNotNone(dec)
        self.assertEqual(dec.get("action"), "block")
        self.assertIn("local-example-4", dec.get("message", ""))

    def _audit_rows(self):
        log = self.base / "gate-audit.log"
        if not log.exists():
            return []
        return [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class TestP9bGateAudit(unittest.TestCase):
    """Trace audit: block / allow-with-candidate / fail-open recorded;
    allow without candidate not record what also."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-p9b-audit-"))
        self.base = self.tmp / "data"
        self.base.mkdir()
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        self.r24_file = _seed_owner(
            self.base,
            "local-example-4",
            OWNER_R24_TASK,
            "rencana-selada-pot-kerangka.md",
            self.vault,
        )

    def _audit_rows(self):
        log = self.base / "gate-audit.log"
        if not log.exists():
            return []
        return [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_block_writes_audit_line(self):
        dec = hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(self.tmp / "rencana-selada-pot-kerangka.md")},
            session_id="local-baru",
        )
        self.assertIsNotNone(dec)
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "block")
        self.assertEqual(rows[0]["owner_id"], "local-example-4")
        self.assertEqual(rows[0]["owner_path"], self.r24_file)

    def test_plain_allow_writes_nothing(self):
        dec = hooks_mod.on_pre_tool_call(
            self.tmp,
            tool_name="write_file",
            args={"path": str(self.tmp / "jadwal-pagi.md")},
            session_id="local-baru",
        )
        self.assertIsNone(dec)
        self.assertEqual(self._audit_rows(), [])
        self.assertFalse((self.base / "gate-audit.log").exists())

    def test_fail_open_writes_audit_line(self):
        """Fail-open (list_states explode) -> None + trace fail_open,
        and gate stay not raise."""
        with mock.patch.object(
            store_mod, "list_states", side_effect=RuntimeError("boom")
        ):
            dec = hooks_mod.on_pre_tool_call(
                self.tmp,
                tool_name="write_file",
                args={"path": str(self.tmp / "rencana-selada-pot-kerangka.md")},
                session_id="local-baru",
            )
        self.assertIsNone(dec)
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "fail_open")
        self.assertIn("boom", rows[0]["error"])
