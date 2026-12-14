---
name: mayo-session-search
description: "Recall past Hermes sessions with the built-in session_search tool (FTS5): discovery vs scroll vs read, two search phrasings, LIKE fallback for acronyms, UTC to local time. Use whenever the user asks about a past conversation ('what did we discuss yesterday/last week', 'where did we leave X', 'how did X start')."
version: 1.0.1
author: "Mayo"
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Session Search, Recall, FTS5, History, Mayo]
---

# Session Search — recall past conversations before answering

**Rule 0 — search first, never invent.** Any question about the past
("what did we discuss…", "where did we leave…", "what did you decide…")
MUST call `session_search` before answering. Results are actual database
messages, not LLM memory. If nothing is found, say so plainly — never
fill the gap from plausibility. `session_search` searches conversation
history ONLY: when the user gave a direct source (URL, file, contact,
live system), inspect that source first; never conclude "not found" from
history alone.

## 1. The four shapes (pick by args, never by guessing)

`session_search` is one tool with four shapes:

| Shape | Args | Use for |
|---|---|---|
| Discovery | `query` (+ `limit`, `sort`, `detail`, `after`/`before`) | Find sessions about a topic. Top result fully hydrated; lower results return the anchor message only. |
| Scroll | `session_id` + `around_message_id` (+ `window`) | Read the window of messages around one hit (`window` 5 default, clamp 1–20). |
| Read | `session_id` alone | Read a whole session. This is also how you resolve an `@session:<profile>/<id>` link: split on `/` into `profile` + `session_id`. |
| Browse | no args | List recent sessions. |

Defaults that matter: `limit` 3 (max 10 — bump to 5–10 when the topic
likely spans several sessions); `role_filter` defaults to
`user,assistant` (tool output is usually noise — pass
`'user,assistant,tool'` only when debugging tool behaviour, or `'tool'`
to search tool output only); `detail` `adaptive` (default) vs `full`
(`full` returns bookends + complete anchored window for every result —
use when you must compare several sessions).

## 2. Discovery: two phrasings, then stop and scroll

Always try **two phrasings** before concluding anything:

1. **Topical phrase** — the user's own words, e.g. `approval policy plugin`.
2. **Alternate phrasing** — synonyms / the concrete noun, e.g. `mayo-observe
   pre_tool_call` (or the session title, if remembered — a query matching
   a session title resolves that session directly).

Then **scroll, don't re-query**: take the best hit's `session_id` +
`match_message_id` and scroll into it (`around_message_id`,
`window: 5`). Re-querying with small variations instead of scrolling
wastes turns and re-ranks the same hits. When a later query must explore
instead of repeating the same hit, pass the inspected ids in
`exclude_session_ids` (max 20).

## 3. Time: sort is a bias, after/before are bounds

- `sort: 'newest'` — "where did we leave X". `sort: 'oldest'` — "how did
  X start". Omit `sort` for relevance-only (exploratory recall).
- `after` / `before` are the real bounds: ISO date/datetime or relative
  duration (`7d`, `24h`, `2w` = within the last N). Use only when the user
  names a time frame. A date-only `before` is midnight UTC that day.
- **UTC → local:** timestamps stored in the DB are UTC. The `when` field
  in results is already rendered in local time — quote it as shown.
  When the user says "yesterday" / "last week" (WIB, UTC+7), translate
  first. Prefer explicit dates: yesterday 2026-12-01 =
  `after: 2026-12-01`, `before: 2026-12-02`. Relative form also works
  but mind the direction: "yesterday" ≈ `after: 2d`, `before: 1d`
  (newer than 48h ago AND older than 24h ago); `after: 1d` +
  `before: 2d` is an empty set, never write it that way. Never present
  a UTC timestamp as local time.

## 4. Sources: the tool already filters — do not fight it

Discovery hides `kanban`, `subagent`, and `tool` sources and demotes
`cron` below interactive sessions (cron vocabulary otherwise dominates
BM25 and starves out the user's own sessions — "recall blindness").
Do not try to re-include hidden sources. If the user asks about a cron
job's own output, say the search covers interactive sessions and name
the job instead of pretending the scroll found it.

Cross-profile: pass `profile` to read another profile's database
(read-only). Only for resolving an `@session:<profile>/<id>` link or
when the user names the other profile explicitly.

## 5. Acronyms: FTS misses short tokens — fallback LIKE (read-only)

FTS5 tokenizes poorly on acronyms and short codes (`API`, `PDP`, `SKU`).
If both phrasings return nothing:

1. Retry discovery with the acronym as a quoted phrase + `role_filter:
   'user,assistant,tool'`.
2. If still nothing, last resort only — read-only SQLite against the
   profile DB (never write, never open without `mode=ro`):

```bash
sqlite3 "file:$HOME/.hermes/profiles/mayo/state.db?mode=ro" \
  "SELECT session_id, id, role, substr(content, 1, 400) FROM messages \
   WHERE content LIKE '%API%' AND role IN ('user','assistant') \
   ORDER BY timestamp DESC LIMIT 20;"
```

Then scroll into the found session with `session_search` as usual.
This fallback reads the `messages` table (`id, session_id, role,
content, timestamp`) — it is a recall aid, not a replacement for the
tool. If the fallback also finds nothing, the answer is "not found in
recorded sessions", with the exact queries tried.

## 6. Answering with citations

- Refer to a session with its `link` value, written verbatim inline
  (it renders as a titled link). Never reconstruct a link from the id.
- Quote the matched message; name the session title + `when` (local).
- **The answer MUST be built from the messages you read.** If you
  already read a session that contains the answer, do NOT answer "I
  don't know / no history" — quote what you read. A session that starts
  a new context does not erase the sessions you just retrieved.
- If the top hit is a compaction summary rather than the real exchange,
  say so and scroll for the uncompacted window.
- If the index is rebuilding (`index_rebuild` in the response), say
  results from older messages may be incomplete until it finishes —
  do not present a thin result as ground truth.

## 7. Anti-patterns

- Do NOT answer "what did we discuss" from model memory without a
  `session_search` call in this turn.
- Do NOT chain more than two discovery queries without scrolling into
  a hit first.
- Do NOT pass `limit: 10` + `detail: full` by default (token burn);
  escalate only when several sessions genuinely compete.
- Do NOT treat "no results" as "it never happened" — history search
  covers recorded sessions only, and the FTS index may lag.
- Do NOT write to `state.db` (no hook, no tool, no SQL write). Ever.

## 8. The thin mayo-observe tools (fallback + typed filters + lessons)

The primary path stays the built-in `session_search` above. When the
built-in is unavailable/fails, or when you need typed filters /
cross-profile search, use the `observe_session_*` tools (module 1,
the same FTS5, read-only, fail-soft — on failure the answer is
"not found", never an invention):

- `observe_session_find(query="topic after:7d")` — the
  `in:/after:/before:/me:` filters can be written inside `query` or
  passed as arguments.
- `observe_session_read(session_id=...)` — read a session / scroll
  around a message (`around_message_id`, `window`).
- `observe_session_timeline()` — recent sessions.
- `observe_session_lesson_save(session_id, topic, lesson)` — save
  ONE lesson from a session you have read (must link back to the
  source session; not audit evidence).
  `observe_session_lesson_list(topic=...)` reads stored lessons.

Audit (module 2) is recorded explicitly when relevant — never
automatically: `observe_auditlog_append(kind="note", note="...")`
for important events (decisions, refusals, corrections). Never write
secrets/raw values into `note`. Chain verification:
`observe_audit_verify(target="auditlog")`.
