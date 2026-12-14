"""Offline unit tests for the profile-scrape module.

The fake store below is only a test fixture (an in-memory dict keyed
by tweet_id). It is not a schema and is never used in production: the
production store is corpus_store.R41SchemaStore, which loads the
vendored v2 schema module (../schema/corpus_v2.py). These tests prove the plugin logic
(slices, manifest, resume, dedupe, normalization), not the schema.

Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import profile_scrape as ps
from corpus_store import (
    R41SchemaStore,
    SchemaNotReadyError,
    StoreProtocolError,
    find_r41_schema_file,
    load_r41_schema_module,
)


class FakeStore:
    """TEST-ONLY fixture: in-memory store, dedup on tweet_id.

    NOT the schema. NOT production. Mimics the store_tweets()
    protocol that profile_scrape.store_slice() uses.
    """

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.calls = 0

    def store_tweets(self, records, context=None):
        self.calls += 1
        stored = dups = 0
        for r in records:
            if r["tweet_id"] in self.rows:
                dups += 1
            else:
                self.rows[r["tweet_id"]] = r
                stored += 1
        return {"stored": stored, "duplicates": dups, "rejected": 0}


class FailingStore:
    def store_tweets(self, records, context=None):
        raise RuntimeError("db hilang (simulasi)")


def tweet(tid, text="hello world", **extra):
    d = {
        "id": str(tid),
        "url": f"https://x.com/example_user/status/{tid}",
        "text": text,
        "author_handle": "example_user",
        "posted_at": "2026-11-05T12:34:56Z",
    }
    d.update(extra)
    return d


class TestMonthSlicing(unittest.TestCase):
    def test_72_months_jan2021_dec2026(self):
        months = ps.month_range("2021-01", "2026-12")
        self.assertEqual(len(months), 72)
        self.assertEqual(months[0], "2021-01")
        self.assertEqual(months[-1], "2026-12")

    def test_month_range_single(self):
        self.assertEqual(ps.month_range("2026-11", "2026-11"), ["2026-11"])

    def test_month_range_invalid(self):
        for bad_start, bad_end in (
            ("2021-13", "2022-01"),
            ("2021-1", "2022-01"),
            ("2021-00", "2022-01"),
            ("2022-01", "2021-01"),
            ("nov-2026", "2026-12"),
        ):
            with self.assertRaises(ValueError, msg=f"{bad_start}..{bad_end}"):
                ps.month_range(bad_start, bad_end)

    def test_month_bounds_feb_leap_and_dec(self):
        self.assertEqual(ps.month_bounds("2024-02"), ("2024-02-01", "2024-03-01"))
        self.assertEqual(ps.month_bounds("2023-02"), ("2023-02-01", "2023-03-01"))
        self.assertEqual(ps.month_bounds("2026-12"), ("2026-12-01", "2027-01-01"))
        self.assertEqual(ps.month_bounds("2026-11"), ("2026-11-01", "2026-12-01"))

    def test_half_bounds_contiguous_no_gap(self):
        a_since, a_until = ps.half_bounds("2026-11", "a")
        b_since, b_until = ps.half_bounds("2026-11", "b")
        self.assertEqual((a_since, a_until), ("2026-11-01", "2026-11-16"))
        self.assertEqual((b_since, b_until), ("2026-11-16", "2026-12-01"))
        self.assertEqual(a_until, b_since)  # no gap
        # Leap-year February: half b is 16 Feb - 1 Mar
        self.assertEqual(ps.half_bounds("2024-02", "b"), ("2024-02-16", "2024-03-01"))
        with self.assertRaises(ValueError):
            ps.half_bounds("2026-11", "c")

    def test_search_url_exact(self):
        url = ps.search_url("example_user", "2026-11-01", "2026-12-01")
        self.assertEqual(
            url,
            "https://x.com/search?q=from%3Aexample_user+since%3A2026-11-01+until%3A2026-12-01&f=live",
        )
        # A leading '@' is tolerated, same result
        self.assertEqual(
            ps.search_url("@example_user", "2026-11-01", "2026-12-01"), url
        )
        for bad in ("", "a b", "toolongusername123456", "user-name"):
            with self.assertRaises(ValueError, msg=bad):
                ps.search_url(bad, "2026-11-01", "2026-12-01")

    def test_plan_job_newest_first(self):
        m = ps.plan_job("example_user", "2021-01", "2026-12")
        self.assertEqual(len(m["slices"]), 72)
        self.assertEqual(m["slices"][0]["slice_id"], "2026-12")
        self.assertEqual(m["slices"][-1]["slice_id"], "2021-01")
        self.assertTrue(all(s["status"] == "pending" for s in m["slices"]))
        self.assertEqual(m["slices"][0]["since"], "2026-12-01")
        self.assertEqual(m["slices"][0]["until"], "2027-01-01")

    def test_split_slice(self):
        halves = ps.split_slice(ps.make_slice("2026-11"))
        self.assertEqual([h["slice_id"] for h in halves], ["2026-11-a", "2026-11-b"])
        self.assertEqual(
            (halves[0]["since"], halves[0]["until"]), ("2026-11-01", "2026-11-16")
        )
        self.assertEqual(
            (halves[1]["since"], halves[1]["until"]), ("2026-11-16", "2026-12-01")
        )
        with self.assertRaises(ValueError):
            ps.split_slice(ps.make_slice("2026-11", "a"))


class TestManifestResume(unittest.TestCase):
    def setUp(self):
        self.m = ps.plan_job("example_user", "2026-10", "2026-12")

    def test_next_slice_newest_pending(self):
        nxt = ps.next_slice(self.m)
        self.assertEqual(nxt["slice_id"], "2026-12")

    def test_next_slice_skips_done_and_capped(self):
        ps.mark_slice(self.m, "2026-12", status="done")
        ps.mark_slice(self.m, "2026-11", status="capped")
        self.assertEqual(ps.next_slice(self.m)["slice_id"], "2026-10")

    def test_next_slice_retries_failed_and_in_progress(self):
        ps.mark_slice(self.m, "2026-12", status="failed")
        self.assertEqual(ps.next_slice(self.m)["slice_id"], "2026-12")
        ps.mark_slice(self.m, "2026-12", status="in_progress")
        self.assertEqual(ps.next_slice(self.m)["slice_id"], "2026-12")

    def test_next_slice_none_when_all_done(self):
        for s in self.m["slices"]:
            ps.mark_slice(self.m, s["slice_id"], status="done")
        self.assertIsNone(ps.next_slice(self.m))

    def test_mark_slice_unknown_raises(self):
        with self.assertRaises(KeyError):
            ps.mark_slice(self.m, "1999-01", status="done")

    def test_save_load_roundtrip_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "job.json"
            ps.save_manifest(self.m, p)
            self.assertFalse(list(Path(d).glob("*.tmp")))
            loaded = ps.load_manifest(p)
            self.assertEqual(loaded["job_id"], self.m["job_id"])
            self.assertEqual(len(loaded["slices"]), 3)
            self.assertEqual(loaded["slices"][0]["slice_id"], "2026-12")

    def test_load_manifest_corrupt_and_missing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "job.json"
            with self.assertRaises(FileNotFoundError):
                ps.load_manifest(p)
            p.write_text("{bukan json", encoding="utf-8")
            with self.assertRaises(ValueError):
                ps.load_manifest(p)
            p.write_text(json.dumps({"tanpa": "slices"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                ps.load_manifest(p)


class TestNormalize(unittest.TestCase):
    def test_id_from_url_when_no_id_field(self):
        r = ps.normalize_tweet(
            {"url": "https://x.com/example_user/status/123456789", "text": "halo"},
            "example_user",
        )
        self.assertEqual(r["tweet_id"], "123456789")
        self.assertEqual(r["platform"], "x")
        self.assertEqual(r["provenance"], "live-dom")

    def test_missing_id_rejected(self):
        with self.assertRaises(ps.ScrapeError):
            ps.normalize_tweet(
                {"url": "https://x.com/home", "text": "x"}, "example_user"
            )
        with self.assertRaises(ps.ScrapeError):
            ps.normalize_tweet({"text": "tanpa id/url"}, "example_user")

    def test_url_synthesized_when_not_status_url(self):
        r = ps.normalize_tweet({"id": "42", "text": "t"}, "example_user")
        self.assertEqual(r["url"], "https://x.com/example_user/status/42")

    def test_posted_at_iso_and_epoch(self):
        r = ps.normalize_tweet(
            tweet(1, posted_at="2026-11-05T12:34:56.000Z"), "example_user"
        )
        self.assertEqual(r["posted_at"], "2026-11-05T12:34:56Z")
        r2 = ps.normalize_tweet(tweet(2, posted_at="1762340000"), "example_user")
        self.assertTrue(r2["posted_at"].endswith("Z"))
        self.assertEqual(r2["posted_at_raw"], "1762340000")
        r3 = ps.normalize_tweet(tweet(3, posted_at="kemarin sore"), "example_user")
        self.assertEqual(r3["posted_at"], "")
        self.assertEqual(r3["posted_at_raw"], "kemarin sore")

    def test_kind_classification(self):
        # Kind vocabulary is the v2 schema check on posts.kind.
        self.assertEqual(
            ps.normalize_tweet(tweet(1, retweeted_tweet_id="99"), "example_user")[
                "kind"
            ],
            "repost",
        )
        self.assertEqual(
            ps.normalize_tweet(tweet(1, text="RT @orang: halo dunia"), "example_user")[
                "kind"
            ],
            "repost",
        )
        self.assertEqual(
            ps.normalize_tweet(tweet(1, quoted_tweet_id="98"), "example_user")["kind"],
            "quote",
        )
        self.assertEqual(
            ps.normalize_tweet(tweet(1, in_reply_to_tweet_id="97"), "example_user")[
                "kind"
            ],
            "reply",
        )
        self.assertEqual(ps.normalize_tweet(tweet(1), "example_user")["kind"], "post")

    def test_text_empty_flagged_not_rejected(self):
        r = ps.normalize_tweet(tweet(1, text="   "), "example_user")
        self.assertTrue(r["text_empty"])

    def test_normalize_text_same_hash_inputs(self):
        self.assertEqual(
            ps.normalize_text("Halo   Dunia\n"), ps.normalize_text("halo dunia")
        )


class TestStoreSlice(unittest.TestCase):
    def setUp(self):
        self.m = ps.plan_job("example_user", "2026-11", "2026-12")
        self.store = FakeStore()

    def test_store_dedup_within_slice(self):
        res = ps.store_slice(
            self.m,
            "2026-11",
            [tweet(1), tweet(2), tweet(1), tweet(2), tweet(3)],
            self.store,
        )
        self.assertEqual((res["received"], res["stored"], res["duplicates"]), (5, 3, 2))
        self.assertEqual(res["status"], "done")
        self.assertEqual(len(self.store.rows), 3)

    def test_store_dedup_across_slices_and_resume_idempotent(self):
        ps.store_slice(self.m, "2026-11", [tweet(1), tweet(2)], self.store)
        # tweet 2 appears again in another slice (month-boundary overlap)
        res = ps.store_slice(self.m, "2026-12", [tweet(2), tweet(3)], self.store)
        self.assertEqual((res["stored"], res["duplicates"]), (1, 1))
        # resume: the same slice stored again -> 0 new, all duplicates
        res2 = ps.store_slice(self.m, "2026-11", [tweet(1), tweet(2)], self.store)
        self.assertEqual((res2["stored"], res2["duplicates"]), (0, 2))
        self.assertEqual(len(self.store.rows), 3)
        totals = ps.job_totals(self.m)
        self.assertEqual(totals["stored"], 3)  # 2 + 1 + 0

    def test_store_rejected_counts_bad_tweets(self):
        res = ps.store_slice(
            self.m,
            "2026-11",
            [
                tweet(1),
                {"text": "tanpa id"},
                {"url": "https://x.com/home", "text": "x"},
                tweet(2),
            ],
            self.store,
        )
        self.assertEqual((res["stored"], res["rejected"]), (2, 2))

    def test_store_capped_when_at_threshold(self):
        m = ps.plan_job("example_user", "2026-11", "2026-11")
        m["split_threshold"] = 3
        res = ps.store_slice(m, "2026-11", [tweet(1), tweet(2), tweet(3)], FakeStore())
        self.assertEqual(res["status"], "capped")
        # halves are not capped at the same threshold (half is not None)
        halves = ps.split_slice(ps.make_slice("2026-11"))
        m["slices"] = halves
        res2 = ps.store_slice(
            m, "2026-11-a", [tweet(1), tweet(2), tweet(3)], FakeStore()
        )
        self.assertEqual(res2["status"], "done")

    def test_store_failure_marks_failed_and_raises(self):
        ps.mark_slice(self.m, "2026-12", status="done")
        with self.assertRaises(RuntimeError):
            ps.store_slice(self.m, "2026-11", [tweet(1)], FailingStore())
        rec = next(s for s in self.m["slices"] if s["slice_id"] == "2026-11")
        self.assertEqual(rec["status"], "failed")
        self.assertIn("RuntimeError", rec["error"])
        # retry after failure: next_slice returns it again
        self.assertEqual(ps.next_slice(self.m)["slice_id"], "2026-11")

    def test_store_unknown_slice_raises(self):
        with self.assertRaises(KeyError):
            ps.store_slice(self.m, "1999-01", [tweet(1)], self.store)

    def test_last_tweet_id_recorded(self):
        ps.store_slice(self.m, "2026-11", [tweet(111), tweet(222)], self.store)
        rec = next(s for s in self.m["slices"] if s["slice_id"] == "2026-11")
        self.assertEqual(rec["last_tweet_id"], "222")
        self.assertEqual(rec["attempts"], 1)

    def test_status_report_next_url(self):
        rep = ps.status_report(self.m)
        self.assertEqual(rep["totals"]["slices_total"], 2)
        self.assertIn("2026-12-01", rep["next_slice"]["search_url"])
        self.assertIn("from%3Aexample_user", rep["next_slice"]["search_url"])


class TestCorpusStoreAdapter(unittest.TestCase):
    def test_schema_not_ready_when_no_file(self):
        # Missing vendored schema must fail loud, never skip silently:
        # this is the clean-clone regression test for the vendoring.
        import corpus_store as cs

        with tempfile.TemporaryDirectory() as d:
            env = {"MAYO_R41_SCHEMA_DIR": "", "MAYO_R41_SCHEMA_FILE": ""}
            with (
                unittest.mock.patch.dict(os.environ, env, clear=False),
                unittest.mock.patch.object(cs, "_VENDORED_SCHEMA_DIR", Path(d)),
            ):
                self.assertIsNone(find_r41_schema_file())
                with self.assertRaises(SchemaNotReadyError):
                    R41SchemaStore(Path(d) / "corpus.db")

    def test_vendored_schema_found_by_default(self):
        env = {"MAYO_R41_SCHEMA_DIR": "", "MAYO_R41_SCHEMA_FILE": ""}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            found = find_r41_schema_file()
        self.assertIsNotNone(found)
        self.assertEqual(found.name, "corpus_v2.py")
        self.assertEqual(found.parent.name, "schema")
        self.assertTrue((found.parent / "schema_v2.sql").is_file())

    def test_broken_env_override_fails_hard_no_fallthrough(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"MAYO_R41_SCHEMA_DIR": d, "MAYO_R41_SCHEMA_FILE": ""}
            with unittest.mock.patch.dict(os.environ, env, clear=False):
                self.assertIsNone(find_r41_schema_file())

    def test_load_contract_validated(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "schema.py"
            bad.write_text("def connect(p):\n    return None\n", encoding="utf-8")
            with self.assertRaises(StoreProtocolError):
                load_r41_schema_module(bad)
            good = Path(d) / "schema.py"
            good.write_text(
                "import sqlite3\n"
                "def connect(p):\n"
                "    c = sqlite3.connect(p)\n"
                "    c.execute('CREATE TABLE IF NOT EXISTS t(id TEXT PRIMARY KEY)')\n"
                "    return c\n"
                "def import_items(conn, items, platform, batch_id, provenance,\n"
                "                 now=None, reference=None):\n"
                "    s = d = 0\n"
                "    for it in items:\n"
                "        try:\n"
                "            conn.execute('INSERT INTO t VALUES (?)',\n"
                "                         (it['url'].rsplit('/', 1)[-1],))\n"
                "            s += 1\n"
                "        except sqlite3.IntegrityError:\n"
                "            d += 1\n"
                "    conn.commit()\n"
                "    return {'stored': s, 'duplicates': d, 'edited': 0,\n"
                "            'rejected': {}}\n",
                encoding="utf-8",
            )
            mod = load_r41_schema_module(good)
            self.assertTrue(callable(mod.import_items))
            with R41SchemaStore(Path(d) / "c.db", schema_path=good) as st:
                recs = [
                    {
                        "url": "https://x.com/u/status/1",
                        "text": "satu",
                        "kind": "post",
                        "posted_at": "",
                        "posted_at_raw": "",
                        "captured_at_utc": "",
                        "author_handle": "u",
                        "author_name": "",
                        "in_reply_to_tweet_id": "",
                        "retweeted_tweet_id": "",
                        "quoted_tweet_id": "",
                        "lang": "",
                    },
                    {
                        "url": "https://x.com/u/status/1",
                        "text": "satu",
                        "kind": "post",
                        "posted_at": "",
                        "posted_at_raw": "",
                        "captured_at_utc": "",
                        "author_handle": "u",
                        "author_name": "",
                        "in_reply_to_tweet_id": "",
                        "retweeted_tweet_id": "",
                        "quoted_tweet_id": "",
                        "lang": "",
                    },
                ]
                res = st.store_tweets(recs, {"batch_id": "b1"})
            self.assertEqual((res["stored"], res["duplicates"]), (1, 1))


_R41_CORPUS_V2 = Path(__file__).resolve().parent.parent / "schema" / "corpus_v2.py"


class TestRealSchemaV2(unittest.TestCase):
    """Real integration against the vendored v2 schema, not a fake.

    No skip: the schema ships in this repo, so a missing file is a
    failure (clean clone must run this), not a silent green.

    Proves the corpus_store.py to corpus_v2.py bridge works: store,
    cross-slice dedupe, idempotent resume, too_short rejection, the
    kind check, the posts_in_month temporal query, and the
    scrape_slices mirror. If the schema is revised, this is the test
    that speaks first.
    """

    def setUp(self):
        self.assertTrue(
            _R41_CORPUS_V2.is_file(),
            f"vendored schema missing: {_R41_CORPUS_V2} (must ship in repo)",
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "corpus.db"
        self.store = R41SchemaStore(self.db)
        self.manifest = ps.plan_job("example_user", "2026-11", "2026-11")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_real_store_and_dedup(self):
        res = ps.store_slice(
            self.manifest,
            "2026-11",
            [
                tweet(101, "tweet pertama yang cukup panjang"),
                tweet(102, "tweet kedua yang cukup panjang juga"),
                tweet(101, "tweet pertama yang cukup panjang"),
            ],
            self.store,
        )
        self.assertEqual((res["received"], res["stored"], res["duplicates"]), (3, 2, 1))
        stats = self.store.schema_mod.stats(self.store.conn)
        self.assertEqual(stats["total_posts"], 2)
        self.assertEqual(stats["schema_version"], 2)
        row = self.store.conn.execute(
            "SELECT platform, post_id, kind, posted_at_utc, "
            "posted_at_precision, posted_at_source, provenance, "
            "collection_kind, run_id, slice_id FROM posts "
            "WHERE post_id = '101'"
        ).fetchone()
        self.assertEqual(
            row,
            (
                "x",
                "101",
                "post",
                "2026-11-05T12:34:56Z",
                "second",
                "platform_timestamp",
                "live-dom",
                "profile_scrape",
                "x-profile-example_user-2026-11-to-2026-11",
                "2026-11",
            ),
        )

    def test_real_resume_idempotent_new_batch(self):
        ps.store_slice(
            self.manifest,
            "2026-11",
            [tweet(101, "tweet pertama yang cukup panjang")],
            self.store,
        )
        # Resume: 2nd attempt -> new batch_id -> import runs again,
        # post_id dedup makes stored 0 (NOT a double
        # already_imported).
        res = ps.store_slice(
            self.manifest,
            "2026-11",
            [tweet(101, "tweet pertama yang cukup panjang")],
            self.store,
        )
        self.assertEqual((res["stored"], res["duplicates"]), (0, 1))
        total = self.store.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        self.assertEqual(total, 1)
        totals = ps.job_totals(self.manifest)
        self.assertEqual(totals["stored"], 1)  # cumulative, not 2

    def test_real_too_short_rejected_and_month_query(self):
        res = ps.store_slice(
            self.manifest,
            "2026-11",
            [
                tweet(201, "tweet november yang cukup panjang"),
                tweet(202, "ok"),
            ],  # < 20 karakter -> too_short (aturan v2)
            self.store,
        )
        self.assertEqual((res["stored"], res["rejected"]), (1, 1))
        rows = self.store.schema_mod.posts_in_month(self.store.conn, "x", 2026, 11)
        self.assertEqual([r["post_id"] for r in rows], ["201"])
        self.assertEqual(rows[0]["posted_at_precision"], "second")

    def test_real_slice_mirror_in_db(self):
        ps.store_slice(
            self.manifest,
            "2026-11",
            [tweet(301, "tweet untuk cermin slice yang panjang")],
            self.store,
        )
        row = self.store.conn.execute(
            "SELECT run_id, status, stored, duplicates, last_post_id, "
            "attempts FROM scrape_slices WHERE id = '2026-11'"
        ).fetchone()
        self.assertEqual(row[1:], ("done", 1, 0, "301", 1))
        run = self.store.conn.execute(
            "SELECT platform, target_handle, target_kind FROM scrape_runs WHERE id = ?",
            (row[0],),
        ).fetchone()
        self.assertEqual(run, ("x", "example_user", "profile"))

    def test_real_empty_slice_ok(self):
        res = ps.store_slice(self.manifest, "2026-11", [], self.store)
        self.assertEqual(res["status"], "done")
        row = self.store.conn.execute(
            "SELECT status FROM scrape_slices WHERE id = '2026-11'"
        ).fetchone()
        self.assertEqual(row[0], "empty")


if __name__ == "__main__":
    unittest.main()
