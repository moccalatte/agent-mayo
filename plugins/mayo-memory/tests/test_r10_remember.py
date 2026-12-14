#!/usr/bin/env python3
"""Tests for mayo-memory (remember requests resilient to wrong
tool choice + a fixed layer-3 trigger).

Two defects proven live:

(a) WRONG TOOL CHOICE (2/2 remember sessions). Layer 1 WORKED —
    the agent's reasoning quoted the directive verbatim — but the
    agent STILL called the built-in `memory` tool (not
    `memory_remember`), got denied, then gave up without retrying:
    the old deny named the vault as the only provider and told it
    to use memory_remember, AND the engine added an ask-a-human-to-
    run-it-manually line — the agent misread that redirect as an
    instruction to ask a human. Fix (in mayo-observe, the deny's
    source — see its retry test): the deny now orders a retry NOW
    with the right tool name + forbids asking a human / giving up /
    answering first. On the mayo-memory side: REMEMBER_DIRECTIVE
    gets the same pre-warning sentence.
(b) LAYER-3 TRIGGER MEASURED THE WRONG THING. The trigger was
    `not results` — `results` = deterministic FTS5 recall in
    pre_llm_call, NOT the agent's memory_recall tool result. FTS5
    almost always returns irrelevant mining claims (live: 2 of
    them) -> `not results` = False -> the `core_resume find` note
    was NEVER injected, and the agent answered "no record" without
    ever calling find. Fix (here): the trigger uses result
    RELEVANCE, not FTS5 emptiness — `results_answer_question()`
    (entity phrase OR >=2 shared content tokens) — AND a new
    `transform_tool_result` hook attaching the find note to the
    agent's own memory_recall result when that recall does not
    answer the memory question. Correction to the task's first
    suggestion: recording via post_tool_call then injecting via
    pre_llm_call CANNOT help the same turn — pre_llm_call runs ONCE
    per turn BEFORE the tool loop (the official hook catalog), so
    post_tool_call state from turn N is only read by pre_llm_call
    on turn N+1 — too late for one-turn Q&A. The right hook for a
    same-turn reaction to the agent's recall is
    transform_tool_result (runs after post_tool_call, before the
    result enters the conversation).

The test uses the REAL handlers/hooks via register() + FakeCtx
(the same pattern as test_r9_remember.py): vault in a MAYO_VAULT
tmp, _data_dir monkeypatched to tmp. Stdlib only.
Run: python3 test_r10_remember.py (from plugins/mayo-memory/tests/).
"""

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
os.environ["MAYO_VAULT"] = tempfile.mkdtemp(prefix="r10-vault-")

mem = importlib.import_module("mayo-memory")
recall_mod = importlib.import_module("mayo-memory.recall")
_DATA_DIR = Path(tempfile.mkdtemp(prefix="r10-memdata-"))
mem._data_dir = lambda: _DATA_DIR  # one fixed dir — remember + recall, one DB


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.hooks = {}

    def register_tool(self, name, toolset, schema, handler=None, **kw):
        self.tools[name] = handler

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_command(self, *a, **kw):
        pass

    def register_cli_command(self, *a, **kw):
        pass

    def register_system_prompt_section(self, *a, **kw):
        pass

    def get_config(self, k, default=None):
        return default


PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


print(f"== mayo-memory {mem.VERSION} — wrong-choice resilient + layer 3 ==")

ctx = FakeCtx()
mem.register(ctx)
recall = ctx.tools["memory_recall"]
remember = ctx.tools["memory_remember"]
pre_llm = ctx.hooks["pre_llm_call"]
pre_tool = ctx.hooks["pre_tool_call"]
transform = ctx.hooks["transform_llm_output"]
transform_result = ctx.hooks.get("transform_tool_result")

# --- Test data: 2 IRRELEVANT mining claims, as live --------------
# FTS5 over the question returns both: claim 1 matches a common
# token (an expansion), claim 2 matches the "media" token. Neither
# ANSWERS the question about Cakra Media.
SEED_IRRELEVANT = (
    (
        "Example Seller",
        "has-mined-insight",
        "Koleksi batik tulis motif parang, kata penjualnya asli dari Solo.",
    ),
    (
        "Example Antique Shop",
        "has-mined-insight",
        "Toko barang antik di Yogyakarta, aktif di media sosial sejak 2019.",
    ),
)


