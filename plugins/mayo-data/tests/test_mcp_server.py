"""Unit tests for the mayo-social-search MCP server.

Synthetic corpora in both schemas:
  - v2: a read-only DDL subset of the v2 corpus schema (posts + FTS5
    + triggers + articles + metrics_snapshots + memory_links +
    post_revisions), enough for every server read path;
  - v1: a DDL subset of the v1 corpus (posts + FTS5 + triggers).
No network, no live DB, no browser. Run:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_server  # noqa: E402
from mcp_server import SearchError  # noqa: E402

_V2_DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta(key, value) VALUES ('schema_version', '2');
CREATE TABLE posts(
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  post_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'post',
  url TEXT NOT NULL,
  canonical_url TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  text_first_seen TEXT NOT NULL,
  text_lang TEXT,
  content_hash TEXT NOT NULL UNIQUE,
  text_hash TEXT NOT NULL DEFAULT '',
  author_handle TEXT NOT NULL DEFAULT '',
  author_name TEXT NOT NULL DEFAULT '',
  author_id TEXT NOT NULL DEFAULT '',
  group_name TEXT NOT NULL DEFAULT '',
  group_slug TEXT NOT NULL DEFAULT '',
  parent_post_id TEXT NOT NULL DEFAULT '',
  parent_post_url TEXT NOT NULL DEFAULT '',
  root_post_id TEXT NOT NULL DEFAULT '',
  depth INTEGER NOT NULL DEFAULT 0,
  quoted_post_id TEXT NOT NULL DEFAULT '',
  reposted_post_id TEXT NOT NULL DEFAULT '',
  article_url TEXT NOT NULL DEFAULT '',
  article_id TEXT NOT NULL DEFAULT '',
  posted_at_utc TEXT,
  posted_at_precision TEXT NOT NULL DEFAULT 'unknown',
  posted_at_source TEXT NOT NULL DEFAULT 'unknown',
  posted_at_raw TEXT NOT NULL DEFAULT '',
  reference_at_utc TEXT,
  collected_at_utc TEXT NOT NULL,
  updated_at_utc TEXT NOT NULL,
  last_seen_at_utc TEXT NOT NULL,
  seen_count INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active',
  edited_at_utc TEXT,
  deleted_at_utc TEXT,
  provenance TEXT NOT NULL,
  collection_method TEXT NOT NULL DEFAULT '',
  collection_kind TEXT NOT NULL DEFAULT 'mining',
  batch_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  slice_id TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '',
  truncated INTEGER NOT NULL DEFAULT 0,
  source_file TEXT NOT NULL DEFAULT '',
  source_sha256 TEXT NOT NULL DEFAULT '',
  insight_flag INTEGER NOT NULL DEFAULT 0,
  insight_note TEXT NOT NULL DEFAULT '',
  insight_score INTEGER,
  insight_signals TEXT NOT NULL DEFAULT '',
  collected_date_utc TEXT NOT NULL
);
CREATE VIRTUAL TABLE posts_fts USING fts5(
  text, author_name, content='posts', content_rowid='id',
  tokenize='unicode61');
CREATE TRIGGER posts_ai AFTER INSERT ON posts BEGIN
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TRIGGER posts_ad AFTER DELETE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
END;
CREATE TRIGGER posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TABLE articles(
  id INTEGER PRIMARY KEY, post_rowid INTEGER NOT NULL REFERENCES posts(id),
  article_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
  body_text TEXT NOT NULL, body_chars INTEGER NOT NULL,
  source_url TEXT NOT NULL DEFAULT '', fetched_at_utc TEXT NOT NULL,
  UNIQUE(post_rowid));
CREATE TABLE metrics_snapshots(
  id INTEGER PRIMARY KEY, post_rowid INTEGER NOT NULL REFERENCES posts(id),
  likes INTEGER, reposts INTEGER, replies INTEGER, views INTEGER,
  bookmarks INTEGER, observed_at_utc TEXT NOT NULL);
CREATE TABLE post_revisions(
  id INTEGER PRIMARY KEY, post_rowid INTEGER NOT NULL REFERENCES posts(id),
  old_text TEXT NOT NULL, new_text TEXT NOT NULL, edited_at_utc TEXT,
  observed_at_utc TEXT NOT NULL);
CREATE TABLE memory_links(
  id INTEGER PRIMARY KEY, post_rowid INTEGER NOT NULL REFERENCES posts(id),
  claim_id TEXT NOT NULL, link_kind TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', created_at_utc TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT 'agent',
  UNIQUE(post_rowid, claim_id, link_kind));
"""

