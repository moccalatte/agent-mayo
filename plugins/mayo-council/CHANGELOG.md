# Changelog — mayo-council

## 0.2.6 — 2026-12-14

- English sweep: default text (comments, docstrings, guidance, user-facing strings) is now English; runtime still follows the user's language. No behaviour change.

## 0.2.5 (2026-12-14)

- `ledger_stats` reports fork done/failed/skipped/pending counts
  and explicit `cost_status: unknown` (no token/cost fields exist).
- Ledger home prefers profile plugin-data (survives plugin update);
  legacy in-plugin `data/` is used only while a ledger lives there
  and plugin-data has none, so nothing is split or orphaned.

## 0.2.4 (2026-12-07)

- Accept `threads.com` in the `v2_url` evidence check. The platform
  host list only had `threads.net` / `www.threads.net`, but Threads
  now lives on `threads.com`, so every Threads claim was auto-rejected
  on host mismatch rather than content. `threads.net` stays as a
  legacy host for older evidence URLs. Matching is exact-netloc, so
  lookalike hosts are still refused.

## 0.2.3 (2026-12-06)

- A failed `v2_url` check is now a skeptic veto (REJECT), not a
  revise: an evidence URL that does not match the claimed platform
  (for example an aggregator cited for an "x" claim) can no longer be
  outvoted by a 2/3 quorum. A lone V1 failure still rejects; a lone V3
  failure still only revises.

## 0.2.2

- Council trigger for curation sessions. The old gate triggers only
  mentioned storing/posting, so a session that merely presented
  curation judgements in chat ("just judge it, do not post yet") never
  heard about the council. The anchor, the `council_review` tool
  description, and the usage skill now state that presenting a
  curation judgement is itself gated, and a deterministic
  `pre_llm_call` nudge detects feed-curation requests (skill curation
  excluded) and injects a one-line reminder once per session.

## 0.2.1 (2026-12-04)

- On-demand consensus: three roles (pragmatist/skeptic/contrarian), a
  deterministic external evidence verifier (quote/URL/date/
  attribution), a memory cross-check, and an independent model fork
  (one fork per turn via `llm.session_fork`) producing an
  APPROVE/REVISE/REJECT verdict before an insight is stored or acted
  on. Every verdict is recorded in a hash-chained, tamper-evident
  JSONL ledger. The fork verdict is final and amends the provisional
  deterministic verdict; `mining_store` enforces verdicts (REJECT /
  REVISE / provisional / no verdict are refused). Module switches:
  `modules.council`, `modules.verifier`, `modules.ledger`,
  `modules.fork`, or disable the plugin.
