# Reliability, alerting, retention, and cost

What watches Mayo when nobody is probing it, what "done" means, how
long data lives, and what the work costs. Written Batch D
(2026-12-14) after a critique pass found silent failures (a stale
browser lock for 12.9 h, a crashed cron, a stale council
`fork_pending`, an audit verify permanently red from one historic
break) that only manual probing had ever caught.

## Health check (the alarm)

`scripts/mayo-health-check.py` is a read-only checker: it never
fixes, deletes, grants, or messages anyone by itself. Exit codes:
`0` ok, `1` warning/unknown, `2` critical. `--json` for machines.

Checks: installed plugin versions (the live registry surface), cron
jobs failed/overdue + ticker heartbeat, open tasks stale > 7 days /
blocked / grant requests pending > 3 days, council `fork_pending`
stale > 1 h (plus fork done/failed/skipped counts), memory audit
chain breaks split into **known historic** vs **new**, observe audit
events + anchor age, browser lock age (point `--browser-lock` /
`MAYO_BROWSER_LOCK` at the ambient-browser MCP lock file — the lock
lives in that server, not this repo; unconfigured reports `unknown`,
never silently ok), zero-byte `.db` debris, and token usage with
cost-unknown accounting.

Known historic audit breaks are annotated by the operator, e.g.
`--known-audit-breaks 12428` (or `MAYO_KNOWN_AUDIT_BREAKS`). A known
break alone is a documented warning; a **new** break is critical.
History is never rewritten to make verify green. For cron runs (no
script args), put operator settings in
`~/.hermes/profiles/mayo/health-check.json`:
`{"known_audit_breaks": [12428], "browser_lock": "...", "warn_input_tokens": 0, "exit_zero_on_warn": true}`
— CLI/env values win over the file. `exit_zero_on_warn` matters:
Hermes cron marks any nonzero exit as a failed job, so a standing
WARN must exit 0 (critical still exits 2) or every run reads as a
crash.

Install as a Hermes cron job (local delivery = report lands in cron
output only; nothing is sent to the user):

```sh
cp scripts/mayo-health-check.py ~/.hermes/profiles/mayo/scripts/
hermes -p mayo cron create "*/30 * * * *" --name mayo-health-check \
  --script mayo-health-check.py --no-agent --deliver local
```

Notification beyond cron output is an explicit operator choice:
`--notify-cmd CMD` pipes the one-line summary to CMD when status is
not ok. It is never set by default.

## "Done" is two different things

Every task status surface carries `completion_label`:

- `done_verified` — closed with an independent postcheck that
  re-read the artifact. Verified labels from before the postcheck
  gate landed (2026-12-12) were granted under a looser default-true
  gate; they keep their label and carry an annotation saying so.
  History is not rewritten.
- `done_reconciled` — closed **without** independent verification:
  the claim was recorded, not proven. Check the result yourself
  before relying on it. Neat prose with no artifact lands here, by
  design, and is labelled as such everywhere (status tool, complete
  result, health check counts).

Content correctness beyond the explicit objective is still not
judged by the mechanism: a fresh, substantive file whose contents
are wrong can be `done_verified`. That is a model-judgment limit,
stated plainly, not a label bug.

## Audit: what it proves and what it does not

Three hash-chained records exist: observe decisions + audit events
(with daily anchors and JSONL export), the executor ledger, and the
memory claim audit. Export rows carry `actor` and a derived
`approver` (`auto-approve:<rule-id>` for standing-rule allows,
`human` / `human-grant` for human grants, empty when the event was
not an approval). Derivation happens at read time from fields
already stored; the chain is untouched and no schema migration was
needed. Auto-approve rule ids are therefore visible in export.

Honest compliance limits (structural, parked — not fixed here):

- All chains and anchors live on the same host under the same unix
  user. Whoever has that access can rewrite DB and anchor together.
  There is no external/WORM anchoring or signing; adding one means
  choosing an external store and a key-management story — an owner
  decision, not a patch.
- Decisions store argument names + a hash, not argument values.
  Reconstructing exactly what was approved requires matching the
  hash against the transcript.
- `actor` is a session/profile, not a named human. There is no
  identity/RBAC system; `approver: human` means "a human ran the
  grant CLI on the host", not which human.
- One historic memory-audit break exists (seq 12428, writer race,
  mechanism since fixed with cross-process locking). `ok=false`
  forever is expected; the annotation above is how a new break is
  told apart from it.

