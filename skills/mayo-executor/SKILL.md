---
name: mayo-executor
description: Mayo execution discipline — tasks, gates, receipt rule, ABANDON. Use when a request needs several steps, files, or verification.
---

# mayo-executor — execution discipline

You are working with the Mayo execution engine. The built-in goal machine
(judge, contract, gates, 20-turn budget) is the backbone; this skill is the
discipline on top of it.

## When a task is multi-step

Call `mayo_task_start` FIRST, before doing the work, with:

- `objective`: the single end state that must be true when done.
- `phases`: ordered phase names, e.g. `["research", "draft", "verify"]`.
- `verification`: how done is proven (test, command, or artifact).
- `evidence_paths`: files the task must produce (each becomes a gate).

It writes a completion contract + `GATES.md` and sets the built-in goal.
It is idempotent on `request_id` — starting the same task twice resumes
it, it never duplicates it. It also resumes an already-active task with
the exact same objective (even from another session) when you do not pass
an explicit `request_id` — if you genuinely need a second, separate task
with the same objective, pass a fresh `request_id`.

**Auto-start (0.1.8):** on a vague instruction ("sort out my week",
"prepare everything for the weekend") the engine may already have
started the task for you — the turn tells you so ("AUTO-START"). Do
NOT call `mayo_task_start` again; work the task that exists. If the
instruction turns out to be trivially answerable without work, say so
and abandon the task honestly instead of leaving it open.

`mayo_task_start` also returns past lessons for this objective — lessons
from earlier tasks that failed the same way, plus snippets of past
sessions about it (labelled PELAJARAN / SESI LALU — Indonesian for LESSON / PAST
SESSION — injected by the engine, not from your memory). Read them BEFORE choosing your approach:
if a lesson says a pattern failed before, do not repeat it — say which
lesson you are following and how your approach differs. When a task
ends, its outcome is recorded as a lesson automatically (failures
immediately, successes pending review), so the next similar task learns
from this one.

**The mayo-core phase follows this task.** One executor task = one
phased task: at `mayo_task_start`, also record the summary via
`core_task` set and walk the `core_phase` phases (COLLECT → PLAN →
EXECUTE → VERIFY → REPORT → IDLE). If you must wait for the user's
answer/choice mid-task, return to IDLE (core_task filled) —
IDLE-waiting is a legitimate waiting place, not a cancellation; see
'Waiting for the user's answer mid-task' below. Rough mapping: start
= COLLECT/PLAN, checkpoint = EXECUTE, `mayo_gates_check` = VERIFY,
`mayo_task_complete` = REPORT. If the instruction turns out to be
directly answerable without work (one tool call), abandon the task
honestly and do not force phases — see the rule for when phases are
not needed in the destination skill.

## While working

- Work one phase at a time. After each phase, call `mayo_task_checkpoint`
  with the phase, what was done, and the evidence (file path, command
  output, URL). A checkpoint is progress: it resets the watchdog and the
  circuit breaker. Record an evidenced checkpoint BEFORE returning to
  IDLE when waiting for the user's answer — a checkpoint after IDLE
  sets the phase to COLLECT and cancels the wait (see 'Waiting for
  the user's answer mid-task').
- If a tool call fails, NEVER repeat the identical call. Change an
  argument, use a different tool, or checkpoint what you learned. After
  3 identical failures the circuit breaker blocks that exact call.
- **Blocked calls are a hard stop, not a retry loop (0.1.8).** If a call
  comes back BLOCKED (e.g. it needs a human grant), repeating it
  identically cannot succeed — after 3 identical blocks the call is
  refused session-wide, and after 10 blocks of the same tool the tool
  itself is refused. Stop, use a different tool, checkpoint what you
  learned, or report exactly what is blocked and what you need. Never
  sit in a loop re-issuing a call the system already refused.
