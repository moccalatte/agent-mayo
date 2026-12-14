# Troubleshooting / FAQ

Common failures, what they mean in plain language, and the way out.
Error texts are quoted as they currently appear — some are in
Indonesian, some in English, some name internal flags. That mix is a
known wart being cleaned up separately; this page documents what
exists today so you are never stuck decoding it alone.

First checks for almost everything:

```bash
export PATH="$HOME/.local/bin:$PATH"
hermes --version
hermes -p mayo status
hermes -p mayo plugins list
```

## `hermes: command not found`

Hermes is not installed, or its binary (`~/.local/bin/hermes`) is not
on your shell's PATH — common in non-login shells, cron, and SSH
one-liners. Fix: `export PATH="$HOME/.local/bin:$PATH"` and add that
line to `~/.bashrc` / `~/.zshrc`. If `~/.local/bin/hermes` does not
exist at all, install Hermes first (see README prerequisites); Mayo
cannot run without it.

## The agent answers as a generic "asisten AI", no mention of Mayo

The plugins are not loaded in that session. Check, in order:

1. Folders actually copied: `ls ~/.hermes/profiles/mayo/plugins/`
   shows seven `mayo-*` folders.
2. Enabled: `hermes -p mayo plugins list` shows them `enabled`.
   Enable order matters once: `mayo-observe` before `mayo-executor`.
3. You are chatting with the right profile: `hermes -p mayo chat`,
   not a bare `hermes chat` (which may be another profile).
4. A gateway that was already running needs
   `hermes -p mayo gateway restart` to pick up new plugins.

## BLOCKED by policy

What it means: mayo-observe stopped one tool call before it ran.
This is the approval system working, not a crash. The block message
names the tool and the reason; the classes are:

- **Ask-tier (approvable):** sending externally, browser/computer
  actions on logged-in accounts, buying/generating paid media,
  deleting, installing, `sudo`, network shell, arbitrary code,
  writing outside the workspace/vault, reading credential-like
  files. Safe classes (reads, workspace writes, read-only shell,
  `/tmp` scratch) already run automatically under standing rules —
  if one of those blocked, read the reason: it usually names the
  exact thing that made it unsafe (a redirect, a secret-looking
  path, a non-read-only flag).
- **Deny-tier (never approvable):** unknown tool, destructive shell
  pattern, writing to a credential path, skill-attack content. No
  grant opens these. An unknown tool after a Hermes upgrade means
  the new tool needs mapping first — see
  [upgrading-hermes.md](upgrading-hermes.md).

Approving an ask-tier call is a **grant**: a human, on the host,
authorises one exact call (tool + argument hash) for 15 minutes by
default. The agent cannot do this for itself, by design.

```bash
# See what is waiting and what grants are live:
python3 ~/.hermes/profiles/mayo/plugins/mayo-observe/grant_cli.py list

# Grant one exact shell command (type it yourself; check it first):
python3 ~/.hermes/profiles/mayo/plugins/mayo-observe/grant_cli.py \
  grant --tool terminal --shell-command "pip install requests"

# Or grant by the hash shown in the block message / ledger.
# Check the transcript first: the hash alone does not tell you
# what you are approving.
python3 ~/.hermes/profiles/mayo/plugins/mayo-observe/grant_cli.py \
  grant --tool terminal --hash <sha256-64hex>
```

Then ask the agent to retry; the same call now passes, a different
call still blocks. Pending grant requests expire on their own after
7 days; expiry never grants anything.