_V1_DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta(key, value) VALUES ('schema_version', '1');
CREATE TABLE posts(
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  post_id TEXT NOT NULL DEFAULT '',
  author_name TEXT NOT NULL DEFAULT '',
  author_handle TEXT NOT NULL DEFAULT '',
  group_name TEXT NOT NULL DEFAULT '',
  group_slug TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL,
  text TEXT NOT NULL,
  content_hash TEXT NOT NULL UNIQUE,
  provenance TEXT NOT NULL,
  batch_id TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '',
  posted_at TEXT NOT NULL DEFAULT '',
  collected_at TEXT NOT NULL,
  collected_date TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  seen_count INTEGER NOT NULL DEFAULT 1,
  truncated INTEGER NOT NULL DEFAULT 0,
  source_file TEXT NOT NULL DEFAULT '',
  source_sha256 TEXT NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE posts_fts USING fts5(
  text, author_name, content='posts', content_rowid='id',
  tokenize='unicode61');
CREATE TRIGGER posts_ai AFTER INSERT ON posts BEGIN
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TRIGGER posts_ad AFTER DELETE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
END;
CREATE TRIGGER posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
"""


def _v2_post(**kw):
    row = {
        "id": 0,
        "platform": "x",
        "post_id": "",
        "kind": "post",
        "url": "https://x.com/a/status/1",
        "canonical_url": "",
        "text": "teks contoh",
        "text_first_seen": "teks contoh",
        "text_lang": None,
        "content_hash": "h",
        "text_hash": "",
        "author_handle": "a",
        "author_name": "A",
        "author_id": "",
        "group_name": "",
        "group_slug": "",
        "parent_post_id": "",
        "parent_post_url": "",
        "root_post_id": "",
        "depth": 0,
        "quoted_post_id": "",
        "reposted_post_id": "",
        "article_url": "",
        "article_id": "",
        "posted_at_utc": "2026-11-20T08:00:00Z",
        "posted_at_precision": "second",
        "posted_at_source": "platform_timestamp",
        "posted_at_raw": "",
        "reference_at_utc": None,
        "collected_at_utc": "2026-12-01T00:00:00Z",
        "updated_at_utc": "2026-12-01T00:00:00Z",
        "last_seen_at_utc": "2026-12-01T00:00:00Z",
        "seen_count": 1,
        "status": "active",
        "edited_at_utc": None,
        "deleted_at_utc": None,
        "provenance": "mining-live",
        "collection_method": "safe_collect",
        "collection_kind": "mining",
        "batch_id": "b1",
        "run_id": "",
        "slice_id": "",
        "topic": "",
        "truncated": 0,
        "source_file": "",
        "source_sha256": "",
        "insight_flag": 0,
        "insight_note": "",
        "insight_score": None,
        "insight_signals": "",
        "collected_date_utc": "2026-12-01",
    }
    row.update(kw)
    return row


_V2_POSTS = [
    _v2_post(
        id=1,
        post_id="111",
        url="https://x.com/kopilover/status/111",
        canonical_url="https://x.com/kopilover/status/111",
        text="Kopi tubruk pagi ini nikmat sekali, diseduh manual brew",
        text_first_seen="Kopi tubruk pagi ini nikmat sekali, diseduh manual brew",
        content_hash="h1",
        author_handle="kopilover",
        author_name="Kopi Lover",
        root_post_id="111",
        posted_at_utc="2026-11-20T08:00:00Z",
        insight_flag=1,
        insight_score=4,
        insight_signals="S1,S2",
    ),
    _v2_post(
        id=2,
        post_id="112",
        url="https://x.com/kopilover/status/112",
        canonical_url="https://x.com/kopilover/status/112",
        text="Kopi tubruk lagi, kali ini dengan gula aren",
        text_first_seen="Kopi tubruk lagi, kali ini dengan gula aren",
        content_hash="h2",
        author_handle="kopilover",
        author_name="Kopi Lover",
        posted_at_utc="2026-11-21T09:00:00Z",
    ),
    _v2_post(
        id=3,
        platform="threads",
        post_id="abc",
        url="https://www.threads.com/t/abc",
        canonical_url="https://www.threads.com/t/abc",
        text="Thread panjang tentang manual brew dan kopi tubruk",
        text_first_seen="Thread panjang tentang manual brew dan kopi tubruk",
        content_hash="h3",
        author_handle="example_user",
        author_name="ru example",
        posted_at_utc="2026-11-22T10:00:00Z",
    ),
    _v2_post(
        id=4,
        post_id="113",
        kind="reply",
        url="https://x.com/tehmanis/status/113",
        canonical_url="https://x.com/tehmanis/status/113",
        text="Balasan: kopi tubruk memang juara",
        text_first_seen="Balasan: kopi tubruk memang juara",
        content_hash="h4",
        author_handle="tehmanis",
        author_name="Teh Manis",
        parent_post_id="111",
        root_post_id="111",
        depth=1,
        posted_at_utc="2026-11-20T10:00:00Z",
    ),
    _v2_post(
        id=5,
        post_id="1234567890123456789",
        url="https://x.com/example_kikou/status/1234567890123456789",
        canonical_url="https://x.com/example_kikou/status/1234567890123456789",
        text="日本年金機構 2025年5月30日 算定基礎届のご案内",
        text_first_seen="日本年金機構 2025年5月30日 算定基礎届のご案内",
        content_hash="h5",
        author_handle="example_kikou",
        author_name="日本年金機構",
        posted_at_utc="2025-05-30T12:00:00Z",
        posted_at_precision="day",
        posted_at_source="platform_absolute",
        posted_at_raw="2025年5月30日",
    ),
    _v2_post(
        id=6,
        platform="facebook",
        post_id="999",
        url="https://www.facebook.com/groups/vibedev/posts/999",
        canonical_url="https://www.facebook.com/groups/vibedev/posts/999",
        text="Grup VibeDev: belajar vibe coding bersama",
        text_first_seen="Grup VibeDev: belajar vibe coding bersama",
        content_hash="h6",
        author_handle="example",
        author_name="Example Milano",
        group_name="VibeDev",
        group_slug="vibedev",
        posted_at_utc="2026-12-01T07:00:00Z",
    ),
    _v2_post(
        id=7,
        post_id="114",
        url="https://x.com/kopilover/status/114",
        canonical_url="https://x.com/kopilover/status/114",
        text="Post dihapus soal kopi",
        text_first_seen="Post dihapus soal kopi",
        content_hash="h7",
        author_handle="kopilover",
        author_name="Kopi Lover",
        posted_at_utc="2026-11-19T08:00:00Z",
        status="deleted",
        deleted_at_utc="2026-11-25T00:00:00Z",
    ),
    _v2_post(
        id=8,
        post_id="115",
        url="https://x.com/anon/status/115",
        canonical_url="https://x.com/anon/status/115",
        text="Post tanpa tanggal soal kopi tubruk",
        text_first_seen="Post tanpa tanggal soal kopi tubruk",
        content_hash="h8",
        author_handle="anon",
        author_name="Anon",
        posted_at_utc=None,
        posted_at_precision="unknown",
        posted_at_source="unknown",
    ),
    _v2_post(
        id=9,
        platform="reddit",
        post_id="abc123",
        url="https://www.reddit.com/r/kopi/comments/abc123/kopi_tubruk_vs_espresso/",
        canonical_url="https://www.reddit.com/r/kopi/comments/abc123/kopi_tubruk_vs_espresso/",
        text="Kopi tubruk vs espresso, mana yang lebih nikmat",
        text_first_seen="Kopi tubruk vs espresso, mana yang lebih nikmat",
        content_hash="h9",
        author_handle="Ecclas03",
        author_name="Ecclas03",
        posted_at_utc="2026-10-05T12:00:00Z",
    ),
    _v2_post(
        id=10,
        post_id="116",
        kind="article",
        url="https://x.com/penulis/status/116",
        canonical_url="https://x.com/penulis/status/116",
        text="Artikel panjang tentang kopi dan cara seduh",
        text_first_seen="Artikel panjang tentang kopi dan cara seduh",
        content_hash="h10",
        author_handle="penulis",
        author_name="Penulis",
        article_id="art1",
        article_url="https://x.com/i/article/art1",
        posted_at_utc="2026-11-25T08:00:00Z",
        truncated=1,
    ),
    _v2_post(
        id=11,
        platform="linkedin",
        post_id="777",
        url="https://www.linkedin.com/posts/example_ai-tools-777",
        canonical_url="https://www.linkedin.com/posts/example_ai-tools-777",
        text="LinkedIn post tentang AI tools terbaru",
        text_first_seen="LinkedIn post tentang AI tools terbaru",
        content_hash="h11",
        author_handle="example2",
        author_name="Example Milano",
        posted_at_utc="2026-11-28T08:00:00Z",
    ),
    _v2_post(
        id=12,
        platform="instagram",
        post_id="ig1",
        url="https://www.instagram.com/p/ig1/",
        canonical_url="https://www.instagram.com/p/ig1/",
        text="Foto kopi tubruk pagi di teras rumah",
        text_first_seen="Foto kopi tubruk pagi di teras rumah",
        content_hash="h12",
        author_handle="example_user",
        author_name="ru example",
        posted_at_utc="2026-11-29T08:00:00Z",
    ),
    _v2_post(
        id=13,
        post_id="117",
        url="https://x.com/x/status/117",
        canonical_url="https://x.com/x/status/117",
        text="Kopi!",
        text_first_seen="Kopi!",
        content_hash="h13",
        author_handle="x",
        author_name="X",
        posted_at_utc="2026-11-30T08:00:00Z",
    ),
]


def _v1_post(**kw):
    row = {
        "id": 0,
        "platform": "x",
        "post_id": "",
        "author_name": "A",
        "author_handle": "a",
        "group_name": "",
        "group_slug": "",
        "url": "https://x.com/a/status/1",
        "text": "teks contoh",
        "content_hash": "h",
        "provenance": "live-dom",
        "batch_id": "b1",
        "topic": "",
        "posted_at": "",
        "collected_at": "2026-12-01 07:00:00",
        "collected_date": "2026-12-01",
        "last_seen_at": "2026-12-01 07:00:00",
        "seen_count": 1,
        "truncated": 0,
        "source_file": "",
        "source_sha256": "",
    }
    row.update(kw)
    return row


_V1_POSTS = [
    _v1_post(
        id=1,
        post_id="201",
        url="https://x.com/kopilover/status/201",
        text="Kopi tubruk pagi ini nikmat sekali",
        content_hash="v1",
        author_handle="kopilover",
        author_name="Kopi Lover",
        posted_at="2026-11-20",
        collected_at="2026-12-03 10:00:00",
        collected_date="2026-12-03",
    ),
    _v1_post(
        id=2,
        post_id="202",
        url="https://x.com/kopilover/status/202",
        text="Kopi tubruk lagi dengan gula aren",
        content_hash="v2",
        author_handle="kopilover",
        author_name="Kopi Lover",
        posted_at="",
        collected_at="2026-12-03 11:00:00",
        collected_date="2026-12-03",
    ),
    _v1_post(
        id=3,
        platform="facebook",
        post_id="301",
        url="https://www.facebook.com/groups/vibedev/posts/301",
        text="Belajar vibe coding di grup",
        content_hash="v3",
        author_handle="example",
        author_name="Example Milano",
        posted_at="2026-12-01",
        collected_at="2026-12-02 09:00:00",
        collected_date="2026-12-02",
    ),
    _v1_post(
        id=4,
        post_id="203",
        url="https://x.com/anon/status/203",
        text="Teh manis hangat sore hari",
        content_hash="v4",
        author_handle="anon",
        author_name="Anon",
        posted_at="",
        collected_at="2026-12-04 08:00:00",
        collected_date="2026-12-04",
    ),
    _v1_post(
        id=5,
        post_id="204",
        url="https://x.com/kopilover/status/204",
        text="Espresso single origin hari ini",
        content_hash="v5",
        author_handle="kopilover",
        author_name="Kopi Lover",
        posted_at="2026-11-25",
        collected_at="2026-12-01 07:00:00",
        collected_date="2026-12-01",
    ),
    _v1_post(
        id=6,
        platform="threads",
        post_id="t1",
        url="https://www.threads.com/t/t1",
        text="Kopi tubruk thread pendek",
        content_hash="v6",
        author_handle="example_user",
        author_name="ru example",
        posted_at="",
        collected_at="2026-12-03 12:00:00",
        collected_date="2026-12-03",
    ),
]


def _build_v2_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(_V2_DDL)
    cols = ", ".join(_v2_post().keys())
    for row in _V2_POSTS:
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    conn.execute(
        "INSERT INTO articles(post_rowid, article_id, title, body_text, "
        "body_chars, source_url, fetched_at_utc) VALUES "
        "(10, 'art1', 'Artikel kopi', ?, 41, "
        "'https://x.com/i/article/art1', '2026-11-25T09:00:00Z')",
        ("Isi penuh artikel tentang kopi dan cara seduh. " * 1,),
    )
    conn.execute(
        "INSERT INTO metrics_snapshots(post_rowid, likes, reposts, "
        "replies, views, bookmarks, observed_at_utc) VALUES "
        "(1, 67, 12, 5, 3500, 3, '2026-12-01T01:00:00Z')"
    )
    conn.execute(
        "INSERT INTO post_revisions(post_rowid, old_text, new_text, "
        "edited_at_utc, observed_at_utc) VALUES (1, 'teks lama', "
        "'Kopi tubruk pagi ini nikmat sekali, diseduh manual brew', "
        "NULL, '2026-12-01T01:00:00Z')"
    )
    conn.execute(
        "INSERT INTO memory_links(post_rowid, claim_id, link_kind, note, "
        "created_at_utc) VALUES (1, 'semantic/example--suka-kopi', "
        "'evidence', '', '2026-12-01T01:00:00Z')"
    )
    conn.commit()
    conn.close()
    return path


def _build_v1_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(_V1_DDL)
    cols = ", ".join(_v1_post().keys())
    for row in _V1_POSTS:
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    conn.commit()
    conn.close()
    return path


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v2 = _build_v2_db(Path(self.tmp.name) / "v2.db")
        self.v1 = _build_v1_db(Path(self.tmp.name) / "v1.db")
        self._old_env = os.environ.pop("MAYO_SOCIAL_CORPUS_DB", None)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("MAYO_SOCIAL_CORPUS_DB", None)
        else:
            os.environ["MAYO_SOCIAL_CORPUS_DB"] = self._old_env
        self.tmp.cleanup()

    def search_v2(self, **kw):
        return mcp_server.tool_search({**kw, "db_path": str(self.v2)})

    def search_v1(self, **kw):
        return mcp_server.tool_search({**kw, "db_path": str(self.v1)})


class TestResolveAndSchema(BaseCase):
    def test_resolve_env_override(self):
        os.environ["MAYO_SOCIAL_CORPUS_DB"] = str(self.v2)
        self.assertEqual(mcp_server.resolve_db_path(), self.v2.resolve())

    def test_resolve_missing_explicit(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.resolve_db_path("/tmp/tidak-ada-r5a6.db")
        self.assertEqual(cm.exception.code, "corpus_db_missing")

    def test_resolve_none_anywhere(self):
        orig = mcp_server._default_db_dir
        mcp_server._default_db_dir = lambda: Path(self.tmp.name) / "kosong"
        try:
            with self.assertRaises(SearchError) as cm:
                mcp_server.resolve_db_path()
            self.assertEqual(cm.exception.code, "corpus_db_missing")
        finally:
            mcp_server._default_db_dir = orig

    def test_open_ro_missing_file(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.open_ro(Path("/tmp/tidak-ada-r5a6.db"))
        self.assertEqual(cm.exception.code, "corpus_open_failed")

    def test_detect_v2(self):
        conn = mcp_server.open_ro(self.v2)
        try:
            s = mcp_server.detect_schema(conn)
        finally:
            conn.close()
        self.assertEqual(s["schema_version"], 2)
        self.assertTrue(s["is_v2"])
        self.assertTrue(s["has_fts"])
        self.assertTrue(s["has_articles"])

    def test_detect_v1(self):
        conn = mcp_server.open_ro(self.v1)
        try:
            s = mcp_server.detect_schema(conn)
        finally:
            conn.close()
        self.assertEqual(s["schema_version"], 1)
        self.assertFalse(s["is_v2"])
        self.assertFalse(s["has_articles"])

    def test_detect_no_posts_table(self):
        p = Path(self.tmp.name) / "empty.db"
        c = sqlite3.connect(str(p))
        c.execute("CREATE TABLE t(x)")
        c.commit()
        c.close()
        conn = mcp_server.open_ro(p)
        try:
            with self.assertRaises(SearchError) as cm:
                mcp_server.detect_schema(conn)
            self.assertEqual(cm.exception.code, "corpus_no_posts_table")
        finally:
            conn.close()


class TestSearchV2(BaseCase):
    def test_basic_and_mode(self):
        out = self.search_v2(query="kopi tubruk", limit=20)
        self.assertTrue(out["ok"])
        self.assertEqual(out["match_mode"], "all")
        self.assertEqual(out["total_hits"], 7)
        self.assertEqual(out["schema_version"], 2)
        ids = {h["id"] for h in out["hits"]}
        self.assertEqual(ids, {1, 2, 3, 4, 8, 9, 12})
        for h in out["hits"]:
            self.assertIn("posted_at_utc", h)
            self.assertIn("posted_wib", h)

    def test_ranking_bm25_ascending(self):
        out = self.search_v2(query="kopi", limit=20)
        bm25s = [h["bm25"] for h in out["hits"]]
        self.assertEqual(bm25s, sorted(bm25s))
        self.assertEqual(out["total_hits"], 9)  # 10 dgn "kopi" minus deleted

    def test_or_fallback(self):
        out = self.search_v2(query="espresso zanzibar")
        self.assertEqual(out["match_mode"], "any")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["id"], 9)

    def test_single_token_no_fallback(self):
        out = self.search_v2(query="espresso")
        self.assertEqual(out["match_mode"], "all")
        self.assertEqual(out["total_hits"], 1)

    def test_no_hits(self):
        out = self.search_v2(query="zanzibar kwanza")
        self.assertEqual(out["total_hits"], 0)
        self.assertEqual(out["hits"], [])
        self.assertEqual(out["match_mode"], "none")
        self.assertEqual(out["match_modes_tried"], ["all", "any", "like"])

    def test_platform_filter(self):
        out = self.search_v2(query="kopi", platform="threads")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["platform"], "threads")

    def test_bad_platform(self):
        with self.assertRaises(SearchError) as cm:
            self.search_v2(query="kopi", platform="tiktok")
        self.assertEqual(cm.exception.code, "bad_platform")

    def test_author_handle(self):
        out = self.search_v2(query="kopi", author="kopilover")
        self.assertEqual(out["total_hits"], 2)
        self.assertTrue(all(h["author_handle"] == "kopilover" for h in out["hits"]))

    def test_author_display_name_substring(self):
        out = self.search_v2(query="AI tools", author="Milano")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["id"], 11)

    def test_date_range_posted(self):
        out = self.search_v2(query="kopi", since="2026-11-21", until="2026-11-22")
        self.assertEqual(out["total_hits"], 2)
        self.assertEqual({h["id"] for h in out["hits"]}, {2, 3})
        self.assertIn("date_filter_applied_to=posted_at_utc", out["filters_applied"])

    def test_date_single_day_inclusive(self):
        out = self.search_v2(query="kopi", since="2026-11-20", until="2026-11-20")
        self.assertEqual({h["id"] for h in out["hits"]}, {1, 4})

    def test_datetime_bounds(self):
        out = self.search_v2(
            query="kopi", since="2026-11-20T09:00:00Z", until="2026-11-20T23:59:59Z"
        )
        self.assertEqual({h["id"] for h in out["hits"]}, {4})

    def test_bad_date(self):
        with self.assertRaises(SearchError) as cm:
            self.search_v2(query="kopi", since="21 Nov 2026")
        self.assertEqual(cm.exception.code, "bad_date")

    def test_kind_filter(self):
        out = self.search_v2(query="kopi", kind="reply")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["id"], 4)
        out2 = self.search_v2(query="kopi", kind="article")
        self.assertEqual(out2["total_hits"], 1)
        self.assertEqual(out2["hits"][0]["id"], 10)

    def test_status_default_excludes_deleted(self):
        out = self.search_v2(query="kopi", limit=20)
        self.assertNotIn(7, {h["id"] for h in out["hits"]})

    def test_status_explicit_includes_deleted(self):
        out = self.search_v2(query="kopi", status=["active", "deleted"], limit=20)
        self.assertEqual(out["total_hits"], 10)
        self.assertIn(7, {h["id"] for h in out["hits"]})

    def test_bad_status(self):
        with self.assertRaises(SearchError) as cm:
            self.search_v2(query="kopi", status=["hilang"])
        self.assertEqual(cm.exception.code, "bad_status")

    def test_insight_only(self):
        out = self.search_v2(query="kopi", insight_only=True)
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["id"], 1)

    def test_sort_newest_nulls_last(self):
        out = self.search_v2(query="kopi", sort="newest", limit=20)
        ids = [h["id"] for h in out["hits"]]
        self.assertEqual(ids[0], 13)  # 2026-11-30, newest
        self.assertEqual(ids[1], 12)  # 2026-11-29
        self.assertEqual(ids[-1], 8)  # posted NULL -> last

    def test_sort_oldest_nulls_last(self):
        out = self.search_v2(query="kopi", sort="oldest", limit=20)
        ids = [h["id"] for h in out["hits"]]
        self.assertEqual(ids[0], 9)  # 2026-10-05, terlama
        self.assertEqual(ids[-1], 8)

    def test_bad_sort(self):
        with self.assertRaises(SearchError) as cm:
            self.search_v2(query="kopi", sort="acak")
        self.assertEqual(cm.exception.code, "bad_sort")

    def test_limit_validation(self):
        for bad in (0, 21, "5", True):
            with self.assertRaises(SearchError) as cm:
                self.search_v2(query="kopi", limit=bad)
            self.assertEqual(cm.exception.code, "bad_limit")

    def test_empty_query(self):
        for q in ("", "   ", "!!!"):
            with self.assertRaises(SearchError) as cm:
                self.search_v2(query=q)
            self.assertEqual(cm.exception.code, "empty_query")

    def test_fts_operator_words_stripped(self):
        # FTS5 operator words from the input (OR/AND/NOT/NEAR) are
        # dropped from the tokens — OR intent is already expressed
        # by the all->any fallback. "kopi OR teh" = tokens [kopi,
        # teh]: all-mode matches 1 (id 4 — "teh" from the
        # author_name "Teh Manis", which FTS also indexes).
        out = self.search_v2(query="kopi OR teh", limit=20)
        self.assertTrue(out["ok"])
        self.assertEqual(out["tokens"], ["kopi", "teh"])
        self.assertEqual(out["match_mode"], "all")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["hits"][0]["id"], 4)
        out2 = self.search_v2(query="espresso OR zanzibar")
        self.assertEqual(out2["tokens"], ["espresso", "zanzibar"])
        self.assertEqual(out2["match_mode"], "any")
        self.assertEqual(out2["total_hits"], 1)
        out3 = self.search_v2(query="NOT kopi")
        self.assertEqual(out3["tokens"], ["kopi"])
        self.assertEqual(out3["total_hits"], 9)
        with self.assertRaises(SearchError) as cm:
            self.search_v2(query="OR")
        self.assertEqual(cm.exception.code, "empty_query")

    def test_japanese_query_like_fallback(self):
        # "算定基礎届" is one CJK run: FTS5 tokenizes the text as
        # the whole "算定基礎届のご案内" — a partial phrase token
        # does NOT match, so the LIKE substring fallback finds it
        # (the mode is reported).
        out = self.search_v2(query="算定基礎届")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["match_mode"], "like")
        self.assertEqual(out["hits"][0]["id"], 5)
        self.assertIsNone(out["hits"][0]["bm25"])
        self.assertEqual(out["hits"][0]["posted_at_precision"], "day")

    def test_unknown_posted_date_labelled(self):
        out = self.search_v2(query="tanpa tanggal")
        self.assertEqual(out["total_hits"], 1)
        h = out["hits"][0]
        self.assertIsNone(h["posted_at_utc"])
        self.assertIn("UNKNOWN", h["when"])
        self.assertIn("collected_at_utc", h["when"])

    def test_excerpt_truncation(self):
        out = self.search_v2(query="manual brew")
        h = out["hits"][0]
        self.assertFalse(h["text_truncated"])

    def test_read_only_db_unchanged(self):
        before = hashlib.sha256(self.v2.read_bytes()).hexdigest()
        self.search_v2(query="kopi", limit=20)
        mcp_server.tool_get_post({"id": 1, "db_path": str(self.v2)})
        mcp_server.tool_similar({"id": 1, "db_path": str(self.v2)})
        mcp_server.tool_stats({"db_path": str(self.v2)})
        after = hashlib.sha256(self.v2.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(
            sorted(p.name for p in Path(self.tmp.name).glob("v2.db*")),
            ["v2.db"],
        )


class TestSearchV1(BaseCase):
    def test_basic(self):
        out = self.search_v1(query="kopi tubruk")
        self.assertEqual(out["schema_version"], 1)
        self.assertEqual(out["total_hits"], 3)
        self.assertEqual({h["id"] for h in out["hits"]}, {1, 2, 6})

    def test_no_canonical_posted_date(self):
        out = self.search_v1(query="kopi tubruk")
        for h in out["hits"]:
            self.assertIsNone(h["posted_at_utc"])
            self.assertIsNone(h["posted_wib"])
            self.assertIn("NOT CANONICAL", h["when"])

    def test_date_filter_uses_collected(self):
        out = self.search_v1(query="kopi", since="2026-12-03", until="2026-12-03")
        self.assertEqual({h["id"] for h in out["hits"]}, {1, 2, 6})
        self.assertIn("date_filter_applied_to=collected_date", out["filters_applied"])

    def test_kind_ignored_with_note(self):
        out = self.search_v1(query="kopi", kind="reply")
        self.assertTrue(out["ok"])
        self.assertTrue(any("kind=reply" in s for s in out["ignored_filters"]))

    def test_status_ignored_with_note(self):
        out = self.search_v1(query="kopi", status=["deleted"])
        self.assertTrue(out["ok"])
        self.assertTrue(any("status" in s for s in out["ignored_filters"]))

    def test_insight_ignored_with_note(self):
        out = self.search_v1(query="kopi", insight_only=True)
        self.assertTrue(out["ok"])
        self.assertTrue(any("insight_only" in s for s in out["ignored_filters"]))


def _build_v1_cellgemma_db(path: Path) -> Path:
    """A v1 corpus shape with 10 CellGemma posts (ids 8-17).

    Seven posts mention CellGemma as its own token (FTS5 matches);
    three (ids 8, 14, 15) glue it into CJK characters with no space,
    so FTS5 unicode61 tokenizes the whole run as one token and a
    MATCH for the name fails; only LIKE %CellGemma% matches. The
    expected counts are therefore LIKE 10, FTS 7.
    """
    conn = sqlite3.connect(str(path))
    conn.executescript(_V1_DDL)
    cols = ", ".join(_v1_post().keys())
    texts = {
        8: ("話題のCellGemmaがすごいと評判です", "2026-12-02 08:00:00"),
        9: ("CellGemma rilis update baru hari ini", "2026-12-02 09:00:00"),
        10: ("CellGemma dan AI tools terbaru untuk kreator", "2026-12-03 08:00:00"),
        11: ("Mencoba CellGemma untuk riset pagi ini", "2026-12-03 09:00:00"),
        12: ("CellGemma membantu menulis thread panjang", "2026-12-03 10:00:00"),
        13: ("CellGemma vs model lain, mana lebih cepat", "2026-12-04 08:00:00"),
        14: ("CellGemmaの新機能が発表されました", "2026-12-04 09:00:00"),
        15: ("みんなCellGemmaを使っている", "2026-12-02 10:00:00"),
        16: ("CellGemma update lagi, makin pintar", "2026-12-04 10:00:00"),
        17: ("CellGemma minggu ini banyak dibahas", "2026-12-04 11:00:00"),
    }
    for i, (text, collected) in texts.items():
        row = _v1_post(
            id=i,
            post_id=f"cg{i}",
            url=f"https://x.com/cg/status/cg{i}",
            text=text,
            content_hash=f"cg{i}",
            author_handle="cg",
            author_name="CG",
            collected_at=collected,
            collected_date=collected[:10],
        )
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    # Two decoys without CellGemma (12 posts in total).
    for i, text in ((1, "Kopi tubruk pagi ini"), (2, "Berita teknologi umum")):
        row = _v1_post(
            id=i,
            post_id=f"d{i}",
            url=f"https://x.com/d/status/d{i}",
            text=text,
            content_hash=f"d{i}",
            collected_at="2026-12-01 08:00:00",
            collected_date="2026-12-01",
        )
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    conn.commit()
    conn.close()
    return path


class TestFtsLikeComplement(BaseCase):
    """LIKE as a complement: the total is the FTS + LIKE union.

    Without the complement, social_search("CellGemma") on this corpus
    shape returns 7 (FTS mode, no LIKE fallback because FTS has hits),
    silently undercounting 3 of 10. With it, the total is 10.
    """

    def setUp(self):
        super().setUp()
        self.cg = _build_v1_cellgemma_db(Path(self.tmp.name) / "cg.db")

    def search_cg(self, **kw):
        return mcp_server.tool_search({**kw, "db_path": str(self.cg)})

    def test_cellgemma_union_total_is_10_default_limit(self):
        out = self.search_cg(query="CellGemma")
        self.assertEqual(out["total_hits"], 10)
        self.assertEqual(out["match_mode"], "all+like")
        self.assertEqual(out["fts_total_hits"], 7)
        self.assertEqual(out["like_total_hits"], 10)
        self.assertEqual(out["like_extra_ids"], [8, 14, 15])
        self.assertEqual(out["match_modes_tried"], ["all", "like"])
        # Old paging kept: total 10, 5 returned.
        self.assertEqual(out["returned"], 5)

    def test_cellgemma_all_returned_with_limit_20(self):
        out = self.search_cg(query="CellGemma", limit=20)
        self.assertEqual(out["total_hits"], 10)
        self.assertEqual(out["returned"], 10)
        self.assertEqual({h["id"] for h in out["hits"]}, set(range(8, 18)))
        # 7 FTS hits first (with bm25), then 3 LIKE-only (bm25
        # NULL, newest date first: 14, 15, 8).
        fts_part, like_part = out["hits"][:7], out["hits"][7:]
        self.assertTrue(all(h["bm25"] is not None for h in fts_part))
        self.assertEqual({h["id"] for h in fts_part}, {9, 10, 11, 12, 13, 16, 17})
        self.assertTrue(all(h["bm25"] is None for h in like_part))
        self.assertEqual([h["id"] for h in like_part], [14, 15, 8])

    def test_cellgemma_sort_newest_merges_by_date(self):
        out = self.search_cg(query="CellGemma", sort="newest", limit=20)
        self.assertEqual(
            [h["id"] for h in out["hits"]],
            [17, 16, 14, 13, 12, 11, 10, 15, 9, 8],
        )

    def test_cellgemma_sort_oldest_merges_by_date(self):
        out = self.search_cg(query="CellGemma", sort="oldest", limit=20)
        self.assertEqual(
            [h["id"] for h in out["hits"]],
            [8, 9, 15, 10, 11, 12, 13, 14, 16, 17],
        )

    def test_any_mode_like_or_complement(self):
        # FTS any matches 7 (token CellGemma); LIKE-OR adds the 3
        # glued to CJK — the complement combinator follows the
        # mode (OR).
        out = self.search_cg(query="CellGemma zanzibar", limit=20)
        self.assertEqual(out["match_mode"], "any+like")
        self.assertEqual(out["total_hits"], 10)
        self.assertEqual(out["fts_total_hits"], 7)
        self.assertEqual(out["like_total_hits"], 10)
        self.assertEqual(out["like_extra_ids"], [8, 14, 15])

    def test_like_only_null_date_sorts_last(self):
        # LIKE-only extras without a posting date must stay last
        # after the union is re-sorted (newest and oldest alike) —
        # not stuck in the middle because of NULL bm25 / empty
        # date.
        conn = sqlite3.connect(str(self.v2))
        row = _v2_post(
            id=14,
            post_id="118",
            url="https://x.com/x/status/118",
            text="kopiの話です",
            text_first_seen="kopiの話です",
            content_hash="h14",
            author_handle="x",
            author_name="X",
            posted_at_utc=None,
            posted_at_precision="unknown",
            posted_at_source="unknown",
        )
        cols = ", ".join(row.keys())
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
        conn.commit()
        conn.close()
        for sort in ("newest", "oldest"):
            out = self.search_v2(query="kopi", sort=sort, limit=20)
            self.assertEqual(out["total_hits"], 10)
            self.assertEqual(out["like_extra_ids"], [14])
            self.assertEqual(out["hits"][-1]["id"], 14)
            self.assertIsNone(out["hits"][-1]["bm25"])

    def test_no_extra_stays_plain_all(self):
        # When LIKE adds nothing, mode + total are unchanged.
        out = self.search_v2(query="kopi tubruk", limit=20)
        self.assertEqual(out["match_mode"], "all")
        self.assertEqual(out["total_hits"], 7)
        self.assertEqual(out["fts_total_hits"], 7)
        self.assertEqual(out["like_total_hits"], 7)
        self.assertEqual(out["like_extra_ids"], [])
        self.assertEqual(out["match_modes_tried"], ["all", "like"])

    def test_like_fallback_reports_zero_fts(self):
        out = self.search_v2(query="算定基礎届")
        self.assertEqual(out["match_mode"], "like")
        self.assertEqual(out["total_hits"], 1)
        self.assertEqual(out["fts_total_hits"], 0)
        self.assertEqual(out["like_total_hits"], 1)
        self.assertEqual(out["like_extra_ids"], [])

    def test_no_hits_reports_zero_both(self):
        out = self.search_v2(query="zanzibar kwanza")
        self.assertEqual(out["match_mode"], "none")
        self.assertEqual(out["total_hits"], 0)
        self.assertEqual(out["fts_total_hits"], 0)
        self.assertEqual(out["like_total_hits"], 0)
        self.assertEqual(out["like_extra_ids"], [])


class TestGetPost(BaseCase):
    def test_by_id_full(self):
        out = mcp_server.tool_get_post({"id": 1, "db_path": str(self.v2)})
        self.assertTrue(out["ok"])
        self.assertEqual(
            out["text"], "Kopi tubruk pagi ini nikmat sekali, diseduh manual brew"
        )
        self.assertEqual(out["posted_at_utc"], "2026-11-20T08:00:00Z")
        self.assertEqual(out["posted_wib"], "2026-11-20 15:00 WIB")
        self.assertEqual(out["latest_metrics"]["likes"], 67)
        self.assertEqual(out["revision_count"], 1)
        self.assertEqual(
            out["memory_links"][0]["claim_id"], "semantic/example--suka-kopi"
        )
        self.assertEqual(out["thread_size"], 2)
        self.assertEqual(len(out["thread_posts"]), 2)

    def test_by_url(self):
        out = mcp_server.tool_get_post(
            {
                "url": "https://x.com/example_kikou/status/1234567890123456789",
                "db_path": str(self.v2),
            }
        )
        self.assertEqual(out["id"], 5)

    def test_by_platform_post_id(self):
        out = mcp_server.tool_get_post(
            {"platform": "x", "post_id": "111", "db_path": str(self.v2)}
        )
        self.assertEqual(out["id"], 1)

    def test_article_body(self):
        out = mcp_server.tool_get_post({"id": 10, "db_path": str(self.v2)})
        self.assertEqual(out["kind"], "article")
        self.assertIsNotNone(out["article"])
        self.assertIn("cara seduh", out["article"]["body_text"])
        self.assertEqual(out["article"]["body_chars"], 41)

    def test_missing(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_get_post({"id": 999, "db_path": str(self.v2)})
        self.assertEqual(cm.exception.code, "post_not_found")

    def test_two_keys(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_get_post(
                {"id": 1, "url": "https://x.com/a/status/1", "db_path": str(self.v2)}
            )
        self.assertEqual(cm.exception.code, "bad_lookup")

    def test_no_key(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_get_post({"db_path": str(self.v2)})
        self.assertEqual(cm.exception.code, "bad_lookup")

    def test_v1_get(self):
        out = mcp_server.tool_get_post({"id": 1, "db_path": str(self.v1)})
        self.assertEqual(out["schema_version"], 1)
        self.assertIsNone(out["posted_at_utc"])
        self.assertEqual(out["latest_metrics"], None)
        self.assertEqual(out["memory_links"], [])


class TestSimilar(BaseCase):
    def test_similar_excludes_source(self):
        out = mcp_server.tool_similar({"id": 1, "db_path": str(self.v2)})
        self.assertTrue(out["ok"])
        self.assertNotIn(1, [h["id"] for h in out["hits"]])
        self.assertIn("lexical", out["method"])
        self.assertIn("kopi", out["terms_used"])
        for h in out["hits"]:
            self.assertTrue(h["shared_terms"])

    def test_similar_missing_source(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_similar({"id": 999, "db_path": str(self.v2)})
        self.assertEqual(cm.exception.code, "post_not_found")

    def test_similar_too_few_terms(self):
        with self.assertRaises(SearchError) as cm:
            mcp_server.tool_similar({"id": 13, "db_path": str(self.v2)})
        self.assertEqual(cm.exception.code, "too_few_terms")

    def test_distinctive_terms_drops_unsegmented_runs(self):
        terms = mcp_server._distinctive_terms("x" * 40 + " kopi tubruk nikmat sekali")
        self.assertNotIn("x" * 40, terms)
        self.assertIn("tubruk", terms)
        self.assertIn("nikmat", terms)
        self.assertLessEqual(max(len(t) for t in terms), 24)

    def test_similar_author_ignored(self):
        out = mcp_server.tool_similar(
            {"id": 1, "author": "kopilover", "db_path": str(self.v2)}
        )
        self.assertTrue(out["ok"])
        self.assertTrue(any("author" in s for s in out["ignored_filters"]))


class TestStats(BaseCase):
    def test_stats_v2(self):
        out = mcp_server.tool_stats({"db_path": str(self.v2)})
        self.assertTrue(out["ok"])
        self.assertEqual(out["total_posts"], 13)
        self.assertEqual(out["by_platform"]["x"], 8)
        self.assertEqual(out["by_kind"]["article"], 1)
        self.assertEqual(out["by_status"]["deleted"], 1)
        self.assertEqual(out["posted_null_count"], 1)
        self.assertTrue(out["fts_matches_posts"])
        self.assertEqual(out["posted_range_utc"][0], "2025-05-30T12:00:00Z")

    def test_stats_v1(self):
        out = mcp_server.tool_stats({"db_path": str(self.v1)})
        self.assertEqual(out["total_posts"], 6)
        self.assertEqual(out["schema_version"], 1)
        self.assertIsNone(out["posted_null_count"])
        self.assertEqual(out["posted_range_utc"], [None, None])
        self.assertEqual(
            out["collected_range_utc"], ["2026-12-01 07:00:00", "2026-12-04 08:00:00"]
        )
        self.assertIn("v1", out["note"])


class TestMcpProtocol(BaseCase):
    def test_initialize(self):
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "mayo_social_search")

    def test_initialize_unknown_version_falls_back(self):
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01"},
            }
        )
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")

    def test_tools_list(self):
        resp = mcp_server._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(
            names,
            ["social_search", "social_get_post", "social_similar_post", "social_stats"],
        )
        for t in resp["result"]["tools"]:
            self.assertIn("CALL ONLY VIA tool_call", t["description"])

    def test_tools_call_stats(self):
        os.environ["MAYO_SOCIAL_CORPUS_DB"] = str(self.v2)
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "social_stats", "arguments": {}},
            }
        )
        self.assertFalse(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["total_posts"], 13)

    def test_tools_call_unknown(self):
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "nope", "arguments": {}},
            }
        )
        self.assertTrue(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["error_code"], "unknown_tool")

    def test_tools_call_error_is_search_error(self):
        resp = mcp_server._handle(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "social_search",
                    "arguments": {"query": "", "db_path": str(self.v2)},
                },
            }
        )
        self.assertTrue(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["error_code"], "empty_query")

    def test_ping_and_notification(self):
        resp = mcp_server._handle({"jsonrpc": "2.0", "id": 6, "method": "ping"})
        self.assertEqual(resp["result"], {})
        self.assertIsNone(
            mcp_server._handle(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
        )

    def test_stdio_smoke(self):
        env = dict(os.environ)
        env["MAYO_SOCIAL_CORPUS_DB"] = str(self.v2)
        script = str(Path(mcp_server.__file__).resolve())
        inp = (
            '{"jsonrpc":"2.0","id":1,"method":"initialize",'
            '"params":{"protocolVersion":"2024-11-05"}}\n'
            '{"jsonrpc":"2.0","id":2,"method":"tools/call",'
            '"params":{"name":"social_search","arguments":'
            '{"query":"kopi tubruk","limit":2}}}\n'
            '{"jsonrpc":"2.0","id":3,"method":"tools/call",'
            '"params":{"name":"social_stats","arguments":{}}}\n'
        )
        proc = subprocess.run(
            [sys.executable, script],
            input=inp,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        search_body = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(search_body["total_hits"], 7)
        stats_body = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertEqual(stats_body["total_posts"], 13)


if __name__ == "__main__":
    unittest.main()
