# Changelog — mayo-data

## 0.2.4 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.2.3 (2026-12-14)

- Format/lint cleanup only (ruff): mining.py, platform_rules.py
  line wraps. No behaviour change; the LinkedIn add-connection rule
  text is byte-identical.

## 0.2.2 (2026-12-14)

- No hardcoded profile: corpus DB defaults, profile-scrape v2 DB and
  manifests, social status, and the social-search MCP server derive
  every live path from the active profile (MAYO_PROFILE/HERMES_PROFILE
  env, plugin layout, plugin_data_dir, HERMES_HOME). Installing into
  another profile no longer reads/writes the mayo profile's corpus;
  an undeterminable profile fails loud on write defaults, and the MCP
  server refuses ambiguous multi-profile corpora instead of guessing.
  The mayo profile resolves exactly as before.
- Vendored the corpus v2 schema (`schema/corpus_v2.py` +
  `schema_v2.sql`, byte-identical to the former external copy) into
  the repo: the four profile_scrape_* tools now run from a clean
  clone, and the real-schema test runs instead of silently skipping.
  Explicit MAYO_R41_SCHEMA_* overrides still win and fail hard when
  they point nowhere.
- profile_scrape_store now refuses any profile's v1 corpus.db, not
  just the active profile's.

## 0.2.1 (2026-12-08)

- Removed the `corpus_import_batch` tool: the `post_tool_call` hook
  already imports every successful `mining_collect` automatically
  (idempotent per `(batch_id, provenance)`). Manual import remains as
  a human CLI (`corpus import-batch`). The corpus anchor now tells
  the agent to report to the operator when `mining_collect` succeeds
  but the corpus count does not grow, because a silently failing hook
  is otherwise only visible in the log.
- Merged `corpus_stats` + `mining_status` + `social_status` into
  `data_status(subsystem=corpus|mining|social)`; the `subsystem`
  parameter is required and each subsystem payload is unchanged. A
  subsystem whose module is off now refuses instead of its tool being
  absent. Tool count 12 -> 9.

## 0.2.0 (2026-12-08)

- Folded the Social Search read end into `mayo-data`: the
  `[mayo-social]` system-prompt anchor, the status tool, and the
  `pre_tool_call` `_session_id` guard hook, behind a new
  `modules.social` switch (default on; off disables only the social
  part, the MCP server keeps running). Tool names unchanged. The
  `mayo-social-search` MCP server is untouched: `mcp_server.py` here
  is its source copy, byte-identical to the deployed copy, and its
  `config.yaml` registration does not change.

## 0.1.0 (2026-12-07)

- Merged the corpus, mining, and profile-scrape plugins into
  `mayo-data`: one directory, one `plugin.yaml`, one version, one
  toolset, tool names unchanged. The corpus data dir stays frozen at
  `plugin-data/mayo-corpus/corpus.db`; profile-scrape manifests stay
  in `plugin-data/mayo-profile-scrape/` and its store still writes
  only the v2 DB. Profile scrape remains dormant. Config switches
  merged: `modules.corpus`, `modules.profile_scrape`, `council_gate`,
  `split_threshold`.

## Earlier corpus releases

### 0.1.2 (2026-12-06)

- Added `group_name` + `author_name` columns to `mining_claims`
  (idempotent migration; the `posts` schema is unchanged).
  `backfill_claim_attribution()` fills empty attribution from
  deterministic evidence markers, never overwrites a filled value, and
  never guesses from the subject. It runs automatically on claim
  writes/counts and explicitly via the CLI `backfill` subcommand.
- Added `search_claims()` as the `mining_recall` source: every query
  token must match as a whole word across subject, body, evidence,
  and attribution fields; newest first; limit clamped to 1..50.
  Column lists are explicit so extra live-table columns are tolerated.

### 0.1.1 (2026-12-06)

- Added the `mining_claims` table plus `store_claims()` /
  `claims_stats()`: the corpus stores mined claims as well as verbatim
  posts. Duplicate `claim_id` values never overwrite (first seen
  wins). The `posts` schema is unchanged. New CLI subcommand:
  `claims`.

### 0.1.0 (2026-12-04)

- Verbatim corpus: posts the agent sees while browsing are imported
  automatically from successful `mining_collect` batches
  (provenance `live-dom`) into one SQLite DB (`posts` + FTS5), plus
  official platform data exports the user requested themselves
  (provenance `export-*` with a sha256 manifest). Storage rules and
  volume caps are enforced in code (minimum 20 characters, at most
  500/day and 50,000 total, hash + post_id dedupe, DMs refused).
  Scraper extensions, digests, and services outside the agent host are
  refused as sources. This plugin only collects, stores, and reports
  statistics; search lives in the Social Search MCP server.

## Earlier mining releases

### 0.2.2 (2026-12-06)

