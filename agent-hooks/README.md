# agent-hooks

Hermes hooks that check agent claims against evidence traces.

## Claim guard versions

Three versions of the tab/claim guard are kept on purpose — do not
delete the older ones:

- `mayo-tab-claim-guard-v3.3.py` — the live version. Evidence is built
  only from tool-call traces (`tool_calls` + `tool_name`), never from
  the full conversation history, so prompt/injection text that merely
  mentions evidence tools cannot satisfy a claim.
- `mayo-tab-claim-guard-v3.2.py` — regression control for
  `tests/test_guard_v33.py`. Run the test with the `v32` argument to
  check this copy: tests 2/4/5/6/7 are expected to FAIL here, which is
  what proves the v3.3 evidence change actually catches the defect.
- `../scripts/mayo-tab-claim-guard-v3.1.py` — replay fixture module for
  `../scripts/tests/test_m3_reconcile.py`, which imports it to replay
  recorded turns through the guard logic offline.

## Tests

```bash
python3 tests/test_guard_v33.py        # v3.3, must pass
python3 tests/test_guard_v33.py v32    # v3.2 control, tests 2/4/5/6/7 must fail
```

## Registering the live guard (v3.3)

The guard is a Hermes shell hook; copying the file does not enable
it. Register it in the profile's `config.yaml`
(`~/.hermes/profiles/<profile>/config.yaml`), with your real clone
path:

```yaml
hooks:
  post_llm_call:
    - command: "python3 /home/you/agent-mayo/agent-hooks/mayo-tab-claim-guard-v3.3.py"
      timeout: 10
  pre_llm_call:
    - command: "python3 /home/you/agent-mayo/agent-hooks/mayo-tab-claim-guard-v3.3.py"
      timeout: 10
```

`post_llm_call` checks the final answer against tool-call traces and
records a flag on mismatch; `pre_llm_call` injects the correction
into the next turn (a shell hook cannot rewrite an answer already
sent). Hermes asks for consent the first time a shell hook runs —
approve interactively once, then restart the gateway
(`hermes -p <profile> gateway restart`). Verify with
`hermes -p <profile> hooks list`. The guard is fail-open: errors are
swallowed and it always exits cleanly, so a guard bug cannot wedge
the agent. Audit log:
`~/.local/share/browser-tools/hook-tab-claim-guard.log`.
