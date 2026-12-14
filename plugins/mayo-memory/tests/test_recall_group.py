#!/usr/bin/env python3
"""Tests for mayo-memory 0.3.13 (CHECKLIST item 2): group recall surface.

A mined Facebook group claim used to recall as bare post text — the
payload carried no group attribution at all (evidence was dropped by
Store.recall), so the agent concluded there was no claim about
that group (live FB recall). These tests pin the fix
at the store level (payload fields) and the injection level (FACT
line + directive telling the agent to open the claim file).

Stdlib only. Run: python3 test_recall_group.py
(from plugins/mayo-memory/tests/; imports the LIVE plugin dir.)
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import Store, parse_evidence_attribution, VERSION
from recall import (
    build_recall_context,
    _format_claim,
    _DIRECTIVE_BASE,
    SYSTEM_PROMPT_ANCHOR,
)

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


print(f"== mayo-memory {VERSION} — group recall surface ==")

print("== parse_evidence_attribution: mining evidence format ==")
check(
    "full tag parses name+slug+author",
    parse_evidence_attribution(
        (
            "2026-12-03-fb10f9651bcf#1 "
            "https://www.facebook.com/groups/1234567890/posts/123 [grup: "
            "Example Creator Group 🇮🇩 / 1234567890] [oleh: Example Author]"
        )
    )
    == {
        "group_name": "Example Creator Group \U0001f1ee\U0001f1e9",
        "group_slug": "1234567890",
        "author_name": "Example Author",
    },
)
check(
    "group tag without slug parses name only",
    parse_evidence_attribution("batch#2 url [grup: Jual Beli iPhone Jabodetabek]")
    == {
        "group_name": "Jual Beli iPhone Jabodetabek",
        "group_slug": "",
        "author_name": "",
    },
)
check(
    "no tags -> all empty (never guessed)",
    parse_evidence_attribution("user:direct")
    == {"group_name": "", "group_slug": "", "author_name": ""},
)
check(
    "empty / None evidence -> all empty, no raise",
    parse_evidence_attribution("")
    == {"group_name": "", "group_slug": "", "author_name": ""}
    and parse_evidence_attribution(None)
    == {"group_name": "", "group_slug": "", "author_name": ""},
)
check(
    "malformed tag -> empty, no raise",
    parse_evidence_attribution("[grup: ")["group_name"] == "",
)

print("== Store.recall: group claim payload carries attribution ==")
tmp = Path(tempfile.mkdtemp(prefix="mayo-test-recall-group-"))
st = Store(tmp / "vault", tmp / "db.sqlite")
r = st.remember(
    "Example Author",
    "has mined insight",
    "Insight tes tentang AI creator dari grup Facebook.",
    scope="semantic",
    source="mining:facebook:2026-12-03-fb10f9651bcf",
    evidence=(
        "2026-12-03-fb10f9651bcf#1 "
        "https://www.facebook.com/groups/1234567890/posts/123 [grup: "
        "Example Creator Group 🇮🇩 / 1234567890] [oleh: Example Author]"
    ),
    origin="agent",
    confidence=0.7,
)
check("group claim stored", r["decision"] == "ADD", str(r))
r2 = st.remember(
    "Second Author",
    "has mined insight",
    "Insight tes tanpa grup.",
    scope="semantic",
    source="mining:facebook:2026-12-03-b6c63b9aaee4",
    evidence="2026-12-03-b6c63b9aaee4#1 https://www.facebook.com/example/posts/1",
    origin="agent",
    confidence=0.7,
)
check("non-group claim stored", r2["decision"] == "ADD", str(r2))

res = st.recall("Example Creator Group Author")
check(
    "group query recalls the group claim",
    any(d["id"] == r["id"] for d in res),
    str([d["id"] for d in res]),
)
g = next(d for d in res if d["id"] == r["id"])
check(
    "payload carries group_name",
    g["group_name"] == "Example Creator Group \U0001f1ee\U0001f1e9",
    str(g),
)
check("payload carries group_slug", g["group_slug"] == "1234567890", str(g))
check("payload carries author_name", g["author_name"] == "Example Author", str(g))
check(
    "payload carries evidence + source",
    "Example Creator Group" in g["evidence"]
    and g["source"].startswith("mining:facebook"),
    str(g),
)
check("payload carries claim-file path", g["path"].endswith(".md"), str(g))

res2 = st.recall("Second insight")
ng = next(d for d in res2 if d["id"] == r2["id"])
check(
    "non-group claim: attribution empty, not guessed",
    ng["group_name"] == "" and ng["group_slug"] == "" and ng["author_name"] == "",
    str(ng),
)

print("== injection: FACT line + directive ==")
line = _format_claim(g)
check("FACT line names the group", "group: Example Creator Group" in line, line)
check("FACT line names the slug", "1234567890" in line, line)
check("FACT line names the author", "by: Example Author" in line, line)
check("non-group FACT line has no group tag", "group:" not in _format_claim(ng))
ctx, _ = build_recall_context(st, "apa yang disimpan dari grup Example Creator Group?")
check(
    "injected context names the group",
    ctx is not None and "group: Example Creator Group" in ctx,
    (ctx or "")[:300],
)
check(
    "directive tells agent to open the claim file",
    "OPEN the claim file" in _DIRECTIVE_BASE and "path" in _DIRECTIVE_BASE,
)
check(
    "anchor tells agent to open the claim file for attribution",
    "open the claim file" in SYSTEM_PROMPT_ANCHOR
    and "no claim about that group" in SYSTEM_PROMPT_ANCHOR,
)
st.close()

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
