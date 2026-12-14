"""Unit tests for mayo-observe session search + audit log.

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Tested: FTS5 + LIKE fallback, typed filters, time bounds, hidden/
demoted sources, read/scroll + caps, fail-soft (DB missing/damaged/
FTS missing), lessons (separate store), audit (append/query/verify/
export, tamper naming first_bad_id, append-only trigger, validation),
cross-module failure isolation, per-module on/off gates, registration
of 9 new tools in policy.json + plugin.yaml.
"""

import contextlib
import json
import os
import shutil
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

from mayo_observe import audit as audit_mod  # noqa: E402
from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import lessons as lessons_mod  # noqa: E402
from mayo_observe import search as search_mod  # noqa: E402
from mayo_observe import tools as tools_mod  # noqa: E402

FASE3_TOOLS = {
    "observe_session_find": "read",
    "observe_session_read": "read",
    "observe_session_timeline": "read",
    "observe_session_lesson_save": "write_local",
    "observe_session_lesson_list": "read",
    "observe_auditlog_append": "write_local",
    "observe_auditlog_query": "read",
}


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
        ("s-kanban", "kanban", "Kanban kerja", now - 100, "model-x", 2),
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
        ("s-cron", "assistant", "cron selesai, jadwal les dicek", now - 7100),
        ("s-kanban", "user", "jadwal les di kanban jangan dibaca", now - 100),
        ("s-kanban", "assistant", "jadwal les kanban ok", now - 90),
        (
            "s-oneshot",
            "user",
            "oldprofile itu profil lama yang sudah dihapus",
            now - 3300,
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


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f3-search-"))
        self.db = self.tmp / "state.db"
        _make_state_db(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_fts_returns_interactive_first(self):
        out = search_mod.find(self.db, "jadwal les")
        self.assertEqual(out["via"], "fts5")
        self.assertGreater(out["count"], 0)
        sids = [r["session_id"] for r in out["results"]]
        # Kanban is hidden (built-in tool parity) — never appears.
        self.assertNotIn("s-kanban", sids)
        # Cron is demoted: interactive sessions must precede cron.
        self.assertLess(sids.index("s-oneshot"), sids.index("s-cron"))
        r0 = out["results"][0]
        self.assertIn("when_wib", r0)
        self.assertTrue(r0["when_wib"].endswith("WIB"))

    def test_find_like_fallback_short_token(self):
        # 1-character tokens are dropped by FTS -> LIKE handles them.
        out = search_mod.find(self.db, "a")
        self.assertEqual(out["via"], "like")

    def test_find_like_fallback_no_fts_table(self):
        db2 = self.tmp / "nofts.db"
        _make_state_db(db2, with_fts=False)
        out = search_mod.find(db2, "jadwal les")
        self.assertEqual(out["via"], "like")
        self.assertGreater(out["count"], 0)

    def test_find_acronym_like(self):
        out = search_mod.find(self.db, "oldprofile")
        self.assertGreater(out["count"], 0)
        self.assertTrue(any("oldprofile" in r["snippet"] for r in out["results"]))

    def test_parse_filters(self):
        f = search_mod.parse_query_filters("jadwal les in:cron after:7d before:1d me:")
        self.assertEqual(f["query"], "jadwal les")
        self.assertEqual(f["source"], "cron")
        self.assertEqual(f["after"], "7d")
        self.assertEqual(f["before"], "1d")
        self.assertTrue(f["me"])
        f2 = search_mod.parse_query_filters("jadwal les")
        self.assertEqual(f2["query"], "jadwal les")
        self.assertFalse(f2["me"])

    def test_time_bounds(self):
        now = 1796192000.0
        self.assertEqual(search_mod.parse_time_bound("7d", now), now - 7 * 86400)
        self.assertEqual(search_mod.parse_time_bound("24h", now), now - 86400)
        self.assertEqual(
            search_mod.parse_time_bound("2026-12-01"), 1796083200.0
        )  # tengah malam UTC
        self.assertIsNone(search_mod.parse_time_bound("kemarin"))
        self.assertIsNone(search_mod.parse_time_bound(""))
        # after cuts old results: only messages >= 05:00 UTC (oneshot).
        out = search_mod.find(self.db, "jadwal les", after="2026-12-02T05:00:00Z")
        self.assertTrue(all(r["session_id"] == "s-oneshot" for r in out["results"]))

    def test_me_only_user(self):
        out = search_mod.find(self.db, "jadwal les", me=True)
        self.assertTrue(all(r["role"] == "user" for r in out["results"]))
        self.assertGreater(out["count"], 0)

    def test_source_filter(self):
        out = search_mod.find(self.db, "jadwal les", source="cron")
        self.assertTrue(all(r["source"] == "cron" for r in out["results"]))

    def test_read_and_scroll(self):
        whole = search_mod.read_session(self.db, "s-oneshot", profile="mayo")
        self.assertEqual(whole["mode"], "read")
        self.assertEqual(whole["count"], 4)
        self.assertEqual(whole["session"]["link"], "@session:mayo/s-oneshot")
        sc = search_mod.read_session(
            self.db, "s-oneshot", around_message_id=2, window=1, profile="mayo"
        )
        self.assertEqual(sc["mode"], "scroll")
        self.assertEqual([m["message_id"] for m in sc["messages"]], [1, 2, 3])
        with self.assertRaises(search_mod.SearchError):
            search_mod.read_session(self.db, "no-such")

    def test_read_caps_long_content(self):
        con = sqlite3.connect(str(self.db))
        con.execute(
            "INSERT INTO messages (session_id, role, content, timestamp)"
            " VALUES ('s-oneshot', 'assistant', ?, 1796192000.0)",
            ("x" * 5000,),
        )
        con.commit()
        con.close()
        out = search_mod.read_session(self.db, "s-oneshot")
        long_msg = [m for m in out["messages"] if m["content"].startswith("x")]
        self.assertEqual(len(long_msg), 1)
        self.assertEqual(len(long_msg[0]["content"]), 2000)
        self.assertTrue(long_msg[0]["truncated"])

    def test_timeline(self):
        out = search_mod.timeline(self.db, limit=10, profile="mayo")
        sids = [s["session_id"] for s in out["sessions"]]
        self.assertNotIn("s-kanban", sids)
        self.assertEqual(sids[0], "s-oneshot")  # terbaru dulu
        self.assertTrue(out["sessions"][0]["link"].startswith("@session:mayo/"))

    def test_resolve_profile_validation(self):
        with self.assertRaises(search_mod.SearchError):
            search_mod.resolve_state_db("../mayo")
        with self.assertRaises(search_mod.SearchError):
            search_mod.resolve_state_db("no-such-profile", home=self.tmp)

    def test_fail_soft_missing_and_corrupt_db(self):
        with self.assertRaises(search_mod.SearchError):
            search_mod.find(self.tmp / "hilang.db", "jadwal les")
        bad = self.tmp / "rusak.db"
        bad.write_bytes(b"bukan sqlite sama sekali")
        with self.assertRaises(search_mod.SearchError):
            search_mod.find(bad, "jadwal les")
        with self.assertRaises(search_mod.SearchError):
            search_mod.timeline(bad)

    def test_wib_conversion(self):
        # 00:00 UTC = 07:00 WIB.
        got = search_mod._fmt_ts(1796083200.0)
        self.assertEqual(got["when_utc"], "2026-12-01T00:00:00Z")
        self.assertEqual(got["when_wib"], "2026-12-01 07:00 WIB")


class LessonsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f3-lessons-"))
        self.store = lessons_mod.LessonStore(self.tmp / "lessons.db")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_save_list_roundtrip(self):
        row = self.store.save(
            session_id="s-oneshot",
            topic="jadwal",
            lesson="Les pindah ke Senin/Kamis.",
            source_message_id=3,
        )
        self.assertIn("id", row)
        rows = self.store.list(topic="jadwal")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lesson"], "Les pindah ke Senin/Kamis.")
        self.assertEqual(rows[0]["source_message_id"], 3)
        self.assertEqual(self.store.list(session_id="s-lain"), [])

    def test_save_requires_session_and_text(self):
        with self.assertRaises(lessons_mod.LessonError):
            self.store.save(session_id="", lesson="x")
        with self.assertRaises(lessons_mod.LessonError):
            self.store.save(session_id="s-1", lesson="   ")
        with self.assertRaises(lessons_mod.LessonError):
            self.store.save(session_id="s-1", lesson="x" * 1001)

    # -- skema v2: outcome + reviewed -------------------------
    def test_save_outcome_reviewed_roundtrip(self):
        row = self.store.save(
            session_id="s-1",
            topic="servis motor",
            lesson="Failed because the workshop was closed.",
            outcome="failure",
            reviewed=1,
        )
        rows = self.store.list(session_id="s-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "failure")
        self.assertEqual(rows[0]["reviewed"], 1)
        row2 = self.store.save(
            session_id="s-1",
            topic="servis motor",
            lesson="Succeeded after checking the newest file.",
            outcome="success",
        )
        rows = self.store.list(session_id="s-1", outcome="success")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], row2["id"])
        # Default: successful lessons await review.
        self.assertEqual(rows[0]["reviewed"], 0)
        # Filter reviewed.
        self.assertEqual(len(self.store.list(reviewed=0)), 1)
        self.assertEqual(len(self.store.list(reviewed=1)), 1)
        self.assertEqual(self.store.list(outcome="failure")[0]["id"], row["id"])

    def test_save_invalid_outcome_rejected(self):
        with self.assertRaises(lessons_mod.LessonError):
            self.store.save(session_id="s-1", lesson="x", outcome="bogus")

    def test_mark_reviewed(self):
        row = self.store.save(session_id="s-1", lesson="Succeeded.", outcome="success")
        self.assertFalse(self.store.mark_reviewed(999999))
        self.assertTrue(self.store.mark_reviewed(row["id"]))
        self.assertEqual(self.store.list(session_id="s-1")[0]["reviewed"], 1)

    def test_migration_v1_to_v2(self):
        # A v1 DB (no outcome/reviewed columns) migrates on open.
        db2 = self.tmp / "lessons-v1.db"
        con = sqlite3.connect(str(db2))
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute(
            "CREATE TABLE lessons (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts REAL NOT NULL, session_id TEXT NOT NULL,"
            " profile TEXT NOT NULL DEFAULT 'mayo',"
            " topic TEXT NOT NULL DEFAULT '', lesson TEXT NOT NULL,"
            " source_message_id INTEGER)"
        )
        con.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        con.execute(
            "INSERT INTO lessons (ts, session_id, topic, lesson)"
            " VALUES (1796192000.0, 's-lama', 'jadwal', 'Pelajaran lama.')"
        )
        con.commit()
        con.close()
        old = lessons_mod.LessonStore(db2)
        rows = old.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "")
        self.assertEqual(rows[0]["reviewed"], 0)
        # Old rows can still be written with a new outcome.
        old.save(session_id="s-lama", lesson="Pelajaran baru.", outcome="success")
        self.assertEqual(len(old.list(outcome="success")), 1)
        old.close()


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f3-audit-"))
        self.log = audit_mod.AuditLog(self.tmp / "audit.db")

    def tearDown(self):
        self.log.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_append_query_verify_ok(self):
        a = self.log.append(
            kind="note", tool="read_file", outcome="ok", note="baca probe", ref="t-1"
        )
        b = self.log.append(
            kind="decision",
            tool="terminal",
            outcome="denied",
            note="rm ditolak",
            session_id="s-1",
        )
        self.assertEqual(a["id"], 1)
        self.assertEqual(b["id"], 2)
        self.assertEqual(
            self.log.verify(), {"ok": True, "rows_checked": 2, "first_bad_id": None}
        )
        rows = self.log.query(kind="decision")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool"], "terminal")
        self.assertEqual(self.log.query(tool="read_file")[0]["outcome"], "ok")
        self.assertEqual(self.log.query(session_id="s-1")[0]["kind"], "decision")

    def test_triggers_block_update_delete(self):
        self.log.append(kind="note", note="satu")
        con = sqlite3.connect(str(self.tmp / "audit.db"))
        with self.assertRaises(sqlite3.Error):
            con.execute("UPDATE events SET note='ubah' WHERE id=1")
        with self.assertRaises(sqlite3.Error):
            con.execute("DELETE FROM events WHERE id=1")
        con.close()

    def test_verify_names_first_tampered_row(self):
        self.log.append(kind="note", note="satu")
        self.log.append(kind="note", note="dua")
        self.log.append(kind="note", note="tiga")
        con = sqlite3.connect(str(self.tmp / "audit.db"))
        con.execute("DROP TRIGGER events_no_update")
        con.execute("UPDATE events SET note='diubah' WHERE id=2")
        con.commit()
        con.close()
        v = self.log.verify()
        self.assertFalse(v["ok"])
        self.assertEqual(v["first_bad_id"], 2)
        self.assertEqual(v["rows_checked"], 1)

    def test_validation(self):
        for bad in ("Note", "a b", "x" * 33, ""):
            with self.subTest(kind=bad), self.assertRaises(audit_mod.AuditError):
                self.log.append(kind=bad)
        with self.assertRaises(audit_mod.AuditError):
            self.log.append(kind="note", actor="robot")
        with self.assertRaises(audit_mod.AuditError):
            self.log.append(kind="note", outcome="maybe")
        with self.assertRaises(audit_mod.AuditError):
            self.log.append(kind="note", args_hash="bukan-hash")
        ok = self.log.append(kind="note", args_hash="a" * 64)
        self.assertEqual(ok["id"], 1)

    def test_note_capped_280(self):
        self.log.append(kind="note", note="n" * 500)
        self.assertEqual(len(self.log.query()[0]["note"]), 280)

    def test_export(self):
        self.log.append(kind="note", note="satu")
        self.log.append(kind="decision", tool="terminal", note="dua")
        jl = self.log.export(fmt="jsonl")
        rows = [json.loads(line) for line in jl.strip().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["kind"] for r in rows}, {"note", "decision"})
        csv_text = self.log.export(fmt="csv", limit=1)
        self.assertTrue(csv_text.startswith("id,ts,session_id,actor,kind,tool"))
        with self.assertRaises(audit_mod.AuditError):
            self.log.export(fmt="xml")


