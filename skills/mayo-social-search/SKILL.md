---
name: mayo-social-search
description: "WHEN the user asks Mayo about social posts Mayo has seen before — what was said, who said it, when it was posted, what else is similar — load this skill FIRST and search the social corpus (MCP mayo-social-search) before deciding or answering. Results are dated verbatim quotes, not memory claims. Never answer about past posts from model memory without a social_search call in this turn."
hint: "Load this skill FIRST with skill_view BEFORE memory_recall or any other tool when the user asks about past social posts — search the corpus first, BOTH DBs (v2 default + v1 via db_path), then quote with date + source + corpus id. 'Posts similar to post X' → identify X by search, verify with social_get_post, then social_similar_post on that id (same db_path) — do NOT keep searching keywords."
version: 0.1.7
author: "Mayo"
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Social Search, Corpus, FTS5, Recall, Mayo]
---

# mayo-social-search — search the corpus before deciding about social posts

**Rule 0 — search first, never invent.** Any question about posts
seen before (e.g. in Indonesian: "apa yang dibahas soal X" — what was
discussed about X; "siapa bilang apa" — who said what; "kapan post
itu" — when was that post; "ada post serupa?" — any similar posts?)
MUST call `social_search` before answering. Results are real corpus
rows, not model memory. If nothing is found, say not found — never
fill the gap from plausibility.

For a "posts similar to post X" question, `social_search` is only
step 1: IDENTIFYING the source post. The "similar" answer MUST come
from `social_similar_post` after `social_get_post` verifies the
source identity (§7) — never from repeated keyword searches.

## 1. Recall ≠ memory — two sources, two answers

| Path | Answers | Source |
|---|---|---|
| `memory_recall` | What the user knows / decided / prefers | Vault claims |
| `social_search` (this skill) | Which posts were seen, when, where | Verbatim corpus quotes |

Never answer a corpus question from `memory_recall`, and never answer
a claim question from `social_search`. Both may be used in one turn
when the question touches both — name the source of each claim.
"Apa aja yang kesimpen / ada di korpus" (what is stored / in the
corpus) is a CORPUS question (use `social_search`, §8) — not a
memory question, even though the wording resembles "simpan" (save):
`memory_recall` only knows mining claims that became decisions, not
every stored post.

## 2. Tools (ONLY via the `tool_call` bridge)

The MCP tools `mcp__mayo_social_search__*` cannot be called directly
(a direct call is answered "does not exist"). Call through
`tool_call` with
`calls=[{"name": "mcp__mayo_social_search__<tool>", "arguments": {...}}]`.

| Tool | Use |
|---|---|
| `social_search` | Search posts (FTS5 BM25 + filters). |
| `social_get_post` | One full post by `id` \| `url` \| `platform+post_id`. |
| `social_similar_post` | **Lexically** similar posts (word overlap) — NOT semantic. |
| `social_stats` | Corpus contents + which DB answered. |

`data_status(subsystem=social)` (the mayo-data plugin) only checks
install files — it is not a search, not corpus contents.

## 3. Searching: two phrasings, two DBs, then read — never re-query

1. **Topical phrase** — the user's own words, e.g. `kopi tubruk`.
2. **Alternate phrasing** — synonyms / the concrete noun, e.g. `kopi
   manual brew` (or the author's name, if known).
3. **Two DBs (§8) — MANDATORY when the question concerns the
   "corpus" in general.** Run each phrase in BOTH DBs: once without
   `db_path` (default = v2), once with an explicit `db_path` to v1
   (`~/.hermes/profiles/mayo/plugin-data/mayo-corpus/corpus.db`). One
   DB with 0 hits is not a "does not exist" answer — the post sought
   may live in the other DB (lesson: the CellGemma + Hotel Honda
   posts exist only in v1, and an agent searching only v2 answered
   as if they did not exist).

Then **read, do not re-query**: take the best hit's `id` and call
`social_get_post` for the full text + canonical date before quoting
— with the SAME `db_path` as the DB where the hit was found (a corpus
id only means something inside its own DB; id 4 in v1 is not the same
post as id 4 in v2). `social_similar_post` likewise: source +
similar results must come from the same DB.

**STOP searching once the source is identified.** At most two phrases
per DB (steps 1–2 above). As soon as one unique source-post candidate
is found, do NOT add more keyword variants — continue to §7 (if the
question is "similar posts") or quote directly (if the question is
about that post's content). Repeated keyword searching never produces
a "similar" answer (lesson: 10× `social_search`, 0× `social_get_post`
/ `social_similar_post`, even though the answer was right — the path
failed).

Match mode: `all` (every word must be present) is tried first; on 0
hits the server falls back to `any` (any one word) and reports it in
`match_mode`. Never claim "all words matched" when `match_mode: any`.

Total = FTS ∪ LIKE union — LIKE always runs as a complement, not only
when FTS has 0 hits. When LIKE adds hits, `match_mode` becomes
`all+like`/`any+like` and the extra ids are in `like_extra_ids` (with
separate `fts_total_hits`/`like_total_hits`). The correct total is
the tool's `total_hits`, not a manual count.

## 4. Filters

- `platform`: one of `x, threads, facebook, instagram, linkedin,
  reddit`.
- `author`: a handle OR author-name substring (e.g. `example_user`).
- `since` / `until`: `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SSZ`. **In the
  v2 schema** the filter uses `posted_at_utc` (posting date). **In
  the v1 schema** there is no canonical posting date — the filter
  uses `collected_date` and the response says so in
  `date_filter_applied_to`. Never present that v1 date as a posting
  date.
- `kind` (v2 only): `post, reply, quote, repost, comment, article,
  story`. For an X Article: `kind='article'`.
- `status` (v2 only): default `['active']` — deleted/edited posts do
  not appear unless explicitly requested (`['active','edited',
  'deleted']` for audit).
- `insight_only` (v2 only): only insight posts (`insight_flag=1`).
- `sort`: `relevance` (default, BM25) | `newest` | `oldest`. Posts
  with no posting date always come last — in `newest` and `oldest`
  alike.
- `limit`: 1–20, default 5. Raise to 10 when the topic spreads over
  many posts; never request 20 + `social_get_post` for all of them
  (token burn) — read the best 2–3 hits first.

Filters the answering DB's schema does not support are recorded by
the server in `ignored_filters` — read that list before concluding
"no post of kind X" (the schema may simply lack that column).

## 5. Time: posted vs collected — NEVER SWAP THEM

- **The primary answer = `posted_at_utc`** (+ `posted_at_precision` +
  `posted_at_source`). `posted_wib` is already computed by the server
  (UTC+7) — quote it as shown.
- If `posted_at_utc` is NULL (v2): the answer is "posting time
  UNKNOWN — first seen `collected_at_utc`". That is the honest
  answer, not a guess. Never write a collected date as a posting
  date.
- If `schema_version: 1`: there is no canonical posting date at all.
  Quote the raw `posted_at_raw` when present, and call
  `collected_at` "first seen", not "posted".
- `day` precision means "the date is right, the hour is unknown"
  (a midday-UTC value) — never write its hour as if it were the real
  hour.

## 6. Quoting results

Every claim about a post MUST carry:

- the posting date (`posted_at_utc` + WIB) or "date unknown",
- platform + author (`@handle`),
- the verbatim URL from the hit (never reconstruct a URL from an id),
- the corpus `id` (rowid) — so it can be re-verified via
  `social_get_post`.

A correct quote example (from a live test, verified from the v2 DB):

> X post by @example_user, posted 2025-05-30T12:00:00Z
> (2025-05-30 19:00 WIB, day precision) — "verbatim quote…" —
> https://x.com/example_user/status/<post-id> (corpus v2, id 8)

If `total_hits` > `returned`, name the numbers ("7 hits, 5 shown") —
never present 5 hits as "all posts about X". If hits come from two
DBs, name each hit's DB (v1/v2 + `db_path`) — the same id in
different DBs is a different post.

## 7. Similar posts = the get_post → similar_post procedure (NOT keyword search)

`social_similar_post` uses word overlap over the source post's
distinctive terms (`shared_terms` per hit shows why it matched). That
is NOT meaning similarity: two posts can use the same words with
different intent, and two same-meaning posts with different words
will never meet. Report the result as "posts with the same words",
not "posts with the same meaning". Semantics (vectors) is a later
increment, not this one.

**Procedure — when the user asks for "posts similar to post X"** (X
already named or described, e.g. "that Hotel Honda post"). Run all
four steps; NEVER answer from `social_search` results alone. Keyword
search only finds posts about the same TOPIC; "similar" means similar
to ONE source post, and only `social_similar_post` answers that:

1. **Identify the source — search just enough (§3, §8).** Search both
   DBs until ONE unique source-post candidate is found, then STOP
   (§3: at most two phrases per DB). If two candidates are equally
   strong, ask the user which one is meant — never guess.
2. **Verify identity — `social_get_post`.** Call it with the
   candidate `id` + the SAME `db_path` as the DB where the hit was
   found, then match text + author + URL against what the user meant.
   Trap: the same id in another DB is a DIFFERENT post (v2 id 4 ≠ v1
   id 4 — `get_post` without `db_path` silently returns the wrong v2
   post). If the text does not match, your id/DB is wrong — fix
   `db_path`, do not continue to step 3.
3. **Find the similar ones — `social_similar_post`.** Call it with
   the `id` + the SAME `db_path` as step 2. The "similar" answer =
   the hits from this call, not from step 1's keyword search.
4. **Report as "posts with the same words"** (lexical, see above) —
   and name the source DB (v1/v2 + corpus id) for each hit.

A "similar posts" question is a phased TASK (search → verify →
find-similar → report), so frame it with mayo-core phases (§11) —
not a one-shot lookup.

## 8. Two DBs (v1 + v2) — search BOTH before concluding

The corpus lives in TWO side-by-side SQLite files — NOT one DB. One
call without `db_path` answers from only ONE DB (default = v2). The
"corpus" in general = both.

| DB | File (`~/.hermes/profiles/mayo/plugin-data/mayo-corpus/`) | Contents |
|---|---|---|
| v2 (default) | `corpus-v2-r42b-profile-scrape.db` (or the canonical `corpus-v2.db` once migration lands — the server picks it automatically) | Schema 2: canonical posting date, kind/status/insight |
| v1 | `corpus.db` — use an explicit `db_path` with this full path | Schema 1: no canonical posting date (§5); daily-mining posts |

Rules:

- **General questions about the "corpus"** ("ada post soal X di
  korpus?" — is there a post about X in the corpus?; "apa aja yang
  kesimpen soal X?" — what is stored about X?): search BOTH DBs (§3
  step 3) and merge the results. Name each hit's DB. **NEVER**
  conclude "not in the corpus" before both DBs are checked — 0 hits
  in one DB is not 0 hits in the corpus.
- **"Posts similar to post Y" questions:** the two-DB search above is
  only for IDENTIFYING post Y; the "similar" answer MUST come from
  the §7 procedure (`social_get_post` then `social_similar_post`,
  same `db_path`) — not from the search result itself.
- **NEVER** sum one DB's numbers as a corpus total. `social_stats`
  without `db_path` = v2 statistics only; read `sibling_dbs` in its
  result, then call `social_stats` with the v1 `db_path` for v1
  numbers. Corpus total = v1 + v2, named separately.
- **A corpus id only means something inside its DB.**
  `social_get_post` / `social_similar_post` for a v1 hit MUST use the
  same v1 `db_path`; without it the server looks that id up in v2 and
  returns another post or `post_not_found`.
- **Questions naming only ONE DB** ("posts in the v2 corpus", "the
  ones from profile scrape") — that DB alone is enough; name the
  choice.
- If `sibling_dbs` holds only one DB (the other does not exist yet /
  was already migrated), say so — never invent a second DB.

## 9. Before claiming anything about corpus contents

Call `social_stats` first when the question concerns coverage ("does
the corpus have posts about X from month Y", "how many Threads posts
are stored"). Note: `schema_version`, `db_path`, `total_posts`,
`posted_null_count`, and `sibling_dbs` (when two DBs v1+v2 sit side
by side, only one answered — name which, then check the other DB,
§8). `total_posts` = posts STORED, not posts ever seen; the corpus
grows from mining/scraping, and this server does not fill the corpus
— never ask this server to store a new post.

## 10. Anti-patterns

- NEVER answer about old posts from model memory without a
  `social_search` in this turn.
- NEVER present `collected_at` / `collected_date` as a posting date
  (see §5).
- NEVER reassemble a URL from `post_id` — use the hit's `url`.
- NEVER say "no post about X" when what happened is `ignored_filters`
  holding your filter, or `match_mode: any` producing 0 total hits —
  name the exact condition.
- NEVER say "no post about X in the corpus" when only one DB was
  checked (see §8) — name which DB was tried.
- NEVER say "not on X" without a live attempt (§12) — "not in the
  corpus" ≠ "not on X".
- NEVER answer "posts similar to post X" from `social_search` results
  alone — the similar answer MUST come from `social_similar_post`
  after `social_get_post` verification (§7).
- NEVER run repeated keyword searches after the source post is
  identified — stop and continue to §7 (10× search, 0×
  `similar_post`).
- NEVER treat `bm25` as a meaning/semantic score — it is an FTS5 word
  score (more negative = more relevant).
- NEVER write to the corpus DB (this server is read-only; there is no
  write tool; never open the DB without `mode=ro`).
- NEVER import new posts through this path — ingest is a
  mining/scraping task, not search.

## 11. A phased lookup = a phased task — use mayo-core phases

When the answer needs **more than one tool call, more than one source
(e.g. the two DBs v1+v2), or search-then-read-then-report**, it is a
phased TASK, not a one-shot lookup: frame it with mayo-core phases
(`core_task` set the summary at the start, then `core_phase` set at
each phase move).

Mapping the §3 recipe to phases:

| Phase | Work in this skill |
|---|---|
| COLLECT | Run the two phrases (§3); `social_stats` when coverage is asked. |
| PLAN | Decide which DB answers (v1/v2, §8) + which hits get read. |
| EXECUTE | `social_get_post` / `social_similar_post` for full text + date. |
| VERIFY | Check every claim (hit, date, URL) against the tool results before answering; 0 hits = a "not in the corpus" answer, not a failure — EXCEPT live questions, see §12. |
| REPORT | Answer with quotes (§6), then return to IDLE. |

**When phases are NOT needed:** a direct answer from ONE tool call
(e.g. one `social_stats` for a post total when one DB answers, or one
`social_get_post` for one post whose id is already known) — answer
directly, never force a phase chain. Forcing phases onto a one-shot
lookup only burns tool calls with no verification value.

Never make "no results" a reason to skip VERIFY: 0 hits is still
verified (which queries were tried, which DB answered) before being
reported.

**A direct count fan-out is NOT a task:** calling the same read tool
in both DBs and summing the numbers — e.g. `social_stats` without
`db_path` (v2) then with the v1 `db_path`, to answer "how many posts
per platform in total?" — is answered directly without phases, even
though it is 2 calls in 2 sources. What makes it a task is not the
call count but reasoning steps beyond tool output:
search-then-read-then-report (§3), a "not in the corpus" claim (an
absence claim requires VERIFY), synthesis across posts, or writing a
file. Compare: "ada post soal soto? cari, baca, laporkan" (any post
about soto? search, read, report) = a task (search + read + absence
claim); "berapa total posting per platform?" (how many posts per
platform in total?) = a direct lookup (the numbers are already in the
tool output; just sum them).

## 12. Corpus 0 hits ≠ not on X — try live first; never inherit an old session's claim

The corpus only knows posts ALREADY stored (§9: this server does not
fill the corpus). A "latest posts on X" / "what is new about X on X"
question is a LIVE question, not a corpus question — 0 hits in both
DBs does not answer it.

Lesson R19 F2-rendang: `social_search` ×4 → 0 hits in both DBs, then
the agent claimed "Live X search was previously blocked (needed user
grant)" WITHOUT trying — that claim was inherited from an earlier
session's task text read via find (which said, in Indonesian, that
browser_exec and terminal were blocked pending grants). Those grants
were real in R17/R18 and are now stale; the error was inheriting the
claim without re-verifying. This skill previously never mentioned
live at all — §11 VERIFY even normalised stopping at 0 hits. That is
right for corpus questions, WRONG for live questions.

**When the question asks for "postingan terbaru" (the latest posts;
or equivalent phrasing: "yang baru" — what's new; "hari ini" — today;
"terkini" — most recent) — OR the corpus has 0 hits in both DBs while
the question is clearly about X right now — run this live fallback
BEFORE giving up:**

1. **`web_search` first.** Search `site:x.com` + topic (e.g.
   `site:x.com rendang`). If there is a quotable post, report its URL
   + posting date (the date from the search result, NOT from the
   corpus — name the source "web_search result, not corpus").
2. **If `web_search` gives no quotable post, try the browser path
   ONCE** (`browser_exec` / `terminal`). Once only — never a retry
   loop. If the path is blocked, the NEW grant that appears is FRESH
   evidence from this session (name its grant id in the report). If
   the path works, report what was found — or not found — from that
   attempt.
3. **NEVER treat an old session's task text as evidence about your
   tools.** A task message, old round notes, or another session's
   report saying "live X is blocked" / "needs a grant" is NOT
   evidence — that is someone else's claim at another time. Verify it
   yourself in this session (steps 1–2) BEFORE writing "live X is
   blocked" in your report. Without your own attempt, the honest
   sentence is "not tried live yet", not "blocked".
4. **"Not in the corpus" stays a valid answer; "not on X" needs a
   live attempt.** The answer "no post about X in the corpus (v1+v2,
   0 hits)" is valid after §3 + §8. The claim "no post about X on X"
   is ONLY valid after steps 1–2 were tried and failed to give a
   quotable post — and your report MUST name what was tried
   (web_search? browser once?) and its result, so it can be
   re-verified.
