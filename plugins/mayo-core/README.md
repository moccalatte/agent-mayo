# mayo-core

**Version:** 0.3.1

A thin harness core for the Mayo agent: a work-phase state machine,
its own per-session state store, per-turn context assembly, and a
completion-claim gate. Behaviour lives in hooks and state, not in long
system-prompt instructions and not in edits to profile files.

Phases are work discipline, not tool permission. `core_phase` grants
and revokes nothing; tool gating stays with the observe plugin, and
skill confirmation rules still apply.

## State machine

```
IDLE -> COLLECT -> PLAN -> EXECUTE -> VERIFY -> REPORT -> IDLE
```

- Explicit, validated transitions. An illegal move returns
  `ok:false` plus the legal destinations (fail-loud to the agent,
  never silent). IDLE is reachable from every phase as the
  cancel/finish exit.
- Two automatic transitions, from observed events only (user message
  arrives, turn ends) — never from a model judging message content.
- A "task" is a request needing more than one tool call, more than one
  source, or search-then-read-then-report. A direct one-call answer is
  not a task and needs no phase chain.

## Persona (character)

Default character ships active: calm right-hand executor,
direct, numbers first, plain language, light humor, honest
capability list, follows the user's language/register.
Customize in ONE file, `persona.yaml` at the profile root
(`~/.hermes/profiles/<profile>/persona.yaml`) — outside the
five profile files and outside the plugin directory, so
plugin updates never overwrite it. Start from
`persona.example.yaml` in this directory. Fields: `name`,
`user_address`, `register` (follow|polite-casual|formal|
casual), `language` (follow|id|en|free label), `humor`
(none|light|medium|high), `self_reference`, `verbosity`
(concise|normal|detailed), `traits` (comma list, max 6),
`custom_instructions` (max 300 chars). Indonesian aliases
accepted. No file = default; empty/broken file = default +
warning, never a crash; a bad field falls back alone.
Persona is injected per turn, so edits apply from the next
message — no restart. `/core` shows the effective persona;
`cli.py persona` prints it offline.
Persona is style, not permission: `persona.py` imports no
policy code, and custom instructions are rendered inside an
explicit boundary that cannot loosen gates.

## Tools

- `core_phase` — read/move phase (validated; illegal moves list the
  legal destinations).
- `core_task` — read/set/clear the active task summary (max 500
  chars). Setting it is what makes the task discoverable from another
  session.
- `core_status` — snapshot: phase, legal next phases, active task,
  recent transitions, proactive hit-rate summary. Slash `/core` shows
  a short status.
- `core_sync` — align the phase with a mayo-executor task event
  (start→COLLECT, checkpoint→EXECUTE, gates_check→VERIFY,
  complete/abandon→REPORT, pause/resume freeze; forward-only, failed
  events are no-ops). Executor lessons enter COLLECT.
- `core_resume` — find/resume a task from another session, keyed by
  topic (last session only when explicit; stale after 24 hours). No
  automatic resume, and the objective plus ledger status are matched
  before anything is adopted, closed, or abandoned.
- `core_proactive` — record a sent proactive message; the user's reply
  closes it automatically (welcomed/dismissed); `status` reports the
  hit rate.

## Hooks

Nine hooks, all fail-soft, no model calls:

- `pre_llm_call` — injects the persona block every turn (so
  `persona.yaml` edits apply without restart) plus two context
  lines (phase + active task) when the phase is not IDLE; auto
  IDLE→COLLECT on a user message; attributes proactive replies;
  delivers a pending completion-claim hold once.
- `pre_tool_call` / `post_tool_call` — observe tool calls; sync the
  phase with executor events; note work files and bypass hints.
- `pre_verify` — holds a completion claim while the phase is not
  VERIFY/REPORT (one-shot; IDLE exempt).
- `transform_llm_output` — prose turns never reach `pre_verify`, so
  the same gate runs here: a strong completion claim is stripped from
  the delivered reply (content kept), the hold is recorded, and it is
  surfaced once on the next turn. No hook can force a same-turn
  continue, and this does not pretend otherwise.
- `transform_tool_result` — annotates tool results the agent needs
  for phase discipline.
- `on_session_start` — restore state, without automatic resume.
- `post_llm_call` — auto REPORT→IDLE (observer, not a gate).
- `on_session_end` — documentary no-op.

The completion-claim gate uses the legacy `s3_*` state keys
(`s3_hold_pending`, `s3_holds`, `s3_holds/` audit files); the names
are kept for state compatibility.

## Design rules

- **No in-memory state cache.** Every hook/tool loads state fresh
  from disk: no stale state across gateway processes, no leakage
  between profiles. (The persona render is cached by file mtime
  only; an edit invalidates it.)
- **Own state store.** JSON state plus a JSONL transition log per
  session in the official plugin data directory
  (`plugin-data/mayo-core/`, plugin-local fallback). Session ids are
  sanitised against path traversal; writes are atomic; reads are
  fail-soft (corrupt state → fresh IDLE plus a warning).
- **Frugal injection.** Phase context only when not IDLE; the
  persona block (~950 chars) every turn so character edits are
  live. The static anchor (phase discipline) is short and lives in
  `phases.py` as a single source of truth.
- **Fail-soft everywhere except tool validation.** Hooks never raise.
  The only fail-loud surface is an illegal phase/task request through
  a tool, which the agent can correct itself.
- **Stdlib only.** Does not touch Hermes core, the install tree,
  `state.db`, or profile files.

## Modules

| File | Role |
|---|---|
| `phases.py` | State machine, guidance lines, anchor, `plan_path` |
| `persona.py` | Default character + `persona.yaml` loading/rendering |
| `store.py` | Per-session JSON state + JSONL transition log |
| `core.py` | One session: load, transition, render context, status |
| `compose.py` | Executor event → phase mapping (pure) |
| `resume.py` | Cross-session resume candidates (topic-keyed) |
| `verify.py` | Completion-claim gate decision (pure) |
| `proactive.py` | Proactive ledger + hit rate |
| `hooks.py` | Hook handlers |
| `tools.py` | The six tools |
| `cli.py` | Offline read-only CLI (`status`, `validate`, `proactive`) |

## Tests

Stdlib only, temporary directories, never live state:

```sh
for f in tests/test_*.py; do python3 "$f" || echo "FAIL $f"; done
python3 cli.py validate   # internal consistency check
python3 cli.py persona    # effective persona + config warnings
```
