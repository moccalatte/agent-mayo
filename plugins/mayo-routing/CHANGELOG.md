# Changelog — mayo-routing

## 0.1.4 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.1.3 (2026-12-14)

- Browser topic keywords: English form wording (form, fill,
  registration, apply, submit, signup, checkout, questionnaire,
  survey, upload) joins formulir/pendaftaran/isikan, so form tasks
  route to mayo-browser in either language.
- Skill-load evidence note states the Hermes version it was checked
  on and that v1.0.1 is not re-verified, instead of implying current.

## 0.1.2 (2026-12-14)

- No hardcoded profile: evidence default_paths/resolve_state_db and
  the profile-home fallback derive the active profile (env / plugin
  layout); the mayo fallback remains only for a bare repo checkout.

## 0.1.1 (2026-12-08)

- Merged `router_status` + `curator_status` into
  `routing_status(subsystem=router|curator)`; the `subsystem`
  parameter is required and each subsystem payload is unchanged. With
  `modules.curator` off, the curator subsystem now refuses instead of
  the tool being absent. Tool count 9 -> 8.

## 0.1.0 (2026-12-07)

- Merged the router and curator plugins into `mayo-routing`: one
  directory, one `plugin.yaml`, one version, tool names unchanged.
  Data moved to `plugin-data/mayo-routing/` (audit JSONL,
  `curator.db`, `cron.log`, `backups/`). Added integration tests
  (manifest, tool registration, hooks, anchors, config switches,
  end-to-end hook).

## Earlier router releases

### 0.1.7 (2026-12-04)

- New "Korpus sosial" (social corpus) matrix topic requiring the
  social-search skill, and that skill joined the router allowlist.
  Before this, corpus questions could never route to corpus search
  and fell back to memory recall or the default DB only. The
  `kesimpen` word family is deliberately not normalized to `simpan`
  (that would activate the memory topic); `post` stays Broad-only so
  live-browsing prompts are not hijacked into the corpus.

### 0.1.6 (2026-12-04)

- Deterministic skill routing: topic matrix plus name/tag/description
  scoring, topic-change dedupe, JSONL audit, optional one-line
  frontmatter `hint:` rendered under a candidate. Routing names a
  skill; it never relaxes the target skill's confirmation
  requirements.

## Earlier curator releases

### 0.1.4 (2026-12-04)

- Session-evidence curator: collect tool-call and past-session
  evidence into local SQLite, generate deterministic update variants
  with no model calls, score them with local safety/quality signals,
  and queue review candidates (`memory` / `skill_update` /
  `skill_new` / `replay_benchmark` / `ignore`). No auto-apply; guarded
  apply only (backup, rollback manifest, target-hash check, `SKILL.md`
  validation). A generated `skill_new` is never applied by the
  curator. Mining strips system artifacts before every section, a CLI
  auto-review plus the daily cron close pending `ignore` candidates
  (other kinds are never auto-decided), and curator status reads its
  version from `plugin.yaml` instead of a hardcoded string.
