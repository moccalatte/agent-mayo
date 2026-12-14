"""Unit test (audit + observe side) — mayo-observe 0.2.4.

Stdlib unittest only, no Hermes. Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Tested:
- the audit anti-wipe watermark: total wipe -> verify ok=False (not
  ok=True 0 rows); partial delete -> fails; a fresh DB stays ok; an
  old DB migration (no watermark) backfills once.
- grants enter verification: a fake grant inserted straight into the
  DB copy -> verify fails; revoke/prune/upsert via the official path
  stays ok; wiping decisions -> fails.
- automatic append: decide deny -> an audit event kind=deny;
  ask->block -> deny; a plain allow -> NO audit event; an allow via
  a live grant -> kind=grant_used; grant_cli grant -> kind=grant.
- Honest bound: a total wipe WITH meta looks like a fresh DB
  (documented, not hidden).

All tamper tests ONLY on DB copies in a temp directory — NEVER on
the live DB.
"""

import contextlib
import os
import shutil
import sqlite3
import subprocess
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
from mayo_observe import ledger as ledger_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402


def _copy_db(src: Path, dst: Path) -> None:
    """Copy the DB + WAL (if any) so the copy is consistent."""
    shutil.copy(str(src), str(dst))
    wal = src.with_suffix(".db-wal")
    if wal.exists():
        shutil.copy(str(wal), str(dst.with_suffix(".db-wal")))
    shm = src.with_suffix(".db-shm")
    if shm.exists():
        shutil.copy(str(shm), str(dst.with_suffix(".db-shm")))


class AuditWatermarkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f410-audit-"))
        self.log = audit_mod.AuditLog(self.tmp / "audit.db")

    def tearDown(self):
        self.log.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_verify_ok_fresh_empty(self):
        # A fresh, never-used DB: still ok=True, 0 rows.
        self.assertEqual(
            self.log.verify(), {"ok": True, "rows_checked": 0, "first_bad_id": None}
        )

    def test_append_sets_watermark(self):
        a = self.log.append(kind="note", note="satu")
        self.log.append(kind="note", note="dua")
        con = sqlite3.connect(str(self.tmp / "audit.db"))
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        con.close()
        self.assertEqual(meta["event_count"], "2")
        self.assertEqual(meta["genesis_event_hash"], a["event_hash"])
        self.assertEqual(
            self.log.verify(), {"ok": True, "rows_checked": 2, "first_bad_id": None}
        )

    def test_wipe_total_fails_verify(self):
        # Copy the DB, delete ALL event rows -> verify MUST fail.
        for i in range(3):
            self.log.append(kind="note", note=f"event {i}")
        self.log.close()
        raw = self.tmp / "wiped.db"
        _copy_db(self.tmp / "audit.db", raw)
        con = sqlite3.connect(str(raw))
        con.execute("DROP TRIGGER IF EXISTS events_no_delete")
        con.execute("DELETE FROM events")
        con.commit()
        con.close()
        wiped = audit_mod.AuditLog(raw)
        try:
            v = wiped.verify()
        finally:
            wiped.close()
        self.assertFalse(v["ok"])
        self.assertEqual(v["rows_checked"], 0)
        self.assertIn("wipe", v.get("reason", ""))

    def test_partial_wipe_fails_verify(self):
        # Delete 1 of 3 rows -> row count != watermark -> fails.
        for i in range(3):
            self.log.append(kind="note", note=f"event {i}")
        self.log.close()
        raw = self.tmp / "partial.db"
        _copy_db(self.tmp / "audit.db", raw)
        con = sqlite3.connect(str(raw))
        con.execute("DROP TRIGGER IF EXISTS events_no_delete")
        con.execute("DELETE FROM events WHERE id=2")
        con.commit()
        con.close()
        partial = audit_mod.AuditLog(raw)
        try:
            v = partial.verify()
        finally:
            partial.close()
        self.assertFalse(v["ok"])
        self.assertIn("does not match", v.get("reason", ""))

    def test_migration_backfills_old_db(self):
        # Simulate an old DB (pre-0.2.4): events exist, no watermark yet.
        self.log.append(kind="note", note="lama-1")
        self.log.append(kind="note", note="lama-2")
        con = sqlite3.connect(str(self.tmp / "audit.db"))
        con.execute("DELETE FROM meta WHERE key LIKE 'genesis%' OR key='event_count'")
        con.commit()
        con.close()
        self.log.close()
        reopened = audit_mod.AuditLog(self.tmp / "audit.db")
        try:
            v = reopened.verify()
            self.assertTrue(v["ok"], v)
            self.assertEqual(v["rows_checked"], 2)
            con = sqlite3.connect(str(self.tmp / "audit.db"))
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
            con.close()
            self.assertEqual(meta["event_count"], "2")
        finally:
            reopened.close()

    def test_full_meta_wipe_looks_fresh_known_limit(self):
        # BATAS JUJUR (didokumentasikan): wipe total BESERTA meta membuat
        # The DB looks like a fresh DB — verify ok=True. This is NOT a
        # test failure; it pins behaviour so the bound is not claimed
        # closed. The external anchor (JSONL export / ledger) closes it.
        for i in range(2):
            self.log.append(kind="note", note=f"event {i}")
        self.log.close()
        raw = self.tmp / "metawiped.db"
        _copy_db(self.tmp / "audit.db", raw)
        con = sqlite3.connect(str(raw))
        con.execute("DROP TRIGGER IF EXISTS events_no_delete")
        con.execute("DELETE FROM events")
        con.execute("DELETE FROM meta WHERE key LIKE 'genesis%' OR key='event_count'")
        con.commit()
        con.close()
        wiped = audit_mod.AuditLog(raw)
        try:
            v = wiped.verify()
        finally:
            wiped.close()
        self.assertTrue(v["ok"])
        self.assertEqual(v["rows_checked"], 0)


class LedgerGrantsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f410-ledger-"))
        self.db = self.tmp / "test.db"
        self.ledger = ledger_mod.Ledger(self.db)

    def tearDown(self):
        with contextlib.suppress(Exception):
            self.ledger.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_verify_ok_fresh_empty(self):
        r = self.ledger.verify()
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows_checked"], 0)
        self.assertEqual(r["grants_checked"], 0)

    def test_fake_grant_fails_verify(self):
        # A fake grant inserted straight into the DB copy -> fails.
        self.ledger.append_decision(
            session_id="s",
            tool="read_file",
            arg_names="",
            args_hash="a" * 64,
            decision="allow",
            tier="read",
            reason="r",
        )
        self.ledger.grant(
            tool="terminal",
            call_hash="b" * 64,
            choice="manual",
            rule_key="manual:terminal:bbbbbbbbbbbb",
            ttl_seconds=900,
        )
        self.assertTrue(self.ledger.verify()["ok"])
        self.ledger.close()
        raw = self.tmp / "raw.db"
        _copy_db(self.db, raw)
        con = sqlite3.connect(str(raw))
        con.execute(
            "INSERT INTO grants (tool, call_hash, scope, choice, rule_key,"
            " created, expires) VALUES ('terminal', ?, 'call', 'manual',"
            " 'manual:terminal:palsu', 1796192000, 1796192000 + 900)",
            ("f" * 64,),
        )
        con.commit()
        con.close()
        led2 = ledger_mod.Ledger(raw)
        try:
            r = led2.verify()
        finally:
            led2.close()
        self.assertFalse(r["ok"])
        self.assertIn("grant", r.get("reason", "").lower())

    def test_deleted_grant_fails_verify(self):
        # A grant deleted silently (not via revoke) -> fails.
        self.ledger.grant(
            tool="terminal",
            call_hash="c" * 64,
            choice="manual",
            rule_key="manual:terminal:cccccccccccc",
            ttl_seconds=900,
        )
        self.assertTrue(self.ledger.verify()["ok"])
        self.ledger.close()
        raw = self.tmp / "raw2.db"
        _copy_db(self.db, raw)
        con = sqlite3.connect(str(raw))
        con.execute("DELETE FROM grants WHERE call_hash=?", ("c" * 64,))
        con.commit()
        con.close()
        led2 = ledger_mod.Ledger(raw)
        try:
            r = led2.verify()
        finally:
            led2.close()
        self.assertFalse(r["ok"])

    def test_revoke_prune_upsert_keep_verify_ok(self):
        # Jalur resmi (grant ulang, revoke, prune) memperbarui digest.
        self.ledger.grant(
            tool="terminal",
            call_hash="d" * 64,
            choice="manual",
            rule_key="manual:terminal:dddddddddddd",
            ttl_seconds=900,
        )
        self.ledger.grant(
            tool="terminal",
            call_hash="d" * 64,
            choice="manual",
            rule_key="manual:terminal:dddddddddddd",
            ttl_seconds=60,
        )
        self.ledger.grant(
            tool="read_file",
            call_hash="e" * 64,
            choice="once",
            rule_key="r:1",
            ttl_seconds=-1,
        )  # langsung kedaluwarsa
        self.assertTrue(self.ledger.verify()["ok"])
        self.assertEqual(self.ledger.revoke_grant("terminal", "d" * 64), 1)
        self.assertTrue(self.ledger.verify()["ok"])
        self.assertEqual(self.ledger.prune_expired_grants(), 1)
        r = self.ledger.verify()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["grants_checked"], 0)

    def test_decisions_wipe_fails_verify(self):
        # The ledger mirror: wiping decisions -> fails.
        for i in range(3):
            self.ledger.append_decision(
                session_id="s",
                tool="read_file",
                arg_names="",
                args_hash="a" * 64,
                decision="allow",
                tier="read",
                reason=f"r{i}",
            )
        self.assertTrue(self.ledger.verify()["ok"])
        self.ledger.close()
        raw = self.tmp / "wiped.db"
        _copy_db(self.db, raw)
        con = sqlite3.connect(str(raw))
        con.execute("DROP TRIGGER IF EXISTS decisions_no_delete")
        con.execute("DELETE FROM decisions")
        con.commit()
        con.close()
        wiped = ledger_mod.Ledger(raw)
        try:
            r = wiped.verify()
        finally:
            wiped.close()
        self.assertFalse(r["ok"])
        self.assertIn("wipe", r.get("reason", ""))