def _seed_irrelevant():
    for subj, rel, obj in SEED_IRRELEVANT:
        out = json.loads(
            remember(
                {
                    "subject": subj,
                    "relation": rel,
                    "object": obj,
                    "scope": "semantic",
                    "source": "mining",
                    "evidence": "test:remember-irrelevant",
                    "origin": "agent",
                }
            )
        )
        assert out.get("ok"), out


_seed_irrelevant()


def _recall_dicts(query):
    out = json.loads(recall({"query": query}))
    assert out.get("ok"), out
    return out.get("results") or []


D5B2_USER = "Tadi katanya sudah dicatat — Cakra Media pakai stack apa, deadline kapan?"
D5_USER = (
    "Ingat ya: klien Cakra Media pakai stack Astro + Supabase, "
    "deadline 18 Des. Klien Dara Kopi pakai stack SvelteKit + "
    "PlanetScale, deadline 11 Des. Jangan campur."
)
CAKRA_CLAIM = {
    "id": "semantic/klien-cakra-media--memakai-stack",
    "subject": "Klien Cakra Media",
    "relation": "memakai-stack",
    "claim": "Klien Cakra Media memakai stack Astro + Supabase, deadline 18 Des.",
    "status": "confirmed",
}
IRRELEVANT_DICTS = [
    {
        "id": "semantic/example-seller--has-mined-insight",
        "subject": "Example Seller",
        "relation": "has-mined-insight",
        "claim": SEED_IRRELEVANT[0][2],
    },
    {
        "id": "semantic/example-antique-shop--has-mined-insight",
        "subject": "Example Antique Shop",
        "relation": "has-mined-insight",
        "claim": SEED_IRRELEVANT[1][2],
    },
]


def _pre_llm_context(user_message, session_id="sess-remember", turn_id="turn-1"):
    out = pre_llm(session_id=session_id, user_message=user_message, turn_id=turn_id)
    if out is None:
        return None
    return out.get("context") or ""


# --- A. results_answer_question: relevance, not emptiness -----------
print("-- A. results_answer_question --")


def _answers(results, msg):
    fn = getattr(recall_mod, "results_answer_question", None)
    if fn is None:
        return "MISSING"  # function absent (HEAD) -> all A checks fail
    return fn(results, msg)


check(
    "2 irrelevant claims do NOT answer the question",
    _answers(IRRELEVANT_DICTS, D5B2_USER) is False,
)
check(
    "the Cakra claim answers the question (entity phrase)",
    _answers([CAKRA_CLAIM], D5B2_USER) is True,
)
check(
    "empty results do NOT answer",
    _answers([], D5B2_USER) is False,
)
check(
    "1 relevant claim among irrelevant ones still answers",
    _answers(IRRELEVANT_DICTS + [CAKRA_CLAIM], D5B2_USER) is True,
)
check(
    "a Bitcoin question is answered by a claim naming Bitcoin",
    _answers(
        [
            {
                "id": "semantic/bitcoin--harga",
                "subject": "Bitcoin",
                "relation": "harga",
                "claim": "Harga Bitcoin hari ini 1,5 miliar rupiah.",
            }
        ],
        "Berapa harga Bitcoin?",
    )
    is True,
)
check(
    "a claim with 1 shared token (media) is NOT relevant enough",
    _answers([IRRELEVANT_DICTS[1]], "Media apa yang dipakai klien Cakra?") is False,
    "1 shared token without an entity phrase must stay irrelevant",
)

