# Changelog — mayo-observe

Earlier development history is summarised here by version; detailed
internal build notes are not part of this public snapshot.

## 0.3.20 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.3.19 (2026-12-14)

- Block messages in English with a structured code
  (`[mayo-policy:ask]` / `[mayo-policy:deny]`) and a recovery path;
  ask messages name auto-approve standing rules and the grant path.
  Policy reason strings translated (security surface).
- `mayo_task_adopt` mapped write_local; policy now knows 148 tools.
- Audit query/export carries a derived `approver`
  (`auto-approve:<rule-id>`, `human`, `human-grant`, or empty) —
  read-time derivation, hash chain untouched, no migration.
- `observe_status` adds the live registry surface (policy tool
  count) and auto-approve standing-rule inventory with expiry.
- `make_handlers_fase3` renamed `make_handlers_dispatch` (alias kept).

## 0.3.18 (2026-12-14)

- `policy.json` maps three names explicitly that used to fall into
  unknown-deny: legacy aliases `cronjob` (spin) and `process`
  (shell), same tiers and same read-only standing rules as their
  canonical `cronjob_manage` / `process_manage`, and `send_message`
  (send tier: ask = block, never auto-approved) so a future core
  exposing it is gated from day one. Hermes v1.0.1 exposes no
  agent-callable `send_message` today.
- `plugin.yaml` declares `config_schema: {}` explicitly: switches
  live in `policy.json`, not profile config.
- Lint/format cleanup in policy.py safe-shell checks (semantics
  unchanged, covered by test_auto_approve).

## 0.3.17

- policy.json path roots use a {profile} placeholder
  (allowed_write_roots, workspace_exception, profile-code-read
  standing rule), substituted at load time with the active profile
  (explicit arg > MAYO_PROFILE/HERMES_PROFILE env > policy.json
  layout > legacy default mayo for a bare checkout). Installing into
  another profile scopes write/read roots to that profile; the mayo
  profile is byte-identical in effect. The safe-shell .hermes token
  check uses the same active profile.

## 0.3.16

- Smart auto-approve (owner mandate 2026-12-14): risk-tiered approval
  replaces manual-grant friction as the default. `policy.json` gains
  `auto_approve` with scoped standing rules (safe read-only shell,
  own profile plugin/skill/workspace reads, `/tmp` scratch writes,
  cronjob list, process status), each with `valid_until` expiry.
  Only `ask` can be upgraded; deny, unknown tools, destructive,
  external-send, and purchase tiers stay gated. Every auto-approve
  is recorded in the decisions ledger (`auto-approve[<rule-id>]`
  reason) and the audit log. Kill switch:
  `auto_approve.enabled=false` restores the previous behaviour.
  `observe_guard_list` now also reports the standing-rule inventory.
- Policy version 3 -> 4.

## 0.3.15

- Archived lesson status (`archived`, lessons schema v3):
  `mark_archived()` removes a lesson from lookup and the review
  queue without deleting the row — an exit for unreviewed success
  lessons other than marking them reviewed, which would activate
  injection.
- Lesson lookup is filtered in SQL (`reviewed=1, archived=0, limit
  50`) instead of taking the 50 newest rows of any kind, so older
  reviewed lessons are no longer crowded out by unreviewed ones.

## 0.3.14

- `observe_session_lesson_save`: the agent cannot declare
  `outcome='success'` itself — a self-declared success is
  downgraded to empty with a note in the tool result. Success
  lessons are born only from the executor's `complete()`, as
  unreviewed candidates.

## 0.3.13

- `observe_audit_filter` is merged into `observe_audit_tail`
  (optional `tool`/`decision`/`session_id`/`since` parameters;
  default limit unified at 20).
- `observe_auditlog_verify` is merged into `observe_audit_verify`
  (`target` enum `decisions|auditlog`, default `decisions`).
- `observe_auditlog_export` is merged into
  `observe_auditlog_query` (`format` enum `inline|jsonl|csv`,
  default `inline`; filters apply to exports; limits 50 inline /
  200 for jsonl-csv, max 200). `args_hash` is dropped from
  exports, matching inline output.
- Policy pins added for `data_status` (write_local) and
  `routing_status` (read).

## 0.3.12

- The built-in memory write deny is widened: every `memory` call
  whose action is not a read (`recall`/`search`/`list`/`get`) is
  denied with the same reason and `retry_tool`, including unknown
  actions and calls with no action, which previously slipped
  through. Reads stay allowed; turning the guard off restores the
  prior behaviour per call shape.