## Open-task triage

`hermes mayo-executor triage` (dry-run by default) splits open tasks
into test-residue candidates (strong test marker + stale — the only
auto-archive class), stale open tasks (human decision), and open.
`--apply` requires `--backup-dir`, copies the DB first, and archives
candidates as abandoned/partial — never deletes, never labels done.
Measured 2026-12-14: 104 open, 71 untouched > 7 days, but only a
handful carry explicit test markers; the rest may be real work and
must not be bulk-deleted. Stale-but-real tasks are a human cleanup,
now with a report instead of a guess.

## Handoff and adoption

`mayo_task_handoff` now stores a structured packet (objective,
status, completion label, phases + evidence, artifacts, next steps,
pending grants, ledger tail) assembled by the mechanism; ack returns
the packet and moves ownership. Automatic task adoption stays
exact-prompt only: fuzzy near-duplicate matching measured 81–84%
false-merge and remains rejected. The deliberate path is
`mayo_task_adopt` by exact task id — another session's task needs
the same one-time confirmation token as other cross-session
mutations.

## Cost: unknown means unknown

Token usage is read from Hermes `session_model_usage`. When the
provider does not report cost, `cost_status` is `unknown` and the
health check says so — spend is **unknown, never zero**. On the
author's profile 2026-12-14: ~76 M input tokens recorded, cost
unknown on 1,321 of 1,528 usage rows, estimated cost 0.0 everywhere
because the free provider reports none.

- Warning cap: `--warn-input-tokens N` / `MAYO_WARN_INPUT_TOKENS`
  makes the health check warn above N input tokens. Warning only,
  never a surprise hard stop mid-task.
- Fallback: there is exactly one configured provider route. If the
  free provider changes terms or dies, Mayo stops until the operator
  repoints the profile's model config (`hermes -p <profile> config`)
  at another provider — no automatic failover exists, and inventing
  one without a second tested provider would be a false claim.
  Council forks likewise carry no token/cost fields: council cost
  is unknown (measured fork outcomes: see health check /
  `council_status`; 2026-12-14 ledger: 219 verdicts, fork done 54,
  failed 109, skipped 48, pending 0 — the deterministic verdict
  governs when a fork fails, and whether the fork earns its latency
  is an owner decision, not yet measured against real work).

## Retention

Policy, and the tool that enforces the safe part
(`scripts/mayo-retention.py`, dry-run by default):

- **Transcripts** (`state.db` messages/sessions): reported, never
  purged by Mayo tooling. That DB is Hermes-owned; retention there
  is an operator decision with a full profile backup.
- **Lessons**: archived + reviewed lessons older than `--days`
  (default 180) are purge candidates. Unreviewed lessons are never
  purged.
- **Claims**: deprecated/superseded claims older than `--days` are
  purge candidates for the SQLite index only. Vault Markdown files
  are the record and are never deleted by the retention tool;
  removing a claim for real goes through the memory tools so the
  audit chain records it.
- **Audit/ledger chains**: never purged here. Observe audit pruning
  has its own anchored path (`audit_cli.py prune`).
- `--apply` requires `--backup-dir` and copies each touched DB
  first. `--project TEXT` narrows to a topic/scope substring.

Vault permissions: `~/vault/mayo` was `775` (readable by other local
users) and is tightened to `700` by the operator; Syncthing and all
agents run as the same unix user, so sync is unaffected — but that
also means there is no OS-level isolation between agents, clients,
or personal vs company context. That isolation is structural
(separate users/hosts), parked as an owner decision.

## Parked structural items (owner decisions, not patches)

- Provider data retention / DPA: context goes to the configured
  model provider; no retention agreement, region pinning, or
  pre-send redaction exists in this repo. Choosing a provider with
  terms a company accepts is an owner/company decision.
- Single-host availability: one machine, no SLA, no failover, and
  no restore-test to a clean machine has been proven yet. Backups
  exist; a restore drill is the missing evidence.
- Model judgment ceiling: the free model's judgment is the measured
  bottleneck (form mistakes, recall precision ~0.80, proactive
  candidates 0/323 worth sending). A stronger model is a cost/owner
  decision.
- Multi-user/RBAC and the chat approve button: one profile, one
  unix user, approvals via host CLI. See README status.
