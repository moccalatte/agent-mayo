-- Skema SQLite Korpus v2 — R4-1 (Q16 diputuskan 2026-12-04)
-- DDL DRAFT. Belum dipakai live; belum migrasi dari mayo-corpus v0.1.0.
-- Semua stempel UTC ISO 8601 'YYYY-MM-DDTHH:MM:SSZ'. WIB hanya tampilan.
-- Stdlib SQLite saja (WAL + FTS5). Tanpa sqlite-vec (search Paket E = Fase 6).
-- Jalankan: sqlite3 corpus_v2.db < schema_v2.sql
-- Atau: python3 corpus_v2.py --db corpus_v2.db init

PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '2');
INSERT OR IGNORE INTO meta(key, value) VALUES ('corpus_name', 'mayo-corpus');
INSERT OR IGNORE INTO meta(key, value)
  VALUES ('created_utc', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));

CREATE TABLE IF NOT EXISTS posts (
  id                    INTEGER PRIMARY KEY,
  platform              TEXT NOT NULL CHECK (platform IN
                          ('x','threads','facebook','instagram','linkedin','reddit')),
  post_id               TEXT NOT NULL DEFAULT '',
  kind                  TEXT NOT NULL DEFAULT 'post' CHECK (kind IN
                          ('post','reply','quote','repost','comment','article','story')),
  url                   TEXT NOT NULL,
  canonical_url         TEXT NOT NULL DEFAULT '',
  text                  TEXT NOT NULL,
  text_first_seen       TEXT NOT NULL,
  text_lang             TEXT,
  content_hash          TEXT NOT NULL UNIQUE,
  text_hash             TEXT NOT NULL DEFAULT '',
  author_handle         TEXT NOT NULL DEFAULT '',
  author_name           TEXT NOT NULL DEFAULT '',
  author_id             TEXT NOT NULL DEFAULT '',
  group_name            TEXT NOT NULL DEFAULT '',
  group_slug            TEXT NOT NULL DEFAULT '',
  parent_post_id        TEXT NOT NULL DEFAULT '',
  parent_post_url       TEXT NOT NULL DEFAULT '',
  root_post_id          TEXT NOT NULL DEFAULT '',
  depth                 INTEGER NOT NULL DEFAULT 0 CHECK (depth >= 0),
  quoted_post_id        TEXT NOT NULL DEFAULT '',
  reposted_post_id      TEXT NOT NULL DEFAULT '',
  article_url           TEXT NOT NULL DEFAULT '',
  article_id            TEXT NOT NULL DEFAULT '',
  -- --- sumbu valid time (waktu dunia): kapan post dibuat ---
  posted_at_utc         TEXT,
  posted_at_precision   TEXT NOT NULL DEFAULT 'unknown' CHECK (posted_at_precision IN
                          ('second','minute','hour','day','month','unknown')),
  posted_at_source      TEXT NOT NULL DEFAULT 'unknown' CHECK (posted_at_source IN
                          ('platform_timestamp','platform_absolute','platform_relative',
                           'export_file','inferred_month_slice','unknown')),
  posted_at_raw         TEXT NOT NULL DEFAULT '',
  reference_at_utc      TEXT,
  -- --- sumbu transaction time (waktu sistem): kapan kita tahu ---
  collected_at_utc      TEXT NOT NULL,
  updated_at_utc        TEXT NOT NULL,
  last_seen_at_utc      TEXT NOT NULL,
  seen_count            INTEGER NOT NULL DEFAULT 1 CHECK (seen_count >= 1),
  -- --- lifecycle: invalidate, bukan delete ---
  status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN
                          ('active','edited','deleted','unavailable')),
  edited_at_utc         TEXT,
  deleted_at_utc        TEXT,
  -- --- asal + pengumpul ---
  provenance            TEXT NOT NULL,
  collection_method     TEXT NOT NULL DEFAULT '' CHECK (collection_method IN
                          ('', 'safe_collect', 'read', 'read_replies',
                           'profile_scrape', 'export', 'manual')),
  collection_kind       TEXT NOT NULL DEFAULT 'mining' CHECK (collection_kind IN
                          ('mining','profile_scrape','export','manual')),
  batch_id              TEXT NOT NULL DEFAULT '',
  run_id                TEXT NOT NULL DEFAULT '',
  slice_id              TEXT NOT NULL DEFAULT '',
  topic                 TEXT NOT NULL DEFAULT '',
  truncated             INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0,1)),
  source_file           TEXT NOT NULL DEFAULT '',
  source_sha256         TEXT NOT NULL DEFAULT '',
  -- --- penilaian mining (flag + skor, bukan skor model) ---
  insight_flag          INTEGER NOT NULL DEFAULT 0 CHECK (insight_flag IN (0,1)),
  insight_note          TEXT NOT NULL DEFAULT '',
  insight_score         INTEGER CHECK (insight_score IS NULL OR
                          (insight_score >= 0 AND insight_score <= 5)),
  insight_signals       TEXT NOT NULL DEFAULT '',
  collected_date_utc    TEXT NOT NULL,
  -- --- konsistensi temporal (ditegakkan di level CHECK, bukan cuma kode) ---
  CHECK (posted_at_utc IS NULL OR posted_at_utc GLOB
         '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (collected_at_utc GLOB
         '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (updated_at_utc GLOB
         '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (last_seen_at_utc GLOB
         '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (reference_at_utc IS NULL OR reference_at_utc GLOB
         '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (posted_at_source <> 'platform_relative' OR reference_at_utc IS NOT NULL),
  CHECK (posted_at_utc IS NULL OR posted_at_precision <> 'unknown'),
  CHECK (status <> 'edited' OR edited_at_utc IS NOT NULL OR updated_at_utc IS NOT NULL),
  CHECK (status <> 'deleted' OR deleted_at_utc IS NOT NULL)
);