- Folded in from unreleased fixes shipped without a version bump:
  - Overwrite-skeleton guard: `pre_tool_call` hard-denies a
    `write_file` that would replace a substantial existing file
    (at least 1000 bytes and 10 detail lines) with a skeleton
    (under 75% of the old size and either fewer detail lines or
    placeholder markers). Fail-open when the file is missing or
    unreadable; a grant cannot open it; it is a toggleable guard,
    default on, and the policy kill-switch disables it too. The
    guard covers all write paths: `write_file`/`patch` entries
    inside a batched `tool_call` are checked one by one, and a
    `patch` replacing the entire file content with a skeleton is
    denied, while small surgical patches pass. The blob form of
    patch arguments is not computed (fail-open, known residual).
  - Grant wording: the `observe_grant_list` note now states that a
    manual grant is already given and active — repeating the exact
    call is allowed, with no activation step — and the blocked
    message says this call has no live grant and points to
    `observe_grant_list`, so one expired grant is not generalised
    to other live grants.

## 0.3.11

- Remember loop: after a built-in memory write deny, other tools
  are held until `memory_remember` is called, since deny text
  alone did not break the habit. The episode is derived from the
  decisions ledger (durable across restarts), and the block
  message echoes the rejected content (capped at 400 characters).
  Escapes: `memory_remember`, `tool_describe`, `tool_search`, and
  a batched `tool_call` containing `memory_remember`. At most 5
  loop blocks per episode, then it releases; fail-open without a
  session id; the policy kill-switch is respected. Honest limit:
  answering without any tool call cannot be held by a hook.

## 0.3.10

- First-call `tool_describe` deny now persists until another tool
  call has been decided — the deny itself no longer opens the next
  describe. The deny text says retrying is also refused, and the
  first-call rule moved to the first sentence of the anchor.
  `tool_search` always remains available as the opener, so there
  is no deadlock.
- The built-in memory write deny orders an immediate retry with
  `memory_remember` and drops the generic ask-a-human suffix that
  led the agent to give up; other denies are unchanged.
- Grant hashes never enter agent-visible output: block messages
  and the audit/grant tools (`observe_policy_explain`,
  `observe_grant_list`, audit tail/filter, auditlog query) no
  longer carry the grant hash or operator command. The hash stays
  in the ledger/audit database; audit chain hashes (integrity
  proof, not a grant handle) are still shown shortened.

## 0.3.9

- `tool_describe` as the first tool call of a session is denied,
  with a reason directing the agent to `tool_search` or a direct
  call first. One-shot per session: the recorded deny opened the
  next describe (tightened in 0.3.10). An empty session id skips
  the gate (fail-open, not a security boundary). The anchor states
  the rule up front.
- Policy pin for the executor's `mayo_grant_resolve` tool
  (`write_local`, known args `{request_id, outcome}`), closing a
  silent fail-closed gap for the unregistered tool.

## 0.3.8

- `tool_describe` is allowed in limited form: read tier plus a
  registered-name gate — allowed only when `names` holds 1–10
  tools already registered in policy; unknown names, no `names`,
  or more than 10 stay denied fail-closed with a reason pointing
  to `tool_search`. The anchor gains one tool-discovery sentence.
  Unknown-tool deny stays on for everything else.

## 0.3.7

- New core tools `core_sync`, `core_resume`, and `core_proactive`
  registered as `write_local`, closing fail-closed blocks on them.
  No other enforcement change.

## 0.3.6

- Missing tool registrations closed after a full audit of MCP and
  plugin tools against both policy maps: social-search MCP tools
  (read), `core_phase`/`core_task` (`write_local`) and
  `core_status` (read), profile-scrape plan/store (`write_local`)
  and next/status (read), and `social_status` (read), plus three
  argument mappings handlers already used
  (`mayo_task_abandon` `confirm_token`, `memory_adopt`
  `resolve`/`reason`, `memory_review` `resolve`). Unknown tools
  still deny fail-closed.

## 0.3.5

- `browser_cdp_click` registered (`write_local` with its argument
  map), closing its fail-closed block. An audit of the browser
  MCP tools also registers `browser_login_status` (read) and the
  missing `confirm_not_posted` / `field_hint` arguments of
  `browser_type` and `browser_human_type`. The audit table is
  pinned in tests, so a new MCP tool fails tests deliberately
  until registered instead of failing closed silently.

## 0.3.4

