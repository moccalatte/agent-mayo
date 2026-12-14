# mayo-council — on-demand consensus

**Version:** 0.2.6

A browsing agent finds many valuable posts, but not all of them are
worth keeping. The council is a second opinion before the agent stores
or acts on an insight: three roles judge it, an external verifier
checks the evidence, one verdict comes out, and the verdict is
recorded.

```text
browse -> mining_collect -> mining_synthesize -> council_review (gate)
       -> mining_store only on an APPROVE verdict
```

## When to call it (on demand, not every turn)

- Before storing a mined/browsed insight (`mining_store`, memory
  writes).
- Before acting on a finding that leads to an outward action (post,
  comment, send).
- Before presenting curation criteria or judgements to the user (what
  is worth posting). "Just judge it, do not post yet" is not an
  exception: presenting the judgement is itself the gated step.
- Whenever the agent is unsure whether a claim is actually valuable or
  true.

Do **not** call it for light reading, answering from memory, or trivial
tasks.

Several layers make sure the agent actually calls it, because a tool
that is merely visible tends to be skipped in favour of self-
verification: a usage skill (`skills/mayo-council/SKILL.md`), a
`council_review` tool description that states the required order
(before `mining_store`) and forbids substituting self-verification, a
static system-prompt anchor (`register_system_prompt_section`, id
`mayo-council-gate`, fail-soft), and a `pre_llm_call` nudge that
detects feed-curation requests in the user message
(`is_curation_request`, deterministic; "skill curation" is excluded
because that belongs to the curator) and injects a one-line
"council_review first, per candidate" context once per session.

## Members

| Role | Question |
|---|---|
| Pragmatist | Is this insight useful and worth storing? |
| Skeptic | Is the evidence sufficient? Holds a **veto** on evidence. |
| Contrarian | What could be wrong — duplicate, hearsay, gossip, empty question? |

The **external verifier** checks evidence outside the proposing agent
and outside the claim itself, in layers:

1. **Deterministic evidence gate (code):** V1 the quote really supports
   the claim (content-word overlap >= 0.30), V2 the URL is https and
   its host matches the platform, V3 a date exists, is not in the
   future, and is at most 1 year old, V4 the source is attributed
   (author + known platform).
2. **Memory cross-check:** the claim is compared with stored claims via
   `ctx.dispatch_tool` to `memory_recall`; a stored claim covering
   >= 60% of the new claim's content words counts as a duplicate.
   Fail-soft when dispatch is unavailable.
3. **Independent fork:** one `ctx.fork_session` per turn (capability
   `llm.session_fork`, token spent in `post_llm_call`, no transcript
   writes). The fork deliberates as all three roles and returns JSON
   votes, tallied by the same `decide()`. One token buys one fork, so
   there is one fork per turn, not three parallel role forks. The fork
   verdict amends the same ledger entry (same `verdict_id`,
   `kind="fork"`); nothing downstream changes shape.

The three deterministic role votes are computed in code from the gate
results — they are not three model calls. The fork is the model-backed
second opinion on top. Verdicts are advisory in the sense that the
agent must obey them (REJECT = do not store), and `mining_store`
enforces them mechanically (below). An ignored verdict stays visible
in the ledger; it never passes silently.

## Fork, cross-check, and store enforcement

**Independent fork (one per turn).** `council_review` returns a
deterministic **provisional** verdict (`fork_status: pending`) and
queues a fork. The `post_llm_call` hook at the end of the turn spends
the token on the oldest queued fork for that session, waits with a
bound (default 150 s), and amends the ledger entry (same
`verdict_id`, `kind="fork"`); the fork verdict is final. If the fork
fails (no token, timeout, non-JSON result), the deterministic verdict
stands and is recorded as `fork_status: failed`. This needs the
`llm.session_fork` capability declared in `plugin.yaml` and granted in
the profile config
(`plugins.entries.mayo-council.granted_capabilities`).

**Memory cross-check.** The `council_review` handler calls
`memory_recall` through `ctx.dispatch_tool` (fail-soft): a stored claim
covering >= 60% of the new claim's content words is a duplicate and
the contrarian rejects. Contradictions are not detected
deterministically; memory notes are passed into the fork prompt.

