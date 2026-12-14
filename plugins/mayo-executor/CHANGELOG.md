# Changelog — mayo-executor

Earlier development history is summarised here by version; detailed
internal build notes are not part of this public snapshot.

## 0.1.29 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.1.28 (2026-12-14)

- Completion labels on every status surface: `done_verified` vs
  `done_reconciled` (closed without independent verification), with
  pre-2026-12-12 verified labels annotated as looser-gate era.
  History not rewritten.
- Structured handoff packet (state, phases, artifacts, next steps,
  pending grants) stored with the handoff; ack returns it.
- New tool `mayo_task_adopt`: explicit manual adoption by task id
  (cross-session needs the one-time confirmation token). Fuzzy
  auto-adoption stays rejected by measurement.
- Open-task triage: `hermes mayo-executor triage` (dry-run default;
  `--apply` needs `--backup-dir`, archives only proven test residue).
- Ask/deny discrimination reads the structured `[mayo-policy:ask]`
  code first (legacy text fallback); grant-recording failures are
  logged instead of swallowed. Main error strings in English with
  recovery paths.

## 0.1.27 (2026-12-14)

- Format cleanup only (ruff) in store.py grant-request expiry.
  No behaviour change.

## 0.1.26

- Grant-request hygiene (smart auto-approve companion): pending
  grant requests expire automatically after
  `grant_request.ttl_seconds` (default 7 days, 0 disables; expiry is
  bookkeeping only and never grants the call), identical pending
  requests are de-duplicated at record time, and
  `dedupe_pending_grant_requests()` closes pre-existing duplicates
  keeping the oldest. Expiry runs lazily on queue reads.

## 0.1.25

- Browser mechanism receipts now count as postcheck artifacts: a bare
  receipt filename quoted in a checkpoint or completion resolves
  against the browser-tools receipts directory, not only the
  workspace. The receipt must pass its own verdict (form submitted
  with all readbacks matching, or click checks passed); failed or
  stale receipts do not count as artifacts. Autostart guidance tells
  the agent to quote the receipt path for browser actions.

## 0.1.24

- Independent postcheck: `verified_completion` is now granted only
  when the mechanism re-reads real state — a strong gate passes
  (evidence file, or a non-trivial CHECK re-run by the arbiter), or
  an artifact quoted in checkpoint/completion evidence is re-read
  fresh, is substantive, and is not a copy of another task's work.
  A prose-only checkpoint closes as `reconciled_completion`
  (recorded done, not verified) with a downgrade ledger entry,
  whoever calls `complete()`. Reconciliation backed by a real
  artifact upgrades to verified.
- `complete()` rejects evidence citing local paths that do not exist
  on disk (previously a warning), except in a deletion context.
- A write-intent objective naming an absolute, tilde, or vault
  target file derives its own `evidence exists:` gate. A baseline
  hash and mtime of a pre-existing file are sealed into the
  contract, so an unchanged file (touch only) is rejected.
- Success lessons are recorded only from `verified_completion`;
  reconciled completions record none.
- A completion or past-artifact claim with no active task and no
  session tool evidence gets a CONTINUE from `pre_verify` (dated
  history and honest negations are exempt). Sentence-initial
  done-claims are recognised as completion claims.

## 0.1.23

- Dedup adoption: the exact same objective re-issued in a new
  session adopts the predecessor's open task instead of creating a
  duplicate — ownership moves, the old goal is paused, and the
  transfer is ledgered. A caller whose own task already contains
  work does not adopt. Objective matching is whitespace-normalised.
- Reconciled completion: a completion claim in the final answer,
  with gates passing, all phases done, a checkpoint carrying
  evidence, no pending grant, and no wait on the user, closes the
  task deterministically as `reconciled_completion` even if the
  agent forgot to call the completion tool.
- Unreviewed success-lesson candidates are no longer looked up
  before independent review.
- Fenced browser results are unwrapped before JSON parsing in
  `post_tool_call`, so failed calls are no longer recorded as ok
  evidence.

## 0.1.22

- `mayo_task_resume` is merged into
  `mayo_task_pause(action=pause|resume)`; `action` is required with
  no default, `reason` is required for pause, and `note` applies
  only to resume. The human CLI `pause`/`resume` commands are
  unchanged. Tool count 14 → 13.
