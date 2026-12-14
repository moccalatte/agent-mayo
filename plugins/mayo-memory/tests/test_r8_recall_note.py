#!/usr/bin/env python3
"""Tests for mayo-memory 0.3.18: the corpus steering note on
memory_recall results.

Background: a corpus question (how many CellGemma posts do you
have saved, in Indonesian) was answered from memory_recall + the
vault (6 posts; corpus ground truth 10). The recall result carried
nothing reminding the agent that claims are NOT a list of corpus
posts — so the agent answered from the claims. Fix: every
memory_recall result carries a `note` field (RECALL_CORPUS_NOTE)
steering to social_search (the mayo-social-search skill, both DBs).

This test uses the REAL tool handlers via register() + FakeCtx
(the same pattern as the offline probe): vault in a MAYO_VAULT
tmp, _data_dir monkeypatched to tmp (live Hermes resolution does
not exist outside Hermes — without the patch the handler refuses
fail-loud). Stdlib only.
Run: python3 test_r8_recall_note.py (from plugins/mayo-memory/tests/).
"""

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
os.environ["MAYO_VAULT"] = tempfile.mkdtemp(prefix="r8-vault-")

mem = importlib.import_module("mayo-memory")
_DATA_DIR = Path(tempfile.mkdtemp(prefix="r8-memdata-"))
mem._data_dir = lambda: _DATA_DIR  # one fixed dir — remember + recall, one DB


class FakeCtx:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, toolset, schema, handler=None, **kw):
        self.tools[name] = handler

    def register_hook(self, name, fn, **kw):
        pass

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


print(f"== mayo-memory {mem.VERSION} — recall corpus steering note ==")

ctx = FakeCtx()
mem.register(ctx)
recall = ctx.tools["memory_recall"]
remember = ctx.tools["memory_remember"]

# Seed: one mining claim about CellGemma (like the claim the agent
# read live — a mining-result claim, not a corpus post).
seed = json.loads(
    remember(
        {
            "subject": "CellGemma",
            "relation": "dibahas",
            "object": "post CellGemma soal DeepMind",
            "evidence": "sess-recall-test#1",
        }
    )
)
check("seed claim stored", seed.get("ok") is True, str(seed))

# 1. A recall returning claims still carries the steering note.
out = json.loads(recall({"query": "CellGemma"}))
check("recall ok", out.get("ok") is True, str(out))
check("recall returns the claim", len(out.get("results", [])) == 1)
check(
    "recall result carries the note",
    out.get("note") == mem.RECALL_CORPUS_NOTE,
    str(out.keys()),
)
check("note names social_search", "social_search" in out.get("note", ""))
check(
    "note names the mayo-social-search skill",
    "mayo-social-search" in out.get("note", ""),
)
check(
    "note states claims are NOT a list of corpus posts",
    "NOT a list of corpus posts" in out.get("note", ""),
)
check("note names both DBs", "both DBs" in out.get("note", ""))
check(
    "claim content unchanged by the note",
    out["results"][0]["claim"] == "post CellGemma soal DeepMind",
)

# 2. A 0-hit recall ALSO carries the note — an agent getting 0
# claims is still reminded not to answer "no posts" from memory.
out0 = json.loads(recall({"query": "topik-yang-tidak-ada-di-memori"}))
check("recall 0-hit ok", out0.get("ok") is True, str(out0))
check("0-hit recall has no results", out0.get("results") == [])
check("0-hit recall still carries the note", out0.get("note") == mem.RECALL_CORPUS_NOTE)

# 3. The note is deliberately unconditional on query text: the
# agent recall query for a corpus question is usually just the
# topic word ("CellGemma") — a query-based filter would miss
# exactly the case this catches.
check(
    "note constant is one line, no query condition",
    "CellGemma" not in mem.RECALL_CORPUS_NOTE,
)

print(f"== {PASS} passed, {FAIL} failed ==")
sys.exit(1 if FAIL else 0)