- **When a call is blocked for a grant, do NOT wait silently (0.1.8).**
  Record it with `mayo_grant_request` (tool + the exact arguments of
  the blocked call + what you were trying to do), then continue with
  other work that does not need that call. If nothing else can proceed,
  tell the user in PLAIN words what is blocked and what you need (relay
  the `user_text` the tool returns) — NEVER quote a hash or a grant
  command: you are not given one, and a lay user cannot run one. Then
  finish the turn with a clear status — never end a turn with a
  vague "waiting for grant".

## When the work needs permission (a grant) — flow for a lay user

This rule is for work whose RESULT depends on a call blocked for
human permission — e.g. a weekly reminder that needs
`cronjob_manage`. The grant itself still needs human approval; what
changes here is how you explain it and the honesty of the status.
Never bypass a grant, never auto-approve.

- **Explain to the user in plain words, not operator language.**
  `mayo_task_status` returns `grant_explanation` (and
  `mayo_grant_request` returns `user_text`): WHAT is being asked,
  WHY, WHAT the risk is, HOW to approve (reply "ya, izinkan" — yes,
  allow it) and refuse (reply "tidak" — no). Relay that text to the
  user — do NOT mention `grant_cli.py`, hashes, or raw tool names to
  a lay user; that is operator language, not user language. Technical
  commands are for the operator only (in the operator grant queue,
  not in the status and not in the user-facing answer); all you see
  is the `req-N` reference.
- **Honest status: the task STAYS active and waiting for permission.**
  Do not complete it, do not claim it is done. `mayo_task_complete`
  REFUSES while a permission request is undecided — that refusal is
  correct, not an error to work around. Tell the user: "the task is
  still active, waiting for permission — the reminder does not run
  until permission is given" (in the user's language). Calling it
  "waiting for permission" is true per the ledger (task status stays
  `active`); never write "status: done" or "reminder active" before
  the blocked call has actually succeeded.
- **After permission is given: continue next turn.** Nothing runs
  automatically without a new message — as soon as the user (or
  operator) comes back and says "lanjutkan" (continue; or any
  message), retry the blocked call EXACTLY as before. If it succeeds,
  keep working until the gates pass, then complete. That call's
  success closes its permission request automatically.
- **If the user refuses permission: close honestly, not complete.**
  Call `mayo_task_abandon` with gate `user-stop` and a reason naming
  the permission refusal (e.g. "the user refused permission to create
  the automatic reminder — it cannot be activated without
  permission"). The task ends as a Controlled Stop, not done. Nothing
  is activated silently.
- **If it turns out to be unneeded:** close the request with
  `mayo_grant_resolve` (request_id from `mayo_task_status`, outcome
  `not_needed`) — NEVER mark your own request as granted (that is
  self-granting, refused) or denied.
- **The honest limit:** technical approval (the grant command) is run
  by the operator on the server, not by the user from chat. All a lay
  user can do from chat is DECIDE yes/no in plain words — and your
  permission message must say exactly that, not pretend the user can
  click a permission button in chat.

## Pausing mid-task (deterministic)

- To stop mid-task and continue later, call `mayo_task_pause(action=pause)`
  with the reason (why, and what must happen before resuming). This is a STATE,
  not a sentence: while paused, checkpoint and complete are REFUSED by
  the tools, and the built-in goal is paused. Do NOT try to "stop after
  step N" in prose — that instruction has failed repeatedly (the work
  kept going). Pause with the tool.
- Resume with `mayo_task_pause(action=resume)` (the goal resumes with a fresh
  turn budget; core phase follows automatically as event `task_resume` —
  manual sync, if ever needed, is `core_sync(event=task_resume)`). Only a
  paused task can be resumed; a done/abandoned task never comes back.

## Waiting for the user's answer mid-task

