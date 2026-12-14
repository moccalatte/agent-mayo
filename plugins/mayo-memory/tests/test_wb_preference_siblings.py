"""Unit tests — plural preferences (siblings).

Root cause: a coffee claim SUPERSEDED a tea claim — same subject
key, different drinks. Two different preferences could not live
together under the old model (one key = one changing value), even
though the user can like both.

Design decision: the `preference` scope is PLURAL — an assert with
a different object ADDS a sibling (both live), not a supersede.
The (scope, subject, relation) key does NOT change (no ckey/index
migration; other claims untouched — neither is a preference).
Retracting one preference still goes through an explicit
memory_supersede on its id (reason + evidence + destructive
guard). Restoring a wrongly superseded claim (the tea) is
available via store.restore() + the CLI `restore --apply`
(human-only, dry-run default).

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-memory-test-wb18-"))
_PKG = _TMP / "mayo_memory"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_memory import store as store_mod  # noqa: E402

TEA = "teh melati daripada teh hijau"
COFFEE = "kopi tubruk daripada kopi saring"


def _remember(st, obj, scope="preference"):
    return st.remember(
        "saya (user)",
        "lebih suka",
        obj,
        scope=scope,
        source="user",
        evidence="kutipan pesan user",
        origin="user",
    )


class PreferenceSiblingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mm-wb18-"))
        self.vault = self.tmp / "vault"
        self.st = store_mod.Store(vault=self.vault, db_path=self.tmp / "mayo-memory.db")

    def tearDown(self):
        self.st.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _live_ids(self):
        rows = self.st._db.execute(
            "SELECT id FROM claims WHERE status IN ('draft','confirmed')"
        ).fetchall()
        return {r[0] for r in rows}

    def test_tea_coffee_repro_both_live(self):
        # Repro: tea first, then coffee -> BOTH live.
        r1 = _remember(self.st, TEA)
        self.assertEqual(r1["decision"], "ADD", r1)
        r2 = _remember(self.st, COFFEE)
        self.assertEqual(r2["decision"], "ADD", r2)
        self.assertEqual(
            r2.get("reason"), "preference: sibling added, both preferences live"
        )
        self.assertEqual(r2.get("sibling_of"), r1["id"])
        self.assertNotEqual(r2["id"], r1["id"])
        live = self._live_ids()
        self.assertIn(r1["id"], live)
        self.assertIn(r2["id"], live)
        # Recall returns both.
        found = {c["id"] for c in self.st.recall("lebih suka kopi teh")}
        self.assertIn(r1["id"], found, found)
        self.assertIn(r2["id"], found, found)

    def test_identical_restatement_noop_no_duplicate(self):
        r1 = _remember(self.st, TEA)
        r2 = _remember(self.st, TEA)
        self.assertEqual(r2["decision"], "NOOP", r2)
        self.assertEqual(r2["id"], r1["id"])
        self.assertEqual(len(self._live_ids()), 1)

    def test_semantic_still_supersedes(self):
        # Control: the semantic scope is NOT plural — world changed.
        a = self.st.remember(
            "pengguna",
            "tinggal di",
            "Bandung",
            scope="semantic",
            source="user",
            evidence="pesan user",
            origin="user",
        )
        b = self.st.remember(
            "pengguna",
            "tinggal di",
            "Jakarta",
            scope="semantic",
            source="user",
            evidence="pesan user",
            origin="user",
        )
        self.assertEqual(b["decision"], "SUPERSEDE", b)
        live = self._live_ids()
        self.assertIn(b["id"], live)
        self.assertNotIn(a["id"], live)

    def test_explicit_supersede_retracts_one_sibling(self):
        r1 = _remember(self.st, TEA)
        r2 = _remember(self.st, COFFEE)
        out = self.st.supersede(
            r1["id"],
            "tidak suka teh lagi",
            reason="user said they no longer like tea",
            evidence="pesan user",
            source="user",
            origin="user",
        )
        self.assertEqual(out["decision"], "SUPERSEDE", out)
        live = self._live_ids()
        self.assertNotIn(r1["id"], live)
        self.assertIn(r2["id"], live)

    def test_revise_with_siblings_needs_id(self):
        r1 = _remember(self.st, TEA)
        _remember(self.st, COFFEE)
        with self.assertRaises(store_mod.MemoryError):
            self.st.remember(
                "saya (user)",
                "lebih suka",
                "teh melati",
                scope="preference",
                source="user",
                evidence="pesan user",
                origin="user",
                verb="revise",
            )
        # Revise via store.revise (explicit id) still works.
        out = self.st.revise(
            r1["id"],
            "teh melati (favorit pagi)",
            reason="clearer wording",
        )
        self.assertEqual(out["decision"], "REVISE", out)
        self.assertEqual(out["id"], r1["id"])
        self.assertEqual(len(self._live_ids()), 2)

    def test_restore_superseded_tea(self):
        # Old state (pre-fix): coffee explicitly superseded tea;
        # restore brings the tea back to life as a sibling.
        r1 = _remember(self.st, TEA)
        out = self.st.supersede(
            r1["id"],
            COFFEE,
            reason="world changed (assert)",
            evidence="pesan user",
            source="user",
            origin="user",
        )
        self.assertEqual(out["decision"], "SUPERSEDE", out)
        self.assertNotIn(r1["id"], self._live_ids())
        res = self.st.restore(
            r1["id"], reason="tea and coffee are different preferences"
        )
        self.assertEqual(res["decision"], "RESTORE", res)
        self.assertEqual(res["status"], "draft")
        live = self._live_ids()
        self.assertIn(r1["id"], live)
        self.assertIn(out["id"], live)
        # The tea file is back in claims/ (not archive/).
        self.assertTrue(
            str(res["path"]).endswith("claims/preference/saya-user--lebih-suka.md")
        )

    def test_restore_rejects_live_and_deprecated(self):
        r1 = _remember(self.st, TEA)
        res = self.st.restore(r1["id"], reason="already live")
        self.assertEqual(res["decision"], "NOOP", res)
        with self.assertRaises(store_mod.MemoryError):
            self.st.restore("preference/tidak-ada", reason="x")

    def test_dedupe_reports_siblings_not_conflicts(self):
        _remember(self.st, TEA)
        _remember(self.st, COFFEE)
        out = self.st.dedupe_duplicates(dry_run=True)
        self.assertEqual(out["conflicts"], [], out)
        self.assertEqual(len(out["siblings"]), 1, out)
        self.assertEqual(out["deduplicated"], [], out)


if __name__ == "__main__":
    unittest.main()
