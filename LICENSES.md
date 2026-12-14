# Third-party attribution

One attribution file for the whole repository. The rule it follows: when
code or a design pattern comes from someone else, check the license first
and record it transparently here — source, license, and what was used,
imitated, or changed. Each plugin gets one section below; no attribution
line is dropped when plugins merge.

All Mayo plugins themselves are MIT-licensed (see [LICENSE](LICENSE) and
each `plugin.yaml`). Unless a section says otherwise, the code is a
clean-room, stdlib-only implementation: patterns were imitated, code was
not copied.

## mayo-council — 0.2.4

Clean-room native implementation, stdlib only.

- No upstream code copied, pasted, or installed. The council pattern
  (3 roles: pragmatist / skeptic / contrarian) and the evidence-gate
  pattern follow the designs described in
  `proposals/capability-selection-2026-12-02.md` §Package D (evey-council,
  evey-validate, Nerve — all MIT, patterns only, no code reused).
- The hash-chained JSONL ledger + watermark pattern follows Package F
  (mayo-observe audit, built in this repo).
- License of this plugin: MIT (same as the Mayo build).

## mayo-curator (now part of mayo-routing 0.1.1; attribution below still applies)

### New code (Mayo project, MIT)

All code in this plugin (`curator.py`, `evidence.py`, `tools.py`,
`cli.py`, `__init__.py`, tests) was written fresh by the builder,
Python stdlib only, MIT-licensed (see `plugin.yaml`).

### Patterns imitated (no code copied)

