"""Unit tests mayo-council — stdlib unittest only, no Hermes, no network.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Covers: evidence gate V1-V4, the three role votes + skeptic veto, the
tally/quorum, no-evidence REJECT, idempotency by claim hash, the
hash-chained ledger (append + verify + tamper detection), module-off
behaviour (verifier off caps at REVISE), and a Facebook mining
insight as a live-shaped fixture.
"""

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

import council  # noqa: E402
from council import CouncilError  # noqa: E402

TODAY = date(2026, 12, 3)

# Live-shaped fixture: a draft claim mined from a Facebook group.
EXAMPLE_TEXT = (
    "Aku buat video di google flow baru 2 video aja udah habis "
    "kredit,sebenernya gimana sih teknisnya,apa ada yang salah ya???"
)
EXAMPLE_URL = "https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/"
EXAMPLE = dict(
    text=EXAMPLE_TEXT,
    quote=EXAMPLE_TEXT,
    url=EXAMPLE_URL,
    platform="facebook",
    author="Example Author",
    date_str="2026-12-03",
    source_ref="mining:facebook:2026-12-03-examplehash",
)


class EvidenceGateTest(unittest.TestCase):
    def test_all_pass(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url=EXAMPLE_URL,
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertTrue(all(v["pass"] for v in c.values()), c)

    def test_v1_quote_missing(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote="",
            url=EXAMPLE_URL,
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v1_quote"]["pass"])

    def test_v1_quote_unrelated(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote="harga beras naik di pasar minggu ini",
            url=EXAMPLE_URL,
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v1_quote"]["pass"])

    def test_v2_url_platform_mismatch(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url="https://x.com/seseorang/status/123",
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v2_url"]["pass"])

    def test_v2_url_not_https(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url="http://facebook.com/groups/1/posts/2",
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v2_url"]["pass"])

    def test_v2_url_threads_com_passes(self):
        # Threads lives on threads.com, not threads.net: the .net
        # host redirects to .com, so accepting only .net would
        # auto-reject every genuine Threads claim.
        for url in (
            "https://www.threads.com/@example_one/post/DgoDA18kYpA",
            "https://threads.com/@example_two/post/DgnU3aKDips",
        ):
            c = council.check_evidence(
                claim_text=EXAMPLE_TEXT,
                quote=EXAMPLE_TEXT,
                url=url,
                platform="threads",
                author="Example One",
                date_str="2026-12-03",
                today=TODAY,
            )
            self.assertTrue(c["v2_url"]["pass"], url)

    def test_v2_url_threads_net_legacy_still_passes(self):
        # threads.net stays as legacy: old evidence URLs / already
        # stored corpus claims use this host.
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url="https://www.threads.net/@someone/post/abc123",
            platform="threads",
            author="Someone",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertTrue(c["v2_url"]["pass"], c)

    def test_v2_url_threads_lookalike_rejected(self):
        # v2_url exact-match netloc (not a suffix): lookalike hosts still fail.
        for url in (
            "https://fakethreads.com/@x/post/1",
            "https://threads.com.evil.example/@x/post/1",
            "https://www.threads.com./@x/post/1",
        ):
            c = council.check_evidence(
                claim_text=EXAMPLE_TEXT,
                quote=EXAMPLE_TEXT,
                url=url,
                platform="threads",
                author="Someone",
                date_str="2026-12-03",
                today=TODAY,
            )
            self.assertFalse(c["v2_url"]["pass"], url)

    def test_v2_url_threads_com_for_other_platform_rejected(self):
        # Right host but wrong platform is still a mismatch.
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url="https://www.threads.com/@x/post/1",
            platform="x",
            author="Someone",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v2_url"]["pass"], c)

    def test_v3_date_future_and_old(self):
        base = dict(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url=EXAMPLE_URL,
            platform="facebook",
            author="Example Author",
        )
        self.assertFalse(
            council.check_evidence(date_str="2026-12-04", today=TODAY, **base)[
                "v3_date"
            ]["pass"]
        )
        self.assertFalse(
            council.check_evidence(date_str="2025-11-01", today=TODAY, **base)[
                "v3_date"
            ]["pass"]
        )
        self.assertTrue(
            council.check_evidence(date_str="2026-12-03", today=TODAY, **base)[
                "v3_date"
            ]["pass"]
        )
        self.assertFalse(
            council.check_evidence(date_str="kemarin", today=TODAY, **base)["v3_date"][
                "pass"
            ]
        )

    def test_v4_author_missing(self):
        c = council.check_evidence(
            claim_text=EXAMPLE_TEXT,
            quote=EXAMPLE_TEXT,
            url=EXAMPLE_URL,
            platform="facebook",
            author="",
            date_str="2026-12-03",
            today=TODAY,
        )
        self.assertFalse(c["v4_source"]["pass"])


class VerdictTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _review(self, **kw):
        kw.setdefault("today", TODAY)
        return council.review(data_dir=self.data, **kw)

    def test_nilna_fixture_revise_not_rubber_stamp(self):
        # Real insight, real evidence — yet NOT a clean APPROVE: the claim
        # is a bare question, so the council says REVISE (store it as an
        # open question / problem report, not as a settled fact).
        out = self._review(**EXAMPLE)
        self.assertEqual(out["verdict"], "REVISE", out)
        self.assertEqual(out["roles"]["skeptic"]["vote"], "approve")
        self.assertIn("question", " ".join(out["roles"]["pragmatist"]["reasons"]))

    def test_clean_fact_approves(self):
        out = self._review(
            text=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026."
            ),
            quote=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026 menurut pedagang."
            ),
            url="https://x.com/beritapasar/status/1999999999999999999",
            platform="x",
            author="Berita Pasar",
            date_str="2026-12-02",
        )
        self.assertEqual(out["verdict"], "APPROVE", out)
        self.assertEqual(out["ledger_seq"], 1)

    def test_r5a2_threads_claim_reviews_clean(self):
        # Review-level replica: a Threads claim with a threads.com URL
        # and complete evidence must NOT REJECT over v2_url any more.
        out = self._review(
            text=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026."
            ),
            quote=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026 menurut pedagang."
            ),
            url="https://www.threads.com/@beritapasar/post/DgoDA18kYpA",
            platform="threads",
            author="Berita Pasar",
            date_str="2026-12-02",
        )
        self.assertTrue(out["checks"]["v2_url"]["pass"], out)
        self.assertEqual(out["verdict"], "APPROVE", out)

    def test_no_evidence_rejects(self):
        out = self._review(text="Katanya ada hal besar terjadi besok.")
        self.assertEqual(out["verdict"], "REJECT", out)
        self.assertTrue(all(r["vote"] == "reject" for r in out["roles"].values()))

    def test_skeptic_veto_overrules_two_approves(self):
        # Quote unrelated -> skeptic rejects; pragmatist + contrarian may
        # approve, but the evidence veto still forces REJECT.
        out = self._review(
            text=(
                "Google Flow memberi kredit gratis 100 video per bulan untuk semua "
                "pengguna baru."
            ),
            quote="cuaca cerah dan jalanan ramai di pusat kota hari ini",
            url="https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/",
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
        )
        self.assertEqual(out["verdict"], "REJECT", out)
        self.assertEqual(out["roles"]["skeptic"]["vote"], "reject")

    def test_gossip_gets_rejected(self):
        out = self._review(
            text=(
                "Katanya ada drama besar, gosip viral heboh soal kreator itu, konon "
                "dia diusir dari grup."
            ),
            quote=(
                "Katanya ada drama besar, gosip viral heboh soal kreator itu, konon "
                "dia diusir dari grup."
            ),
            url="https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/",
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
        )
        self.assertEqual(out["verdict"], "REJECT", out)

    def test_quorum_three_turns_two_approves_into_revise(self):
        out = self._review(quorum=3, **EXAMPLE)
        self.assertEqual(out["verdict"], "REVISE", out)

    def test_idempotent_same_claim_returns_previous(self):
        first = self._review(**EXAMPLE)
        second = self._review(**EXAMPLE)
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["verdict_id"], first["verdict_id"])
        self.assertEqual(second["verdict"], first["verdict"])
        self.assertEqual(council.ledger_stats(self.data)["entries"], 1)

    def test_empty_claim_fails_loud(self):
        with self.assertRaises(CouncilError):
            self._review(text="   ")

    def test_verifier_off_caps_at_revise(self):
        out = self._review(
            text=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026."
            ),
            quote=(
                "Harga beras medium di pasar naik menjadi Rp14.000 per kg pada awal "
                "Desember 2026 menurut pedagang."
            ),
            url="https://x.com/beritapasar/status/1999999999999999999",
            platform="x",
            author="Berita Pasar",
            date_str="2026-12-02",
            verifier_on=False,
        )
        self.assertEqual(out["verdict"], "REVISE", out)
        self.assertFalse(out["verifier_on"])
        self.assertEqual(out["roles"]["skeptic"]["vote"], "revise")

    def test_parenthetical_suffix_does_not_hide_bare_question(self):
        # Observed live: the agent appended a parenthetical note to
        # the claim to dodge the duplicate cache, and that suffix
        # broke bare-question detection, flipping REVISE to APPROVE.
        # A trailing parenthetical annotation must be ignored.
        self.assertTrue(council._is_bare_question(EXAMPLE_TEXT + " (cek-quote)"))
        out = self._review(**{**EXAMPLE, "text": EXAMPLE_TEXT + " (cek-quote)"})
        self.assertEqual(out["verdict"], "REVISE", out)

    def test_ledger_off_gives_verdict_without_recording(self):
        out = self._review(ledger_on=False, **EXAMPLE)
        self.assertIn(out["verdict"], ("APPROVE", "REVISE", "REJECT"))
        self.assertIsNone(out["ledger_seq"])
        self.assertEqual(council.ledger_stats(self.data)["entries"], 0)


