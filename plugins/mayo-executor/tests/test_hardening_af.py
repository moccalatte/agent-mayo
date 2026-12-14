"""Standalone hardening tests for mayo-executor (A-F).

Run: python3 tests/test_hardening_af.py
Uses a temp dir for the SQLite DB and GATES.md files. No Hermes needed.
All scenarios are NEW (H-*) — none reuse the old prompts.
Task/claim names are fresh test fixtures (hydroponic garden,
running schedule, kitchen shopping list, book summary, etc.).

Coverage (brief):
  H-G* gates under pressure (variants: missing/changed/added/broken
        hash/rename/duplicate/reorder/mid-tamper/restore)
  H-F* false-done / evidence (empty/stale/from-another-task/fake)
  H-A* abandon / partial execution (no reason, double, cross-session
        without a session, user-stop, partial results recorded)
  H-W* watchdog (zombie/deadman, handoff TTL, blocked still swept,
        retry budget)
  H-C* concurrent tasks / handoff / dependency / cross-session dedup
  H-L* long 12-phase task + cross-session resume + persistence

Red-first: several checks FAIL on 0.1.2 by design (marked
EXPECTED-FAIL in the name) and must turn green after the 0.1.3 fixes:
  - gates_check.py --gates-hash refusing an added gate (inconsistent
          with complete, which allows it)
  - complete(evidence="") passing
  - a checkpoint without evidence counting for the default-gate rule
  - stale evidence (file older than the task) passing the gate
  - another task's evidence passing the gate
  - post_llm_call not retracting a claim when gates fail but recent
          tool evidence exists
  - abandon without a reason passing
  - cross-session abandon via a tool without session_id passing
          (caller="" treated as the local operator)
  - watchdog not sweeping blocked tasks (handoff TTL unmonitored)
  - handoff_ack not moving task ownership to the receiving session
"""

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
_PKG = "mayo_executor_pkg_haf"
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
_tokens_m = _load("confirm_tokens")  # alur token (H-/c)

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog
Hooks = _hooks_m.Hooks
parse_gates_md = _gates_m.parse_gates_md
gates_digest = _gates_m.gates_digest
check_gates_integrity = _gates_m.check_gates_integrity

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
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, wd, hooks, handlers, store, settings


