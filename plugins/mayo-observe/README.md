# mayo-observe

**Version:** 0.3.20

Observability and approval policy for the Mayo agent on Hermes.
Three separate modules in one plugin, each with its own store and
failure path, each switchable without disabling the others:

- **Approval policy** — a small JSON policy decision point, enforced
  in `pre_tool_call`, with a redacted decision ledger and manual
  TTL grants.
- **Session search** — typed-filter search, read, and timeline over
  past sessions, plus a lessons store.
- **Audit log** — append-only, hash-chained audit events.

## Approval policy

- **Policy as data** (`policy.json`): decisions are separated from
  enforcement, OPA-style without an OPA server. Evaluated in
  `pre_tool_call`. The file is re-read when its mtime changes; a
  parse failure is fail-closed (block everything).
- **`ask` never reaches the built-in Hermes approval gate.** In
  one-shot (`-z`) mode that gate auto-approves: gateway admission
  marks the turn unattended, so the core approval check returns
  approved before it ever reads `approvals.single_query_mode`
  (default deny) or `fail_closed_when_no_human`. The plugin host
  cannot distinguish `-z` from an interactive session, so the engine
  never returns `approve`: an `ask` decision without a live manual
  grant is a `block`, and `deny` is blocked outright and cannot be
  granted. The trade-off is structural: in interactive sessions a
  human cannot approve through the gate card either — grants go
  through `grant_cli.py` (below). `post_approval_response` is still
  recorded as a fallback in case the core gate is fixed one day.
- **Tiers**: read → allow; local writes inside Mayo's work roots
  (the `mayo/` vault, the profile workspace, plugin-data) → allow;
  shell / send / purchase / delete / spin → ask (= block without a
  grant or a matching standing rule, below); `write_file`/`patch`
  outside the work roots → ask; unknown → deny (fail-closed). Tier
  auto-promotion is deliberately off: a pass count is not evidence
  the task was done right — standing rules are fixed scoped classes,
  not earned trust.
- **Argument-level gating**: a benign tool escalates by its
  arguments — `read_file` aimed at `.env`/keys/secrets rises to ask;
  writing or deleting a sensitive path is deny; recursive delete of
  root/home, filesystem formatting, raw device writes, fork bombs,
  and shutdown are deny; any shell delete verb
  (`rm`/`unlink`/`shred`/`delete`) is deny, not ask. Only arguments
  a tool actually uses are scanned (a per-tool known-args map,
  pinned by tests against the core tool schemas); unmapped tools are
  scanned in full, fail-closed.
- **Built-in memory writes are denied.** The vault is the only
  memory provider, so any non-read `memory` action — including a
  missing or unknown action — is denied with a structured
  `retry_tool` pointing at `memory_remember`, and the block message
  orders an immediate retry with the right tool instead of asking a
  human or giving up. Repeated non-memory calls after that deny are
  held by a loop guard until the retry happens.
- **Skill writes cannot carry attack content.** `skill_manage` with
  any content, and `patch`/`write_file` into a skill file, are
  denied when the content matches the skill-attack patterns, even
  with a live grant (deny is checked before grants). Deleting a
  managed `mayo-*` skill through the agent is denied. `grant_cli.py`
  prints a loud warning for skill-write grants, including by-hash
  grants where the target path cannot be inspected from the hash.
- **Smart auto-approve** (0.3.16): risk-tiered approval is the
  default, so routine work does not wait for a human. Read-only and
  safely reversible classes run on their own: the `read` /
  `write_local` base tiers, plus scoped **standing rules** declared
  in `policy.json` under `auto_approve.standing_rules` — read-only
  shell commands/pipelines (allowlisted commands, no substitution,
  redirection, network, or write flags), reads of the agent's own
  profile plugin/skill code and workspace, `/tmp` scratch writes,
  `cronjob_manage` list, and process status reads. Each rule is
  scoped (tool + argument pattern) and carries a `valid_until`
  expiry; an expired or malformed rule never matches. A rule only
  upgrades `ask` → `allow`: destructive, external-send, purchase,
  credential/policy changes, platform write actions, `execute_code`,
  and any non-read-only shell stay gated, unknown tools stay deny,
  and deny is never auto-approved. Every auto-approve is recorded
  in the decision ledger (`auto-approve[<rule-id>]` in the reason)
  and the audit log. Kill switch: `auto_approve.enabled=false`
  restores the exact previous behaviour. Pending grant requests
  expire automatically after `grant_request_ttl_seconds`
  (default 7 days; bookkeeping in mayo-executor, never a grant) and
  identical requests are de-duplicated instead of stacking.