-- Dedup lapis 1: identitas platform. Lapis 2: hash isi. Lapis 3: URL kanonik.
CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_platform_postid
  ON posts(platform, post_id) WHERE post_id <> '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_canonical_url
  ON posts(platform, canonical_url) WHERE canonical_url <> '';
-- Query temporal utama: "post platform X di bulan Y".
CREATE INDEX IF NOT EXISTS idx_posts_posted
  ON posts(platform, posted_at_utc);
CREATE INDEX IF NOT EXISTS idx_posts_author_time
  ON posts(platform, author_handle, posted_at_utc);
CREATE INDEX IF NOT EXISTS idx_posts_root
  ON posts(root_post_id, depth) WHERE root_post_id <> '';
CREATE INDEX IF NOT EXISTS idx_posts_texthash ON posts(text_hash)
  WHERE text_hash <> '';
CREATE INDEX IF NOT EXISTS idx_posts_collected ON posts(collected_date_utc);
CREATE INDEX IF NOT EXISTS idx_posts_kind ON posts(kind);
CREATE INDEX IF NOT EXISTS idx_posts_run ON posts(run_id, slice_id)
  WHERE run_id <> '';

-- FTS5 external-content atas teks verbatim + penulis (dipertahankan v1).
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
  text, author_name, content='posts', content_rowid='id',
  tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
END;
CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;

CREATE TABLE IF NOT EXISTS authors (
  platform                TEXT NOT NULL CHECK (platform IN
                            ('x','threads','facebook','instagram','linkedin','reddit')),
  handle                  TEXT NOT NULL,
  author_id               TEXT NOT NULL DEFAULT '',
  display_name            TEXT NOT NULL DEFAULT '',
  profile_url             TEXT NOT NULL DEFAULT '',
  bio                     TEXT NOT NULL DEFAULT '',
  followers_count         INTEGER,
  followers_observed_at_utc TEXT,
  first_seen_at_utc       TEXT NOT NULL,
  last_seen_at_utc        TEXT NOT NULL,
  notes                   TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (platform, handle)
);

