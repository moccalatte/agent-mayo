# Changelog — mayo-memory

Earlier development history is summarised here by version; detailed
internal build notes are not part of this public snapshot.

## 0.3.33 — 2026-12-14

- Store init: WAL journal-mode transition now skips when already
  WAL and retries on lock. Concurrent Store() instances on a fresh
  DB could die with "database is locked" at the pragma (busy_timeout
  does not cover journal-mode transitions); public CI proved it.

## 0.3.32 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.3.31 (2026-12-14)

- `audit_verify` splits known historic breaks (operator-annotated
  via argument or `MAYO_KNOWN_AUDIT_BREAKS`, e.g. seq 12428) from
  new breaks; `alarm` is true only for new breaks/mismatches.
  `ok` still stays false while any break exists.
- `MemoryError` renamed `MayoMemoryError` (alias kept; the old name
  shadowed the builtin).

## 0.3.30

- Live DB hint and the direct-write block message derive the profile
  from the active profile (env / plugin layout / HERMES_HOME) instead
  of hardcoding profiles/mayo; undeterminable shows <profile>.

## 0.3.29

- History recall no longer presents `deprecated` claims as current
  facts; the live bucket is draft/confirmed only and deprecated claims
  appear in the archive bucket with their real status.
- Recall relevance gate: year-only tokens are dropped from queries;
  multi-token queries must match at least two content tokens or one
  rare token. Explicit single-token queries and pinned claims are not
  gated.
- A confirmed deletion tombstone produces a `deprecated` claim instead
  of a live draft answering "deleted".
- `proposals_pending` counts drafts only; `proposals_total` added.

## 0.3.28

- Audit hash-chain can no longer fork under concurrent writers:
  appends are serialised with a cross-process flock and committed
  before the lock is released. Historical breaks are reported, never
  rewritten.
- `audit_verify()` is segment-aware and reports breaks, hash
  mismatches, and last-segment health separately.
- Concurrent `Store()` construction on a fresh database no longer
  races migrations.

## 0.3.27

- False-done footer catches paraphrased save claims on explicit
  "remember this" turns; honest negations still pass.

## 0.3.26

- `memory_unpin` merged into `memory_pin(action=pin|unpin)` (action
  required, no default). Pin stays strict, unpin stays lenient. The
  human CLI keeps separate `pin`/`unpin` commands.

## 0.3.25

- False-done footer: cross-turn restatements scoped to the session no
  longer misfire.

## 0.3.24

- False-done footer: claims about grants no longer misfire.

## 0.3.23

- False-done footer: claims about files no longer misfire.

## 0.3.22

- False-done footer: claims about tasks no longer misfire.

## 0.3.21

- `memory_remember` parameter examples in the tool description.

## 0.3.20

- "Remember this" requests resist wrong-tool selection; recall
  trigger for vague questions improved.

## 0.3.19

- Explicit "remember this" requests must go through the memory tools.

## 0.3.18

- `memory_recall` results carry a note steering corpus questions to
  corpus search instead of stored claims.

## 0.3.17

- Plugin CLI command `mayo-memory` (vault/database injected from
  config).

## 0.3.16

- Daily review digest and batch reviewer triage.

## 0.3.14

- Preference scope is plural: different objects coexist as siblings
  instead of superseding each other. A `restore` path returns a
  wrongly superseded claim to draft (human-operated CLI only).