- Folded in from unreleased fixes shipped without a version bump:
  `mayo_gates_check` no longer trusts `params.session_id` — caller
  identity comes only from harness kwargs, and params are never
  used as agent identity (no kwargs means operator). New
  `missing_task_files` helper plus CLI `check-files`: a read-only
  sweep of non-terminal tasks reporting gates/evidence paths that
  no longer exist on disk, for use before cleanup.

## 0.1.21

- A successful `core_resume` transfers ownership of the source
  session's latest active task to the calling session, executed by
  the harness hook rather than by an agent call or a token. Guards:
  caller differs from source, the source task is
  active/paused/blocked, and the caller has no task containing real
  work — an empty autostart stub is retired inline as abandoned
  (superseded by adoption), while a caller task with checkpoints
  blocks adoption. The transfer is idempotent, every skip is
  ledgered, the source goal is paused, an adopted paused task gets
  a fresh goal on the caller, and grants do not transfer. Ledger
  transfer records carry full session ids.
- `complete()` marks done every driver goal of the task (derived
  from the ledger: previous owners and sessions given a goal for
  it), not only the caller's goal.
- Guidance: after a resume, check task status and continue the
  adopted task instead of starting a new one.

## 0.1.20

- Cross-session dedup-by-objective no longer resumes another
  session's task: an identical prompt in a new session creates a
  new task owned by the caller, and the skip is ledgered as
  `dedup_foreign_skipped`. Same-session dedup, explicit
  `request_id` dedup, and the ownership gate are unchanged.
- The evidence-path warning fires only when the candidate looks
  like a local filesystem path and is not a URL or a short bare
  segment; when in doubt, no warning.

## 0.1.19