CREATE TABLE IF NOT EXISTS media (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  media_kind      TEXT NOT NULL CHECK (media_kind IN
                    ('image','video','gif','link_card','other')),
  url             TEXT NOT NULL,
  alt_text        TEXT NOT NULL DEFAULT '',
  width           INTEGER,
  height          INTEGER,
  collected_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_post ON media(post_rowid);

-- Angka engagement = snapshot append-only, bukan kolom yang ditimpa.
CREATE TABLE IF NOT EXISTS metrics_snapshots (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  likes           INTEGER,
  reposts         INTEGER,
  replies         INTEGER,
  views           INTEGER,
  bookmarks       INTEGER,
  observed_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metrics_post_time
  ON metrics_snapshots(post_rowid, observed_at_utc);

-- Riwayat edit teks: teks pertama TIDAK PERNAH ditimpa diam-diam.
CREATE TABLE IF NOT EXISTS post_revisions (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  old_text        TEXT NOT NULL,
  new_text        TEXT NOT NULL,
  edited_at_utc   TEXT,
  observed_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_post ON post_revisions(post_rowid);

-- Manifest resumable untuk scrape profil (R4-2): 1 run = 1 profil, 1 slice = 1 jendela waktu.
CREATE TABLE IF NOT EXISTS scrape_runs (
  id              TEXT PRIMARY KEY,
  platform        TEXT NOT NULL,
  target_handle   TEXT NOT NULL,
  target_kind     TEXT NOT NULL DEFAULT 'profile',
  started_at_utc  TEXT NOT NULL,
  finished_at_utc TEXT,
  status          TEXT NOT NULL DEFAULT 'running' CHECK (status IN
                    ('running','paused','done','stopped','failed')),
  total_stored    INTEGER NOT NULL DEFAULT 0,
  total_duplicates INTEGER NOT NULL DEFAULT 0,
  notes           TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS scrape_slices (
  id              TEXT PRIMARY KEY,
  run_id          TEXT NOT NULL REFERENCES scrape_runs(id),
  slice_start_utc TEXT NOT NULL,
  slice_end_utc   TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending','running','done','empty','capped','failed')),
  stored          INTEGER NOT NULL DEFAULT 0,
  duplicates      INTEGER NOT NULL DEFAULT 0,
  last_post_id    TEXT NOT NULL DEFAULT '',
  cursor          TEXT NOT NULL DEFAULT '',
  attempts        INTEGER NOT NULL DEFAULT 0,
  started_at_utc  TEXT,
  finished_at_utc TEXT,
  notes           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slices_run ON scrape_slices(run_id, status);

-- Jejak audit impor + penolakan (dipertahankan v1).
CREATE TABLE IF NOT EXISTS imports (
  id              INTEGER PRIMARY KEY,
  batch_id        TEXT NOT NULL,
  platform        TEXT NOT NULL DEFAULT '',
  provenance      TEXT NOT NULL DEFAULT '',
  received        INTEGER NOT NULL,
  stored          INTEGER NOT NULL,
  duplicates      INTEGER NOT NULL,
  rejected_json   TEXT NOT NULL DEFAULT '{}',
  at_utc          TEXT NOT NULL,
  UNIQUE(batch_id, provenance)
);
CREATE TABLE IF NOT EXISTS rejections (
  id              INTEGER PRIMARY KEY,
  batch_id        TEXT NOT NULL DEFAULT '',
  platform        TEXT NOT NULL DEFAULT '',
  reason          TEXT NOT NULL,
  n               INTEGER NOT NULL DEFAULT 0,
  at_utc          TEXT NOT NULL,
  UNIQUE(batch_id, platform, reason)
);

-- Penilaian rubrik per baris (append-only): insight (§2 R4-3) maupun
-- komentar (§3 R4-3). Satu baris per penilaian; penilaian ulang menambah
-- baris, tidak menimpa. Yang ditolak (drop) TIDAK masuk korpus — jejaknya
-- hanya di sidecar .loop.json run itu (bukan di sini).
CREATE TABLE IF NOT EXISTS assessments (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  rubric          TEXT NOT NULL CHECK (rubric IN ('insight', 'comment')),
  score           INTEGER NOT NULL,
  signals         TEXT NOT NULL DEFAULT '',
  verdict         TEXT NOT NULL CHECK (verdict IN ('keep', 'drop')),
  spans_json      TEXT NOT NULL DEFAULT '{}',
  assessed_at_utc TEXT NOT NULL,
  assessed_by     TEXT NOT NULL DEFAULT 'agent'
);
CREATE INDEX IF NOT EXISTS idx_assessments_post
  ON assessments(post_rowid, rubric, assessed_at_utc);

-- Isi penuh X Article: posts.text hanya judul + awal isi (truncated=1),
-- teks lengkap tinggal di sini agar baris posts tetap seragam.
CREATE TABLE IF NOT EXISTS articles (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  article_id      TEXT NOT NULL DEFAULT '',
  title           TEXT NOT NULL DEFAULT '',
  body_text       TEXT NOT NULL,
  body_chars      INTEGER NOT NULL,
  source_url      TEXT NOT NULL DEFAULT '',
  fetched_at_utc  TEXT NOT NULL,
  UNIQUE(post_rowid)
);
CREATE INDEX IF NOT EXISTS idx_articles_article_id ON articles(article_id);

-- Tautan korpus <-> klaim Paket B: korpus menunjuk klaim, TIDAK menyalin teks klaim.
-- claim_id = id klaim mayo-memory (mis. 'semantic/user--likes-coffee').
CREATE TABLE IF NOT EXISTS memory_links (
  id              INTEGER PRIMARY KEY,
  post_rowid      INTEGER NOT NULL REFERENCES posts(id),
  claim_id        TEXT NOT NULL,
  link_kind       TEXT NOT NULL CHECK (link_kind IN
                    ('evidence','contradicts','context','superseded_by')),
  note            TEXT NOT NULL DEFAULT '',
  created_at_utc  TEXT NOT NULL,
  created_by      TEXT NOT NULL DEFAULT 'agent',
  UNIQUE(post_rowid, claim_id, link_kind)
);
CREATE INDEX IF NOT EXISTS idx_memlinks_claim ON memory_links(claim_id);
CREATE INDEX IF NOT EXISTS idx_memlinks_post ON memory_links(post_rowid);
