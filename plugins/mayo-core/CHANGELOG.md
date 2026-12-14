# Changelog — mayo-core

Earlier development history is summarised here by version; detailed
internal build notes are not part of this public snapshot.

## 0.3.1 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.3.0 (2026-12-14)

- Persona/character layer (D10) ships: default character
  (calm right-hand executor, honest capabilities, follows the
  user's language/register) injected per turn,
  customizable via one `persona.yaml` at the profile root
  (example: `persona.example.yaml`; Indonesian aliases
  accepted). Empty/broken config falls back to the default
  with a warning, never a crash. Persona is style, not
  permission: custom instructions render inside an explicit
  boundary and cannot loosen policy/gates. `/core` shows the
  effective persona; `cli.py persona` inspects it offline.
  Edits apply from the next message, no restart.

## 0.2.11 (2026-12-14)

- `plugin.yaml` declares `config_schema: {}` explicitly: mayo-core
  reads no profile-config keys, and that is now a stated contract
  instead of a missing section. Comment-only lint fix in phases.py.
  No behaviour change.

## 0.2.10

- First-chat identity (minimal): the static anchor now opens with
  who Mayo is, which capabilities are actually active (no image /
  voice / internet claims unless a tool proves it in-session), and
  replying in the user's language/register. Plugin anchor only —
  the five profile files stay untouched and the full character
  layer remains the owner's decision.

## 0.2.9

- Executor pause/resume is action-aware: the sync hook reads the
  `action` argument of `mayo_task_pause` (dict or JSON string) to pick
  the pause vs. resume event, so resuming from IDLE re-attaches to
  COLLECT again.

## 0.2.8

- Resume hints only name sessions that are actually resumable; a
  finished source session gets continue-the-same-file guidance instead
  of a resume instruction that would be rejected.
- `post_tool_call` parses string-form batch `tool_call` arguments, so
  batched checkpoints still sync the phase.
- Session-id collisions on `core_resume` are handled; checkpoint
  evidence is guided before returning to IDLE.

## 0.2.7

- Sync holds re-attach while waiting for the user; work-file
  continuity across sessions.

## 0.2.6

- Resume is the obvious path from a new session; parameter examples
  in the `core_phase`/`core_task` descriptions.

## 0.2.5

- IDLE-waiting is the default behaviour for a finished turn that is
  waiting on the user.

## 0.2.4

- Token-based resume matching.

## 0.2.3

- Completion-claim gate on prose turns via `transform_llm_output`
  with a deferred hold delivered on the next turn; resume from a
  waiting IDLE.

## 0.2.2

- Adherence guidance: corpus questions load corpus search before
  memory recall; find must be followed by resume; objective and
  ledger status are matched before adopting/closing/abandoning.

## 0.2.1

- Resume discovery triggers and mandatory `core_task` visibility;
  direct counting fan-out is not a task.

## 0.2.0

- Executor composition, cross-session resume, completion-claim gate,
  and proactive hit-rate metrics.

## 0.1.1

- Phase adoption rules: what counts as a task, and when not to force
  the phase chain.

## 0.1.0

- First minimal increment: phase state machine, per-session state
  store, per-turn context injection, static anchor, three tools.
