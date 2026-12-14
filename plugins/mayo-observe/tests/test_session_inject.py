"""Unit test follow-up T- mayo-observe — the pre_llm_call session hook.

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Tested: the history-question trigger (fires only for past
conversations — not for memory questions, corrections, or present
discussion invites), query-token extraction, injection context
(SESSION: label, directive to observe_session_*, current session
excluded), fail-soft (DB missing/damaged/no results), character cap,
injection log, and the anchor + hook registration in plugin.yaml.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import session_inject as inj_mod  # noqa: E402
import mayo_observe as plugin_mod  # noqa: E402


def _make_state_db(path: Path, *, with_fts: bool = True) -> None:
    """Fixture state.db mini: sessions + messages (+ FTS5 opsional)."""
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
    now = 1796192000.0  # WIB
    sessions = [
        ("s-oneshot", "oneshot", "Jadwal les", now - 3600, "model-x", 3),
        ("s-cron", "cron", "Cron harian", now - 7200, "model-x", 2),
        ("s-other", "oneshot", "Topik lain", now - 1800, "model-x", 2),
        ("s-current", "oneshot", "Sesi saat ini", now - 60, "model-x", 2),
    ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?)", sessions)
    msgs = [
        (
            "s-oneshot",
            "user",
            "Buatkan catatan tentang jadwal les bahasa Inggris saya",
            now - 3600,
        ),
        (
            "s-oneshot",
            "assistant",
            "Catatan jadwal les sudah dibuat, les Selasa dan Jumat.",
            now - 3500,
        ),
        (
            "s-oneshot",
            "user",
            "Ralat jadwal les: sekarang Senin dan Kamis.",
            now - 3400,
        ),
        ("s-cron", "user", "jadwal les cron harian berjalan", now - 7200),
        ("s-other", "user", "resep rendang ayam untuk makan malam", now - 1800),
        ("s-other", "assistant", "rendang ayam butuh santan dan cabai.", now - 1700),
        (
            "s-current",
            "user",
            "jadwal les bahasa Inggris saya dibahas di sini",
            now - 60,
        ),
        (
            "s-current",
            "assistant",
            "ya, jadwal les sudah dicatat di sesi ini.",
            now - 50,
        ),
    ]
    con.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
        msgs,
    )
    if with_fts:
        con.execute(
            (
                "CREATE VIRTUAL TABLE messages_fts USING fts5(content, tool_name, "
                "tool_calls)"
            )
        )
        for mid, content in con.execute("SELECT id, content FROM messages").fetchall():
            con.execute(
                "INSERT INTO messages_fts (rowid, content, tool_name, tool_calls)"
                " VALUES (?, ?, '', '')",
                (mid, content),
            )
    con.commit()
    con.close()


class TriggerTest(unittest.TestCase):
    def test_fires_history_questions(self):
        for msg in (
            "kemarin kita ngobrolin apa soal jadwal les?",
            "tadi kita bahas apa?",
            "apa yang kita bicarakan kemarin soal jadwal les?",
            "kemarin kita diskusi apa?",
            "sesi lalu kita ngomongin apa?",
            "barusan kita ngobrolin apa?",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(inj_mod.is_history_question(msg), msg)

    def test_bahas_forms_fire_but_bahasa_does_not(self):
        # "bahasa" (language) contains "bahas" — must not fire.
        self.assertFalse(
            inj_mod.is_history_question("belajar bahasa Mandarin itu sulit ya?")
        )
        self.assertFalse(
            inj_mod.is_history_question(
                "Aku lagi belajar bahasa apa, dan apa targetku?"
            )
        )
        # Legitimate discussion forms still fire.
        self.assertTrue(inj_mod.is_history_question("kemarin kita membahas jadwal les"))
        self.assertTrue(
            inj_mod.is_history_question("apa yang dibahas kemarin soal jadwal les?")
        )

    def test_does_not_fire_corrections(self):
        self.assertFalse(
            inj_mod.is_history_question("Ralat: targetku 3 bulan, bukan 6 bulan.")
        )
        self.assertFalse(inj_mod.is_history_question("tolong ingat aku suka kopi"))

    def test_does_not_fire_present_discussion(self):
        # A present discussion invite: the verb exists, but no past
        # marker and no "apa" — not a history question.
        self.assertFalse(inj_mod.is_history_question("kita bahas jadwal les"))
        self.assertFalse(inj_mod.is_history_question("jadwal lesku kapan?"))
        self.assertFalse(inj_mod.is_history_question("apa itu jadwal les?"))
        self.assertFalse(inj_mod.is_history_question(""))


class QueryTokensTest(unittest.TestCase):
    def test_strips_trigger_words(self):
        self.assertEqual(
            inj_mod.query_tokens("kemarin kita ngobrolin apa soal jadwal les?"),
            ["jadwal", "les"],
        )

    def test_no_content_words(self):
        self.assertEqual(inj_mod.query_tokens("tadi kita bahas apa?"), [])


class BuildContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-ts4-"))
        self.db = self.tmp / "state.db"
        _make_state_db(self.db)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_injects_session_snippets(self):
        text, results = inj_mod.build_session_context(
            self.db, "kemarin kita ngobrolin apa soal jadwal les?"
        )
        self.assertIsNotNone(text)
        self.assertGreater(len(results), 0)
        self.assertIn("SESSION:", text)
        self.assertIn("observe_session_find", text)
        self.assertIn("observe_session_read", text)
        # A different label from the recall injection B: snippet lines
        # use SESSION:, not FACT: (FACT: is mentioned once in the
        # directive as a contrast, not as a claim label).
        head = text.split("[mayo-observe] If")[0]
        self.assertNotIn("FACT:", head)
        # The lesson-schedule snippet is in the text.
        self.assertIn("jadwal les", text.lower())

    def test_excludes_current_session(self):
        _, results = inj_mod.build_session_context(
            self.db,
            "kemarin kita ngobrolin apa soal jadwal les?",
            session_id="s-oneshot",
        )
        sids = [r["session_id"] for r in results]
        self.assertNotIn("s-oneshot", sids)
        self.assertIn("s-cron", sids)

    def test_no_match_returns_none(self):
        text, results = inj_mod.build_session_context(
            self.db, "kemarin kita ngobrolin apa soal topik yang tidak ada?"
        )
        self.assertIsNone(text)
        self.assertEqual(results, [])

    def test_non_history_returns_none(self):
        text, results = inj_mod.build_session_context(
            self.db, "Aku lagi belajar bahasa apa, dan apa targetku?"
        )
        self.assertIsNone(text)
        self.assertEqual(results, [])

    def test_no_content_words_returns_none(self):
        text, results = inj_mod.build_session_context(self.db, "tadi kita bahas apa?")
        self.assertIsNone(text)
        self.assertEqual(results, [])

    def test_missing_db_fail_soft(self):
        text, results = inj_mod.build_session_context(
            self.tmp / "no-such.db", "kemarin kita ngobrolin apa soal jadwal les?"
        )
        self.assertIsNone(text)
        self.assertEqual(results, [])

    def test_corrupt_db_fail_soft(self):
        bad = self.tmp / "rusak.db"
        bad.write_bytes(b"bukan sqlite sama sekali")
        text, results = inj_mod.build_session_context(
            bad, "kemarin kita ngobrolin apa soal jadwal les?"
        )
        self.assertIsNone(text)
        self.assertEqual(results, [])

    def test_no_fts_table_fail_soft_via_like(self):
        db2 = self.tmp / "nofts.db"
        _make_state_db(db2, with_fts=False)
        text, results = inj_mod.build_session_context(
            db2, "kemarin kita ngobrolin apa soal jadwal les?"
        )
        self.assertIsNotNone(text)
        self.assertGreater(len(results), 0)

    def test_cap_keeps_directive_whole(self):
        cap = len(inj_mod._DIRECTIVE) + 200
        text, _ = inj_mod.build_session_context(
            self.db, "kemarin kita ngobrolin apa soal jadwal les?", max_chars=cap
        )
        self.assertIsNotNone(text)
        self.assertLessEqual(len(text), cap)
        self.assertTrue(text.endswith(inj_mod._DIRECTIVE))


class LogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-ts4-log-"))
        self.log = self.tmp / "session-inject.log"

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_appends_line(self):
        inj_mod.log_injection(
            self.log,
            "kemarin kita ngobrolin apa soal jadwal les?",
            [{"session_id": "s-oneshot"}, {"session_id": "s-cron"}],
        )
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("n=2", lines[0])
        self.assertIn("s-oneshot", lines[0])

    def test_huge_log_stops_appending(self):
        self.log.write_bytes(b"x" * (inj_mod._LOG_MAX_BYTES + 1))
        inj_mod.log_injection(
            self.log, "kemarin kita bahas apa?", [{"session_id": "s-oneshot"}]
        )
        self.assertEqual(self.log.stat().st_size, inj_mod._LOG_MAX_BYTES + 1)


class AnchorTest(unittest.TestCase):
    def test_observe_anchor_disambiguates(self):
        anchor = plugin_mod._OBSERVE_ANCHOR
        self.assertIn("observe_session_find", anchor)
        self.assertIn("memory_recall", anchor)
        self.assertIn("conversation history", anchor)

    def test_plugin_yaml_registers_pre_llm_call(self):
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn("pre_llm_call", text)
        from mayo_observe.engine import PLUGIN_VERSION

        self.assertIn(f'"{PLUGIN_VERSION}"', text)


if __name__ == "__main__":
    unittest.main()
