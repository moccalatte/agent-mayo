# mayo-executor

**Version:** 0.1.29

Execution engine for the Mayo agent on Hermes. One plugin, three
independently toggleable modules:

- **goal** — an automatic task trigger on top of the built-in Hermes
  goal machine: intake gate, completion contract, and quality gates.
- **watchdog** — evidence-based stall detection (never a timer tick),
  dead man's switch, two-tier escalation, circuit breaker, and a
  hash-chained ledger.
- **state** — durable plugin-owned SQLite state: task graph,
  per-phase checkpoints, request-id dedup, acked handoffs, and four
  terminal states.

Persistence is gated on the approval-policy plugin: `mayo_task_start`
refuses to persist unless `mayo-observe` is active, unless the
explicit test override `gates.f3_test_override` is set (every ledger
entry written under the override is tagged `F3-OVERRIDE`). Do not use
the override in production.

## How tasks work

- A vague multi-step instruction auto-starts a task through the
  `pre_llm_call` hook; the agent does not have to decide to call
  `mayo_task_start`. Pure questions, small talk, and note-taking
  markers never trigger it.
- Each task gets a `GATES.md` completion contract, sealed by hash at
  task start. `Executor.complete()` is the only completion arbiter:
  a task is done only when it returns `verified_completion`. The
  built-in goal machine's verdict is advisory.
- Completion is checked independently of the agent's claims: gates
  are re-evaluated, evidence files must exist, be fresh, and carry
  substantive content, deferred work named in the objective must be
  covered in the task record, and every declared phase must be
  finished. A task with no `GATES.md` is refused, and a task whose
  only gate is the default "recorded a checkpoint" gate must have at
  least one checkpoint.
- Evidence content is hashed canonically (whitespace folded), so
  copying prose into a file does not launder it into file evidence.
  When the objective names aspects to cover (price, taste, distance,
  ...), an `evidence covers:` gate checks the evidence against each
  aspect.
- Terminal tasks (`done` / `abandoned`) cannot be completed again.
- Task turns are grounded with today's date, and a date-relevant
  answer that states no absolute date gets one `CONTINUE` from
  `pre_verify`.
- Before a task starts, relevant lessons are looked up (session
  search plus lessons from `mayo-observe`) and injected into
  `mayo_task_start`; after it ends, the outcome is recorded as a
  lesson (failures automatically, successes pending review). This
  fails soft when `mayo-observe` is unavailable.

## Ownership across sessions

Mutating another session's task is refused. This applies to
`checkpoint`, `complete`, `pause`, `grant_request`, `handoff`, and
`abandon` alike. The one exception is a one-time operator
confirmation token (`hermes mayo-executor confirm-token --task <id>`,
10-minute TTL, bound to the task) presented with
`confirm_other_session=true`: a valid token transfers ownership to
the calling session and pauses the old session's goal, so only one
session ever drives a task. The token is peeked before it is
consumed, so it is not burned when a later validation still fails.
`grant_request` and `handoff` are refuse-only — bookkeeping and
handoffs never transfer ownership. Refusals are recorded in the
ledger (`ownership_refused`; `abandon` keeps `abandon_refused`).
Local operator/CLI calls without a session are allowed; an unknown
agent session is treated as a foreign session.

Related rules:

- Another session's open tasks are never offered to the agent for
  resumption. Resuming your own task still works through the task
  branch and explicit `mayo_task_status`, which without a task id
  shows only the caller's tasks (the operator CLI without a session
  still sees everything).
- Cross-session objective dedup does not resume: if another session
  has an active task with the identical objective, the caller gets a
  new task of its own and the skip is ledgered as
  `dedup_foreign_skipped`. Explicit request-id dedup (idempotency)
  still resumes, as does same-session objective dedup.
- A successful `core_resume` transfers ownership of the source
  session's newest active task to the caller, executed by the
  harness hook on the `core_resume` result — not by an agent call
  and not by a token. Guards: caller differs from source, the source
  task is active/paused/blocked, the caller has no active task of
  its own, and the transfer is idempotent; every skip is ledgered
  (`resume_adopt_skipped`). The source goal is paused on adoption; a
  paused adopted task gets a fresh goal in the caller, an active one
  does not. Grants do not move with the task. After a resume, check
  `mayo_task_status` (no id) and continue the adopted task — do not
  call `mayo_task_start`.
- `handoff_ack` pauses the old session's goal once ownership moves,
  so the old goal loop cannot keep driving the same objective.
- `complete()` marks done every goal that drove the task (derived
  from the ledger: previous owners from transfers plus sessions that
  received a goal for this task), not just the caller's goal.

