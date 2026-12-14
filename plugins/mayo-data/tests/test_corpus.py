"""Unit tests mayo-data (modul corpus) — stdlib unittest only, no Hermes, no network.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Covers: decide() matrix (every rejection reason), import of a mixed
mining batch (live-dom stored, web_search + scraper provenance
rejected, DM url / too-short / no-url rejected), dedup by content
hash AND by (platform, post_id), idempotent re-import, day/total
caps, JSONL export import (+ DM-filename guard + provenance/platform
mismatch), FTS5 proof query, stats, and the post_tool_call hook
(auto-capture on mining_collect success, fail-soft on everything
else). No live browser, no gateway, no profile files.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

# Load the plugin package under a synthetic importable name (the dir
# name has a hyphen, so plain `import mayo-corpus` is impossible).
spec = importlib.util.spec_from_file_location(
    "mayo_data", _PLUGIN / "__init__.py", submodule_search_locations=[str(_PLUGIN)]
)
mayo_data = importlib.util.module_from_spec(spec)
sys.modules["mayo_data"] = mayo_data
spec.loader.exec_module(mayo_data)

import corpus  # noqa: E402


def _item(url, text, provenance="live-dom", **kw):
    d = {"url": url, "text": text, "provenance": provenance}
    d.update(kw)
    return d


LONG = "Postingan tentang kopi tubruk yang diseduh pelan di pagi hari."


def _today_wib() -> str:
    """Today in Asia/Jakarta time. The moved_at_wib default comes from
    the running clock, so date tests must not hardcode a day; the
    original test failed once the date rolled over."""
    from datetime import datetime, timezone, timedelta

    return (datetime.now(timezone(timedelta(hours=7)))).strftime("%Y-%m-%d")


LONGER = (
    "Belajar bahasa Jepang dari nol sampai bisa baca manga tanpa "
    "kamus, satu halaman setiap malam sebelum tidur."
)


class DecideTest(unittest.TestCase):
    def test_accept_live_dom(self):
        self.assertIsNone(
            corpus.decide(_item("https://x.com/a/status/123", LONG), "x", "read")
        )

    def test_accept_export(self):
        self.assertIsNone(
            corpus.decide(
                _item("https://x.com/a/status/123", LONG, "export-x"), "x", ""
            )
        )

    def test_reject_provenance_other(self):
        for prov in ("", "web_search", "unknown"):
            self.assertEqual(
                corpus.decide(
                    _item("https://x.com/a/status/1", LONG, prov), "x", "read"
                ),
                "provenance_other",
            )

    def test_reject_provenance_forbidden_tripwire(self):
        # Tripwire: anything naming a scraper-extension/digest
        # pipeline is refused explicitly, never silently accepted.
        # The marker strings below are functional matching data.
        for prov in (
            "scraper-extension",
            "extension-v1",
            "internal-digest",
            "digest",
            "bridge",
        ):
            self.assertEqual(
                corpus.decide(
                    _item("https://x.com/a/status/1", LONG, prov), "x", "read"
                ),
                "provenance_forbidden",
            )

    def test_reject_platform_unknown(self):
        self.assertEqual(
            corpus.decide(_item("https://example.com/p/1", LONG), "tiktok", "read"),
            "platform_unknown",
        )

    def test_reject_dm_action_and_url(self):
        self.assertEqual(
            corpus.decide(_item("https://x.com/a/status/1", LONG), "x", "dm"),
            "action_forbidden",
        )
        self.assertEqual(
            corpus.decide(_item("https://x.com/messages/123", LONG), "x", "read"),
            "dm_url",
        )
        self.assertEqual(
            corpus.decide(
                _item("https://www.facebook.com/messages/t/1", LONG), "facebook", "read"
            ),
            "dm_url",
        )

    def test_reject_no_url_and_too_short(self):
        self.assertEqual(corpus.decide(_item("", LONG), "x", "read"), "no_url")
        self.assertEqual(
            corpus.decide(_item("https://x.com/a/status/1", "ok"), "x", "read"),
            "too_short",
        )
        self.assertEqual(
            corpus.decide(_item("https://x.com/a/status/1", "   "), "x", "read"),
            "too_short",
        )


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-test-"))
        self.db = self.tmp / "corpus.db"
        self.conn = corpus.connect(self.db)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _batch(
        self, items, platform="x", action="read", batch_id="2026-12-03-test00000001"
    ):
        return {
            "batch_id": batch_id,
            "platform": platform,
            "action": action,
            "topic": "kopi",
            "items": items,
        }

    def test_mixed_batch_honest_counts(self):
        items = [
            _item("https://x.com/a/status/111", LONG),  # store
            _item("https://x.com/b/status/222", LONGER),  # store
            _item("https://x.com/c/status/333", LONG, "web_search"),  # prov_other
            _item("https://x.com/d/status/444", LONG, "scraper-extension"),  # forbidden
            _item("https://x.com/messages/555", LONG),  # dm_url
            _item("https://x.com/e/status/666", "ok"),  # too_short
            _item("", LONG),  # no_url
        ]
        out = corpus.import_batch_dict(self.conn, self._batch(items))
        self.assertEqual(out["stored"], 2)
        self.assertEqual(out["received"], 7)
        self.assertEqual(
            out["rejected"],
            {
                "provenance_other": 1,
                "provenance_forbidden": 1,
                "dm_url": 1,
                "too_short": 1,
                "no_url": 1,
            },
        )
        st = corpus.stats(self.conn)
        self.assertEqual(st["total_posts"], 2)
        self.assertEqual(st["by_platform"], {"x": 2})
        self.assertEqual(st["by_provenance"], {"live-dom": 2})
        self.assertTrue(st["fts_matches_posts"])

    def test_dedup_by_hash(self):
        items = [
            _item("https://x.com/a/status/111", LONG),
            _item("https://x.com/a/status/111", LONG + " "),
        ]
        out = corpus.import_batch_dict(
            self.conn, self._batch(items, batch_id="2026-12-03-duphash01")
        )
        self.assertEqual((out["stored"], out["duplicates"]), (1, 1))

    def test_dedup_by_post_id_across_url_forms(self):
        # Different text, differently shaped url (query string) — same post_id.
        first = corpus.import_batch_dict(
            self.conn,
            self._batch(
                [_item("https://x.com/a/status/777", LONG)],
                batch_id="2026-12-03-pid0000001",
            ),
        )
        second = corpus.import_batch_dict(
            self.conn,
            self._batch(
                [_item("https://x.com/a/status/777?s=20&t=abc", LONGER)],
                batch_id="2026-12-03-pid0000002",
            ),
        )
        self.assertEqual(first["stored"], 1)
        self.assertEqual((second["stored"], second["duplicates"]), (0, 1))
        row = self.conn.execute("SELECT text, seen_count FROM posts").fetchone()
        self.assertEqual(row[0], LONG)  # first-seen menang
        self.assertEqual(row[1], 2)

    def test_idempotent_reimport(self):
        data = self._batch([_item("https://x.com/a/status/111", LONG)])
        first = corpus.import_batch_dict(self.conn, data)
        second = corpus.import_batch_dict(self.conn, data)
        self.assertFalse(first["already_imported"])
        self.assertTrue(second["already_imported"])
        self.assertEqual((second["stored"], second["duplicates"]), (1, 0))
        self.assertEqual(corpus.stats(self.conn)["total_posts"], 1)

    def test_day_cap_enforced_and_counted(self):
        old = corpus.MAX_POSTS_PER_DAY
        corpus.MAX_POSTS_PER_DAY = 2
        try:
            items = [
                _item(f"https://x.com/a/status/{100 + i}", f"{LONG} nomor {i}")
                for i in range(4)
            ]
            out = corpus.import_batch_dict(self.conn, self._batch(items))
            self.assertEqual(out["stored"], 2)
            self.assertEqual(out["rejected"], {"cap_day": 2})
            self.assertEqual(corpus.stats(self.conn)["caps"]["remaining_today"], 0)
        finally:
            corpus.MAX_POSTS_PER_DAY = old

    def test_total_cap_enforced(self):
        old = corpus.MAX_POSTS_TOTAL
        corpus.MAX_POSTS_TOTAL = 1
        try:
            items = [
                _item("https://x.com/a/status/111", LONG),
                _item("https://x.com/b/status/222", LONGER),
            ]
            out = corpus.import_batch_dict(self.conn, self._batch(items))
            self.assertEqual(out["stored"], 1)
            self.assertEqual(out["rejected"], {"cap_total": 1})
        finally:
            corpus.MAX_POSTS_TOTAL = old

    def test_batch_limits(self):
        with self.assertRaises(corpus.CorpusError):
            corpus.import_batch_dict(self.conn, self._batch([]))
        big = [_item(f"https://x.com/a/status/{i}", LONG) for i in range(201)]
        with self.assertRaises(corpus.CorpusError):
            corpus.import_batch_dict(self.conn, self._batch(big))

    def test_fts_proof_query(self):
        corpus.import_batch_dict(
            self.conn,
            self._batch(
                [
                    _item(
                        "https://x.com/a/status/111",
                        "Rahasia kopi tubruk khas warung pinggir jalan",
                    )
                ]
            ),
        )
        hit = corpus.fts_check(self.conn, "tubruk")
        self.assertEqual(len(hit["hits"]), 1)
        self.assertEqual(hit["hits"][0]["platform"], "x")
        miss = corpus.fts_check(self.conn, "kata-yang-tidak-ada-di-mana")
        self.assertEqual(miss["hits"], [])

    def test_group_attribution_survives(self):
        corpus.import_batch_dict(
            self.conn,
            self._batch(
                [
                    _item(
                        "https://www.facebook.com/groups/abc/posts/999",
                        LONG,
                        author_name="Nilna Hany",
                        group_name="AI Creator Hub ID",
                        group_slug="1234567890123456",
                    )
                ],
                platform="facebook",
                batch_id="2026-12-03-grp0000001",
            ),
        )
        row = self.conn.execute(
            "SELECT author_name, group_name, group_slug, post_id FROM posts"
        ).fetchone()
        self.assertEqual(
            row, ("Nilna Hany", "AI Creator Hub ID", "1234567890123456", "999")
        )


class JsonlExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-export-"))
        self.db = self.tmp / "corpus.db"
        self.conn = corpus.connect(self.db)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, lines):
        p = self.tmp / name
        p.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines),
            encoding="utf-8",
        )
        return p

    def test_export_x_accepted(self):
        p = self._write(
            "likes.jsonl",
            [
                {
                    "url": "https://x.com/a/status/111",
                    "text": LONG,
                    "author_name": "A",
                    "created_at": "2026-11-01T10:00:00Z",
                },
                {"url": "https://x.com/b/status/222", "text": LONGER},
            ],
        )
        out = corpus.import_jsonl(self.conn, p, "x", "export-x")
        self.assertEqual(out["stored"], 2)
        st = corpus.stats(self.conn)
        self.assertEqual(st["by_provenance"], {"export-x": 2})
        self.assertTrue(st["fts_matches_posts"])

    def test_dm_filename_refused(self):
        p = self._write(
            "direct_messages.js.jsonl",
            [{"url": "https://x.com/a/status/111", "text": LONG}],
        )
        with self.assertRaises(corpus.CorpusError):
            corpus.import_jsonl(self.conn, p, "x", "export-x")
        self.assertEqual(corpus.stats(self.conn)["total_posts"], 0)

    def test_provenance_platform_mismatch(self):
        p = self._write(
            "likes.jsonl", [{"url": "https://x.com/a/status/111", "text": LONG}]
        )
        with self.assertRaises(corpus.CorpusError):
            corpus.import_jsonl(self.conn, p, "threads", "export-x")
        with self.assertRaises(corpus.CorpusError):
            corpus.import_jsonl(self.conn, p, "x", "export-facebook")
        with self.assertRaises(corpus.CorpusError):
            corpus.import_jsonl(self.conn, p, "x", "live-dom")


class HookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-hook-"))
        self.db = self.tmp / "corpus.db"
        # Raw batch file at the guarded mining/raw path.
        self.batch_dir = self.tmp / "vault" / "mining" / "raw" / "2026-12-03"
        self.batch_dir.mkdir(parents=True)
        self.batch = {
            "batch_id": "2026-12-03-hook0000001",
            "platform": "threads",
            "action": "read",
            "topic": "kopi",
            "collected_on": "2026-12-03",
            "items": [
                {
                    "url": "https://www.threads.com/t/abc123",
                    "text": LONG,
                    "provenance": "live-dom",
                    "author_name": "Budi",
                },
                {
                    "url": "https://www.threads.com/t/def456",
                    "text": LONGER,
                    "provenance": "web_search",
                },
            ],
        }
        (self.batch_dir / "2026-12-03-hook0000001.json").write_text(
            json.dumps(self.batch, ensure_ascii=False), encoding="utf-8"
        )
        self._orig = mayo_data.resolve_live_db_path
        mayo_data.resolve_live_db_path = lambda: self.db

    def tearDown(self):
        mayo_data.resolve_live_db_path = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hook_imports_on_mining_collect_success(self):
        result = json.dumps(
            {
                "ok": True,
                "batch_id": "2026-12-03-hook0000001",
                "path": str(self.batch_dir / "2026-12-03-hook0000001.json"),
            }
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect", result=result, status="success"
        )
        conn = corpus.connect(self.db)
        try:
            st = corpus.stats(conn)
            self.assertEqual(st["total_posts"], 1)  # live-dom only
            self.assertEqual(st["rejected_by_reason"], {"provenance_other": 1})
        finally:
            conn.close()

    def test_hook_ignores_other_tools_and_failures(self):
        result = json.dumps(
            {
                "ok": True,
                "batch_id": "2026-12-03-hook0000001",
                "path": str(self.batch_dir / "2026-12-03-hook0000001.json"),
            }
        )
        # Other tools, error status, failed results, non-JSON
        # results: all silent, no raise, nothing written.
        mayo_data._on_post_tool_call(
            tool_name="memory_recall", result=result, status="success"
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect", result=result, status="error"
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect",
            result=json.dumps({"ok": False, "error": "deny"}),
            status="success",
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect", result="bukan json", status="success"
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect", result=None, status="success"
        )
        self.assertFalse(self.db.exists())

    def test_hook_refuses_path_outside_mining_raw(self):
        evil = self.tmp / "evil.json"
        evil.write_text(json.dumps(self.batch), encoding="utf-8")
        result = json.dumps(
            {"ok": True, "batch_id": "2026-12-03-hook0000001", "path": str(evil)}
        )
        mayo_data._on_post_tool_call(
            tool_name="mining_collect", result=result, status="success"
        )
        self.assertFalse(self.db.exists())


class CliTest(unittest.TestCase):
    def test_cli_stats_and_check(self):
        tmp = Path(tempfile.mkdtemp(prefix="corpus-cli-"))
        try:
            db = tmp / "c.db"
            conn = corpus.connect(db)
            corpus.import_batch_dict(
                conn,
                {
                    "batch_id": "2026-12-03-cli00000001",
                    "platform": "x",
                    "action": "read",
                    "topic": "",
                    "items": [
                        {
                            "url": "https://x.com/a/status/1",
                            "text": LONG,
                            "provenance": "live-dom",
                        }
                    ],
                },
            )
            conn.close()
            env = dict(os.environ)
            env["PYTHONPATH"] = str(_PLUGIN)
            out = subprocess.run(
                [sys.executable, str(_PLUGIN / "cli.py"), "--db", str(db), "stats"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["total_posts"], 1)
            out = subprocess.run(
                [
                    sys.executable,
                    str(_PLUGIN / "cli.py"),
                    "--db",
                    str(db),
                    "check",
                    "--query",
                    "tubruk",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(len(json.loads(out.stdout)["hits"]), 1)
            # --db is required: without it exit 2, no silent fallback.
            out = subprocess.run(
                [sys.executable, str(_PLUGIN / "cli.py"), "stats"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(out.returncode, 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MiningClaimsTest(unittest.TestCase):
    """mining_claims table + store_claims(): new mined claims are
    recorded in the corpus, not the vault. Columns: claim_id,
    batch_id, platform, host, subject, body, evidence_url, confidence,
    council_verdicts, moved_at_wib, memory_status. The posts (v1)
    schema is untouched."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-claims-"))
        self.db = self.tmp / "corpus.db"
        self.conn = corpus.connect(self.db)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _claim(self, **kw):
        d = {
            "claim_id": "mining:2026-12-06-abc123#1",
            "batch_id": "2026-12-06-abc123",
            "platform": "x",
            "host": "whatisthelatest.ai",
            "subject": "GPT-6.2 Cyber (revised)",
            "body": "OpenAI merilis model penalaran baru.",
            "evidence_url": "https://whatisthelatest.ai/top-10/",
            "confidence": 0.7,
            "council_verdicts": "c-20261206-070000-aaaaaaaa:APPROVE",
            "memory_status": "corpus-only",
        }
        d.update(kw)
        return d

    def test_store_claims_writes_all_columns(self):
        out = corpus.store_claims(self.conn, [self._claim()])
        self.assertEqual((out["stored"], out["duplicates"]), (1, 0))
        self.assertEqual(out["received"], 1)
        self.assertEqual(
            out["outcomes"],
            [
                {
                    "claim_id": "mining:2026-12-06-abc123#1",
                    "decision": "stored",
                }
            ],
        )
        row = self.conn.execute(
            "SELECT claim_id, batch_id, platform, host, subject, body, "
            "evidence_url, confidence, council_verdicts, moved_at_wib, "
            "memory_status FROM mining_claims"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "mining:2026-12-06-abc123#1")
        self.assertEqual(row[1], "2026-12-06-abc123")
        self.assertEqual(row[2], "x")
        self.assertEqual(row[3], "whatisthelatest.ai")
        self.assertEqual(row[4], "GPT-6.2 Cyber (revised)")
        self.assertEqual(row[5], "OpenAI merilis model penalaran baru.")
        self.assertEqual(row[6], "https://whatisthelatest.ai/top-10/")
        self.assertAlmostEqual(row[7], 0.7)
        self.assertEqual(row[8], "c-20261206-070000-aaaaaaaa:APPROVE")
        self.assertTrue(str(row[9]).startswith(_today_wib()), row)
        self.assertEqual(row[10], "corpus-only")

    def test_store_claims_creates_table_on_fresh_db(self):
        # The posts schema (v1) has no mining_claims; the claim
        # writer creates it (CREATE TABLE IF NOT EXISTS).
        self.assertIsNone(
            self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='mining_claims'"
            ).fetchone()
        )
        corpus.store_claims(self.conn, [self._claim()])
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='mining_claims'"
            ).fetchone()
        )

    def test_store_claims_duplicate_keeps_first_seen(self):
        first = self._claim()
        corpus.store_claims(self.conn, [first])
        out = corpus.store_claims(
            self.conn, [self._claim(body="ISI BERBEDA YANG TIDAK BOLEH MENIMPA")]
        )
        self.assertEqual((out["stored"], out["duplicates"]), (0, 1))
        self.assertEqual(
            out["outcomes"],
            [{"claim_id": first["claim_id"], "decision": "duplicate"}],
        )
        row = self.conn.execute(
            "SELECT body FROM mining_claims WHERE claim_id = ?",
            (first["claim_id"],),
        ).fetchone()
        self.assertEqual(row[0], first["body"])

    def test_store_claims_requires_claim_id_and_batch_id(self):
        with self.assertRaises(corpus.CorpusError):
            corpus.store_claims(self.conn, [self._claim(claim_id="")])
        with self.assertRaises(corpus.CorpusError):
            corpus.store_claims(self.conn, [self._claim(batch_id="")])
        with self.assertRaises(corpus.CorpusError):
            corpus.store_claims(self.conn, [])

    def test_store_claims_defaults_moved_at_and_status(self):
        c = self._claim()
        c["moved_at_wib"] = ""
        c["memory_status"] = ""
        c["council_verdicts"] = ""
        out = corpus.store_claims(self.conn, [c])
        self.assertEqual(out["stored"], 1)
        row = self.conn.execute(
            "SELECT moved_at_wib, memory_status, council_verdicts FROM mining_claims"
        ).fetchone()
        self.assertTrue(str(row[0]).startswith(_today_wib()), row)
        self.assertEqual(row[1], "corpus-only")
        self.assertEqual(row[2], "")

    def test_claims_stats_counts(self):
        corpus.store_claims(
            self.conn,
            [
                self._claim(),
                self._claim(
                    claim_id="mining:2026-12-06-abc123#2",
                    platform="threads",
                    host="threads.net",
                    memory_status="deprecated",
                ),
            ],
        )
        st = corpus.claims_stats(self.conn)
        self.assertEqual(st["total_claims"], 2)
        self.assertEqual(st["by_platform"], {"threads": 1, "x": 1})
        self.assertEqual(st["by_memory_status"], {"corpus-only": 1, "deprecated": 1})

    def test_posts_schema_untouched(self):
        # SCHEMA_VERSION stays 1; posts/rejections tables unchanged.
        corpus.store_claims(self.conn, [self._claim()])
        schema = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        self.assertEqual(int(schema), 1)
        st = corpus.stats(self.conn)
        self.assertEqual(st["schema_version"], 1)
        self.assertEqual(st["total_posts"], 0)


