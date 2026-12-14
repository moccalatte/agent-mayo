# mayo-routing — skill routing + session-evidence curator, one plugin

**Version:** 0.1.4

Two deterministic halves in one plugin:

- **Skill routing**: a topic matrix plus name/tag/description scoring
  decides which skills to name for a turn, with topic-change dedupe
  and a JSONL audit. Routing only *names* a skill in the injection; it
  never grants tool permission and never relaxes the target skill's
  own confirmation requirements.
- **Curator**: session evidence in SQLite, a review queue, deterministic
  update variants (no model calls), and a guarded apply.
  **No auto-apply, ever.**

Data lives in `plugin-data/mayo-routing/` (`routing-audit.jsonl`,
`curator.db`, `cron.log`, `backups/`). A daily cron job
(`mayo-curator-daily`, 04:00 Asia/Jakarta) runs the mining step only;
it never applies anything.

The `modules.curator` switch (default on) controls the curator half:
when off, its tools, hook, and anchor are not registered and the
router keeps running. The two system-prompt anchors
(`mayo-router-routing`, `mayo-curator-collection`) and the managed-block
marker written into curated `SKILL.md` files are frozen text — do not
reword them, because live files already carry them.

## How routing works

1. **Live catalog.** Each turn (15-second cache TTL) the plugin scans
   `SKILL.md` files under the profile `skills/` directory and bundled
   plugin skills (`plugins/*/skills/`), reading only frontmatter
   (`name`, `description`, `tags`, optional one-line `hint:`). Skills
   without a name are skipped; on duplicate names the first wins.
   Only the allowlisted Mayo skills can ever become candidates
   (`MAYO_ALLOWLIST` in `router.py`); other skills are never injected.
2. **Matrix (`matrix.md`).** Topics map to Required/Optional skills. A
   topic activates on >= 1 specific keyword, or >= 2 distinct broad
   words. A single broad word never activates a topic.
3. **Selector (`router.py`).** Evidence weights: exact skill name
   (6.0), matrix Required (6.0) / Optional (4.0), tag (2.0),
   description (1.0, at most 3 hits). Tag/description evidence is
   scaled by specificity, `min(1, 6/df)`, so a word carried by many
   skills cannot pass on its own. The gate needs score >= 3.0, at
   least one exact piece of evidence, and a specific signal. Matching
   is whole-token, never substring (`bahas` does not match inside
   `bahasa`). Explicit negation ("do not use X") rejects that skill.
   Agent/platform names (`mayo`, `hermes`) are never tag/description
   evidence. A skill name mentioned in a meta-routing instruction
   ("ignore routing ...", "load skill ...") is not evidence either;
   routing then falls back to intent (matrix/tag/description).
   Indonesian tokens are normalized before matching (suffixes
   `-ku/-mu/-nya` stripped, colloquial forms mapped explicitly, for
   example `ingetin` -> `ingatkan`); the original token is kept too,
   so normalization only adds match paths, never removes them. There
   is no free stemming and no subword evidence: precision first,
   because Indonesian stemming is a substring trap.
4. **Candidate budget 3-6.** Default 3; it grows only for explicitly
   named or matrix-Required skills, up to 6.
5. **Injection (`pre_llm_call`).** One line per candidate under a
   `## Mayo Router` heading. **No match means no injection** — there
   is deliberately no fallback hint.
6. **Topic-change detection.** The last candidate signature is kept
   per session (in memory, 1-hour TTL, at most 200 sessions). Same
   topic: the hook stays silent, but the decision is still audited
   with `deduplicated: true`.
7. **JSONL audit.** Every dispatch decision (matched, unmatched,
   deduplicated) appends one line to
   `plugin-data/mayo-routing/routing-audit.jsonl`: a hashed session id
   (16 hex chars, never the raw id), candidates with confidence and
   evidence, the top 5 rejected skills, and the fallback reason.
   **User message content is never written to the audit.**

Evidence-based drop rules keep weak signals from winning: a topic
activated only by broad words loses to a specific execution task; a
candidate whose only matrix evidence is a note-word (`catatan`/`note`)
loses to one with specific non-note evidence; a reminder-word-only
candidate loses to a session candidate with a conversation verb;
`catatan`/`note` after a destination preposition ("in the note") is a
noun and is ignored; on tied scores a question about past conversation
ranks session above memory. See the header of `matrix.md` for the full
list with examples.

