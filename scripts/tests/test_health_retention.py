#!/usr/bin/env python3
"""Health-check + retention scripts (Batch D): fixture profile, no Hermes."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


health = _load("mayo_health_check", "mayo-health-check.py")
retention = _load("mayo_retention", "mayo-retention.py")

NOW = 1_800_000_000.0


def make_profile(base: Path) -> Path:
    profile = base / "profiles" / "mayo"
    (profile / "plugins" / "mayo-observe").mkdir(parents=True)
    (profile / "plugins" / "mayo-observe" / "plugin.yaml").write_text(
        'name: mayo-observe\nversion: "0.3.19"\n'
    )
    (profile / "cron").mkdir(parents=True)
    (profile / "cron" / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "name": "ok-job",
                        "enabled": True,
                        "last_status": "ok",
                        "next_run_at": NOW + 3600,
                    },
                    {
                        "name": "bad-job",
                        "enabled": True,
                        "last_status": "error",
                        "next_run_at": NOW - 10 * 3600,
                    },
                ]
            }
        )
    )
    (profile / "cron" / "ticker_heartbeat").write_text("x")
    import os

    os.utime(profile / "cron" / "ticker_heartbeat", (NOW, NOW))

    ex = profile / "plugin-data" / "mayo-executor"
    ex.mkdir(parents=True)
    conn = sqlite3.connect(ex / "mayo-executor.db")
    conn.executescript(
        "CREATE TABLE tasks(id TEXT, status TEXT, terminal_state TEXT,"
        " updated_at REAL);"
        "CREATE TABLE grant_requests(id INTEGER, status TEXT,"
        " created_at REAL);"
    )
    conn.executemany(
        "INSERT INTO tasks VALUES (?,?,?,?)",
        [
            ("t1", "active", "", NOW - 30 * 86400),  # stale open
            ("t2", "blocked", "", NOW - 86400),
            ("t3", "done", "verified_completion", NOW - 86400),
            ("t4", "done", "reconciled_completion", NOW - 86400),
        ],
    )
    conn.execute(
        "INSERT INTO grant_requests VALUES (1,'pending',?)", (NOW - 5 * 86400,)
    )
    conn.commit()
    conn.close()

    council = profile / "plugin-data" / "mayo-council"
    council.mkdir(parents=True)
    rows = [
        {
            "id": "v1",
            "ts_wib": "2027-01-15T08:00:00+07:00",
            "verdict_payload": {
                "fork_status": "pending",
                "ts_wib": "2027-01-15T08:00:00+07:00",
            },
        },
        {"id": "v2", "verdict_payload": {"fork_status": "done"}},
        {"id": "v3", "verdict_payload": {"fork_status": "failed"}},
    ]
    (council / "council_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows)
    )

    mem = profile / "plugin-data" / "mayo-memory"
    mem.mkdir(parents=True)
    conn = sqlite3.connect(mem / "mayo-memory.db")
    conn.executescript(
        "CREATE TABLE audit(seq INTEGER PRIMARY KEY, prev_hash TEXT,"
        " hash TEXT);"
        "CREATE TABLE claims(id TEXT, scope TEXT, status TEXT,"
        " updated INTEGER);"
    )
    # seq 1 genesis, seq 2 break (known historic in the test), seq 3 ok
    conn.executemany(
        "INSERT INTO audit VALUES (?,?,?)",
        [
            (1, "GENESIS", "h1"),
            (2, "WRONG", "h2"),
            (3, "h2", "h3"),
        ],
    )
    conn.executemany(
        "INSERT INTO claims VALUES (?,?,?,?)",
        [
            ("c1", "proj-a", "deprecated", int(NOW - 200 * 86400)),
            ("c2", "proj-a", "confirmed", int(NOW - 200 * 86400)),
        ],
    )
    conn.commit()
    conn.close()

    obs = profile / "plugin-data" / "mayo-observe"
    obs.mkdir(parents=True)
    conn = sqlite3.connect(obs / "mayo-observe-audit.db")
    conn.execute("CREATE TABLE events(id INTEGER, kind TEXT)")
    conn.executemany(
        "INSERT INTO events VALUES (?,?)", [(1, "auto_approve"), (2, "deny")]
    )
    conn.commit()
    conn.close()
    (obs / "anchors").mkdir()
    anchor = obs / "anchors" / "anchor-2.json"
    anchor.write_text("{}")
    os.utime(anchor, (NOW, NOW))
    (obs / "decisions.db").write_bytes(b"")  # zero-byte debris

    conn = sqlite3.connect(profile / "state.db")
    conn.executescript(
        "CREATE TABLE messages(id INTEGER);"
        "CREATE TABLE sessions(id TEXT);"
        "CREATE TABLE session_model_usage(cost_status TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER,"
        " estimated_cost_usd REAL);"
    )
    conn.executemany(
        "INSERT INTO session_model_usage VALUES (?,?,?,?)",
        [
            ("unknown", 1000, 100, 0.0),
            (None, 500, 50, 0.0),
        ],
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(obs / "mayo-observe-lessons.db")
    conn.executescript(
        "CREATE TABLE lessons(id INTEGER, ts REAL, topic TEXT,"
        " reviewed INTEGER, archived INTEGER);"
    )
    conn.executemany(
        "INSERT INTO lessons VALUES (?,?,?,?,?)",
        [
            (1, NOW - 200 * 86400, "proj-a", 1, 1),  # candidate
            (2, NOW - 200 * 86400, "proj-a", 0, 1),  # unreviewed: keep
            (3, NOW - 86400, "proj-a", 1, 1),  # too new: keep
        ],
    )
    conn.commit()
    conn.close()
    return profile


class Args:
    stale_days = 7.0
    grant_days = 3.0
    fork_hours = 1.0
    lock_minutes = 30.0
    cron_overdue_hours = 2.0
    known_audit_breaks = "2"
    browser_lock: list = []
    warn_input_tokens = 0


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = make_profile(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _by_name(self, report):
        return {c["name"]: c for c in report["checks"]}

    def test_report_flags_each_silent_failure_class(self):
        report = health.run_checks(self.profile, Args(), now=NOW)
        by = self._by_name(report)
        self.assertEqual(by["plugins"]["status"], "ok")
        self.assertEqual(by["plugins"]["versions"]["mayo-observe"], "0.3.19")
        self.assertEqual(by["cron"]["status"], "warn")  # bad-job
        self.assertEqual(by["tasks"]["status"], "warn")  # stale+grant
        self.assertEqual(by["tasks"]["done_verified"], 1)
        self.assertEqual(by["tasks"]["done_reconciled"], 1)
        self.assertIn("reconciled", by["tasks"]["detail"])
        self.assertEqual(by["council"]["status"], "warn")  # stale pending
        self.assertEqual(by["council"]["done"], 1)
        self.assertEqual(by["council"]["failed"], 1)
        # known historic break = warn with annotation, NOT critical
        self.assertEqual(by["audit"]["status"], "warn")
        self.assertEqual(by["audit"]["known_historic_breaks"], [2])
        self.assertEqual(by["audit"]["new_breaks"], [])
        self.assertEqual(by["browser_lock"]["status"], "unknown")
        self.assertEqual(by["state_files"]["status"], "warn")  # 0-byte db
        self.assertEqual(by["usage_cost"]["cost_unknown_rows"], 2)
        self.assertIn("UNKNOWN", by["usage_cost"]["detail"])
        self.assertEqual(report["overall"], "warn")

    def test_new_audit_break_is_critical(self):
        args = Args()
        args.known_audit_breaks = ""  # break at seq 2 now unannotated
        report = health.run_checks(self.profile, args, now=NOW)
        by = self._by_name(report)
        self.assertEqual(by["audit"]["status"], "critical")
        self.assertEqual(report["overall"], "critical")

    def test_stale_browser_lock_and_cost_cap_warn(self):
        lock = Path(self.tmp.name) / "browser.lock"
        lock.write_text("held")
        import os

        os.utime(lock, (NOW - 7200, NOW - 7200))
        args = Args()
        args.browser_lock = [str(lock)]
        args.warn_input_tokens = 100
        report = health.run_checks(self.profile, args, now=NOW)
        by = self._by_name(report)
        self.assertEqual(by["browser_lock"]["status"], "warn")
        self.assertEqual(by["usage_cost"]["status"], "warn")

    def test_main_exit_codes_and_no_notify_by_default(self):
        # No --known-audit-breaks annotation: the fixture break is a
        # NEW break from the CLI's view -> critical exit, nothing sent.
        rc = health.main(["--profile-dir", str(self.profile), "--dry-run"])
        self.assertEqual(rc, 2)


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = make_profile(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_counts_and_changes_nothing(self):
        rep = retention.report(self.profile, 180, "", now=NOW)
        self.assertEqual(rep["lessons"]["purge_candidates"], 1)
        self.assertEqual(rep["claims"]["purge_candidates_index_only"], 1)
        self.assertIn("never", rep["transcripts"]["purge"])
        rep2 = retention.report(self.profile, 180, "proj-a", now=NOW)
        self.assertEqual(rep2["lessons"]["purge_candidates"], 1)
        rep3 = retention.report(self.profile, 180, "other", now=NOW)
        self.assertEqual(rep3["lessons"]["purge_candidates"], 0)

    def test_apply_requires_backup_and_keeps_unreviewed(self):
        rc = retention.main(["--profile-dir", str(self.profile), "--apply"])
        self.assertEqual(rc, 2)
        backup = Path(self.tmp.name) / "backup"
        result = retention.apply_purge(self.profile, 180, "", backup, now=NOW)
        self.assertEqual(result["lessons_deleted"], 1)
        self.assertEqual(result["claims_index_deleted"], 1)
        self.assertTrue((backup / "mayo-observe-lessons.db").is_file())
        rep = retention.report(self.profile, 180, "", now=NOW)
        self.assertEqual(rep["lessons"]["total"], 2)  # unreviewed+new kept


if __name__ == "__main__":
    unittest.main(verbosity=2)
