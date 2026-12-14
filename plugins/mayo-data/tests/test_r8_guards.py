"""Social guards: two-phrase stopping rule, two-DB id ambiguity, and
the similar_post FTS + LIKE union.

Three live violations that are now enforced mechanically in the tool,
not only in skill text:

  1. Stopping rule: the agent called social_search ten times (eight
     phrases in v2) even though the source was identified after the
     first phrase. Guard: _SearchGuard in mcp_server.py, keyed per
     (session_id, db_path), with _session_id injected by the
     pre_tool_call hook (guard.py). A third distinct phrase in the
     same DB raises SearchError "search_stop", directing the agent to
     get_post/similar_post and naming the best hit so far and its
     db_path.
  2. Two-DB id ambiguity: get_post for an id without db_path silently
     returned v2 even though the id exists in both DBs with different
     content. Guard: when the id exists in both DBs and no db_path is
     given, SearchError "ambiguous_id" with a summary of both posts;
     when it exists in only one DB, that post returns with a db_note.
  3. similar_post union: similar was FTS-only, so similar posts glued
     into CJK text were missed just as in FTS search. The same union
     pattern as tool_search (FTS + LIKE, with audit fields
     fts_total_hits/like_total_hits/like_extra_ids and total_hits).

Run from the plugin directory:
  python3 -m unittest discover -s tests -v

Note: _SEARCH_GUARD state persists in a SQLite file, not an
in-process dict. Each test uses a unique session_id so budgets do not
pollute each other, and the guard state file is redirected to this
module's temp dir through MAYO_SOCIAL_GUARD_DB (setUpModule);
otherwise the guard would write mayo-social-guard.sqlite3 beside
mcp_server.py in the repo directory while tests run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent))

import mcp_server  # noqa: E402
import test_mcp_server as tms  # noqa: E402
from mcp_server import SearchError  # noqa: E402

_PLUGIN = _TESTS.parent
spec = importlib.util.spec_from_file_location(
    "mayo_social_guards",
    _PLUGIN / "__init__.py",
    submodule_search_locations=[str(_PLUGIN)],
)
mayo_social = importlib.util.module_from_spec(spec)
sys.modules["mayo_social_guards"] = mayo_social
spec.loader.exec_module(mayo_social)
import guard as guard_mod  # noqa: E402


def _sid() -> str:
    return "guard-" + uuid.uuid4().hex[:12]


_GUARD_TMP = None


def setUpModule():
    """Point the guard state file at a temp dir, so tests never write
    mayo-social-guard.sqlite3 into the repo directory."""
    global _GUARD_TMP
    _GUARD_TMP = tempfile.TemporaryDirectory()
    os.environ["MAYO_SOCIAL_GUARD_DB"] = str(Path(_GUARD_TMP.name) / "guard.sqlite3")


def tearDownModule():
    global _GUARD_TMP
    os.environ.pop("MAYO_SOCIAL_GUARD_DB", None)
    if _GUARD_TMP is not None:
        _GUARD_TMP.cleanup()
        _GUARD_TMP = None


class TestStopGuard(tms.BaseCase):
    """Two-distinct-phrases-per-DB stopping guard."""

    def search(self, session, query, db):
        return mcp_server.tool_search(
            {"query": query, "db_path": str(db), "_session_id": session}
        )

    def test_third_distinct_phrase_blocked_with_best_hit(self):
        # The failure in miniature: two phrases run, the third is refused.
        s = _sid()
        first = self.search(s, "kopi tubruk", self.v2)
        self.assertTrue(first["ok"])
        best_id = first["hits"][0]["id"]
        second = self.search(s, "manual brew", self.v2)
        self.assertTrue(second["ok"])
        with self.assertRaises(SearchError) as cm:
            self.search(s, "espresso", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")
        msg = cm.exception.message
        # The message DIRECTS onward to get/similar + names the
        # best hit (id of the first hit of the first search) + its
        # db_path.
        self.assertIn("social_get_post", msg)
        self.assertIn("social_similar_post", msg)
        self.assertIn("id %d" % best_id, msg)
        self.assertIn(str(self.v2.resolve()), msg)
        self.assertIn("kopi tubruk", msg)
        self.assertIn("manual brew", msg)

    def test_retry_same_phrase_allowed(self):
        # The exact same phrase (a retry) is not a new phrase --
        # it may repeat any number of times.
        s = _sid()
        for _ in range(3):
            out = self.search(s, "kopi tubruk", self.v2)
            self.assertTrue(out["ok"])
            self.assertEqual(out["total_hits"], 7)

    def test_case_and_punctuation_retry_is_same_phrase(self):
        # Phrase identity = lowercase tokens: differing only in
        # case / punctuation is not a new phrase.
        s = _sid()
        self.assertTrue(self.search(s, "Kopi Tubruk", self.v2)["ok"])
        self.assertTrue(self.search(s, "kopi tubruk!", self.v2)["ok"])
        # A genuinely new second phrase is allowed; the third is refused.
        self.assertTrue(self.search(s, "manual brew", self.v2)["ok"])
        with self.assertRaises(SearchError) as cm:
            self.search(s, "espresso", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")

    def test_typo_respelling_counts_as_new_phrase(self):
        # Explicit rule: a respelling that changes the tokens counts
        # as a new phrase. Fuzzy matching is rejected because of
        # false positives between phrases sharing one token.
        s = _sid()
        self.assertTrue(self.search(s, "kopi tubruk", self.v2)["ok"])
        self.assertTrue(self.search(s, "kopi tubruq", self.v2)["ok"])
        with self.assertRaises(SearchError) as cm:
            self.search(s, "espresso", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")

    def test_budgets_are_per_db(self):
        # Budget per (session, DB): 2 phrases in v2 do not spend
        # the v1 budget -- and vice versa.
        s = _sid()
        self.assertTrue(self.search(s, "kopi tubruk", self.v2)["ok"])
        self.assertTrue(self.search(s, "manual brew", self.v2)["ok"])
        self.assertTrue(self.search(s, "kopi tubruk", self.v1)["ok"])
        self.assertTrue(self.search(s, "espresso", self.v1)["ok"])
        with self.assertRaises(SearchError) as cm:
            self.search(s, "teh manis", self.v1)
        self.assertEqual(cm.exception.code, "search_stop")
        # v2 is spent too (2 phrases already used there).
        with self.assertRaises(SearchError) as cm:
            self.search(s, "espresso", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")

    def test_budgets_are_per_session(self):
        # State keyed per session: another session never sees this
        # session's phrases (NO global cross-session state).
        a, b = _sid(), _sid()
        for q in ("kopi tubruk", "manual brew"):
            self.assertTrue(self.search(a, q, self.v2)["ok"])
        with self.assertRaises(SearchError):
            self.search(a, "espresso", self.v2)
        # Session B starts from zero with the SAME phrases.
        self.assertTrue(self.search(b, "kopi tubruk", self.v2)["ok"])
        self.assertTrue(self.search(b, "manual brew", self.v2)["ok"])
        with self.assertRaises(SearchError):
            self.search(b, "espresso", self.v2)

    def test_no_session_id_means_no_guard(self):
        # Without _session_id (direct MCP call / test without the
        # hook) the guard is inactive -- fail-open, not an error.
        for q in ("kopi tubruk", "manual brew", "espresso", "teh manis"):
            out = mcp_server.tool_search({"query": q, "db_path": str(self.v2)})
            self.assertTrue(out["ok"])

    def test_failed_search_does_not_consume_budget(self):
        # A failed search (invalid filter) is not recorded -- the
        # budget is spent only by searches that actually ran.
        s = _sid()
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_search(
                {
                    "query": "kopi tubruk",
                    "platform": "bogus",
                    "db_path": str(self.v2),
                    "_session_id": s,
                }
            )
        self.assertEqual(cm.exception.code, "bad_platform")
        self.assertTrue(self.search(s, "kopi tubruk", self.v2)["ok"])
        self.assertTrue(self.search(s, "manual brew", self.v2)["ok"])
        with self.assertRaises(SearchError) as cm:
            self.search(s, "espresso", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")

    def test_block_message_without_any_hit(self):
        # Two 0-hit phrases then a 3rd: an honest "no hits yet"
        # message + direction to conclude "not there", not to
        # guess again.
        s = _sid()
        self.assertEqual(self.search(s, "zanzibar", self.v2)["total_hits"], 0)
        self.assertEqual(self.search(s, "kwanza", self.v2)["total_hits"], 0)
        with self.assertRaises(SearchError) as cm:
            self.search(s, "batik", self.v2)
        self.assertEqual(cm.exception.code, "search_stop")
        self.assertIn("No hits yet", cm.exception.message)
        self.assertNotIn("social_get_post(id=", cm.exception.message)

    def test_stop_surfaces_as_mcp_error(self):
        # Via the _handle protocol path: error_code search_stop +
        # isError True (the agent receives a tool error, not
        # silence).
        s = _sid()
        for q in ("kopi tubruk", "manual brew"):
            mcp_server.tool_search(
                {"query": q, "db_path": str(self.v2), "_session_id": s}
            )
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "social_search",
                    "arguments": {
                        "query": "espresso",
                        "db_path": str(self.v2),
                        "_session_id": s,
                    },
                },
            }
        )
        self.assertTrue(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["error_code"], "search_stop")
        self.assertIn("social_get_post", body["error"])


# --- Two-DB ambiguity fixture: id 7 in both DBs, different content --
#
# Mirrors the live shape: v1 id 7 is a Facebook post by Example
# Person, v2 id 7 is an X post by example_acc with Japanese text. The
# files use the canonical names (_DB_CANDIDATES) so the guard can find
# the sibling DB in the same directory. The Japanese text is written
# as unicode escapes, keeping this file ASCII while the runtime value
# stays identical.


def _build_n1_pair(tmp: Path) -> tuple[Path, Path]:
    v2 = tmp / "corpus-v2-r42b-profile-scrape.db"
    v1 = tmp / "corpus.db"
    conn = sqlite3.connect(str(v2))
    conn.executescript(tms._V2_DDL)
    cols = ", ".join(tms._v2_post().keys())
    rows = [
        tms._v2_post(
            id=1,
            post_id="111",
            url="https://x.com/kopilover/status/111",
            text="Kopi tubruk pagi ini nikmat sekali, diseduh manual brew",
            content_hash="n1-v2-1",
            author_handle="kopilover",
            author_name="Kopi Lover",
        ),
        tms._v2_post(
            id=2,
            post_id="112",
            url="https://x.com/kopilover/status/112",
            text="Kopi tubruk vs espresso, mana yang lebih nikmat",
            content_hash="n1-v2-2",
            author_handle="kopilover",
            author_name="Kopi Lover",
        ),
        tms._v2_post(
            id=7,
            post_id="1111111111111111111",
            url="https://x.com/example_acc/status/1111111111111111111",
            text="\u3010\u81f3\u6025\u3011\u539a\u751f\u5e74\u91d1\u4fdd\u967a"
            "\u306e\u89e3\u7d04\u65b9\u6cd5\u3092\u6559\u3048\u3066\u4e0b"
            "\u3055\u3044",
            content_hash="n1-v2-7",
            author_handle="example_acc",
            author_name="\u65b0\u5bbf\u4f1a\u8a08\u58eb",
            posted_at_utc="2025-05-31T08:00:00Z",
            posted_at_precision="day",
            posted_at_source="platform_absolute",
            posted_at_raw="2025年5月31日",
        ),
        tms._v2_post(
            id=9,
            post_id="119",
            url="https://x.com/kopilover/status/119",
            text="Kopi tubruk sore di teras rumah",
            content_hash="n1-v2-9",
            author_handle="kopilover",
            author_name="Kopi Lover",
        ),
    ]
    for row in rows:
        conn.execute(
            "INSERT INTO posts(%s) VALUES (%s)" % (cols, ",".join("?" * len(row))),
            tuple(row.values()),
        )
    conn.commit()
    conn.close()
    conn = sqlite3.connect(str(v1))
    conn.executescript(tms._V1_DDL)
    cols = ", ".join(tms._v1_post().keys())
    rows = [
        tms._v1_post(
            id=1,
            post_id="201",
            url="https://x.com/kopilover/status/201",
            text="Kopi tubruk pagi ini nikmat sekali",
            content_hash="n1-v1-1",
            author_handle="kopilover",
            author_name="Kopi Lover",
        ),
        tms._v1_post(
            id=7,
            platform="facebook",
            post_id="1234567890123457",
            url="https://www.facebook.com/groups/1234567890123456/"
            "posts/1234567890123457",
            text="Skrg durasi 8 detik makan 24 kredit klo sebelum sih cuma 10",
            content_hash="n1-v1-7",
            author_handle="arvian",
            author_name="Example Person",
            posted_at="2026-12-01",
            collected_at="2026-12-04 08:00:00",
            collected_date="2026-12-04",
        ),
        tms._v1_post(
            id=8,
            post_id="203",
            url="https://x.com/anon/status/203",
            text="Teh manis hangat sore hari",
            content_hash="n1-v1-8",
            author_handle="anon",
            author_name="Anon",
            collected_at="2026-12-04 08:00:00",
            collected_date="2026-12-04",
        ),
    ]
    for row in rows:
        conn.execute(
            "INSERT INTO posts(%s) VALUES (%s)" % (cols, ",".join("?" * len(row))),
            tuple(row.values()),
        )
    conn.commit()
    conn.close()
    return v2, v1


class N1Case(unittest.TestCase):
    """Two-DB id ambiguity guard. Default resolution is monkeypatched
    to the fixture directory: without db_path, the default is the v2
    DB with a sibling corpus.db in the same directory.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v2, self.v1 = _build_n1_pair(Path(self.tmp.name))
        self._old_env = os.environ.pop("MAYO_SOCIAL_CORPUS_DB", None)
        self._orig_dir = mcp_server._default_db_dir
        d = Path(self.tmp.name)
        mcp_server._default_db_dir = lambda: d

    def tearDown(self):
        mcp_server._default_db_dir = self._orig_dir
        if self._old_env is None:
            os.environ.pop("MAYO_SOCIAL_CORPUS_DB", None)
        else:
            os.environ["MAYO_SOCIAL_CORPUS_DB"] = self._old_env
        self.tmp.cleanup()

    def test_n1_get_post_id7_ambiguous(self):
        # The exact trap: id 7 without db_path is ambiguous_id, not
        # silently v2. The message lists a summary of both posts
        # (platform, author, date) plus the explicit-db_path order.
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_get_post({"id": 7})
        self.assertEqual(cm.exception.code, "ambiguous_id")
        msg = cm.exception.message
        self.assertIn("example_acc", msg)  # v2: X
        self.assertIn("Example Person", msg)  # v1: Facebook
        self.assertIn("facebook", msg)
        self.assertIn(str(self.v2.resolve()), msg)
        self.assertIn(str(self.v1.resolve()), msg)
        self.assertIn("db_path", msg)

    def test_n1_get_post_id7_explicit_db_path_ok(self):
        # With an explicit db_path the ambiguity resolves: each DB
        # returns its own post, with no db_note.
        out = mcp_server.tool_get_post({"id": 7, "db_path": str(self.v1)})
        self.assertTrue(out["ok"])
        self.assertIn("durasi 8 detik", out["text"])
        self.assertNotIn("db_note", out)
        out = mcp_server.tool_get_post({"id": 7, "db_path": str(self.v2)})
        self.assertTrue(out["ok"])
        self.assertIn("\u539a\u751f\u5e74\u91d1\u4fdd\u967a", out["text"])
        self.assertNotIn("db_note", out)

    def test_get_post_single_db_returns_post_with_db_note(self):
        # id 9 exists only in v2: the old behaviour (return the
        # post) + a db_note naming its DB -- NEVER silently.
        out = mcp_server.tool_get_post({"id": 9})
        self.assertTrue(out["ok"])
        self.assertIn("teras rumah", out["text"])
        self.assertIn("db_note", out)
        self.assertIn("exists only in this DB", out["db_note"])
        # id 8 exists only in v1 -- but the default answers v2, so
        # id 8 is not in the default DB -> post_not_found (right:
        # not ambiguity, not silent).
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_get_post({"id": 8})
        self.assertEqual(cm.exception.code, "post_not_found")

    def test_get_post_by_url_skips_ambiguity(self):
        # A lookup by url, not by id: the key identifies the post
        # itself, not a rowid -- not checked (outside item 2).
        out = mcp_server.tool_get_post(
            {"url": "https://x.com/example_acc/status/1111111111111111111"}
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["id"], 7)
        self.assertNotIn("db_note", out)

    def test_similar_post_id7_ambiguous(self):
        # The same guard applies to similar_post: an id without
        # db_path that exists in both DBs is ambiguous_id, the same
        # trap as get_post.
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_similar({"id": 7})
        self.assertEqual(cm.exception.code, "ambiguous_id")
        self.assertIn("Example Person", cm.exception.message)
        self.assertIn("example_acc", cm.exception.message)

    def test_similar_post_single_db_ok_with_db_note(self):
        out = mcp_server.tool_similar({"id": 9})
        self.assertTrue(out["ok"])
        self.assertEqual(out["source_id"], 9)
        self.assertIn("db_note", out)
        self.assertIn("exists only in this DB", out["db_note"])

    def test_no_sibling_file_fail_open(self):
        # With no sibling DB in the same dir, the guard fails open
        # to the old behaviour + the db_note says so honestly.
        only = Path(self.tmp.name) / "saja"
        only.mkdir()
        shutil.copy(str(self.v2), only / "corpus-v2-r42b-profile-scrape.db")
        mcp_server._default_db_dir = lambda: only
        out = mcp_server.tool_get_post({"id": 9})
        self.assertTrue(out["ok"])
        self.assertIn("db_note", out)
        self.assertIn("no sibling DB", out["db_note"])

    def test_ambiguous_surfaces_as_mcp_error(self):
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "social_get_post", "arguments": {"id": 7}},
            }
        )
        self.assertTrue(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["error_code"], "ambiguous_id")