- **Manual grants** (`grant_cli.py`, run by a human over SSH — not
  an agent tool, so the agent cannot self-grant): one grant is
  exactly one call (tool + SHA-256 of the canonical arguments) with
  a TTL (default 900s, max 86400s). A grant only opens an `ask`
  decision; `deny` stays deny. The only way for the agent to run
  `grant_cli.py` is through the shell tool, which is itself ask-tier
  and blocked without a grant.
- **Decision ledger** (`plugin-data/mayo-observe/mayo-observe.db`,
  plugin-owned SQLite, not `state.db`): append-only (triggers reject
  UPDATE/DELETE) with a SHA-256 hash chain. The honest claim is
  **tamper-evident, not tamper-proof** — an admin with direct SQLite
  access could in theory rewrite rows; `verify` names the first
  broken entry but does not prevent the rewrite. Redaction: tool
  name, argument names, and the argument hash only — never raw
  values or content. Every decision records the `plugin_version`,
  bound into the hash chain; older rows with an empty version still
  verify.
- **Oversight failure is fail-closed**: a broken policy or a failed
  ledger write blocks every tool call with a message naming the
  cause.
- **Kill switch**: `"enabled": false` in `policy.json` lets every
  call through (still recorded as `allow`, tier `disabled`). Session
  search and the audit log switch separately via the `modules` key
  (`session_search` / `audit_log`), and each guard switches
  individually via the `guards` key and `guard_cli.py` (human, over
  SSH — never through an agent tool). A disabled guard falls back to
  the tool's base tier and is always named in the ledger reason.
  `ask_means_block` is not switchable.
- **Registering other plugins' tools**: a tool missing from the
  `tools` table in `policy.json` is tier `unknown` = deny. Every new
  Mayo plugin must register its tools here before the agent uses
  them. `tool_describe` is tier read but restricted to 1–10 names
  already registered in the table. `tool_call` is the MCP batch
  bridge (tier `write_local`); the MCP server enforces its own
  blocks, rate limits, breaker, safe mode, and ledger for the inner
  tools.

Known remaining hole, stated plainly: `write_local` allow means the
agent can write to the `mayo/` vault, the profile workspace, and
plugin-data without a grant, and the standing rules add `/tmp`
scratch writes and read-only shell. That is Mayo's legitimate work
(notes, memory claims, executor state) — the boundary is the work
roots plus the declared standing scope, not "may write anything".
Mayo's own tools validate and audit their writes. Everything else —
non-read-only shell, sending, buying, spinning, deleting, and
writing outside the work roots and standing scope — needs a manual
grant for the exact call. A blocked write outside the roots names
the allowed roots, so the agent can retry inside them instead of
asking for a grant.

## Session search

The primary path is the built-in `session_search` tool plus the
`mayo-session-search` skill. This module is a thin layer over the
same FTS5 index in `state.db` for what a plugin cannot do from
inside:

1. **Typed filters** `in:` / `after:` / `before:` / `me:`, e.g.
   `observe_session_find(query="lesson schedule after:2d before:1d")`.
2. **Cross-profile reads** — read-only `state.db` of another profile,
   only when the user names that profile or resolves an
   `@session:<profile>/<id>` link.
