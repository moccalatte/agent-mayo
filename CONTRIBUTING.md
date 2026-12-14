# Contributing

Mayo is a personal project run daily by its author. Contributions
are welcome; so are honest bug reports. This page is the short
version of how the repo works so a first change does not bounce off
undocumented rules.

## Ground rules (non-negotiable)

- **Never patch Hermes core**, and never touch the five profile
  files (`SOUL.md`, `AGENTS.md`, `USER.md`, `IDENTITY.md`,
  `MEMORY.md`) — they are the operator's prompt layers. Behaviour
  goes in plugins, hooks, MCP, skills, or thin profile config. The
  two existing exceptions (private `hermes_cli.goals` import,
  read-only `state.db` SQL) are documented in the README; do not add
  a third without a detector test and a README update in the same
  change.
- **Policy fails closed.** Unknown tools deny, ask means block,
  grants are human-issued for one exact call, deny is never
  grantable, and send/purchase/delete are never auto-approved. A
  change that widens what runs without a human needs tests proving
  the boundary, not just the happy path.
- **No false done.** Completion is `verified` only with independent
  evidence; prose alone is `reconciled`. Do not weaken a postcheck
  to make a test pass.
- **Deterministic first.** If bookkeeping can be code, it is code;
  model calls are for judgment. Cron scripts stay `--no-agent`
  compatible (zero model calls) unless the change is explicitly
  about that.
- **Stdlib only** in plugins. One optional PyYAML cross-check exists
  in mayo-memory, used only when importable; do not add hard
  dependencies.
- **No secrets, ever:** no API keys, tokens, real account ids, or
  personal paths/hostnames in code, tests, fixtures, or docs. Test
  fixtures use temp dirs and invented names.
- **Profile-agnostic:** derive paths from the active profile
  (env/layout/`plugin_data_dir`), never bake in a profile name. The
  `~/vault/mayo` namespace is the one documented exception.

## Making a change

1. Find the plugin: `plugins/mayo-*/`, each with `plugin.yaml`,
   `README.md`, `CHANGELOG.md`, `tests/`. Skills live in `skills/`,
   cron entry points and repo tooling in `scripts/`.
2. Write or update tests first where behaviour changes. Every test
   file is standalone (stdlib `unittest`, temp dirs, no Hermes, no
   network; two files use PyYAML when available and skip labelled
   without it, CI installs it):
   `python3 plugins/<plugin>/tests/test_<x>.py`.
3. Bump the plugin version (PATCH for any shipped change; see the
   scheme in [CHANGELOG.md](CHANGELOG.md)) in all four places:
   `plugin.yaml`, the code constant, the plugin README, and the root
   README table — plus a dated entry in the plugin `CHANGELOG.md`.
   `scripts/repo_gate.py` checks the agreement; run it.
4. If you add a tool: register it in code, `provides_tools`, the
   README tool count, **and** map it in
   `plugins/mayo-observe/policy.json` — an unmapped tool is denied
   by Mayo's own policy. `scripts/policy_tool_diff.py` and its tests
   guard this.
5. If you change user-facing behaviour, update the root README in
   the same change. Docs drift is a bug here; the repo gate checks
   the surface it can.
6. Run the gates before sending:

   ```bash
   pip install ruff==0.17.6 pre-commit==4.3.0   # pinned versions
   ruff check --config ruff.toml .
   ruff format --config ruff.toml --check .
   python3 scripts/repo_gate.py
   for f in plugins/*/tests/test_*.py skills/*/tests/test_*.py \
            agent-hooks/tests/test_*.py scripts/tests/test_*.py; do
     python3 "$f" >/dev/null || echo "FAIL $f"
   done
   ```

   Or install the hooks once (`pre-commit install`) and let them
   run per commit. CI runs the same checks on Python 3.11 and 3.12,
   plus a secrets scan. The Hermes-coupling detector cannot pass in
   CI (no Hermes installed) and is labelled not-a-pass there; run it
   on a Hermes host after touching executor/goal code — see
   [docs/upgrading-hermes.md](docs/upgrading-hermes.md).

## Style notes

- Ruff config is deliberately minimal (`ruff.toml`, target py311,
  line length 88). Complexity rules are intentionally off: large
  store modules are an accepted shape; do not contort code for lint.
- Default text is English: code comments, docstrings, docs,
  persona defaults, and user-facing strings. Runtime replies follow
  the user's language, and Indonesian matching patterns / persona
  aliases stay as functional input handling. Do not mass-translate
  existing code in an unrelated change.
- Explain *why* in comments, including the alternative you rejected
  for policy/security decisions. Future readers audit those calls.

## Reporting bugs

Include Hermes version, plugin versions
(`hermes -p mayo plugins list`), exact command/prompt, expected vs
actual, and exact error text. Check
[docs/troubleshooting.md](docs/troubleshooting.md) first. Never paste
API keys or `.env` contents.