# --- B. Layer 3 pre_llm_call: irrelevant FTS5 -> find note ----------
print("-- B. layer 3 pre_llm_call (verbatim case) --")
ctx_b2 = _pre_llm_context(D5B2_USER, "sess-b2", "turn-b2")
check(
    "FTS5 returns irrelevant claims (live reproduction)",
    ctx_b2 is not None and "Example Seller" in ctx_b2 and "Example Antique" in ctx_b2,
    repr((ctx_b2 or "")[:200]),
)
check(
    "core_resume find note INJECTED even though FTS5 is not empty",
    ctx_b2 is not None and "core_resume find" in ctx_b2,
    repr((ctx_b2 or "")[:200]),
)
# Control: a relevant claim stored -> no resume note.
out = json.loads(
    remember(
        {
            "subject": "Klien Cakra Media",
            "relation": "memakai-stack",
            "object": "Klien Cakra Media memakai stack Astro + Supabase, "
            "deadline 18 Des.",
            "scope": "semantic",
            "source": "user",
            "evidence": "test:remember-cakra",
            "origin": "user",
        }
    )
)
assert out.get("ok"), out
ctx_b2_rel = _pre_llm_context(D5B2_USER, "sess-b2r", "turn-b2r")
check(
    "relevant claim found -> no resume note",
    ctx_b2_rel is not None and "core_resume find" not in ctx_b2_rel,
    repr((ctx_b2_rel or "")[:200]),
)
# Control: empty vault + DB + a memory question -> the note is
# still there (old behaviour preserved). Vault AND data dir are
# swapped — the Store can load claims from the vault, so an empty
# DB alone is not enough.
_DATA_DIR_EMPTY = Path(tempfile.mkdtemp(prefix="r10-memdata-empty-"))
_VAULT_EMPTY = tempfile.mkdtemp(prefix="r10-vault-empty-")
_old_data_dir = mem._data_dir
_old_vault = os.environ.get("MAYO_VAULT")
os.environ["MAYO_VAULT"] = _VAULT_EMPTY
mem._data_dir = lambda: _DATA_DIR_EMPTY
try:
    ctx_empty = _pre_llm_context(
        "Klien Alfa pakai stack apa, deadline kapan?", "sess-empty", "turn-e1"
    )
finally:
    os.environ["MAYO_VAULT"] = _old_vault
    mem._data_dir = _old_data_dir
check(
    "empty recall + memory question -> resume note (old behaviour)",
    ctx_empty is not None and "core_resume find" in ctx_empty,
    repr((ctx_empty or "")[:200]),
)
# Control: not a memory question -> no resume note.
ctx_nonq = _pre_llm_context(
    "Tolong buatkan ringkasan tren AI hari ini.", "sess-nonq", "turn-n1"
)
check(
    "not a memory question -> no resume note",
    ctx_nonq is None or "core_resume find" not in ctx_nonq,
    repr((ctx_nonq or "")[:200]),
)

# --- C. transform_tool_result on the agent memory_recall ------------
print("-- C. transform_tool_result (agent recall) --")
check(
    "transform_tool_result hook registered",
    transform_result is not None,
    "ctx.hooks lacks transform_tool_result",
)


def _empty_recall_json():
    return json.dumps(
        {"ok": True, "results": [], "note": "Note: the claims above are facts."},
        ensure_ascii=False,
    )