3. **Session lessons** — `observe_session_lesson_save` / `list`:
   lessons the agent extracts are stored in
   `plugin-data/mayo-observe/mayo-observe-lessons.db`, separate from
   `state.db` so they survive core schema changes and the 90-day
   prune. A lesson is an agent note, not audit evidence (no hash
   chain); every lesson must link to its source `session_id`. The
   `topic` filter escapes LIKE wildcards, and a link check reports
   lessons whose session link is broken.

Delegation goes through the official plugin surface
(`ctx.dispatch_tool("session_search", ...)`), which needs no
`db`/`persistence` handle: the core acquires the DB itself. The
legacy direct-SQL path is kept fail-loud (schema validated on every
connection) for hosts without a dispatcher.

Safety / fail-soft: connections are `mode=ro` with
`PRAGMA query_only=ON`; `state.db` is never written. Kanban,
subagent, and tool sources are hidden, cron is demoted (parity with
the built-in tool). Any failure (locked DB, missing FTS, schema
change) returns JSON `success: false` and the turn continues — it
never raises and never blocks a turn. Content is truncated to 2000
characters per message (500 for the tool). Times are returned as UTC
plus WIB (UTC+7).

A `pre_llm_call` hook covers the case where the user asks about a
past conversation but the agent reaches for memory recall instead:
when the message carries a conversation verb plus a past marker (or
"what"), relevant session snippets are searched read-only and
injected into that turn with a directive to call
`observe_session_find` / `observe_session_read` before answering.
The trigger is deliberately narrow — present-tense discussion,
memory questions, and corrections do not fire it — the current
session is excluded, and any failure leaves the turn untouched. The
injection is logged append-only to
`plugin-data/mayo-observe/session-inject.log`; a failed log write
never blocks the turn.

| Tool | Purpose |
|---|---|
| `observe_session_find` | Search messages (FTS5, LIKE fallback) + typed filters |
| `observe_session_read` | Read one session / scroll around a message |
| `observe_session_timeline` | Most recent sessions (browse) |
| `observe_session_lesson_save` | Save a lesson from a session (write_local) |
| `observe_session_lesson_list` | List lessons (topic/session filter) |

## Audit log

Audit events live in a dedicated SQLite file
(`plugin-data/mayo-observe/mayo-observe-audit.db`) — file,
connection, and failure path separate from the decision ledger and
the lessons store. Append-only (triggers reject UPDATE/DELETE) with
a SHA-256 hash chain: tamper-evident, not tamper-proof. `verify`
names the first broken entry (`first_bad_id`); the audit log proves
the log was not altered, not that its contents were honest.

Redaction: tool name, argument names, argument hash, outcome, and a
short note (max 280 characters). Never raw values or content. Do
not write secrets in `note`.

The failure policy deliberately differs from the approval module: a
failed audit write or read is fail-soft (the tool returns
`success: false`, the turn continues). Oversight may stop a turn;
an audit log may not — a missing audit record must not become a
reason to block the agent's work.

External anchors close the total-wipe hole: `audit.py
write_anchor()` writes a JSON anchor plus a full JSONL export to
`plugin-data/mayo-observe/anchors/` (outside the DB file), and
`verify_against_anchor()` cross-verifies anchor hash, export chain,
and DB against the anchor, so wiping the DB together with its meta
is detected. Retention prune only runs against an anchor that
passes cross-verification and covers the rows being deleted, and
always leaves at least one row. If the watermark/digest is
regenerated from content when the DB opens (a legitimate migration
or a wiped meta), `verify()` still returns `ok: true` but adds
`backfilled: true` with a note — self-healing is never silent.

| Tool | Purpose |
|---|---|
| `observe_auditlog_append` | Record an event (write_local; fail-soft) |
| `observe_auditlog_query` | Search events (kind/tool/session/since); jsonl/csv export |
| `observe_auditlog_anchor_verify` | Cross-verify against the anchor (read-only) |

## What it does not do

- The agent **cannot approve its own requests**: there is no
  approve/grant/deny tool. The only grant path is a human running
  `grant_cli.py` over SSH.
