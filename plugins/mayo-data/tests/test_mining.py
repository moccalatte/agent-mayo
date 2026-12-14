"""Unit tests for the mining module: stdlib unittest, no network.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Covers the platform-rule deny matrix (the user's hard limits),
normalized content hashing, a collect > synthesize > store > recall
round-trip on a temp vault and temp DB, the date line in recall
output, and fail-loud store behaviour.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

import mining  # noqa: E402
from mining import MiningError  # noqa: E402
from platform_rules import check_action  # noqa: E402


class PlatformRulesTest(unittest.TestCase):
    def test_allow_basics(self):
        self.assertTrue(check_action("x", "read")[0])
        self.assertTrue(check_action("x", "post")[0])
        self.assertTrue(check_action("x", "quote")[0])
        self.assertTrue(check_action("threads", "comment")[0])
        self.assertTrue(check_action("reddit", "post")[0])
        self.assertTrue(check_action("linkedin", "add_connection")[0])
        self.assertTrue(check_action("instagram", "post")[0])
        self.assertTrue(check_action("facebook", "post", "only_me")[0])
        self.assertTrue(check_action("facebook", "share", "only_me")[0])

    def test_deny_matrix(self):
        denied = [
            ("facebook", "comment", ""),
            ("facebook", "reply", ""),
            ("facebook", "dm", ""),
            ("facebook", "post", ""),
            ("facebook", "post", "public"),
            ("facebook", "share", "friends"),
            ("threads", "dm", ""),
            ("x", "comment", ""),
            ("x", "reply", ""),
            ("x", "dm", ""),
            ("reddit", "dm", ""),
            ("linkedin", "post", ""),
            ("linkedin", "comment", ""),
            ("linkedin", "reply", ""),
            ("linkedin", "dm", ""),
            ("linkedin", "share", ""),
            ("linkedin", "repost", ""),
            ("instagram", "dm", ""),
        ]
        for plat, act, aud in denied:
            ok, reason = check_action(plat, act, aud)
            self.assertFalse(ok, f"{plat}/{act}/{aud} should be denied: {reason}")
            self.assertIn("FORBIDDEN", reason)

    def test_shopee_rules_d43(self):
        # Shopee: read plus affiliate-link creation allowed;
        # checkout/buy denied deterministically.
        self.assertTrue(check_action("shopee", "read")[0])
        self.assertTrue(check_action("shopee", "create_link")[0])
        self.assertFalse(check_action("shopee", "checkout")[0])
        self.assertFalse(check_action("shopee", "buy")[0])
        self.assertFalse(check_action("shopee", "dm")[0])
        self.assertFalse(check_action("shopee", "post")[0])
        self.assertIn("FORBIDDEN", check_action("shopee", "checkout")[1])
        self.assertFalse(check_action("tiktok", "read")[0])
        self.assertFalse(check_action("x", "teleport")[0])
        self.assertFalse(check_action("", "read")[0])


class HashTest(unittest.TestCase):
    def test_normalised_hash(self):
        a = mining.content_hash("Hello   World\nSecond line")
        b = mining.content_hash("hello world second line")
        c = mining.content_hash("Hello world, different")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_batch_id_stable(self):
        items = [
            {"url": "https://x.com/a", "text": "one"},
            {"url": "https://x.com/b", "text": "two"},
        ]
        cleaned = [mining._clean_item(it, i) for i, it in enumerate(items)]
        self.assertEqual(mining.batch_id_for(cleaned), mining.batch_id_for(cleaned))


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-test-"))
        self.vault = self.tmp / "vault"
        self.db = self.tmp / "mayo-memory.db"
        self.items = [
            {
                "url": "https://x.com/test/1",
                "title": "Tes mining kopi",
                "text": "Kopi tubruk enak diseduh air 90 derajat.",
                "provenance": "live-dom",
            },
            {
                "url": "https://x.com/test/2",
                "title": "Tes mining teh",
                "text": "Teh melati wangi bila diseduh tiga menit.",
                "provenance": "live-dom",
            },
            # duplicate of item 1 with different whitespace/case -> deduped
            {
                "url": "https://x.com/test/1",
                "title": "Tes mining kopi",
                "text": "KOPI  tubruk enak diseduh air 90 derajat.",
                "provenance": "live-dom",
            },
        ]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_collect_deny_writes_nothing(self):
        out = mining.collect(self.vault, "x", "comment", self.items)
        self.assertFalse(out["ok"])
        self.assertIn("FORBIDDEN", out["error"])
        self.assertFalse((self.vault / "mining").exists())

    def test_collect_dedupe_and_roundtrip(self):
        out = mining.collect(self.vault, "x", "read", self.items, topic="tes mining")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["received"], 3)
        self.assertEqual(out["stored"], 2)
        self.assertEqual(out["duplicates"], 1)
        self.assertEqual(out["collected_on"], mining.wib_date())
        batch = out["batch_id"]
        raw = json.loads(mining.raw_path(self.vault, batch).read_text())
        self.assertEqual(len(raw["items"]), 2)

        syn = mining.synthesize(self.vault, batch)
        self.assertTrue(syn["ok"])
        self.assertEqual(syn["coverage"], "2/2")
        self.assertEqual(syn["synthesized_on"], mining.wib_date())
        self.assertTrue(mining.synth_path(self.vault, batch).is_file())
        synth_text = mining.synth_path(self.vault, batch).read_text()
        self.assertIn(mining.wib_date(), synth_text)
        self.assertIn("https://x.com/test/1", synth_text)
        self.assertIn("https://x.com/test/2", synth_text)

        # Store defaults to the corpus, not the vault.
        corpus_db = self.tmp / "corpus.db"
        stored = mining.store(
            self.vault, batch, corpus_db_path=corpus_db, council_gate=False
        )
        self.assertTrue(stored["ok"], stored)
        self.assertEqual(stored["destination"], "corpus")
        self.assertEqual(stored["decisions"].get("stored"), 2)
        self.assertEqual(stored["stored_on"], mining.wib_date())

        # second store of the same drafts -> duplicate (first-seen wins)
        stored2 = mining.store(
            self.vault, batch, corpus_db_path=corpus_db, council_gate=False
        )
        self.assertTrue(stored2["ok"], stored2)
        self.assertEqual(stored2["decisions"].get("duplicate"), 2)

        # Corpus evidence: 2 mining_claims rows, host + label right.
        import sqlite3

        conn = sqlite3.connect(corpus_db)
        try:
            rows = conn.execute(
                "SELECT claim_id, platform, host, subject FROM mining_claims "
                "ORDER BY claim_id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "x")
        self.assertEqual(rows[0][2], "x.com")
        self.assertEqual(rows[0][3], "Tes mining kopi")
        self.assertEqual(rows[1][3], "Tes mining teh")
        drafts = json.loads(mining.drafts_path(self.vault, batch).read_text())
        self.assertTrue(drafts["drafts"][0]["source"].endswith("@x.com"))

        st = mining.status(self.vault, corpus_db_path=corpus_db)
        self.assertEqual(st["raw_batches"], 1)
        self.assertEqual(st["syntheses"], 1)
        # The vault no longer receives new mined claims; status
        # reports the corpus count: 2 stored claims.
        self.assertEqual(st["stored_mining_claims"], 2)
        self.assertEqual(st["corpus"]["total_claims"], 2)
        self.assertEqual(st["corpus"]["by_platform"], {"x": 2})

    def test_collect_empty_and_limits(self):
        self.assertFalse(mining.collect(self.vault, "x", "read", [])["ok"])
        self.assertFalse(
            mining.collect(self.vault, "x", "read", [{"text": "   "}])["ok"]
        )
        many = [{"url": "", "text": f"item {i}"} for i in range(201)]
        self.assertFalse(mining.collect(self.vault, "x", "read", many)["ok"])

    def test_synthesize_unknown_batch(self):
        with self.assertRaises(MiningError):
            mining.synthesize(self.vault, "2099-01-01-deadbeefcafe")

    def test_store_without_synthesize(self):
        out = mining.collect(self.vault, "threads", "read", self.items[:1])
        with self.assertRaises(MiningError):
            mining.store(
                self.vault, out["batch_id"], db_path=self.db, council_gate=False
            )

    def test_recall_empty_has_date(self):
        # Recall reads the corpus, not the vault or memory: an empty
        # corpus DB still returns a dated header and 0 results.
        cdb = self.tmp / "corpus-empty.db"
        rec = mining.recall(self.vault, "zzzqqq tidak ada", corpus_db_path=cdb)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["count"], 0)
        self.assertIn(mining.wib_date(), rec["header"])


class DomProvenanceGateTest(unittest.TestCase):
    """Safe-scrape DOM-provenance gate on mining.collect."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-gate-"))
        self.vault = self.tmp / "vault"
        self.dom = [
            {
                "url": "https://x.com/a/status/1",
                "text": "post dom satu",
                "provenance": "live-dom",
            },
            {
                "url": "https://x.com/b/status/2",
                "text": "post dom dua",
                "provenance": "live-dom",
            },
        ]
        self.mixed = self.dom + [
            {"url": "https://example.com/x", "text": "post tanpa provenance"}
        ]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gate_off_default_accepts_mixed_and_reports_counts(self):
        # The gate defaults off for platforms other than x (only x
        # defaults on), so a mixed threads batch is still accepted.
        out = mining.collect(self.vault, "threads", "read", self.mixed)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provenance_dom"], 2)
        self.assertEqual(out["provenance_other"], 1)
        self.assertFalse(out["dom_provenance_gate"])

    def test_gate_on_accepts_all_dom(self):
        out = mining.collect(
            self.vault, "x", "read", self.dom, require_dom_provenance=True
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["stored"], 2)
        self.assertTrue(out["dom_provenance_gate"])

    def test_gate_on_rejects_mixed_and_writes_nothing(self):
        out = mining.collect(
            self.vault, "x", "read", self.mixed, require_dom_provenance=True
        )
        self.assertFalse(out["ok"])
        self.assertIn("live-dom", out["error"])
        self.assertEqual(out["rejected_no_provenance"], 1)
        self.assertEqual(list((self.vault / "mining" / "raw").rglob("*.json")), [])

    def test_gate_env_on(self):
        import os

        old = os.environ.get("MINING_REQUIRE_DOM_PROVENANCE")
        os.environ["MINING_REQUIRE_DOM_PROVENANCE"] = "1"
        try:
            out = mining.collect(self.vault, "x", "read", self.mixed)
            self.assertFalse(out["ok"])
        finally:
            if old is None:
                del os.environ["MINING_REQUIRE_DOM_PROVENANCE"]
            else:
                os.environ["MINING_REQUIRE_DOM_PROVENANCE"] = old

    def test_provenance_passthrough_in_stored_batch(self):
        out = mining.collect(self.vault, "x", "read", self.dom)
        raw = mining.load_raw(self.vault, out["batch_id"])
        self.assertTrue(all(it["provenance"] == "live-dom" for it in raw["items"]))


