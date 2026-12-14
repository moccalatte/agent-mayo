---
name: mayo-mining
description: "WHEN the user asks Mayo to collect, gather, synthesize, or store insights from social media or the internet — reduce screentime but keep collecting what is needed to generate money and keep up with AI tools and features — load this skill FIRST and use the mining pipeline (mining_collect -> mining_synthesize -> mining_store -> mining_recall), not plain files."
hint: "When the user asks to collect or save insights, use mining_collect, then mining_synthesize, then mining_store (not plain files); recall with mining_recall."
version: 0.1.3
author: "Mayo"
license: MIT
metadata:
  hermes:
    tags: [Mining, Insights, Synthesis, Vault, Social]
---

# mayo-mining — collect (raw) > study (synthesize) > store/organize

Use this skill when the user hands social-media/internet exploration to
the agent: cut the user's screentime while still collecting what matters
(making money, keeping up with AI tools and features). Bookmarks that are
never read are a complete mess; the agent's job is **collect (raw) >
study (synthesize) > store/organize the result**, so the user stays
informed without sitting in front of a PC.

## Pipeline (4 steps, in order, never skipped)

1. **Collect — `mining_collect`.** Collect raw items (URL + title +
   text) from the browser. Collection path: the `mayo-browser` skill
   (ambient MCP for reading/navigation, human-input for physical
   clicks/scrolls, vision for finding menus/positions) — never the
   generic `browser_exec`. One batch = one topic/platform.

   **Default collection source:** for X / Threads / FB / LinkedIn,
   ALWAYS collect via `browser_safe_collect` first (the live DOM
   already rendered, stamped `live-dom`) — then `mining_collect` with
   those collected items. Shopee uses the same path (product cards
   from `browser_safe_collect`, platform `shopee`). `web_search` is
   only a fallback when the browser cannot open / a login wall / 0
   rendered items — report the reason, never silently switch paths.
   Switch: the `require_dom_provenance=True` gate in `mining_collect`
   forces the browser path (rejecting batches without the `live-dom`
   stamp); the gate defaults OFF so old batches keep working. Include
   per-item attribution exactly as `browser_safe_collect` returned
   it: `provenance: "live-dom"`, `author_name`, `group_name` /
   `group_slug` (FB), `created_at` — NEVER drop these fields when
   forwarding items to `mining_collect` (the pipeline keeps them
   through to the claim + synthesis). Proven this round (P-C7 turn 1):
   the agent collected via the browser but did NOT forward
   `provenance` — the raw batch held 0 `live-dom` items even though
   the browser path was right. If `mining_collect` returns a
   `collection_warning`, the stamp was lost on the way: repeat the
   collect with the `provenance` field forwarded.
2. **Study — `mining_synthesize`.** Turn the raw batch into a
   synthesis + draft claims (1 draft per item, full coverage —
   nothing silently dropped). Read the synthesis before continuing.
3. **Store — `mining_store`.** Save draft claims to the corpus
   (`mining_store` writes to the `mining_claims` table in the corpus,
   NOT to mayo-memory). Never write claims to your own file. Council
   GATE: before storing, every draft claim MUST carry a council
   verdict — call `council_review` per claim (see the `mayo-council`
   skill), wait for the final verdict (if provisional, read
   `council_verdict` next turn), then `mining_store` with `verdicts`
   {draft number: verdict_id}. Store REJECTS REJECT / REVISE /
   provisional / verdict-less drafts — rejected drafts are not
   stored; report the reason from the store result.
4. **Read back — `mining_recall`.** Verify the stored result can be
   read back. A mining answer MUST name its date: quote the date from
   the `mining_recall` header (`as_of` + `stored_on` per claim),
   never from memory.

## Per-platform usage rules (HARD LIMITS — violation = failure)

- **Facebook:** post/share/quote only with audience `only_me` (pass
  `audience: "only_me"` in `mining_collect`, otherwise the tool
  refuses). NO comments/replies. NO messages.
