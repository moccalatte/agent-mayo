# Mayo — an agent that has to prove it finished

**Something broke?** [docs/troubleshooting.md](docs/troubleshooting.md) ·
**Upgrading Hermes?** [docs/upgrading-hermes.md](docs/upgrading-hermes.md) ·
**Changes:** [CHANGELOG.md](CHANGELOG.md) ·
**Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md)

Mayo is a set of seven plugins and ten skills for
[Hermes](https://github.com/NousResearch/hermes-agent), the open-source
agent runtime. In plain terms, it is for you if you want an AI agent
that:

- **does not claim "done" without proof** — a task only counts as
  finished when an independent check finds the evidence (the file
  exists, the form receipt matches), not because the model said so;
- **remembers facts across sessions** — "remember I dislike spicy
  food" is stored as a dated claim in plain Markdown files on your
  disk, and corrections replace old facts instead of piling up
  contradictions;
- **asks before risky actions, but not before everything** — reading
  files and other safe, reversible steps run on their own; sending
  messages, buying things, deleting, installing software, or running
  arbitrary code stay blocked until you approve that exact action;
- **survives being interrupted** — kill the session or restart the
  machine mid-task and the task state is still there, instead of the
  agent starting over or pretending it finished.

A first conversation looks like this (illustrative, replies vary by
model):

```text
You:  hi, I just installed this. what can you help with?
Mayo: I'm Mayo, your personal agent on this account. I can track
      tasks across sessions, remember facts you ask me to keep,
      read/write files in the workspace, and check the evidence
      before calling a task done. I won't promise images, voice, or
      internet access until those tools are proven active in this
      session.
You:  remember I dislike spicy food. and make a shopping note in
      the workspace.
Mayo: Stored as a fact (correct it any time), and the shopping
      note is written — here is the evidence: <file path>.
```

(Replies follow your language; ask in Indonesian and Mayo answers
in Indonesian.)

> **Installing? Hand it to your agent.** If you already run an
> AI agent with shell access (Hermes, Muse, or similar),
> paste this one message and let it do the setup:
>
> ```text
> Install Mayo for me: clone https://github.com/moccalatte/agent-mayo.git,
> read its README fully, check the prerequisites, then follow the
> Install and Required configuration sections exactly. Verify with
> the "Verify it worked" commands and show me the output. Do not
> skip the required configuration, and ask me before anything that
> needs my API key or my approval.
> ```
>
> Prefer doing it yourself? The manual guide is below — it is the
> same steps your agent would follow.

## What it costs, and where your data goes

- **Mayo itself is free** (MIT, see [LICENSE](LICENSE)). The plugins
  make no network calls of their own and send no telemetry.
- **The model is not free by magic.** Hermes needs a model provider
  and usually an API key, which you get from that provider and pay
  for per token (some providers have free tiers; quality and privacy
  terms are theirs, not Mayo's). Mayo is token-hungry by design: the
  tested configuration loads the full tool catalog every turn (about
  81 tools on the author's profile, i.e. tens of thousands of tokens
  of tool descriptions per turn, most of it cacheable by providers
  that support prompt caching). Budget for that, or expect a free
  tier to run out.
- **Your data stays in files you own** — tasks, memory claims, and
  audit ledgers live under `~/.hermes/profiles/<profile>/` and
  `~/vault/mayo/` on your machine.
- **But the model provider sees the conversation.** Anything in
  context — your messages, file contents the agent reads, recalled
  memories, tool results — is sent to whichever model provider you
  configured, under their retention policy. Mayo cannot change that.
  Do not point it at secrets you would not paste into that provider's
  chat window, and read the provider's privacy terms before using a
  free tier for work data.
- **Browser skills act as you.** The optional browser/LinkedIn/
  Shopee skills drive a Chrome that is logged into your accounts.
  That is powerful and exactly as risky as it sounds; they are not
  installed working by default (see the skill table below).

## Status, honestly

- Personal project, built and run daily by its author. Tested against
  **Hermes v1.0.1** on Linux, Python 3.12 (CI also runs the test
  suite on Python 3.11). macOS should work — nothing is Linux-only in
  the plugins — but it is not the tested platform. **Windows is not
  supported**: install steps assume a POSIX shell, and several skills
  declare Linux only.
- 137 standalone test files (no Hermes needed to run them); the test
  code is roughly the same size as the production code. That proves
  the mechanisms behave as specified in isolation; it does not prove
  any particular model will use them well.
- The persona/character layer ships with a **default character**
  (calm right-hand executor, honest capability list, follows your
  language) and is yours to change in one file, `persona.yaml` at
  the profile root — see "Make Mayo yours" below. Mayo never
  touches your profile's own prompt files.
- Proactive messaging exists as mechanism + dry-run scoring with only
  a small supervised trial behind it. In practice: do not expect
  Mayo to message you first with useful things yet.
- Multi-day task durability is tested across session kills and
  gateway restarts — in practice, "the computer restarted mid-task,
  the task resumes" works; "weeks of unattended real use" is not yet
  proven.
- The browser skill depends on a separate ambient-browser MCP server
  that is not part of this repository (see the skill table).
- Single agent first, by design. Fleet/multi-agent operation is
  future work; there is no multi-user permission system.
- Approvals: there is no approve button in chat yet. Safe actions run
  automatically (below); gated actions need a human to run a small
  CLI command on the host. If that sounds like too much friction for
  your use, this is not ready for you yet — that is a real limitation,
  not a footnote.

## Before you install (prerequisites)

Mayo is plugins **for** Hermes, not a standalone app. You need, in
order:

| # | What | Where from | Notes |
|---|---|---|---|
| 1 | Linux or macOS machine | — | Windows not supported (above). |
| 2 | Python 3.11+ | your OS / python.org | Plugins are stdlib-only; no `pip install` chain. Tested on 3.12. |
| 3 | Hermes Agent v1.0.1 | [github.com/NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | Follow Hermes' own install docs first and get a plain Hermes chat working **before** adding Mayo. If stock Hermes cannot answer you, Mayo will not fix that. |
| 4 | A model + API key | your chosen provider | Configured in Hermes (`hermes setup` / `hermes model`), stored by Hermes in the profile's `.env`. Mayo never asks for your key. Expect per-token cost (above). |
| 5 | A Hermes profile | `hermes profile create mayo` | A profile is one agent identity with its own config, memory, and plugins, under `~/.hermes/profiles/<name>/`. Examples below use the name `mayo`; another name works for the plugins, with two caveats noted under Required configuration. |
| 6 | This repository | `git clone` it anywhere | You copy (or symlink) folders out of it; the clone itself is not the install. |

Check Hermes is reachable before continuing. The `hermes` binary is
often installed to `~/.local/bin/hermes`, which is not always on the
PATH of a non-login shell:

```bash
export PATH="$HOME/.local/bin:$PATH"   # add to ~/.bashrc / ~/.zshrc to keep it
hermes --version                       # expect: Hermes Agent v1.0.1 ...
```

If that prints "command not found", Hermes is not installed or not on
PATH — fix that first ([troubleshooting](docs/troubleshooting.md)).

## Install

All examples use the profile name `mayo`. If you chose another name,
replace `mayo` in the paths and `-p mayo` flags with yours.

```bash
# 0. From the root of your clone of this repository:
cd agent-mayo

# 1. Create the profile (skip if it already exists), and the folders
#    Mayo expects. mkdir -p is safe to re-run.
hermes profile create mayo
mkdir -p ~/.hermes/profiles/mayo/plugins \
         ~/.hermes/profiles/mayo/skills \
         ~/.hermes/profiles/mayo/scripts \
         ~/.hermes/profiles/mayo/workspace \
         ~/vault/mayo

# 2. Copy the plugins, skills, and cron scripts into the profile.
cp -r plugins/mayo-* ~/.hermes/profiles/mayo/plugins/
cp -r skills/mayo-*  ~/.hermes/profiles/mayo/skills/
cp scripts/mayo-memory-hourly.py scripts/mayo-memory-nightly.py \
   scripts/mayo-curator-daily.py scripts/mayo-observe-anchor.py \
   scripts/mayo-health-check.py \
   ~/.hermes/profiles/mayo/scripts/

# 3. Required configuration (explained below): full tool catalog.
hermes -p mayo config set tools.tool_search.enabled off

# 4. Enable the plugins. Order matters for one pair: mayo-observe
#    (approval policy) before mayo-executor, which refuses to persist
#    tasks until the policy plugin is active.
for p in mayo-observe mayo-core mayo-executor mayo-memory \
         mayo-routing mayo-council mayo-data; do
  hermes -p mayo plugins enable "$p"
done

# Note: enabling mayo-council may ask you to grant its declared
# llm.session_fork capability interactively — that prompt is Hermes
# asking, and the council's review fork needs it. A fresh profile
# created without --no-credentials also inherits the default
# profile's model/credentials; use --no-credentials plus
# `hermes -p mayo setup` if you want it isolated.

# 5. Restart the gateway so a running Hermes picks everything up.
#    (The gateway is Hermes' background service for messaging
#    platforms and scheduled jobs. If you never installed it as a
#    service, this command tells you so; a fresh `hermes -p mayo
#    chat` still loads the plugins.)
hermes -p mayo gateway restart
```

### Verify it worked

```bash
hermes -p mayo plugins list   # the seven mayo-* plugins: enabled
hermes -p mayo status         # expect: Model/Provider set, Gateway running
hermes -p mayo config get tools.tool_search.enabled   # expect: off
```

Then your first chat:

```bash
hermes -p mayo chat
# or one-shot:
hermes -p mayo -z "hi, who are you and what can you help with?"
```

Success looks like: the agent introduces itself as Mayo, lists only
capabilities that are actually active (no promised image/voice/
internet unless those tools are really loaded), and answers in your
language. A reply can take tens of seconds on a slow/free model —
that is the model, not a hang. If instead you get a generic
generic "AI assistant" answer with no mention of Mayo, the plugins are not
loaded: re-check steps 2–5 and
[troubleshooting](docs/troubleshooting.md).

## Required configuration (do not skip)

A fresh install that skips this section is **not** the configuration
that was tested. Each item says what breaks without it.

### Full tool catalog (`tool_search` off)

Step 3 above. Why: with tool search on, the model first sees short
tool summaries and must fetch full schemas before its first call; in
testing that made the agent describe tools instead of using them.
With it off, every tool's full schema is in context every turn. The
cost is real: tens of thousands of extra input tokens per turn
(mostly prompt-cacheable). That trade — reliability over token cost —
is the tested configuration. If you turn tool search back on, expect
different (worse, in our tests) first-call behaviour.

### Memory vault (`~/vault/mayo`)

mayo-memory stores claims as Markdown under `~/vault/mayo/` by
default, for every profile: `mayo` there is a vault namespace, not
your profile name, so do not rename it to match a differently named
profile. It is just a folder of Markdown — Obsidian can open it, but
Obsidian is not required. To use another path, set the plugin config
(`vault`) **and** add that path to `allowed_write_roots` in
`~/.hermes/profiles/mayo/plugins/mayo-observe/policy.json`, or writes
there will be gated.

### Scheduled jobs (dreaming, curator, anchor) — optional but expected

Memory consolidation ("dreaming": hourly triage of captured facts,
nightly merge/pin proposals), the skill curator's daily evidence
mining, and the audit anchor only run if you schedule them. They are
deterministic scripts — **zero model calls, zero token cost** — run
as Hermes cron `--no-agent` jobs. The script files must live in the
profile's `scripts/` folder (step 2). Create the jobs:

```bash
hermes -p mayo cron create "0 * * * *"  --name mayo-memory-hourly \
  --script mayo-memory-hourly.py --no-agent --deliver local
hermes -p mayo cron create "0 3 * * *"  --name mayo-memory-nightly \
  --script mayo-memory-nightly.py --no-agent --deliver local
hermes -p mayo cron create "0 4 * * *"  --name mayo-curator-daily \
  --script mayo-curator-daily.py --no-agent --deliver local
hermes -p mayo cron create "0 5 * * *"  --name mayo-observe-anchor-daily \
  --script mayo-observe-anchor.py --no-agent --deliver local
hermes -p mayo cron create "*/30 * * * *" --name mayo-health-check \
  --script mayo-health-check.py --no-agent --deliver local
hermes -p mayo cron list   # expect: five active jobs
```

Times are in the profile's timezone; adjust to taste. Without these
jobs nothing breaks loudly — memory proposals simply never get
generated, which is worse than an error. Caveat for non-`mayo`
profile names: the scripts default to profile `mayo` and read
`MAYO_PROFILE` from the environment; Hermes cron jobs do not set it
for you, so either name the profile `mayo` or arrange the variable.

### Claim-guard shell hook — optional

`agent-hooks/mayo-tab-claim-guard-v3.3.py` checks the agent's final
answers against actual tool-call traces (did it really close that
tab / save that fact?) and injects a correction next turn when a
claim has no evidence. It is a Hermes shell hook, registered in the
profile's `config.yaml`, not by copying a file. Add:

```yaml
hooks:
  post_llm_call:
    - command: "python3 /home/you/agent-mayo/agent-hooks/mayo-tab-claim-guard-v3.3.py"
      timeout: 10
  pre_llm_call:
    - command: "python3 /home/you/agent-mayo/agent-hooks/mayo-tab-claim-guard-v3.3.py"
      timeout: 10
```

(Use your real clone path.) Hermes asks for consent the first time a
shell hook runs; approve it interactively once, then restart the
gateway. `hermes -p mayo hooks list` shows what is registered. The
guard is fail-open by design: a guard bug must never wedge the agent.

### Skills: what each one needs

Copying `skills/mayo-*` installs all ten skill texts, but several
describe tools/accounts that are **not** in this repository. A skill
whose requirements you have not set up will fail when invoked; that
is expected, not a bug. Delete skill folders you do not want.

| Skill | Works from this repo alone? | Additionally needs |
|---|---|---|
| `mayo-executor` | Yes | mayo-executor plugin (installed above). |
| `mayo-memory-discipline` | Yes | mayo-memory plugin + vault folder. |
| `mayo-session-search` | Yes | Nothing (Hermes built-in session search). |
| `mayo-curator` | Yes | mayo-routing plugin; daily cron above for new proposals. |
| `mayo-council` | Yes | mayo-council plugin; spends model calls on review forks. |
| `mayo-mining` | Partly | mayo-data plugin; collecting from the web needs the browser stack below. |
| `mayo-social-search` | No | The `mayo-social-search` MCP server (source: `plugins/mayo-data/mcp_server.py`) registered under `mcp_servers` in the profile `config.yaml`, plus a corpus built by mining. Empty corpus = empty answers. |
| `mayo-browser` | No | A separate **ambient-browser MCP server** (not in this repo, no public install yet) registered as `ambient_browser` in `mcp_servers`, driving a persistent Chrome with CDP on `127.0.0.1:9222`, already logged into the sites you want used. |
| `mayo-linkedin` | No | Everything `mayo-browser` needs, plus a logged-in LinkedIn account. Read-only by policy: no posts, comments, DMs, or job applications. |
| `mayo-shopee` | No | Everything `mayo-browser` needs, plus Shopee / Shopee Affiliate accounts logged in. Read + affiliate-link creation only; no checkout. |

## Make Mayo yours (persona)

Mayo ships with a default character: a calm right-hand executor —
direct, numbers first, plain language, light humor, honest about
what is actually active, and following your language/register.
To change it, copy the example into your profile root and edit:

```bash
cp plugins/mayo-core/persona.example.yaml \
   ~/.hermes/profiles/mayo/persona.yaml
# edit name / user_address / register / language / humor /
# self_reference / verbosity / traits / custom_instructions
# no restart needed: edits apply from your next message
```

No file means the default character. An empty or broken file
never crashes Mayo: it falls back to the default and warns you
(`/core` shows the effective persona, its source, and any
warning; developers can run
`python3 plugins/mayo-core/cli.py persona`). Indonesian key
aliases (`nama`, `panggilan`, `bahasa`, `sifat`,
`instruksi_kustom`, …) are accepted. Persona governs **style,
not permission**: nothing in `persona.yaml` can loosen the
approval policy below.

## Approvals, in human language

Every tool call the agent makes passes mayo-observe's policy:

- **Runs on its own:** reading files/sessions, writing inside the
  profile workspace and vault, read-only shell commands (`ls`,
  `cat`, `git status`, …), listing cron jobs/processes, scratch
  files in `/tmp`. These "standing rules" are declared in
  `policy.json` with expiry dates, and every use is written to an
  audit ledger you can inspect (`observe_guard_list`,
  `observe_audit_tail` tools, or ask the agent).
- **Blocked until you approve that exact action:** sending anything
  externally (messages, browser actions on logged-in accounts),
  buying/generating paid media, deleting, installing software,
  `sudo`, network shell commands, arbitrary code execution, writing
  outside the workspace, reading credential-like files. Approval is
  a grant: a human runs `grant_cli.py` on the host for one exact
  call (tool + argument hash), valid 15 minutes by default. The
  agent cannot approve itself, and a grant for one call never
  authorises a different one. Exact commands:
  [docs/troubleshooting.md](docs/troubleshooting.md#blocked-by-policy).
- **Always denied:** unknown tools (including brand-new tools from a
  Hermes upgrade until you map them — see
  [docs/upgrading-hermes.md](docs/upgrading-hermes.md)), destructive
  shell patterns, writing to credential paths, skill-attack content.
  No grant opens these.
- **Kill switches (human-only, by editing `policy.json`):**
  `auto_approve.enabled=false` turns off the standing rules and
  returns to approve-everything-gated; `enabled=false` turns the
  whole policy off and allows everything — treat that like disabling
  a smoke alarm, because it is one.

## Architecture (for developers)

| Package | Plugin | Tools | What it does |
|---|---|---|---|
| Harness core | `mayo-core` 0.3.1 | 6 | Phase state machine (IDLE→COLLECT→PLAN→EXECUTE→VERIFY→REPORT), per-session state store, two-line context injection, cross-session resume, proactive metrics |
| A — Execution | `mayo-executor` 0.1.29 | 14 | Durable tasks on top of the built-in goal machine: intake gate, checkpoints, evidence-based completion contract, watchdog, loop breaker, grant requests |
| B — Memory + dreaming | `mayo-memory` 0.3.32 | 11 | Atomic claim store over a Markdown vault: deterministic ADD/SUPERSEDE/MERGE/NOOP/REVISE, FTS5 recall with zero model calls, deterministic dreaming proposals, audit hash-chain |
| C — Routing + curation | `mayo-routing` 0.1.4 | 8 | Deterministic skill routing (matrix + name/tag/description scoring) and a session-evidence curator with guarded apply — never auto-apply |
| D — Consensus | `mayo-council` 0.2.6 | 3 | On-demand three-role council + deterministic external verifier; APPROVE/REVISE/REJECT verdicts in a hash-chained ledger |
| E — Data | `mayo-data` 0.2.4 | 9 | Verbatim corpus, mining pipeline (collect → synthesize → store → recall), resumable profile-scrape planning |
| F — Observability + policy | `mayo-observe` 0.3.20 | 15 | Approval policy (mini PDP, fail-closed core), redacted decision ledger, TTL grants bound to one exact call, session/lesson lookup |

Skills (`skills/`): `mayo-browser`, `mayo-council`, `mayo-curator`,
`mayo-executor`, `mayo-linkedin`, `mayo-memory-discipline`,
`mayo-mining`, `mayo-session-search`, `mayo-shopee`,
`mayo-social-search` — requirements per skill in the table above.

Almost everything here is built on Hermes' official extension
surfaces — plugins, hooks, MCP, skills, and thin profile config — and
Hermes core is never patched. Two documented exceptions reach past
those surfaces, because no public API exists for them: mayo-executor
imports the private `hermes_cli.goals` module to drive the built-in
goal machine (four import sites, fail-soft to "unavailable" if an
upgrade moves it; a detector test pins the exact API surface — see
Tests), and session search / memory triage read the profile
`state.db` directly with read-only SQL (`mode=ro` + `query_only`,
never written). Plugins also use the host's
`plugins.plugin_storage.plugin_data_dir` helper for profile-scoped
data dirs. A Hermes upgrade can break those couplings without
breaking any upstream compatibility promise; that risk is accepted
and tripwired, not hidden. The five profile files (`SOUL.md`,
`AGENTS.md`, `USER.md`, `IDENTITY.md`, `MEMORY.md`) are never touched
or dirtied; they stay reserved as the operator's own prompt layers.
Wherever a mechanism can be deterministic (state machines,
hash-chained ledgers, claim ADD/SUPERSEDE/MERGE/NOOP decisions,
routing scores), it is — model calls are spent on judgment, not
bookkeeping.

Design rules that hold across all of it:

- **No false done.** A completion claim is `verified` only when an
  independent postcheck finds the evidence; prose alone is downgraded
  to `reconciled`. Lessons are recorded as success only from verified
  work.
- **Fail closed (policy core).** Unknown tools, broken policy, and
  expired grants deny; grants are issued by a human through a local
  CLI, bound to one exact call (tool + argument hash), and never by
  the agent. A few peripheral guards are deliberately fail-open so a
  guard bug cannot wedge the agent — the executor fence/breaker, the
  mayo-core pre-write gate, the mayo-data `_session_id` injection
  hook, and the overwrite-skeleton guard for string-form batches —
  each documented at its call site; the policy decision itself never
  fails open. `policy.enabled=false` is a human kill switch that
  allows everything; treat it like one.
- **Durable by default.** Task, memory, and ledger state live in
  plugin-owned SQLite/JSONL with hash chains, so a killed session or
  a restarted gateway resumes instead of duplicating or forgetting.
- **Deterministic first.** Routing, memory consolidation, curation
  classification, and dreaming proposals run without model calls; the
  model is asked only where judgment is actually needed.

Each plugin's `plugin.yaml` documents its tools, hooks, and
`config_schema` (every module can be toggled off independently;
`config_schema: {}` means the plugin deliberately reads no profile
config — mayo-core and mayo-observe, whose switches live in
`persona.yaml` (character only) and `policy.json` respectively). Plugins derive every live path from the
profile they are installed in (no profile name is baked in);
standalone pieces that run outside a profile layout — the
social-search MCP server, the cron scripts in `scripts/` — take the
profile from `MAYO_PROFILE` (or an explicit DB path) and fail loud
rather than guess when several profiles have data.

## Update, uninstall, rollback

**Update Mayo:** pull the new clone, re-copy the plugin/skill/script
folders over the profile copies (step 2), restart the gateway, and
check [CHANGELOG.md](CHANGELOG.md) for anything that needs a config
change. Your data (tasks, memory, ledgers) lives outside the plugin
folders, in `plugin-data/` and the vault, and is not overwritten by
re-copying code. Back up `~/.hermes/profiles/mayo/` and `~/vault/mayo`
before updating anyway — it is your agent's memory.

**Compatibility:** the plugin set is tested as a set against Hermes
v1.0.1. Plugin versions are independent semver-ish counters (see
[CHANGELOG.md](CHANGELOG.md) for the scheme and the compatibility
matrix); upgrade the set together unless a changelog entry says a
single plugin is safe alone. `mayo-executor` requires
`mayo-observe >=0.3.1,<0.4.0`, enforced by its manifest.

**Rollback:** keep the previous clone (or `git checkout` the previous
commit), re-copy the folders, restart the gateway. Plugin data
formats are append-mostly SQLite/JSONL; a rollback across a changelog
entry that mentions a data migration needs the backup instead.

**Uninstall:** disable, then delete, per plugin — data stays until
you delete it:

```bash
for p in mayo-observe mayo-core mayo-executor mayo-memory \
         mayo-routing mayo-council mayo-data; do
  hermes -p mayo plugins disable "$p"
done
hermes -p mayo gateway restart
# then, only if you also want the code and skills gone:
rm -rf ~/.hermes/profiles/mayo/plugins/mayo-* \
       ~/.hermes/profiles/mayo/skills/mayo-*
# your tasks/memory/ledgers remain in plugin-data/ and ~/vault/mayo
# until you delete those folders yourself.
```

Also remove the four cron jobs (`hermes -p mayo cron list`, then
`cron remove <id>`) and the shell-hook entries if you added them.

**Reporting problems:** this is a personal project without a support
desk. If you got it from a public repository, open an issue there
with: Hermes version (`hermes --version`), the plugin versions
(`hermes -p mayo plugins list`), what you ran, what you expected,
what happened, and the exact error text. Check
[docs/troubleshooting.md](docs/troubleshooting.md) first — the common
failures are documented there with their fixes.

## Tests (who needs them)

If you just installed Mayo to use it, you do not need to run tests.
They are for contributors, and for anyone verifying a Hermes upgrade
(see [docs/upgrading-hermes.md](docs/upgrading-hermes.md)).

Every test file is standalone (stdlib `unittest`, synthetic package
loading, temp dirs — no Hermes, no network; two files parse YAML
with PyYAML when available and skip, labelled, without it — CI
installs PyYAML so they really run there):

```bash
python3 plugins/mayo-executor/tests/test_executor.py   # one file
# or all of them:
for f in plugins/*/tests/test_*.py skills/*/tests/test_*.py \
         agent-hooks/tests/test_*.py scripts/tests/test_*.py; do
  python3 "$f" >/dev/null || echo "FAIL $f"
done
```

Lint/format: `ruff check --config ruff.toml .` and
`ruff format --config ruff.toml --check .` (install the pinned
version with `pip install ruff==0.17.6`), plus `python3
scripts/repo_gate.py` (root/plugin README counts and versions,
manifest-vs-code tools/hooks, PLUGIN_VERSION, required docs,
oversized tracked files). CI runs all of it, tests included, on
Python 3.11 and 3.12. One test is special:
`plugins/mayo-executor/tests/test_goal_backend_detector.py` pins the
private `hermes_cli.goals` surface and can only speak where Hermes is
installed — in CI it reports SKIPPED (explicitly labelled not-a-pass
in the job summary), and after every Hermes upgrade it must be run on
the host with `MAYO_DETECTOR_REQUIRE_HERMES=1`, where a skip is a
failure.

## Repository layout

- `plugins/` — the seven plugins above, each with `plugin.yaml`,
  `README.md`, `CHANGELOG.md`, and `tests/`
- `skills/` — agent skills (SKILL.md + tests where applicable)
- `scripts/` — cron entry points, the repo gate, and the policy
  tool-inventory diff (`policy_tool_diff.py`)
- `agent-hooks/` — shell hooks (see its README for which version is live)
- `docs/` — [troubleshooting](docs/troubleshooting.md),
  [reliability/alerting/retention/cost](docs/reliability.md),
  [plugin contracts](docs/plugin-contracts.md), and the
  [Hermes upgrade checklist](docs/upgrading-hermes.md)
- `LICENSES.md` — third-party attribution and clean-room notes

## License

MIT — see [LICENSE](LICENSE). Third-party attribution and pattern credits
are collected in [LICENSES.md](LICENSES.md).