# The mining_claims schema before attribution columns existed (11
# columns, no group_name/author_name), used to prove the ALTER TABLE
# migration runs over an already-existing old table.
_OLD_MINING_CLAIMS_DDL = """
CREATE TABLE mining_claims(
  claim_id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  host TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  evidence_url TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0.0,
  council_verdicts TEXT NOT NULL DEFAULT '',
  moved_at_wib TEXT NOT NULL,
  memory_status TEXT NOT NULL DEFAULT 'corpus-only'
)
"""

# A live-table shape from an external migration: the 11 repo columns
# plus `evidence` and `notes`, both without defaults. Attribution
# backfill must work over this shape, where group/author information
# lives only in the `evidence` column.
_LIVE_MINING_CLAIMS_DDL = """
CREATE TABLE mining_claims(
  claim_id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  host TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  evidence_url TEXT NOT NULL DEFAULT '',
  evidence TEXT,
  confidence REAL NOT NULL DEFAULT 0.0,
  council_verdicts TEXT NOT NULL DEFAULT '',
  moved_at_wib TEXT NOT NULL,
  memory_status TEXT NOT NULL DEFAULT 'corpus-only',
  notes TEXT
)
"""


class MiningClaimsAttributionTest(unittest.TestCase):
    """group_name/author_name columns plus deterministic backfill
    from the `[grup: ...]` / `[oleh: ...]` evidence markers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-attr-"))
        self.db = self.tmp / "corpus.db"
        self.conn = corpus.connect(self.db)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cols(self):
        return [c[1] for c in self.conn.execute("PRAGMA table_info(mining_claims)")]

    def test_schema_adds_attribution_columns_idempotent(self):
        # Old table (11 columns) plus one row, as in a pre-attribution DB.
        self.conn.executescript(_OLD_MINING_CLAIMS_DDL)
        self.conn.execute(
            "INSERT INTO mining_claims(claim_id, batch_id, subject, "
            "moved_at_wib) VALUES (?, ?, ?, ?)",
            ("mining:2026-12-03-old#1", "2026-12-03-old", "Lama", "2026-12-03"),
        )
        self.conn.commit()
        self.assertNotIn("group_name", self._cols())
        self.assertNotIn("author_name", self._cols())
        corpus._ensure_mining_claims(self.conn)
        self.assertIn("group_name", self._cols())
        self.assertIn("author_name", self._cols())
        # Second call = no-op (no error, no duplicate columns).
        corpus._ensure_mining_claims(self.conn)
        self.assertEqual(self._cols().count("group_name"), 1)
        self.assertEqual(self._cols().count("author_name"), 1)
        row = self.conn.execute(
            "SELECT subject, group_name, author_name FROM mining_claims"
        ).fetchone()
        self.assertEqual(row, ("Lama", "", ""))

    def test_store_claims_writes_group_and_author(self):
        out = corpus.store_claims(
            self.conn,
            [
                {
                    "claim_id": "mining:2026-12-06-attr#1",
                    "batch_id": "2026-12-06-attr",
                    "platform": "facebook",
                    "subject": "Example Author",
                    "body": "Pakai akun Email yang banyak.",
                    "group_name": "AI Creator Hub ID 🇮🇩",
                    "author_name": "Example Author",
                },
                {
                    "claim_id": "mining:2026-12-06-attr#2",
                    "batch_id": "2026-12-06-attr",
                    "platform": "x",
                    "subject": "Judul tanpa atribusi",
                    "body": "Isi tanpa grup/author.",
                },
            ],
        )
        self.assertEqual((out["stored"], out["duplicates"]), (2, 0))
        rows = self.conn.execute(
            "SELECT claim_id, group_name, author_name FROM mining_claims "
            "ORDER BY claim_id"
        ).fetchall()
        self.assertEqual(
            rows[0],
            (
                "mining:2026-12-06-attr#1",
                "AI Creator Hub ID 🇮🇩",
                "Example Author",
            ),
        )
        self.assertEqual(rows[1][1:], ("", ""))

    def _live_row(self, claim_id, evidence, group="", author=""):
        self.conn.execute(
            "INSERT INTO mining_claims(claim_id, batch_id, platform, "
            "subject, body, evidence_url, evidence, moved_at_wib, "
            "memory_status, group_name, author_name) "
            "VALUES (?, ?, 'facebook', ?, '', '', ?, "
            "'2026-12-03', 'deprecated', ?, ?)",
            (claim_id, "2026-12-03-mig", "Subjek " + claim_id, evidence, group, author),
        )

    def test_backfill_from_evidence_markers(self):
        self.conn.executescript(_LIVE_MINING_CLAIMS_DDL)
        # Like the real deploy: ensure adds the attribution
        # columns first, then backfill works on the existing
        # migrated rows.
        corpus._ensure_mining_claims(self.conn)
        self._live_row(
            "semantic/ahmad-warno--has-mined-insight",
            "2026-12-03-965ef4539bc0#10 [grup: AI Creator Hub ID 🇮🇩 / "
            "1234567890123456] [oleh: Example Author]",
        )
        self._live_row(
            "semantic/samplego--has-mined-insight",
            "2026-12-04-d585e8bfac52#16 https://x.com/sample_handle/status/1 "
            "[oleh: SampleGo @sample_handle]",
        )
        self._live_row(
            "semantic/adaro--has-mined-insight",
            "2026-12-03-b292d00213e8#1 https://x.com/Stockbit/status/1",
        )
        self.conn.commit()
        out = corpus.backfill_claim_attribution(self.conn)
        self.assertEqual(out["updated"], 2)
        self.assertEqual(out["examined"], 3)
        rows = {
            r[0]: (r[1], r[2])
            for r in self.conn.execute(
                "SELECT claim_id, group_name, author_name FROM mining_claims"
            )
        }
        self.assertEqual(
            rows["semantic/ahmad-warno--has-mined-insight"],
            ("AI Creator Hub ID 🇮🇩", "Example Author"),
        )
        # The " @handle" suffix is dropped — author only, no fabrication.
        self.assertEqual(rows["semantic/samplego--has-mined-insight"], ("", "SampleGo"))
        # No marker -> empty (do NOT guess from the subject).
        self.assertEqual(rows["semantic/adaro--has-mined-insight"], ("", ""))
        # Idempotent: a second run changes nothing.
        out2 = corpus.backfill_claim_attribution(self.conn)
        self.assertEqual(out2["updated"], 0)

    def test_backfill_never_overwrites(self):
        self.conn.executescript(_LIVE_MINING_CLAIMS_DDL)
        corpus._ensure_mining_claims(self.conn)
        self._live_row(
            "semantic/sudah-ada--has-mined-insight",
            "2026-12-03-x#1 [grup: Grup Lain] [oleh: Orang Lain]",
            group="Grup Sudah Ada",
            author="Orang Sudah Ada",
        )
        self.conn.commit()
        out = corpus.backfill_claim_attribution(self.conn)
        self.assertEqual(out["updated"], 0)
        row = self.conn.execute(
            "SELECT group_name, author_name FROM mining_claims"
        ).fetchone()
        self.assertEqual(row, ("Grup Sudah Ada", "Orang Sudah Ada"))

    def test_claims_stats_reports_attribution(self):
        corpus.store_claims(
            self.conn,
            [
                {
                    "claim_id": "mining:2026-12-06-attr#1",
                    "batch_id": "2026-12-06-attr",
                    "platform": "facebook",
                    "subject": "Dengan grup",
                    "body": "x",
                    "group_name": "AI Creator Hub ID 🇮🇩",
                    "author_name": "Seseorang",
                },
                {
                    "claim_id": "mining:2026-12-06-attr#2",
                    "batch_id": "2026-12-06-attr",
                    "platform": "x",
                    "subject": "Tanpa grup",
                    "body": "y",
                },
            ],
        )
        st = corpus.claims_stats(self.conn)
        self.assertEqual(st["total_claims"], 2)
        self.assertEqual(st["attributed"]["with_group_name"], 1)
        self.assertEqual(st["attributed"]["with_author_name"], 1)


class SearchClaimsTest(unittest.TestCase):
    """search_claims: whole words, and every token must match.

    Regression: a query with one absent token plus common words once
    returned claims through substring OR matching, where a short
    common token matched inside longer names and everywhere else. The
    correct rule is whole words plus AND."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="corpus-search-"))
        self.db = self.tmp / "corpus.db"
        self.conn = corpus.connect(self.db)
        corpus.store_claims(
            self.conn,
            [
                {
                    "claim_id": "semantic/adaro-dividen--has-mined-insight",
                    "batch_id": "2026-12-03-b292d00213e8",
                    "platform": "x",
                    "subject": "Adaro dividen interim 2026",
                    "body": "Cum dividen di pasar reguler pada 3 Desember 2026.",
                },
                {
                    "claim_id": "semantic/teh-melati--has-mined-insight",
                    "batch_id": "2026-12-03-b292d00213e8",
                    "platform": "x",
                    "subject": "Teh melati",
                    "body": "Teh melati wangi bila diseduh tiga menit.",
                },
            ],
        )

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_substring_does_not_match(self):
        # "ada" is not a whole word in any claim ("Adaro" != "ada").
        self.assertEqual(corpus.search_claims(self.conn, "ada"), [])

    def test_missing_token_returns_nothing(self):
        self.assertEqual(corpus.search_claims(self.conn, "zzzqqq tidak ada"), [])
        self.assertEqual(corpus.search_claims(self.conn, "dividen zzzqqq"), [])

    def test_all_tokens_must_match(self):
        rows = corpus.search_claims(self.conn, "dividen interim")
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["claim_id"], "semantic/adaro-dividen--has-mined-insight"
        )
        rows = corpus.search_claims(self.conn, "teh melati")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["claim_id"], "semantic/teh-melati--has-mined-insight")

    def test_empty_query_rejected(self):
        with self.assertRaises(corpus.CorpusError):
            corpus.search_claims(self.conn, "   ")


if __name__ == "__main__":
    unittest.main()