class EngineIsolationTest(unittest.TestCase):
    """Separate stores + failure paths (rule F): one module breaking
    does not spread to other modules, nor to the approval ledger."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f3-engine-"))
        self.plug = self.tmp / "mayo-observe"
        self.plug.mkdir()
        shutil.copy(_PLUGIN_SRC / "policy.json", self.plug / "policy.json")
        self.eng = engine_mod.Engine(self.plug)

    def tearDown(self):
        for store in (self.eng._audit, self.eng._lessons, self.eng._ledger):
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_three_separate_db_files(self):
        paths = {
            str(self.eng.db_path),
            str(self.eng.audit_db_path),
            str(self.eng.lessons_db_path),
        }
        self.assertEqual(len(paths), 3)
        self.assertTrue(str(self.eng.audit_db_path).endswith("mayo-observe-audit.db"))
        self.assertTrue(
            str(self.eng.lessons_db_path).endswith("mayo-observe-lessons.db")
        )

    def test_audit_failure_does_not_break_lessons_or_ledger(self):
        # Audit jalan dulu, lalu dirusak: file diganti direktori.
        audit = self.eng._audit_or_raise()
        audit.append(kind="note", note="before the damage")
        audit.close()
        self.eng._audit = None
        os.remove(self.eng.audit_db_path)
        os.remove(
            self.eng.audit_db_path.with_suffix(".db-wal")
        ) if self.eng.audit_db_path.with_suffix(".db-wal").exists() else None
        self.eng.audit_db_path.mkdir()
        with self.assertRaises(audit_mod.AuditError):
            self.eng._audit_or_raise()
        # Lessons + the approval ledger module keep running.
        row = self.eng._lessons_or_raise().save(session_id="s-1", lesson="tetap jalan")
        self.assertIn("id", row)
        self.eng._ledger_or_raise().append_decision(
            session_id="",
            tool="read_file",
            arg_names="",
            args_hash="a" * 64,
            decision="allow",
            tier="read",
            reason="tes",
        )
        self.assertTrue(self.eng._ledger_or_raise().verify()["ok"])

    def test_module_gate_off(self):
        data = json.loads((self.plug / "policy.json").read_text())
        data["modules"] = {"session_search": False, "audit_log": True}
        (self.plug / "policy.json").write_text(json.dumps(data))
        eng2 = engine_mod.Engine(self.plug)
        try:
            self.assertFalse(eng2.module_enabled("session_search"))
            self.assertTrue(eng2.module_enabled("audit_log"))
            h = tools_mod.make_handlers_fase3(eng2)
            import json as _j

            out = _j.loads(h["observe_session_timeline"]({"limit": 5}))
            self.assertFalse(out["success"])
            self.assertIn("switched off", out["error"])
            ok = _j.loads(h["observe_auditlog_append"]({"kind": "note", "note": "x"}))
            self.assertTrue(ok["success"])
        finally:
            for store in (eng2._audit, eng2._lessons, eng2._ledger):
                if store is not None:
                    with contextlib.suppress(Exception):
                        store.close()


class HandlerTest(unittest.TestCase):
    """Tool handlers over the fixture state.db (temporary HOME)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f3-handler-"))
        self.home = self.tmp / "home"
        db = self.home / ".hermes" / "profiles" / "mayo" / "state.db"
        _make_state_db(db)
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.plug = self.tmp / "mayo-observe"
        self.plug.mkdir()
        shutil.copy(_PLUGIN_SRC / "policy.json", self.plug / "policy.json")
        self.eng = engine_mod.Engine(self.plug)
        self.h = tools_mod.make_handlers_fase3(self.eng)
        # Tier 1+2: verify auditlog kini di handler approval module
        # (observe_audit_verify, target=auditlog).
        self.h_main = tools_mod.make_handlers(self.eng)

    def tearDown(self):
        for store in (self.eng._audit, self.eng._lessons, self.eng._ledger):
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _call(self, name, params, **kw):
        return json.loads(self.h[name](params, **kw))

    def test_session_find_handler(self):
        out = self._call("observe_session_find", {"query": "jadwal les"})
        self.assertTrue(out["success"], out)
        self.assertGreater(out["count"], 0)
        self.assertTrue(out["results"][0]["link"].startswith("@session:mayo/"))
        # Filter inline + argumen eksplisit.
        out2 = self._call("observe_session_find", {"query": "jadwal les in:cron"})
        self.assertTrue(all(r["source"] == "cron" for r in out2["results"]))

    def test_session_read_timeline_handlers(self):
        out = self._call("observe_session_read", {"session_id": "s-oneshot"})
        self.assertTrue(out["success"])
        self.assertEqual(out["count"], 4)
        tl = self._call("observe_session_timeline", {"limit": 2})
        self.assertTrue(tl["success"])
        self.assertEqual(tl["count"], 2)
        bad = self._call("observe_session_read", {"session_id": "no-such"})
        self.assertFalse(bad["success"])

    def test_lesson_handlers(self):
        out = self._call(
            "observe_session_lesson_save",
            {
                "session_id": "s-oneshot",
                "topic": "jadwal",
                "lesson": "Les pindah Senin/Kamis.",
            },
        )
        self.assertTrue(out["success"], out)
        lst = self._call("observe_session_lesson_list", {"topic": "jadwal"})
        self.assertEqual(lst["count"], 1)
        bad = self._call(
            "observe_session_lesson_save", {"session_id": "", "lesson": "x"}
        )
        self.assertFalse(bad["success"])

    def test_audit_handlers(self):
        out = self._call(
            "observe_auditlog_append",
            {
                "kind": "decision",
                "tool": "terminal",
                "outcome": "denied",
                "note": "rm ditolak",
            },
            session_id="s-oneshot",
        )
        self.assertTrue(out["success"], out)
        self.assertEqual(out["id"], 1)
        q = self._call("observe_auditlog_query", {"kind": "decision"})
        self.assertEqual(q["count"], 1)
        self.assertEqual(q["events"][0]["session_id"], "s-oneshot")
        # Tier 1+2: auditlog_verify digabung ke observe_audit_verify.
        v = json.loads(self.h_main["observe_audit_verify"]({"target": "auditlog"}))
        self.assertTrue(v["success"])
        self.assertTrue(v["ok"])
        self.assertEqual(v["rows_checked"], 1)
        # Tier 1+2: export digabung ke query (format=jsonl, filter
        # diterapkan, args_hash dibuang).
        ex = self._call(
            "observe_auditlog_query", {"format": "jsonl", "kind": "decision"}
        )
        self.assertTrue(ex["success"])
        self.assertIn("rm ditolak", ex["data"])
        self.assertNotIn("args_hash", ex["data"])
        bad = self._call("observe_auditlog_append", {"kind": "Wrong Kind"})
        self.assertFalse(bad["success"])

    def test_audit_tail_merged_filter(self):
        # Tier 1+2: observe_audit_tail now serves the old filters:
        # no filter = tail (default limit 20); with a filter =
        # ledger.filter (was observe_audit_filter, default limit 50).
        ledger = self.eng._ledger_or_raise()
        for tool, decision in (("terminal", "deny"), ("web_search", "allow")):
            ledger.append_decision(
                session_id="s-tail",
                tool=tool,
                arg_names="",
                args_hash="x" * 64,
                decision=decision,
                tier="read",
                reason="uji",
            )
        tail = json.loads(self.h_main["observe_audit_tail"]({}))
        self.assertTrue(tail["success"])
        self.assertEqual(tail["count"], 2)
        filt = json.loads(self.h_main["observe_audit_tail"]({"tool": "terminal"}))
        self.assertEqual(filt["count"], 1)
        self.assertEqual(filt["rows"][0]["tool"], "terminal")
        self.assertNotIn("args_hash", json.dumps(filt))
        deny = json.loads(self.h_main["observe_audit_tail"]({"decision": "deny"}))
        self.assertEqual(deny["count"], 1)
        # Tier 1+2: target default = decisions.
        v = json.loads(self.h_main["observe_audit_verify"]({}))
        self.assertTrue(v["success"])
        self.assertTrue(v["ok"])
        self.assertIn("grants_checked", v)

    def test_handlers_never_raise_on_broken_home(self):
        os.environ["HOME"] = str(self.tmp / "no-home")
        out = self._call("observe_session_find", {"query": "jadwal les"})
        self.assertFalse(out["success"])
        self.assertIn("fail-soft", out["error"])


