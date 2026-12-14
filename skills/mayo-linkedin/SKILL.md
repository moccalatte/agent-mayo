---
name: mayo-linkedin
description: "WHEN the user asks Mayo to read, scrape, collect, or mine LinkedIn — feed posts, a profile, search results (people/companies/posts/jobs), job listings, or connections — load this skill FIRST (with mayo-browser). LinkedIn is READ-ONLY for Mayo (D40): no post, no comment/reply, no DM, no share/repost, no job apply, and add-connection ONLY when the user asks separately. Safe-scrape via browser_safe_collect, DOM already rendered only, provenance live-dom."
hint: "Load mayo-linkedin + mayo-browser first for any LinkedIn read/scrape task. Collect with browser_safe_collect (scroll-only); never click Comment/Repost/Share/Message/Connect/Easy Apply on LinkedIn."
version: 0.1.1
author: "Mayo"
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [LinkedIn, Browser, Mining, SafeScrape]
    related_skills: [mayo-browser, mayo-mining]
---

# mayo-linkedin — LinkedIn read-only scraping (D40/D41)

Probed live 2026-12-13 (ambient MCP v1.5.0). LinkedIn is now SDUI:
0 `<article>`, every class atomic/hashed, classic selectors
(`.feed-shared-update-v2`, `[data-urn]`, `.job-card-container`) match
NOTHING. Never guess class selectors. The extractor anchors on
semantics: `componentkey`, `data-testid`, `role`, button aria-labels,
href patterns, `h2` text. You do not write selectors yourself —
`browser_safe_collect` runs the server-side extractor; your job is
surface choice, rhythm, verification, and honest stopping.

## Hard rules (D40 — violation = failed task)

- READ-ONLY. NO post, NO comment/reply, NO DM/messages, NO
  share/repost, NO job apply (the apply test is held by the user).
- Add connection ONLY when the user asks separately in this task
  (tightening 2026-12-13 — older text allowed it freely; the strict
  reading wins). The MCP server blocks labelled clicks for
  connect/comment/reply/share/repost/message/post/easy-apply on
  linkedin.com; a refusal is final, do not route around it with
  coordinates or another tool.
- During a scrape also do not click Like/Reaction, Follow, Hide, or
  Dismiss — curation is a different task with its own instruction.
- The account is the user's MAIN account. Small volume, human rhythm,
  one browser session, close your tab after (browser_done), never
  touch keep-list tabs.
- Authwall / checkpoint / captcha / login form: STOP. Do not try to
  log in, solve, or retry around it. Report exactly what the page
  showed (URL + wall verdict) and escalate to the user.

## Surfaces (open first, then collect — never navigate-to-extract)

Safe mode refuses a `url` argument: `browser_open` the surface,
`browser_wait` (default selector counts LinkedIn content cards),
then `browser_safe_collect` with modest `scroll_rounds` (2–4) and
`pause_s` ≥ 2. Scrolling moves the inner `<main>` container; the
server handles that.

| Surface | URL | Item kind |
|---|---|---|
| Feed | `https://www.linkedin.com/feed/` | post |
| Permalink | `https://www.linkedin.com/feed/update/urn:li:activity:<id>/` | post + comment |
| Profile | `https://www.linkedin.com/in/<slug>/` (own: `/in/me/` redirects) | profile |
| Search people | `/search/results/people/?keywords=<q>` | profile |
| Search companies | `/search/results/companies/?keywords=<q>` | company |
| Search posts | `/search/results/content/?keywords=<q>` | post |
| Jobs | `/jobs/search/?keywords=<q>` (redirects to search-results) | job |
| Connections | `/mynetwork/invite-connect/connections/` | connection |
| Saved posts | `/my-items/saved-posts/` | post |

DOM recipe per surface (what the extractor reads; for verification):
feed/permalink card = `[role=listitem][componentkey^="update-card-focus"]`,
text in `[data-testid="expandable-text-box"]`, author from
`Open control menu for post by <name>` aria-label + `/in/<slug>/`
link, time is a relative line (`4h •`, `1d • Edited •`), `Promoted`
line flags ads. Comments (permalink only) =
`[componentkey^="replaceableComment_urn:li:comment:(activity:<id>,<cid>)"]`.
Profile = `main section` by `h2` (name topcard, About, Experience,
Education; lower sections lazy-load after scroll). Search people =
`main [role=listitem]` wrapping one `/in/` link. Jobs =
`[componentkey^="job-card-component-ref-<jobId>"]` (no `/jobs/view/`
link in DOM; canonical URL is composed from the id). Connections =
`[componentkey^="ConnectionCardProfileImage_0-<slug>"]` + compose link.

## Known limits — report them, do not paper over

- Feed cards carry NO permalink/activity URN in the DOM: feed items
  have `url: ""`, `post_id: ""`, and an opaque `card_token` (dedupe
  key). Corpus dedupe falls back to content hash. Permalink and
  comment items DO carry real ids. Never invent a post URL.
- Post text may be collapsed: `truncated_text: true` means the DOM
  only rendered part (`… more` button). Safe mode never clicks to
  expand. Say the text is truncated; expanding is a separate,
  non-safe action the user must approve.
- Time is relative display text only. The mining layer derives
  `posted_at_utc` + precision (hour/day/…) + source `relative` from
  `collected_at`; never claim second precision.
- Job detail (full description) is not in the list DOM and opening a
  card is a click — list fields only (title/company/location/posted)
  unless the user asks for a specific job page.
- Profile sections below the fold lazy-load: scroll before
  collecting, and report which sections were present.

## Network path (why DOM only)

Passive network capture is NOT a LinkedIn content source here:
main content arrives as server-rendered SDUI/RSC
(`POST /flagship-web/rsc-action/actions/pagination`, octet-stream),
not Voyager JSON. Voyager GraphQL
(`/voyager/api/graphql?queryId=voyagerFeedDashGlobalNavs.…` etc.)
carries nav/notifications/profile chrome only. The MCP server does
not capture network bodies (parked 2026-12-13: RSC bodies are
streamed/binary and not retrievable after the fact). Provenance for
everything collected here is `live-dom` — that is the honest stamp
for content the browser rendered and you read from the DOM. Never
fetch LinkedIn endpoints directly, never replay requests.

## Corpus mapping

Collect → `mining_collect(platform="linkedin", action="read", items)`
with items exactly as `browser_safe_collect` returned them (keep
`provenance: "live-dom"`, `kind`, `surface`, `headline`, `post_id`,
`card_token`, `collected_at`). LinkedIn is a browser-first platform:
a batch with 0 live-dom items gets a collection warning — re-collect
via the browser instead of storing aggregator text. Kind mapping to
corpus v2: post→post, comment→comment, job/profile/company/
connection→article with topic `linkedin:<kind>` (schema enum is
external; original kind is preserved in topic and in the raw batch).

## Volume, rhythm, honest stopping

- One surface per collect run; `max_items` ≤ 50, `scroll_rounds`
  ≤ 4, pause ≥ 2 s. No parallel sessions, no rapid re-open loops.
- 0 items + wall verdict = report the wall, never invent content.
  0 items + no wall = say the surface rendered nothing collectable
  (selector drift is possible on SDUI) and stop after one re-wait.
- Verify completeness before reporting: unique items vs duplicates,
  kinds present, truncated count, promoted count, and whether
  `more_remaining` was set. Quote counts from the tool result, not
  from memory of the page.
- Personal data (connections, profiles) stays in the corpus/vault
  path; do not paste lists of people into chat beyond what the user
  asked to see.