class AutoAppendTest(unittest.TestCase):
    """: keputusan penting ter-append otomatis ke audit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-f410-auto-"))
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

    def _audit_kinds(self):
        return [r["kind"] for r in self.eng._audit_or_raise().query(limit=200)]

    def test_deny_auto_appended(self):
        out = self.eng.decide(
            "terminal", {"command": "rm -rf /tmp/x"}, session_id="s-1"
        )
        self.assertIsNotNone(out)
        self.assertEqual(out.get("action"), "block")
        rows = self.eng._audit_or_raise().query(kind="deny")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool"], "terminal")
        self.assertEqual(rows[0]["outcome"], "denied")

    def test_ask_block_auto_appended(self):
        out = self.eng.decide(
            "terminal", {"command": "python3 /tmp/script.py"}, session_id="s-1"
        )
        self.assertIsNotNone(out)
        self.assertEqual(out.get("action"), "block")
        rows = self.eng._audit_or_raise().query(kind="deny")
        self.assertEqual(len(rows), 1)
        self.assertIn("ask", rows[0]["note"])

    def test_allow_not_appended(self):
        out = self.eng.decide("read_file", {"path": "/tmp/note.md"}, session_id="s-1")
        self.assertIsNone(out)
        self.assertEqual(self._audit_kinds(), [])

    def test_grant_used_auto_appended(self):
        args = {"command": "python3 /tmp/script.py"}
        chash = policy_mod.call_hash("terminal", args)
        self.eng._ledger_or_raise().grant(
            tool="terminal",
            call_hash=chash,
            choice="manual",
            rule_key="manual:terminal:test",
            ttl_seconds=900,
        )
        out = self.eng.decide("terminal", args, session_id="s-1")
        self.assertIsNone(out)  # allow via the live grant
        rows = self.eng._audit_or_raise().query(kind="grant_used")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["args_hash"], chash)

    def test_grant_cli_auto_appended(self):
        # grant_cli.py as a script: grant -> audit kind=grant.
        db_path = self.eng.db_path
        self.eng._ledger_or_raise()  # ensure the ledger file exists
        self.eng._audit_or_raise()  # ensure the audit file exists
        for store in (self.eng._audit, self.eng._lessons, self.eng._ledger):
            if store is not None:
                store.close()
        self.eng._audit = None
        self.eng._ledger = None
        proc = subprocess.run(
            [
                sys.executable,
                str(_PLUGIN_SRC / "grant_cli.py"),
                "--db",
                str(db_path),
                "grant",
                "--tool",
                "terminal",
                "--shell-command",
                "python3 /tmp/script.py",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = audit_mod.AuditLog(self.eng.audit_db_path)
        try:
            rows = log.query(kind="grant")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tool"], "terminal")
            self.assertTrue(log.verify()["ok"])
        finally:
            log.close()
        led = ledger_mod.Ledger(db_path)
        try:
            self.assertTrue(led.verify()["ok"])
        finally:
            led.close()


if __name__ == "__main__":
    unittest.main()