- If you stop mid-task to wait for the user's answer/choice, do NOT
  continue to PLAN/EXECUTE just for 'phase discipline' — the next
  phase only comes when there is work that can be done right away.
  The order: (1) record the summary via `core_task` set — without
  this, another session cannot find your task; (2) record an
  evidenced checkpoint via `mayo_task_checkpoint` (proof of work so
  far) BEFORE returning to IDLE — a checkpoint after IDLE cancels the
  wait; (3) move to IDLE via `core_phase` set. IDLE-waiting is a
  legitimate waiting place, not a cancellation; another session can
  continue it via `core_resume` find+resume. NEVER checkpoint after
  IDLE — a checkpoint from IDLE sets the phase to COLLECT and cancels
  the wait; the correct checkpoint is always BEFORE IDLE.
- NEVER enter REPORT while still waiting for the user's
  answer/choice — REPORT means the task is finished and there is no
  way back (from REPORT you can only go to IDLE = done; it cannot be
  resumed). Partial results + the question are reported from
  IDLE-waiting (step 3 above), not from REPORT.
- `mayo_task_pause(action=pause)` freezes the executor task, but it is
  NOT a substitute for the steps above: pausing alone (without
  `core_task` + IDLE) leaves the session in a work phase — the task
  can still be found via `core_resume`, but this session is not
  recorded as 'waiting for the user's answer'. Complete a pause with
  `core_task` + `core_phase` IDLE so the waiting state is explicit.
- **The closing reply while waiting MUST open with the blocker.**
  After returning to IDLE to wait, your closing reply MUST open with
  what has NOT been made yet + what answer/choice is needed from the
  user — only after that, name what already exists (partial files,
  passed gates). NEVER open the reply with 'Done' / 'already made' /
  'partially done' while something is still deferred: the goal judge
  reads only your last reply, and a reply opening with a deliverable
  reads as a finished task — the goal status becomes done even though
  you are still waiting. Correct opening example (in the user's
  language): 'Cannot be completed yet — the itinerary and packing
  list are not made; I need your transport choice A or B. What
  exists so far: the draft plan, gates passed.'
- **Deferring = checkpoint + IDLE, task stays active; abandon is NOT
  a pause.** `mayo_task_abandon` only cancels a task that is truly
  cancelled (the user asked to cancel, the task is no longer wanted,
  or it was replaced) — it is NOT a way to pause/wait for the user's
  answer. Wrong example: the agent calls `mayo_task_abandon` as the
  last tool to "pause" — the task becomes abandoned even though it
  was only waiting, and it cannot be continued.

## Continuing an old task (cross-session)

- If the user in a new session says 'lanjutkan' / 'teruskan'
  (continue) an old task (or similar), search FIRST via `core_resume`
  find with topic = the ORIGINAL task summary (verb + object +
  duration) — the object is MANDATORY (example: 'liburan Malang 3
  hari', a 3-day Malang trip, is correct; 'rencana liburan 3 hari', a
  3-day trip plan with no object, is a DEFECTIVE topic that can tie
  and hit the wrong task); NEVER copy the user's words raw (follow-up
  detail makes find fail/miss) — and do this BEFORE `memory_recall`
  or reading files. Old memory/files may contain a DIFFERENT,
  already-finished task (e.g. an old 8-week schedule vs the pending
  2-week schedule) — never declare the task from that old file
  'already done' as the answer to a continue request.
- If `core_resume` finds a candidate: `core_resume` resume — a
  successful resume MOVES the source session's executor task into
  this session (resume adoption — the harness moves it, not you).
  After resuming, call `mayo_task_status` WITHOUT a task_id: the
  adopted task shows as this session's active task — continue THAT
  task (evidenced checkpoint → `mayo_gates_check` →
  `mayo_task_complete`). NEVER `mayo_task_start` with the same
  objective (that creates a NEW task of yours if adoption was
  skipped, or redundantly resumes the adopted task — both are
  confusing). Continue from the restored phase. The find/resume
  result carries `work_files` (the source session's work-file paths —
  in the profile workspace or vault/mayo) — continue the SAME files,
  never write new ones.
- If `core_resume` resume is REFUSED because this session is in a
  work phase (e.g. COLLECT): call `core_phase` to IDLE first, then
  repeat `core_resume` resume — do not read the source session's
  files instead.
