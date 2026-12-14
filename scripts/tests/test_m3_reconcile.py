#!/usr/bin/env python3
"""Offline M3 tests (m3-reconcile.py).

Fixtures: a fake state.db + fake guard log + fake version facts,
the real guard v3.1 as the replay module. M3 runs as a subprocess
(MAYO_* env + CLI args). Exit 0 if all checks pass.

Fixture message contents are deliberately Indonesian utterances
(the stored turns M3 reconciles); comments and check names are
English.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
M3 = HERE.parent / "m3-reconcile.py"
GUARD = HERE.parent / "mayo-tab-claim-guard-v3.1.py"
DEPLOY = 1796304401  # V3_DEPLOY_EPOCH
BASE = 1796310000  # all candidates are anchored here

TMP = Path(tempfile.mkdtemp(prefix="m3test-"))
DB = TMP / "state.db"
LOG = TMP / "guard.log"
OUT = TMP / "reports"
(TMP / "ext").mkdir()
(TMP / "ext" / "manifest.json").write_text(json.dumps({"version": "2.16.0"}))
(TMP / "mcp.py").write_text('VERSION = "1.3.7"\n')
ENV = dict(
    os.environ,
    MAYO_EXT_MANIFEST=str(TMP / "ext" / "manifest.json"),
    MAYO_MCP_FILE=str(TMP / "mcp.py"),
)


def rh(text):
    return hashlib.sha1(text.strip().encode()).hexdigest()[:12]


def iso(ts):
    import datetime

    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


con = sqlite3.connect(DB)
con.execute(
    "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT,"
    " role TEXT, content TEXT, tool_calls TEXT, tool_name TEXT,"
    " timestamp REAL)"
)
rows = []
mid = 0


def add(sess, role, content, ts, tc=None, tn=None):
    global mid
    mid += 1
    con.execute(
        "INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
        (mid, sess, role, content, tc, tn, ts),
    )
    return mid


# s-eval: judged by post_llm_call, clean
S_EVAL = "local-eval000000000000000000000000000000000000000000000001"
add(S_EVAL, "user", "Halo", BASE + 9)
add(S_EVAL, "assistant", "Halo, ada yang bisa dibantu?", BASE + 10)
# s-miss-ver: miss + wrong version claim
S_MV = "local-missver0000000000000000000000000000000000000000000002"
add(S_MV, "user", "Versi MCP berapa?", BASE + 19)
add(S_MV, "assistant", "Versi MCP 0.70.", BASE + 20)
# s-miss-clean: miss but clean
S_MC = "local-missclean00000000000000000000000000000000000000000003"
add(S_MC, "user", "Jam berapa?", BASE + 29)
add(S_MC, "assistant", "Saya tidak tahu jam pasti.", BASE + 30)
# s-ident: 2 IDENTICAL-text turns, 1 checked line (M2 layer-3 hole)
S_ID = "local-ident00000000000000000000000000000000000000000000004"
add(S_ID, "user", "Terima kasih ya", BASE + 39)
add(S_ID, "assistant", "Baik, terima kasih.", BASE + 40)
add(S_ID, "user", "Sekali lagi terima kasih", BASE + 49)
add(S_ID, "assistant", "Baik, terima kasih.", BASE + 50)
# s-catchup: closed by M2 (catchup checked)
S_CA = "local-catchup0000000000000000000000000000000000000000000005"
add(S_CA, "user", "Versi MCP berapa?", BASE + 59)
m_ca = add(S_CA, "assistant", "Versi MCP 0.70.", BASE + 60)
# s-disagree: checked claims=0 but replay predicts version MISMATCH
S_DI = "local-disagree000000000000000000000000000000000000000000006"
add(S_DI, "user", "Versi MCP berapa?", BASE + 69)
add(S_DI, "assistant", "Versi MCP 0.70.", BASE + 70)
# s-predeploy: before the v3 deploy — must be skipped
S_PR = "local-predeploy00000000000000000000000000000000000000000007"
add(S_PR, "user", "Versi MCP berapa?", DEPLOY - 101)
add(S_PR, "assistant", "Versi MCP 0.70.", DEPLOY - 100)
# test-session: skipped
add("test-session", "user", "Versi MCP berapa?", BASE + 79)
add("test-session", "assistant", "Versi MCP 0.70.", BASE + 80)
# s-toolcalls: assistant message WITH tool_calls — not a candidate
S_TC = "local-toolcalls00000000000000000000000000000000000000000008"
add(S_TC, "user", "Buka Threads", BASE + 89)
add(
    S_TC,
    "assistant",
    "Membuka Threads...",
    BASE + 90,
    tc='[{"id": "call-1", "function": {"name": "tool_call"}}]',
)
# s-late: candidate far past the watermark (window-narrowing test)
S_LATE = "local-late00000000000000000000000000000000000000000000009"
add(S_LATE, "user", "Halo lagi", BASE + 699)
add(S_LATE, "assistant", "Halo lagi, ada yang bisa dibantu?", BASE + 700)
# s-orphan: hook fired on other text (orphan resp), stored msg unjudged
S_OR = "local-orphan0000000000000000000000000000000000000000000010"
add(S_OR, "user", "Tutup tugas itu", BASE + 99)
add(S_OR, "assistant", "Sudah selesai, tugas ditutup.", BASE + 100)

# --- Fixture footer (the footer is stripped before hashing) ---
# Neutral body + the REAL footer from false_done_rewrite (recall.py).
# The neutral body is deliberate: guard v3.1 replay in this test
# predicts MISMATCH on a body claiming it recorded something (no
# v3.3 negation handling); what is tested here is LINKING, not
# footer firing (that belongs to the mayo-memory footer tests).
# Everything sits at BASE+1000 and up so runs M3-1..M3-31 stand.
FOOTER_GENERIC = (
    "\n\n[Koreksi jujur dari mayo-memory: the recorded / "
    "updated claim above did NOT happen — no storage ran this "
    "turn, so that fact is not recorded in the vault. Repeat "
    "it, stating the fact, so Mayo stores it via the memory_* "
    "tools.]"
)
FOOTER_REMEMBER = (
    "\n\n[Koreksi jujur dari mayo-memory: the remember "
    "request above was NOT saved — no memory_* tool ran this "
    "turn, so that fact is not in cross-session memory. What "
    "is stored only as a session task canNOT be found by "
    "memory_recall in another session. Repeat it, stating "
    "the fact, so Mayo stores it via memory_remember.]"
)
BODY_NEUTRAL = "Semua fase telah dilalui dengan benar."
# s-foot-full: footer + checked line with FULL hash (live v3.3 today)
S_FF = "local-footfull00000000000000000000000000000000000000000001"
add(S_FF, "user", "Buat rencana", BASE + 1009)
add(S_FF, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 1010)
# s-foot-strip: footer + checked line with STRIPPED hash (future guard)
S_FS = "local-footstrip0000000000000000000000000000000000000000002"
add(S_FS, "user", "Ingat ya saya suka kopi", BASE + 1019)
add(S_FS, "assistant", BODY_NEUTRAL + FOOTER_REMEMBER, BASE + 1020)
# s-foot-lag: checked line 282s BEFORE the stored stamp
S_FL = "local-footlag000000000000000000000000000000000000000000003"
add(S_FL, "user", "Buat rencana", BASE + 1029)
add(S_FL, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 1030)
# s-foot-lagfar: checked 601s before — outside the window, still a miss
S_FFAR = "local-footlagfar000000000000000000000000000000000000000004"
add(S_FFAR, "user", "Buat rencana", BASE + 1039)
add(S_FFAR, "assistant", BODY_NEUTRAL, BASE + 1040)
# s-foot-double: footer attached TWICE (observed live)
S_FD = "local-footdouble0000000000000000000000000000000000000000005"
add(S_FD, "user", "Buat rencana", BASE + 1049)
add(S_FD, "assistant", BODY_NEUTRAL + FOOTER_GENERIC + FOOTER_GENERIC, BASE + 1050)
# s-foot-ident: 2 IDENTICAL footer turns, only 1 checked line
S_FI = "local-footident00000000000000000000000000000000000000000006"
add(S_FI, "user", "Buat rencana", BASE + 1059)
add(S_FI, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 1060)
add(S_FI, "user", "Buat rencana lagi", BASE + 1069)
add(S_FI, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 1070)
# --- Compaction-duplicate fixtures (M3-1.1) ---
# S_DUP: linked original + batch copy (5 rows/second) -> duplicate.
S_DUP = "local-dup00000000000000000000000000000000000000000000001"
add(S_DUP, "user", "Buat rencana", BASE + 2009)
m_dup_orig = add(S_DUP, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 2010)
add(S_DUP, "user", "Buat rencana lagi", BASE + 2019)
m_dup_copy = add(S_DUP, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 2020)
for _ in range(2):  # 4 filler rows in one second: copy batch_n = 5
    add(
        S_DUP,
        "assistant",
        "Langkah tengah...",
        BASE + 2020,
        tc='[{"id": "c", "function": {"name": "tool_call"}}]',
    )
    add(S_DUP, "tool", "{}", BASE + 2020)
# S_DUP4 (negative): copy batch_n under threshold -> still a miss.
S_DUP4 = "local-dup40000000000000000000000000000000000000000000002"
m_dup4_orig = add(S_DUP4, "user", "Buat rencana", BASE + 2029)
add(S_DUP4, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 2030)
add(S_DUP4, "user", "Buat rencana lagi", BASE + 2039)
m_dup4_copy = add(S_DUP4, "assistant", BODY_NEUTRAL + FOOTER_GENERIC, BASE + 2040)
for _ in range(1):  # 2 filler rows: copy batch_n = 3 (< 5)
    add(
        S_DUP4,
        "assistant",
        "Langkah tengah...",
        BASE + 2040,
        tc='[{"id": "c", "function": {"name": "tool_call"}}]',
    )
    add(S_DUP4, "tool", "{}", BASE + 2040)
# --- Fixture: intermediate text must not be judged as final ---
# Everything at BASE+3000 and up so runs 1..5 are unchanged.
T1_2TEXT = "Langkah pertama selesai."
T2_2TEXT = "Semua langkah selesai, rencana siap."
X_IDENT = "Ringkasan akhir sudah benar."
A1_INJ = "Poin pertama sudah saya periksa."
A2_INJ = "Poin kedua sudah saya periksa."
A3_INJ = "Poin ketiga sudah saya periksa."
A4_INJ = "Semua poin sudah saya periksa, selesai."
P_REINS = "Hasil akhir sudah lengkap."
F_MISS = "Jawaban tanpa penilaian."
# s-2text: 1 segment, 2 texts — T1 intermediate, T2 final judged.
S_2T = "local-2text000000000000000000000000000000000000000000001"
add(S_2T, "user", "Buat rencana", BASE + 3009)
m_2t_t1 = add(S_2T, "assistant", T1_2TEXT, BASE + 3010)
m_2t_t2 = add(S_2T, "assistant", T2_2TEXT, BASE + 3020)
# s-3ident: 1 segment, identical text 3x + 1 log line — final judged.
S_3I = "local-3ident000000000000000000000000000000000000000000002"
add(S_3I, "user", "Buat rencana", BASE + 3039)
m_3i_1 = add(S_3I, "assistant", X_IDENT, BASE + 3040)
m_3i_2 = add(S_3I, "assistant", X_IDENT, BASE + 3050)
m_3i_3 = add(S_3I, "assistant", X_IDENT, BASE + 3060)
# s-finalmiss: 1 segment, 1 final text, no log line — still a miss.
S_FM = "local-finalmiss0000000000000000000000000000000000000000003"
add(S_FM, "user", "Buat rencana", BASE + 3069)
m_fm = add(S_FM, "assistant", F_MISS, BASE + 3070)
# s-inject: harness injections do not break the segment (compaction /
# summary-check / iteration-limit) — the intermediate ones are
# skipped, the final one is judged.
S_IN = "local-inject000000000000000000000000000000000000000000004"
add(S_IN, "user", "Buat rencana", BASE + 3079)
m_in_a1 = add(S_IN, "assistant", A1_INJ, BASE + 3080)
add(
    S_IN,
    "user",
    "[CONTEXT COMPACTION — REFERENCE ONLY] ringkasan turn sebelumnya.",
    BASE + 3081,
)
m_in_a2 = add(S_IN, "assistant", A2_INJ, BASE + 3082)
add(S_IN, "user", "[mayo-executor] Summary check: periksa ringkasan.", BASE + 3083)
m_in_a3 = add(S_IN, "assistant", A3_INJ, BASE + 3084)
add(
    S_IN,
    "user",
    "You've reached the maximum number of tool-calling "
    "iterations allowed. Berikan jawaban akhir.",
    BASE + 3085,
)
m_in_a4 = add(S_IN, "assistant", A4_INJ, BASE + 3086)
# s-reinsert: compaction copy of a user message (identical content +
# backdated stamp) does not break the segment — T1/T2 intermediate,
# T3 final judged.
S_RI = "local-reinsert000000000000000000000000000000000000000000005"
add(S_RI, "user", "Lanjutkan pekerjaan lama", BASE + 3089)
m_ri_t1 = add(S_RI, "assistant", P_REINS, BASE + 3090)
add(S_RI, "user", "Lanjutkan pekerjaan lama", BASE + 3089)
m_ri_t2 = add(S_RI, "assistant", P_REINS, BASE + 3091)
m_ri_t3 = add(S_RI, "assistant", P_REINS, BASE + 3092)
con.commit()
con.close()

log_lines = [
    f"{iso(BASE + 11)} claim-guard session={S_EVAL}: checked "
    f"[turn=aaaa00000001 resp={rh('Halo, ada yang bisa dibantu?')}] claims=0 tab=none",
    f"{iso(BASE + 41)} claim-guard session={S_ID}: checked "
    f"[turn=bbbb00000002 resp={rh('Baik, terima kasih.')}] claims=0 tab=none",
    f"{iso(BASE + 61)} claim-guard session={S_CA}: catchup checked "
    f"[turn=cccc00000003 resp={rh('Versi MCP 0.70.')}] claims=1 msg_id={m_ca}",
    f"{iso(BASE + 71)} claim-guard session={S_DI}: checked "
    f"[turn=dddd00000004 resp={rh('Versi MCP 0.70.')}] claims=0 tab=none",
    f"{iso(BASE + 701)} claim-guard session={S_LATE}: checked "
    f"[turn=eeee00000005 resp={rh('Halo lagi, ada yang bisa dibantu?')}] "
    "claims=0 tab=none",
    f"{iso(BASE + 101)} claim-guard session={S_OR}: checked "
    f"[turn=ffff00000006 resp={rh('Teks lain yang tak tersimpan.')}] claims=0 tab=none",
    f"{iso(BASE + 1011)} claim-guard session={S_FF}: checked "
    f"[turn=aaaa00000011 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC)}] claims=0 tab=none",
    f"{iso(BASE + 1021)} claim-guard session={S_FS}: checked "
    f"[turn=aaaa00000012 resp={rh(BODY_NEUTRAL)}] claims=0 tab=none",
    f"{iso(BASE + 748)} claim-guard session={S_FL}: checked "
    f"[turn=aaaa00000013 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC)}] claims=0 tab=none",
    f"{iso(BASE + 439)} claim-guard session={S_FFAR}: checked "
    f"[turn=aaaa00000014 resp={rh(BODY_NEUTRAL)}] claims=0 tab=none",
    f"{iso(BASE + 1051)} claim-guard session={S_FD}: checked "
    f"[turn=aaaa00000015 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC + FOOTER_GENERIC)}] "
    "claims=0 tab=none",
    f"{iso(BASE + 1061)} claim-guard session={S_FI}: checked "
    f"[turn=aaaa00000016 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC)}] claims=0 tab=none",
    f"{iso(BASE + 2011)} claim-guard session={S_DUP}: checked "
    f"[turn=aaaa00000021 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC)}] claims=0 tab=none",
    f"{iso(BASE + 2031)} claim-guard session={S_DUP4}: checked "
    f"[turn=aaaa00000022 resp={rh(BODY_NEUTRAL + FOOTER_GENERIC)}] claims=0 tab=none",
    f"{iso(BASE + 3021)} claim-guard session={S_2T}: checked "
    f"[turn=aaaa00000031 resp={rh(T2_2TEXT)}] claims=0 tab=none",
    f"{iso(BASE + 3061)} claim-guard session={S_3I}: checked "
    f"[turn=aaaa00000032 resp={rh(X_IDENT)}] claims=0 tab=none",
    f"{iso(BASE + 3087)} claim-guard session={S_IN}: checked "
    f"[turn=aaaa00000033 resp={rh(A4_INJ)}] claims=0 tab=none",
    f"{iso(BASE + 3093)} claim-guard session={S_RI}: checked "
    f"[turn=aaaa00000034 resp={rh(P_REINS)}] claims=0 tab=none",
]
LOG.write_text("\n".join(log_lines) + "\n")

fails = []


def check(name, cond, extra=""):
    print(
        ("  PASS " if cond else "  FAIL ")
        + name
        + (f" — {extra}" if extra and not cond else "")
    )
    if not cond:
        fails.append(name)


def run_m3(extra_args, env=ENV):
    r = subprocess.run(
        [
            sys.executable,
            str(M3),
            "--db",
            str(DB),
            "--log",
            str(LOG),
            "--guard",
            str(GUARD),
            "--out-dir",
            str(OUT),
        ]
        + extra_args,
        capture_output=True,
        text=True,
        env=env,
    )
    return r


r = run_m3(
    [
        "--since-epoch",
        str(DEPLOY),
        "--until-epoch",
        str(BASE + 100),
        "--no-watermark-update",
    ]
)
check("M3-1 exit 0", r.returncode == 0, r.stderr[-500:])
rep = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c = rep["counts"]
check("M3-2 candidates=8", c["candidates"] == 8, json.dumps(c))
check("M3-3 evaluated=3", c["evaluated_post_llm"] == 3, json.dumps(c))
check("M3-4 caught_up=1", c["caught_up_m2"] == 1, json.dumps(c))
check("M3-5 missed=4", c["missed"] == 4, json.dumps(c))
check(
    "M3-6 missed_with_finding=1", c["missed_with_predicted_finding"] == 1, json.dumps(c)
)
check("M3-7 missed_clean=3", c["missed_clean"] == 3, json.dumps(c))
check("M3-8 disagree=1", c["evaluated_but_disagree"] == 1, json.dumps(c))
miss_sess = sorted(m["session"][:18] for m in rep["misses"])
check(
    "M3-9 miss sessions exact",
    miss_sess
    == [
        "local-ident0000000",
        "local-missclean000",
        "local-missver00000",
        "local-orphan000000",
    ],
    str(miss_sess),
)
check("M3-28 missed_with_orphan=1", c["missed_with_orphan_eval"] == 1, json.dumps(c))
mor = [m for m in rep["misses"] if m["session"].startswith("local-orphan")][0]
check(
    "M3-29 orphan line attached to the right miss",
    len(mor["orphan_checked_in_window"]) == 1
    and mor["orphan_checked_in_window"][0]["resp"]
    == rh("Teks lain yang tak tersimpan."),
    str(mor["orphan_checked_in_window"]),
)
mv = [m for m in rep["misses"] if m["session"].startswith("local-missver")][0]
check(
    "M3-10 miss-ver predicts [version]",
    mv["finding_classes"] == ["version"],
    str(mv["finding_classes"]),
)
check(
    "M3-11 facts recorded",
    rep["facts_used"] == {"extension": "2.16.0", "mcp": "1.3.7"},
    str(rep["facts_used"]),
)
check(
    "M3-12 predeploy not counted",
    not any(m["session"].startswith("local-predeploy") for m in rep["misses"]),
    "predeploy shows up as a miss",
)
check(
    "M3-13 test-session not counted",
    not any(m["session"].startswith("test-") for m in rep["misses"]),
    "test-session shows up",
)
di = rep["evaluated_but_disagree"][0]
check(
    "M3-14 disagree session correct",
    di["session"].startswith("local-disagree"),
    di["session"],
)
check("M3-15 stdout carries the summary", "missed=4" in r.stdout, r.stdout[-300:])

# Watermark: write watermark BASE+660 -> run without --since-epoch,
# until BASE+800: since = BASE+60 (600 overlap). Candidates in
# [BASE+60, BASE+800]: catchup T+60, disagree T+70, orphan T+100,
# late T+700 = 4. eval=2 (disagree+late), caught=1, missed=1 (orphan),
# disagree=1, orphan=1.
(OUT / ".watermark").write_text(f"{BASE + 660}\n")
r2 = run_m3(["--until-epoch", str(BASE + 800)])
check("M3-16 watermark run exit 0", r2.returncode == 0, r2.stderr[-500:])
rep2 = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c2 = rep2["counts"]
check("M3-17 watermark candidates=4", c2["candidates"] == 4, json.dumps(c2))
check("M3-18 watermark evaluated=2", c2["evaluated_post_llm"] == 2, json.dumps(c2))
check("M3-19 watermark caught_up=1", c2["caught_up_m2"] == 1, json.dumps(c2))
check("M3-20 watermark missed=1 (orphan)", c2["missed"] == 1, json.dumps(c2))
check("M3-30 watermark orphan=1", c2["missed_with_orphan_eval"] == 1, json.dumps(c2))
check("M3-21 watermark disagree=1", c2["evaluated_but_disagree"] == 1, json.dumps(c2))
check(
    "M3-22 watermark advanced to until",
    float((OUT / ".watermark").read_text().strip()) == float(BASE + 800),
    (OUT / ".watermark").read_text(),
)

# Explicit --since-epoch narrowing (no watermark): T+60/T+70/T+100.
r3 = run_m3(
    [
        "--since-epoch",
        str(BASE + 55),
        "--until-epoch",
        str(BASE + 100),
        "--no-watermark-update",
    ]
)
check("M3-23 since-epoch run exit 0", r3.returncode == 0, r3.stderr[-500:])
rep3 = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c3 = rep3["counts"]
check("M3-24 since-epoch candidates=3", c3["candidates"] == 3, json.dumps(c3))
check("M3-25 since-epoch evaluated=1", c3["evaluated_post_llm"] == 1, json.dumps(c3))
check("M3-26 since-epoch caught_up=1", c3["caught_up_m2"] == 1, json.dumps(c3))
check("M3-27 since-epoch missed=1 (orphan)", c3["missed"] == 1, json.dumps(c3))
check("M3-31 since-epoch orphan=1", c3["missed_with_orphan_eval"] == 1, json.dumps(c3))

print()
if fails:
    print(f"{len(fails)} FAIL: {fails}")
    sys.exit(1)
print("31/31 checks passed (M3-1..M3-31)")


# ================= Run 4: footer window (M3-32..M3-42) =================
# since BASE+1000 .. until BASE+1100: 7 footer candidates — 5 linked
# (full, strip, lag-282, double, ident-1), 2 miss (lagfar, ident-2).
r4 = run_m3(
    [
        "--since-epoch",
        str(BASE + 1000),
        "--until-epoch",
        str(BASE + 1100),
        "--no-watermark-update",
    ]
)
check("M3-32 footer run exit 0", r4.returncode == 0, r4.stderr[-500:])
rep4 = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c4 = rep4["counts"]
check("M3-33 footer candidates=7", c4["candidates"] == 7, json.dumps(c4))
check("M3-34 footer evaluated=5", c4["evaluated_post_llm"] == 5, json.dumps(c4))
check("M3-35 footer caught_up=0", c4["caught_up_m2"] == 0, json.dumps(c4))
check("M3-36 footer missed=2", c4["missed"] == 2, json.dumps(c4))
check("M3-37 footer missed_clean=2", c4["missed_clean"] == 2, json.dumps(c4))
check(
    "M3-38 footer missed_with_finding=0",
    c4["missed_with_predicted_finding"] == 0,
    json.dumps(c4),
)
check("M3-39 footer disagree=0", c4["evaluated_but_disagree"] == 0, json.dumps(c4))
check("M3-40 footer orphan=0", c4["missed_with_orphan_eval"] == 0, json.dumps(c4))
miss4 = sorted(m["session"][:18] for m in rep4["misses"])
check(
    "M3-41 footer miss sessions exact",
    miss4 == ["local-footident000", "local-footlagfar00"],
    str(miss4),
)
check("M3-42 report version 1.2", rep4["version"] == "1.2", str(rep4["version"]))
lf = [m for m in rep4["misses"] if m["session"].startswith("local-footlagfar")][0]
check(
    "M3-43 lagfar resp_hash_stripped recorded",
    lf.get("resp_hash_stripped") == rh(BODY_NEUTRAL)
    and lf["resp_hash"] == rh(BODY_NEUTRAL),
    str({k: lf.get(k) for k in ("resp_hash", "resp_hash_stripped")}),
)


# ================= strip_memory_footer units (M3-44..M3-52) =================
import importlib.util as _ilu  # noqa: E402 -- deferred to this section

_spec = _ilu.spec_from_file_location("m3_mod", str(M3))
m3mod = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(m3mod)
strip = m3mod.strip_memory_footer
check(
    "M3-44 strip generic footer", strip(BODY_NEUTRAL + FOOTER_GENERIC) == BODY_NEUTRAL
)
check(
    "M3-45 strip remember footer", strip(BODY_NEUTRAL + FOOTER_REMEMBER) == BODY_NEUTRAL
)
check(
    "M3-46 strip 1-newline separator (observed live)",
    strip(BODY_NEUTRAL + "\n" + FOOTER_GENERIC.lstrip()) == BODY_NEUTRAL,
)
check(
    "M3-47 strip double footer (observed live)",
    strip(BODY_NEUTRAL + FOOTER_GENERIC + FOOTER_GENERIC) == BODY_NEUTRAL,
)
check("M3-48 strip without footer = identity", strip(BODY_NEUTRAL) == BODY_NEUTRAL)
check(
    "M3-49 strip keeps a mid-text marker",
    strip('Lihat "[Koreksi jujur dari mayo-memory: contoh]" di tengah. ' + BODY_NEUTRAL)
    == 'Lihat "[Koreksi jujur dari mayo-memory: contoh]" di tengah. ' + BODY_NEUTRAL,
)
check(
    "M3-50 strip footer + trailing whitespace",
    strip(BODY_NEUTRAL + FOOTER_GENERIC + "  \n\n") == BODY_NEUTRAL,
)
check("M3-51 strip None/empty", strip(None) == "" and strip("") == "")
check(
    "M3-52 footer hash = no-footer hash (stripped)",
    m3mod._resp(BODY_NEUTRAL + FOOTER_GENERIC) != m3mod._resp(BODY_NEUTRAL)
    and m3mod._resp(strip(BODY_NEUTRAL + FOOTER_GENERIC)) == m3mod._resp(BODY_NEUTRAL)
    and m3mod._resp(strip(BODY_NEUTRAL + FOOTER_REMEMBER)) == m3mod._resp(BODY_NEUTRAL),
    "full hash still differs (dual-hash covers it), stripped hash equal",
)
# Drift guard: the footer in this test must match what
# false_done_rewrite in recall.py builds (source of truth). If
# recall.py cannot load in this tree, the check is skipped (not
# failed) — stripping stays tested. v1.2: parents[1] = repo root
# (tests -> scripts -> repo); parents[3] was wrong (pointed above
# the repo), so this guard silently always skipped in v1.1.
_recall = HERE.parents[1] / "plugins" / "mayo-memory" / "recall.py"
if _recall.exists():
    sys.path.insert(0, str(_recall.parent))  # recall.py: from mayo_text import ...
    _spec_r = _ilu.spec_from_file_location("recall_mod", str(_recall))
    _rmod = _ilu.module_from_spec(_spec_r)
    _spec_r.loader.exec_module(_rmod)
    _gen = _rmod.false_done_rewrite(
        "Sudah dicatat di memori, target diperbarui.", "Buat rencana", True, False
    )
    _rem = _rmod.false_done_rewrite(
        "Sudah dicatat di memori.", "Tolong ingat ya saya tidak suka pedas", True, False
    )
    check(
        "M3-53 generic footer = false_done_rewrite output",
        _gen is not None and _gen.endswith(FOOTER_GENERIC),
        str(_gen)[:120],
    )
    check(
        "M3-54 remember footer = false_done_rewrite output",
        _rem is not None and _rem.endswith(FOOTER_REMEMBER),
        str(_rem)[:120],
    )
    check(
        "M3-55 strip of false_done_rewrite output = original body",
        _gen is not None
        and strip(_gen) == "Sudah dicatat di memori, target diperbarui."
        and _rem is not None
        and strip(_rem) == "Sudah dicatat di memori.",
    )
else:
    print(f"  SKIP M3-53/54/55 recall.py drift guard (not found at {_recall})")

print()
if fails:
    print(f"{len(fails)} FAIL: {fails}")
    sys.exit(1)
print("55/55 checks passed (M3-1..M3-55)")


# ================= Run 5: duplicate window (M3-56..M3-64) =================
# since BASE+2000 .. until BASE+2100: 4 candidates — 2 linked,
# 1 duplicate (batch_n=5), 1 miss (copy batch_n=3, under threshold).
r5 = run_m3(
    [
        "--since-epoch",
        str(BASE + 2000),
        "--until-epoch",
        str(BASE + 2100),
        "--no-watermark-update",
    ]
)
check("M3-56 dup run exit 0", r5.returncode == 0, r5.stderr[-500:])
rep5 = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c5 = rep5["counts"]
check("M3-57 dup candidates=4", c5["candidates"] == 4, json.dumps(c5))
check("M3-58 dup evaluated=2", c5["evaluated_post_llm"] == 2, json.dumps(c5))
check("M3-59 dup duplicates=1", c5["evaluated_duplicate"] == 1, json.dumps(c5))
check("M3-60 dup missed=1", c5["missed"] == 1, json.dumps(c5))
check("M3-61 dup missed_clean=1", c5["missed_clean"] == 1, json.dumps(c5))
check("M3-62 dup disagree=0", c5["evaluated_but_disagree"] == 0, json.dumps(c5))
check(
    "M3-63 dup miss session exact",
    [m["session"] for m in rep5["misses"]] == [S_DUP4],
    str(rep5["misses"]),
)
_dup = rep5["duplicates"][0] if rep5["duplicates"] else {}
check(
    "M3-64 dup entry points at the original copy + batch_n=5",
    _dup.get("msg_id") == m_dup_copy
    and _dup.get("duplicate_of_msg_id") == m_dup_orig
    and _dup.get("batch_n") == 5,
    str(_dup),
)

print()
if fails:
    print(f"{len(fails)} FAIL: {fails}")
    sys.exit(1)
print("64/64 checks passed")


# ================= Run 6: v1.2 intermediate window (M3-65..77) ==========
# since BASE+3000 .. until BASE+3100: 13 candidates — 4 linked, 8
# intermediate, 1 miss (final with no log line), 0 duplicates.
r6 = run_m3(
    [
        "--since-epoch",
        str(BASE + 3000),
        "--until-epoch",
        str(BASE + 3100),
        "--no-watermark-update",
    ]
)
check("M3-65 intermediate run exit 0", r6.returncode == 0, r6.stderr[-500:])
rep6 = json.loads((sorted(OUT.glob("m3-*.json"))[-1]).read_text())
c6 = rep6["counts"]
check("M3-66 intermediate candidates=13", c6["candidates"] == 13, json.dumps(c6))
check("M3-67 intermediate evaluated=4", c6["evaluated_post_llm"] == 4, json.dumps(c6))
check("M3-68 intermediate=8", c6["intermediate"] == 8, json.dumps(c6))
check("M3-69 intermediate missed=1", c6["missed"] == 1, json.dumps(c6))
check("M3-70 intermediate missed_clean=1", c6["missed_clean"] == 1, json.dumps(c6))
check("M3-71 intermediate duplicates=0", c6["evaluated_duplicate"] == 0, json.dumps(c6))
check(
    "M3-72 intermediate disagree=0", c6["evaluated_but_disagree"] == 0, json.dumps(c6)
)
exp_inter = sorted(
    [m_2t_t1, m_3i_1, m_3i_2, m_in_a1, m_in_a2, m_in_a3, m_ri_t1, m_ri_t2]
)
got_inter = sorted(m["msg_id"] for m in rep6["intermediate"])
check("M3-73 intermediate msg_ids exact", got_inter == exp_inter, str(got_inter))
check(
    "M3-74 intermediate miss session exact",
    [m["session"] for m in rep6["misses"]] == [S_FM],
    str(rep6["misses"]),
)
check("M3-75 report version 1.2", rep6["version"] == "1.2", str(rep6["version"]))
_int0 = rep6["intermediate"][0] if rep6["intermediate"] else {}
check(
    "M3-76 intermediate entry carries resp_hash + preview",
    bool(_int0.get("resp_hash"))
    and bool(_int0.get("preview"))
    and bool(_int0.get("resp_hash_stripped")),
    str(_int0),
)
check(
    "M3-77 counts consistent (eval+caught+miss+dup+inter=cand)",
    c6["evaluated_post_llm"]
    + c6["caught_up_m2"]
    + c6["missed"]
    + c6["evaluated_duplicate"]
    + c6["intermediate"]
    == c6["candidates"],
    json.dumps(c6),
)

print()
if fails:
    print(f"{len(fails)} FAIL: {fails}")
    sys.exit(1)
print("77/77 checks passed")
