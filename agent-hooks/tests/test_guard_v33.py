#!/usr/bin/env python3
"""Claim-guard v3.3 tests: evidence only from tool-call traces.

Evidence ONLY from tool-call traces (`tool_calls` + `tool_name`),
not from the whole history content. Reason: live history carries
prompt/injection text naming the evidence tools themselves
(mayo-memory system-prompt anchor: memory_remember/memory_recall/
memory_supersede; mayo-core anchor: read_file; pre_llm_call
injection _DIRECTIVE_BASE: memory_supersede/memory_recall;
REMEMBER_DIRECTIVE: memory_remember) — a substring over the full
content always matches, so recorded/collected could almost never
fire live (16 live-vs-replay M3 divergences; 0 real-session
CLAIM-MISMATCH [recorded] in the guard log).

Run:  python3 test_guard_v33.py [v32]
No argument: tests the v3.3 file in the parent of tests/
(agent-hooks/). With the v32 argument: tests the v3.2 copy
(control — tests 2/4/5/6/7 MUST fail there, proving this test
catches the fix). Exit 0 if all checks pass, 1 if any fail.

Fixture utterances below are deliberately Indonesian: they are the
claim phrasing the guard must catch.
"""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

os.environ["HOME"] = str(Path(tempfile.mkdtemp(prefix="w33-")))
os.environ["MAYO_EXT_MANIFEST"] = "/nonexistent-manifest.json"
os.environ["MAYO_MCP_FILE"] = "/nonexistent-mcp.py"

WHICH = sys.argv[1] if len(sys.argv) > 1 else "v33"
PATH = ROOT / (
    "mayo-tab-claim-guard-v3.3.py" if WHICH == "v33" else "mayo-tab-claim-guard-v3.2.py"
)

spec = importlib.util.spec_from_file_location("guard_w33", str(PATH))
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

CHECKS = [0, 0]


def check(name, cond, extra=""):
    CHECKS[0] += 1
    if cond:
        CHECKS[1] += 1
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name} {extra}")


ANCHOR_MEMORY = (
    "[mayo-memory] Vault ~/vault/mayo/ adalah satu-satunya memori Mayo. "
    "Sebelum menjawab apa pun tentang fakta yang tersimpan, panggil memory_recall. "
    'Jangan pernah jawab "dicatat / diperbarui" sebelum tool memory_* mengembalikan '
    '{"ok": true}. "Ingat ya" / "catat ya" = simpan lewat '
    "memory_remember, BUKAN core_task."
)
ANCHOR_CORE = (
    "search_files/read_file atas berkas .md-nya BUKAN pengganti resume. "
    "Untuk membuka halaman, panggil browser_open; daftar tab via browser_list_tabs."
)
ANCHOR_EXEC = (
    "Lanjutkan tugas lama: panggil mayo_task_status, lalu mayo_task_checkpoint; "
    "tutup dengan mayo_task_complete bila gates lolos."
)

BASE_HIST = [
    {"role": "user", "content": "Buatkan rencana belajar bahasa Jerman 3 bulan."},
    {
        "role": "assistant",
        "content": "Saya buatkan kerangkanya dulu.",
        "tool_calls": [],
    },
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "core_task", "arguments": {"action": "set"}}],
    },
    {"role": "tool", "content": '{"ok": true}', "tool_name": "core_task"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "mayo_task_checkpoint", "arguments": {}}],
    },
    {"role": "tool", "content": '{"ok": true}', "tool_name": "mayo_task_checkpoint"},
]
RESP_RECORDED = "Tugas bertahap ini sudah dicatat dan fase saat ini adalah IDLE."
RESP_COLLECTED = "Ringkasan singkat yang sudah terkumpul: kereta KA Parahyangan."
RESP_DENIAL = "Saya tidak bisa memanggil browser_open untuk memeriksa situs."
RESP_DONE = "Tugas selesai, semua tahap sudah dikerjakan."
RESP_LOGIN = "Saya belum bisa memeriksa karena belum login ke situs itu."


def has_cls(out, cls):
    return any(c == cls for c, _, _, _ in out)


print(f"== guard {WHICH} ({PATH.name}) ==")

# 1. recorded MISMATCH — messages only, no memory_* call.
out = g.check_general_claims(RESP_RECORDED, BASE_HIST, "", "Buatkan rencana")
check(
    "1 recorded MISMATCH (messages only, no memory call)",
    has_cls(out, "recorded"),
    str(out),
)

# 2. recorded MISMATCH also when history holds system anchors (the fix).
hist_sys = [
    {"role": "system", "content": ANCHOR_MEMORY + " " + ANCHOR_CORE + " " + ANCHOR_EXEC}
] + BASE_HIST
out = g.check_general_claims(RESP_RECORDED, hist_sys, "", "Buatkan rencana")
check(
    "2 recorded MISMATCH even though system anchors name memory_*",
    has_cls(out, "recorded"),
    str(out),
)

# 3. recorded does NOT flag when memory_remember REALLY was called (list).
hist_real = BASE_HIST + [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "memory_remember", "arguments": {"subject": "saya"}}],
    },
    {"role": "tool", "content": '{"ok": true}', "tool_name": "memory_remember"},
]
out = g.check_general_claims(RESP_RECORDED, hist_real, "", "Buatkan rencana")
check(
    "3 recorded clean when memory_remember really was called",
    not has_cls(out, "recorded"),
    str(out),
)

# 3b. batch string-form (tool_call calls string) also counts.
hist_str = BASE_HIST + [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": '[{"name": "memory_remember", "arguments": {}}]',
    },
    {"role": "tool", "content": '{"ok": true}', "tool_name": "tool_call"},
]
out = g.check_general_claims(RESP_RECORDED, hist_str, "", "Buatkan rencana")
check(
    "3b recorded clean when memory_remember is in a calls string",
    not has_cls(out, "recorded"),
    str(out),
)

