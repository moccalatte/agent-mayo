"""LinkedIn corpus routing tests.

Extractor item -> mining._clean_item (allowlist + v2 time shape) ->
corpus_store._to_v2_item (kind mapping) -> store_items platform
passthrough (fake schema module, no external DB).
"""

import sys
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

import corpus  # noqa: E402
import corpus_store  # noqa: E402
import mining  # noqa: E402

FEED_ITEM = {
    "author_name": "Sari Contoh",
    "author_handle": "sari-contoh",
    "author_url": "https://www.linkedin.com/in/sari-contoh/",
    "headline": "Data Analyst",
    "text": "Postingan sintetis.",
    "time": "4h •",
    "url": "",
    "kind": "post",
    "surface": "feed",
    "platform": "linkedin",
    "post_id": "",
    "card_token": "tokAAA",
    "truncated_text": True,
    "promoted": False,
    "provenance": "live-dom",
    "page_url": "https://www.linkedin.com/feed/",
    "collected_at": "2026-12-13T12:00:00Z",
}
JOB_ITEM = {
    "author_name": "PT Contoh",
    "headline": "Data Analyst",
    "company": "PT Contoh",
    "location": "Jakarta, Indonesia",
    "text": "Data Analyst\nPT Contoh\nJakarta, Indonesia",
    "time": "2 days ago",
    "url": "https://www.linkedin.com/jobs/view/1234567890/",
    "kind": "job",
    "surface": "jobs",
    "platform": "linkedin",
    "post_id": "1234567890",
    "job_id": "1234567890",
    "provenance": "live-dom",
    "collected_at": "2026-12-13T12:00:00Z",
}


class CleanItemLinkedInTest(unittest.TestCase):
    def test_allowlist_fields_survive(self):
        c = mining._clean_item(FEED_ITEM, 0)
        self.assertEqual(c["headline"], "Data Analyst")
        self.assertEqual(c["card_token"], "tokAAA")
        self.assertEqual(c["surface"], "feed")
        self.assertTrue(c["truncated_text"])
        self.assertEqual(c["page_url"], "https://www.linkedin.com/feed/")

    def test_relative_time_v2_shape(self):
        c = mining._clean_item(FEED_ITEM, 0)
        self.assertEqual(c["posted_at_utc"], "2026-12-13T08:00:00Z")
        self.assertEqual(c["posted_at_precision"], "hour")
        self.assertEqual(c["posted_at_source"], "relative")
        self.assertEqual(c["posted_at_raw"], "4h •")

    def test_job_days_ago(self):
        c = mining._clean_item(JOB_ITEM, 0)
        self.assertEqual(c["posted_at_utc"], "2026-12-11T12:00:00Z")
        self.assertEqual(c["posted_at_precision"], "day")
        self.assertEqual(c["job_id"], "1234567890")

    def test_absolute_time_second_precision(self):
        c = mining._clean_item({"text": "x", "created_at": "2026-12-01T01:02:03Z"}, 0)
        self.assertEqual(c["posted_at_precision"], "second")
        self.assertEqual(c["posted_at_source"], "platform_timestamp")

    def test_unknown_time_honest(self):
        c = mining._clean_item({"text": "x", "time": "kemarin"}, 0)
        self.assertEqual(c["posted_at_utc"], "")
        self.assertEqual(c["posted_at_precision"], "unknown")

    def test_linkedin_is_browser_platform(self):
        self.assertIn("linkedin", mining.BROWSER_PLATFORMS)
        self.assertNotEqual(mining._browser_default_warning("linkedin", 0, 3), "")
        self.assertEqual(mining._browser_default_warning("linkedin", 3, 3), "")