- Argument map for `mining_store` gains `verdicts` and
  `council_gate`. No other enforcement change.

## 0.3.3

- Corpus tools registered: `corpus_import_batch` (`write_local`)
  and `corpus_stats` (read), with argument maps, so the agent can
  verify the corpus itself. No other enforcement change.

## 0.3.2

- Council tools registered: `council_review` (`write_local`),
  `council_verdict` and `council_status` (read), with argument
  maps. No other enforcement change.

## 0.3.1

- New read-only `observe_status` tool: one snapshot of plugin,
  policy, guards, ledger, audit, anchor, hooks, and plugin list.
  No enforcement change.

## 0.3.0

- Per-guard on/off: a `guards` key in policy controls six guards
  (`unknown_tool_deny`, `skill_attack_g_p1`,
  `memory_write_deny`, `destructive_shell`, `sensitive_path`,
  `write_scope`); a missing key means on. The switch is
  human-only via the guard CLI with mandatory `--confirm` — no
  agent tool can change it. A disabled guard falls through to the
  tool's base tier (except `memory_write_deny`) and is noted in
  the ledger reason. Ask-means-block is always on and not a
  toggleable guard. New read-only `observe_guard_list` tool;
  mining tools registered `write_local`.

## 0.2.9

- Lessons schema v2: `outcome` (success/failure) and `reviewed`
  columns — success lessons wait for review, failure lessons are
  automatic — plus `mark_reviewed()`, outcome/reviewed list
  filters, audit CLI `lessons` subcommands, and optional
  `outcome`/`reviewed` on the lesson save/list tools.

## 0.2.8

- `write_anchor` reads the version from `plugin.yaml`, fixing
  anchor writes that failed through an import cycle.

## 0.2.7

- Relative write paths are resolved against the process working
  directory and must land under an allowed root (previously a
  relative path was allowed blindly and could write outside every
  root). `memory_review` registered as `write_local`. Session
  search gains a title fallback when content search finds nothing.

## 0.2.6

- The grant CLI's hard warning also appears for by-hash
  `patch`/`write_file` grants, which previously passed silently.

## 0.2.5

- External audit anchor: `write_anchor()` (JSON anchor plus JSONL
  export, anchor chain), `verify_against_anchor()` (a total wipe
  including metadata is detected), anchored prune retention that
  keeps verification intact, a read-only
  `observe_auditlog_anchor_verify` tool, and an audit CLI for
  humans.
- Attack content on skill-write paths is denied even with a
  grant, and the agent may not delete managed `mayo-*` skills.
- The known-args map covers 36 core tools with verified schemas;
  11 tools without a static schema stay fail-closed, pinned in
  tests. Lessons gain LIKE-escaping on the topic filter and
  `check_links()` for stale session links.

## 0.2.4

- Audit anti-wipe watermark (genesis plus `event_count` in meta;
  verification fails if the table is empty or shrunk), grants
  included in ledger verification via `grants_digest` (a forged
  grant fails), important decisions (deny, grant, grant used)
  auto-appended to the audit log, and a decisions watermark in
  the ledger.
- Text normalisation (ID-suffix handling and language bridging)
  unified into a shared module with mayo-memory. Session search
  directive: when two conflicting versions exist, state both with
  dates and the uncertainty instead of answering one as certain.
- Policy scans only the arguments a tool actually uses (known-args
  map), so a stray `path` argument on a read tool no longer
  triggers a sensitive-path block. Every ledger/audit row records
  the plugin version, bound into the hash chain, compatible with
  older chains.

## 0.2.3

- Token-strip fix (whole-token stripping after tokenisation, not
  raw-string regex), session-search ID-suffix normalisation, FTS
  OR groups, newest session first, a date directive for relative
  time words, and English search triggers.

## 0.2.2

- The block message for writes outside the allowed working roots
  names the roots that are allowed.

## 0.2.1

- `pre_llm_call` injects relevant past-session snippets when the
  user asks about earlier conversations, with a system-prompt
  routing anchor; fail-soft, no session-store writes.

## 0.2.0

- Approval policy for the agent: a small JSON policy decision
  point, `pre_tool_call` enforcement, a redacted ledger, and
  TTL-bound grants. An ask is never forwarded to the built-in
  approval gate — ask without a manual grant blocks immediately,
  and manual grants are issued via the grant CLI. Companion
  modules, independently toggleable: session search over the
  session store plus a lesson store, and an append-only,
  hash-chained audit log.