- **hermes-curator-evolver** (pingchesu, MIT,
  https://github.com/pingchesu/hermes-curator-evolver) — DESIGN
  imitated: session evidence into local SQLite, deterministic update
  variants with no model calls, local safety/quality signal scoring,
  a `candidates-mine`/`candidates-list` review queue classified as
  `memory` / `skill_update` / `skill_new` / `replay_benchmark` /
  `ignore`, guarded apply (backup + rollback manifest + exact target
  hash check + SKILL.md validation after apply), provenance gate
  (official/hub/plugin skills skipped), no auto-apply, no memory
  writes. **Upstream code was NOT adopted:** the fetched repo content
  failed the runtime security check, so not one line of upstream code
  was copied, run, or installed — this is a clean-room implementation
  from the design description in an internal proposal. Verbatim
  upstream adoption would need explicit authorisation plus a separate
  security review before installing anything.
- **SkillsBench** (research finding, cited in proposal §9.3) — GATE
  applied: generated/self-generated skills must pass validation +
  testing + human curation before joining the active collection;
  human curation +16.2 points; verification alone cuts verification
  errors by 30.8%; self-generation lowers performance. Not code.
- Other Hermes patterns reused from the Mayo build itself (internal,
  MIT): tool/hook registration + system-prompt anchor
  (mayo-observe/mayo-memory), read-only FTS5 `state.db` reads
  (mayo-observe `search.py`), CLI + `--no-agent` cron (mayo-memory
  cron-B).

### No other adoption

No third-party dependencies, no GPL code.

## mayo-executor — 0.1.25

Transparent log of everything adopted or imitated. **No third-party code
was copied into this plugin** — the plugin is original code written for
Mayo. Patterns below were imitated from the named sources; where a
source's license was unclear or contradictory, only the *pattern* was
taken, never code.

| Source | License (verified) | Used / imitated / changed |
|---|---|---|
| Hermes built-in goal machine (`hermes_cli/goals.py`, judge + contract + gates + budget) | Hermes upstream (NousResearch/hermes-agent) — used via its own `GoalManager` API, not copied | USED as backbone: `GoalManager.set/add_gate/pause` called from `executor.py`. Private-core import, guarded with fail-soft fallback to plugin-only tracking. |
| heartbeat2 — https://github.com/electricsheephq/heartbeat2 (catalog v0.4.33 @ fbcd3831) | Apache-2.0 — LICENSE file verified on disk after `hermes plugins install heartbeat2` | ADOPTED as installed plugin (disabled by default; enable is the coordinator's call). Its deterministic watcher pattern (file/process/URL/event watchers, no model call until change; budgets + quiet hours) is the foundation for capability 2.3. Its governor (pauses after repeated failure) is NOT adopted — it contradicts anti-give-up; mayo-executor's own watchdog escalates instead of pausing silently. |
| unlazy — https://github.com/Leonxlnx/unlazy (MIT) | MIT (per proposal §10.1) | IMITATED pattern only: gates in a file (`GATES.md`, `CHECK:` + `EXPECT:`), stop-hook, honest `ABANDON`, release after 6 blocks without progress. No code copied. |
| Pydantic AI `Goal(goal, verify)` — https://pydantic.dev/docs/ai/harness/goal/ | MIT (per proposal §10.1) | IMITATED pattern only: completion contract as `Goal(goal, verify)` — `verify` callable decides acceptance; "a model declaring success is not proof". Implemented as `GATES.md` + `gates_check.py` + built-in goal gates. No code copied. |
| prove-it (`verify.sh` gate) — https://dev.to/whynext/i-stopped-trusting-the-agents-done-prove-it-a-verifysh-gate-25ci | NOT VERIFIED (per proposal §10.1) | IMITATED pattern only: stop-hook runs the gate; failure sends the agent back with the tail output; max 3 nudges then yields. No code copied, no repo used. |
| Receipt gate — https://dev.to/chunxiaoxx/your-ai-agent-lies-about-finishing-work-heres-the-fix-that-cost-us-two-generations-to-learn-42dp | n/a (article) | IMITATED rule only: a completion claim must cite tool-call output from the same turn, else auto-retract. Implemented in `pre_verify` + `post_llm_call` audit. |
| codex-task-watchdog — https://www.awesomeskills.dev/en/skill/tanchuping-codex-task-watchdog | NOT VERIFIED (per proposal §10.1) | IMITATED pattern only: heartbeat = evidence (counter advances / output file changes / phase changes), not a timer tick; recovery manifest; incidents log. No code copied. |
| ArgusBot Stall Watchdog — https://deepwiki.com/waltstephen/ArgusBot/4.6-stall-watchdog | NOT VERIFIED (per proposal §10.1) | IMITATED pattern only: two-tier escalation (soft diagnosis → hard restart/flag human). Thresholds rescaled from hours to stale-tick counts. No code copied. |
| dsh-unstuck — https://github.com/Chlyz621/dsh-unstuck (MIT, v0.3.0) | MIT (per proposal §10.1) | IMITATED idea only: detect swallowed tool calls / abnormal turn ends from session structure, without a judge model. The "swallowed tool call = false completion" failure mode is recorded in the ledger taxonomy. No code copied. |
| Deli AutoResearch — https://victorchen96.github.io/auto_research/framework.html | NOT VERIFIED (per proposal §10.1) | IMITATED discipline only: state files + stale_count + forced pivot (change a structural constraint) + guardian layers + fresh session per iteration. No code copied. |
| iloblique (progress log doctrine) — https://dev.to/iloblique/a-shared-folder-doesnt-hand-work-between-agents-a-progress-log-does-22l0 | n/a (article) | IMITATED doctrine only: rules ≠ state; progress log + commit per step. |
| liberoliber (4 terminal states) — Threads @liberoliber | n/a (post) | IMITATED taxonomy only: Verified Completion / Controlled Stop / Partial Execution / Unknown State. |
| theaidog.lab (state machine + transition guard) — Threads @theaidog.lab | n/a (post) | IMITATED pattern only: model may propose a next step but cannot mark done from a claim alone; invalid transitions blocked. |
| pi-durable / pi — https://github.com/earendil-works/pi | (TypeScript; license not relied on) | IMITATED design only: durable state machine, checkpoint/resume, retry must change something. Rewritten in Python + SQLite; no code copied. |
| hermes-muse — https://github.com/xiaohei-info/hermes-muse (MIT, v0.5.4) | MIT (per internal proposal) | IMITATED lifecycle pattern only (goal dormancy, closure evidence required). NOT adopted as a whole (scope creep, untested on 0.23.5). No code copied. |
| hermes-superagent — https://github.com/AirKyzzZ/hermes-superagent (MIT) | MIT (per internal proposal) | IMITATED pattern only: watchdog + ledger. No code copied. |
| Unfinished-Bench — https://arxiv.org/abs/2611.17460v1 | n/a (paper) | RULES adopted as design constraints: env-doc rules become explicit guardrails before persistence; persistence without the policy plugin forbidden; compliance from audit log/state, not agent words. |
| prime-agent — https://github.com/PrimeIntellect-ai/prime-agent | CONFLICTING (README MIT vs repo NOASSERTION) — per proposal internal | IMITATED idea only (3-dimension budget + external quality gate). No code copied, no install. |

## What was NOT adopted (and why)

- **prime-agent, proactivity-hermes, KAIROS, prove-it, codex-task-watchdog,
  Deli AutoResearch**: license unclear or unverified → patterns only, per the attribution rule above.
- **hermes-muse (whole)**: scope creep, untested on 0.23.5 → lifecycle pattern only.
- **dagron / Tasked / takeln**: DAG engines — Mayo deliberately has no DAG engine.
- **Honcho**: AGPL — not used at all.

## mayo-memory — 0.3.29

All code in this plugin was **written fresh** (Python stdlib only).
No code was copied from community repos. What was used is the
**pattern** from the references below — patterns may be imitated;
code only where the license is clear. Recorded transparently per
source:

| Source | License | Used / imitated / changed |
|---|---|---|
| MemDream — github.com/Mamlesh18/MemDream | Apache-2.0 | **Pattern imitated:** ADD/SUPERSEDE/MERGE/NOOP decision per fact; `forget()` = retire (reversible). No code copied. |
| MemStrata — arxiv.org/abs/2606.26511 | Paper (not code) | **Rule imitated:** deterministic (subject, relation) key + verb; similarity thresholds FORBIDDEN (AUROC 0.59). |
| CtxVault — github.com/Filippo-Venturini/ctxvault | MIT | **Pattern imitated:** revise ≠ supersede; epoch-int timestamps (not offset text). No code copied. |
| memoryfield (Cal Paterson) via notesoup research | Design (not code) | **Schema adopted:** frontmatter created/updated/status/source/confidence/last_verified/supersedes/scope; 8 KB limit; ADR + rejected options. |
| hermes-memory-skills (nexus9888) | MIT | **Structure imitated only:** Light/Deep/REM + Phase 2.5 condensation. That skill writes via the `memory()`/`fact_store()` tools, NOT to a vault — so it was not installed; only its structure was imitated. |
| ScallopBot Memory / M5 Petit Memory | ScallopBot: license unverified; M5: Apache-2.0 | **Numbers imitated:** per-category half-life + retention formula. No code copied. |
| gbrain — github.com/garrytan/gbrain | MIT | **Evaluated, NOT adopted/installed** in v0.1 (needs Bun + Rust; a thin FTS5 index is enough). If ever used, as complementary retrieval, not a new provider. |
| MemPalace — github.com/MemPalace/mempalace | MIT | **Pattern imitated only:** verbatim (no summarising/paraphrasing on save). Not installed. |
| obsidian-skills (official Obsidian) | MIT | **Evaluated separately** as a vault skill layer (read/write/search). See the build report. Not a new provider. |
| Honcho | AGPL-3.0 | **NOT used.** Only its Dreamer pattern was imitated (background-reasoning queue → peer representation). AGPL does not fit a go-public repo. |
| Midas, neurostack, memory-decay-engine, NervaPack, CtxVault (partly), SuperLocalMemory | Unverified / AGPL-vs-Elastic discrepancy | **NOT used** — per the task prohibition. Only the Midas dual-store/forgetting architecture pattern is noted as a reference, with no code. |
| brainstack — github.com/criptogus/brainstack | MIT | **Pattern imitated:** typed memory + nightly dream cycle over a Markdown vault. No code copied. |
| Holographic + hermes-dreaming | — | Not used (the option-3a path; the option-1 provider is the active one). |

**No third-party dependencies.** `store.py`, `cli.py`,
`__init__.py` = 100% new code, MIT-licensed (this plugin).

## mayo-mining (now part of mayo-data 0.2.1)

All code in this plugin was **written fresh** (Python stdlib only).
No code was copied from community repos. What was used is the
**pattern** from the references below — patterns may be imitated;
code only where the license is clear.

| Source | License | Used / imitated / changed |
|---|---|---|
| mayo-memory (`plugins/mayo-memory/store.py`, this repo) | MIT (repo) | **Used directly:** `Store.remember()` / `Store.recall()` as ONE store; the dual-import + fail-loud `resolve_live_data_dir` pattern; the sibling-import bridge pattern from `mayo-executor/lessons_bridge.py`. |
| mayo-observe (`plugins/mayo-observe/policy.py`, this repo) | MIT (repo) | **Pattern imitated:** a deterministic gate before writing + fail-closed for the unknown. |
| Honcho / Hindsight | Honcho AGPL-3.0 | **NOT used.** Only the design lesson from an internal study: no silent decay without a date; recall must carry its date. |

## mayo-observe — 0.3.15

All code in this plugin was written fresh for the Mayo build. **No
code was copied from community repos.** Only PATTERNS (ideas) were
adopted, per the Package F proposal verdict. Transparent list per
source:

| Source | Source license | What was used |
|---|---|---|
| OPA (Open Policy Agent, CNCF) | Apache-2.0 | Architecture only: decision/enforcement separation (PDP vs PEP). No OPA server, no Rego. |
| hermes-standing (Marketplace, MIT, v0.1.3) | MIT | Tiered L0 read / L1 local write / L2 act / L3 trusted pattern + `promote_after`. Automatic promotion is deliberately NOT enabled (trust from pass counts is not proof a task was right). |
| permission-tiers (imperator-clawdius, MIT) | MIT | Pattern only: allow/ask/block tiers per tool in `pre_tool_call` + a local SQLite ledger. NOT used raw: tool name only (no argument bounds), fail-open hook errors, no hash-chain, no review UI. |
| toolwall (Faisal-Fayaz, 0 stars) | unverified | Pattern only: argument-level gating (not tool name), redacted decision log. NOT adopted raw (0 stars, TypeScript, needs a port). |
| Airlock (docs.airlock.bot) | product/docs (not code) | Grants pattern (one approval becomes a time-bounded allowance; default 15 min, max 24 h; policy still wins) + plans as an idea (plans were NOT built in v1). |
| Hermes Ledger (elyga408-oss, MIT) | MIT | Pattern only: hash-chain log + each approval bound to the exact call (`binds_seq`) + `verify` naming the first altered entry. |
| Guardian (via Reddit, repo not found) | unverified — do NOT adopt | Pattern only: approval must bind the exact payload hash + TTL, not the session. |
| hermes-guardian (Marketplace, v0.2.0) | unverified | Pattern only: deterministic, default block, `protected_paths`, append-only audit. |
| opencode-ai-approve | unverified | Pattern only (tiered judge) — NOT used: a judge means a model call per ask (cost + latency). |
| Governance SDK (AINative Studio, docs) | docs | Pattern only: PDP/PEP JSON first-match-wins + HITL TTL + hash-chain audit. |
| Tri-state fail-closed guard (Chinese article, 2026-11-09) | article | Pattern only: synchronous allow/deny/human in one call, fail-closed for unknown callers, only the payload hash persisted. |
| hermes-telemetry (nujovich, MIT, 817 tests) | MIT | NOT used in this module (budget enforcement, not per-action approval; it complements 7.2 rather than replacing it). Recorded so it is not mistaken for adopted. |
| mandate (Marketplace) | listing only | NOT used (least-privilege from observation needs an observation phase first; cron scope only). |

This plugin's own code: written fresh, MIT-licensed (see
`plugin.yaml`). No dependencies beyond the Python stdlib
(json/hashlib/sqlite3/re).

