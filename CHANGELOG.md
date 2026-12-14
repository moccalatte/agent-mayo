# Changelog — Mayo plugin set

Per-plugin detail lives in each `plugins/mayo-*/CHANGELOG.md`; this
file is the set-level record: what changed for someone installing or
upgrading the whole set, and which Hermes version it was tested
against.

## v0.1.4 — concurrent-init lock fix (mayo-memory 0.3.33)

- Public CI proved concurrent Store() init on a fresh DB could die
  at `PRAGMA journal_mode=WAL` with "database is locked"
  (busy_timeout does not cover journal-mode transitions). Init now
  skips when already WAL and retries briefly on lock.

## v0.1.3 — format fix

- Ruff-format the PyYAML skip print (lint + repo gate green;
  the tag run then exposed the lock race fixed in v0.1.4).

## v0.1.2 — lint fix

- Ruff B904 in the new PyYAML skip path (`raise ... from None`).

## v0.1.1 — CI fix

- The first public CI run proved two test files hard-import PyYAML
  while the test job was stdlib-only. CI now installs pinned PyYAML
  so they really run; without it they skip, labelled, not as passes.

## v0.1.0 — first public release

- First public snapshot of the Mayo plugin set (seven plugins, ten
  skills), tested against Hermes v1.0.1. Development continues in a
  private repository; this repository receives mirrored snapshots
  when they are ready, so its history is release snapshots, not
  day-to-day commits.

## 2026-12-14 — English sweep

- Default text across plugins, skills, scripts, and hooks is now English (comments, docstrings, persona default, guidance, user-facing strings, errors). Runtime behaviour unchanged: replies still follow the user's language, Indonesian persona aliases and matching patterns kept. Plugin/skill patch versions bumped.

## Versioning scheme

- Each plugin carries its own `MAJOR.MINOR.PATCH` version in
  `plugin.yaml` (mirrored in code as `PLUGIN_VERSION` and in the
  plugin README; `scripts/repo_gate.py` enforces all three agreeing,
  plus the root README table).
- It is semver-*ish*, honestly: PATCH bumps for any shipped change
  (fix, format-only cleanup, manifest declaration), MINOR for new
  tools/hooks/behaviour, MAJOR reserved for breaking data or
  contract changes. Patch numbers are therefore also a build
  counter — `0.3.18` means "the eighteenth patch-level state of the
  0.3 line", not eighteen user-visible features. Read the plugin
  changelog, not the number, for significance.
- The set is tested together against one Hermes version (matrix
  below). Upgrade the set together unless an entry says a single
  plugin is safe alone. `mayo-executor` additionally enforces
  `mayo-observe >=0.3.0,<0.4.0` in its manifest.
- Skills carry their own versions in `SKILL.md`; a skill version
  bumps when its instructions change, not for test-only edits.
- `config_schema` is declared in every `plugin.yaml`; `{}` means the
  plugin deliberately reads no profile config (mayo-core,
  mayo-observe). `capabilities` is declared only where a host
  capability is actually used (mayo-council: `llm.session_fork`) —
  inventing capability names for the others would be a false claim.

## Compatibility matrix

| Mayo set (plugin versions) | Hermes | Python | Status |
|---|---|---|---|
| core 0.3.0 · executor 0.1.28 · memory 0.3.31 · routing 0.1.3 · council 0.2.5 · data 0.2.3 · observe 0.3.19 | v1.0.1 | 3.12 tested, 3.11 CI | current |
| core 0.2.10 · executor 0.1.26 · memory 0.3.30 · routing 0.1.2 · council 0.2.4 · data 0.2.2 · observe 0.3.17 | v1.0.1 | 3.12 | superseded 2026-12-14 |
| earlier sets | v1.0.1 (since 2026-12-11); 0.23.5 before | 3.12 | historical, see plugin changelogs |

Other Hermes versions are untested, not known-broken: run the
[upgrade checklist](docs/upgrading-hermes.md) (detector + tool diff)
before trusting an upgrade.

## 2026-12-14 — persona/character layer (D10)

Plugin bump: mayo-core 0.2.11→0.3.0. Tested against Hermes
v1.0.1.