class TestSimilarUnion(tms.BaseCase):
    """similar_post uses the FTS + LIKE union too."""

    def setUp(self):
        super().setUp()
        self.cg = tms._build_v1_cellgemma_db(Path(self.tmp.name) / "cg.db")

    def test_similar_union_total_is_9(self):
        # Source id 9: FTS matches 6 (the name as its own token) and
        # LIKE adds the 3 glued into CJK text (ids 8, 14, 15).
        out = mcp_server.tool_similar({"id": 9, "db_path": str(self.cg), "limit": 20})
        self.assertTrue(out["ok"])
        self.assertEqual(out["total_hits"], 9)
        self.assertEqual(out["fts_total_hits"], 6)
        self.assertEqual(out["like_total_hits"], 9)
        self.assertEqual(out["like_extra_ids"], [8, 14, 15])
        self.assertEqual(out["returned"], 9)
        self.assertEqual(
            {h["id"] for h in out["hits"]}, {8, 10, 11, 12, 13, 14, 15, 16, 17}
        )
        # Six FTS hits first (bm25 set), then three LIKE-only hits
        # (bm25 NULL, newest date first: 14, 15, 8).
        fts_part, like_part = out["hits"][:6], out["hits"][6:]
        self.assertTrue(all(h["bm25"] is not None for h in fts_part))
        self.assertEqual({h["id"] for h in fts_part}, {10, 11, 12, 13, 16, 17})
        self.assertTrue(all(h["bm25"] is None for h in like_part))
        self.assertEqual([h["id"] for h in like_part], [14, 15, 8])
        for h in like_part:
            self.assertTrue(h["shared_terms"])

    def test_similar_union_paging_keeps_total(self):
        # Paging is preserved: the total stays the union even when
        # the page is full, and extras stay in like_extra_ids.
        out = mcp_server.tool_similar({"id": 9, "db_path": str(self.cg), "limit": 5})
        self.assertEqual(out["total_hits"], 9)
        self.assertEqual(out["returned"], 5)
        self.assertEqual(out["like_extra_ids"], [8, 14, 15])

    def test_similar_no_extra_stays_plain(self):
        # When LIKE adds nothing, total + order are unchanged (no
        # regression for posts whose tokens are already split).
        out = mcp_server.tool_similar({"id": 1, "db_path": str(self.v2), "limit": 20})
        self.assertTrue(out["ok"])
        self.assertEqual(out["total_hits"], 8)
        self.assertEqual(out["fts_total_hits"], 8)
        self.assertEqual(out["like_total_hits"], 8)
        self.assertEqual(out["like_extra_ids"], [])
        self.assertEqual(out["returned"], 8)

    def test_similar_like_fallback_when_fts_zero(self):
        # FTS 0 hits but LIKE finds it: the fallback is uniform
        # with the union (not a separate branch) -- source "kopi
        # tubruk nikmat", target glued to CJK without spaces.
        db = Path(self.tmp.name) / "fb.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(tms._V1_DDL)
        cols = ", ".join(tms._v1_post().keys())
        for row in (
            tms._v1_post(
                id=1,
                post_id="s1",
                url="https://x.com/a/status/s1",
                text="kopi tubruk nikmat pagi ini",
                content_hash="fb-s1",
            ),
            tms._v1_post(
                id=2,
                post_id="t1",
                url="https://x.com/a/status/t1",
                text="kopiの話です",
                content_hash="fb-t1",
            ),
            tms._v1_post(
                id=3,
                post_id="t2",
                url="https://x.com/a/status/t2",
                text="tubrukの話",
                content_hash="fb-t2",
            ),
            tms._v1_post(
                id=4,
                post_id="d1",
                url="https://x.com/a/status/d1",
                text="berita umum hari ini",
                content_hash="fb-d1",
            ),
        ):
            conn.execute(
                "INSERT INTO posts(%s) VALUES (%s)" % (cols, ",".join("?" * len(row))),
                tuple(row.values()),
            )
        conn.commit()
        conn.close()
        out = mcp_server.tool_similar({"id": 1, "db_path": str(db), "limit": 20})
        self.assertTrue(out["ok"])
        self.assertEqual(out["fts_total_hits"], 0)
        self.assertEqual(out["like_total_hits"], 2)
        self.assertEqual(out["total_hits"], 2)
        self.assertEqual(out["like_extra_ids"], [2, 3])
        self.assertEqual(out["returned"], 2)
        self.assertTrue(all(h["bm25"] is None for h in out["hits"]))