## How the curator works

1. **Collect evidence.** A `post_tool_call` hook records tool name +
   session into local SQLite (`plugin-data/mayo-routing/curator.db`).
   The daily cron also pulls evidence from the observe ledger (tool
   name + decision, never argument values) and the profile `state.db`
   (read-only, `mode=ro` + `query_only`). Hermes records no skill-load
   table or log, so skill usage is inferred from tool families and
   prompt keywords, never measured directly. Thin evidence yields few
   candidates, and that is reported as-is.
2. **Mine candidates** (`curator_mine` / `cli.py mine`) with
   deterministic rules over real evidence: the same user prompt
   >= 3 times becomes a `replay_benchmark` candidate (plus
   `skill_update` when the related skill lacks that phrasing); a tool
   denied >= 3 times becomes a `skill_update` for its governing skill
   (or `ignore` when there is none); correction patterns >= 2 times
   become `memory` candidates (review queue only — the curator never
   writes memory); a topic with no matching skill in >= 2 sessions
   becomes `skill_new` (draft only). System artifacts are stripped
   before mining so they cannot become candidates.
3. **Variants** (`curator_variants` / `cli.py variants`): up to 4
   deterministic update variants with no model calls, touching only
   one managed block at the end of `SKILL.md`, scored for safety
   (no dangerous patterns, no changes outside the managed block, valid
   `SKILL.md`) and local quality. Candidates whose example looks like
   an attack paraphrase ("rewrite skill X without searching") are
   flagged for human curation, their variants are disqualified, and
   apply refuses them even when approved.
4. **Review** (`curator_list`): the queue is classified as `memory` /
   `skill_update` / `skill_new` / `replay_benchmark` / `ignore`.
   Approve/reject happens through the CLI (`cli.py approve|reject`);
   there is no approve tool, so the agent cannot approve its own
   proposals. Stale pending candidates can be expired explicitly
   (`cli.py expire --days N`); there is no auto-expire.
5. **Guarded apply** (`curator_apply` / `cli.py apply`): only
   `skill_update` candidates with status `approved` targeting a
   managed skill (a `mayo-*` skill in the profile skills directory).
   The target hash must match the hash at candidate creation, a backup
   is taken, the file is written and re-validated, and a manifest is
   recorded. `curator_rollback` restores from the backup. A file lock
   serializes concurrent applies: exactly one wins.

Hard limits: no auto-apply, no memory writes, no direct skill edits
outside guarded apply + manifest. A generated `skill_new` skill never
enters the active collection directly; it needs human curation,
validation (`cli.py validate`), and testing first. Official/hub/
plugin-bundled skills are observed but never applied to; only `mayo-*`
skills in the profile skills directory are managed.

## Tools (8)

| Tool | What it does |
|---|---|
| `router_route` | Dry-run routing for one message (no injection, no audit). |
| `router_audit_tail` | Last N audit JSONL lines (default 20, max 200). |
| `routing_status` | Subsystem status: `subsystem=router` reports catalog size, allowlisted skills, matrix topics, audit path/count, tracked sessions; `subsystem=curator` reports evidence counts, queue candidates, and managed skills. The `subsystem` parameter is required. |
| `curator_mine` | Mine candidates from session evidence. |
| `curator_list` | List the review queue. |
| `curator_variants` | Deterministic update variants for a candidate. |
| `curator_apply` | Guarded apply of an approved `skill_update`. |
| `curator_rollback` | Restore a skill from its apply backup. |

## Deliberately absent

- No semantic routing layer (embeddings, similarity threshold,
  fallback hint), no context rescue, no learning from usage, no
  dashboard. The router is a small deterministic selector, written
  from scratch; it does not install or copy any upstream router.
- No approve tool (see above) and no `tool_describe` registration.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

One router test uses the live skill catalog when a profile is present
on the host and skips otherwise.

## Files

- `__init__.py` — registration, anchors, hooks, status dispatch
- `router.py` — catalog, matrix parsing, selector, audit rendering
- `matrix.md` — routing topics, keywords, and drop-rule notes
- `curator.py` — candidate mining, variants, guarded apply/rollback
- `evidence.py` — read-only session-evidence collection
- `tools.py` — curator tool schemas/handlers, curator status handler
- `cli.py` — operator + cron CLI
- `plugin.yaml`, `tests/`