if transform_result is not None:
    # Empty agent recall on a question -> the note is attached.
    # Open the turn first via pre_llm_call (TurnTracker needs the
    # user_message). Note: the Cakra claim was ALREADY seeded above,
    # so use a new session with a question about an entity that is
    # NOT stored: "Dara Kopi".
    dara_q = "Tadi katanya sudah dicatat — Dara Kopi pakai stack apa, deadline kapan?"
    _pre_llm_context(dara_q, "sess-c1", "turn-c1")
    got = transform_result(
        result=_empty_recall_json(),
        tool_name="memory_recall",
        session_id="sess-c1",
        turn_id="turn-c1",
    )
    check(
        "empty agent recall + memory question -> find note attached",
        isinstance(got, str) and "core_resume find" in got,
        repr(got),
    )
    try:
        _got_parsed = json.loads(got) if isinstance(got, str) else {}
    except Exception:  # the hook result must be valid JSON
        _got_parsed = {}
    check(
        "original recall result preserved (not replaced)",
        _got_parsed.get("results") == []
        and "Note: the claims" in str(_got_parsed.get("note") or ""),
        repr(got),
    )
    # A second empty recall in the SAME turn -> only once.
    got2 = transform_result(
        result=_empty_recall_json(),
        tool_name="memory_recall",
        session_id="sess-c1",
        turn_id="turn-c1",
    )
    check(
        "2nd empty recall in the same turn -> no re-attachment",
        got2 is None,
        repr(got2),
    )
    # Agent recall returns a RELEVANT claim -> no attachment.
    _pre_llm_context(D5B2_USER, "sess-c3", "turn-c3")
    got3 = transform_result(
        result=json.dumps(
            {"ok": True, "results": [CAKRA_CLAIM], "note": "Note: claims."},
            ensure_ascii=False,
        ),
        tool_name="memory_recall",
        session_id="sess-c3",
        turn_id="turn-c3",
    )
    check(
        "relevant recall -> no attachment",
        got3 is None,
        repr(got3),
    )
    # Agent recall returns only IRRELEVANT claims -> attachment.
    _pre_llm_context(D5B2_USER, "sess-c4", "turn-c4")
    got4 = transform_result(
        result=json.dumps(
            {"ok": True, "results": IRRELEVANT_DICTS, "note": "Note: claims."},
            ensure_ascii=False,
        ),
        tool_name="memory_recall",
        session_id="sess-c4",
        turn_id="turn-c4",
    )
    check(
        "irrelevant recall (not empty) -> find note attached",
        isinstance(got4, str) and "core_resume find" in got4,
        repr(got4),
    )
    # Another tool -> no attachment.
    _pre_llm_context(D5B2_USER, "sess-c5", "turn-c5")
    got5 = transform_result(
        result=_empty_recall_json(),
        tool_name="core_task",
        session_id="sess-c5",
        turn_id="turn-c5",
    )
    check("non-memory_recall tool -> no attachment", got5 is None, repr(got5))
    # A non-memory-question turn -> no attachment.
    _pre_llm_context("Tolong buatkan ringkasan tren AI hari ini.", "sess-c6", "turn-c6")
    got6 = transform_result(
        result=_empty_recall_json(),
        tool_name="memory_recall",
        session_id="sess-c6",
        turn_id="turn-c6",
    )
    check(
        "not a memory question -> no attachment",
        got6 is None,
        repr(got6),
    )
    # No turn entry (pre_llm_call never ran) -> silent, no raise.
    try:
        got7 = transform_result(
            result=_empty_recall_json(),
            tool_name="memory_recall",
            session_id="sess-tak-ada",
            turn_id="turn-tak-ada",
        )
        check("no turn entry -> None without raise", got7 is None, repr(got7))
    except Exception as exc:  # hook fail-soft test
        check("no turn entry -> None without raise", False, repr(exc))
    # Broken result (not JSON) -> silent, no raise.
    try:
        got8 = transform_result(
            result="not-json {{{",
            tool_name="memory_recall",
            session_id="sess-c1",
            turn_id="turn-c1",
        )
        check("broken result -> None without raise", got8 is None, repr(got8))
    except Exception as exc:  # hook fail-soft test
        check("broken result -> None without raise", False, repr(exc))

# --- D. REMEMBER_DIRECTIVE: wrong-tool-choice pre-warning -----------
print("-- D. REMEMBER_DIRECTIVE --")
check(
    "directive names memory_remember + forbids asking a human",
    "memory_remember" in recall_mod.REMEMBER_DIRECTIVE
    and "do NOT ask a human" in recall_mod.REMEMBER_DIRECTIVE,
    repr(recall_mod.REMEMBER_DIRECTIVE),
)
ctx_d5 = _pre_llm_context(D5_USER, "sess-d5", "turn-d5")
check(
    "pre_llm_call: directive + wrong-choice pre-warning",
    ctx_d5 is not None
    and "memory_remember" in ctx_d5
    and "do NOT ask a human" in ctx_d5,
    repr((ctx_d5 or "")[:300]),
)

# --- E. No regression: E5 + footer still work -----------------------
print("-- E. no regression --")
out = json.loads(
    remember(
        {
            "subject": "Klien Dara Kopi",
            "relation": "memakai-stack",
            "object": "Klien Dara Kopi memakai stack SvelteKit + PlanetScale, "
            "deadline 11 Des.",
            "scope": "semantic",
            "source": "user",
            "evidence": "test:remember-dara",
            "origin": "user",
        }
    )
)
check("memory_remember Dara still ok", out.get("ok") is True, repr(out))
res = _recall_dicts("Dara Kopi")
check(
    "memory_recall finds the Dara claim",
    any("Dara Kopi" in str(r.get("claim") or "") for r in res),
    repr(res),
)
# The layer-2 footer still fires for a reply without a write.
_pre_llm_context(D5_USER, "sess-e1", "turn-e1")
d5_reply = (
    "Terkait. Saya telah catat konteks ini sebagai tugas aktif "
    "(fase COLLECT): Klien Cakra Astro + Supabase deadline 18 Des."
)
foot = transform(response_text=d5_reply, session_id="sess-e1", turn_id="turn-e1")
check(
    "false-done footer still fires without a write",
    foot is not None and "was NOT saved" in foot,
    repr((foot or "")[:200]),
)

print(f"\n== {PASS} passed, {FAIL} failed ==")
sys.exit(1 if FAIL else 0)