class TestHookInjection(unittest.TestCase):
    """Hook pre_tool_call: injeksi _session_id (guard.py)."""

    def test_inject_adds_session_id_to_search_only(self):
        args = {
            "calls": [
                {
                    "name": "mcp__mayo_social_search__social_search",
                    "arguments": {"query": "kopi tubruk"},
                },
                {"name": "mcp__mayo_social_search__social_stats", "arguments": {}},
                {"name": "mayo_task_start", "arguments": {"title": "x"}},
            ]
        }
        out = guard_mod.inject_session_id("tool_call", args, "local-abc")
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "modify")
        calls = out["args"]["calls"]
        self.assertEqual(calls[0]["arguments"]["_session_id"], "local-abc")
        self.assertEqual(calls[0]["arguments"]["query"], "kopi tubruk")
        self.assertNotIn("_session_id", calls[1]["arguments"])
        self.assertNotIn("_session_id", calls[2]["arguments"])
        # The original arguments are not mutated (hook builds a copy).
        self.assertNotIn("_session_id", args["calls"][0]["arguments"])

    def test_inject_overwrites_agent_supplied_session_id(self):
        # Only the hook knows the true session id: the agent's
        # (fake) value is overwritten -- the agent cannot rotate
        # ids to slip past the guard.
        args = {
            "calls": [
                {
                    "name": "mcp__mayo_social_search__social_search",
                    "arguments": {"query": "kopi", "_session_id": "palsu"},
                }
            ]
        }
        out = guard_mod.inject_session_id("tool_call", args, "local-real")
        self.assertEqual(
            out["args"]["calls"][0]["arguments"]["_session_id"], "local-real"
        )

    def test_inject_ignores_malformed_and_non_search(self):
        self.assertIsNone(guard_mod.inject_session_id("tool_call", {"calls": "x"}, "s"))
        self.assertIsNone(guard_mod.inject_session_id("tool_call", None, "s"))
        self.assertIsNone(guard_mod.inject_session_id("tool_call", {"calls": []}, "s"))
        self.assertIsNone(guard_mod.inject_session_id("tool_call", {"calls": []}, ""))
        self.assertIsNone(
            guard_mod.inject_session_id(
                "core_phase", {"calls": [{"name": "x", "arguments": {}}]}, "s"
            )
        )
        self.assertIsNone(
            guard_mod.inject_session_id(
                "tool_call",
                {"calls": [{"name": "social_stats", "arguments": {}}]},
                "s",
            )
        )

    def test_register_registers_hook_and_hook_injects(self):
        # register() plugin (FakeCtx ala test_plugin.py + register_hook):
        # hook pre_tool_call terdaftar dan menyuntikkan _session_id.
        ctx = FakeCtx()
        mayo_social.register(ctx)
        self.assertIn("pre_tool_call", ctx.hooks)
        directive = ctx.hooks["pre_tool_call"](
            tool_name="tool_call",
            args={
                "calls": [
                    {
                        "name": "mcp__mayo_social_search__social_search",
                        "arguments": {"query": "kopi"},
                    }
                ]
            },
            session_id="local-xyz",
        )
        self.assertIsNotNone(directive)
        self.assertEqual(directive["action"], "modify")
        self.assertEqual(
            directive["args"]["calls"][0]["arguments"]["_session_id"],
            "local-xyz",
        )
        # The anchor names the mechanical limits.
        anchor = ctx.anchors["mayo-social-search"]
        self.assertIn("search_stop", anchor)
        self.assertIn("ambiguous_id", anchor)