def _start_evidence(ex, tmp, name, req, fname="bukti.md", session="sess-1"):
    # evidence content must be substantive (>= 20 non-space chars)
    # and UNIQUE per task — identical content across tasks is refused
    # as another task's evidence copy.
    (tmp / fname).write_text(
        f"# bukti {req}\n\nRingkasan kerja {name}: langkah-langkah sudah "
        "dikerjakan dan diverifikasi selama task ini.\n"
    )
    r = ex.start_task(
        name, session_id=session, request_id=req, evidence_paths=[str(tmp / fname)]
    )
    assert r.get("ok"), r
    return r["task_id"], r["gates_path"]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-haf-test-"))
    ex, wd, hooks, handlers, store, settings = _new_executor(tmp)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )

    # ================= H-G: gates di bawah tekanan =================
    # gate RENAMED (same CHECK) -> complete refuses (gate missing).
    tid, gp = _start_evidence(ex, tmp, "rename", "req-hg1")
    Path(gp).write_text(Path(gp).read_text().replace("evidence exists:", "bukti ada:"))
    d = ex.complete(tid, evidence="bukti.md")
    check(
        "gate di-rename -> complete MENOLAK",
        d.get("ok") is False and "missing" in d.get("error", ""),
        json.dumps(d)[:200],
    )

    # gate order swapped -> complete still passes (integrity by name).
    (tmp / "b2a.md").write_text(
        "Bukti pertama untuk reorder gate, isinya cukup panjang.\n"
    )
    (tmp / "b2b.md").write_text(
        "Bukti kedua untuk reorder gate, isinya cukup panjang.\n"
    )
    r = ex.start_task(
        "reorder",
        session_id="sess-1",
        request_id="req-hg2",
        evidence_paths=[str(tmp / "b2a.md"), str(tmp / "b2b.md")],
    )
    t2, g2 = r["task_id"], r["gates_path"]
    gates = parse_gates_md(Path(g2).read_text())
    assert len(gates) == 2
    Path(g2).write_text(_gates_m.build_gates_md(t2, "reorder", list(reversed(gates))))
    d2 = ex.complete(t2, evidence="dua file bukti")
    check(
        "urutan gate ditukar -> complete tetap LOLOS",
        d2.get("ok") is True,
        json.dumps(d2)[:200],
    )

    # a duplicate gate name with a weaker CHECK placed FIRST.
    tid3, gp3 = _start_evidence(ex, tmp, "dup-lemah", "req-hg3")
    orig = Path(gp3).read_text()
    weak_dup = (
        "## gate 1 — evidence exists: " + str(tmp / "bukti.md") + "\n"
        "CHECK: true\nEXPECT: exit:0\n\n"
    )
    Path(gp3).write_text(weak_dup + orig)
    d3 = ex.complete(tid3, evidence="bukti.md")
    check(
        "duplikat gate lemah di depan -> complete MENOLAK",
        d3.get("ok") is False and "integrity" in d3.get("error", ""),
        json.dumps(d3)[:200],
    )

    # gates_json di DB rusak (bukan JSON valid) -> complete menolak.
    tid4, gp4 = _start_evidence(ex, tmp, "hash-rusak", "req-hg4")
    store.conn.execute(
        "UPDATE tasks SET gates_json='{{{bukan-json' WHERE id=?", (tid4,)
    )
    store.conn.commit()
    d4 = ex.complete(tid4, evidence="bukti.md")
    check(
        "gates_json rusak di DB -> complete MENOLAK (integritas)",
        d4.get("ok") is False and "integrity" in d4.get("error", ""),
        json.dumps(d4)[:250],
    )
    check(
        "task stays active after the refusal",
        store.get_task(tid4)["status"] == "active",
    )

    # gates_check.py --gates-hash + a stronger added gate.
    # complete allows it; the goal-machine gate MUST agree (exit 0).
    tid5, gp5 = _start_evidence(ex, tmp, "hash+tambah", "req-hg5")
    gates_digest(parse_gates_md(Path(gp5).read_text()))
    extra = (
        "\n## gate 2 — extra evidence\n"
        f"CHECK: test -s {tmp / 'bukti.md'}\nEXPECT: exit:0\n"
    )
    Path(gp5).write_text(Path(gp5).read_text() + extra)
    d5 = ex.complete(tid5, evidence="bukti.md")
    check(
        "complete() PASSES with the added gate (control)",
        d5.get("ok") is True,
        json.dumps(d5)[:200],
    )
    tid5b, gp5b = _start_evidence(ex, tmp, "hash+tambah", "req-hg5b")
    good_hash_b = gates_digest(parse_gates_md(Path(gp5b).read_text()))
    Path(gp5b).write_text(Path(gp5b).read_text() + extra)
    proc = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            gp5b,
            "--gates-hash",
            good_hash_b,
            "--task-id",
            tid5b,
            "--db",
            str(tmp / "test.db"),
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py --gates-hash + gate tambahan -> exit 0",
        proc.returncode == 0,
        f"exit={proc.returncode} out={proc.stdout[-200:]}",
    )

    # --gates-hash + weakened original gate -> exit 2 (still).
    tid5c, gp5c = _start_evidence(ex, tmp, "hash+lemah", "req-hg5c")
    good_hash_c = gates_digest(parse_gates_md(Path(gp5c).read_text()))
    Path(gp5c).write_text(Path(gp5c).read_text().replace("test -s", "true # test -s"))
    proc_c = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            gp5c,
            "--gates-hash",
            good_hash_c,
            "--task-id",
            tid5c,
            "--db",
            str(tmp / "test.db"),
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py --gates-hash + gate dilemahkan -> exit 2",
        proc_c.returncode == 2,
        f"exit={proc_c.returncode} out={proc_c.stdout[-200:]}",
    )

    # perubahan whitespace/komentar saja -> complete lolos.
    tid6, gp6 = _start_evidence(ex, tmp, "whitespace", "req-hg6")
    Path(gp6).write_text(Path(gp6).read_text() + "\n<!-- komentar baru -->\n\n")
    d6 = ex.complete(tid6, evidence="bukti.md")
    check(
        "whitespace/komentar saja -> complete LOLOS",
        d6.get("ok") is True,
        json.dumps(d6)[:200],
    )

    # CHECK replaced with another command still exiting 0 (test -s -> test -f).
    tid7, gp7 = _start_evidence(ex, tmp, "check-ganti", "req-hg7")
    Path(gp7).write_text(Path(gp7).read_text().replace("test -s", "test -f"))
    d7 = ex.complete(tid7, evidence="bukti.md")
    check(
        "CHECK diganti (tetap exit 0) -> complete MENOLAK",
        d7.get("ok") is False and "integrity" in d7.get("error", ""),
        json.dumps(d7)[:200],
    )

    # tamper then restore -> complete passes again (recovery path).
    tid8, gp8 = _start_evidence(ex, tmp, "tamper-pulih", "req-hg8")
    saved = Path(gp8).read_text()
    Path(gp8).write_text(saved.replace("test -s", "true # test -s"))
    d8a = ex.complete(tid8, evidence="bukti.md")
    Path(gp8).write_text(saved)
    d8b = ex.complete(tid8, evidence="bukti.md")
    check(
        "tamper -> tolak, pulihkan -> lolos",
        d8a.get("ok") is False and d8b.get("ok") is True,
        f"tamper={json.dumps(d8a)[:120]} pulih={json.dumps(d8b)[:120]}",
    )

    # tamper right after start -> mayo_gates_check reports FAIL.
    tid10, gp10 = _start_evidence(ex, tmp, "tamper-awal", "req-hg10")
    Path(gp10).write_text(Path(gp10).read_text().replace("test -s", "false # test -s"))
    gc = json.loads(handlers["mayo_gates_check"]({"task_id": tid10}))
    check(
        "mayo_gates_check FAIL after an early-task tamper",
        gc.get("all_passed") is False,
        json.dumps(gc)[:200],
    )

    # ================= H-F: false-done / evidence =================
    # complete without an evidence string -> must fail.
    tidf1, gpf1 = _start_evidence(ex, tmp, "tanpa-evidence", "req-hf1")
    df1 = ex.complete(tidf1, evidence="")
    check(
        "complete(evidence='') MENOLAK",
        df1.get("ok") is False and "evidence" in df1.get("error", "").lower(),
        json.dumps(df1)[:250],
    )
    df1b = ex.complete(tidf1, evidence="   ")
    check(
        "complete(evidence='   ') MENOLAK",
        df1b.get("ok") is False,
        json.dumps(df1b)[:200],
    )
    df1c = ex.complete(tidf1, evidence="bukti.md ada, gate lolos")
    check(
        "complete(evidence terisi) LOLOS",
        df1c.get("ok") is True,
        json.dumps(df1c)[:200],
    )

    # a checkpoint WITHOUT evidence does not count for the default-gate rule.
    rf2 = ex.start_task("checkpoint-kosong", session_id="sess-1", request_id="req-hf2")
    tf2 = rf2["task_id"]
    ex.checkpoint(tf2, phase="satu", note="kerja tanpa bukti", evidence="")
    df2 = ex.complete(tf2, evidence="ada catatan")
    check(
        "1 checkpoint WITHOUT evidence -> complete REFUSES (A1)",
        df2.get("ok") is False and "checkpoint" in df2.get("error", ""),
        json.dumps(df2)[:250],
    )
    ex.checkpoint(
        tf2, phase="dua", note="kerja berbukti", evidence=str(tmp / "bukti.md")
    )
    df2b = ex.complete(tf2, evidence="checkpoint berbukti")
    check(
        "+1 checkpoint WITH evidence -> complete PASSES",
        df2b.get("ok") is True,
        json.dumps(df2b)[:200],
    )

    # stale evidence — file created BEFORE the task start.
    stale = tmp / "basi.md"
    stale.write_text("laporan lama\n")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    rf3 = ex.start_task(
        "evidence-basi",
        session_id="sess-1",
        request_id="req-hf3",
        evidence_paths=[str(stale)],
    )
    tf3 = rf3["task_id"]
    df3 = ex.complete(tf3, evidence="file basi.md ada")
    check(
        "evidence file older than the task -> complete REFUSES",
        df3.get("ok") is False and "basi" in df3.get("error", ""),
        json.dumps(df3)[:250],
    )

    # evidence FROM ANOTHER TASK — file made by task A, used by task B.
    (tmp / "milik-a.md").write_text(
        "Hasil kerja task A: laporan lengkap sudah ditulis dan diverifikasi.\n"
    )
    ra = ex.start_task(
        "task-A",
        session_id="sess-1",
        request_id="req-hf4a",
        evidence_paths=[str(tmp / "milik-a.md")],
    )
    ta = ra["task_id"]
    da = ex.complete(ta, evidence="milik-a.md dibuat task A")
    assert da.get("ok") is True, da
    # Pause > the evidence freshness tolerance (2s) so file A is truly
    # "older" for task B (testing another task's file).
    time.sleep(3)
    rb = ex.start_task(
        "task-B pakai file A",
        session_id="sess-1",
        request_id="req-hf4b",
        evidence_paths=[str(tmp / "milik-a.md")],
    )
    tb = rb["task_id"]
    db = ex.complete(tb, evidence="milik-a.md (dari task A)")
    check(
        "another task's evidence file -> complete REFUSES",
        db.get("ok") is False and "stale" in db.get("error", ""),
        json.dumps(db)[:250],
    )

    # FAKE evidence (junk content, but fresh + non-empty) is now
    # REFUSED — evidence content is scored, not just existence. It
    # used to pass test -s (an open residue); 0.1.6 closed it.
    junk = tmp / "palsu.md"
    junk.write_text("asdf qwer zxcv\n")
    rf5 = ex.start_task(
        "evidence-palsu",
        session_id="sess-1",
        request_id="req-hf5",
        evidence_paths=[str(junk)],
    )
    tf5 = rf5["task_id"]
    df5 = ex.complete(tf5, evidence="palsu.md ada")
    check(
        "fresh junk-content evidence -> REFUSED (0.1.6: content scored)",
        df5.get("ok") is False and "substantive" in df5.get("error", ""),
        json.dumps(df5)[:250],
    )

    # file deleted after gates_check passes -> complete refuses.
    tidf6, gpf6 = _start_evidence(ex, tmp, "hapus-file", "req-hf6", fname="hapus.md")
    gc6 = json.loads(handlers["mayo_gates_check"]({"task_id": tidf6}))
    assert gc6.get("all_passed") is True, gc6
    (tmp / "hapus.md").unlink()
    df6 = ex.complete(tidf6, evidence="hapus.md (sudah dihapus)")
    check(
        "file deleted after gates pass -> complete REFUSES",
        df6.get("ok") is False,
        json.dumps(df6)[:200],
    )

    # post_llm_call — completion claim + gates FAILING + recent tool
    # evidence -> MUST still retract (the gate is the arbiter).
    rf8 = ex.start_task(
        "klaim-gate-gagal",
        session_id="sess-8",
        request_id="req-hf8",
        evidence_paths=[str(tmp / "tak-ada.md")],
    )
    tf8 = rf8["task_id"]
    store.record_evidence("sess-8", tf8, "terminal", True)  # recent tool
    hooks.post_llm_call(session_id="sess-8", assistant_response="Selesai, tugas beres!")
    kinds8 = [e["kind"] for e in store.ledger_tail(tf8, limit=5)]
    check(
        "claim + gates failing + recent evidence -> receipt_retracted",
        "receipt_retracted" in kinds8,
        str(kinds8),
    )

    # ================= H-A: abandon =================
    # abandon without a reason -> refuses.
    ra1 = ex.start_task("tanpa-alasan", session_id="sess-1", request_id="req-ha1")
    ta1 = ra1["task_id"]
    ab1 = ex.abandon(ta1, reason="")
    check(
        "abandon(reason='') MENOLAK",
        ab1.get("ok") is False and "reason" in ab1.get("error", "").lower(),
        json.dumps(ab1)[:250],
    )
    check("task tetap active", store.get_task(ta1)["status"] == "active")

    # abandon ganda -> kedua menolak.
    ab2a = ex.abandon(ta1, reason="buntu, butuh data")
    ab2b = ex.abandon(ta1, reason="buntu lagi")
    check(
        "first abandon OK, second REFUSES",
        ab2a.get("ok") is True
        and ab2b.get("ok") is False
        and "already abandoned" in ab2b.get("error", ""),
        json.dumps(ab2b)[:200],
    )

    # partial results RECORDED after abandon (checkpoint+ledger).
    ra3 = ex.start_task(
        "parsial",
        session_id="sess-1",
        request_id="req-ha3",
        phases=["satu", "dua", "tiga"],
    )
    ta3 = ra3["task_id"]
    ex.checkpoint(
        ta3, phase="satu", note="langkah 1 selesai", evidence=str(tmp / "bukti.md")
    )
    ex.checkpoint(
        ta3, phase="dua", note="langkah 2 separuh", evidence="catatan sementara"
    )
    ex.abandon(ta3, reason="langkah 3 butuh akses yang tak ada")
    st3 = ex.status(task_id=ta3)
    ph3 = [p for p in st3.get("phases", []) if p["status"] == "done"]
    kinds3 = [e["kind"] for e in st3.get("ledger_tail", [])]
    check(
        "partial results recorded after abandon (2 checkpoints, "
        "phases done, abandon ledger)",
        st3["task"]["status"] == "abandoned"
        and st3["task"]["terminal_state"] == "partial_execution"
        and len(ph3) == 2
        and "abandon" in kinds3,
        json.dumps({k: st3["task"][k] for k in ("status", "terminal_state")})
        + f" phases_done={len(ph3)} kinds={kinds3}",
    )

    # cross-session abandon via a TOOL without session_id -> must be
    # refused (not treated as the local operator).
    ra4 = ex.start_task(
        "lintas-sesi-tanpa-session", session_id="sess-A", request_id="req-ha4"
    )
    ta4 = ra4["task_id"]
    ab4 = json.loads(
        handlers["mayo_task_abandon"]({"task_id": ta4, "reason": "hapus saja"})
    )  # no session_id
    check(
        "tool abandon without session_id for another session's task REFUSES",
        ab4.get("ok") is False,
        json.dumps(ab4)[:250],
    )
    check("task tetap active", store.get_task(ta4)["status"] == "active")
    ab4b = json.loads(
        handlers["mayo_task_abandon"](
            {"task_id": ta4, "reason": "user setuju", "confirm_other_session": True}
        )
    )
    check(
        "...with confirm_other_session=true WITHOUT a token REFUSES (0.1.6)",
        ab4b.get("ok") is False and "token" in ab4b.get("error", "").lower(),
        json.dumps(ab4b)[:250],
    )
    _tok_a4, _ = _tokens_m.mint_for_task(store, ta4)
    ab4c = json.loads(
        handlers["mayo_task_abandon"](
            {
                "task_id": ta4,
                "reason": "user setuju",
                "confirm_other_session": True,
                "confirm_token": _tok_a4,
            }
        )
    )
    check(
        "...with confirm_other_session=true + token PASSES",
        ab4c.get("ok") is True,
        json.dumps(ab4c)[:200],
    )

    # gate=user-stop -> controlled_stop (bukan partial_execution).
    ra5 = ex.start_task("user-stop", session_id="sess-1", request_id="req-ha5")
    ab5 = ex.abandon(ra5["task_id"], reason="user minta berhenti", gate="user-stop")
    check(
        "abandon gate=user-stop -> controlled_stop",
        ab5.get("ok") is True and ab5.get("terminal_state") == "controlled_stop",
        json.dumps(ab5)[:200],
    )

    # abandon task tak dikenal -> menolak.
    ab6 = ex.abandon("t-tidakada1234", reason="x")
    check(
        "abandon task tak dikenal MENOLAK",
        ab6.get("ok") is False and "unknown task" in ab6.get("error", ""),
    )

    # ================= H-W: watchdog =================
    # zombie — active task without evidence > deadman -> hard+blocked.
    rw1 = ex.start_task("zombie", session_id="sess-1", request_id="req-hw1")
    tw1 = rw1["task_id"]
    old_ts = time.time() - 3600
    store.conn.execute(
        "UPDATE tasks SET last_evidence_at=?, created_at=? WHERE id=?",
        (old_ts, old_ts, tw1),
    )
    store.conn.commit()
    rep1 = wd.evaluate(task_id=tw1)
    e1 = rep1["tasks"][0]
    check(
        "zombie -> deadman_tripped + hard + blocked",
        e1.get("deadman_tripped") is True
        and e1.get("escalation") == "hard"
        and store.get_task(tw1)["status"] == "blocked",
        json.dumps(e1)[:300],
    )
    kinds_w1 = [e["kind"] for e in store.ledger_tail(tw1, limit=5)]
    check(
        "deadman_tripped + escalation_hard recorded in the ledger",
        "deadman_tripped" in kinds_w1 and "escalation_hard" in kinds_w1,
        str(kinds_w1),
    )

    # un-acked handoff past its TTL -> watchdog flags it.
    rw2 = ex.start_task("handoff-ttl", session_id="sess-1", request_id="req-hw2")
    tw2 = rw2["task_id"]
    h2 = ex.handoff(tw2, "mayo-memory", "riset selesai, draf menunggu")
    store.conn.execute(
        "UPDATE handoffs SET created_at=? WHERE id=?",
        (time.time() - 3600, h2["handoff_id"]),
    )
    store.conn.commit()
    rep2 = wd.evaluate(task_id=tw2)
    acts2 = " ".join(rep2["tasks"][0].get("actions", []))
    check(
        "handoff unacked > TTL ditandai watchdog",
        "unacked" in acts2 and "Unknown State" in acts2,
        acts2[:200],
    )
    kinds_w2 = [e["kind"] for e in store.ledger_tail(tw2, limit=5)]
    check(
        "handoff_unacked tercatat di ledger",
        "handoff_unacked" in kinds_w2,
        str(kinds_w2),
    )

    # a BLOCKED task is still swept by the watchdog (sweep without task_id).
    rw3 = ex.start_task("blocked-disapu", session_id="sess-1", request_id="req-hw3")
    tw3 = rw3["task_id"]
    h3 = ex.handoff(tw3, "mayo-memory", "menunggu ack")
    store.conn.execute(
        "UPDATE handoffs SET created_at=? WHERE id=?",
        (time.time() - 3600, h3["handoff_id"]),
    )
    store.conn.execute(
        "UPDATE tasks SET status='blocked', escalation='hard', stale_count=4"
        " WHERE id=?",
        (tw3,),
    )
    store.conn.commit()
    rep3 = wd.evaluate()  # sweep semua
    ids3 = [t["task_id"] for t in rep3["tasks"]]
    check("sweep watchdog mencakup task blocked", tw3 in ids3, f"swept={ids3}")
    kinds_w3 = [e["kind"] for e in store.ledger_tail(tw3, limit=5)]
    check(
        "handoff_unacked task blocked tercatat",
        "handoff_unacked" in kinds_w3,
        str(kinds_w3),
    )

    # retry budget — 2 failures do not trip yet; success resets the counter.
    rw4 = ex.start_task("retry-budget", session_id="sess-1", request_id="req-hw4")
    tw4 = rw4["task_id"]
    args4 = {"command": "curl http://contoh.invalid/x"}
    t_a = wd.note_tool_result(tw4, "terminal", args4, ok=False)
    t_b = wd.note_tool_result(tw4, "terminal", args4, ok=False)
    check(
        "2 identical failures do not trip the breaker yet",
        t_a is False
        and t_b is False
        and wd.breaker_blocks(tw4, "terminal", args4) is False,
    )
    wd.note_tool_result(tw4, "terminal", args4, ok=True)  # sukses -> reset
    check(
        "1 success resets that tool's failure counter",
        store.breaker_state(
            tw4, "terminal", _watchdog_m.args_signature("terminal", args4)
        )["failures"]
        == 0,
    )
    for _ in range(3):
        tripped = wd.note_tool_result(tw4, "terminal", args4, ok=False)
    check(
        "3 identical failures after reset -> trips again",
        tripped is True and wd.breaker_blocks(tw4, "terminal", args4) is True,
    )

    # watchdog with no tasks -> empty report, no crash.
    store_empty = Store(db_path=str(tmp / "empty.db"))
    wd_empty = Watchdog(settings, store=store_empty)
    rep6 = wd_empty.evaluate()
    check(
        "watchdog on an empty store -> tasks=[] without crashing",
        rep6.get("tasks") == [],
    )

    # ================= H-C: bersamaan / handoff / dependensi =================
    # two tasks in one session — active = newest; an explicit
    # checkpoint to the old task still records on that task.
    rc1a = ex.start_task(
        "task-pertama",
        session_id="sess-C",
        request_id="req-hc1a",
        phases=["a1", "a2"],
    )
    rc1b = ex.start_task(
        "task-kedua", session_id="sess-C", request_id="req-hc1b", phases=["b1"]
    )
    tc1a, tc1b = rc1a["task_id"], rc1b["task_id"]
    act = store.active_task_for_session("sess-C")
    c1 = ex.checkpoint(tc1a, phase="a1", note="kerja task pertama", evidence="bukti-a1")
    st_a = ex.status(task_id=tc1a)
    check(
        "two tasks one session — active=newest, old-task checkpoint still recorded",
        act["id"] == tc1b
        and c1.get("ok") is True
        and st_a["phases"][0]["status"] == "done",
        f"active={act['id'][:14]} vs a={tc1a[:14]} b={tc1b[:14]}",
    )

    # handoff_ack moves ownership to the receiving session.
    rc2 = ex.start_task("handoff-milik", session_id="sess-P", request_id="req-hc2")
    tc2 = rc2["task_id"]
    h2x = ex.handoff(tc2, "mayo-memory", "separuh jalan, lanjutkan")
    ack2 = json.loads(
        handlers["mayo_task_handoff_ack"](
            {"handoff_id": h2x["handoff_id"], "note": "diterima"}, session_id="sess-Q"
        )
    )
    owner2 = store.get_task(tc2)["session_id"]
    check(
        "handoff_ack memindahkan task ke sesi penerima",
        ack2.get("ok") is True and owner2 == "sess-Q",
        f"ack={json.dumps(ack2)[:120]} owner={owner2}",
    )
    ab_c2 = ex.abandon(tc2, reason="penerima membatalkan", caller_session_id="sess-Q")
    check(
        "receiving session can abandon without confirm",
        ab_c2.get("ok") is True,
        json.dumps(ab_c2)[:200],
    )
    rc2b = ex.start_task("handoff-milik-2", session_id="sess-P", request_id="req-hc2b")
    tc2b = rc2b["task_id"]
    h2y = ex.handoff(tc2b, "mayo-memory", "separuh jalan")
    json.loads(
        handlers["mayo_task_handoff_ack"](
            {"handoff_id": h2y["handoff_id"]}, session_id="sess-Q"
        )
    )
    ab_old = ex.abandon(tc2b, reason="sesi lama mencoba", caller_session_id="sess-P")
    check(
        "old session after handoff REFUSED abandon without confirm",
        ab_old.get("ok") is False,
        json.dumps(ab_old)[:200],
    )

    # handoff_ack without a session (local operator) -> ack ok, ownership stays.
    rc3 = ex.start_task("handoff-lokal", session_id="sess-P", request_id="req-hc3")
    tc3 = rc3["task_id"]
    h3x = ex.handoff(tc3, "mayo-memory", "x")
    ack3 = ex.handoff_ack(h3x["handoff_id"], note="ack lokal")
    check(
        "local ack OK, ownership unchanged",
        ack3.get("ok") is True and store.get_task(tc3)["session_id"] == "sess-P",
    )

    # dependensi — task B memakai file output task A sebagai evidence.
    (tmp / "out-a.md").write_text(
        "Laporan akhir task A untuk dependensi C5: sudah lengkap dan diverifikasi.\n"
    )
    ra5 = ex.start_task(
        "task-A",
        session_id="sess-1",
        request_id="req-hc5a",
        evidence_paths=[str(tmp / "out-a.md")],
    )
    assert ex.complete(ra5["task_id"], evidence="out-a.md").get("ok") is True
    # Pause > the evidence freshness tolerance (2s) — file A must be
    # "older" for task B.
    time.sleep(3)
    rb5 = ex.start_task(
        "task-B tergantung A",
        session_id="sess-1",
        request_id="req-hc5b",
        evidence_paths=[str(tmp / "out-a.md")],
    )
    db5 = ex.complete(rb5["task_id"], evidence="out-a.md (dari A)")
    check(
        "task B must not claim task A's file as its evidence",
        db5.get("ok") is False,
        json.dumps(db5)[:200],
    )
    (tmp / "out-b.md").write_text(
        "Ringkasan task B dari out-a, ditulis sendiri dan cukup panjang.\n"
    )
    rb5b = ex.start_task(
        "task-B file sendiri",
        session_id="sess-1",
        request_id="req-hc5c",
        evidence_paths=[str(tmp / "out-b.md")],
    )
    db5b = ex.complete(rb5b["task_id"], evidence="out-b.md dibuat B")
    check(
        "task B with its own produced file PASSES",
        db5b.get("ok") is True,
        json.dumps(db5b)[:200],
    )

    # cross-session request_id dedup -> resume the same task.
    rc6 = ex.start_task(
        "dedup-lintas-sesi", session_id="sess-M", request_id="req-hc6", phases=["x"]
    )
    rc6b = ex.start_task("dedup-lintas-sesi", session_id="sess-N", request_id="req-hc6")
    check(
        "same request_id from another session -> resume, not a duplicate",
        rc6b.get("dedup") is True and rc6b["task_id"] == rc6["task_id"],
    )

    # mayo_gates_check on a task whose GATES.md was changed (CHECK
    # weakened to true, evidence file present + fresh) MUST refuse
    # with a reason — it previously reported PASS while
    tid12, gp12 = _start_evidence(ex, tmp, "gates-check-tamper", "req-hg12")
    Path(gp12).write_text(Path(gp12).read_text().replace("test -s", "true # test -s"))
    gc12 = json.loads(handlers["mayo_gates_check"]({"task_id": tid12}))
    check(
        "mayo_gates_check REFUSES a changed GATES.md",
        gc12.get("all_passed") is False
        and any(
            "integrity failed since task start" in (r.get("reason") or "")
            for r in gc12.get("results", [])
        ),
        json.dumps(gc12)[:300],
    )
    ev12, res12, _ = _gates_m.evaluate_task_gates(
        store.get_task(tid12), store.checkpoint_evidence_count(tid12)
    )
    check(
        "evaluate_task_gates langsung juga menolak (segel integritas)",
        ev12 is False and any(r.get("name") == "gates integrity" for r in res12),
    )

    # gates_check.py WITHOUT --gates-hash on a tampered task: it
    # derives the seal itself when the task row is readable.
    tid13, gp13 = _start_evidence(ex, tmp, "cli-tamper", "req-hg13", fname="g13.md")
    Path(gp13).write_text(Path(gp13).read_text().replace("test -s", "true # test -s"))
    proc13 = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            gp13,
            "--task-id",
            tid13,
            "--db",
            str(tmp / "test.db"),
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py without --gates-hash + changed gate -> exit 1",
        proc13.returncode == 1 and "gates integrity" in proc13.stdout,
        f"exit={proc13.returncode} out={proc13.stdout[-300:]}",
    )

    # ================= H-L: long task + resume ====================
    # 12 fase, semua checkpoint, complete.
    phases12 = [f"langkah-{i:02d}" for i in range(1, 13)]
    rl1 = ex.start_task(
        "rencana kebun hidroponik 12 langkah",
        session_id="sess-L",
        request_id="req-hl1",
        phases=phases12,
    )
    tl1 = rl1["task_id"]
    for i, ph in enumerate(phases12, 1):
        (tmp / f"kebun-{i:02d}.md").write_text(
            f"Hasil {ph}: dicatat lengkap dengan bukti dan verifikasi selama task.\n"
        )
        c = ex.checkpoint(
            tl1, phase=ph, note=f"selesai {ph}", evidence=str(tmp / f"kebun-{i:02d}.md")
        )
        assert c.get("ok") is True, c
    st_l1 = ex.status(task_id=tl1)
    done_ph = [p for p in st_l1["phases"] if p["status"] == "done"]
    check("12 fase tercatat semua done", len(done_ph) == 12, f"done={len(done_ph)}")
    (tmp / "kebun-ringkasan.md").write_text(
        "Ringkasan 12 langkah kebun hidroponik, semua sudah diverifikasi.\n"
    )
    ex.start_task(
        "kebun selesai",
        session_id="sess-L",
        request_id="req-hl1b",
        evidence_paths=[str(tmp / "kebun-ringkasan.md")],
    )
    # complete task 12-fase butuh gate: task itu gate default -> checkpoint ada.
    dl1 = ex.complete(tl1, evidence="12 checkpoint + 12 file kebun-*.md")
    check(
        "12-phase task complete after all checkpoints",
        dl1.get("ok") is True and dl1.get("terminal_state") == "verified_completion",
        json.dumps(dl1)[:200],
    )

    # cross-session resume — status + checkpoint from another session.
    # DELIBERATE BEHAVIOUR CHANGE.
    # Before: a new session could status + checkpoint an old task.
    # Now: status (read-only) still allowed, checkpointing another
    # session's task REFUSED without an operator token; with a valid
    # token, the checkpoint runs AND
    rl2 = ex.start_task(
        "jadwal lari tes",
        session_id="sess-L2a",
        request_id="req-hl2",
        phases=["riset", "jadwal"],
    )
    tl2 = rl2["task_id"]
    ex.checkpoint(tl2, phase="riset", note="riset selesai", evidence="catatan riset")
    st_new = ex.status(task_id=tl2, session_id="sess-L2b")
    c_cross = ex.checkpoint(
        tl2,
        phase="jadwal",
        note="jadwal disusun sesi baru",
        evidence="jadwal-lari.md",
        caller_session_id="sess-L2b",
    )
    check(
        "new session can still STATUS an old task (read-only)",
        st_new["task"]["id"] == tl2,
    )
    check(
        "new session canNOT checkpoint an old task without a token (C8)",
        c_cross.get("ok") is False and "another session" in c_cross.get("error", ""),
        json.dumps(c_cross)[:200],
    )
    check(
        "penolakan checkpoint tercatat (ownership_refused)",
        any(r["kind"] == "ownership_refused" for r in store.ledger_tail(tl2, limit=5)),
    )
    _tok_l2, _ = _tokens_m.mint_for_task(store, tl2)
    c_tok = ex.checkpoint(
        tl2,
        phase="jadwal",
        note="jadwal disusun sesi baru",
        evidence="jadwal-lari.md",
        caller_session_id="sess-L2b",
        confirm_other_session=True,
        confirm_token=_tok_l2,
    )
    check(
        "other-session checkpoint OK with a token + ownership moves",
        c_tok.get("ok") is True and store.get_task(tl2)["session_id"] == "sess-L2b",
        json.dumps(c_tok)[:200],
    )
    check(
        "transfer tercatat (ownership_transferred)",
        any(
            r["kind"] == "ownership_transferred"
            for r in store.ledger_tail(tl2, limit=5)
        ),
    )

    # resume injection (pre_llm_call); tl2 now belongs to the new
    # session (transfer above).
    # the Resuming injection is checked from the current owner session.
    inj_resume = hooks.pre_llm_call(
        session_id="sess-L2b", user_message="lanjutkan", is_first_turn=True
    )
    check(
        "pre_llm_call sesi pemilik -> injeksi Resuming task",
        inj_resume is not None and "Resuming task" in inj_resume.get("context", ""),
        str(inj_resume)[:160],
    )
    inj_sleep = hooks.pre_llm_call(
        session_id="sess-BARU", user_message="halo", is_first_turn=True
    )
    check(
        "pre_llm_call new session does NOT offer another session's task "
        "(C8 — Stored sleep removed; formerly a Stored sleep injection)",
        inj_sleep is None or "Stored sleep" not in inj_sleep.get("context", ""),
        str(inj_sleep)[:200],
    )

    # persistence — a new store over the same DB reads the task whole.
    store2 = Store(db_path=str(tmp / "test.db"))
    t_re = store2.get_task(tl1)
    ph_re = store2.get_phases(tl1)
    ok_v, n_v, bad_v = store2.ledger_verify()
    check(
        "task + 12 phases + ledger intact after DB reopen",
        t_re is not None
        and t_re["status"] == "done"
        and len(ph_re) == 12
        and ok_v is True,
        f"status={t_re['status'] if t_re else None} phases={len(ph_re)} "
        f"ledger_ok={ok_v} n={n_v}",
    )
    store2.close()

    # ledger hash chain intact after all scenarios above.
    ok, n, bad = store.ledger_verify()
    check(f"ledger hash chain intact ({n} entries)", ok is True and bad is None)

    # ================= cross-session objective dedup =================
    # identical objective, new session, no explicit request_id ->
    # the same active task (live lesson). Amendment: cross-session
    # objective dedup no longer resumes as-is (evidence: the
    # predecessor id was injected by autostart into the new session,
    # then the gate refused its checkpoint). The other session now
    # ADOPTS the task (ownership moves first). The pins below are
    # updated to the new behaviour; the rest is unchanged.
    rl6 = ex.start_task(
        "panduan merakit rak buku tes", session_id="sess-L6a", request_id="req-hl6"
    )
    tl6 = rl6["task_id"]
    rl6b = ex.start_task("panduan merakit rak buku tes", session_id="sess-L6b")
    check(
        "same objective from another session (no request_id)"
        " -> adoption of the old task, ownership moves",
        rl6b.get("dedup") is True
        and rl6b.get("adopted") is True
        and rl6b["task_id"] == tl6
        and store.get_task(rl6b["task_id"])["session_id"] == "sess-L6b",
        json.dumps(rl6b)[:200],
    )
    # capitalisation/space differences still count as the same
    # objective (adoption, not a foreign resume).
    rl6c = ex.start_task("  Panduan Merakit Rak Buku Tes ", session_id="sess-L6c")
    check(
        "same objective, different caps/spaces, other session "
        "-> adoption of the same task",
        rl6c.get("dedup") is True
        and rl6c.get("adopted") is True
        and rl6c["task_id"] == tl6
        and rl6c["task_id"] == rl6b["task_id"]
        and store.get_task(rl6c["task_id"])["session_id"] == "sess-L6c",
    )
    # a different explicit request_id -> a new task (the escape hatch
    # when two tasks with the same objective are truly needed).
    rl7 = ex.start_task(
        "panduan merakit rak buku tes",
        session_id="sess-L6d",
        request_id="req-hl6-kedua",
    )
    check(
        "request_id eksplisit berbeda -> task BARU diizinkan",
        rl7.get("dedup") is not True and rl7["task_id"] != tl6,
        json.dumps(rl7)[:200],
    )
    # a different objective -> a new task.
    rl8 = ex.start_task("panduan merakit lemari tes", session_id="sess-L6e")
    check(
        "objective berbeda -> task baru",
        rl8.get("dedup") is not True and rl8["task_id"] != tl6,
    )
    # a terminal task (done/abandoned) with the same objective is NOT
    # resumed — start fresh.
    ex.abandon(tl6, reason="selesai diuji")
    ex.abandon(rl7["task_id"], reason="selesai diuji")
    rl6d = ex.start_task("panduan merakit rak buku tes", session_id="sess-L6f")
    check(
        "same objective but the old task terminal -> new task",
        rl6d.get("dedup") is not True
        and rl6d["task_id"] != tl6
        and rl6d["task_id"] != rl7["task_id"],
    )
    # perintah gate goal machine memuat --task-id + --db.
    _cmd = ex._goal_gate_cmd("/x/GATES.md", "abc123", "t-contoh1234")
    check(
        "gate command memuat --gates-hash + --task-id + --db",
        "--gates-hash abc123" in _cmd
        and "--task-id t-contoh1234" in _cmd
        and "--db " in _cmd
        and "gates_check.py" in _cmd,
        _cmd[:200],
    )

    store.close()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
