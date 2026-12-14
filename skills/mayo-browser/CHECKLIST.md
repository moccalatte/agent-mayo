# mayo-browser — capability checklist

What the skill teaches, and how each capability is verified. This is a
map, not a status report: `SKILL.md` is the source of truth for the
recipes and rules, and its content tests
(`tests/test_skill.py`, `tests/test_frontmatter_yaml.py`) pin the
load-bearing parts. Live behavior additionally depends on the
ambient-browser MCP server version — see "Server versions" in
`SKILL.md` before assuming a tool exists.

## Core capabilities (all platforms)

| Capability | Where | Verified by |
|---|---|---|
| Open a URL in the managed tab (`browser_open`) | Routing | Content tests; live use |
| Wait for content (`browser_wait`, per-platform selectors) | Tool list | Content tests |
| Systematic scroll + article count | Mining / exploration | Content tests |
| Open a post and read replies (`browser_click_post`, `browser_read_replies`) | Tool list | Content tests |
| Expand "Show more" / paginate to exhaustion | Tool list | Content tests (stop signals pinned) |
| Locate before clicking (grounding gate, re-validate, verify after acting) | GROUNDING | Content tests |
| Per-session exclusive tab + tab hygiene (`browser_done`) | Tab hygiene | Content tests |
| Anti-give-up fallback ladder, rungs 0–6 | Fallback ladder | Content tests (all rungs pinned) |
| Honest rung-6 report instead of false-done | Fallback ladder | Content tests; server budgets |
| Login expired / captcha / bot-wall handling | Resilience | Content tests |
| Human input via MCP (physical click/type/scroll/key) | Tool list | Server unit tests |
| Screen vs viewport coordinates (`cdp_point`, window offset) | GROUNDING | Content tests |
| Rate limit + circuit breaker on human actions | Tool list | Server-side enforcement |
| Audit ledger for human actions (JSONL) | Tool list | Server-side, append-only |
| DM/message URL navigation block (six platforms) | Hard rules | Server-side blocklist |
| Screenshot of the managed tab (`browser_screenshot`) | Tool list | Content tests |
| Safe-scrape collect from rendered DOM only (`browser_safe_collect`) | Safe-scrape mode | Content tests; provenance stamps |
| Verified click / form (`browser_click_verified`, `browser_form_verified`) | Tool list | Content tests |

## Per-platform rules (hard limits)

The full table lives in `SKILL.md` ("Hard per-platform rules").
Summary: no DM/messages anywhere; Facebook post/share/quote only with
audience "Only me" and no comments; X no direct replies; Reddit
comment only on busy posts; LinkedIn read/scrape only, add-connection only when the user asks separately (skill mayo-linkedin); Instagram
comment only on high-engagement posts; Shopee read/compare and
affiliate links only, never checkout. Before any write action, cite
the platform rule that allows it.

## Known limits

- The server blocklist catches DM/message *navigation* only. Comments,
  posts, and messages sent by typing + clicking cannot be classified
  deterministically server-side; those rules rest on the skill.
- `browser_locate` returns the first DOM match only — recipes that
  need a specific post scope the page first (e.g. Threads hide via
  permalink).
- Selectors and menu labels are snapshots of live UIs. Read labels
  from the open menu/page; never type them from memory.
