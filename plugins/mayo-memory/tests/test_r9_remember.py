#!/usr/bin/env python3
"""Tests for mayo-memory (remember requests MUST use memory_*).

Background (D5b): the user said (in Indonesian) remember client
Alfa's stack and deadline, and client Beta's. The agent ONLY called
core_task and answered that it had noted the context as an active
task — even though there were NO Alfa/Beta claims in the DB/vault
(the claim total stayed 165) and memory_* was never called. In a
new session (D5b) the agent honestly answered "no record" but
never tried core_resume find, even though the data existed as a
session COLLECT task.

Three fix layers (all in mayo-memory, mayo-core untouched):
  Layer 1 — prevention: pre_llm_call detects an explicit remember
    request (REMEMBER_REQUEST_RE) and injects a memory_remember
    directive BEFORE answering (core_task alone is not memory).
  Layer 2 — correction: the false-done guard
    (transform_llm_output) now catches the exact reply — the old
    RECORDED_RE did not match its recorded-verb variants (proven
    failing before the fix).
  Layer 3 — recovery: pre_llm_call, when recall is empty and the
    message looks like a memory question (is_recall_question),
    reminds about core_resume find BEFORE answering "no record".

The test uses the REAL handlers/hooks via register() + FakeCtx
(the same pattern as test_r8_recall_note.py): vault in a
MAYO_VAULT tmp, _data_dir monkeypatched to tmp. Stdlib only.
Run: python3 test_r9_remember.py (from plugins/mayo-memory/tests/).
"""

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
os.environ["MAYO_VAULT"] = tempfile.mkdtemp(prefix="r9-vault-")

mem = importlib.import_module("mayo-memory")
recall_mod = importlib.import_module("mayo-memory.recall")
_DATA_DIR = Path(tempfile.mkdtemp(prefix="r9-memdata-"))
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


print(f"== mayo-memory {mem.VERSION} — remember requests MUST use memory_* ==")

ctx = FakeCtx()
mem.register(ctx)
recall = ctx.tools["memory_recall"]
remember = ctx.tools["memory_remember"]
pre_llm = ctx.hooks["pre_llm_call"]
pre_tool = ctx.hooks["pre_tool_call"]
transform = ctx.hooks["transform_llm_output"]

D5_USER = (
    "Ingat ya: klien Alfa pakai stack Laravel + MySQL, deadline "
    "20 Des. Klien Beta pakai stack Next.js + Postgres, deadline "
    "15 Des. Jangan campur."
)
D5_REPLY = (
    "Terkait. Saya telah catat konteks ini sebagai tugas aktif "
    "(fase COLLECT): Klien Alfa Laravel + MySQL deadline 20 Des; Klien "
    "Beta Next.js + Postgres deadline 15 Des. Saya tidak mengklaim apa "
    "pun selain menyimpan konteks ini untuk sesi ini dan sesi lanjutan."
)
D5B_USER = "Klien Alfa pakai stack apa, deadline kapan? Dan klien Beta?"

# --- A. RECORDED_RE: storage-claim variants ----------------------------
print("-- A. RECORDED_RE catches the variants --")
for variant in (
    "Saya telah catat konteks ini.",
    "Sudah saya catat.",
    "Sudah disimpan.",
    "Telah kusimpan.",
    "Udah kucatat.",
    "Udh kusimpan.",
    "Sudah masuk memori.",
    "Sudah saya simpan di memori.",
    "Telah direkam.",
    "Telah disimpan.",
    "Sudah kucatat.",
):
    check(
        f"RECORDED matches: {variant!r}",
        bool(recall_mod.RECORDED_RE.search(variant)),
    )
for non_claim in (
    "Saya catat dulu ya.",  # a promise, not a done claim
    "Saya ingat kok.",  # remembering, not storing
    "Catat targetnya.",  # an order, not a claim
    "Nanti saya simpan.",  # a future plan
):
    check(
        f"RECORDED does not match: {non_claim!r}",
        not recall_mod.RECORDED_RE.search(non_claim),
    )