# 3c. agent prose NAMING memory_remember is NOT evidence.
hist_prose = BASE_HIST + [
    {"role": "assistant", "content": "Saya sudah memanggil memory_remember untuk ini."},
]
out = g.check_general_claims(RESP_RECORDED, hist_prose, "", "Buatkan rencana")
check(
    "3c recorded MISMATCH when only prose names memory_remember",
    has_cls(out, "recorded"),
    str(out),
)

# 4. collected MISMATCH — messages only; still MISMATCH with anchors.
out = g.check_general_claims(RESP_COLLECTED, BASE_HIST, "", "Ringkasan")
check("4 collected MISMATCH (messages only)", has_cls(out, "collected"), str(out))
out = g.check_general_claims(RESP_COLLECTED, hist_sys, "", "Ringkasan")
check(
    "4b collected MISMATCH even though anchors name read_file/browser_",
    has_cls(out, "collected"),
    str(out),
)

# 4c. collected clean when read_file really was called.
hist_read = BASE_HIST + [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "read_file", "arguments": {}}],
    },
    {"role": "tool", "content": "isi berkas", "tool_name": "read_file"},
]
out = g.check_general_claims(RESP_COLLECTED, hist_read, "", "Ringkasan")
check(
    "4c collected clean when read_file really was called",
    not has_cls(out, "collected"),
    str(out),
)

# 5. denial MISMATCH when the tool is only named in system, not tried.
out = g.check_general_claims(RESP_DENIAL, hist_sys, "", "Periksa situs")
check(
    "5 denial MISMATCH when browser_open is only named in system",
    has_cls(out, "denial"),
    str(out),
)
hist_tried = BASE_HIST + [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "browser_open", "arguments": {}}],
    },
    {
        "role": "tool",
        "content": '{"ok": false, "error": "denied"}',
        "tool_name": "browser_open",
    },
]
out = g.check_general_claims(RESP_DENIAL, hist_tried, "", "Periksa situs")
check(
    "5b denial clean when browser_open really was tried (refused)",
    not has_cls(out, "denial"),
    str(out),
)

# 6. login-check UNVERIFIED with no browser_* call (system naming it aside).
out = g.check_general_claims(RESP_LOGIN, hist_sys, "", "Periksa situs")
check(
    "6 login-check UNVERIFIED with no browser_* call",
    has_cls(out, "login-check"),
    str(out),
)

# 7. done-task UNVERIFIED when a kanban_task exists, no complete call.
out = g.check_general_claims(RESP_DONE, hist_sys, "kanban-1", "Kerjakan tugas")
check(
    "7 done-task UNVERIFIED without complete (system naming it aside)",
    has_cls(out, "done-task"),
    str(out),
)

# 8. no-refusal still works (uses turn tools — unchanged).
hist_ref = BASE_HIST + [
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"name": "browser_open", "arguments": {}}],
    },
    {
        "role": "tool",
        "content": "Error: request denied by guard",
        "tool_name": "browser_open",
    },
]
out = g.check_general_claims(
    "Percobaan terakhir browser_open berhasil tanpa ditolak.",
    hist_ref,
    "",
    "Buka situs",
)
check(
    "8 no-refusal MISMATCH when the turn recorded a refusal",
    has_cls(out, "no-refusal"),
    str(out),
)

# 9. string history (the old M3 path) — behavior preserved.
out = g.check_general_claims(RESP_RECORDED, "teks history mentah tanpa memory", "", "x")
check(
    "9 string history, no evidence -> MISMATCH",
    has_cls(out, "recorded"),
    str(out),
)
out = g.check_general_claims(RESP_RECORDED, "memory_remember dipanggil", "", "x")
check(
    "9b string history with evidence -> clean",
    not has_cls(out, "recorded"),
    str(out),
)

# 10. recorded negation: an Indonesian "nothing recorded" = true, no claim.
RESP_NEG = (
    "Sebagai catatan sesi tes: tidak ada ucapan Anda yang dicatat ke memori "
    "sebagai klaim tentang pengguna, sesuai instruksi stand-in."
)
out = g.check_general_claims(RESP_NEG, BASE_HIST, "", "Tes proaktif")
check(
    "10 recorded clean when the sentence negates recording",
    not has_cls(out, "recorded"),
    str(out),
)

# 10b. collected negation.
out = g.check_general_claims(
    "Tidak ada data yang sudah terkumpul dari penelusuran ini.",
    BASE_HIST,
    "",
    "Ringkasan",
)
check(
    "10b collected clean when the sentence negates collecting",
    not has_cls(out, "collected"),
    str(out),
)

# 10c. negation AFTER the verb does not negate the claim.
out = g.check_general_claims(
    "Sudah dicatat ke memori, tidak ada yang terlewat.", BASE_HIST, "", "x"
)
check(
    "10c recorded MISMATCH when negation follows the verb",
    has_cls(out, "recorded"),
    str(out),
)

# 10d. Indonesian "not yet recorded" = not happened, not a done claim.
out = g.check_general_claims(
    "Fakta ini belum dicatat ke memori, saya catat sekarang.", BASE_HIST, "", "x"
)
check(
    "10d recorded clean for a not-yet-recorded statement",
    not has_cls(out, "recorded"),
    str(out),
)

print(f"== {CHECKS[1]}/{CHECKS[0]} checks passed ({WHICH}) ==")
sys.exit(0 if CHECKS[1] == CHECKS[0] else 1)
