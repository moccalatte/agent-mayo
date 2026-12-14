#!/usr/bin/env python3
"""Grant-request expiry + dedup tests (executor 0.1.26).

Smart auto-approve companion: pending grant requests expire after a
TTL (bookkeeping only — expiry never grants the call), identical
pending requests de-duplicate at record time, and pre-existing
duplicates close keeping the oldest.
"""

import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_expiry"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns

from mayo_executor_pkg_expiry import store as store_mod  # noqa: E402


class GrantExpiryDedupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ex.db")
        self.store = store_mod.Store(self.db, grant_request_ttl_seconds=3600)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _backdate(self, req_id, seconds):
        self.store.conn.execute(
            "UPDATE grant_requests SET created_at=? WHERE id=?",
            (time.time() - seconds, req_id),
        )
        self.store.conn.commit()

    def test_identical_pending_deduped_at_record(self):
        a = self.store.record_grant_request("s1", "t1", "terminal", args_hash="h1")
        b = self.store.record_grant_request("s2", "t2", "terminal", args_hash="h1")
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.pending_grant_requests(limit=50)), 1)
        # A different call still records.
        c = self.store.record_grant_request("s1", "t1", "terminal", args_hash="h2")
        self.assertNotEqual(a, c)

    def test_stale_expires_on_read(self):
        old = self.store.record_grant_request("s1", "t1", "terminal", args_hash="old")
        fresh = self.store.record_grant_request("s1", "t1", "terminal", args_hash="new")
        self._backdate(old, 7200)
        pending = self.store.pending_grant_requests(limit=50)
        self.assertEqual([r["id"] for r in pending], [fresh])
        row = self.store.get_grant_request(old)
        self.assertEqual(row["status"], "expired")
        self.assertIsNotNone(row["resolved_at"])

    def test_expired_identical_can_record_again(self):
        a = self.store.record_grant_request("s1", "t1", "terminal", args_hash="h1")
        self._backdate(a, 7200)
        b = self.store.record_grant_request("s1", "t1", "terminal", args_hash="h1")
        self.assertNotEqual(a, b)
        self.assertEqual(self.store.get_grant_request(a)["status"], "expired")

    def test_ttl_zero_disables_expiry(self):
        store = store_mod.Store(self.db, grant_request_ttl_seconds=0)
        try:
            rid = store.record_grant_request("s1", "t1", "terminal", args_hash="z1")
            store.conn.execute(
                "UPDATE grant_requests SET created_at=? WHERE id=?",
                (time.time() - 999999, rid),
            )
            store.conn.commit()
            self.assertEqual(store.expire_stale_grant_requests(), 0)
            self.assertEqual(store.get_grant_request(rid)["status"], "pending")
        finally:
            store.close()

    def test_dedupe_existing_keeps_oldest(self):
        # Insert duplicates directly (pre-0.1.26 backlog shape).
        now = time.time()
        for i in range(3):
            self.store.conn.execute(
                "INSERT INTO grant_requests (session_id, task_id, tool,"
                " args_sig, args_hash, note, created_at)"
                " VALUES ('s','t','terminal','sig','hdup','',?)",
                (now - 100 + i,),
            )
        self.store.conn.commit()
        closed = self.store.dedupe_pending_grant_requests()
        self.assertEqual(closed, 2)
        pending = self.store.pending_grant_requests(limit=50)
        self.assertEqual(len(pending), 1)
        summary = self.store.grant_summary()
        self.assertEqual(summary["by_status"].get("duplicate"), 2)

    def test_summary_expires_stale(self):
        rid = self.store.record_grant_request("s1", "t1", "terminal", args_hash="s9")
        self._backdate(rid, 7200)
        summary = self.store.grant_summary()
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["by_status"].get("expired"), 1)


if __name__ == "__main__":
    unittest.main()