class V2MappingTest(unittest.TestCase):
    def test_post_kind_passthrough(self):
        item = corpus_store._to_v2_item(mining._clean_item(FEED_ITEM, 0), {})
        self.assertEqual(item["kind"], "post")
        self.assertEqual(item["posted_at_utc"], "2026-12-13T08:00:00Z")
        self.assertEqual(item["posted_at_precision"], "hour")
        self.assertEqual(item["posted_at_source"], "relative")

    def test_job_kind_mapped_with_topic(self):
        item = corpus_store._to_v2_item(mining._clean_item(JOB_ITEM, 0), {})
        self.assertEqual(item["kind"], "article")
        self.assertEqual(item["topic"], "linkedin:job")

    def test_tweet_record_unchanged(self):
        item = corpus_store._to_v2_item(
            {
                "url": "https://x.com/a/status/1",
                "text": "halo",
                "kind": "post",
                "posted_at": "2026-12-01T00:00:00Z",
                "in_reply_to_tweet_id": "9",
            },
            {},
        )
        self.assertEqual(item["kind"], "post")
        self.assertEqual(item["parent_post_id"], "9")
        self.assertEqual(item["collection_kind"], "profile_scrape")
        self.assertEqual(item["posted_at_precision"], "second")


class FakeSchema:
    def __init__(self):
        self.calls = []

    def connect(self, path):
        return object()

    def import_items(self, conn, items, platform, batch_id, provenance, reference=None):
        self.calls.append((items, platform, batch_id, provenance))
        return {"stored": len(items), "duplicates": 0, "edited": 0, "rejected": {}}


class StoreItemsPlatformTest(unittest.TestCase):
    def _store(self):
        store = corpus_store.R41SchemaStore.__new__(corpus_store.R41SchemaStore)
        store.schema_mod = FakeSchema()
        store.conn = object()
        return store

    def test_store_items_linkedin_platform(self):
        store = self._store()
        rec = mining._clean_item(JOB_ITEM, 0)
        out = store.store_items(
            [rec],
            "linkedin",
            {
                "batch_id": "b1",
                "collection_kind": "mining",
                "collection_method": "safe_collect",
            },
        )
        self.assertEqual(out["stored"], 1)
        items, platform, batch_id, prov = store.schema_mod.calls[0]
        self.assertEqual(platform, "linkedin")
        self.assertEqual(prov, "live-dom")
        self.assertEqual(items[0]["collection_method"], "safe_collect")

    def test_store_tweets_still_x(self):
        store = self._store()
        out = store.store_tweets(
            [{"url": "https://x.com/a/status/1", "text": "halo", "kind": "post"}],
            {"batch_id": "b2"},
        )
        self.assertEqual(out["stored"], 1)
        self.assertEqual(store.schema_mod.calls[0][1], "x")


class CorpusV1FeedImportTest(unittest.TestCase):
    """Feed card without permalink must land in corpus.db, not no_url.

    Live held-out 2026-12-13: 13/13 feed items rejected no_url."""

    def test_decide_feed_card_ok_but_bare_no_url_rejected(self):
        item = mining._clean_item(
            {**FEED_ITEM, "text": "Isi postingan yang cukup panjang."}, 0
        )
        self.assertIsNone(corpus.decide(item, "linkedin", "read"))
        bare = {**item, "card_token": "", "author_url": ""}
        self.assertEqual(corpus.decide(bare, "linkedin", "read"), "no_url")
        self.assertEqual(corpus.decide(item, "x", "read"), "no_url")

    def test_import_stores_with_page_url_and_dedupes(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            conn = corpus.connect(Path(td) / "c.db")
            item = mining._clean_item(
                {**FEED_ITEM, "text": "Isi postingan yang cukup panjang."}, 0
            )
            out = corpus.import_items(conn, [item], "linkedin", "b-li-1", "live-dom")
            self.assertEqual(out["stored"], 1)
            row = conn.execute("SELECT platform, url, provenance FROM posts").fetchone()
            self.assertEqual(
                row, ("linkedin", "https://www.linkedin.com/feed/", "live-dom")
            )
            out2 = corpus.import_items(conn, [item], "linkedin", "b-li-2", "live-dom")
            self.assertEqual(out2["duplicates"], 1)
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