v0.2.0 changes (f3-ask, 2026-12-02): all new code (ask→block engine,
`grant_cli.py`, `allowed_write_roots` write bounds, `memory` reads →
allow). No code was copied from community repos; the patterns used
are recorded above (Airlock for manual grants; OPA for PDP/PEP).

## mayo-observe addendum: session lookup + lesson modules — patterns only

| Source | Source license | What was used |
|---|---|---|
| Session Find (djmango, MIT, 1 commit) | MIT | Pattern only: typed filter syntax (`in:`, `-in:`, `after:`, `before:`, `me:`, `repo:`), preview + neighbours, graceful degradation. NOT adopted raw (practically unmaintained — per the internal proposal verdict). |
| Hansard MCP (hansard.dev, managed product) | product/docs (not code) | Tool-spec pattern: `search_past_sessions` (repo/harness, time range, role, tool/command/file filters; keyword/meaning/hybrid modes) + `get_past_session` (transcript window around a hit). Keyword only in v1 (no semantics — no model calls). |
| funes (lynxline, Apache-2.0, Rust) | Apache-2.0 | Recall-architecture pattern: recall ≠ memory (the past stored as-is, no summarising/rewriting); write/read path separation; results = dated, verifiable quotes. NOT adopted (Rust + Lance are outside the Python/SQLite stack). |
| mcp-copilotcli-history (PyPI 0.1.0, Python) | unverified | Minimal tool-set pattern: `search_sessions` (full-text/regex), `list_recent_sessions`, `get_session_stats`, `get_session_conversation`. NOT adopted raw (very early release, no semantics). |
| session-recall (Skills Hub) | skill (text instructions) | Skill-discipline pattern: 4 invocation shapes, direct SQLite query fallback, LIKE fallback, UTC→local conversion, source filters — already used by the `mayo-session-search` skill since Phase 1; module 1 encodes its LIKE fallback. |
| Session Lens (abualnassr, MIT, v0.55.1) | MIT | Observability pattern: search + filters (`model:`, `failed:`, `tokens:>`), trace replay, activity calendar. NOT adopted (needs Desktop, very large, mostly outside 5.5). |
| Session Analyzer (tommulkins, MIT) | MIT | "Learn from sessions" pattern: FTS + snippets, recent/worst sort, per-session detail. NOT adopted (needs Desktop; cost/failure focus, not lesson extraction). |
| SQLite trigger + hash-chain pattern (Closegate, article) | article/pattern | Database-layer rejection-trigger pattern + hash-chain + a `verify` command — used by module 2 (and already by module 3 since Phase 1). |
| Hermes Ledger (elyga408-oss, MIT) | MIT | Already recorded above (module 3); the same pattern is reused by module 2 (hash-chain + `verify` naming the first altered entry) — rewritten, not imported, so module 2's failure path stays separate from module 3's. |