- Default character ships active (calm right-hand executor,
  honest capabilities, follows the user's language/register),
  customizable in one `persona.yaml` at the profile root
  (copy `plugins/mayo-core/persona.example.yaml`, edit;
  applies from the next message, no restart). Empty/broken config
  falls back to the default with a warning. Persona is style,
  not permission: it cannot loosen the approval policy.

## 2026-12-14 — reliability/alerting/state pass (Batch D)

Plugin bumps: mayo-executor 0.1.27→0.1.28, mayo-observe
0.3.18→0.3.19, mayo-memory 0.3.30→0.3.31, mayo-council
0.2.4→0.2.5, mayo-routing 0.1.2→0.1.3; mayo-browser skill
0.1.23→0.1.24 (core, data unchanged). Tested against Hermes v1.0.1.

- New `scripts/mayo-health-check.py`: scheduled read-only alarm
  (cron, local delivery) for stale browser lock, failed/overdue
  cron, stale/blocked tasks, pending grants, stale council
  fork_pending, new vs known-historic audit breaks, zero-byte DB
  debris, plugin registry versions, token usage with cost-unknown
  accounting and an optional warning cap. Exit 0/1/2.
- New `scripts/mayo-retention.py`: retention report + purge,
  dry-run by default, `--apply` requires a backup dir; transcripts
  and vault files are never purged by it.
- "Done" is labelled everywhere: `done_verified` vs
  `done_reconciled`, historic looser-gate verified annotated.
- Structured handoff packet + `mayo_task_adopt` (explicit adoption
  by id; fuzzy auto-adoption stays rejected by measurement).
- Open-task triage CLI (dry-run default, archive only proven test
  residue, backup first).
- Block messages English + structured `[mayo-policy:ask|deny]` code
  + recovery path; audit export carries derived `approver`
  (including auto-approve rule id).
- Form routing keywords in English + Indonesian; mayo-browser skill
  trimmed 59,817→57,401 chars with a hard no-manual-form rule
  (verified receipt or say not submitted).
- Docs: `docs/reliability.md` (alerting, audit limits, retention,
  cost, parked structural items) and `docs/plugin-contracts.md`
  (cross-plugin contracts v1, duplication decisions, harness and
  coverage notes).

## 2026-12-14 — install/docs plug-and-play pass

Plugin bumps: mayo-core 0.2.10→0.2.11, mayo-executor 0.1.26→0.1.27,
mayo-data 0.2.2→0.2.3, mayo-observe 0.3.17→0.3.18 (memory, routing,
council unchanged).

- README rewritten human-first: what it is for, example
  conversation, cost and privacy up front, honest prerequisites
  (Hermes, profile, model/API key, Python, OS; Windows explicitly
  unsupported), step-by-step install with a real profile name,
  `mkdir -p`, PATH fix, enable order (observe before executor),
  verification commands with expected output, first chat.
- Required configuration documented: `tool_search` off (why + token
  cost), memory vault, cron jobs with exact `hermes cron create`
  commands, claim-guard shell-hook registration, and a
  skill-by-skill requirements table (browser/LinkedIn/Shopee/
  social-search need MCP servers + logged-in Chrome not in this
  repo).
- Approvals explained in human language: standing auto-approve
  rules, what stays gated, grant flow, kill switches.
- New: [docs/troubleshooting.md](docs/troubleshooting.md) (BLOCKED by
  policy, browser busy, task not found, audit `ok=false`, skill
  prerequisites, PATH), [docs/upgrading-hermes.md](docs/upgrading-hermes.md)
  (upgrade checklist), this changelog, and
  [CONTRIBUTING.md](CONTRIBUTING.md).
- mayo-observe: `policy.json` now maps `cronjob`/`process` legacy
  aliases (same tiers + read-only standing rules as canonical
  names) and `send_message` explicitly to the send tier (gated,
  never auto-approved) instead of leaving them unknown-deny.
- mayo-core/mayo-observe: `config_schema: {}` declared explicitly.
- New tooling: `scripts/policy_tool_diff.py` diffs a Hermes tool
  inventory against `policy.json` (unmapped tools with conservative
  suggested tiers, missing names, absent-by-design), with fixture
  tests. Test files 133→134.
- CI: per-job timeouts, Python 3.11+3.12 test matrix, failure
  output widened from tail-20 to a grouped tail-200, pre-commit
  pinned (4.3.0) and actually run for the repo-gate hook. Ruff
  debt cleared: 20 check errors and 8 unformatted files fixed
  mechanically (semantics unchanged, covered by existing tests).
  Note: CI green on GitHub is not claimed here — verify the run
  after pushing; the detector job remains explicitly not-a-pass
  in CI (no Hermes there).
- `repo_gate.py` extended: required docs exist and are linked from
  the root README; every plugin.yaml declares `config_schema`.

## Earlier

Set-level history before 2026-12-14 is recorded in the per-plugin
changelogs (each plugin's `CHANGELOG.md`, dated entries from
2026-12-14 onward; older entries are summarised by version).
Highlights: smart auto-approve standing rules (observe 0.3.16,
2026-12-14), profile-path parameterisation and vendored corpus
schema (data 0.2.2 / observe 0.3.17, 2026-12-14), first-chat
identity (core 0.2.10, 2026-12-14), Hermes v1.0.1 adoption
(2026-12-11).