- `task_id` is optional in `mayo_task_checkpoint`: the checkpoint
  attaches to the caller's active task, or auto-creates a new task
  owned by the caller (unique explicit `request_id`, so it never
  attaches to another session's task) and returns its id with
  `created:true`.
- `mayo_gates_check` (tool and CLI) refuses tasks owned by another
  session.
- Checkpoint evidence citing a nonexistent absolute path carries a
  warning, not a rejection.

## 0.1.18

- Waiting-for-user exemption broadened: in the standalone
  goal-machine path, when the session is waiting for the user, all
  completion gates are skipped and recorded as one explicit PASS
  entry (file gates, evidence freshness/content, seal check, and
  the synthetic rules). `complete()` and `mayo_gates_check` stay
  fully strict; the judge still arbitrates, so skipped gates lead
  to BLOCKED and a paused goal, not done.
- Guidance for waiting mid-task: record a checkpoint with evidence
  before returning to IDLE — checkpointing after IDLE re-attaches
  COLLECT and cancels the wait.

## 0.1.17

- `evaluate_task_gates(waiting_for_user=...)`: while waiting, the
  two synthetic completion rules (deferred work, declared phase)
  are not evaluated and are recorded as one explicit PASS; all
  other gates stay in full. The standalone `gates_check.py` derives
  waiting state from core state, fail-open. `complete()`,
  `mayo_gates_check`, and receipt gates remain strict.

## 0.1.16

- The `mayo_gates_check` and `mayo_task_checkpoint` descriptions
  carry short JSON parameter examples, placed early in the
  checkpoint description so they are visible in `tool_search`
  results.

## 0.1.15

- Two new gate rules in `evaluate_task_gates()`, the single arbiter
  behind `mayo_gates_check`, `complete()`, receipt gates, summary
  check, and the CLI: (1) deferred work explicitly named in the
  objective ("ask/wait … before <work>") must be covered in the
  task's own records — unnamed deferrals and waiting outside the
  task's scope are not checked; (2) a declared phase row with a
  non-done status refuses completion, except an untouched
  `pending` row without evidence.

## 0.1.14

- Grant hashes never enter agent-visible payloads; they are
  replaced by opaque `req-N` references. The hash is computed
  server-side from the exact call arguments, and `post_tool_call`
  no longer extracts it from block text. Plain grant messages no
  longer return operator text or hash fragments — operator text is
  CLI-only. `mayo_grant_request` takes the blocked call's `args`
  instead of `args_hash` and returns neither hash nor operator
  text. `mayo_task_status` pending rows carry `request_ref` only,
  and the ledger tail and whole result are scrubbed recursively,
  so a hash pasted into a checkpoint is also replaced.
  `complete()` refusals name the tool as `tool (req-N)`, and
  grant-stall and loop-break messages are hash-free. The hash
  remains on operator-only surfaces: the database, `grants
  --summary`/`show`, and `grant-resolve`.

## 0.1.13

- `complete()` refuses while the task has pending grant requests
  (error, hint, and a `complete_refused` ledger entry), so a result
  that depends on ungranted permission cannot be marked done.
- Plain-language grant explanations for non-technical users — what
  is being asked, why, the risk, and how to approve or decline —
  with operator commands kept separate. `mayo_task_status` carries
  `pending_grants` plus the explanation, grant-stall context
  includes the plain text and status rules, and the first resume
  turn reminds the agent if the task still waits on permission.
- New `mayo_grant_resolve`: the agent may only close a request as
  `not_needed`; `granted`/`denied` from the agent are refused (no
  self-grant).
- A successful `post_tool_call` for the exact call that was
  previously blocked closes its grant request automatically.
- `abandon()` closes all pending grant requests of the task; a
  user declining permission closes honestly as a controlled stop,
  not a completion.

## 0.1.12

- Ownership gate on all mutating tools (checkpoint, complete,
  pause, resume, grant_request, handoff): another session's task is
  refused except via a one-time operator confirm token (10-minute
  TTL, bound to the task) plus `confirm_other_session=true`. A
  valid token transfers ownership to the caller and pauses the old
  session's goal, so there is one driver. `grant_request` and
  `handoff` are refuse-only. Refusals are ledgered. The local
  operator/CLI without a session is still allowed; an unknown
  agent session counts as cross-session.
- The "stored sleep" hook that suggested resuming globally open
  tasks is removed. `mayo_task_status` without a `task_id` shows
  only the caller's tasks (the operator CLI still sees all).
- A cross-session dedup attach is now ledgered (`dedup_resumed`).
- `handoff_ack` pauses the old session's goal after ownership
  moves.

## 0.1.11

- CLI `grant-resolve --id N --decision granted|denied|stale` closes
  grant-request bookkeeping with a `grant_resolved` ledger entry
  and prints the correct grant command when the row carries a hash
  (it records the decision; it does not itself grant).
- CLI `grants` always prints `total_pending`, and gains `--summary`
  (totals by status/tool, oldest/newest) and `--oldest`.
- `post_tool_call` records a grant request only when the block
  message carries a grant hash (ask-tier blocks); deny,
  fail-closed, and breaker blocks are not recorded as requests but
  still count toward the loop breaker.

## 0.1.10

- No separate behaviour change recorded; the description in effect
  at this version is split into 0.1.7–0.1.9 below.

## 0.1.9

- Workspace location comes from config `workspace.path` (the
  `MAYO_WORKSPACE` env var is a deprecated fallback); the
  dependency on mayo-observe is declared explicitly; the goal
  backend import is a documented exception guarded by a
  breakage-detector test.

## 0.1.8

- Runaway loop-break: blocked calls are counted session-wide (no
  task needed) — identical blocks trip after 3, a tool trips after
  10, session budget 50 — with a hard-stop injection and
  `pre_tool_call` block; a block is no longer recorded as ok
  evidence.
- Auto-start: vague instructions deterministically start a task via
  the hook instead of relying on the model to call the start tool.
- Grant stall: blocked ask-tier calls are recorded as grant
  requests (ledger, table, tool, and CLI) with a
  do-not-wait-silently injection.
- Date grounding: today's local date is grounded in task turns and
  date-relevant answers; `pre_verify` CONTINUEs once on a dateless
  date-relevant answer and `post_llm_call` audits it.
- File-laundering closed: evidence uses a canonical content hash
  (whitespace folded), so prose and the same prose in a file hash
  alike and copies are caught.
- Semantic evidence scoring: an aspect checklist derived from the
  objective becomes a sealed `evidence covers:` gate, so a
  price-only file no longer passes a comparison that promised
  price, taste, and distance.

## 0.1.7

- Relative gate paths are evaluated from the profile workspace, not
  the process working directory, across `mayo_gates_check`,
  `complete()`, receipt gates, and the standalone checker; the
  goal-machine gate command carries `--cwd`. Absolute paths are
  unchanged.
- Prose evidence is hashed into the evidence registry, and an
  identical prose copy across tasks is refused at checkpoint
  (short generic tokens and URLs exempt).
- The mayo-executor skill moved to the profile-level `skills/`
  directory so `skill_view('mayo-executor')` finds it.