## mayo-observe addendum: anchor module — no third-party adoption

New code written from scratch (stdlib only). The `pre_llm_call`
pattern follows the example in Hermes' own documentation (not copied
code) — the same pattern builder B uses for recall injection in
mayo-memory. No new license needs recording.

## mayo-routing — 0.1.1

All code in this plugin was written fresh for the Mayo build. **No
code was copied from community repos.** Only PATTERNS (ideas) were
adopted. Transparent list per source:

| Source | Source license | What was used |
|---|---|---|
| hermes-skill-router (xXLODXx, MIT, v0.8.13, https://github.com/xXLODXx/hermes-skill-router) | MIT | Pattern only: deterministic routing (matrix + name/tag/description, 0-token topic-change detection, 3–6 candidate budget, JSONL audit, ~70-token context saving), whole-token matching, negation, `min(1, 6/df)` specificity, confidence squash, TTL catalog cache. **NOT adopted raw**: the upstream install was blocked by the execution-risk check in that round (see README.md § Upstream adoption) — not one line of upstream code was copied into this plugin; only the patterns read from the upstream README + `v2/selector.py`, `v2/render.py`, `v2/audit.py`, `__init__.py` were imitated. No fallback hint, no context rescue, no learning engine, no dashboard. |
| typesafe-skill-router (Marketplace, automation category) | listing only (implementation details not visible) | Pattern only: routing before the model call — one matching skill named in one line; no injection when nothing matches. |
| skill-dispatcher (internal proposal finding) | — | Pattern only: dispatch contract + mandatory logging — without a log, routing cannot be audited/learned from. Realised as a JSONL audit of every dispatch decision. |
| skill-router (lldwb, GPL-3.0) | GPL-3.0 — imitate the pattern only, never copy code | Routing-safety principle: when a result lands on a skill containing dangerous actions (delete / rewrite history / force), that skill's built-in confirmation requirement is carried over as-is — routing must not weaken the destination skill's confirmation requirement. Realised as: the router only names a skill; it grants no permission at all. |
| skill-router (ShenQingchuan, TypingMind) | — | Pattern only: "load only the selected" discipline (max 1 + 1 complementary; here a 3–6 budget in the hermes-skill-router style). |

This plugin's own code: written fresh, MIT-licensed (see
`plugin.yaml`). No dependencies beyond the Python stdlib.

## mayo-core — 0.2.9

Clean-room native implementation, stdlib only. No upstream code copied,
pasted, or installed; no third-party dependencies. The phase state
machine, context injection, and proactive-metrics designs are original
to this project.

## mayo-data — 0.2.1

Clean-room native implementation, stdlib only (corpus, mining, and
profile-scrape modules merged into one plugin; the mining attribution
section above still applies). No upstream code copied, pasted, or
installed; no third-party dependencies.
