---
name: mayo-council
description: "WHEN Mayo is about to store or act on one insight found by browsing/mining — before mining_store, before writing a claim to memory, before posting/commenting/sending based on a finding, or before delivering a curation verdict (which posts are worth posting) — load this skill FIRST and call council_review for that claim. The council (3 roles + deterministic evidence verifier + vault cross-check + one independent model fork per turn) returns APPROVE / REVISE / REJECT; REJECT means do not store, and mining_store enforces it (REJECT / REVISE / provisional / unreviewed claims are refused). Never store a mined insight without a council verdict."
hint: "Before mining_store, acting on a mined insight, or delivering a curation verdict, call council_review for that claim first; REJECT means do not store. A provisional verdict (fork still running) is not storable — check council_verdict next turn."
version: 0.2.4
author: "Mayo"
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Council, Consensus, Verification, Mining, Memory]
    related_skills: [mayo-mining, mayo-browser, mayo-memory-discipline]
---

# mayo-council — a second opinion before storing

## ROUTING — read this first

You just found something interesting in the browser — one post, one
answer, one insight. Before that insight is **stored** or **acted
on**, stop for a moment and ask the council. The council is a second
opinion: three roles judge your claim, one evidence verifier (code,
not opinion) checks its quote, URL, date, and author — then one
verdict comes out.

**Gate rules (hard):**

1. **One claim = one `council_review` call.** Have 10 draft claims
   from `mining_synthesize`? Call the council 10 times, one per
   claim — never one call for all of them.
2. **Call BEFORE `mining_store`** — and before writing a claim to
   memory any other way, and before any post/comment/send based on
   that finding.
3. **Obey the verdict:**
   - **APPROVE** = may be stored / acted on.
   - **REVISE** = store ONLY with the fix the roles named (e.g. store
     as an open question, not a fact).
   - **REJECT** = do NOT store it. Do not store it quietly, do not
     paraphrase it through — report the reason.
4. **A verdict can be PROVISIONAL — do not store yet.**
   `council_review` returns `fork_status: pending` while the
   independent council fork is still running: the verdict in hand is
   only temporary. `mining_store` REFUSES provisional claims. Next
   turn, read `council_verdict(verdict_id=...)` — once `fork_status`
   is `done`/`failed`, the verdict is final and may be used to store.
   If the fork never runs (e.g. the CLI session ended), a provisional
   verdict older than 10 minutes is finalised when read —
   `fork_status: failed`, the deterministic verdict stands. One turn
   runs only one fork: review 2 claims in one turn and the second
   fork waits for the next turn.
5. **When calling `mining_store`, include `verdicts`** — a map from
   draft number to `verdict_id` (`{"1": "c-20261204-...", "2":
   "c-..."}`), so the store knows which verdict applies to each
   draft. The store also looks verdicts up itself by claim hash in
   the ledger, but the explicit map is safer.
6. **Do not verify it yourself instead of the council.** Opening the
   post in the browser and reading it yourself is good — but that is
   NOT the council. The council must still be called; your own
   verification is evidence material for the council, not a
   substitute. (Proven 2026-12-03: the agent self-verified, then
   stored 10 claims with no verdict — the council was never called,
   the ledger stayed at 0.)
7. **If `council_review` returns a "council OFF" error** — do not
   store that insight without the council. Report and stop at that
   step; never slip through silently.
8. **Delivering a curation judgement to the user ALSO needs the
   council.** "Just judge it, don't post yet" is NOT an exception:
   judging which posts are worth posting is acting on an insight —
   `council_review` first per candidate/draft (quote + URL + date +
   author when available; no evidence = REJECT), then deliver the
   criteria together with the verdicts. (Proven 2026-12-05: 2/2
   R9/R10 curation sessions judged on their own without the council —
   the old gate trigger only mentioned store/post, so it never
   fired. The mayo-council `pre_llm_call` hook now injects this
   reminder once per session when the user's message asks for
   curation.)

**The correct flow:**

```text
browse -> mining_collect -> mining_synthesize -> council_review (GATE, per claim)
-> mining_store ONLY for APPROVE / REVISE claims (with the fix applied)
```

## When to call — and when not to

| Call `council_review` | Do not call |
|---|---|
| Before `mining_store` stores one draft claim | Light reading, answering from memory — as long as your answer is NOT a curation judgement on posts/content |
| Before writing one browsing insight to memory | Trivial tasks / one direct answer |
| Before acting on a finding that leads to an outward action (post/comment/send) | Every turn (cost + noise) |
| Before delivering curation criteria/judgement to the user (which posts are worth posting) | To ask anything — the council judges claims, it does not answer questions |
| When you doubt one claim ("is this really valuable/true?") | |

## Worked example — a Facebook group post

A member of a Facebook group posted on **29 November 2026** (not
3 December — 3 December is the mining synthesis date; use the real
post date): they had just made 2 videos in Google Flow but their
credits were already gone, and they asked how it works technically,
whether something was wrong. The post was busy: **75 reactions, 315
comments.**

Draft claim from `mining_synthesize` (verbatim post text, kept in its
original Indonesian as evidence):

```text
"Aku buat video di google flow baru 2 video aja udah habis
kredit,sebenernya gimana sih teknisnya,apa ada yang salah ya???"
```

The correct council call (one claim, complete evidence):

