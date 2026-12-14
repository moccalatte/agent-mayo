# Upgrading Hermes with Mayo installed

Mayo is tested as a set against **Hermes v1.0.1**. Hermes upgrades
are where this kind of plugin set breaks: new tools appear (and are
denied until mapped), private APIs move, config keys change. This
checklist turns an upgrade into a verified procedure instead of a
surprise. Work through it in order; do not skip the detector or the
tool diff.

## Before upgrading

1. **Back up.** Copy `~/.hermes/profiles/mayo/` and `~/vault/mayo/`
   somewhere safe. That is the agent's tasks, memory, and audit
   ledgers.
2. **Note current versions:** `hermes --version` and
   `hermes -p mayo plugins list`.
3. **Read the Hermes release notes** for: new/renamed tools, config
   migrations, plugin API changes, and anything touching
   `hermes_cli.goals` (mayo-executor imports that private module —
   see README Architecture) or the profile `state.db` schema
   (session search reads it read-only).

## Upgrade

4. Upgrade Hermes by its own documented path (`hermes update` or
   your install method). Do not upgrade Mayo plugins in the same
   step; one variable at a time.
5. Restart the gateway: `hermes -p mayo gateway restart`, then
   `hermes -p mayo status` — gateway running, model/provider still
   set, cron jobs still listed (`hermes -p mayo cron list`).

## Verify the couplings

6. **Goal-backend detector** (the private-API tripwire). CI cannot
   run this — it has no Hermes — so the host run is the only proof:

   ```bash
   MAYO_DETECTOR_REQUIRE_HERMES=1 \
   MAYO_DETECTOR_HERMES_PATH=~/.hermes/hermes-agent \
   python3 plugins/mayo-executor/tests/test_goal_backend_detector.py
   ```

   With `REQUIRE=1` a skip is a failure. If it fails, mayo-executor's
   goal integration is broken against the new Hermes: tasks may
   degrade to "unavailable" (fail-soft) rather than crash. Do not
   paper over it; check for a Mayo update, or roll Hermes back.

7. **Tool inventory diff.** mayo-observe denies any tool missing
   from `policy.json` (unknown = deny). New Hermes tools are
   therefore dead until a human maps them — correctly, but silently.
   Diff the new inventory against the policy:

   ```bash
   # Best-effort scan of the Hermes checkout:
   python3 scripts/policy_tool_diff.py \
     --hermes-src ~/.hermes/hermes-agent

   # Or feed an exact inventory (one name per line, or JSON):
   python3 scripts/policy_tool_diff.py --inventory tools.txt
   ```

   Exit code 2 means unmapped tools exist. For each one, read what
   the tool actually does, then add it to `tools` in
   `~/.hermes/profiles/mayo/plugins/mayo-observe/policy.json` (and
   the repo copy) with a tier:

   | Tier | Decision | For |
   |---|---|---|
   | `read` | allow | provably no side effects |
   | `write_local` | allow | writes only its own plugin store/workspace, validated + audited |
   | `spin` | ask (blocked without grant) | state changes, scheduling, delegation |
   | `shell` | ask | arbitrary execution |
   | `send` | ask | anything leaving the machine / acting on accounts |
   | `purchase` | ask | spending money / paid generation |
   | `delete` | ask | destruction |
   | *(absent)* | deny | not yet understood — the safe default |

   The script suggests a conservative tier from the name; a name is
   not evidence. Never map a tool `read`/`write_local` on a guess,
   and never add a send/purchase/delete tool to the auto-approve
   standing rules. Names in policy but missing from the inventory
   are listed too — usually MCP tools or legacy aliases
   (`cronjob`, `process`); check for upstream renames before
   removing anything. `memory` is absent by design (its tier is
   decided by the `action` argument); `send_message` is mapped
   explicitly to `send` even though Hermes v1.0.1 exposes no such
   agent tool, so a future core exposing it is gated from day one.

8. **Config check:** `hermes -p mayo config get
   tools.tool_search.enabled` still prints `off` (a config migration
   resetting it changes first-call behaviour and token cost).
   `hermes -p mayo hooks list` still shows your shell hooks if you
   registered any; re-approve consent if Hermes asks.

9. **Smoke chat** (stand-in, no real work): ask who it is and what
   it can do; expect Mayo identity, honest capabilities, your
   language. Then one safe action (read a file) should run without
   a grant, and one gated action (e.g. asking it to install a
   package) should block with a policy message, not execute.

10. **Cron:** `hermes -p mayo cron list` — four jobs active, next
    runs sane. After the next scheduled hour, confirm a run
    succeeded (`cron runs`).

## If something broke

- Detector red or plugins failing to load: roll Hermes back first
  (your backup + previous version), then investigate. Mayo data
  formats do not change during a Hermes upgrade, so rollback is
  safe.
- Only new tools denied: that is step 7 working as designed; map
  them deliberately.
- Everything suddenly needs grants: check `auto_approve` in
  `policy.json` (enabled, rules unexpired) — an upgrade should not
  touch it, but verify before assuming.
- Record what you found in the changelog/issue with both version
  numbers; "broke after upgrade" without versions helps no one.
