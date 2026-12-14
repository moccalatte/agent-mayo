---
name: mayo-curator
description: "How Mayo's skill collection is curated: the mayo-curator review queue (routing_status(subsystem=curator) / curator_list), deterministic variants, and guarded apply. Use whenever the user asks about the skill collection, what the curator proposed, or how a skill change is reviewed and applied — never invent skill changes and never claim the curator already changed a skill."
version: 1.0.1
author: "Mayo"
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Curator, Skill Routing, Review Queue, Mayo]
---

# Mayo Curator — curating the skill collection from real evidence

The curator (`mayo-routing` 0.1.0 — formerly the `mayo-curator`
0.1.4 plugin) keeps Mayo's skill collection useful without ever
changing a skill silently. One principle: **real evidence first,
human review, then a guarded apply.**

## 1. How the curator works (three steps, no model)

1. **Collect evidence** — the `post_tool_call` hook records tool name
   + session into local SQLite (`plugin-data/mayo-curator/curator.db`).
   A daily cron also pulls the mayo-observe ledger (tool name +
   decision, no argument values) and `state.db` (read-only). There is
   NO skill-load evidence in Hermes (checked on 0.23.5; not yet
   re-verified on v1.0.1) — skill usage is inferred from the tool
   families called + prompt keywords.
2. **Mine candidates** (`curator_mine`) — deterministic rules: the
   same user prompt ≥ 3× → `replay_benchmark` (+ `skill_update` when
   the phrase is not yet in the related skill's SKILL.md); a tool
   denied ≥ 3× → `skill_update` for its governing skill (no governor
   → `ignore`); a correction/revision pattern ≥ 2× → `memory`; a
   topic with no matching skill in ≥ 2 sessions → `skill_new`.
3. **Variants + scoring** (`curator_variants`) — up to 4
   deterministic update variants (no model calls), only adding or
   replacing one managed block at the end of SKILL.md. Safety score
   first (no dangerous patterns, no changes outside the managed
   block, valid SKILL.md), then local quality. Winner = safety pass
   + highest quality.

## 2. Cron schedule (not a manual command)

Hermes job `mayo-curator-daily`, `0 4 * * *` Asia/Jakarta,
`--no-agent` + the `mayo-curator-daily.py` script: `mine` only
(dry-run) — **the cron never applies**. Log per run:
`plugin-data/mayo-curator/cron.log`. Queue status is checked via
`routing_status(subsystem=curator)` / `curator_list`, never from the
model's memory.

## 3. How to review the queue

```text
curator_list(status="pending")        # view the queue
curator_variants(candidate_id=N)      # dry-run variants + scores
```

Candidate classifications: `memory` / `skill_update` / `skill_new` /
`replay_benchmark` / `ignore`. Approve/reject ONLY via the human CLI
over SSH (the agent never approves its own proposals):

```bash
python3 ~/.hermes/profiles/mayo/plugins/mayo-curator/cli.py approve N
python3 ~/.hermes/profiles/mayo/plugins/mayo-curator/cli.py reject N
python3 ~/.hermes/profiles/mayo/plugins/mayo-curator/cli.py list --status pending
```

## 4. How guarded apply works

Only `skill_update` + status `approved` + a managed target skill
(`mayo-*` in the profile skills). `curator_apply` refuses the rest:

- exact target-hash check against candidate creation time (changed →
  refuse, ask for re-review),
- backup of the old SKILL.md + a recorded manifest (rollback
  possible),
- writes only the managed block, then validates SKILL.md after
  apply.

```bash
python3 ~/.hermes/profiles/mayo/plugins/mayo-curator/cli.py apply N [--variant v2-note-example]
python3 ~/.hermes/profiles/mayo/plugins/mayo-curator/cli.py rollback N   # restore from backup
```

## 5. The SkillsBench gate (hard)

Generated / self-generated skills must NOT enter the active
collection directly. `curator_apply` REFUSES `skill_new` — a new
skill requires: human curation + validation (`cli.py validate
<skill>`) + testing before joining the active collection. A `memory`
candidate is not a skill change — adoption still goes through
`memory_adopt` by a reviewer. A `replay_benchmark` candidate is a
test case, not a skill change. Official/hub/bundled-plugin skills
(e.g. `mayo-executor` inside a plugin directory) are observed but
never applied to.

## 6. Anti-patterns

- Do not claim the curator already changed a skill when only the
  queue filled up — change happens only via `curator_apply` on an
  approved candidate, with backup + manifest.
- Do not invent a skill list / queue contents — read them from
  `routing_status(subsystem=curator)` / `curator_list`.
- Do not write memory through the curator, and do not edit SKILL.md
  directly with `write_file`/`patch` to "help" the curator — the only
  skill-write path is guarded apply.
- Mayo's collection is still small and usage evidence is thin (one
  day of test sessions): if the queue is empty / candidates are few,
  say so honestly — the curator works from real patterns, not
  invented ones.
