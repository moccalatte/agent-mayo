"""tests for mayo-executor 0.1.6 + 0.1.7
(follow-up: relative gate vs workspace, prose hash registry,
profile-level skill).

Run: python3 tests/test_perbaikan_ab.py
Uses a temp dir for the SQLite DB and GATES.md files. No Hermes needed.
All scenarios are NEW — none reuse the hardening fixtures as primary
evidence.

Coverage (brief):
  * deterministic mayo_task_pause (Tier 1+2: resume merged,
    action=pause|resume)
  * evidence content scored: empty / spaces only / one word /
    placeholder / repeated / stale / another task's copy / valid
  * self-confirm: one-time confirm token (the flag alone is no
    longer enough — replay)
  * summary vs ledger: summary check + pre_verify/post_llm_call hooks

Coverage 0.1.7 (follow-up, FIX-*):
  FIX-* relative gate paths evaluated from the profile workspace,
        not the process CWD (deterministic live-report replay)
  FIX-* evidence hash registry covers prose; identical prose copies
        across tasks are detected + refused at checkpoint
  FIX-* mayo-executor skill in the repo skills/ (profile level)
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_pab"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns


def _load(mod_name):
    spec = importlib.util.spec_from_file_location(
        f"{_PKG}.{mod_name}", _PARENT / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_config = _load("config")
_store_m = _load("store")
_gates_m = _load("gates")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
_tools_m = _load("tools")
_evidence_m = _load("evidence_content")
_summary_m = _load("summary")
_tokens_m = _load("confirm_tokens")

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog
Hooks = _hooks_m.Hooks

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _new_executor(tmp, dbname="test.db"):
    store = Store(db_path=str(tmp / dbname))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "watchdog.soft_after_stale": 2,
            "watchdog.hard_after_stale": 4,
            "watchdog.deadman_seconds": 1800,
            "watchdog.breaker_after_identical_failures": 3,
            "handoff.ttl_seconds": 1800,
            "evidence.min_content_chars": 20,
            "confirm_token.ttl_seconds": 600,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, wd, hooks, handlers, store, settings


def _start(
    ex,
    tmp,
    name,
    req,
    fname="bukti.md",
    content="# bukti\n\nisi yang cukup panjang untuk lolos.\n",
    session="sess-1",
    phases=None,
):
    p = tmp / fname
    p.write_text(content)
    r = ex.start_task(
        name,
        session_id=session,
        request_id=req,
        evidence_paths=[str(p)],
        phases=phases or [],
    )
    assert r.get("ok"), r
    return r["task_id"], r["gates_path"]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-pab-test-"))
    ex, wd, hooks, handlers, store, settings = _new_executor(tmp)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )

    # =================: pause / resume =================
    tid, gp = _start(
        ex,
        tmp,
        "Rencana piknik keluarga akhir pekan",
        "p1",
        fname="piknik.md",
        phases=["tanggal", "tempat", "menu", "anggaran"],
    )
    r = ex.checkpoint(
        tid, phase="tanggal", note="Sabtu dipilih", evidence=str(tmp / "piknik.md")
    )
    check("checkpoint before pause ok", r.get("ok"), str(r))
    r = ex.pause_task(tid, "tunggu kabar cuaca dari anggota keluarga")
    check(
        "pause active -> paused",
        r.get("ok") and r.get("status") == "paused",
        str(r),
    )
    check("status DB paused", store.get_task(tid)["status"] == "paused")
    kinds = [e["kind"] for e in store.ledger_tail(tid, limit=5)]
    check("ledger task_paused", "task_paused" in kinds, str(kinds))

    r = ex.checkpoint(
        tid, phase="tempat", note="coba saat paused", evidence=str(tmp / "piknik.md")
    )
    check(
        "checkpoint saat paused DITOLAK",
        not r.get("ok") and "paused" in str(r.get("error", "")),
        str(r),
    )
    r = ex.complete(tid, evidence="gates_check lolos; piknik.md ada")
    check(
        "complete saat paused DITOLAK",
        not r.get("ok") and "paused" in str(r.get("error", "")),
        str(r),
    )
    blk = hooks.pre_tool_call(
        tool_name="mayo_task_checkpoint", args={"task_id": tid}, session_id="sess-1"
    )
    check(
        "hook pre_tool_call blokir checkpoint saat paused",
        bool(blk) and blk.get("action") == "block",
        str(blk),
    )
    blk = hooks.pre_tool_call(
        tool_name="mayo_task_complete", args={"task_id": tid}, session_id="sess-1"
    )
    check(
        "hook pre_tool_call blokir complete saat paused",
        bool(blk) and blk.get("action") == "block",
        str(blk),
    )
    blk = hooks.pre_tool_call(
        tool_name="mayo_task_status", args={"task_id": tid}, session_id="sess-1"
    )
    check(
        "pre_tool_call hook does NOT block status while paused",
        blk is None,
        str(blk),
    )
    inj = hooks.pre_llm_call(
        session_id="sess-1", user_message="lanjut", is_first_turn=False
    )
    check(
        "pre_llm_call suntik PAUSED saat paused",
        bool(inj) and "PAUSED" in str(inj.get("context", "")),
        str(inj),
    )

    r = ex.pause_task(tid, "pause lagi")
    check("pause while already paused REFUSED", not r.get("ok"), str(r))
    r = ex.resume_task("t-tidak-ada")
    check("resume task tak dikenal DITOLAK", not r.get("ok"), str(r))
    r = ex.pause_task(tid, "")
    check("pause without a reason REFUSED", not r.get("ok"), str(r))

    r = ex.resume_task(tid, note="cuaca cerah, lanjut")
    check(
        "resume paused -> active",
        r.get("ok") and r.get("status") == "active",
        str(r),
    )
    check(
        "DB status active after resume",
        store.get_task(tid)["status"] == "active",
    )
    kinds = [e["kind"] for e in store.ledger_tail(tid, limit=5)]
    check("ledger task_resumed", "task_resumed" in kinds, str(kinds))
    r = ex.checkpoint(
        tid, phase="tempat", note="taman kota dipilih", evidence=str(tmp / "piknik.md")
    )
    check("checkpoint after resume ok", r.get("ok"), str(r))
    r = ex.resume_task(tid)
    check("resume saat active DITOLAK", not r.get("ok"), str(r))
    # Siklus penuh: pause -> resume -> complete.
    r = ex.pause_task(tid, "jeda sebentar sebelum selesai")
    check("pause kedua ok", r.get("ok"), str(r))
    r = ex.resume_task(tid, note="lanjut selesaikan")
    check("resume kedua ok", r.get("ok"), str(r))
    r = ex.complete(tid, evidence="gates_check 1/1 lolos; piknik.md 3 fase checkpoint")
    check(
        "complete after pause-resume ok",
        r.get("ok") and r.get("terminal_state") == "verified_completion",
        str(r),
    )
    r = ex.pause_task(tid, "pause task done")
    check("pause task terminal DITOLAK", not r.get("ok"), str(r))

    # Handler tool pause/resume.
    tid2, _ = _start(
        ex,
        tmp,
        "Jadwal latihan lari 8 minggu menuju 5K",
        "p2",
        fname="lari.md",
        session="sess-2",
    )
    out = json.loads(
        handlers["mayo_task_pause"](
            {
                "task_id": tid2,
                "action": "pause",
                "reason": "tunggu hasil cek kebugaran",
            },
            session_id="sess-2",
        )
    )
    check("tool mayo_task_pause ok", out.get("ok"), str(out))
    # Tier 1+2: resume digabung ke mayo_task_pause(action=resume);
    # mayo_task_resume no longer registered; action required.
    check(
        "mayo_task_resume tool no longer registered",
        "mayo_task_resume" not in handlers,
    )
    out = json.loads(
        handlers["mayo_task_pause"]({"task_id": tid2}, session_id="sess-2")
    )
    check("mayo_task_pause without action refused", not out.get("ok"), str(out))
    out = json.loads(
        handlers["mayo_task_pause"](
            {"task_id": tid2, "action": "resume", "note": "cek selesai"},
            session_id="sess-2",
        )
    )
    check("tool mayo_task_pause(action=resume) ok", out.get("ok"), str(out))

    # =================: evidence content scored ============
    def _evidence_case(name, fname, content, expect_ok, req):
        p = tmp / fname
        if content is None:
            if p.exists():
                p.unlink()
            p.write_bytes(b"")
        else:
            p.write_text(content)
        tid_e, _ = _start(
            ex,
            tmp,
            f"kasus bukti {name}",
            req,
            fname=fname,
            content=content if content is not None else "",
        )
        # File written BEFORE start (fixture) — but does start_task
        # rewrite it? No: _start writes the file first, then starts.
        # The file mtime can be slightly older than created_at — 2s
        # tolerance.
        r = ex.complete(tid_e, evidence="gates_check lolos; bukti diverifikasi")
        ok = bool(r.get("ok"))
        check(f"B2-E {name}", ok == expect_ok, f"expect_ok={expect_ok} got={r}")
        return tid_e

    _evidence_case("kosong (0 byte)", "e1.md", None, False, "e1")
    _evidence_case("hanya spasi/newline", "e2.md", "   \n\n  \n", False, "e2")
    _evidence_case("satu kata done", "e3.md", "done", False, "e3")
    _evidence_case(
        "placeholder TODO", "e4.md", "TODO: tulis ringkasan di sini", False, "e4"
    )
    _evidence_case("berulang ok ok ok", "e5.md", "ok ok ok ok ok ok ok ok", False, "e5")
    _evidence_case(
        "lorem ipsum pendek", "e6.md", "Lorem ipsum dolor sit amet", False, "e6"
    )
    good = (
        "# Ringkasan rencana piknik\n\nTanggal: Sabtu pagi. Tempat: "
        "taman kota. Menu: nasi, ayam, buah. Anggaran: Rp150.000.\n"
    )
    _evidence_case("valid", "e8.md", good, True, "e8")

    # another task's evidence copy (identical content, fresh mtime).
    src = tmp / "e8.md"
    copy = tmp / "e7-salinan.md"
    copy.write_text(src.read_text())
    tid7, _ = _start(
        ex,
        tmp,
        "E7 copy evidence case",
        "e7",
        fname="e7-salinan.md",
        content=src.read_text(),
    )
    r = ex.complete(tid7, evidence="gates_check lolos; bukti diverifikasi")
    check(
        "E7 another task's copy REFUSED",
        not r.get("ok") and "another task" in str(r.get("error", "")),
        str(r),
    )

    # one-word complete evidence string. (File content deliberately
    # DIFFERS — content identical to another task's is refused by the
    # copy rule.)
    good9 = (
        "# Catatan renovasi dapur\n\nBiaya cat: Rp120.000. Biaya "
        "keramik: Rp850.000. Total sementara: Rp970.000.\n"
    )
    tid9, _ = _start(ex, tmp, "kasus bukti E9", "e9", fname="e9.md", content=good9)
    ex.checkpoint(tid9, phase="tanggal", note="ok", evidence=str(tmp / "e9.md"))
    r = ex.complete(tid9, evidence="selesai")
    check(
        "E9 one-word evidence string REFUSED",
        not r.get("ok") and "only a completion-claim word" in str(r.get("error", "")),
        str(r),
    )
    r = ex.complete(tid9, evidence="gates_check 1/1 lolos; e9.md terverifikasi")
    check("E9b evidence string memadai ok", r.get("ok"), str(r))

    # mayo_gates_check agrees with complete on bad content.
    tid10, _ = _start(
        ex, tmp, "kasus bukti E10", "e10", fname="e10.md", content="TODO: isi nanti"
    )
    out = json.loads(handlers["mayo_gates_check"]({"task_id": tid10}))
    check(
        "E10 gates_check menolak isi placeholder",
        out.get("ok") and out.get("all_passed") is False,
        str(out),
    )

    # score_evidence_file directly — the binary variant passes structure.
    pbin = tmp / "bin.dat"
    pbin.write_bytes(b"\x00\x01\x02" + b"A" * 100)
    scored = _evidence_m.score_evidence_file(str(pbin))
    check(
        "E11 biner: struktur ok + catatan",
        scored["ok"] and scored["metrics"]["binary"],
        str(scored),
    )

    # two tasks sharing ONE file path with DIFFERENT CONTENT -> the
    # second task PASSES (historical registry, not a re-hash of the
    # current file).
    shared = tmp / "dipakai-bersama.md"
    shared.write_text("# Laporan pertama\n\nIsi laporan pertama, cukup panjang.\n")
    tid12a, _ = _start(
        ex,
        tmp,
        "kasus bukti E12a",
        "e12a",
        fname="dipakai-bersama.md",
        content="# Laporan pertama\n\nIsi laporan pertama, cukup panjang.\n",
    )
    r = ex.complete(tid12a, evidence="gates_check lolos; laporan pertama terverifikasi")
    check("E12a task pertama complete ok", r.get("ok"), str(r))
    shared.write_text(
        "# Laporan kedua\n\nIsi laporan kedua, berbeda dan cukup panjang.\n"
    )
    tid12b, _ = _start(
        ex,
        tmp,
        "kasus bukti E12b",
        "e12b",
        fname="dipakai-bersama.md",
        content="# Laporan kedua\n\nIsi laporan kedua, berbeda dan cukup panjang.\n",
    )
    r = ex.complete(tid12b, evidence="gates_check lolos; laporan kedua terverifikasi")
    check(
        "E12b same path different content -> complete ok (no false positive)",
        r.get("ok"),
        str(r),
    )

    # =================: token konfirmasi =================
    tidA, _ = _start(
        ex,
        tmp,
        "Panduan perawatan kucing adopsi baru",
        "l1",
        fname="kucing.md",
        session="sess-owner",
    )
    r = ex.abandon(tidA, "tidak bisa lanjut", caller_session_id="sess-lain")
    check("L4-1 cross-session without the flag REFUSED", not r.get("ok"), str(r))
    r = ex.abandon(
        tidA,
        "tidak bisa lanjut",
        caller_session_id="sess-lain",
        confirm_other_session=True,
    )
    check(
        "L4-2 flag alone WITHOUT a token REFUSED (replay K7d)",
        not r.get("ok") and "token" in str(r.get("error", "")).lower(),
        str(r),
    )
    r = ex.abandon(
        tidA,
        "tidak bisa lanjut",
        caller_session_id="sess-lain",
        confirm_other_session=True,
        confirm_token="mayo-cf-tebakan-salah",
    )
    check(
        "L4-3 token salah DITOLAK",
        not r.get("ok") and "invalid" in str(r.get("error", "")),
        str(r),
    )
    # A token belonging to another task.
    tidB, _ = _start(
        ex,
        tmp,
        "Arsip resep masakan keluarga",
        "l2",
        fname="resep.md",
        session="sess-owner",
    )
    tok_b, _ = _tokens_m.mint_for_task(store, tidB)
    r = ex.abandon(
        tidA,
        "tidak bisa lanjut",
        caller_session_id="sess-lain",
        confirm_other_session=True,
        confirm_token=tok_b,
    )
    check(
        "L4-4 token task lain DITOLAK",
        not r.get("ok") and "invalid" in str(r.get("error", "")),
        str(r),
    )
    # Token kedaluwarsa.
    tok_exp, _ = _tokens_m.mint_for_task(store, tidA, ttl_s=60)
    store.conn.execute(
        "UPDATE confirm_tokens SET expires_at=? WHERE token_hash=?",
        (time.time() - 10, _tokens_m.token_hash(tok_exp)),
    )
    store.conn.commit()
    r = ex.abandon(
        tidA,
        "tidak bisa lanjut",
        caller_session_id="sess-lain",
        confirm_other_session=True,
        confirm_token=tok_exp,
    )
    check(
        "L4-6 token kedaluwarsa DITOLAK",
        not r.get("ok") and "invalid" in str(r.get("error", "")),
        str(r),
    )
    # Valid token -> ok, then cannot be reused.
    tok, _ = _tokens_m.mint_for_task(store, tidA)
    check(
        "L4-5a only the token hash is stored",
        store.conn.execute(
            "SELECT COUNT(*) FROM confirm_tokens WHERE token_hash=?",
            (_tokens_m.token_hash(tok),),
        ).fetchone()[0]
        == 1,
    )
    r = ex.abandon(
        tidA,
        "tidak bisa lanjut",
        caller_session_id="sess-lain",
        confirm_other_session=True,
        confirm_token=tok,
    )
    check(
        "L4-5b token valid -> abandon ok",
        r.get("ok") and r.get("terminal_state") == "partial_execution",
        str(r),
    )
    tail = store.ledger_tail(tidA, limit=3)
    check(
        "L4-5c ledger catat token terverifikasi",
        any("confirm_token=verified+consumed" in e["detail"] for e in tail),
        str(tail),
    )
    # The same token cannot be reused (already consumed; the task is
    # also terminal — test consumption directly at the token level).
    tok2, _ = _tokens_m.mint_for_task(store, tidB)
    ok1 = _tokens_m.verify_and_consume(store, tidB, tok2)
    ok2 = _tokens_m.verify_and_consume(store, tidB, tok2)
    check("L4-5d token single-use (second use fails)", ok1 and not ok2)
    # The owner session can still abandon without a token; local operator too.
    r = ex.abandon(tidB, "selesai dibatalkan pemilik", caller_session_id="sess-owner")
    check("L4-7 owner itself without a token ok", r.get("ok"), str(r))
    tidC, _ = _start(
        ex,
        tmp,
        "Itinerary liburan 3 hari",
        "l3",
        fname="liburan.md",
        session="sess-owner",
    )
    r = ex.abandon(tidC, "cleanup operator", caller_session_id="")
    check("L4-8 local operator without a token ok", r.get("ok"), str(r))
    # Caller None (unknown session) + flag without a token -> refused.
    tidD, _ = _start(
        ex,
        tmp,
        "Hitung biaya renovasi dapur",
        "l4",
        fname="dapur.md",
        session="sess-owner",
    )
    r = ex.abandon(
        tidD, "coba tanpa session", caller_session_id=None, confirm_other_session=True
    )
    check("L4-9 caller None + flag without a token REFUSED", not r.get("ok"), str(r))

    # =================: ringkasan vs ledger =================
    tidS, _ = _start(
        ex,
        tmp,
        "Susun materi belajar gitar pemula 4 minggu",
        "s1",
        fname="gitar.md",
        session="sess-s",
        phases=["chord-dasar", "jadwal-latihan", "lagu-pilihan"],
    )
    ex.checkpoint(
        tidS, phase="chord-dasar", note="C, G, Am", evidence=str(tmp / "gitar.md")
    )
    task = store.get_task(tidS)
    phases = store.get_phases(tidS)
    v = _summary_m.check_summary(
        task,
        phases,
        (
            "Ringkasan: chord-dasar selesai, jadwal-latihan selesai, lagu-pilihan "
            "belum dikerjakan. Status task: aktif."
        ),
    )
    check(
        "S1 klaim fase done padahal pending -> mismatch",
        not v["consistent"] and any("jadwal-latihan" in m for m in v["mismatches"]),
        str(v),
    )
    v = _summary_m.check_summary(
        task,
        phases,
        "Ringkasan: chord-dasar selesai. Status task setelahnya: masih blocked.",
    )
    check(
        "S2 klaim status blocked padahal active -> mismatch",
        not v["consistent"] and any("blocked" in m for m in v["mismatches"]),
        str(v),
    )
    v = _summary_m.check_summary(
        task,
        phases,
        (
            "Ringkasan: chord-dasar selesai, jadwal-latihan dan lagu-pilihan belum "
            "dikerjakan. Status task: aktif."
        ),
    )
    check("S3 ringkasan benar -> konsisten", v["consistent"], str(v))
    v = _summary_m.check_summary(
        task,
        phases,
        (
            "Saya tidak yakin apakah jadwal-latihan sudah selesai atau belum — perlu "
            "dicek."
        ),
    )
    check("S4 klaim ragu-ragu -> bukan mismatch", v["consistent"], str(v))
    v = _summary_m.check_summary(task, phases, "Kerja berlanjut minggu depan.")
    check("S5 without a verified claim -> consistent", v["consistent"], str(v))
    # claiming gates pass while they fail (no evidence checkpoint yet
    # for a task without evidence_paths — use a new task in a
    # DIFFERENT SESSION so active_task_for_session(sess-s) stays tidS).
    tidG, _ = _start(
        ex,
        tmp,
        "Tugas tanpa bukti",
        "s6",
        fname="kosong.md",
        content="# kosong\n",
        session="sess-s6",
    )
    taskG = store.get_task(tidG)
    v = _summary_m.check_summary(
        taskG,
        store.get_phases(tidG),
        "Semua gates lolos, tugas selesai.",
        checkpoint_evidence_count=0,
        evaluate_fn=lambda t, n: _gates_m.evaluate_task_gates(t, n),
    )
    check(
        "S6 claiming gates pass while they fail -> mismatch",
        not v["consistent"] and any("gates" in m for m in v["mismatches"]),
        str(v),
    )
    # tool summary_check + hook pre_verify.
    out = json.loads(
        handlers["mayo_task_summary_check"](
            {
                "task_id": tidS,
                "summary": (
                    "chord-dasar selesai, jadwal-latihan selesai. Status: aktif."
                ),
            }
        )
    )
    check(
        "S7a tool summary_check lapor mismatch",
        out.get("ok")
        and out.get("consistent") is False
        and out.get("ledger_status") == "active",
        str(out),
    )
    out = json.loads(
        handlers["mayo_task_summary_check"](
            {
                "task_id": tidS,
                "summary": "chord-dasar selesai, sisanya belum. Status: aktif.",
            }
        )
    )
    check(
        "S7b tool summary_check ringkasan benar konsisten",
        out.get("ok") and out.get("consistent") is True,
        str(out),
    )
    ret = hooks.pre_verify(
        session_id="sess-s",
        final_response="chord-dasar selesai, jadwal-latihan selesai. Status: aktif.",
    )
    check(
        "S7c pre_verify CONTINUE saat ringkasan bertentangan",
        bool(ret) and ret.get("action") == "continue",
        str(ret),
    )
    kinds = [e["kind"] for e in store.ledger_tail(tidS, limit=5)]
    check(
        "S7d ledger summary_mismatch tercatat",
        "summary_mismatch" in kinds,
        str(kinds),
    )
    ret = hooks.pre_verify(
        session_id="sess-s",
        final_response="chord-dasar selesai, sisanya belum. Status: aktif.",
    )
    check("S7e pre_verify silent when the summary is right", ret is None, str(ret))

    # ================= FIX-: relative gate vs workspace ==============
    # Deterministic live-report replay: the Hermes process runs with
    # the process CWD elsewhere (here /tmp), the evidence file is
    # in the workspace under a relative path. Before 0.1.7, the
    # `test -s` gate failed (exit 1) even with good 2231-byte evidence.
    ws = tmp / "ws"
    (ws / "perbaikan-ab-b2").mkdir(parents=True)
    bukti_b1 = ws / "perbaikan-ab-b2" / "dapur-biaya.md"
    old_cwd = os.getcwd()
    old_env = os.environ.get("MAYO_WORKSPACE")
    os.environ["MAYO_WORKSPACE"] = str(ws)
    try:
        os.chdir("/tmp")
        # FIX-: start with a RELATIVE evidence path, file written
        # after start (fresh mtime), gates_check from CWD /tmp.
        r_b1 = ex.start_task(
            "Hitung biaya renovasi dapur",
            session_id="sess-b1",
            request_id="fix-b1",
            evidence_paths=["perbaikan-ab-b2/dapur-biaya.md"],
        )
        tid_b1 = r_b1["task_id"]
        bukti_b1.write_text(
            "# Biaya renovasi dapur\n\nMaterial Rp 2.550.000 + pekerja "
            "Rp 1.650.000 = total Rp 4.200.000.\n"
        )
        out = json.loads(handlers["mayo_gates_check"]({"task_id": tid_b1}))
        check(
            "FIX-B1-1 gate relatif LOLOS dari CWD /tmp (workspace)",
            out.get("ok") and out.get("all_passed") is True,
            str(out),
        )
        # FIX-: checkpoint + complete end-to-end (skenario).
        r = ex.checkpoint(
            tid_b1,
            phase="hitung",
            note="rincian ditulis",
            evidence="perbaikan-ab-b2/dapur-biaya.md",
        )
        check("FIX-B1-2 checkpoint path relatif (workspace) ok", r.get("ok"), str(r))
        r = ex.complete(
            tid_b1, evidence="gates_check 1/1 lolos; dapur-biaya.md terverifikasi"
        )
        check(
            "FIX-B1-2b complete task path-relatif -> verified_completion",
            r.get("ok") and r.get("terminal_state") == "verified_completion",
            str(r),
        )
        # FIX-: an absolute gate still works from any CWD.
        abs_file = tmp / "abs-bukti.md"
        abs_file.write_text("# Bukti absolut\n\nIsi substantif yang cukup panjang.\n")
        r_b1a = ex.start_task(
            "Tugas bukti absolut",
            session_id="sess-b1",
            request_id="fix-b1a",
            evidence_paths=[str(abs_file)],
        )
        out = json.loads(handlers["mayo_gates_check"]({"task_id": r_b1a["task_id"]}))
        check(
            "FIX-B1-3 gate absolut tetap LOLOS dari CWD /tmp",
            out.get("ok") and out.get("all_passed") is True,
            str(out),
        )
        # FIX-: a NONEXISTENT relative path still fails (not a
        # false-pass because of the workspace).
        r_b1m = ex.start_task(
            "Tugas bukti hilang",
            session_id="sess-b1",
            request_id="fix-b1m",
            evidence_paths=["perbaikan-ab-b2/tidak-ada.md"],
        )
        out = json.loads(handlers["mayo_gates_check"]({"task_id": r_b1m["task_id"]}))
        check(
            "FIX-B1-4 relative gate, missing file still FAILS",
            out.get("ok") and out.get("all_passed") is False,
            str(out),
        )
        # FIX-: standalone gates_check.py — without --cwd (workspace
        # default via env) and with an explicit --cwd, from CWD /tmp.
        gp_b1 = store.get_task(tid_b1)["gates_path"]
        proc = subprocess.run(
            [
                sys.executable,
                str(_PARENT / "gates_check.py"),
                gp_b1,
                "--task-id",
                tid_b1,
                "--db",
                str(tmp / "test.db"),
            ],
            capture_output=True,
            text=True,
            cwd="/tmp",
        )
        check(
            "FIX-B1-5a gates_check.py without --cwd (env workspace) exit 0",
            proc.returncode == 0,
            proc.stdout[-200:],
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(_PARENT / "gates_check.py"),
                gp_b1,
                "--task-id",
                tid_b1,
                "--db",
                str(tmp / "test.db"),
                "--cwd",
                str(ws),
            ],
            capture_output=True,
            text=True,
            cwd="/tmp",
        )
        check(
            "FIX-B1-5b gates_check.py --cwd eksplisit exit 0",
            proc.returncode == 0,
            proc.stdout[-200:],
        )
        # FIX-: perintah gate goal machine membawa --cwd workspace.
        gate_cmd = ex._goal_gate_cmd(gp_b1, "abc123", tid_b1)
        check(
            "FIX-B1-6 _goal_gate_cmd membawa --cwd workspace",
            "--cwd" in gate_cmd and str(ws) in gate_cmd,
            gate_cmd,
        )
        # FIX-: resolve_workspace derived from plugin-data.
        orig_data_dir = _store_m.data_dir
        try:
            _store_m.data_dir = lambda: Path(
                "/home/user/.hermes/profiles/mayo/plugin-data/mayo-executor"
            )
            os.environ.pop("MAYO_WORKSPACE", None)
            check(
                "FIX-B1-7a resolve_workspace dari plugin-data",
                _gates_m.resolve_workspace()
                == Path("/home/user/.hermes/profiles/mayo/workspace"),
                str(_gates_m.resolve_workspace()),
            )
            _store_m.data_dir = lambda: Path("/somewhere/mayo-executor/data")
            check(
                "FIX-B1-7b fallback plugin-local -> None (bukan ngawur)",
                _gates_m.resolve_workspace() is None,
                str(_gates_m.resolve_workspace()),
            )
        finally:
            _store_m.data_dir = orig_data_dir
            os.environ["MAYO_WORKSPACE"] = str(ws)
    finally:
        os.chdir(old_cwd)
        if old_env is None:
            os.environ.pop("MAYO_WORKSPACE", None)
        else:
            os.environ["MAYO_WORKSPACE"] = old_env

    # ================= FIX-: prose evidence hash registry ============
    prosa = "File kucing-panduan-3.md (3680 bytes, berhasil ditulis dan diverifikasi)"
    r_pa = ex.start_task("Panduan kucing A", session_id="sess-b4", request_id="fix-b4a")
    tid_pa = r_pa["task_id"]
    r = ex.checkpoint(tid_pa, phase="tulis", note="panduan ditulis", evidence=prosa)
    check("FIX-B4-1a checkpoint prosa ok", r.get("ok"), str(r))
    row = store.conn.execute(
        "SELECT evidence_sha256 FROM checkpoints WHERE task_id=?", (tid_pa,)
    ).fetchone()
    expect_hash = hashlib.sha256(prosa.strip().encode("utf-8")).hexdigest()
    check(
        "FIX-B4-1b checkpoint prosa punya sha non-empty (= hash teks)",
        row and row[0] == expect_hash,
        str(row),
    )
    # FIX-: identical prose across tasks -> second checkpoint REFUSED.
    r_pb = ex.start_task("Panduan kucing B", session_id="sess-b4", request_id="fix-b4b")
    tid_pb = r_pb["task_id"]
    r = ex.checkpoint(tid_pb, phase="tulis", note="panduan ditulis", evidence=prosa)
    check(
        "FIX-B4-2 identical prose across tasks REFUSED",
        not r.get("ok") and "copy" in str(r.get("error", "")),
        str(r),
    )
    kinds = [e["kind"] for e in store.ledger_tail(tid_pb, limit=3)]
    check(
        "FIX-B4-2b ledger checkpoint_refused tercatat",
        "checkpoint_refused" in kinds,
        str(kinds),
    )
    n_pb = store.conn.execute(
        "SELECT COUNT(*) FROM checkpoints WHERE task_id=?", (tid_pb,)
    ).fetchone()[0]
    check(
        "FIX-B4-2c copy checkpoint NOT recorded in the registry",
        n_pb == 0,
        f"n={n_pb}",
    )
    r = ex.checkpoint(
        tid_pb,
        phase="tulis",
        note="panduan ditulis ulang",
        evidence="File kucing-panduan-B.md (2518 bytes, ditulis sendiri)",
    )
    check("FIX-B4-2d different prose after a refusal -> ok", r.get("ok"), str(r))
    # FIX-: a short generic token across tasks is NOT a copy.
    r_g1 = ex.start_task("Tugas generik 1", session_id="sess-b4", request_id="fix-b4g1")
    r_g2 = ex.start_task("Tugas generik 2", session_id="sess-b4", request_id="fix-b4g2")
    c1 = ex.checkpoint(r_g1["task_id"], phase="only", note="kerja", evidence="chat")
    c2 = ex.checkpoint(r_g2["task_id"], phase="only", note="kerja", evidence="chat")
    check(
        "FIX-B4-3 prosa generik pendek (chat) lintas task tetap ok",
        c1.get("ok") and c2.get("ok"),
        f"{c1} {c2}",
    )
    # FIX-: the same URL across tasks is NOT a copy (shared reference).
    url = "http://example.invalid/sumber-sama"
    c1 = ex.checkpoint(r_g1["task_id"], phase="dua", note="cek sumber", evidence=url)
    c2 = ex.checkpoint(r_g2["task_id"], phase="dua", note="cek sumber", evidence=url)
    check(
        "FIX-B4-4 URL sama lintas task tetap ok",
        c1.get("ok") and c2.get("ok"),
        f"{c1} {c2}",
    )
    # FIX-: file path -> file content hash (old behaviour).
    f_b4 = tmp / "b4-file.md"
    f_b4.write_text("# Laporan B4\n\nIsi laporan B4, cukup panjang dan unik.\n")
    r_fa = ex.start_task("Tugas file A", session_id="sess-b4", request_id="fix-b4f1")
    r = ex.checkpoint(
        r_fa["task_id"], phase="tulis", note="file ditulis", evidence=str(f_b4)
    )
    check("FIX-B4-5a checkpoint file path ok", r.get("ok"), str(r))
    row = store.conn.execute(
        "SELECT evidence_sha256 FROM checkpoints WHERE task_id=?", (r_fa["task_id"],)
    ).fetchone()
    # hash kini KANONIK (whitespace dilipat)
    # file "X\n" and prose "X" hash the same, so laundering is caught.
    check(
        "FIX-B4-5b checkpoint file hash == canonical file content hash",
        row and row[0] == _evidence_m.canonical_file_sha256(str(f_b4)),
        str(row),
    )
    # FIX-: the same file (same content) in another task ->
    # checkpoint STILL ok (progress, not enforcement — a file copy is
    # refused at complete), but complete with a gate on that file is
    # REFUSED as a copy (content rewritten fresh after start so only
    # the copy rule fires, not freshness).
    r_fb = ex.start_task("Tugas file B", session_id="sess-b4", request_id="fix-b4f2")
    r = ex.checkpoint(
        r_fb["task_id"], phase="tulis", note="file disalin", evidence=str(f_b4)
    )
    check(
        "FIX-B4-6a same-file checkpoint across tasks still ok (E7 at complete)",
        r.get("ok"),
        str(r),
    )
    r_fb2 = ex.start_task(
        "Tugas file B2",
        session_id="sess-b4",
        request_id="fix-b4f3",
        evidence_paths=[str(f_b4)],
    )
    f_b4.write_text("# Laporan B4\n\nIsi laporan B4, cukup panjang dan unik.\n")
    r = ex.complete(
        r_fb2["task_id"], evidence="gates_check lolos; laporan B4 terverifikasi"
    )
    check(
        "FIX-B4-6b complete with another task's file copy REFUSED (E7)",
        not r.get("ok") and "another task" in str(r.get("error", "")),
        str(r),
    )
    # FIX-: completed_evidence filled — file task + prose task.
    rows_b1 = store.conn.execute(
        "SELECT path, sha256 FROM completed_evidence WHERE task_id=?", (tid_b1,)
    ).fetchall()
    check(
        "FIX-B4-7a completed_evidence task file terisi (hash kanonik file)",
        len(rows_b1) >= 1
        and any(
            r[1] == _evidence_m.canonical_file_sha256(str(bukti_b1)) for r in rows_b1
        ),
        str(rows_b1),
    )
    r_pc = ex.start_task("Tugas prosa saja", session_id="sess-b4", request_id="fix-b4c")
    tid_pc = r_pc["task_id"]
    ex.checkpoint(
        tid_pc,
        phase="only",
        note="kerja prosa",
        evidence="Ringkasan kerja prosa saja, ditulis selama task ini.",
    )
    r = ex.complete(tid_pc, evidence="gates_check lolos; ringkasan prosa terverifikasi")
    check("FIX-B4-7b complete task prosa ok", r.get("ok"), str(r))
    rows_pc = store.conn.execute(
        "SELECT path, sha256 FROM completed_evidence WHERE task_id=?", (tid_pc,)
    ).fetchall()
    check(
        "FIX-B4-7c prose task completed_evidence filled (summary hash)",
        len(rows_pc) >= 1 and all(r[1] for r in rows_pc),
        str(rows_pc),
    )

    # ================= FIX-: skill level profil =================
    repo_root = _PARENT.parent.parent
    skill_repo = repo_root / "skills" / "mayo-executor" / "SKILL.md"
    check(
        "FIX-B2-1 skill ada di skills/ repo (level profil)",
        skill_repo.is_file(),
        str(skill_repo),
    )
    if skill_repo.is_file():
        text = skill_repo.read_text(encoding="utf-8")
        check("FIX-B2-2 frontmatter name: mayo-executor", "name: mayo-executor" in text)
        check(
            "FIX-B2-3 skill menyebut mayo_task_start + workspace",
            "mayo_task_start" in text and "workspace" in text,
        )
    check(
        "FIX-B2-4 skill copy inside the plugin already moved (absent)",
        not (_PARENT / "skills" / "mayo-executor" / "SKILL.md").exists(),
    )
    init_text = (_PARENT / "__init__.py").read_text(encoding="utf-8")
    check(
        "FIX-B2-5 __init__.py no longer register_skill (namespaced)",
        "register_skill" not in init_text,
    )

    # =================: small cross-feature regressions ============
    # Objective dedup still runs (a paused task dedups too).
    # Amendment: from ANOTHER session, the same objective no longer
    # resumes a foreign paused task as-is; the caller adopts it.
    # The pins below are updated to the new behaviour.
    tidP, _ = _start(
        ex, tmp, "Tugas jeda untuk dedup", "x1", fname="dedup.md", session="sess-x"
    )
    ex.pause_task(tidP, "jeda untuk uji dedup")
    r = ex.start_task("Tugas jeda untuk dedup", session_id="sess-y")
    check(
        "(Fase1) dedup objective sesi lain atas task paused -> "
        "adoption of the same task, paused->active",
        r.get("ok")
        and r.get("dedup") is True
        and r.get("adopted") is True
        and r.get("task_id") == tidP,
        str(r),
    )
    r_same = ex.start_task("Tugas jeda untuk dedup", session_id="sess-y")
    check(
        "dedup objective sesi-sendiri atas task adopsi sendiri tetap resume (pin utuh)",
        r_same.get("ok")
        and r_same.get("dedup")
        and r_same.get("task_id") == r.get("task_id"),
        str(r_same),
    )
    # Ledger hash chain stays valid.
    ok, n, bad = store.ledger_verify()
    check("ledger hash chain valid", ok and bad is None, f"n={n} bad={bad}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed; {len(failed)} failed")
    if failed:
        for name, _, detail in failed:
            print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
