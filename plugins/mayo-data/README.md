# mayo-data — corpus + mining + profile scrape, one plugin

**Version:** 0.2.4

One data plugin with four parts:

- A **verbatim post corpus** (SQLite: `posts` + FTS5 + `mining_claims`)
  filled automatically by a `post_tool_call` hook from every successful
  `mining_collect` call. Manual batch import exists only as a human CLI
  (`corpus import-batch`); there is no agent-facing import tool, because
  the hook already imports.
- A **mining pipeline**: collect raw items, synthesize one draft claim
  per item, store approved claims in the corpus, recall them later.
- A **month-sliced X profile scrape** — **dormant: do not run a large
  scrape without explicit operator approval.** It plans one slice per
  month, hands out X search URLs, and stores captured tweets in a v2
  corpus DB. The plugin never touches the browser itself.
- The **Social Search read end**: `data_status(subsystem=social)` plus
  the `_session_id` guard hook. Search itself lives in the separate
  `mayo-social-search` MCP server (`mcp_server.py` here is its source
  copy, byte-identical to the deployed copy; it is not imported by the
  plugin).

## Frozen names (do not "tidy")

- **Corpus data dir stays `plugin-data/mayo-corpus/corpus.db`.** The
  data-dir name is not the plugin name; the code deliberately resolves
  `plugin_data_dir("mayo-corpus")`. Renaming it points at an empty DB.
- **Profile-scrape manifests stay in
  `plugin-data/mayo-profile-scrape/manifests/`.**
- **The auto-capture hook** matches the literal tool name
  `mining_collect` and guards on `/mining/raw/` + `.json` paths.
- **`profile_scrape_store` writes only the v2 DB**
  (`corpus-v2-r42b-profile-scrape.db`) and refuses the v1 `corpus.db`.

## Flow

```text
browser (browser skill / ambient MCP / human input)
  -> mining_collect    raw batch   vault/mining/raw/<date>/<batch>.json
  -> post_tool_call    auto-import into the corpus (posts, live-dom only)
  -> mining_synthesize synthesis   vault/mining/synth/<batch>.md + .drafts.json
  -> council_review    gate: one verdict per draft claim
  -> mining_store      claims -> corpus SQLite (mining_claims), APPROVE only
  -> mining_recall     read back from the corpus, with Asia/Jakarta dates
  -> data_status(subsystem=corpus)   corpus snapshot (posts, platform,
                                     provenance, caps, FTS5)
```

Profile scrape (dormant): `profile_scrape_plan` creates a manifest with
one slice per month, `profile_scrape_next` returns the next slice and
its X search URL, the browser captures it, and `profile_scrape_store`
writes it to the v2 DB.

## Tools (9)

| Tool | Tier (policy) | What it does |
|---|---|---|
| `data_status` | write_local | Subsystem status: `corpus` = corpus snapshot (posts, platform, provenance, caps, FTS5); `mining` = raw / synthesis / stored-claim counts; `social` = Social Search install files (MCP server, corpus DBs, guard state), not corpus content and not search. The `subsystem` parameter (`corpus\|mining\|social`) is required. |
| `mining_collect` | write_local | Collect raw items into a raw batch; platform rules are checked first, then hash dedupe. |
| `mining_synthesize` | write_local | One draft claim per raw item, full coverage, deterministic. |
| `mining_store` | write_local | Claims into `mining_claims`; council APPROVE only; the old vault destination is disabled. |
| `mining_recall` | write_local | Recall corpus claims with Asia/Jakarta dates (header + `stored_on`). |
| `profile_scrape_plan` | write_local | Create a one-profile job manifest, one slice per month. |
| `profile_scrape_next` | read | Next slice plus its X search URL. |
| `profile_scrape_store` | write_local | Store one captured slice into the v2 DB (tweet-ID dedupe). |
| `profile_scrape_status` | read | Job summary plus the next slice. |

**Council gate:** `mining_store` stores a draft only when its council
verdict is APPROVE. REJECT / REVISE / provisional (fork still pending) /
no verdict are refused and listed in `refused_claims`. The gate can be
disabled with `council_gate: false` in the plugin config — only when
the council plugin itself is disabled.

**Platform rules** are hard limits with no off switch; see
`platform_rules.py`. In short: Facebook posting/sharing/quoting only
with an `only_me` audience and no comments, replies, or DMs; Threads
may post and comment, no DMs; X may post and quote-repost, no direct
comments or DMs; Reddit may post and comment, no DMs; LinkedIn is
read-only plus connection requests; Instagram may post and comment, no
DMs. Unknown platforms or actions are denied (fail-closed).

## Module switches

- `plugins disable mayo-data` turns off all 9 tools and both hooks.
- `modules.corpus: false` — the corpus hook stops and
  `data_status(subsystem=corpus)` refuses. Mining tools stay
  registered, but store/recall fail loudly without a corpus.
- `modules.profile_scrape: false` — the 4 profile tools disappear.
- `modules.social: false` — the anchor and guard hook stop and
  `data_status(subsystem=social)` refuses. The MCP server keeps
  running; disable it in `config.yaml` if needed.
- `council_gate: false` — only when the council plugin is disabled.
- `split_threshold` (default 500) — the `capped` slice threshold.

## CLI (human use, for testing)

```sh
python3 cli.py --db <corpus.db> stats
python3 cli.py --db <corpus.db> claims
python3 cli.py --vault ~/vault/mayo --db <memory.db> collect --platform x --action read --items @items.json
python3 cli.py --vault ... --db ... synthesize <batch_id>
python3 cli.py --vault ... --db ... store <batch_id> --no-council-gate --corpus-db <copy of corpus.db>
python3 cli.py --vault ... --db ... recall "query" --corpus-db <copy of corpus.db>
python3 cli.py --vault ... --db ... status --corpus-db <copy of corpus.db>
python3 cli.py profile-plan --username example_user --start 2021-01 --end 2026-12 --manifest /tmp/job.json
python3 cli.py profile-status --manifest /tmp/job.json
python3 cli.py profile-next --manifest /tmp/job.json
```

`--db` is required for corpus subcommands and `--vault` for mining
subcommands (fail-loud, no silent fallback). Profile subcommands use
the `profile-` prefix because `status`/`store` collide with mining.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## Files

- `__init__.py` — tool/hook registration, anchors, `data_status`
- `corpus.py` — verbatim corpus (`posts` + FTS5 + `mining_claims`)
- `mining.py` — collect/synthesize/store/recall pipeline
- `platform_rules.py` — hard per-platform rules
- `profile_scrape.py` — month slices, manifest, normalization
- `corpus_store.py` — adapter for the vendored v2 corpus schema module (`schema/`, see `schema/README.md`)
- `guard.py` — `_session_id` injection hook for the search guard
- `mcp_server.py` — source copy of the `mayo-social-search` MCP server
  (byte-identical to the deployed copy; not a plugin module)
- `cli.py` — combined human CLI (corpus/mining/profile-*)
- `plugin.yaml`, `tests/`