```text
council_review(
  text="Aku buat video di google flow baru 2 video aja udah habis kredit,sebenernya gimana sih teknisnya,apa ada yang salah ya???",
  evidence_quote="Aku buat video di google flow baru 2 video aja udah habis kredit,sebenernya gimana sih teknisnya,apa ada yang salah ya???",
  evidence_url="https://www.facebook.com/groups/<group-id>/posts/<post-id>/",
  platform="facebook",
  author="Example Author",
  date="2026-11-29",
  source_ref="mining:facebook:<batch-id>"
)
```

The result was **REVISE** — not APPROVE, not a rubber stamp: the
claim is a bare question with no answer, so the council says store
it as an **open question** ("the author asks why Google Flow credits
ran out after 2 videos"), not as a fact ("Google Flow credits run
out after 2 videos"). If the verdict is REJECT (e.g. the quote does
not support the claim, wrong-platform URL, no date), the claim is
not stored at all.

**The date lesson from this case:** the evidence date is the
original post date (29 Nov 2026). Never use the date you synthesized
/ stored it (3 Dec 2026) — the verifier rejects wrong-context dates,
and your claim becomes unverifiable.

## How to call

| Parameter | Content | Required? |
|---|---|---|
| `text` | The claim/insight to judge (original post/claim text) | Yes |
| `evidence_quote` | Verbatim evidence quote (original post text) | One of quote/URL required; neither = automatic REJECT |
| `evidence_url` | Source URL (original post, `https://...`) | One of quote/URL required |
| `platform` | `facebook` / `x` / `threads` / `reddit` / `linkedin` / `instagram` | Yes (for URL + attribution checks) |
| `author` | Original post author's name | Yes (source must be attributed) |
| `date` | Evidence date, `YYYY-MM-DD` format (WIB) — post date, not store date | Yes (for the date check) |
| `source_ref` | Origin reference, e.g. a mining batch (`2026-12-03-xxxx`) or a session | Recommended |

Guessed parameter names are also accepted when the canonical one is
empty: `quote` / `evidence` for `evidence_quote`, `url` for
`evidence_url` — but use the canonical names when you can.

**One claim, one verdict.** The same claim (exactly the same text)
returns the old verdict from the ledger, not a new one
(`duplicate: true`) — do not mutate the claim text with a suffix like
`(final-check)` to "get a new verdict": that changes the claim being
judged, and the verdict then applies to the mutated claim, not your
original one.

## Reading the verdict

The `council_review` result contains `verdict`, `verdict_id`,
`checks` (V1 quote / V2 URL / V3 date / V4 attribution), each role's
vote (`roles`: pragmatist / skeptic / contrarian), and `reasons`.

| Verdict | Meaning | What you do |
|---|---|---|
| **APPROVE** | Complete evidence, 2–3 roles agree | Store / act on it as usual |
| **REVISE** | Worth storing but something must be fixed | Store ONLY with the named fix (e.g. turn a fact into an open question, complete the attribution). If you cannot apply the fix, do not store |
| **REJECT** | Insufficient evidence, or a skeptic/contrarian veto | Do NOT store that claim. Report the rejection reason (from `reasons`) — do not paraphrase and retry |

**Skeptic veto:** if the evidence is insufficient (quote does not
support it, wrong URL, missing date), the verdict is REJECT whatever
the other roles say. **Contrarian veto:** a duplicate of a previous
decision, or ≥ 2 markers (hearsay markers such as the Indonesian
`katanya/konon/diduga`, gossip/drama, unattributed source) → REJECT.

**Re-checking a verdict:** `council_verdict(verdict_id=...)` reads
one verdict from the ledger with its reasons and each role's vote —
and its fork status (`fork_status`: `pending` = still running,
`done` = final fork verdict, `failed` = fork failed, deterministic
verdict stands). `council_status()` shows the module switches and
the ledger verdict counts (APPROVE/REVISE/REJECT) + whether the
ledger hash chain is intact (`verify_ok`).

## On/off per module

- Disable the `mayo-council` plugin → all three tools disappear; do
  not store mining insights without the council while the plugin is
  off — report it.
- `modules.council` OFF → `council_review` refuses fail-loud (never
  slips through silently). Do not store without the council.
- `modules.verifier` OFF → evidence is not checked, verdict capped
  at REVISE.
- `modules.ledger` OFF → verdicts are still given but NOT recorded.
- `modules.fork` OFF → the deterministic verdict is final, with no
  independent model fork.

## Honest limits (increment 2)

- The deterministic verdict is computed by code from the evidence
  gate results; the FINAL verdict comes from the independent model
  fork (one fork per turn — one token buys only one fork — the fork
  deliberates as all three roles and returns JSON votes). If the fork
  fails, the deterministic verdict stands and the failure is
  recorded.
- Enforcement is now in code: `mining_store` REFUSES REJECT / REVISE
  / provisional / verdict-less claims while the council gate is on.
  REVISE is refused too — apply the fix, re-review the fixed text,
  store once APPROVE.
- The vault cross-check detects DUPLICATES (a stored claim covering
  ≥ 60% of the new claim's content words). Contradictions are not
  detected deterministically — vault notes are forwarded to the fork
  to judge.

## Coordination

- Questions about the council interface (tool schema, verdict
  meaning) → through the maintainer.
- The council-gate reminder in the `mayo_task_start` description /
  executor skill belongs to the executor owner — not this skill.