class GroupAttributionTest(unittest.TestCase):
    """Facebook group attribution survives collect -> synthesize ->
    store. Without it, a feed group post loses its group context in
    the middle of the pipeline."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-group-"))
        self.vault = self.tmp / "vault"
        self.corpus_db = self.tmp / "corpus.db"
        self.items = [
            {
                "url": "https://www.facebook.com/groups/123/posts/456/",
                "title": "",
                "text": "Jual iPhone 13 mulus, harga nego tipis.",
                "author_name": "Sari Contoh",
                "author_handle": "",
                "group_name": "Jual Beli iPhone Jabodetabek",
                "group_slug": "123",
                "provenance": "live-dom",
                "created_at": "2026-12-03",
            },
            {
                "url": "https://www.facebook.com/nona/posts/789/",
                "title": "",
                "text": "Pagi yang cerah untuk ngoding.",
                "author_name": "Cika Cikey",
                "author_handle": "",
                "group_name": "",
                "group_slug": "",
                "provenance": "live-dom",
            },
        ]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_collect_preserves_group_and_reports_grouped(self):
        out = mining.collect(
            self.vault, "facebook", "read", self.items, topic="tes grup fb"
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["grouped"], 1)
        self.assertEqual(out["provenance_dom"], 2)
        raw = mining.load_raw(self.vault, out["batch_id"])
        g = raw["items"][0]
        self.assertEqual(g["group_name"], "Jual Beli iPhone Jabodetabek")
        self.assertEqual(g["group_slug"], "123")
        self.assertEqual(g["author_name"], "Sari Contoh")
        self.assertEqual(raw["items"][1]["group_name"], "")

    def test_synthesize_carries_group_to_drafts_and_md(self):
        out = mining.collect(
            self.vault, "facebook", "read", self.items, topic="tes grup fb"
        )
        syn = mining.synthesize(self.vault, out["batch_id"])
        self.assertTrue(syn["ok"])
        drafts = json.loads(mining.drafts_path(self.vault, out["batch_id"]).read_text())
        d0 = drafts["drafts"][0]
        self.assertEqual(d0["subject"], "Sari Contoh")
        self.assertEqual(d0["group_name"], "Jual Beli iPhone Jabodetabek")
        self.assertIn("[grup: Jual Beli iPhone Jabodetabek", d0["evidence"])
        self.assertIn("[oleh: Sari Contoh]", d0["evidence"])
        self.assertEqual(drafts["drafts"][1]["group_name"], "")
        md = mining.synth_path(self.vault, out["batch_id"]).read_text()
        self.assertIn("Group: Jual Beli iPhone Jabodetabek", md)
        self.assertIn("by Sari Contoh", md)

    def test_store_reports_group_per_claim(self):
        out = mining.collect(
            self.vault, "facebook", "read", self.items, topic="tes grup fb"
        )
        mining.synthesize(self.vault, out["batch_id"])
        stored = mining.store(
            self.vault,
            out["batch_id"],
            corpus_db_path=self.corpus_db,
            council_gate=False,
        )
        self.assertTrue(stored["ok"], stored)
        self.assertEqual(stored["decisions"].get("stored"), 2)
        c0 = stored["claims"][0]
        self.assertEqual(c0["group_name"], "Jual Beli iPhone Jabodetabek")
        self.assertEqual(c0["author_name"], "Sari Contoh")
        # Corpus evidence: subject = person name (not group name).
        import sqlite3

        conn = sqlite3.connect(self.corpus_db)
        try:
            rows = conn.execute(
                "SELECT subject, host FROM mining_claims ORDER BY claim_id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "Sari Contoh")
        self.assertEqual(rows[0][1], "www.facebook.com")


class BrowserDefaultWarningTest(unittest.TestCase):
    """Browser-default collection for X / Threads / Facebook: a
    deterministic warning when a browser-platform batch arrives with
    no live-dom item. Not a gate: the batch is still stored (the
    provenance gate defaults off so old pipelines keep working), but
    the agent gets a collection_warning to re-collect through
    browser_safe_collect with the stamp carried through."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-b5-"))
        self.vault = self.tmp / "vault"
        self.no_prov = [
            {"url": "https://x.com/a/status/1", "text": "post tanpa stempel provenance"}
        ]
        self.with_prov = [
            {
                "url": "https://x.com/a/status/1",
                "text": "post dengan stempel",
                "provenance": "live-dom",
            }
        ]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_x_without_dom_rejected_by_gate(self):
        # An x batch without a live-dom stamp is refused at collect.
        # The browser-default warning for x only survives when the
        # gate is explicitly switched off.
        out = mining.collect(self.vault, "x", "read", self.no_prov)
        self.assertFalse(out["ok"], out)
        self.assertIn("live-dom", out["error"])
        self.assertTrue(out["dom_provenance_gate"])
        self.assertEqual(list((self.vault / "mining" / "raw").rglob("*.json")), [])

    def test_x_with_dom_no_warning(self):
        out = mining.collect(self.vault, "x", "read", self.with_prov)
        self.assertTrue(out["ok"], out)
        self.assertNotIn("collection_warning", out)
        raw = mining.load_raw(self.vault, out["batch_id"])
        self.assertEqual(raw["collection_default"], "browser_safe_collect")

    def test_threads_and_facebook_warn(self):
        for plat in ("threads", "facebook"):
            out = mining.collect(self.vault, plat, "read", self.no_prov)
            self.assertTrue(out["ok"], out)
            self.assertIn("collection_warning", out, plat)

    def test_non_browser_platform_no_warning(self):
        # Reddit/IG are not browser-first platforms: even without
        # a stamp there is no warning (and collection_default is
        # empty). LinkedIn became browser-first with extractor
        # v1.5.0 (2026-12-13).
        for plat in ("reddit", "instagram"):
            out = mining.collect(self.vault, plat, "read", self.no_prov)
            self.assertTrue(out["ok"], out)
            self.assertNotIn("collection_warning", out, plat)
            raw = mining.load_raw(self.vault, out["batch_id"])
            self.assertEqual(raw["collection_default"], "", plat)

    def test_warning_survives_already_stored_note(self):
        # The same batch twice: the second call still carries the
        # warning; the "already stored" path does not swallow it.
        # Threads is used here because x is refused by the gate
        # without live-dom, so warning behaviour is tested on threads.
        mining.collect(self.vault, "threads", "read", self.no_prov)
        out = mining.collect(self.vault, "threads", "read", self.no_prov)
        self.assertTrue(out["ok"], out)
        self.assertIn("note", out)
        self.assertIn("collection_warning", out)