If everything blocks, including `ls`: check the standing rules are
on and unexpired — ask the agent for `observe_guard_list`, or read
`auto_approve` in
`~/.hermes/profiles/mayo/plugins/mayo-observe/policy.json`
(`enabled: true`, each rule's `valid_until` in the future). The
human kill switch `auto_approve.enabled=false` deliberately returns
to approve-everything-gated; `enabled=false` disables the policy
entirely and allows everything — do not leave it off.

## `browser busy`

The browser stack allows one exclusive tab/session at a time; another
session (or a stale lock from a crashed one) holds it. Wait for the
other session to finish, or close its tab. If nothing is actually
browsing and it stays busy, the ambient-browser MCP server or its
Chrome may be wedged: check Chrome is running with CDP on
`127.0.0.1:9222`, restart the MCP server / gateway, and retry. Also
confirm the skill's prerequisites exist at all — `mayo-browser`,
`mayo-linkedin`, and `mayo-shopee` need the separate ambient-browser
MCP server registered in the profile `config.yaml` plus a logged-in
Chrome; without them the skill cannot work and errors will look
like browser failures. See the skill table in the README.

## Skill fails / "tool not found" for browser or social search

Almost always a missing prerequisite, not a broken skill: the MCP
server is not registered under `mcp_servers` in
`~/.hermes/profiles/mayo/config.yaml`, Chrome is not running/logged
in, or the social corpus is empty because nothing has been mined
yet. Check `hermes -p mayo status` and the skill table in the
README. Deleting skill folders you do not use is supported and
removes the temptation to invoke them.

## `task tidak ditemukan` ("task not found")

Indonesian for: the task id the agent (or you) referenced does not
exist in mayo-executor's store — wrong id, a task from another
profile, or a task that was never started. Ask the agent to list
current tasks (`mayo_task_status`) and use an id from that list.
Tasks are per-profile; a task started under another profile is
invisible here.

Other Indonesian error texts you may meet, translated:

| Text | Means | Do |
|---|---|---|
| `task tidak ditemukan` | task id not found | list tasks, use a real id |
| `sync butuh 'event' atau 'task_status'` | internal sync call missing its event | agent-side bug; report with transcript |
| `bridge menolak string-form` | batch tool call in a rejected format | agent should retry in array form |
| `mayo-observe tidak tersedia — pelajaran tidak tercatat` | observe plugin unavailable, lesson not recorded | check mayo-observe enabled; work itself is unaffected |
| `resume ditolak` | resume refused (stale/foreign session) | start fresh or resume a listed session |
| `confirm_token invalid: wrong, expired, …` | one-time confirmation token wrong/expired | re-request the action to get a fresh token |
| `lessons.enabled=false` | lesson lookup switched off in executor config | expected if you turned it off; re-enable in plugin config if not |

## Audit verify says `ok=false`

`observe_audit_verify` / the audit CLI verify a hash chain: every
entry hashes the previous one, so edits and deletions show up as a
break. `ok=false` names the first broken entry. Two very different
situations:

- **A break at an old entry, everything after it consistent:** this
  can be a known historical break (the author's own ledger has one
  from before cross-process locking was added; history is
  deliberately not rewritten to hide it, so overall `ok` stays
  false forever on that install). It means "this old segment cannot
  be proven intact", not "something is wrong right now". Check
  whether new entries still verify against the latest anchor
  (`observe_auditlog_anchor_verify`).
- **A new break, or verify failing at the newest entries:** treat it
  seriously — something modified or truncated the ledger. Stop,
  back up `plugin-data/mayo-observe/`, and investigate before
  trusting audit output. Do not "fix" it by editing the DB.

A fresh install should verify clean; if yours does not and you have
no known historical break, that is the second case.

## Memory proposals never appear / dreaming does nothing

Dreaming, curator mining, and the audit anchor are cron jobs you
must create (README, Required configuration). Check
`hermes -p mayo cron list` shows the four jobs active and
`hermes -p mayo cron runs` shows recent successful runs. The script
files must be in `~/.hermes/profiles/mayo/scripts/`. For a profile
not named `mayo`, the scripts need `MAYO_PROFILE` set — Hermes cron
does not set it, which is a known caveat; naming the profile `mayo`
avoids it.

## Replies are very slow

Usually the model: a free/slow provider plus the full tool catalog
every turn (tens of thousands of tokens) is simply slow, and a
first reply taking 30–90 seconds has been observed on free tiers.
Mayo's deterministic parts (memory recall, routing, dreaming) make
no model calls. Options: a faster/paid model, a provider with prompt
caching, or accepting the latency. Turning `tool_search` back on
reduces tokens but changes first-call behaviour for the worse in our
tests — a trade, not a fix.

## Persona edit does not take effect / wrong name or tone

Persona is injected per turn, so an edit to
`~/.hermes/profiles/<profile>/persona.yaml` applies from your
next message — no restart. If it does not, check the file is at
the profile root (not inside the plugin folder) and run `/core`:
it shows the effective persona, its source file, and any config
warning. Offline check, no Hermes needed:

```bash
python3 plugins/mayo-core/cli.py persona \
  --path ~/.hermes/profiles/mayo/persona.yaml
```

An empty or broken `persona.yaml` is not an error: Mayo falls
back to the default character and the warning tells you which
line/field was rejected. Persona changes style only — if an
action is still blocked by policy after a persona edit, that
is the gate working as designed (see BLOCKED by policy).

## Still stuck

Collect: `hermes --version`, `hermes -p mayo plugins list`, the exact
command/prompt, the exact error text, and what you expected. Check
the README's reporting section. Never paste API keys, `.env`
contents, or grant hashes you have not checked into a public issue.