class RegistrationTest(unittest.TestCase):
    """7 new tools registered in policy.json + plugin.yaml (mayo-observe rule)."""

    def test_policy_registers_fase3_tools_with_right_tiers(self):
        data = json.loads((_PLUGIN_SRC / "policy.json").read_text())
        for tool, tier in FASE3_TOOLS.items():
            with self.subTest(tool=tool):
                self.assertIn(tool, data["tools"])
                self.assertEqual(data["tools"][tool], tier)
        mods = data.get("modules", {})
        self.assertTrue(mods.get("session_search"))
        self.assertTrue(mods.get("audit_log"))

    def test_plugin_yaml_lists_all_tools(self):
        text = (_PLUGIN_SRC / "plugin.yaml").read_text()
        tools_section = text.split("provides_tools:")[1].split("provides_hooks:")[0]
        listed = {
            line.strip()[2:]
            for line in tools_section.splitlines()
            if line.startswith("  - ")
        }
        expected = set(tools_mod.TOOL_SCHEMAS) | set(tools_mod.TOOL_SCHEMAS_FASE3)
        self.assertEqual(listed, expected)
        self.assertEqual(
            len(expected), 15
        )  # + observe_guard_list + observe_status - 3 Tier 1+2
        # (observe_audit_filter, observe_auditlog_verify/export merged)
        # Schema + handlers consistent (no tool without a handler).
        handlers = tools_mod.make_handlers_fase3(
            engine_mod.Engine.__new__(engine_mod.Engine)
        )
        self.assertEqual(set(handlers), set(tools_mod.TOOL_SCHEMAS_FASE3))


if __name__ == "__main__":
    unittest.main()
