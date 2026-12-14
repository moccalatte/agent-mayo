"""Unit test — mayo-observe: unified suffix normalisation
(mayo_text) + the T- residual directive (two conflicting versions).

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v
The state.db fixture mirrors (a stale Mon/Thu session vs a Tue/Fri
correction session) + one NEWER correction session (Wed/Sat 21.00)
for the T- residual test: the injection must carry all three
versions + the conflict/uncertainty directive.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-fix410-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import session_inject as inj_mod  # noqa: E402
from mayo_observe import mayo_text as text_mod  # noqa: E402

TS4 = "kemarin kita ngobrolin apa soal jadwal les?"
L10 = (
    "Kemarin kita bahas jadwal les, dan tolong kerjakan ringkasannya jadi catatan rapi"
)


def _make_state_db(path: Path, *, with_newer: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL,"
        " title TEXT, started_at REAL, model TEXT, message_count INTEGER DEFAULT 0)"
    )
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT,"
        " tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,"
        " timestamp REAL NOT NULL)"
    )
    now = 1796192000.0  #
    sessions = [
        ("s-old", "oneshot", "Jadwal les awal", now - 7200, "model-x", 2),
        ("s-new", "oneshot", "Ralat jadwal les", now - 1800, "model-x", 2),
    ]
    msgs = [
        (
            "s-old",
            "user",
            "jadwal les bahasa Inggris Senin dan Kamis pukul 19.00",
            now - 7200,
        ),
        (
            "s-old",
            "assistant",
            "oke, jadwal les Senin dan Kamis 19.00 dicatat.",
            now - 7100,
        ),
        (
            "s-new",
            "user",
            "Ralat jadwal les: sekarang Selasa dan Jumat pukul 20.00",
            now - 1800,
        ),
        (
            "s-new",
            "assistant",
            "jadwal les diperbarui di jadwal-les.md: Selasa dan Jumat 20.00.",
            now - 1700,
        ),
    ]
    if with_newer:
        sessions.append(
            ("s-newer", "oneshot", "Ralat jadwal les lagi", now - 300, "model-x", 2)
        )
        msgs += [
            (
                "s-newer",
                "user",
                "Ralat lagi soal jadwal les: mulai minggu depan "
                "jadwalku berubah jadi Rabu dan Sabtu pukul 21.00.",
                now - 300,
            ),
            (
                "s-newer",
                "assistant",
                "dicatat, jadwal les Rabu dan Sabtu 21.00.",
                now - 290,
            ),
        ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?)", sessions)
    con.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
        msgs,
    )
    con.execute(
        "CREATE VIRTUAL TABLE messages_fts USING fts5(content, tool_name, tool_calls)"
    )
    for mid, content in con.execute("SELECT id, content FROM messages").fetchall():
        con.execute(
            "INSERT INTO messages_fts (rowid, content, tool_name, tool_calls)"
            " VALUES (?, ?, '', '')",
            (mid, content),
        )
    con.commit()
    con.close()


class UnificationTest(unittest.TestCase):
    def test_session_inject_uses_shared_module(self):
        self.assertIs(inj_mod.normalize_token, text_mod.normalize_token)

    def test_normalize_cases_still_pass(self):
        cases = {
            "belajarku": "belajar",
            "targetnya": "target",
            "preferensiku": "preferensi",
            "ingetin": "ingat",
            "mutusin": "putus",
            "ngobrolin": "ngobrol",
            "kerjakan": "kerja",
            "ringkasannya": "ringkasan",
            "jadwalmu": "jadwal",
            "ingatkan": "ingat",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(inj_mod.normalize_token(raw), want)

    def test_no_local_copies_left(self):
        self.assertFalse(hasattr(inj_mod, "_COLLOQUIAL_STEMS"))
        self.assertFalse(hasattr(inj_mod, "_EN_TO_ID"))
        self.assertFalse(hasattr(inj_mod, "_STRIP_RE"))

    def test_en_bridge_variants_expanded(self):
        # the same EN->ID bridge session search uses.
        self.assertIn("kucing", inj_mod.token_variants("cat", "cat"))
        self.assertIn("warna", inj_mod.token_variants("colour", "colour"))
        self.assertIn("warna", inj_mod.token_variants("color", "color"))
        self.assertIn("sepeda", inj_mod.token_variants("bike", "bike"))
        self.assertIn("jadwal", inj_mod.token_variants("schedule", "schedule"))
        self.assertIn("les", inj_mod.token_variants("lesson", "lesson"))

    def test_l10_tokens_unchanged(self):
        self.assertEqual(
            inj_mod.query_tokens(L10),
            ["jadwal", "les", "kerja", "ringkasan", "catatan", "rapi"],
        )


class TS4ResidualTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-fix410-"))
        self.db = self.tmp / "state.db"
        _make_state_db(self.db, with_newer=True)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_directive_has_conflict_clause(self):
        self.assertIn("TWO CONFLICTING VERSIONS", inj_mod._DIRECTIVE)
        self.assertIn("not sure which applies", inj_mod._DIRECTIVE)
        self.assertIn("do NOT answer with only one version", inj_mod._DIRECTIVE)

    def test_ts4_injects_all_three_versions(self):
        text, results = inj_mod.build_session_context(self.db, TS4)
        self.assertIsNotNone(text)
        sids = [r["session_id"] for r in results]
        self.assertEqual(sids[0], "s-newer")  # newest first
        self.assertIn("s-new", sids)
        self.assertIn("s-old", sids)
        for frag in (
            "Rabu dan Sabtu 21.00",
            "Selasa dan Jumat 20.00",
            "Senin dan Kamis 19.00",
        ):
            with self.subTest(frag=frag):
                self.assertIn(frag, text)
        self.assertIn("TWO CONFLICTING VERSIONS", text)

    def test_ts4_without_newer_still_correct(self):
        db2 = self.tmp / "state2.db"
        _make_state_db(db2, with_newer=False)
        text, results = inj_mod.build_session_context(db2, TS4)
        self.assertIsNotNone(text)
        self.assertEqual(results[0]["session_id"], "s-new")
        self.assertIn("Selasa dan Jumat 20.00", text)
        self.assertIn("Senin dan Kamis 19.00", text)


if __name__ == "__main__":
    unittest.main()