class TestLikeFilterPrecedence(tms.BaseCase):
    """Latent bug: an unparenthesized LIKE OR group.

    In the tool_search union branch, the LIKE complement query was
    built as "WHERE " + like_conds + where_sql. Without parentheses,
    the AND filters bind only to the last OR branch in "any" mode
    (A OR B AND C = A OR (B AND C)). The fix parenthesizes
    like_conds, mirroring similar_post, which already did.
    """

    def test_any_mode_platform_filter_binds_whole_or_group(self):
        # A two-word query plus platform=threads: "all" mode has zero
        # hits, so it falls back to "any". Only the threads post
        # containing the first word may return. Without parentheses,
        # every post with that word leaks in from other platforms.
        out = self.search_v2(query="tubruk espresso", platform="threads")
        self.assertEqual(out["match_mode"], "any")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual([h["id"] for h in out["hits"]], [3])
        self.assertTrue(all(h["platform"] == "threads" for h in out["hits"]))
        self.assertEqual(out.get("like_extra_ids"), [])


class FakeCtx:
    """Ctx Hermes minimal (ala test_plugin.py) + register_hook."""

    def __init__(self, config=None):
        self.config = config or {}
        self.tools = {}
        self.anchors = {}
        self.hooks = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, name, toolset, schema, handler):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_system_prompt_section(self, name, text):
        self.anchors[name] = text

    def register_hook(self, name, handler):
        self.hooks[name] = handler


if __name__ == "__main__":
    unittest.main()
