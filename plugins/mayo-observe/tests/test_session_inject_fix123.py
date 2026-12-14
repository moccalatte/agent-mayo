"""Unit test — mayo-observe: _STRIP_RE, FTS suffixes,
dual-hook, "kemarin" semantics (date grounding), stable T-.

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-fix123-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import session_inject as inj_mod  # noqa: E402
from mayo_observe import search as search_mod  # noqa: E402

L01 = "kemarin kita ngobrolin apa soal target belajarku?"
L10 = (
    "Kemarin kita bahas jadwal les, dan tolong kerjakan ringkasannya jadi catatan rapi"
)
TS4 = "kemarin kita ngobrolin apa soal jadwal les?"


def _make_state_db(path: Path) -> None:
    """Fixture: a stale session (Mon/Thu) vs a correction (Tue/Fri),
    plus a suffixed target session (no "targetku... belajarku"; the
    transcript says "targetku belajar bahasa Cina")."""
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
        ("s-target", "oneshot", "Target belajar", now - 3600, "model-x", 2),
    ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?)", sessions)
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
        (
            "s-target",
            "user",
            "targetku belajar bahasa Cina, target percakapan dasar 3 bulan",
            now - 3600,
        ),
        (
            "s-target",
            "assistant",
            "siap, target belajar bahasa Cina 3 bulan.",
            now - 3500,
        ),
    ]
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


class StripRegressionTest(unittest.TestCase):
    def test_l10_verbatim_no_mangled_tokens(self):
        # The old bug: kerjakan -> rjakan, jadi -> ja.
        toks = inj_mod.query_tokens(L10)
        self.assertNotIn("rjakan", toks)
        self.assertNotIn("ja", toks)
        self.assertEqual(
            toks, ["jadwal", "les", "kerja", "ringkasan", "catatan", "rapi"]
        )

    def test_words_containing_di_ke_intact(self):
        # "dimana" contains "di" up front — it used to truncate to "mana".
        self.assertIn("dimana", inj_mod.query_tokens("dimana jadinya"))
        self.assertEqual(inj_mod.query_tokens("jadi kerjakan di sini"), ["kerja"])

    def test_no_strip_re_left(self):
        self.assertFalse(hasattr(inj_mod, "_STRIP_RE"))


class SuffixNormalisationTest(unittest.TestCase):
    def test_normalize_token(self):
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

    def test_normalize_token_leaves_short_words(self):
        # Short words must not have their suffix mutilated.
        for w in ("main", "ingin", "bukan", "makan", "aku", "akan", "lalu"):
            with self.subTest(w=w):
                self.assertEqual(inj_mod.normalize_token(w), w)

    def test_normalize_idempotent(self):
        for w in ("belajarku", "targetnya", "ingetin", "mutusin"):
            self.assertEqual(
                inj_mod.normalize_token(inj_mod.normalize_token(w)),
                inj_mod.normalize_token(w),
            )

    def test_token_variants_cover_both_forms(self):
        v = inj_mod.token_variants("belajarku", "belajar")
        self.assertIn("belajar", v)
        self.assertIn("belajarku", v)
        v2 = inj_mod.token_variants("mutusin", "putus")
        self.assertIn("putus", v2)
        self.assertIn("mutusin", v2)

    def test_query_tokens_l01(self):
        self.assertEqual(inj_mod.query_tokens(L01), ["target", "belajar"])

    def test_en_bridge_variants(self):
        self.assertIn("les", inj_mod.token_variants("lesson", "lesson"))
        self.assertIn("pelajaran", inj_mod.token_variants("lesson", "lesson"))
        self.assertIn("jadwal", inj_mod.token_variants("schedule", "schedule"))
        self.assertIn("lampu", inj_mod.token_variants("lights", "lights"))

    def test_fts_query_has_or_groups(self):
        q = inj_mod.fts_query(L01)
        groups = q.split(" ")
        self.assertEqual(len(groups), 2)
        for g in groups:
            self.assertIn("|", g)
        self.assertIn("target|targetku", q)
        self.assertIn("belajar|belajarku", q)
        # search._fts_query turns the space-joined groups into AND.
        self.assertIn(" AND ", search_mod._fts_query(q))


class SearchOrGroupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-fix123-"))
        self.db = self.tmp / "state.db"
        _make_state_db(self.db)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fts_or_group_matches_suffixed_transcript(self):
        out = search_mod.find(self.db, "target|targetku belajar|belajarku")
        sids = [r["session_id"] for r in out["results"]]
        self.assertIn("s-target", sids)

    def test_fts_plain_query_unchanged(self):
        out = search_mod.find(self.db, "jadwal les")
        self.assertGreater(len(out["results"]), 0)

    def test_recent_first_puts_newest_first(self):
        out = search_mod.find(self.db, "jadwal les", recent_first=True)
        self.assertEqual(out["results"][0]["session_id"], "s-new")

    def test_like_fallback_uses_first_variant(self):
        self.assertEqual(
            search_mod._like_query("target|targetku belajar|belajarku"),
            "target belajar",
        )


class BuildContextFix123Test(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-fix123-ctx-"))
        self.db = self.tmp / "state.db"
        _make_state_db(self.db)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_l01_fires_and_finds_suffixed_session(self):
        # Before: the hook was silent (FTS miss "belajarku"). Now it fires.
        text, results = inj_mod.build_session_context(self.db, L01)
        self.assertIsNotNone(text)
        self.assertIn("s-target", [r["session_id"] for r in results])
        self.assertIn("SESSION:", text)

    def test_l10_fires_and_finds(self):
        text, results = inj_mod.build_session_context(self.db, L10)
        self.assertIsNotNone(text)
        self.assertGreater(len(results), 0)

    def test_ts4_newest_session_first(self):
        # The correction (Tue/Fri) must lead, not the stale plan.
        text, results = inj_mod.build_session_context(self.db, TS4)
        self.assertIsNotNone(text)
        self.assertEqual(results[0]["session_id"], "s-new")
        self.assertIn("Selasa dan Jumat", text)

    def test_one_result_per_session_newest_message(self):
        _, results = inj_mod.build_session_context(self.db, TS4)
        sids = [r["session_id"] for r in results]
        self.assertEqual(len(sids), len(set(sids)))

    def test_directive_d32_and_dual_hook(self):
        text, _ = inj_mod.build_session_context(self.db, L01)
        self.assertIsNotNone(text)
        # date grounding: "kemarin" = recently + must state the date.
        self.assertIn("recently", text)
        self.assertIn("STATE THE DATE", text)
        self.assertIn("2 December 2026", text)
        # Dual-hook: the answer must quote the session + check the file.
        self.assertIn("Based on the", text)
        self.assertIn("CHECK the file's current contents", text)

    def test_en_history_question_fires(self):
        self.assertTrue(
            inj_mod.is_history_question(
                "What did we talk about yesterday regarding my lesson schedule?"
            )
        )
        self.assertTrue(
            inj_mod.is_history_question(
                "Last week we discussed my garden lights — what did we say?"
            )
        )
        text, results = inj_mod.build_session_context(
            self.db, "What did we talk about yesterday regarding my lesson schedule?"
        )
        self.assertIsNotNone(text)
        self.assertGreater(len(results), 0)

    def test_en_query_tokens_are_content_only(self):
        toks = inj_mod.query_tokens(
            "What did we talk about yesterday regarding my lesson schedule?"
        )
        self.assertEqual(toks, ["lesson", "schedule"])


class VersionTest(unittest.TestCase):
    def test_plugin_yaml_is_0_2_4(self):
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text(
            encoding="utf-8"
        )
        from mayo_observe.engine import PLUGIN_VERSION

        self.assertIn(f'"{PLUGIN_VERSION}"', text)
        # Version history lives in CHANGELOG.md: it must carry an entry
        # for the current version and for 0.2.4, the release this test
        # file was written against.
        changelog = (Path(__file__).resolve().parent.parent / "CHANGELOG.md").read_text(
            encoding="utf-8"
        )
        self.assertIn(f"## {PLUGIN_VERSION}", changelog)
        self.assertIn("## 0.2.4", changelog)


if __name__ == "__main__":
    unittest.main()
