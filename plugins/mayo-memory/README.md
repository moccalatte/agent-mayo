# mayo-memory

**Version:** 0.3.32

A deterministic claim store for the Mayo agent, backed by a plain
Markdown vault (Obsidian-compatible). The vault is the source of truth;
the plugin's SQLite database is only a rebuildable FTS5 index plus a
hash-chained audit log.

## Principles

- **Claims, not transcripts.** One file holds one atomic fact, keyed by
  `(scope, subject, relation)`.
- **No similarity thresholds.** Identity is the deterministic key;
  change is expressed with explicit verbs: `revise` (wording improved),
  `supersede` (the world changed), `merge`, `deprecate`.
- **No LLM extraction.** Writes go through a deterministic writer
  (atomic write, re-parse, validate; a rejected write writes nothing).
  Fact extraction from sessions happens through the tools/CLI, never by
  a model free-writing YAML.
- **Evidence gate.** A write without `evidence` is rejected.
- **Review before adoption.** Dreaming only writes proposals; adoption
  requires a reviewer other than the author. Self-confirmation is
  refused.
- **Archive, never delete.** Superseded and deprecated claims stay
  indexed and searchable, labelled with their real status.
- **Zero model calls** in every plugin path. Stdlib only; frontmatter
  uses a small YAML-subset parser/emitter with round-trip validation.

## Vault layout

Default `~/vault/mayo/` (configurable, see below):

```
claims/<scope>/<slug>.md     active claims
archive/<scope>/<slug>.md    superseded claims (still indexed)
proposals/<id>.md            dreaming proposals (draft, need a reviewer)
_staging/queue.jsonl         raw session capture queue
pins.md                      pinned context
```

Scopes: `semantic`, `episodic`, `procedural`, `preference`,
`identity`. Conflict rules differ per scope: semantic/preference/
identity supersede on conflict, episodic appends with a timestamp,
procedural rejects a conflicting assert (explicit `memory_supersede`
with a reason is required). Preference is plural: different objects
coexist as siblings instead of superseding each other.

Frontmatter fields: `id, subject, topic, relation, scope, status,
created, updated, source, evidence, confidence, last_verified,
supersedes, superseded_by, ai_generated`. Timestamps are epoch integers. Soft cap
of 8 KiB per file.

## Tools

`memory_remember`, `memory_recall`, `memory_supersede`,
`memory_revise`, `memory_merge`, `memory_status`, `memory_dream`,
`memory_adopt`, `memory_review`, `memory_pin` (`action=pin|unpin`,
required), `memory_rebuild_index`.

## Hooks

- `pre_llm_call` — per-turn recall injection: deterministic FTS5 over
  the user message injects relevant claims plus correction rules, so
  answering from memory does not depend on the model remembering to
  call a recall tool. An explicit "remember this" request injects a
  directive to store the fact before answering.
- `transform_llm_output` — false-done guard: a reply claiming
  something was recorded, when no memory write tool ran that turn,
  gets an honest correction footer. Recounting history and honest
  refusals are recognised and left alone.
- `transform_tool_result` — recall results carry a note that stored
  claims are facts/decisions, not a corpus post list.
- `pre_tool_call` — write guard: direct `write_file`/`patch`/terminal
  redirect into `claims/` or `archive/` is blocked with a redirect to
  the tools/CLI (`_staging/` stays writable). Destructive supersede
  (negating a fact, "delete all claims") is blocked unless the user's
  own message in that turn directly asked for that deletion.
- `on_session_end` — appends the session id to the capture queue only;
  no transcript copying, no model call.

## Dreaming

Deterministic, proposal-only:

- **Light** (hourly): triage the capture queue, flag stale claims
  (half-life per scope), check supersede-chain integrity. Every queued
  entry ends marked processed with an outcome; the queue drains.
- **Deep** (nightly): same-subject clusters become merge proposals;
  old drafts become confirm-or-deprecate proposals.
- **REM**: recall frequency from the audit log becomes pin proposals.
  REM never writes new memory text.

Capture proposals carry a `topic` so a reviewer can triage without
opening every session. Triage scoring is deterministic
(assertion shape, durable-fact signals, junk patterns); extraction
still happens in review/adopt.

## Configuration

- `vault` plugin setting: path to the vault. Empty means the default
  `~/vault/mayo`. The `MAYO_VAULT` environment variable is a
  deprecated fallback only.
- The index database lives in the profile plugin-data directory. There
  is no silent fallback: if the database location cannot be resolved
  inside a profile, tools return `{"ok": false}` and the CLI exits 2
  with a clear message instead of writing to a shadow database. Every
  CLI JSON envelope carries the `db` path actually used.

## CLI

Same operations for operators and scripts:

```sh
python3 cli.py --vault ~/vault/mayo <command>   # see cli.py --help
hermes -p <profile> mayo-memory <command>       # vault/db injected
```

Commands include `remember`, `recall`, `supersede`, `revise`,
`merge`, `status`, `rebuild`, `dream`, `adopt`, `review`, `digest`,
`triage`, `pin`, `unpin`, `confirm`, `deprecate`, `restore`,
`queue`, `get`, `dedupe`, `cleanup-deleted`, `conflicts`.
Human-only lifecycle commands (`confirm`, `deprecate`, `restore`) are
CLI-only; there is no agent tool for them.

## Tests

Stdlib only, temporary vaults/databases, never live state:

```sh
for f in tests/test_*.py; do python3 "$f" || echo "FAIL $f"; done
```