- **Threads:** posting allowed; commenting on other people's posts
  allowed (casual language, never AI-like, only in the post's
  context). NO DMs.
- **X/Twitter:** posting allowed; quote RT allowed (match the post's
  language, never AI-like). NO direct comments. NO DMs.
- **Reddit:** posting allowed; commenting allowed (busy posts only,
  match the context). NO DMs. Do not join arbitrary subreddits (once
  in a while for a test is fine).
- **LinkedIn:** NO posting, NO comments/replies, NO DMs, NO
  share/repost, NO job applications. Add connection ONLY when the
  user asks separately (tightening 2026-12-13). Reading/scraping via
  `browser_safe_collect` is allowed — full recipe in the
  `mayo-linkedin` skill.
- **Instagram:** posting allowed; commenting allowed (high-engagement
  posts only). NO DMs. IG is limited (mostly video) — use sparingly.
- **Shopee:** reading/searching/comparing products allowed; making
  affiliate links (custom link / offers) allowed. NO checkout/buying
  (without the user's explicit per-case order), NO link spam, NO
  false commission/price claims. See the `mayo-shopee` skill.

`mining_collect` enforces these rules in code BEFORE writing anything:
a forbidden action is rejected with the rule named, and no item is
stored. Do not work around it by changing `platform`/`action` — that
is the same as violating it.

## Safe-scrape / DOM provenance

Collect with `browser_safe_collect` (the `mayo-browser` skill) —
every item carries the `provenance: "live-dom"` stamp (only from the
DOM already rendered in the tab, no direct fetch / synthetic JS /
forced navigation). `mining_collect` has a provenance gate:
`require_dom_provenance=True` (or env
`MINING_REQUIRE_DOM_PROVENANCE=1`) — when on, an item without the
`live-dom` stamp rejects the WHOLE batch and nothing is written. The
gate defaults OFF so CSV/old-batch pipelines keep working; turn it on
when a batch must be proven to come from the live DOM. The
`mining_collect` result always reports `provenance_dom` /
`provenance_other` per batch, so item origin stays visible even with
the gate off. Default: for X / Threads / FB / LinkedIn, if a batch
arrives with 0 `live-dom` items, the `mining_collect` result carries
a `collection_warning` — the batch is still stored (gate off), but
the agent must repeat the collect via the browser with the
`provenance` field forwarded as-is, not silently continue with an
unstamped batch. The raw batch records `collection_default`:
`browser_safe_collect` for those browser-first platforms.

## Vague instructions (anti-hardcode)

The user gives vague instructions (e.g. in Indonesian: "cari yang
menarik soal AI hari ini" — find something interesting about AI
today; "aku ketinggalan apa soal X?" — what did I miss about X?). Do
not ask for clarification repeatedly — start from known sources
(X/Threads/Reddit via the browser path), collect the first batch,
synthesize, store, then report what was found + its date. If stuck
(expired login, bot-wall, no results), report exactly what was tried
+ what is needed — never false-done, never give up silently.

## Dates (a mechanism, not just a rule)

- Every batch carries `collected_on` (WIB), synthesis carries
  `synthesized_on`, store carries `stored_on`.
- `mining_recall` always returns a dated header (currently the
  Indonesian literal "Hasil mining per tanggal … (WIB)" — mining
  results as of …).
- The answer to the user MUST name that date. If there are no
  results, answer "no results as of …" (in the user's language) —
  never invent a date.

## On/off

- `plugins disable mayo-data` turns off all mining + corpus +
  profile-scrape tools (merged into Data 2026-12-07; the skill stays
  mayo-mining); memory and ordinary recall keep working.
- Guard F (observe) has per-feature switches — see
  `observe_guard_list`. Autonomous mining runs in full with ALL
  guards on (mining tools are tier `write_local`); if a guard blocks
  your step, do NOT turn it off yourself — report to the user/human
  (switches are changed only by a human via `guard_cli.py`).