**Enforcement in `mining_store`.** The store (mayo-data) saves a draft
only when the applicable council verdict is APPROVE. REJECT / REVISE /
provisional (fork pending) / no verdict are refused and listed in the
result; nothing is written. The verdict for each draft is resolved by
(1) the `verdicts` map {draft number: verdict_id} from the agent's
`council_review` calls, (2) a hash of the raw item text, (3) a hash of
the draft object. REVISE is refused too: apply the fix, review again,
store on APPROVE. The gate can be disabled (`council_gate: false` in
the mining config) only when the council is disabled. An invalid
ledger makes the store refuse everything, loudly.

```text
browse -> mining_collect -> mining_synthesize
       -> council_review (gate, provisional)
       -> [end of turn: fork] -> council_verdict (final)
       -> mining_store (APPROVE only)
```

One claim gets one fork turn: an agent reviewing two claims in one
turn gets a fork for the first queued claim; the rest wait for later
turns (the hook spends one token per turn on the oldest queue entry).
If a fork never runs (for example the CLI exits before the next turn),
the provisional verdict is finalized as `failed` — the deterministic
verdict stands — the next time it is read (`council_verdict`, a repeat
review) or at the end of a turn, after 600 s. Reconciliation only
amends a pending entry that is still the latest for its id; a stale
pending entry already superseded by a fork amendment is skipped, so a
final fork verdict can never be flipped by reconciliation. Without
evidence the fork is skipped: the model cannot invent evidence.

## Verdicts

| Verdict | Meaning |
|---|---|
| APPROVE | May be stored / acted on. |
| REVISE | Store only with the fixes the roles named. |
| REJECT | Do not store. The reason is stated (no evidence, weak evidence, duplicate, gossip). |

Tally rules: a skeptic rejection is a veto and yields REJECT. A
contrarian rejection (duplicate, or >= 2 markers) also yields REJECT.
Otherwise approving votes >= quorum (default 2 of 3) yield APPROVE,
1 approval yields REVISE, and 0 yields REJECT. No quote **and** no URL
is an automatic REJECT when `require_evidence` is on. A failed
`v2_url` check (the evidence URL does not match the claimed platform,
for example an aggregator cited for an "x" claim) makes the skeptic
reject, so it cannot be outvoted by a 2/3 quorum; a lone V1 failure
still rejects and a lone V3 failure still only revises.

## Ledger / audit

`data/council_ledger.jsonl` is append-only; each entry is chained with
SHA-256 (`prev_hash` / `event_hash`) and a watermark file
(`council_ledger.meta.json`: count + last hash) makes even tail
truncation detectable. The same claim returns its existing verdict
(idempotent per claim hash); there are no duplicate entries. Honest
claim: **tamper-evident, not tamper-proof** — an admin with direct
file access could in principle rewrite a line and the watermark
together.

## Module switches

- `plugins disable mayo-council` removes all three tools; nothing else
  breaks.
- `modules.council` (default on): OFF makes `council_review` refuse
  fail-loud instead of silently passing.
- `modules.verifier` (default on): OFF skips evidence checks, caps the
  verdict at REVISE, and records that in the ledger.
- `modules.ledger` (default on): OFF still returns verdicts but does
  not record them (flagged in the result).
- `modules.fork` (default on): OFF makes the deterministic verdict
  final, with no model fork.
- `quorum` (default 2, range 1-3), `require_evidence` (default on),
  plus fork iteration/budget/timeout limits; see `plugin.yaml`.

## Tools

- `council_review` (write_local) — request a verdict on one claim plus
  its evidence.
- `council_verdict` (read) — read one verdict from the ledger.
- `council_status` (read) — module switches, verdict counts, ledger
  verification.

## Tests

```bash
cd plugins/mayo-council
python3 -m unittest discover -s tests -v
python3 cli.py review --data /tmp/council-test --text "..." --quote "..." \
  --url https://... --platform facebook --author "..." --date 2026-12-03
python3 cli.py verify --data /tmp/council-test
```

## Open work

- Adversarial tests: convincing false claims, fake URLs, stale dates.
