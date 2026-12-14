# Plugin contracts and duplication decisions

Plugins never import each other. Coupling lives in three places, all
named here so a change on one side knows what it breaks (Batch D,
M3/M5). Contract version: **1** (2026-12-14). Bump it when any row
below changes shape, and update both sides in the same commit.

## Cross-plugin contracts

| Contract | Producer | Consumer | Shape |
|---|---|---|---|
| Grant call hash | mayo-observe `policy.call_hash` | mayo-executor `loopbreak.observe_call_hash` | Canonical JSON of tool + args, SHA-256. Must stay **byte-identical**; pinned by `test_batch_d.py::GrantHashContractTest`. Drift = human grants silently never match. |
| Block-message code | mayo-observe engine | mayo-executor hooks `is_ask_block_text` | Every block message carries `[mayo-policy:ask]` (a human grant can open this exact call) or `[mayo-policy:deny]` (no grant ever can). Wording may change; the code may not. Legacy text markers are fallback only, for deploy windows. |
| Lessons DB | mayo-observe lessons store | mayo-executor `lessons_bridge` | Reads the observe lessons SQLite DB (topic/outcome/reviewed/archived). Schema changes in observe must keep the bridge reading old rows. |
| Observe ledger | mayo-observe decisions | mayo-routing `evidence` | Routing reads decision history as tool-use evidence. Renaming decision kinds breaks curator evidence silently — check routing tests. |
| Core state | mayo-core store | mayo-executor `gates_check` | Reads core task/phase state to judge completion gates. |
| Executor DB | mayo-executor store | health-check / retention scripts | Read-only SQL on tasks/grant_requests; column renames must update `scripts/mayo-health-check.py`. |
| Council ledger | mayo-council JSONL | health-check script | Latest entry per verdict id; `fork_status` in payload. Ledger home: plugin-data preferred, legacy in-plugin `data/` read as fallback. |
| Memory audit | mayo-memory store | health-check script | `audit(seq, prev_hash, hash)` linkage; known historic breaks annotated via `MAYO_KNOWN_AUDIT_BREAKS`. |
| Version requirement | mayo-executor `plugin.yaml` | Hermes loader | `requires_plugins: mayo-observe >=0.3.0,<0.4.0` — the only machine-checked inter-plugin version contract. Others are this document + tests. |

## Duplication: kept on purpose, priced

Plugins install independently (copy a directory, enable it), so a
shared library would become a seventh thing to install and version.
Duplication below is the price of that independence, stated instead
of hidden:

- `_json_ok` / `_json_err` helpers in four plugins: trivial, stable,
  not worth a shared package.
- `WIB` timezone constants in several plugins: same reasoning;
  `mayo_text.py` is the one shared-source exception (single source +
  shim, because text normalization drift changes dedup behaviour).
- Four hash-chain implementations (council JSONL, executor ledger,
  memory audit, observe audit) with different formats: each chain's
  format is frozen by its own history — unifying them would rewrite
  or fork every chain. The grant hash above is the one place where
  two implementations must agree, and it is test-pinned.
- `sqlite3.connect` call sites with varying timeout/isolation:
  per-plugin state, per-plugin choices; the health/retention scripts
  always open read-only (`mode=ro`) except explicit purge apply.

What would change this: a real shared package with its own version
and install step, adopted by all plugins at once. Until then, fix
security-relevant logic in every copy — grep for the pattern, do not
assume one fix propagated.

## Test harness notes

- Every `test_*.py` file is standalone-runnable
  (`python3 path/to/test_x.py`), stdlib only. Two styles coexist:
  `unittest` classes (most plugins) and a custom `check()` +
  RESULTS harness (much of mayo-executor, some of mayo-memory).
  The custom-harness files are **not** pytest/unittest-discoverable
  as test cases — run the file, read its PASS/FAIL lines and exit
  code. CI runs files, not discovery, for exactly this reason.
- Coverage: no coverage tool is vendored (stdlib only, no third-party
  installs in CI). Smoke-measured Batch D with stdlib
  `trace --count --missing` over 4 test files (executor batch-D +
  executor main, observe main, health/retention): 3,440 / 7,110
  executable lines (48%) in the modules those files touch. That is a
  subset smoke number with trace's known accumulation quirks, not
  suite coverage and not a gate. Full-suite coverage needs a real
  coverage tool decision (third-party dependency) — parked.
- God-modules (memory store, executor, data MCP server, observe
  policy) are known and deliberately not split in Batch D: a safe
  split needs characterization tests per seam, which is its own
  batch. New code goes in new modules where a seam already exists
  (health/retention scripts, triage/label helpers in store).
- Comments: user-facing error strings are English (matching the
  README). Code comments are still largely Indonesian (~3,500
  lines); Batch D translated the policy/engine security surface
  strings, not the comment body. Translating comments wholesale
  without review would churn every file and bury real diffs; it
  happens file-by-file when a file is touched for other reasons.
  The system-prompt anchors are Indonesian by decision (operator +
  model context), not by accident.