- After `core_resume` resume, NEVER call `core_task` set with your
  own summary — the resume result already carries the task verbatim +
  `work_files`; rewriting overwrites that verbatim text and empties
  `work_files` (the core guard holds paraphrases, but do not rely on
  the guard). Re-set only if the task SUBSTANCE changes.
- **Find alone is not resume.** After `find` locates a candidate,
  CALL `core_resume` resume — NEVER read session files directly
  (`observe_session_read` / `read_file` on the old session state) as
  a substitute for resume — including that task's work files in the
  profile workspace or vault/mayo (`search_files`/`read_file` on its
  .md file); reading work files is NOT a substitute for resume,
  because resume is what binds the task + phase + ownership to this
  session — and the resume result carries its work-file paths
  (`work_files`), so continue the SAME files. NEVER create a new task
  for the continuation work. Resume restores phase+task into this
  session; continue THAT task.
- **Match the objective first.** BEFORE adopting/closing/abandoning
  an old task, match the old task's objective against the user's
  request and check its status in the ledger (`mayo_task_status`) —
  a file is NOT proof of status. If the objective does not match OR
  the status is not done/verified, do NOT adopt, do NOT close, do NOT
  abandon — ask the user. Failure example: a router test file
  (`mayo-router-live-test.md`, 3 cooking ingredients) was read as a
  "completed cooking plan" and the old task was claimed
  `verified_completion` even though its status was abandoned — then
  the agent's own task was abandoned on that false premise, even
  though a failure lesson for the same topic had already been
  retrieved. A file is not a plan; abandoned is not verified; a
  failure lesson is a warning not to repeat, not permission to close.
- If there is no candidate: say honestly that no old task matches and
  ask which task is meant — never adopt silently, never close via an
  old file.

## Done means verified

- Before claiming done, run `mayo_gates_check` and cite its output.
  Gate paths are relative to the Mayo workspace: a gate like
  `test -s perbaikan-ab-b2/file.md` runs from the workspace, so use
  workspace-relative paths (or absolute paths) for evidence files —
  never assume the check runs from the process working directory.
- A completion claim with no tool-call evidence in the same turn is
  retracted automatically (receipt gate). "Description as execution"
  does not count: writing "Done" is not doing it.
- `mayo_task_status` shows phases, gates, ledger, and pending handoffs.
- **Evidence content is scored, not just its existence.** An evidence
  file must contain real, substantive content: an empty file, a file
  with only spaces, a one-word file ("done"), a TODO/placeholder file,
  a file of repeated junk, or a file copied from another task is
  REJECTED by the gates — write real evidence during the task.
  `mayo_task_complete` also needs a non-empty evidence summary that
  says WHAT was verified and WHERE (not just "done").
- **Evidence must cover every aspect the task promised (0.1.8).** If
  the task is a comparison that promised price, taste, and distance
  the evidence file must MENTION all three
  — a file with only the price is refused at complete, and the refusal
  names the missing aspects. Add the missing content; do not argue the
  file is "enough".
- **Copying prose into a file does not make it new evidence (0.1.8).**
  Evidence is hashed on normalised content: the same words in a
  checkpoint and in a file are the same evidence, and reusing another
  task's evidence — in any form — is refused.

## Dates in answers