class CouncilGateTest(unittest.TestCase):
    """mining_store enforces the council verdict: only APPROVE is
    stored; REJECT / REVISE / provisional / no verdict are refused
    and nothing is written for them."""

    GOOD_TEXT = (
        "Pemerintah Jepang resmi memperpanjang visa kerja Specified "
        "Skilled Worker untuk sektor perhotelan hingga 2031, menurut "
        "pengumuman resmi Kementerian Kehakiman Jepang."
    )
    BAD_TEXT = (
        "Katanya artis terkenal itu selingkuh, viral banget dramanya, "
        "konon sudah lama tapi baru kebongkar sekarang."
    )
    QUESTION_TEXT = (
        "Gimana sih teknisnya bikin video di Google Flow biar "
        "kreditnya tidak cepat habis, ada yang salah ya?"
    )
    URL = "https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-gate-test-"))
        self.vault = self.tmp / "vault"
        self.corpus_db = self.tmp / "corpus.db"
        self.council_data = self.tmp / "council-data"
        self.council_data.mkdir(parents=True)
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "council_gate_fixture", _PLUGIN.parent / "mayo-council" / "council.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.council = mod

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _batch(self, items):
        out = mining.collect(self.vault, "facebook", "read", items, topic="tes gate")
        self.assertTrue(out["ok"], out)
        mining.synthesize(self.vault, out["batch_id"])
        return out["batch_id"]

    def _review(self, text, **kw):
        params = dict(
            text=text,
            quote=text,
            url=self.URL,
            platform="facebook",
            author="Penulis Tes",
            date_str="2026-12-04",
            source_ref="tes-gate",
        )
        params.update(kw)
        return self.council.review(data_dir=self.council_data, **params)

    def _store(self, batch, **kw):
        kw.setdefault("council_data_dir", self.council_data)
        kw.setdefault("corpus_db_path", self.corpus_db)
        return mining.store(self.vault, batch, **kw)

    def _corpus_subjects(self):
        import sqlite3

        conn = sqlite3.connect(self.corpus_db)
        try:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT subject FROM mining_claims ORDER BY claim_id"
                ).fetchall()
            ]
        except Exception:
            return []

    def test_reject_refused_approve_stored_via_verdicts_map(self):
        batch = self._batch(
            [
                {"url": self.URL, "text": self.BAD_TEXT, "author_name": "Gosip"},
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        bad = self._review(self.BAD_TEXT, quote=self.BAD_TEXT)
        good = self._review(self.GOOD_TEXT)
        self.assertEqual(bad["verdict"], "REJECT", bad)
        self.assertEqual(good["verdict"], "APPROVE", good)
        out = self._store(batch, verdicts={1: bad["verdict_id"], 2: good["verdict_id"]})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stored"], 1)
        self.assertEqual(out["refused"], 1)
        self.assertEqual(len(out["claims"]), 1)
        self.assertEqual(out["refused_claims"][0]["draft"], 1)
        self.assertEqual(out["refused_claims"][0]["verdict"], "REJECT")
        # Store evidence: the worthy claim is in the corpus and the
        # gossip claim is not (corpus, not vault).
        self.assertEqual(self._corpus_subjects(), ["Kantor Berita"])

    def test_hash_fallback_finds_verdict_without_map(self):
        batch = self._batch(
            [
                {"url": self.URL, "text": self.BAD_TEXT, "author_name": "Gosip"},
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        self._review(self.BAD_TEXT, quote=self.BAD_TEXT)
        self._review(self.GOOD_TEXT)
        out = self._store(batch)  # no verdicts — via raw-text hash
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stored"], 1)
        self.assertEqual(out["refused"], 1)

    def test_unreviewed_draft_refused(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        self._review("klaim lain yang tidak ada di batch ini")
        out = self._store(batch)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["stored"], 0)
        self.assertEqual(out["refused"], 1)
        self.assertIn("no council verdict", out["refused_claims"][0]["reason"])

    def test_revise_refused(self):
        batch = self._batch(
            [
                {"url": self.URL, "text": self.QUESTION_TEXT, "author_name": "Nilna"},
            ]
        )
        rev = self._review(self.QUESTION_TEXT)
        self.assertEqual(rev["verdict"], "REVISE", rev)
        out = self._store(batch, verdicts={1: rev["verdict_id"]})
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["stored"], 0)
        self.assertEqual(out["refused_claims"][0]["verdict"], "REVISE")

    def test_pending_fork_refused(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        pend = self._review(self.GOOD_TEXT, fork_status="pending")
        self.assertEqual(pend["verdict"], "APPROVE")
        out = self._store(batch, verdicts={1: pend["verdict_id"]})
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["stored"], 0)
        self.assertIn("PROVISIONAL", out["refused_claims"][0]["reason"])
        # After the fork completes (amend done) the same claim stores.
        self.council.amend_fork(
            self.council_data,
            pend["verdict_id"],
            fork_status="done",
            fork_verdict="APPROVE",
            fork_roles={
                "pragmatist": {"vote": "approve", "reasons": []},
                "skeptic": {"vote": "approve", "reasons": []},
                "contrarian": {"vote": "approve", "reasons": []},
            },
            fork_outcome="ok",
        )
        out2 = self._store(batch, verdicts={1: pend["verdict_id"]})
        self.assertTrue(out2["ok"], out2)
        self.assertEqual(out2["stored"], 1)

    def test_gate_off_stores_without_verdict(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        out = mining.store(
            self.vault, batch, corpus_db_path=self.corpus_db, council_gate=False
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stored"], 1)

    def test_gate_on_without_ledger_raises_loud(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        empty_dir = self.tmp / "council-kosong"
        empty_dir.mkdir()
        with self.assertRaises(MiningError):
            mining.store(
                self.vault,
                batch,
                corpus_db_path=self.corpus_db,
                council_gate=True,
                council_data_dir=empty_dir,
            )

    def test_gate_on_with_tampered_ledger_raises_loud(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        self._review(self.GOOD_TEXT)
        ledger = self.council_data / "council_ledger.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines()
        lines[0] = lines[0].replace("APPROVE", "REJECT")
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(MiningError):
            self._store(batch)

    def test_parse_verdicts_shapes(self):
        self.assertEqual(
            mining._parse_verdicts({"1": "c-a", 2: "c-b"}), {1: "c-a", 2: "c-b"}
        )
        self.assertEqual(
            mining._parse_verdicts([{"draft": 1, "verdict_id": "c-a"}]), {1: "c-a"}
        )
        self.assertEqual(mining._parse_verdicts('{"1": "c-a"}'), {1: "c-a"})
        self.assertEqual(mining._parse_verdicts(None), {})
        with self.assertRaises(MiningError):
            mining._parse_verdicts("{bukan json")
        with self.assertRaises(MiningError):
            mining._parse_verdicts({1: ""})


class CorpusStoreTest(unittest.TestCase):
    """mining_store writes new claims to the corpus SQLite
    (mining_claims) by default, not to the vault. The vault path is
    disabled: destination='vault' is refused fail-loud with a clear
    message, and the vault receives no new mined-claim files."""

    GOOD_TEXT = (
        "Pemerintah Jepang resmi memperpanjang visa kerja Specified "
        "Skilled Worker untuk sektor perhotelan hingga 2031, menurut "
        "pengumuman resmi Kementerian Kehakiman Jepang."
    )
    BAD_TEXT = (
        "Katanya artis terkenal itu selingkuh, viral banget dramanya, "
        "konon sudah lama tapi baru kebongkar sekarang."
    )
    URL = "https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-corpus-"))
        self.vault = self.tmp / "vault"
        self.db = self.tmp / "mayo-memory.db"
        self.corpus_db = self.tmp / "corpus.db"
        self.council_data = self.tmp / "council-data"
        self.council_data.mkdir(parents=True)
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "corpus_store_fixture",
            _PLUGIN / "corpus.py",  # merged Data: corpus in one dir with mining
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.corpus = mod
        spec2 = importlib.util.spec_from_file_location(
            "council_store_fixture", _PLUGIN.parent / "mayo-council" / "council.py"
        )
        mod2 = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(mod2)
        self.council = mod2

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _batch(self, items, platform="facebook"):
        out = mining.collect(self.vault, platform, "read", items, topic="tes korpus")
        self.assertTrue(out["ok"], out)
        mining.synthesize(self.vault, out["batch_id"])
        return out["batch_id"]

    def _claims_rows(self):
        conn = self.corpus.connect(self.corpus_db)
        try:
            self.corpus._ensure_mining_claims(conn)
            return conn.execute(
                "SELECT claim_id, batch_id, platform, host, subject, body, "
                "evidence_url, confidence, council_verdicts, moved_at_wib, "
                "memory_status FROM mining_claims ORDER BY claim_id"
            ).fetchall()
        finally:
            conn.close()

    def _vault_mining_claim_files(self):
        claims_dir = self.vault / "claims"
        if not claims_dir.exists():
            return []
        found = []
        for f in claims_dir.rglob("*.md"):
            try:
                head = f.read_text(encoding="utf-8", errors="ignore")[:800]
            except OSError:
                continue
            if 'source: "mining:' in head or "source: 'mining:" in head:
                found.append(f)
        return found

    def test_store_default_writes_corpus_not_vault(self):
        batch = self._batch(
            [
                {
                    "url": "https://x.com/test/1",
                    "title": "Tes mining kopi",
                    "text": "Kopi tubruk enak diseduh air 90 derajat.",
                    "provenance": "live-dom",
                },
                {
                    "url": "https://x.com/test/2",
                    "title": "Tes mining teh",
                    "text": "Teh melati wangi bila diseduh tiga menit.",
                    "provenance": "live-dom",
                },
            ],
            platform="x",
        )
        out = mining.store(
            self.vault, batch, corpus_db_path=self.corpus_db, council_gate=False
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["destination"], "corpus")
        self.assertEqual(out["stored"], 2)
        self.assertEqual(out["decisions"], {"stored": 2})
        rows = self._claims_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], f"mining:{batch}#1")
        self.assertEqual(rows[0][1], batch)
        self.assertEqual(rows[0][2], "x")
        self.assertEqual(rows[0][3], "x.com")
        self.assertEqual(rows[0][4], "Tes mining kopi")
        self.assertIn("Kopi tubruk", rows[0][5])
        self.assertEqual(rows[0][6], "https://x.com/test/1")
        self.assertAlmostEqual(rows[0][7], 0.7)
        self.assertEqual(rows[0][8], "")
        self.assertTrue(str(rows[0][9]).startswith(mining.wib_date()))
        self.assertEqual(rows[0][10], "corpus-only")
        self.assertEqual(rows[1][0], f"mining:{batch}#2")
        # Vault: NO new mining claims.
        self.assertEqual(self._vault_mining_claim_files(), [])
        self.assertEqual(out["claims"][0]["id"], f"mining:{batch}#1")
        self.assertEqual(out["claims"][0]["host"], "x.com")

    def test_store_twice_is_idempotent_duplicate(self):
        batch = self._batch(
            [
                {
                    "url": "https://x.com/test/1",
                    "title": "Tes mining kopi",
                    "text": "Kopi tubruk enak diseduh air 90 derajat.",
                    "provenance": "live-dom",
                },
            ],
            platform="x",
        )
        first = mining.store(
            self.vault, batch, corpus_db_path=self.corpus_db, council_gate=False
        )
        self.assertTrue(first["ok"], first)
        second = mining.store(
            self.vault, batch, corpus_db_path=self.corpus_db, council_gate=False
        )
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["decisions"], {"duplicate": 1})
        self.assertEqual(len(self._claims_rows()), 1)

    def test_store_to_vault_refused_loud(self):
        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        with self.assertRaises(MiningError) as cm:
            mining.store(
                self.vault,
                batch,
                db_path=self.db,
                corpus_db_path=self.corpus_db,
                council_gate=False,
                destination="vault",
            )
        self.assertIn("corpus", str(cm.exception))
        self.assertEqual(self._claims_rows(), [])
        self.assertEqual(self._vault_mining_claim_files(), [])

    def test_store_without_corpus_db_fails_loud(self):
        import os
        import sys
        from unittest import mock

        batch = self._batch(
            [
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        old_env = os.environ.pop("MAYO_CORPUS_DB", None)
        try:
            # Without the Hermes runtime: the plugins.plugin_storage import fails.
            with (
                mock.patch.dict(
                    sys.modules,
                    {"plugins": None, "plugins.plugin_storage": None},
                ),
                self.assertRaises(MiningError) as cm,
            ):
                mining.store(self.vault, batch, council_gate=False)
            self.assertIn("corpus", str(cm.exception).lower())
        finally:
            if old_env is not None:
                os.environ["MAYO_CORPUS_DB"] = old_env

    def test_store_gate_on_approve_goes_to_corpus_with_verdict(self):
        batch = self._batch(
            [
                {"url": self.URL, "text": self.BAD_TEXT, "author_name": "Gosip"},
                {
                    "url": self.URL,
                    "text": self.GOOD_TEXT,
                    "author_name": "Kantor Berita",
                },
            ]
        )
        bad = self.council.review(
            data_dir=self.council_data,
            text=self.BAD_TEXT,
            quote=self.BAD_TEXT,
            url=self.URL,
            platform="facebook",
            author="Penulis Tes",
            date_str="2026-12-04",
            source_ref="tes-gate",
        )
        good = self.council.review(
            data_dir=self.council_data,
            text=self.GOOD_TEXT,
            quote=self.GOOD_TEXT,
            url=self.URL,
            platform="facebook",
            author="Penulis Tes",
            date_str="2026-12-04",
            source_ref="tes-gate",
        )
        self.assertEqual(bad["verdict"], "REJECT", bad)
        self.assertEqual(good["verdict"], "APPROVE", good)
        out = mining.store(
            self.vault,
            batch,
            corpus_db_path=self.corpus_db,
            council_data_dir=self.council_data,
            verdicts={1: bad["verdict_id"], 2: good["verdict_id"]},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stored"], 1)
        self.assertEqual(out["refused"], 1)
        self.assertEqual(out["refused_claims"][0]["verdict"], "REJECT")
        rows = self._claims_rows()
        self.assertEqual(len(rows), 1)
        self.assertIn(good["verdict_id"], rows[0][8])
        self.assertIn("APPROVE", rows[0][8])
        self.assertEqual(self._vault_mining_claim_files(), [])


class XGateDefaultTest(unittest.TestCase):
    """The DOM-provenance gate is on by default for platform x.

    An aggregator x batch with zero live-dom items used to be written;
    now it is refused at collect unless explicitly overridden."""

    def setUp(self):
        import os

        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-xgate-"))
        self.vault = self.tmp / "vault"
        self._old_env = os.environ.pop("MINING_REQUIRE_DOM_PROVENANCE", None)
        self.dom = [
            {
                "url": "https://x.com/a/status/1",
                "text": "post dom satu",
                "provenance": "live-dom",
            },
        ]
        self.mixed = self.dom + [
            {"url": "https://whatisthelatest.ai/top-10/", "text": "post agregator"}
        ]

    def tearDown(self):
        import os

        if self._old_env is None:
            os.environ.pop("MINING_REQUIRE_DOM_PROVENANCE", None)
        else:
            os.environ["MINING_REQUIRE_DOM_PROVENANCE"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_x_mixed_rejected_by_default(self):
        out = mining.collect(self.vault, "x", "read", self.mixed)
        self.assertFalse(out["ok"], out)
        self.assertIn("live-dom", out["error"])
        self.assertTrue(out["dom_provenance_gate"])
        self.assertEqual(list((self.vault / "mining" / "raw").rglob("*.json")), [])

    def test_x_zero_dom_rejected_by_default(self):
        # The aggregator case: an x batch with zero live-dom items.
        out = mining.collect(
            self.vault,
            "x",
            "read",
            [
                {
                    "url": "https://whatisthelatest.ai/top-10/",
                    "text": "GPT-6.2 Cyber dirilis minggu ini",
                }
            ],
        )
        self.assertFalse(out["ok"], out)
        self.assertIn("live-dom", out["error"])

    def test_x_all_dom_accepted_by_default(self):
        out = mining.collect(self.vault, "x", "read", self.dom)
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["dom_provenance_gate"])
        self.assertEqual(out["provenance_dom"], 1)

    def test_x_explicit_false_overrides_default(self):
        out = mining.collect(
            self.vault, "x", "read", self.mixed, require_dom_provenance=False
        )
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["dom_provenance_gate"])

    def test_x_env_zero_overrides_default(self):
        import os

        os.environ["MINING_REQUIRE_DOM_PROVENANCE"] = "0"
        out = mining.collect(self.vault, "x", "read", self.mixed)
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["dom_provenance_gate"])

    def test_threads_mixed_still_accepted_by_default(self):
        # The default gate is ONLY for x — other platforms unchanged.
        out = mining.collect(self.vault, "threads", "read", self.mixed)
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["dom_provenance_gate"])
        self.assertEqual(out["provenance_other"], 1)


class SourceHostLabelTest(unittest.TestCase):
    """The mining source label records the actual host:
    `mining:<platform>:<batch>@<host>` plus a `host` field on the
    draft. A bare `mining:x:<batch>` would claim X even when the item
    came from an aggregator host."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-host-"))
        self.vault = self.tmp / "vault"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _drafts(self, items, platform="x"):
        out = mining.collect(
            self.vault,
            platform,
            "read",
            items,
            topic="tes label host",
            require_dom_provenance=False,
        )
        self.assertTrue(out["ok"], out)
        mining.synthesize(self.vault, out["batch_id"])
        drafts = json.loads(mining.drafts_path(self.vault, out["batch_id"]).read_text())
        return out["batch_id"], drafts["drafts"]

    def test_aggregator_host_in_source_label(self):
        batch, drafts = self._drafts(
            [
                {
                    "url": "https://whatisthelatest.ai/top-10/",
                    "title": "GPT-6.2 Cyber",
                    "text": "GPT-6.2 Cyber dirilis minggu ini dengan kemampuan baru.",
                }
            ]
        )
        self.assertEqual(drafts[0]["host"], "whatisthelatest.ai")
        self.assertEqual(drafts[0]["source"], f"mining:x:{batch}@whatisthelatest.ai")

    def test_platform_host_in_source_label(self):
        batch, drafts = self._drafts(
            [
                {
                    "url": "https://x.com/a/status/123",
                    "title": "Post X",
                    "text": "Kopi tubruk enak diseduh air 90 derajat.",
                }
            ]
        )
        self.assertEqual(drafts[0]["host"], "x.com")
        self.assertEqual(drafts[0]["source"], f"mining:x:{batch}@x.com")

    def test_no_url_has_no_host_suffix(self):
        batch, drafts = self._drafts(
            [{"url": "", "title": "Tanpa URL", "text": "Catatan tanpa tautan apa pun."}]
        )
        self.assertEqual(drafts[0]["host"], "")
        self.assertEqual(drafts[0]["source"], f"mining:x:{batch}")


class RecallCorpusTest(unittest.TestCase):
    """mining_recall() reads mining_claims in corpus.db, not the
    vault or memory, and data_status(subsystem=mining) reports corpus
    counts. Migrated claims with old vault-shaped ids (for example
    'semantic/...--has-mined-insight') must stay recallable; the same
    id shape is used here as a migration replica."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-mining-recall-"))
        self.vault = self.tmp / "vault"
        self.corpus_db = self.tmp / "corpus.db"
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "corpus_recall_fixture",
            _PLUGIN / "corpus.py",  # merged Data: corpus in one dir with mining
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.corpus = mod

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _store_migrated(self, claims):
        # Replica of a migration write, not through store_claims:
        # rows written raw with an `evidence` column (the live table
        # shape) and empty attribution, which backfill then fills.
        conn = self.corpus.connect(self.corpus_db)
        try:
            self.corpus._ensure_mining_claims(conn)
            cols = [c[1] for c in conn.execute("PRAGMA table_info(mining_claims)")]
            if "evidence" not in cols:
                conn.execute("ALTER TABLE mining_claims ADD COLUMN evidence TEXT")
            for c in claims:
                conn.execute(
                    "INSERT INTO mining_claims(claim_id, batch_id, platform, "
                    "host, subject, body, evidence_url, evidence, "
                    "confidence, council_verdicts, moved_at_wib, "
                    "memory_status, group_name, author_name) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '')",
                    (
                        c["claim_id"],
                        c["batch_id"],
                        c.get("platform", ""),
                        c.get("host", ""),
                        c.get("subject", ""),
                        c.get("body", ""),
                        c.get("evidence_url", ""),
                        c.get("evidence", ""),
                        c.get("confidence", 0.7),
                        c.get("council_verdicts", ""),
                        c.get("moved_at_wib", "2026-12-03"),
                        c.get("memory_status", "deprecated"),
                    ),
                )
            conn.commit()
            return {"stored": len(claims)}
        finally:
            conn.close()

    def _migrated_claims(self):
        # Replica of three migrated rows: old vault ids plus evidence
        # carrying group/author markers, the live table shape.
        return [
            {
                "claim_id": "semantic/example-author--has-mined-insight",
                "batch_id": "2026-12-03-965ef4539bc0",
                "platform": "facebook",
                "host": "facebook.com",
                "subject": "Example Author",
                "body": "Pakai akun Email yang banyak.",
                "evidence_url": "",
                "evidence": "2026-12-03-965ef4539bc0#10 [grup: AI Creator Hub "
                "ID 🇮🇩 / 1234567890123456] [oleh: Example Author]",
                "memory_status": "deprecated",
            },
            {
                "claim_id": "semantic/samplego-alixmeng1--has-mined-insight",
                "batch_id": "2026-12-04-d585e8bfac52",
                "platform": "x",
                "host": "x.com",
                "subject": "SampleGo @sample_handle",
                "body": "Catatan tentang akun SampleGo.",
                "evidence_url": "https://x.com/sample_handle/status/2127896784764854404",
                "evidence": "2026-12-04-d585e8bfac52#16 "
                "https://x.com/sample_handle/status/2127896784764854404 "
                "[oleh: SampleGo @sample_handle]",
                "memory_status": "deprecated",
            },
            {
                "claim_id": "semantic/adaro-dividen--has-mined-insight",
                "batch_id": "2026-12-03-b292d00213e8",
                "platform": "x",
                "host": "x.com",
                "subject": "Adaro dividen interim 2026",
                "body": "Cum dividen di pasar reguler pada 3 Desember 2026.",
                "evidence_url": "https://x.com/Stockbit/status/2125800383595606129",
                "evidence": "2026-12-03-b292d00213e8#1 "
                "https://x.com/Stockbit/status/2125800383595606129",
                "memory_status": "deprecated",
            },
        ]

    def test_recall_returns_migrated_claims(self):
        out = self._store_migrated(self._migrated_claims())
        self.assertEqual(out["stored"], 3)
        rec = mining.recall(self.vault, "Example Author", corpus_db_path=self.corpus_db)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["count"], 1)
        row = rec["results"][0]
        self.assertEqual(row["id"], "semantic/example-author--has-mined-insight")
        # Group/author attribution was backfilled from evidence.
        self.assertEqual(row["group_name"], "AI Creator Hub ID 🇮🇩")
        self.assertEqual(row["author_name"], "Example Author")
        self.assertEqual(row["platform"], "facebook")
        self.assertIn(mining.wib_date(), rec["header"])

    def test_recall_matches_author_and_body_tokens(self):
        self._store_migrated(self._migrated_claims())
        rec = mining.recall(self.vault, "SampleGo", corpus_db_path=self.corpus_db)
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["results"][0]["author_name"], "SampleGo")
        self.assertEqual(rec["results"][0]["group_name"], "")
        rec2 = mining.recall(self.vault, "dividen", corpus_db_path=self.corpus_db)
        self.assertEqual(rec2["count"], 1)
        self.assertEqual(
            rec2["results"][0]["id"], "semantic/adaro-dividen--has-mined-insight"
        )
        # No evidence marker -> empty attribution, never guessed.
        self.assertEqual(rec2["results"][0]["group_name"], "")
        self.assertEqual(rec2["results"][0]["author_name"], "")

    def test_recall_empty_query_rejected(self):
        self._store_migrated(self._migrated_claims())
        with self.assertRaises(MiningError):
            mining.recall(self.vault, "   ", corpus_db_path=self.corpus_db)

    def test_recall_nonsense_query_returns_zero_on_populated_corpus(self):
        # Live regression: "zzzqqq tidak ada" once returned 10
        # claims (substring OR match). Correct rule: whole words
        # + AND.
        self._store_migrated(self._migrated_claims())
        rec = mining.recall(
            self.vault, "zzzqqq tidak ada", corpus_db_path=self.corpus_db
        )
        self.assertEqual(rec["count"], 0)
        self.assertIn(mining.wib_date(), rec["header"])

    def test_recall_reads_corpus_not_vault(self):
        # A vault holding old mining claims must NOT surface —
        # recall reads the corpus only. (Replica: claims ONLY in
        # the corpus.)
        self._store_migrated(self._migrated_claims())
        rec = mining.recall(self.vault, "Adaro", corpus_db_path=self.corpus_db)
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["results"][0]["subject"], "Adaro dividen interim 2026")

    def test_status_reports_corpus_counts(self):
        self._store_migrated(self._migrated_claims())
        st = mining.status(self.vault, corpus_db_path=self.corpus_db)
        self.assertTrue(st["ok"])
        self.assertEqual(st["stored_mining_claims"], 3)
        self.assertEqual(st["corpus"]["total_claims"], 3)
        self.assertEqual(st["corpus"]["by_platform"], {"facebook": 1, "x": 2})
        self.assertEqual(st["corpus"]["by_memory_status"], {"deprecated": 3})
        self.assertEqual(st["corpus"]["attributed"]["with_group_name"], 1)
        self.assertEqual(st["corpus"]["attributed"]["with_author_name"], 2)

    def test_status_corpus_unreachable_reports_error_not_raise(self):
        import os
        from unittest import mock

        # Without --corpus-db / env / Hermes runtime: status still
        # answers (a report), no raise — the corpus is reported
        # missing.
        with mock.patch.dict(os.environ, {"MAYO_CORPUS_DB": ""}):
            st = mining.status(self.vault)
        self.assertTrue(st["ok"])
        self.assertIsNone(st["stored_mining_claims"])
        self.assertIsNone(st["corpus"])
        self.assertIn("corpus_error", st)

    def test_store_passes_group_and_author_to_corpus(self):
        # Full flow: item with author/group ->
        # collect/synthesize/store -> columns filled in the corpus
        # (NEW claims need no backfill).
        items = [
            {
                "url": "https://www.facebook.com/groups/1234567890123456/posts/1/",
                "title": "Post grup",
                "text": "Tips kreator konten pemula di grup.",
                "provenance": "live-dom",
                "author_name": "Example Author",
                "group_name": "AI Creator Hub ID 🇮🇩",
                "group_slug": "1234567890123456",
            }
        ]
        out = mining.collect(self.vault, "facebook", "read", items, topic="tes")
        self.assertTrue(out["ok"], out)
        mining.synthesize(self.vault, out["batch_id"])
        stored = mining.store(
            self.vault,
            out["batch_id"],
            corpus_db_path=self.corpus_db,
            council_gate=False,
        )
        self.assertTrue(stored["ok"], stored)
        self.assertEqual(stored["stored"], 1)
        rec = mining.recall(self.vault, "kreator", corpus_db_path=self.corpus_db)
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["results"][0]["group_name"], "AI Creator Hub ID 🇮🇩")
        self.assertEqual(rec["results"][0]["author_name"], "Example Author")


if __name__ == "__main__":
    unittest.main()