- No model judge per ask (cost, latency, and context sent to a
  judge).
- No execution sandbox.
- No writes to Hermes `state.db`, `sessions/`, or `kanban.db`.

## Read-only tools

| Tool | Purpose |
|---|---|
| `observe_policy_list` | Show the active policy |
| `observe_policy_explain` | Dry-run a decision for one (tool, args) |
| `observe_audit_tail` | Latest N decisions (redacted); optional tool/decision/session/since filters |
| `observe_audit_verify` | Verify a hash chain; names the first broken entry (decisions by default, audit log on request) |
| `observe_grant_list` | Live grants + remaining TTL |
| `observe_guard_list` | On/off state of every guard |
| `observe_status` | One-call status: guards, grants, ledger, plugins |

Slash command: `/observe` (summary), `/observe tail [n]`,
`/observe verify`, `/observe grants`, `/observe policy <tool>`.

## Manual grants (`grant_cli.py`)

Run by a **human over SSH** on the host; it is not a Hermes tool
(not in `plugin.yaml` / `tools.py`), so the agent cannot call it.

```bash
# 1. The agent attempts an effectful action and is blocked; the block
#    message and ledger carry the call hash (or type the exact
#    arguments yourself).
# 2. Issue a grant (default TTL 900s, max 86400s):
python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py \
  grant --tool terminal --shell-command "printf 'x' > /tmp/f.txt"
python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py \
  grant --tool terminal --hash <sha256-64hex>   # by hash: check the transcript first
python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py \
  grant --tool react_to_message --args '{"message_id": "..."}' --ttl 300
# 3. Have the agent repeat the EXACT same call; it passes via the grant.
# 4. Inspect / revoke:
python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py list
python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/grant_cli.py revoke --tool terminal --hash <sha256>
```

Grant rules: a grant binds exactly one call (tool + argument hash) —
a call changed by one character does not pass. Expiry means blocked
again. `deny` decisions (delete verbs, built-in memory writes,
sensitive paths) are refused by `grant_cli.py` itself. A by-hash
grant cannot be verified from the hash alone, so the operator must
check the transcript for what the agent actually asked.

**Reloading the plugin:** the Hermes plugin host is long-lived —
copying files does not reload code. After deploying, run
`hermes -p mayo plugins disable mayo-observe && hermes -p mayo plugins enable mayo-observe`
(or restart the gateway), or verification will exercise the old
code.

## Files

- `plugin.yaml` — manifest
- `__init__.py` — `register(ctx)` only
- `policy.py` — pure policy decision point (no Hermes I/O)
- `policy.json` — policy data (the only file edited for tuning)
- `engine.py` — enforcement + grant recording
- `ledger.py` — SQLite decisions + grants + hash chain
- `search.py` — session search (dispatcher path + legacy SQL)
- `lessons.py` — session lessons store
- `session_inject.py` — past-conversation injection hook
- `audit.py` — audit log store, anchors, prune
- `status.py` — one-call status summary
- `toolcall_repair.py` — repair of malformed batch tool calls
- `tools.py` — read-only tools + `/observe` handler
- `grant_cli.py` — manual grants, human over SSH (not an agent tool)
- `guard_cli.py` — per-guard on/off, human over SSH
- `audit_cli.py` — audit anchors, cross-verify, prune (human over SSH)

State lives in the official plugin-data directory
(`plugin-data/mayo-observe/`), never in the plugin install
directory, which is deleted on plugin update/remove.

## Tests

Each file under `tests/` is self-contained (standard library only)
and runs directly:

```sh
python3 tests/test_observe.py
```

Coverage includes hash stability, tiers and argument gating, grant
TTL and hash binding (a grant for A does not open a modified B),
ask-means-block (the engine never returns approve), deny staying
deny with a grant, ledger and audit hash chains with `verify`
naming the altered row, redaction (no raw values in the DB),
fail-closed on a broken policy, and `grant_cli.py` end to end
(grant → pass, expiry → block, different hash → block, hard deny
refused).