What this plugin deliberately does not change: the built-in Hermes
goal machine. Its `[Continuing toward your standing goal]` kick
still fires in the goal owner's session, which is correct behavior;
what is prevented is an agent working another session's task, or two
sessions driving one piece of work. It also cannot stop an operator
from launching parallel sessions for the same batch — check active
tasks first (`hermes -p mayo mayo-executor status`) and pause the
old session's task if it is still active. The deadman watchdog is
the backstop.

## Blocked calls, grants, and loop-breaking

- Deterministically blocked tool calls are counted per session, with
  or without an active task: 3 identical blocks refuse that exact
  call, 10 blocks of one tool refuse the tool, 50 blocks in a
  session inject a hard stop every turn. A blocked call is never
  recorded as successful evidence.
- A blocked ask-tier call is recorded as a grant request (ledger,
  table, `mayo_grant_request`, CLI `grants`) and the next turn is
  told not to wait silently: do other work, or report exactly which
  grant is needed. Only blocks carrying a grant hash are recorded,
  so deny blocks without a hash do not flood the queue. The queue is
  closed with `grant-resolve --id N --decision granted|denied|stale`
  (bookkeeping only — the actual grant still goes through
  `mayo-observe`'s `grant_cli.py`). See `grants --summary` and
  `grants --oldest` for triage. The grant hash itself never reaches
  the agent: an agent that is handed a hash pastes it into its reply
  to the user, so status and tool results carry a plain-language
  explanation instead.
- Each of these mechanisms can be toggled per module through
  `plugins.entries.mayo-executor.settings` (see `plugin.yaml` for
  the full `config_schema`).

## Layout

```
mayo-executor/
├── plugin.yaml            manifest (tools, hooks, config_schema)
├── __init__.py            register(ctx)
├── config.py              settings (module toggles + thresholds)
├── store.py               plugin-owned SQLite (plugin-data dir)
├── gates.py               GATES.md writer/checker + gate evaluation
├── gates_check.py         standalone gate runner (built-in goal gates)
├── evidence_content.py    evidence content scoring + canonical hash
├── evidence_semantics.py  aspect-coverage scoring for evidence
├── executor.py            task lifecycle + persistence gate + goal coupling
├── watchdog.py            evidence-based watchdog + circuit breaker
├── loopbreak.py           session-scoped blocked-call loop-breaker
├── autostart.py           vague-instruction auto-start detector
├── dates.py               date grounding + dateless-answer check
├── grant_flow.py          grant-request recording + plain-language status
├── lessons_bridge.py      pre-task lesson lookup / post-task recording
├── confirm_tokens.py      one-time cross-session confirmation tokens
├── summary.py             summary-vs-ledger consistency checker
├── hooks.py               pre_llm_call / pre_tool_call / post_tool_call /
│                          post_llm_call / pre_verify / on_session_start
├── tools.py               13 tools (mayo_task_*, mayo_watchdog_check,
│                          mayo_gates_check, mayo_grant_*)
└── cli.py                 `hermes mayo-executor <status|watchdog|ledger|gates|grants|...>`
```

The companion skill is not bundled here: it is a profile-level skill
at `<repo>/skills/mayo-executor/SKILL.md`, installed to
`~/.hermes/profiles/mayo/skills/mayo-executor/`. Plugin-side skill
registration only registers the namespaced name
`mayo-executor:mayo-executor`, which `skill_view` never finds.

## State location

Runtime state never lives in the plugin install directory:
`hermes plugins update` / `remove` deletes it. The sanctioned home
is the plugin-data directory:

```
~/.hermes/profiles/mayo/plugin-data/mayo-executor/mayo-executor.db
~/.hermes/profiles/mayo/plugin-data/mayo-executor/tasks/<task-id>/GATES.md
```

`store.py` falls back to a plugin-local `data/` directory only if
the sanctioned helper cannot be imported. Every ledger row records
the `plugin_version`, bound into the hash chain; older rows with an
empty version still verify.

## Enable and verify

```sh
hermes -p mayo plugins enable mayo-executor
hermes -p mayo plugins validate ~/.hermes/profiles/mayo/plugins/mayo-executor
hermes -p mayo plugins doctor mayo-executor --ci
hermes -p mayo mayo-executor status
hermes -p mayo mayo-executor ledger --verify
```

Production enablement requires `mayo-observe` active; without it the
plugin runs audit-only and `mayo_task_start` refuses persistence
with a clear error.

## Module toggles

`plugins.entries.mayo-executor.settings.modules.{goal,watchdog,state}`
— each module on or off independently; restart/reload to apply.
Default: all on. Hooks inject context only when there is something
to say.

## Tests

Each file under `tests/` is self-contained (standard library only)
and runs directly:

```sh
python3 tests/test_executor.py
```