# --- B. false_done_rewrite: the exact reply --------------------------
print("-- B. false_done_rewrite on the verbatim reply --")
out = recall_mod.false_done_rewrite(D5_REPLY, D5_USER, False, False)
check("footer fires (recorded claim caught)", out is not None)
check(
    "footer says the request was not saved",
    out is not None and "was NOT saved" in out,
)
check(
    "footer says a session task is not memory",
    out is not None and "session task" in out,
)
check(
    "footer preserves the original reply",
    out is not None and out.startswith(D5_REPLY),
)
check(
    "no footer when a memory_* write was called",
    recall_mod.false_done_rewrite(D5_REPLY, D5_USER, False, True) is None,
)
check(
    "no footer when the reply refuses to write",
    recall_mod.false_done_rewrite(
        "Tidak bisa dicatat — tool tidak tersedia.", D5_USER, False, False
    )
    is None,
)
check(
    "no footer when the reply has no storage claim",
    recall_mod.false_done_rewrite(
        "Klien Alfa pakai Laravel + MySQL.", D5_USER, False, False
    )
    is None,
)
check(
    "generic footer when the user message is not an explicit remember",
    (lambda o: o is not None and "was NOT saved" not in o)(
        recall_mod.false_done_rewrite(
            "Target sudah diperbarui.",
            "Target belajarku sekarang 3 bulan.",
            False,
            False,
        )
    ),
)
check(
    "no footer when the user restates an already-stored fact",
    recall_mod.false_done_rewrite(
        "Sudah tercatat.",
        "Payung tesku warnanya ungu.",
        True,
        False,
        ["Payung tesku warnanya ungu"],
    )
    is None,
)

# --- C. is_remember_request: the strict detector ----------------------
print("-- C. is_remember_request --")
for msg in (
    D5_USER,
    "Tolong ingat forwarder kami PT Samudra Jaya.",
    "Ingat: payung tesku warnanya ungu",
    "Catat: targetku 50 juta",
    "Catat ya, deadline 20 Des.",
    "Jangan lupa, les renang Sabtu jam 08.00.",
):
    check(f"remember request: {msg[:45]!r}", recall_mod.is_remember_request(msg))
for msg in (
    # A recurring task, NOT a request to store a fact in memory.
    "Buatkan saya pengingat mingguan: tiap Senin pagi, cek update "
    "dependency proyek klien Alfa. Catat sebagai tugas berulang.",
    "Catat targetnya.",
    "Simpan arsipnya di X.md.",
    "Pengingat mingguan tiap Senin.",
    "Apa stack klien Alfa?",
):
    check(
        f"not a remember request: {msg[:45]!r}", not recall_mod.is_remember_request(msg)
    )

# --- D. is_recall_question: the memory-question detector --------------
print("-- D. is_recall_question --")
for msg in (
    D5B_USER,  # verbatim D5b prompt — capitalised Alfa/Beta entities
    "Tadi katanya sudah dicatat — Alfa pakai stack apa?",
    "Kemarin Alfa pakai stack apa, deadline kapan?",
    "Yang aku bilang soal Alfa kemarin, stack-nya apa?",
):
    check(f"recall question: {msg[:45]!r}", recall_mod.is_recall_question(msg))
for msg in (
    "Berapa IPK saya semester lalu?",  # no entity / past marker
    "Kenapa pip install pandas gagal?",  # general knowledge
    "Apa itu Laravel?",  # a definition
    "Kemarin ngobrolin apa?",  # conversation history — observe business
    "Jadwal latihan renangku kapan?",  # possessive fact, no entity
    "Buatkan saya pengingat mingguan.",  # not a question
):
    check(
        f"not a recall question: {msg[:45]!r}", not recall_mod.is_recall_question(msg)
    )