- `mining_recall` reads the corpus instead of the vault, via
  `corpus.search_claims()` over `mining_claims`, returning group/author
  attribution, platform, batch, host, and evidence URL with
  Asia/Jakarta dates. An empty query fails loudly. The old
  memory-DB parameter stays in the signature but is no longer used.
- `mining_status` reports corpus claim counts and attribution
  coverage; an unreadable corpus is reported in the result instead of
  raising. `mining_store` forwards draft attribution to the corpus.
  CLI `recall`/`status` gained `--corpus-db`.

### 0.2.1 (2026-12-06)

- `mining_store` writes draft claims to the corpus SQLite DB by
  default; `destination="vault"` is refused fail-loud. Claim ids are
  stable (`mining:<batch_id>#<n>`, first seen wins) and each claim
  records its council verdict. The council gate is unchanged: only
  APPROVE is stored.
- DOM-provenance gate on by default for platform `x`: a batch with no
  `live-dom` item is refused at collect time, so aggregator results
  cannot be stored as if seen on X. An explicit argument or the
  `MINING_REQUIRE_DOM_PROVENANCE` environment variable still wins;
  other platforms warn instead of refusing.
- Source labels record the real evidence host
  (`mining:<platform>:<batch>@<host>`) instead of claiming the
  platform alone.

### 0.2.0 (2026-12-04)

- Mining pipeline collect > synthesize > store > recall:
  deterministic, stdlib only, zero model calls. Hard per-platform
  rules are enforced in code before any write, with no off switch.
  Recall carries Asia/Jakarta dates computed in code. The council
  gate applies: `mining_store` stores a draft only on APPROVE;
  REJECT / REVISE / fork-pending / unreviewed drafts are refused
  (`council_gate`, default on).

## Earlier Social Search releases

### 0.1.5 (2026-12-05)

- Added a short JSON parameter example right after the first sentence
  of the `social_search` tool description, inside the first 500
  characters so it survives description truncation in tool search.

### 0.1.4 (2026-12-05)

- The `_session_id` injection hook now handles both call shapes: the
  bridge `tool_call` form and direct `mcp__mayo_social_search__*`
  calls, which previously received no session id in one-shot worker
  sessions, so the search guard never engaged there. Injection is
  idempotent, overwrites a forged id, and fails open on malformed
  input.
- The search-phrase budget moved from an in-process dict to a
  persistent, atomic SQLite state file beside the server script
  (override with `MAYO_SOCIAL_GUARD_DB`): parallel phrases in one
  block are counted together, a failed search releases its
  reservation, and an unusable state file fails open.
- Every `social_search` result now carries an honest `guard_status`
  (`active` / `inactive-no-session` / `inactive-guard-error`).

### 0.1.3 (2026-12-05)

- Mechanical social-search guards, enforced in the tool rather than
  only in guidance text: at most two distinct search phrases per DB
  per session (a third distinct phrase is refused with `search_stop`,
  pointing at `social_get_post` / `social_similar_post` and the best
  hit so far); id lookups without `db_path` check the sibling DB and
  refuse with `ambiguous_id` when the id exists in both; and
  `social_similar_post` uses the same FTS + LIKE union as search,
  with audit fields for the totals.
- Fixed a latent bug in the LIKE complement query: an unparenthesized
  OR group let filters bind only to the last OR branch in `any` mode.

### 0.1.2 (2026-12-04)

- "Similar post" is a procedure, not keyword search: identify the
  source post, verify it with `social_get_post` on the same
  `db_path`, then call `social_similar_post` on that DB. Guidance and
  the system-prompt anchor now state this order and the two-phrase
  stopping rule.
- `social_search` always runs LIKE substring matching as a complement
  to FTS, not only as a zero-hit fallback, and reports the union with
  `all+like` / `any+like` match modes. FTS tokenizes glued CJK text
  as one token, so exact names inside such posts were missed by FTS
  alone.

### 0.1.1 (2026-12-04)

- Dual-DB rule: general "corpus" questions must search both DBs (the
  v2 default plus v1 `corpus.db` via explicit `db_path`) before
  concluding anything, and `social_get_post` / `social_similar_post`
  must use the `db_path` of the DB that produced the hit. "Not found"
  is forbidden before both DBs are checked.

### 0.1.0 (2026-12-04)

- `mayo-social-search` MCP server (Python stdio, stdlib only): four
  read-only tools over the corpus SQLite DBs — `social_search` (FTS5
  BM25 with an all-to-any fallback, platform/author/date/kind/status
  filters, explainable ranking), `social_get_post` (by id, URL, or
  platform+post_id, with full text and latest metrics),
  `social_similar_post` (lexical, honestly labelled, not semantic),
  and `social_stats`. The schema adapter reads both the v2 corpus and
  the v1 corpus, always reports `schema_version` + `db_path`, records
  unsupported filters in `ignored_filters`, and never silently
  substitutes collection date for posting date. Access is hard
  read-only (`mode=ro` + `PRAGMA query_only=ON`); a missing DB fails
  loud; raw queries are never passed through to FTS MATCH.
