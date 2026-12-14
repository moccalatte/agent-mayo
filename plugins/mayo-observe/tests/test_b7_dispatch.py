"""Unit test — mayo-observe: the session_search primary path.

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v
or: python3 -m unittest tests.test_b7_dispatch -v

Tested (no live state.db, no gateway):
1. The built-in discovery/read/browse adaptor -> the old shape (shape
   + cap + >>> <<< markers dropped + when_utc/when_wib from unix ts).
2. find/read/timeline_via_dispatch call the dispatcher with the right
   arguments (OR-group translation, me->role user, sort newest,
   exclude_session_ids, profile, after/before, filter source
   client-side).
3. Handlers use the dispatch path when dispatch_tool is injected,
   and still run on the legacy path when it is None.
4. Legacy fail-LOUD: unrecognized schema (missing column) ->
   SchemaMismatchError, not a silent empty result.
5. resolve_state_db: explicit argument + traversal refused (layout
   first, the tool-schema default 'mayo' fallback debug-logged).
"""

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-b7-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import search as search_mod  # noqa: E402
from mayo_observe import session_inject as inj_mod  # noqa: E402
from mayo_observe import tools as tools_mod  # noqa: E402
from mayo_observe import engine as engine_mod  # noqa: E402

NOW = 1796192000.0  #