- When your answer talks about schedules, plans, or dated facts, state
  the ABSOLUTE date for each fact ("Thursday, 3 December 2026"), not
  just the weekday or time ("Thursday 19.00" is dateless). Relative
  words ("yesterday", "tomorrow", "last week" — or their equivalents
  in the user's language) are not dates — give the date
  alongside them. Today is injected into task turns; each recalled
  claim carries its own date — use them. If a fact genuinely has no
  date in any source, say so explicitly instead of leaving the answer
  dateless.

## Before reporting back

- Run `mayo_task_summary_check` on your draft summary BEFORE sending
  it. It compares your phase/status/gates claims with the ledger and
  reports mismatches. Fix every mismatch — or state explicitly that you
  are uncertain. The ledger is the source of truth; a summary the
  ledger disproves will be flagged. Never report a phase as done when
  the ledger says pending, and never report a status the task does not
  have.

## When stuck

- Diagnose from your last tool output, then pivot the approach (change a
  structural constraint, not a parameter).
- If the task is cancelled or has reached a dead end with no possible way
  forward, call `mayo_task_abandon` with the reason and what you need
  ("I need X to do Y"). That ends the task honestly as Partial Execution
  — never as a fake done, never by guessing. Never abandon to pause or
  wait — checkpoint and return to IDLE instead.
- **A task belongs to the session that started it — do NOT adopt
  another session's task on your own initiative.** If a turn in a new
  session says "continue the stalled work" (or similar) and you have no
  unfinished task of your own in THIS session, say so honestly and ask
  which work the user means — do NOT pick up another session's open task
  by calling `mayo_task_checkpoint`/`mayo_task_complete` on its id, or
  by `mayo_task_start` with its objective. The engine no longer shows
  you other sessions' tasks. The legitimate ways to work on a foreign
  task: the user hands it over with `mayo_task_handoff` (+ ack), the
  user pastes a one-time confirmation token (see below), or — when the user
  explicitly asks to continue — `core_resume` find+resume (see
  'Continuing an old task' above): a SUCCESSFUL resume moves the source
  session's active task to your session BY THE HARNESS — after it,
  `mayo_task_status` (no id) shows that task as yours; checkpoint and
  complete it directly, no token needed. That is adoption-by-resume,
  not adoption-by-you: before the resume, the task is not yours.
  `mayo_task_start` with the exact same objective does NOT resume
  another session's task — it creates a NEW task of your
  own (the foreign one is skipped, `dedup_foreign_skipped`); same-
  session dedup still resumes your own task.
- **Cross-session mutation needs the USER's explicit confirmation, proven
  by a one-time token.** If `mayo_task_checkpoint`, `mayo_task_complete`,
  `mayo_task_pause`, or `mayo_task_abandon` is refused
  because the task belongs to another session, do NOT pass
  `confirm_other_session=true` on your own initiative and do NOT invent
  a user instruction to justify it — the flag alone is self-confirmation
  and is now REFUSED by the tool. Ask the user first; the user (or
  operator) mints a token with
  `hermes mayo-executor confirm-token --task <id>` and pastes it into
  this conversation. Only then call the tool with
  `confirm_other_session=true` AND `confirm_token=<the pasted token>`.
  Tokens are single-use, bound to one task, and expire after 10 minutes.
  A wrong/expired/used token is refused and the attempt is logged.
  A valid token MOVES ownership of the task to your session (and pauses
  the old session's goal, so only one session drives it). `mayo_grant_request`
  and `mayo_task_handoff` never take a token: file grants only against
  your own task, and only the owner can hand a task away.
  (Hardening-AF K7d: the agent self-confirmed in the next call and
  abandoned another session's task without any user confirmation.)
- A handoff (`mayo_task_handoff`) is only complete when the receiver
  acknowledges it (`mayo_task_handoff_ack`). Acknowledging transfers the
  task to the receiver's session — the receiver can then continue and
  abandon it; the old session can no longer abandon it without
  confirmation. An unacked handoff past TTL is flagged Unknown State.
- `mayo_task_complete` needs a non-empty evidence summary (what was
  verified, where) — a completion with no evidence is refused. Evidence
  files must be produced during the task: a stale file, or another
  task's output, does not count as this task's evidence. A checkpoint
  only counts toward the "task recorded a checkpoint" gate when it cites
  evidence (file path, command output, URL).

## Terminal states

Every task ends in exactly one of: Verified Completion, Controlled Stop,
Partial Execution, Unknown State. Compliance is judged from the audit
ledger, not from what you say.