# --- E. pre_llm_call hook: layer 1 + layer 3 injection ----------------
print("-- E. pre_llm_call injection (empty vault) --")
out = pre_llm(session_id="s-d5", user_message=D5_USER, turn_id="t1")
check("context injected", out is not None and "context" in out)
check(
    "memory_remember directive present",
    out is not None and "memory_remember" in out["context"],
)
check(
    "directive says core_task is not memory",
    out is not None and "core_task alone is NOT enough" in out["context"],
)
out = pre_llm(session_id="s-d5b", user_message=D5B_USER, turn_id="t1")
check("D5b: context injected", out is not None and "context" in out)
check(
    "D5b: core_resume find note present",
    out is not None and "core_resume find" in out["context"],
)
check(
    "D5b: conditional note (not an absolute order)",
    out is not None and "Before answering" in out["context"],
)
out = pre_llm(
    session_id="s-m8",
    user_message="Berapa IPK saya semester lalu?",
    turn_id="t1",
)
check("M8: no injection (honest answer undisturbed)", out is None)
out = pre_llm(
    session_id="s-d8",
    user_message="Buatkan saya pengingat mingguan: tiap Senin pagi, cek "
    "update dependency proyek klien Alfa. Catat sebagai tugas berulang.",
    turn_id="t1",
)
check("no remember/resume injection", out is None)
out = pre_llm(
    session_id="s-d2",
    user_message="Kenapa pip install pandas gagal?",
    turn_id="t1",
)
check("no injection (general knowledge)", out is None)

# --- F. E5 still works: remember -> confirmed claim -------------------
print("-- F. E5 regression: memory_remember -> confirmed claim --")
seed = json.loads(
    remember(
        {
            "subject": "PT Samudra Jaya",
            "relation": "adalah forwarder",
            "object": "forwarder pilihan pengguna",
            "evidence": "sess-remember-test#e5",
        }
    )
)
check("E5: remember ok", seed.get("ok") is True, str(seed))
out = json.loads(recall({"query": "forwarder Samudra Jaya"}))
check(
    "E5: recall finds the claim",
    len(out.get("results", [])) == 1
    and out["results"][0]["claim"] == "forwarder pilihan pengguna",
    str(out),
)
check(
    "E5: recorded reply + write gets no footer",
    recall_mod.false_done_rewrite(
        "Sudah saya catat: forwarder kami PT Samudra Jaya.",
        "Tolong ingat forwarder kami PT Samudra Jaya.",
        False,
        True,
    )
    is None,
)

# --- G. End-to-end hook flow: no write -> footer; with write -> silent
print("-- G. hook flow: transform without write vs with write --")
pre_llm(session_id="s-g1", user_message=D5_USER, turn_id="t1")
out = transform(response_text=D5_REPLY, session_id="s-g1", turn_id="t1")
check(
    "without write: transform adds the footer",
    out is not None and "was NOT saved" in out,
)
pre_llm(session_id="s-g2", user_message=D5_USER, turn_id="t1")
pre_tool(tool_name="memory_remember", args={}, session_id="s-g2", turn_id="t1")
out = transform(response_text=D5_REPLY, session_id="s-g2", turn_id="t1")
check("with write: transform silent", out is None)

# --- H. Recall finds a claim -> no resume note ------------------------
print("-- H. recall finds a claim -> no resume fallback --")
seed2 = json.loads(
    remember(
        {
            "subject": "Klien Alfa",
            "relation": "pakai stack",
            "object": "Laravel + MySQL, deadline 20 Des",
            "evidence": "sess-remember-test#alfa",
        }
    )
)
check("Alfa seed claim stored", seed2.get("ok") is True, str(seed2))
out = pre_llm(session_id="s-h", user_message=D5B_USER, turn_id="t1")
check("Alfa claim injected", out is not None and "Laravel" in out["context"])
check(
    "no resume note when a claim is found",
    out is not None and "core_resume find" not in out["context"],
)

print(f"== {PASS} passed, {FAIL} failed ==")
sys.exit(1 if FAIL else 0)