def _make_state_db(path: Path, *, drop_column: str | None = None) -> None:
    """Fixture minimal seperti test_fase3 (sessions + messages + FTS)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL,"
        " title TEXT, started_at REAL, model TEXT, message_count INTEGER DEFAULT 0)"
    )
    msg_cols = (
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT,"
        " tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,"
        " timestamp REAL NOT NULL"
    )
    if drop_column:
        msg_cols = msg_cols.replace(f", {drop_column} TEXT", "")
    con.execute(f"CREATE TABLE messages ({msg_cols})")
    sessions = [
        ("s-old", "oneshot", "Jadwal les awal", NOW - 7200, "model-x", 2),
        ("s-new", "oneshot", "Ralat jadwal les", NOW - 1800, "model-x", 2),
        ("s-cron", "cron", "Ringkasan harian", NOW - 3600, "model-x", 2),
    ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?)", sessions)
    msgs = [
        (
            "s-old",
            "user",
            "jadwal les bahasa Inggris Senin dan Kamis pukul 19.00",
            NOW - 7200,
        ),
        (
            "s-old",
            "assistant",
            "oke, jadwal les Senin dan Kamis 19.00 dicatat.",
            NOW - 7100,
        ),
        (
            "s-new",
            "user",
            "Ralat jadwal les: sekarang Selasa dan Jumat pukul 20.00",
            NOW - 1800,
        ),
        (
            "s-new",
            "assistant",
            "jadwal les diperbarui di jadwal-les.md: Selasa dan Jumat 20.00.",
            NOW - 1700,
        ),
        ("s-cron", "user", "jadwal les ringkasan harian", NOW - 3600),
        ("s-cron", "assistant", "ringkasan: jadwal les tetap.", NOW - 3500),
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
            "INSERT INTO messages_fts(rowid, content) VALUES (?, ?)", (mid, content)
        )
    con.commit()
    con.close()


# -- built-in session_search payload (vendor shape, quoted from
# tools/session_search_tool.py 0.23.5) -------------------------------
DISCOVER_PAYLOAD = {
    "success": True,
    "mode": "discover",
    "query": "jadwal les",
    "detail": "adaptive",
    "results": [
        {
            "session_id": "s-new",
            "when": "December 2, 2026 at 11:06 AM",
            "source": "oneshot",
            "model": "model-x",
            "title": "Ralat jadwal les",
            "matched_role": "assistant",
            "match_message_id": 4,
            "snippet": "Siap, >>>jadwal<<< >>>les<<< Jumat jam 5 sore",
            "messages": [
                {
                    "id": 3,
                    "role": "user",
                    "content": (
                        "Ralat jadwal les: sekarang Selasa dan Jumat pukul 20.00"
                    ),
                    "timestamp": NOW - 1800,
                },
                {
                    "id": 4,
                    "role": "assistant",
                    "content": (
                        "jadwal les diperbarui di jadwal-les.md: Selasa dan Jumat "
                        "20.00."
                    ),
                    "timestamp": NOW - 1700,
                    "anchor": True,
                },
            ],
            "bookend_start": [],
            "bookend_end": [],
            "messages_before": 1,
            "messages_after": 0,
            "detail": "full",
            "link": "@session:mayo/s-new",
        },
        {
            "session_id": "s-cron",
            "when": "December 2, 2026 at 10:06 AM",
            "source": "cron",
            "model": "model-x",
            "title": "Ringkasan harian",
            "matched_role": "user",
            "match_message_id": 5,
            "snippet": ">>>jadwal<<< >>>les<<< ringkasan harian",
            "messages": [
                {
                    "id": 5,
                    "role": "user",
                    "content": "jadwal les ringkasan harian",
                    "timestamp": NOW - 3600,
                    "anchor": True,
                }
            ],
            "bookend_start": [],
            "bookend_end": [],
            "messages_before": 0,
            "messages_after": 1,
            "detail": "compact",
            "link": "@session:mayo/s-cron",
        },
    ],
    "count": 2,
}

READ_PAYLOAD = {
    "success": True,
    "mode": "read",
    "session_id": "s-new",
    "link": "@session:mayo/s-new",
    "session_meta": {
        "when": "December 2, 2026 at 11:06 AM",
        "source": "oneshot",
        "model": "model-x",
        "title": "Ralat jadwal les",
    },
    "message_count": 2,
    "truncated": False,
    "messages": [
        {
            "id": 3,
            "role": "user",
            "content": "Ralat jadwal les: sekarang Selasa dan Jumat pukul 20.00",
            "timestamp": NOW - 1800,
        },
        {
            "id": 4,
            "role": "assistant",
            "content": (
                "jadwal les diperbarui di jadwal-les.md: Selasa dan Jumat 20.00."
            ),
            "timestamp": NOW - 1700,
        },
    ],
}

BROWSE_PAYLOAD = {
    "success": True,
    "mode": "browse",
    "results": [
        {
            "session_id": "s-new",
            "link": "@session:mayo/s-new",
            "title": "Ralat jadwal les",
            "source": "oneshot",
            "started_at": NOW - 1800,
            "last_active": NOW - 1700,
            "message_count": 2,
            "preview": "Ralat jadwal les",
        },
        {
            "session_id": "s-old",
            "link": "@session:mayo/s-old",
            "title": "Jadwal les awal",
            "source": "oneshot",
            "started_at": NOW - 7200,
            "last_active": NOW - 7100,
            "message_count": 2,
            "preview": "jadwal les awal",
        },
    ],
    "count": 2,
}


class RecordingDispatch:
    """Dispatcher palsu: rekam args, kembalikan payload canned."""

    def __init__(self, payload):
        self.calls: list[dict] = []
        self.payload = payload

    def __call__(self, name, args):
        self.calls.append({"name": name, "args": dict(args)})
        return json.dumps(self.payload)


class AdapterTest(unittest.TestCase):
    def test_adapt_discover_shape(self):
        out = search_mod.adapt_discover(DISCOVER_PAYLOAD)
        self.assertEqual(out["via"], "session_search")
        self.assertEqual(out["count"], 2)
        r0 = out["results"][0]
        self.assertEqual(r0["session_id"], "s-new")
        self.assertEqual(r0["message_id"], 4)
        self.assertEqual(r0["role"], "assistant")
        self.assertNotIn(">>>", r0["snippet"])
        self.assertIn("Selasa dan Jumat", r0["snippet"])
        # when_* from the anchor message unix timestamp, not a 'when' string.
        self.assertEqual(r0["when_utc"], "2026-12-02T05:45:00Z")
        self.assertTrue(r0["when_wib"].endswith("WIB"))
        self.assertEqual(r0["title"], "Ralat jadwal les")
        self.assertEqual(r0["source"], "oneshot")

    def test_adapt_read_shape(self):
        out = search_mod.adapt_read(READ_PAYLOAD)
        self.assertEqual(out["mode"], "read")
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["messages"][0]["message_id"], 3)
        self.assertEqual(out["messages"][0]["role"], "user")
        self.assertFalse(out["messages"][0]["truncated"])
        self.assertEqual(out["session"]["title"], "Ralat jadwal les")
        self.assertEqual(out["session"]["session_id"], "s-new")

    def test_adapt_browse_shape(self):
        out = search_mod.adapt_browse(BROWSE_PAYLOAD)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["sessions"][0]["session_id"], "s-new")
        self.assertEqual(out["sessions"][0]["message_count"], 2)
        self.assertEqual(out["sessions"][0]["when_utc"], "2026-12-02T05:43:20Z")

    def test_translate_dispatch_query(self):
        self.assertEqual(
            search_mod.translate_dispatch_query("jadwal les"), '"jadwal" AND "les"'
        )
        self.assertEqual(
            search_mod.translate_dispatch_query("target|targetku belajar|belajarku"),
            '"target" OR "targetku" AND "belajar" OR "belajarku"',
        )

    def test_call_dispatch_rejects_failure(self):
        bad = RecordingDispatch({"success": False, "error": "boom"})
        with self.assertRaises(search_mod.SearchError):
            search_mod.find_via_dispatch(bad, "jadwal les")
        bad2 = RecordingDispatch("bukan-json{{{")
        with self.assertRaises(search_mod.SearchError):
            search_mod.find_via_dispatch(bad2, "jadwal les")


class DispatchArgsTest(unittest.TestCase):
    def test_find_args(self):
        d = RecordingDispatch(DISCOVER_PAYLOAD)
        out = search_mod.find_via_dispatch(
            d,
            "jadwal|jadwalku les",
            me=True,
            recent_first=True,
            after="2026-12-01",
            before="2026-12-03",
            limit=7,
            profile="mayo",
            exclude_session_ids=["s-now"],
        )
        self.assertEqual(out["count"], 2)
        args = d.calls[0]["args"]
        self.assertEqual(d.calls[0]["name"], "session_search")
        self.assertEqual(args["query"], '"jadwal" OR "jadwalku" AND "les"')
        self.assertEqual(args["role_filter"], "user")  # me: -> user
        self.assertEqual(args["sort"], "newest")
        self.assertEqual(args["after"], "2026-12-01")
        self.assertEqual(args["before"], "2026-12-03")
        self.assertEqual(args["limit"], 7)
        self.assertEqual(args["profile"], "mayo")
        self.assertEqual(args["exclude_session_ids"], ["s-now"])

    def test_find_source_filter_client_side(self):
        d = RecordingDispatch(DISCOVER_PAYLOAD)
        out = search_mod.find_via_dispatch(d, "jadwal les", source="cron")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["results"][0]["session_id"], "s-cron")
        # Arguments to core carry NO source (the built-in has none).
        self.assertNotIn("source", d.calls[0]["args"])

    def test_read_and_timeline_args(self):
        d = RecordingDispatch(READ_PAYLOAD)
        out = search_mod.read_via_dispatch(
            d, "s-new", around_message_id=3, window=2, profile="mayo"
        )
        self.assertEqual(out["mode"], "read")
        self.assertEqual(d.calls[0]["args"]["session_id"], "s-new")
        self.assertEqual(d.calls[0]["args"]["around_message_id"], 3)
        self.assertEqual(d.calls[0]["args"]["window"], 2)
        d2 = RecordingDispatch(BROWSE_PAYLOAD)
        out2 = search_mod.timeline_via_dispatch(d2, limit=2, profile="mayo")
        self.assertEqual(out2["count"], 2)
        self.assertEqual(d2.calls[0]["args"], {"limit": 2, "profile": "mayo"})


class HandlerDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-b7-handler-"))
        self.home = self.tmp / "home"
        self.db = self.home / ".hermes" / "profiles" / "mayo" / "state.db"
        _make_state_db(self.db)
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.plug = self.tmp / "mayo-observe"
        self.plug.mkdir()
        import shutil

        shutil.copy(_PLUGIN_SRC / "policy.json", self.plug / "policy.json")
        self.eng = engine_mod.Engine(self.plug)

    def tearDown(self):
        for store in (self.eng._audit, self.eng._lessons, self.eng._ledger):
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_handler_uses_dispatch_when_injected(self):
        d = RecordingDispatch(DISCOVER_PAYLOAD)
        h = tools_mod.make_handlers_fase3(self.eng, dispatch_tool=d)
        out = json.loads(h["observe_session_find"]({"query": "jadwal les"}))
        self.assertTrue(out["success"], out)
        self.assertEqual(out["via"], "session_search")
        self.assertEqual(out["count"], 2)
        self.assertTrue(out["results"][0]["link"].startswith("@session:mayo/"))
        self.assertIn("session_search", out["note"])
        out2 = json.loads(h["observe_session_read"]({"session_id": "s-new"}))
        # Dispatcher canned mengembalikan DISCOVER (bukan read) -> adapt
        # read menolak mode discover: handler fail-soft, bukan raise.
        self.assertFalse(out2["success"])
        d2 = RecordingDispatch(READ_PAYLOAD)
        h2 = tools_mod.make_handlers_fase3(self.eng, dispatch_tool=d2)
        out3 = json.loads(h2["observe_session_read"]({"session_id": "s-new"}))
        self.assertTrue(out3["success"], out3)
        self.assertEqual(out3["count"], 2)
        d3 = RecordingDispatch(BROWSE_PAYLOAD)
        h3 = tools_mod.make_handlers_fase3(self.eng, dispatch_tool=d3)
        out4 = json.loads(h3["observe_session_timeline"]({"limit": 2}))
        self.assertTrue(out4["success"], out4)
        self.assertEqual(out4["count"], 2)

    def test_handler_legacy_without_dispatch(self):
        h = tools_mod.make_handlers_fase3(self.eng)
        out = json.loads(h["observe_session_find"]({"query": "jadwal les"}))
        self.assertTrue(out["success"], out)
        self.assertIn(out["via"], ("fts5", "like", "title"))
        self.assertIn("LEGACY", out["note"])


class FailLoudTest(unittest.TestCase):
    def test_schema_mismatch_raises_loud(self):
        bad_db = _TMP / "bad" / "state.db"
        _make_state_db(bad_db)
        # Simulate a v0.24 schema: a legacy-SQL column is gone.
        con = sqlite3.connect(str(bad_db))
        con.execute("ALTER TABLE sessions DROP COLUMN message_count")
        con.commit()
        con.close()
        with self.assertRaises(search_mod.SchemaMismatchError) as cm:
            search_mod.find(bad_db, "jadwal les")
        self.assertIn("UNRECOGNIZED", str(cm.exception))
        with self.assertRaises(search_mod.SchemaMismatchError):
            search_mod.validate_schema(bad_db)

    def test_schema_ok_on_good_fixture(self):
        good_db = _TMP / "good" / "state.db"
        _make_state_db(good_db)
        search_mod.validate_schema(good_db)  # does not raise
        out = search_mod.find(good_db, "jadwal les")
        self.assertGreater(out["count"], 0)

    def test_resolve_state_db_explicit_and_traversal(self):
        home = _TMP / "home2"
        db = home / ".hermes" / "profiles" / "mayo" / "state.db"
        _make_state_db(db)
        self.assertEqual(search_mod.resolve_state_db("mayo", home=home), db)
        with self.assertRaises(search_mod.SearchError):
            search_mod.resolve_state_db("../mayo", home=home)
        with self.assertRaises(search_mod.SearchError):
            search_mod.resolve_state_db("no-such-profile", home=home)


class SessionInjectDispatchTest(unittest.TestCase):
    def test_build_context_via_dispatch(self):
        d = RecordingDispatch(DISCOVER_PAYLOAD)
        text, results = inj_mod.build_session_context(
            None,
            "kemarin kita ngobrolin apa soal jadwal les?",
            session_id="s-now",
            dispatch=d,
        )
        self.assertIsNotNone(text)
        self.assertEqual([r["session_id"] for r in results], ["s-new", "s-cron"])
        self.assertIn("Ralat jadwal les", text)
        self.assertIn("Based on the", text)
        self.assertEqual(d.calls[0]["args"]["sort"], "newest")
        self.assertEqual(d.calls[0]["args"]["exclude_session_ids"], ["s-now"])

    def test_build_context_legacy_unchanged(self):
        db = _TMP / "inj" / "state.db"
        _make_state_db(db)
        text, results = inj_mod.build_session_context(
            db, "kemarin kita ngobrolin apa soal jadwal les?", session_id="s-now"
        )
        self.assertIsNotNone(text)
        self.assertEqual(results[0]["session_id"], "s-new")  # ralat menang


if __name__ == "__main__":
    unittest.main(verbosity=2)