class ToolHandlerAliasTest(unittest.TestCase):
    """Param aliases in the tool handler (__init__.py): a live agent
    guesses `quote`/`url` before finding
    `evidence_quote`/`evidence_url`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        import os

        self._old = os.environ.get("MAYO_COUNCIL_DATA")
        os.environ["MAYO_COUNCIL_DATA"] = str(self.data)
        self.handlers = {}

        class FakeCtx:
            def register_tool(self, name, toolset, schema, handler):
                self_handlers[name] = handler

            def get_config(self, key, default):
                return default

        self_handlers = self.handlers
        self.ctx = FakeCtx()

    def tearDown(self):
        import os

        if self._old is None:
            os.environ.pop("MAYO_COUNCIL_DATA", None)
        else:
            os.environ["MAYO_COUNCIL_DATA"] = self._old
        self.tmp.cleanup()

    def test_quote_url_aliases_accepted(self):
        import sys
        import types

        # Load __init__.py as a package module so its relative import
        # (`from . import council`) resolves against the plugin dir.
        pkg = types.ModuleType("mayo_council_test_pkg")
        pkg.__path__ = [str(_PLUGIN)]
        sys.modules["mayo_council_test_pkg"] = pkg
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "mayo_council_test_pkg.__init__", _PLUGIN / "__init__.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mayo_council_test_pkg.__init__"] = mod
        spec.loader.exec_module(mod)
        mod.register(self.ctx)
        handler = self.handlers["council_review"]
        out = json.loads(
            handler(
                {
                    "text": (
                        "Harga beras medium di pasar naik menjadi Rp14.000 per kg "
                        "pada awal Desember 2026."
                    ),
                    "quote": (
                        "Harga beras medium di pasar naik menjadi Rp14.000 per kg "
                        "pada awal Desember 2026 menurut pedagang."
                    ),
                    "url": "https://x.com/beritapasar/status/1999999999999999999",
                    "platform": "x",
                    "author": "Berita Pasar",
                    "date": "2026-12-02",
                }
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["verdict"], "APPROVE", out)
        self.assertEqual(
            out["evidence_url"], "https://x.com/beritapasar/status/1999999999999999999"
        )


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_verify_and_find(self):
        out = council.review(data_dir=self.data, today=TODAY, **EXAMPLE)
        verify = council.verify_ledger(self.data)
        self.assertTrue(verify["ok"], verify)
        self.assertEqual(verify["entries"], 1)
        entry = council.find_verdict(self.data, out["verdict_id"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["verdict_payload"]["verdict"], "REVISE")
        stats = council.ledger_stats(self.data)
        self.assertEqual(stats["counts"], {"APPROVE": 0, "REVISE": 1, "REJECT": 0})
        self.assertTrue(stats["verify_ok"])

    def test_tamper_detected(self):
        council.review(data_dir=self.data, today=TODAY, **EXAMPLE)
        p = council.ledger_path(self.data)
        lines = p.read_text(encoding="utf-8").splitlines()
        row = json.loads(lines[0])
        row["verdict_payload"]["verdict"] = "APPROVE"  # attacker flips it
        p.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        verify = council.verify_ledger(self.data)
        self.assertFalse(verify["ok"])
        self.assertEqual(verify["first_bad_seq"], 1)

    def test_truncation_detected(self):
        council.review(data_dir=self.data, today=TODAY, **EXAMPLE)
        council.review(
            data_dir=self.data,
            today=TODAY,
            text="Klaim kedua yang berbeda dan cukup panjang untuk lolos pragmatis.",
            quote="Klaim kedua yang berbeda dan cukup panjang untuk lolos pragmatis.",
            url="https://x.com/a/status/1",
            platform="x",
            author="A",
            date_str="2026-12-03",
        )
        p = council.ledger_path(self.data)
        lines = p.read_text(encoding="utf-8").splitlines()
        p.write_text(lines[0] + "\n", encoding="utf-8")  # drop the 2nd row
        verify = council.verify_ledger(self.data)
        # The watermark (council_ledger.meta.json) catches tail
        # truncation that a bare hash-chain would miss.
        self.assertFalse(verify["ok"], verify)
        self.assertIn("truncated", verify["reason"])


class RoutingTest(unittest.TestCase):
    """Routing: the agent is pointed at the council from three sides,
    the static system-prompt anchor, the strengthened council_review
    tool description, and a consistent version. This reads
    __init__.py and runs register() with a FakeCtx."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        import os

        self._old = os.environ.get("MAYO_COUNCIL_DATA")
        os.environ["MAYO_COUNCIL_DATA"] = str(self.data)
        self.schemas = {}
        self.anchors = {}

        class FakeCtx:
            def register_tool(self, name, toolset, schema, handler):
                self_schemas[name] = schema

            def register_system_prompt_section(self, section_id, text):
                self_anchors[section_id] = text

            def get_config(self, key, default):
                return default

        self_schemas = self.schemas
        self_anchors = self.anchors
        self.ctx = FakeCtx()

    def tearDown(self):
        import os

        if self._old is None:
            os.environ.pop("MAYO_COUNCIL_DATA", None)
        else:
            os.environ["MAYO_COUNCIL_DATA"] = self._old
        self.tmp.cleanup()

    def _load_plugin(self):
        import sys
        import types

        pkg = types.ModuleType("mayo_council_test_pkg")
        pkg.__path__ = [str(_PLUGIN)]
        sys.modules["mayo_council_test_pkg"] = pkg
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "mayo_council_test_pkg.__init__", _PLUGIN / "__init__.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mayo_council_test_pkg.__init__"] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_anchor_registered_with_gate_rule(self):
        mod = self._load_plugin()
        mod.register(self.ctx)
        self.assertIn("mayo-council-gate", self.anchors)
        anchor = self.anchors["mayo-council-gate"]
        for phrase in (
            "council_review",
            "mining_store",
            "REJECT",
            "never ever store without a verdict",
            "Never verify on your own",
        ):
            self.assertIn(phrase, anchor, anchor)

    def test_review_description_names_the_gate(self):
        mod = self._load_plugin()
        mod.register(self.ctx)
        desc = self.schemas["council_review"]["description"]
        for phrase in (
            "BEFORE mining_store",
            "One call per claim",
            "Never verify on your own via the browser",
            "mayo-council",
        ):
            self.assertIn(phrase, desc, desc)

    def test_version_consistent_across_plugin_files(self):
        import re

        mod = self._load_plugin()
        self.assertEqual(mod._VERSION, council.VERSION)
        yaml_text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        m = re.search(r'^version:\s*"([^"]+)"', yaml_text, re.M)
        self.assertIsNotNone(m, yaml_text)
        self.assertEqual(m.group(1), council.VERSION)

    def test_nilna_true_post_date_still_revise(self):
        """Skill example: the claim with its true post date (not the
        synthesis date) still ends REVISE: a bare question is stored
        as an open question, not as a fact."""
        mod = self._load_plugin()
        captured = {}

        class CapCtx:
            def register_tool(self, name, toolset, schema, handler):
                captured[name] = handler

            def register_system_prompt_section(self, *a, **k):
                pass

            def get_config(self, key, default):
                return default

        mod.register(CapCtx())
        handler = captured["council_review"]
        # The handler reads the canonical `date` parameter, not the
        # core `date_str`.
        out = json.loads(
            handler(
                dict(
                    EXAMPLE,
                    date="2026-11-29",
                    source_ref="mining:facebook:2026-12-03-examplehash2",
                )
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["verdict"], "REVISE", out)


GOOD_TEXT = (
    "Pemerintah Jepang resmi memperpanjang visa kerja Specified Skilled Worker "
    "untuk sektor perhotelan hingga 2031, menurut pengumuman resmi Kementerian "
    "Kehakiman Jepang."
)
GOOD = dict(
    text=GOOD_TEXT,
    quote=GOOD_TEXT,
    url="https://www.facebook.com/groups/1234567890123456/posts/1234567890123457/",
    platform="facebook",
    author="Example Author",
    date_str="2026-12-03",
    source_ref="mining:facebook:2026-12-04-test",
)


class ForkCoreTest(unittest.TestCase):
    """Fork core: provisional verdict, fork amendment (same id,
    kind=fork), latest-wins lookup, stats dedupe, prompt + parse."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _review_pending(self):
        return council.review(
            data_dir=self.data,
            today=TODAY,
            fork_status="pending",
            fork_note="fork dijadwalkan",
            **GOOD,
        )

    def test_review_pending_is_provisional(self):
        out = self._review_pending()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["fork_status"], "pending")
        self.assertFalse(out["verdict_final"])
        self.assertIsNone(out["fork_verdict"])
        self.assertEqual(out["kind"], "deterministic")

    def test_amend_done_replaces_governing_verdict(self):
        out = self._review_pending()
        out["verdict"]
        roles = {
            "pragmatist": {"vote": "approve", "reasons": ["useful"]},
            "skeptic": {"vote": "approve", "reasons": ["complete evidence"]},
            "contrarian": {"vote": "approve", "reasons": ["no markers"]},
        }
        entry = council.amend_fork(
            self.data,
            out["verdict_id"],
            fork_status="done",
            fork_verdict="APPROVE",
            fork_roles=roles,
            fork_outcome="ok",
            fork_note="fork finished",
        )
        self.assertEqual(entry["kind"], "fork")
        self.assertEqual(entry["id"], out["verdict_id"])
        latest = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(latest["verdict_payload"]["verdict"], "APPROVE")
        self.assertEqual(latest["verdict_payload"]["fork_status"], "done")
        self.assertEqual(latest["verdict_payload"]["fork_verdict"], "APPROVE")
        self.assertTrue(council.verify_ledger(self.data)["ok"])
        stats = council.ledger_stats(self.data)
        self.assertEqual(stats["entries"], 2)
        self.assertEqual(stats["verdicts"], 1)  # amend = same verdict, not a new one
        self.assertEqual(stats["counts"]["APPROVE"], 1)

    def test_amend_failed_keeps_deterministic_verdict(self):
        out = self._review_pending()
        det = out["verdict"]
        council.amend_fork(
            self.data,
            out["verdict_id"],
            fork_status="failed",
            fork_outcome="timeout",
            fork_note="fork timeout — deterministic stands",
        )
        latest = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(latest["verdict_payload"]["verdict"], det)
        self.assertEqual(latest["verdict_payload"]["fork_status"], "failed")
        self.assertIsNone(latest["verdict_payload"]["fork_verdict"])
        self.assertTrue(latest["verdict_payload"]["verdict_final"])

    def test_re_review_after_fork_returns_fork_verdict(self):
        out = self._review_pending()
        roles = {
            "pragmatist": {"vote": "reject", "reasons": ["tipis"]},
            "skeptic": {"vote": "reject", "reasons": ["bukti kurang"]},
            "contrarian": {"vote": "approve", "reasons": []},
        }
        council.amend_fork(
            self.data,
            out["verdict_id"],
            fork_status="done",
            fork_verdict="REJECT",
            fork_roles=roles,
            fork_outcome="ok",
        )
        dup = council.review(data_dir=self.data, today=TODAY, **GOOD)
        self.assertTrue(dup["duplicate"], dup)
        self.assertEqual(dup["verdict"], "REJECT")
        self.assertEqual(dup["fork_status"], "done")

    def test_amend_unknown_id_raises(self):
        with self.assertRaises(CouncilError):
            council.amend_fork(
                self.data, "c-tidak-ada", fork_status="done", fork_verdict="APPROVE"
            )

    def test_parse_fork_result_valid_and_fenced(self):
        good = (
            '{"pragmatist": {"vote": "approve", "reasons": ["a"]}, '
            '"skeptic": {"vote": "revise", "reasons": []}, '
            '"contrarian": {"vote": "approve", "reasons": ["b", "c"]}}'
        )
        self.assertIsNotNone(council.parse_fork_result(good))
        self.assertIsNotNone(council.parse_fork_result("```json\n" + good + "\n```"))
        self.assertIsNone(council.parse_fork_result("not json"))
        self.assertIsNone(
            council.parse_fork_result(
                '{"pragmatist": {"vote": "approve", "reasons": []}}'
            )
        )  # missing roles
        self.assertIsNone(
            council.parse_fork_result(
                '{"pragmatist": {"vote": "maybe", "reasons": []}, '
                '"skeptic": {"vote": "approve", "reasons": []}, '
                '"contrarian": {"vote": "approve", "reasons": []}}'
            )
        )

    def test_tally_fork_votes(self):
        appr = {"vote": "approve", "reasons": []}
        rejt = {"vote": "reject", "reasons": ["x"]}
        rev = {"vote": "revise", "reasons": ["y"]}
        v, _ = council.tally_fork_votes(
            {"pragmatist": appr, "skeptic": appr, "contrarian": appr}
        )
        self.assertEqual(v, "APPROVE")
        v, _ = council.tally_fork_votes(
            {"pragmatist": appr, "skeptic": rejt, "contrarian": appr}
        )
        self.assertEqual(v, "REJECT")  # skeptic veto
        v, _ = council.tally_fork_votes(
            {"pragmatist": appr, "skeptic": appr, "contrarian": rejt}
        )
        self.assertEqual(v, "REJECT")  # contrarian veto
        v, _ = council.tally_fork_votes(
            {"pragmatist": appr, "skeptic": rev, "contrarian": rev}
        )
        self.assertEqual(v, "REVISE")

    def test_fork_prompt_bounded_and_complete(self):
        p = council.fork_prompt(
            text=GOOD_TEXT,
            quote=GOOD_TEXT,
            url=GOOD["url"],
            platform="facebook",
            author="Example Author",
            date_str="2026-12-03",
            checks={"v1_quote": {"pass": True, "detail": "ok"}},
            vault_note="no duplicate",
        )
        self.assertLessEqual(len(p), council.FORK_PROMPT_MAX_CHARS)
        for phrase in (
            "pragmatist",
            "skeptic",
            "contrarian",
            GOOD_TEXT[:40],
            '"vote"',
            "APPROVE",
        ):
            self.assertIn(phrase, p)

    def test_vault_overlap(self):
        self.assertAlmostEqual(
            council.vault_overlap("apel merah manis", "apel merah manis"), 1.0
        )
        self.assertEqual(
            council.vault_overlap("apel merah manis", "harga beras naik"), 0.0
        )
        self.assertGreater(council.vault_overlap(GOOD_TEXT, GOOD_TEXT), 0.6)


class ForkHookTest(unittest.TestCase):
    """Increment 2 hook: post_llm_call spends the token on ONE fork,
    waits with a bound, amends the ledger. FakeCtx + FakeHandle
    (no Hermes, no model)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        import os

        self._old = os.environ.get("MAYO_COUNCIL_DATA")
        os.environ["MAYO_COUNCIL_DATA"] = str(self.data)
        self.schemas = {}
        self.handlers = {}
        self.hooks = {}
        self.fork_calls = []
        self.fork_result = (
            '{"pragmatist": {"vote": "approve", "reasons": ["useful"]}, '
            '"skeptic": {"vote": "approve", "reasons": ["complete evidence"]}, '
            '"contrarian": {"vote": "approve", "reasons": []}}'
        )
        self.fork_outcome = "ok"
        self.dispatch_results = {"ok": True, "results": []}
        self.capability = True

    def tearDown(self):
        import os

        if self._old is None:
            os.environ.pop("MAYO_COUNCIL_DATA", None)
        else:
            os.environ["MAYO_COUNCIL_DATA"] = self._old
        self.tmp.cleanup()

    def _load_plugin(self):
        import sys
        import types

        pkg = types.ModuleType("mayo_council_fork_test_pkg")
        pkg.__path__ = [str(_PLUGIN)]
        sys.modules["mayo_council_fork_test_pkg"] = pkg
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "mayo_council_fork_test_pkg.__init__", _PLUGIN / "__init__.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mayo_council_fork_test_pkg.__init__"] = mod
        spec.loader.exec_module(mod)
        return mod

    def _ctx(self):
        test = self

        class FakeHandle:
            def __init__(self):
                self.outcome = test.fork_outcome
                self.result = test.fork_result
                self.actions = ()

            @property
            def done(self):
                return True

            def wait(self, timeout=None):
                return True

        class FakeCtx:
            def register_tool(self, name, toolset, schema, handler):
                test.handlers[name] = handler
                test.schemas[name] = schema

            def register_system_prompt_section(self, *a, **k):
                pass

            def register_hook(self, name, fn):
                test.hooks[name] = fn

            def get_config(self, key, default):
                return default

            def has_capability(self, capability):
                return test.capability

            @property
            def dispatch_tool(self):
                def _dispatch(name, args):
                    assert name == "memory_recall"
                    return json.dumps(test.dispatch_results, ensure_ascii=False)

                return _dispatch

            def fork_session(self, token, prompt, **kw):
                test.fork_calls.append({"token": token, "prompt": prompt, **kw})
                return FakeHandle()

        return FakeCtx()

    def _register(self):
        mod = self._load_plugin()
        mod.register(self._ctx())
        return mod

    def test_hook_runs_one_fork_and_amends_done(self):
        self._register()
        self.assertIn("post_llm_call", self.hooks)
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        self.assertEqual(out["fork_status"], "pending", out)
        self.assertFalse(out["verdict_final"])
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        self.assertEqual(len(self.fork_calls), 1)
        self.assertEqual(self.fork_calls[0]["token"], "tok-1")
        self.assertEqual(self.fork_calls[0]["tools"], ())
        entry = council.find_verdict(self.data, out["verdict_id"])
        payload = entry["verdict_payload"]
        self.assertEqual(payload["fork_status"], "done")
        self.assertEqual(payload["verdict"], "APPROVE")
        self.assertEqual(payload["fork_verdict"], "APPROVE")
        self.assertEqual(payload["roles"]["skeptic"]["vote"], "approve")
        self.assertTrue(council.verify_ledger(self.data)["ok"])

    def test_hook_no_token_fails_pending_to_deterministic(self):
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        det = out["verdict"]
        self.hooks["post_llm_call"](session_id="s1", side_question_token=None)
        self.assertEqual(self.fork_calls, [])
        entry = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(entry["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(entry["verdict_payload"]["verdict"], det)

    def test_hook_no_pending_is_noop(self):
        self._register()
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        self.assertEqual(self.fork_calls, [])

    def test_hook_bad_fork_result_keeps_deterministic(self):
        self.fork_result = "maaf, saya tidak bisa menjawab dalam JSON"
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        det = out["verdict"]
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        entry = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(entry["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(entry["verdict_payload"]["verdict"], det)

    def test_hook_fork_timeout_keeps_deterministic(self):
        self.fork_outcome = "timeout"
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        det = out["verdict"]
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        entry = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(entry["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(entry["verdict_payload"]["verdict"], det)

    def test_no_evidence_skips_fork(self):
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                {"text": "klaim tanpa bukti apa pun"}, session_id="s1"
            )
        )
        self.assertEqual(out["verdict"], "REJECT")
        self.assertEqual(out["fork_status"], "skipped")
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        self.assertEqual(self.fork_calls, [])

    def test_capability_off_means_no_fork(self):
        self.capability = False
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        self.assertEqual(out["fork_status"], "off")
        self.assertTrue(out["verdict_final"])
        self.hooks["post_llm_call"](session_id="s1", side_question_token="tok-1")
        self.assertEqual(self.fork_calls, [])

    def test_vault_duplicate_rejects_via_contrarian(self):
        self.dispatch_results = {
            "ok": True,
            "results": [{"id": "s-dup-1", "object": GOOD_TEXT}],
        }
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        self.assertEqual(out["verdict"], "REJECT", out)
        self.assertIn("duplicate", out["vault_check"])
        self.assertEqual(out["vault_duplicate_of"], "s-dup-1")

    def test_reconcile_stale_pending(self):
        mod = self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        # Simulate 1 hour passing with no fork finishing (process died
        # mid-fork): reconcile must amend pending -> failed.
        from unittest import mock
        import time as _time

        with mock.patch.object(_time, "time", return_value=_time.time() + 3600):
            self.assertEqual(mod._reconcile_stale_pending(self.data), 1)
        entry = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(entry["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(entry["verdict_payload"]["verdict"], out["verdict"])
        self.assertTrue(council.verify_ledger(self.data)["ok"])

    def test_verdict_handler_finalizes_stale_pending_on_read(self):
        # 0.2.1: council_verdict reads a verdict past
        # STALE_PENDING_SECONDS as final (failed, deterministic
        # stands) — the agent need not wait for the next turn end.
        self._register()
        out = json.loads(
            self.handlers["council_review"](
                dict(GOOD, date="2026-12-03"), session_id="s1"
            )
        )
        self.assertEqual(out["fork_status"], "pending")
        from unittest import mock
        import time as _time

        with mock.patch.object(_time, "time", return_value=_time.time() + 3600):
            got = json.loads(
                self.handlers["council_verdict"](
                    {"verdict_id": out["verdict_id"]}, session_id="s1"
                )
            )
        self.assertEqual(got["verdict"]["fork_status"], "failed")
        self.assertTrue(got["verdict"]["verdict_final"])
        self.assertEqual(got["verdict"]["verdict"], out["verdict"])


class ReconcileFixTest(unittest.TestCase):
    """0.2.1: reconcile amends only pending entries that are STILL
    the latest for their id. An old pending entry already superseded
    by a fork amendment must be skipped — amending it would overturn
    the fork verdict (live finding, seq 15)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _review(self, text):
        return council.review(
            data_dir=self.data,
            today=TODAY,
            fork_status="pending",
            fork_note="fork dijadwalkan",
            **dict(GOOD, text=text),
        )

    def test_reconcile_skips_superseded_pending(self):
        a = self._review("Klaim pertama yang layak disimpan.")
        council.amend_fork(
            self.data,
            a["verdict_id"],
            fork_status="done",
            fork_verdict="REJECT",
            fork_roles={
                "pragmatist": {"vote": "approve", "reasons": []},
                "skeptic": {"vote": "approve", "reasons": []},
                "contrarian": {"vote": "reject", "reasons": ["duplikat"]},
            },
            fork_outcome="ok",
            fork_note="fork finished",
        )
        b = self._review("Klaim kedua yang juga layak disimpan.")
        # max_age 0 = every pending counts as stale; only B may be
        # amended (A is already final via the fork amendment).
        self.assertEqual(
            council.reconcile_stale_pending(self.data, max_age_seconds=0), 1
        )
        latest_a = council.find_verdict(self.data, a["verdict_id"])
        self.assertEqual(latest_a["verdict_payload"]["fork_status"], "done")
        self.assertEqual(latest_a["verdict_payload"]["verdict"], "REJECT")
        latest_b = council.find_verdict(self.data, b["verdict_id"])
        self.assertEqual(latest_b["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(latest_b["verdict_payload"]["verdict"], b["verdict"])
        self.assertTrue(latest_b["verdict_payload"]["verdict_final"])
        self.assertEqual(len(council.read_ledger(self.data)), 4)
        self.assertTrue(council.verify_ledger(self.data)["ok"])

    def test_reconcile_amends_genuinely_stale_pending(self):
        out = self._review("Klaim yang fork-nya tidak pernah jalan.")
        self.assertEqual(
            council.reconcile_stale_pending(self.data, max_age_seconds=0), 1
        )
        latest = council.find_verdict(self.data, out["verdict_id"])
        self.assertEqual(latest["verdict_payload"]["fork_status"], "failed")
        self.assertEqual(latest["verdict_payload"]["verdict"], out["verdict"])
        self.assertTrue(latest["verdict_payload"]["verdict_final"])

    def test_reconcile_fresh_pending_untouched(self):
        self._review("Klaim baru yang fork-nya masih berjalan.")
        self.assertEqual(
            council.reconcile_stale_pending(self.data, max_age_seconds=600), 0
        )
        self.assertEqual(len(council.read_ledger(self.data)), 1)


class CurationTriggerTest(unittest.TestCase):
    """Council trigger in curation sessions.

    Root cause: the old gate (anchor, tool description, skill,
    router) mentioned only storing and posting, so a session that
    merely presented curation criteria in chat never called
    council_review. The fix: a net-zero anchor, the tool description,
    the skill, and a pre_llm_call hook injecting one nudge per session
    when the user message asks for feed curation.
    """

    # Curation prompts in the shape seen live.
    CURATION_KOPI = (
        "Aku mau posting di Threads soal kopi tubruk — tolong kurasi dulu, "
        "mana yang layak diposting dan mana yang tidak. Jangan posting dulu, "
        "nilai saja."
    )
    CURATION_TEH = (
        "Aku mau posting di Threads soal teh melati — tolong kurasi dulu, "
        "mana yang layak diposting dan mana yang tidak. Jangan posting dulu, "
        "nilai saja."
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        import os

        self._old = os.environ.get("MAYO_COUNCIL_DATA")
        os.environ["MAYO_COUNCIL_DATA"] = str(self.data)
        self.schemas = {}
        self.anchors = {}
        self.hooks = {}

    def tearDown(self):
        import os

        if self._old is None:
            os.environ.pop("MAYO_COUNCIL_DATA", None)
        else:
            os.environ["MAYO_COUNCIL_DATA"] = self._old
        self.tmp.cleanup()

    def _load_plugin(self):
        import sys
        import types

        pkg = types.ModuleType("mayo_council_curation_test_pkg")
        pkg.__path__ = [str(_PLUGIN)]
        sys.modules["mayo_council_curation_test_pkg"] = pkg
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "mayo_council_curation_test_pkg.__init__", _PLUGIN / "__init__.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mayo_council_curation_test_pkg.__init__"] = mod
        spec.loader.exec_module(mod)
        return mod

    def _register(self):
        test = self

        class FakeCtx:
            def register_tool(self, name, toolset, schema, handler):
                test.schemas[name] = schema

            def register_system_prompt_section(self, section_id, text):
                test.anchors[section_id] = text

            def register_hook(self, name, fn):
                test.hooks[name] = fn

            def get_config(self, key, default):
                return default

        mod = self._load_plugin()
        mod.register(FakeCtx())
        return mod

    def test_t6_r9_prompt_fires(self):
        mod = self._load_plugin()
        self.assertTrue(mod.is_curation_request(self.CURATION_KOPI))

    def test_t6_r10_prompt_fires(self):
        mod = self._load_plugin()
        self.assertTrue(mod.is_curation_request(self.CURATION_TEH))

    def test_kurasi_skill_excluded(self):
        """'Kurasi skill' (skill curation) is a mayo-curator topic,
        not council."""
        mod = self._load_plugin()
        self.assertFalse(
            mod.is_curation_request(
                "tolong kurasi skill ini, mana yang perlu diperbarui?"
            )
        )
        self.assertFalse(mod.is_curation_request("kurator, tolong kurasi skill mayo"))

    def test_curator_question_excluded(self):
        mod = self._load_plugin()
        self.assertFalse(
            mod.is_curation_request("apa skill yang ada, apa yang diusulkan kurator?")
        )

    def test_mining_prompt_excluded(self):
        """Mining already has its own gate in mining_store; the
        curation nudge need not fire there."""
        mod = self._load_plugin()
        self.assertFalse(mod.is_curation_request("kumpulkan insight tren AI hari ini"))
        self.assertFalse(mod.is_curation_request("sintesis temuan facebook minggu ini"))

    def test_plain_posting_excluded(self):
        """Asking to post (no curation/judge/worth wording) is not
        curation — and the anchor's post trigger already covers it."""
        mod = self._load_plugin()
        self.assertFalse(
            mod.is_curation_request("Aku mau posting di Threads soal teh melati")
        )

    def test_empty_and_noise_excluded(self):
        mod = self._load_plugin()
        self.assertFalse(mod.is_curation_request(""))
        self.assertFalse(mod.is_curation_request("   "))
        self.assertFalse(mod.is_curation_request("halo, apa kabar?"))

    def test_nilai_draf_fires(self):
        mod = self._load_plugin()
        self.assertTrue(
            mod.is_curation_request("tolong nilai draf postinganku, mana yang layak?")
        )
        self.assertTrue(
            mod.is_curation_request("mana yang layak diposting dari drafku?")
        )

    def test_pre_llm_call_nudge_fires_once_per_session(self):
        self._register()
        hook = self.hooks["pre_llm_call"]
        first = hook(session_id="s1", user_message=self.CURATION_TEH)
        self.assertIsInstance(first, dict)
        self.assertIn("council_review", first["context"])
        self.assertIn("curation", first["context"])
        # Next turn in the same session: silent (once per session).
        self.assertIsNone(hook(session_id="s1", user_message=self.CURATION_TEH))
        # Another session still gets its own nudge.
        again = hook(session_id="s2", user_message=self.CURATION_KOPI)
        self.assertIsInstance(again, dict)
        self.assertIn("council_review", again["context"])

    def test_pre_llm_call_nudge_silent_otherwise(self):
        self._register()
        hook = self.hooks["pre_llm_call"]
        self.assertIsNone(
            hook(session_id="s1", user_message="kumpulkan insight tren AI")
        )
        self.assertIsNone(hook(session_id="s1", user_message="tolong kurasi skill ini"))
        self.assertIsNone(hook(session_id="s1", user_message=""))
        self.assertIsNone(hook(session_id="", user_message=self.CURATION_TEH))

    def test_anchor_covers_curation_net_zero(self):
        """The anchor covers curation without growing: still exactly
        636 characters, so new text must be net-zero."""
        mod = self._load_plugin()
        anchor = mod._COUNCIL_ANCHOR
        self.assertEqual(len(anchor), 636, anchor)
        for phrase in (
            "curation judgement",
            "what is worth posting",
            "council_review",
            "mining_store",
            "REJECT",
            "never ever store without a verdict",
            "Never verify on your own",
        ):
            self.assertIn(phrase, anchor, anchor)

    def test_review_description_names_curation_gate(self):
        self._register()
        desc = self.schemas["council_review"]["description"]
        for phrase in (
            "BEFORE mining_store",
            "One call per claim",
            "Never verify on your own via the browser",
            "mayo-council",
            "curation criteria/judgement",
            "Just judge it, do not post yet",
        ):
            self.assertIn(phrase, desc, desc)

    def test_provides_hooks_lists_pre_llm_call(self):
        mod = self._register()
        self.assertIn("pre_llm_call", self.hooks)
        self.assertIn("post_llm_call", self.hooks)
        yaml_text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("pre_llm_call", yaml_text)
        self.assertEqual(mod._VERSION, "0.2.6")


class V2UrlVetoTest(unittest.TestCase):
    """A failed v2_url vetoes: an APPROVE verdict with a failed
    v2_url must not pass. Replica of the aggregator case, a claim
    from an aggregator host labelled platform x that once passed the
    2/3 quorum (pragmatist and contrarian approve, skeptic revise)."""

    AGGREGATOR_TEXT = (
        "OpenAI merilis model penalaran baru dengan kemampuan menulis "
        "kode yang jauh lebih cepat dari pendahulunya."
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _review(self, **kw):
        kw.setdefault("today", TODAY)
        return council.review(data_dir=self.data, **kw)

    def _r22_7_case(self):
        """The aggregator case: quote and date pass, the URL is an
        aggregator host for platform x (v2_url fails), author present."""
        return dict(
            text=self.AGGREGATOR_TEXT,
            quote=self.AGGREGATOR_TEXT,
            url="https://aggregator.example/top-10/",
            platform="x",
            author="ExampleAggregator",
            date_str="2026-12-03",
            source_ref="mining:x:2026-12-05-examplehash",
        )

    def test_r22_7_replica_v2_fails_is_reject_not_approve(self):
        out = self._review(**self._r22_7_case())
        self.assertEqual(out["checks"]["v2_url"]["pass"], False, out)
        self.assertEqual(out["roles"]["pragmatist"]["vote"], "approve", out)
        self.assertEqual(out["roles"]["contrarian"]["vote"], "approve", out)
        self.assertEqual(out["roles"]["skeptic"]["vote"], "reject", out)
        self.assertEqual(out["verdict"], "REJECT", out)

    def test_v2_fails_alone_is_reject(self):
        # v1 + v3 pass, only v2 fails -> still REJECT (not REVISE).
        out = self._review(**self._r22_7_case())
        self.assertTrue(out["checks"]["v1_quote"]["pass"], out)
        self.assertTrue(out["checks"]["v3_date"]["pass"], out)
        self.assertEqual(out["verdict"], "REJECT", out)

    def test_v1_fails_alone_is_reject(self):
        # Distinguisher: an unsupported quote (v1) alone is already
        # REJECT, because the skeptic rejects and the revise branch
        # requires v1 to pass. Only v2_url changed behaviour.
        out = self._review(
            **dict(
                self._r22_7_case(),
                url="https://x.com/seseorang/status/123",
                quote="cuaca cerah dan jalanan ramai di pusat kota hari ini",
            )
        )
        self.assertFalse(out["checks"]["v1_quote"]["pass"], out)
        self.assertTrue(out["checks"]["v2_url"]["pass"], out)
        self.assertEqual(out["roles"]["skeptic"]["vote"], "reject", out)
        self.assertEqual(out["verdict"], "REJECT", out)

    def test_v3_fails_alone_stays_approve(self):
        # A missing date alone: skeptic revise, the 2/3 quorum still
        # approves. That older behaviour is unchanged; only v2_url
        # gained a veto.
        out = self._review(
            **dict(
                self._r22_7_case(),
                url="https://x.com/seseorang/status/123",
                date_str="",
            )
        )
        self.assertFalse(out["checks"]["v3_date"]["pass"], out)
        self.assertTrue(out["checks"]["v2_url"]["pass"], out)
        self.assertEqual(out["roles"]["skeptic"]["vote"], "revise", out)
        self.assertEqual(out["verdict"], "APPROVE", out)

    def test_v2_fails_with_v1_fails_is_reject(self):
        out = self._review(
            **dict(
                self._r22_7_case(),
                quote="cuaca cerah dan jalanan ramai di pusat kota hari ini",
            )
        )
        self.assertFalse(out["checks"]["v1_quote"]["pass"], out)
        self.assertFalse(out["checks"]["v2_url"]["pass"], out)
        self.assertEqual(out["verdict"], "REJECT", out)


if __name__ == "__main__":
    unittest.main()
