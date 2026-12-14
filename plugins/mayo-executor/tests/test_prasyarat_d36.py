"""Module-toggle tests for mayo-executor.

Run: python3 tests/test_prasyarat_d36.py
Uses a temp dir for the SQLite DB and GATES.md files. No Hermes needed.
All scenarios use fresh topics (futsal, garage
renovation, bakery comparison, chess club, photography course) that do
not reuse any held-out or earlier-round facts (piano, betta fish,
coffee shops, books, running route, new house, kitchen).

Coverage:
  - runaway loop-break: identical blocked calls trip session-wide
        (no task needed); blocks are not evidence; legitimate retries
        untouched.
  - engagement on vague prompts: auto-start deterministically
        starts a task on a vague instruction; memory writes / corrections
        / pure questions / small talk never fire.
  - grant stall: blocked ask-tier calls recorded as grant requests
        (once per distinct call); 'do not wait silently' injection;
        mayo_grant_request tool.
  - date grounding: absolute-date detection; pre_verify CONTINUEs once
        on a dateless date-relevant answer; post_llm_call audits it.
  - file-laundering: canonical content hash — prose "X" and file
        "X\\n" hash the same, so catches the copy at complete.
  - semantic evidence scoring: aspect checklist auto-derived
        from the objective ('— harga, rasa, jarak —') as a sealed
        'evidence covers:' gate; price-only evidence refused.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_d36"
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
_evidence_m = _load("evidence_content")
_semantics_m = _load("evidence_semantics")
_gates_m = _load("gates")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_loopbreak_m = _load("loopbreak")
_autostart_m = _load("autostart")
_dates_m = _load("dates")
_hooks_m = _load("hooks")
_tools_m = _load("tools")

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


def _new_executor(tmp, dbname="test.db", **overrides):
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
            "loopbreak.enabled": True,
            "loopbreak.after_identical_blocks": 3,
            "loopbreak.after_tool_blocks": 10,
            "loopbreak.session_budget": 50,
            "autostart.enabled": True,
            "autostart.min_length": 60,
            "grantstall.enabled": True,
            "d32.enabled": True,
            **overrides,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, wd, hooks, handlers, store, settings


# A faithful copy of the observe ask->block message shape: the
# agent sees this text as the tool result when a call is blocked.
BLOCK_MSG = (
    "BLOCKED by mayo-observe [shell]: terminal is ask-tier and needs a "
    "human grant (tool 'memory'). Manusia: jalankan grant_cli.py grant "
    "--tool memory --hash "
    "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2 "
    "(atau --args dengan argumen persis), lalu minta agen mengulang "
    "panggilan yang sama."
)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-d36-test-"))
    ex, wd, hooks, handlers, store, settings = _new_executor(tmp)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )

    # =================: runaway loop-break =================
    # block detection — what the agent actually sees.
    check(
        "is_blocked_result: observe block text",
        _loopbreak_m.is_blocked_result(BLOCK_MSG),
    )
    check(
        "is_blocked_result: breaker block text",
        _loopbreak_m.is_blocked_result(
            "[mayo-executor] Circuit breaker: the identical call terminal failed 3x"
        ),
    )
    check(
        "is_blocked_result: plain success is NOT a block",
        not _loopbreak_m.is_blocked_result('{"ok": true, "result": "done"}'),
    )
    check(
        "is_blocked_result: JSON error dict mentioning BLOCKED",
        _loopbreak_m.is_blocked_result({"error": "BLOCKED by policy"}),
    )
    check(
        "is_blocked_result: plain tool error is NOT a block",
        not _loopbreak_m.is_blocked_result({"error": "file not found"}),
    )
    check(
        "grant hash extracted from block message",
        _loopbreak_m.extract_grant_hash(BLOCK_MSG)
        == "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
    )

    # replay the shape — NO task at all, the identical
    # `memory` call blocked over and over. After 3 blocks the 4th
    # identical call is refused by pre_tool_call (it never reaches 1,424).
    sess_p1 = "sess-p1-runaway"
    mem_args = {"query": "jadwal futsal minggu depan"}
    for _ in range(3):
        hooks.post_tool_call(
            tool_name="memory",
            args=dict(mem_args),
            result=BLOCK_MSG,
            session_id=sess_p1,
        )
    kinds = [e["kind"] for e in store.ledger_tail("", limit=10)]
    check(
        "loopbreak_tripped ledgered after 3 identical blocks",
        "loopbreak_tripped" in kinds,
        str(kinds),
    )
    blk = hooks.pre_tool_call(
        tool_name="memory", args=dict(mem_args), task_id=sess_p1, session_id=sess_p1
    )
    check(
        "pre_tool_call BLOCKS the 4th identical blocked call",
        bool(blk)
        and blk.get("action") == "block"
        and "LOOP-BREAK" in blk.get("message", ""),
        str(blk)[:160],
    )
    blk2 = hooks.pre_tool_call(
        tool_name="memory",
        args={"query": "jadwal futsal bulan depan"},
        task_id=sess_p1,
        session_id=sess_p1,
    )
    check(
        "a DIFFERENT call is NOT blocked (retry may change args)",
        blk2 is None,
        str(blk2),
    )
    kinds = [e["kind"] for e in store.ledger_tail("", limit=5)]
    check("loopbreak_blocked ledgered", "loopbreak_blocked" in kinds, str(kinds))

    # a success pivots the agent — the same tool works again.
    hooks.post_tool_call(
        tool_name="memory",
        args={"query": "jadwal futsal minggu depan"},
        result='{"ok": true, "result": "Kamis 20.00"}',
        session_id=sess_p1,
    )
    blk3 = hooks.pre_tool_call(
        tool_name="memory", args=dict(mem_args), task_id=sess_p1, session_id=sess_p1
    )
    check(
        "success resets the blocked counters for that tool",
        blk3 is None,
        str(blk3),
    )

    # tool trip — the same tool blocked 10x with DIFFERENT args
    # trips the whole tool for the session (the agent trying variations
    # of a blocked tool is still spiralling).
    sess_p1b = "sess-p1-tooltrip"
    for i in range(10):
        hooks.post_tool_call(
            tool_name="terminal",
            args={"command": f"cat /tmp/futsal-{i}.txt"},
            result=BLOCK_MSG,
            session_id=sess_p1b,
        )
    blk4 = hooks.pre_tool_call(
        tool_name="terminal",
        args={"command": "cat /tmp/futsal-baru.txt"},
        task_id=sess_p1b,
        session_id=sess_p1b,
    )
    check(
        "tool blocked 10x (any args) -> whole tool refused",
        bool(blk4) and blk4.get("action") == "block",
        str(blk4)[:140],
    )

    # session budget — with a small budget (5) the hard-stop
    # injection fires on the next LLM call.
    tmp2 = tmp / "budget"
    tmp2.mkdir()
    _ex2, _wd2, hooks2, _h2, store2, _s2 = _new_executor(
        tmp2, dbname="budget.db", **{"loopbreak.session_budget": 5}
    )
    sess_p1c = "sess-p1-budget"
    for i in range(5):
        hooks2.post_tool_call(
            tool_name="terminal",
            args={"command": f"ls /tmp/x{i}"},
            result=BLOCK_MSG,
            session_id=sess_p1c,
        )
    inj = hooks2.pre_llm_call(
        session_id=sess_p1c, user_message="lanjutkan", is_first_turn=False
    )
    check(
        "session budget exceeded -> LOOP-BREAK stop injected",
        inj is not None and "LOOP-BREAK" in inj.get("context", ""),
        str(inj)[:160] if inj else "None",
    )
    store2.close()

    # a block is NOT evidence — with a task active, 3 identical
    # blocks trip the task breaker too, but the task's evidence_count
    # stays 0 and last_evidence_ts stays 0 (blocks looked like
    # progress before 0.1.8).
    r = ex.start_task(
        "Tugas futsal: cek jadwal bentrok",
        session_id="sess-p1-task",
        request_id="p1-task",
    )
    tid_p1 = r["task_id"]
    targs = {"command": "curl http://example.invalid/futsal"}
    for _ in range(3):
        hooks.post_tool_call(
            tool_name="terminal",
            args=dict(targs),
            result=BLOCK_MSG,
            session_id="sess-p1-task",
        )
    check(
        "task breaker also trips on 3 identical blocks",
        wd.breaker_blocks(tid_p1, "terminal", targs) is True,
    )
    check(
        "blocked calls record NO evidence (evidence_count 0)",
        store.get_task(tid_p1)["evidence_count"] == 0,
        str(store.get_task(tid_p1)["evidence_count"]),
    )
    check(
        "last_evidence_ts untouched by blocks",
        store.last_evidence_ts("sess-p1-task") == 0.0,
        str(store.last_evidence_ts("sess-p1-task")),
    )

    # legitimate retry untouched — a changed-arg retry that
    # succeeds never trips; counting restarts after the success.
    sess_p1d = "sess-p1-retry"
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "cat /tmp/a.txt"},
        result=BLOCK_MSG,
        session_id=sess_p1d,
    )
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "cat /tmp/b.txt"},
        result='{"ok": true}',
        session_id=sess_p1d,
    )
    blk5 = hooks.pre_tool_call(
        tool_name="terminal",
        args={"command": "cat /tmp/a.txt"},
        task_id=sess_p1d,
        session_id=sess_p1d,
    )
    check(
        "changed-arg success resets; old blocked call not tripped",
        blk5 is None,
        str(blk5),
    )

    # =================: engagement / auto-start =================
    futsal = (
        "Tolong beresin jadwal futsal minggu depan — ada dua "
        "pertandingan yang bentrok dan aku belum tahu harus main "
        "di yang mana, jadi cek dulu semuanya baru putuskan."
    )
    garasi = (
        "Siapin daftar belanja buat renovasi garasi — dari cat, "
        "paku, sampai lampu — dan tandai mana yang masih kurang."
    )
    foto = (
        "Aku mau mulai kursus fotografi bulan depan. Siapkan "
        "rencananya, catat targetnya, dan pastikan aku bisa ngecek "
        "progresnya tiap minggu."
    )
    det = _autostart_m.looks_like_vague_task(futsal)
    check("detector fires: futsal (vague, multi-part)", det["fires"], str(det))
    det = _autostart_m.looks_like_vague_task(garasi)
    check("detector fires: garasi (list + 'tandai')", det["fires"], str(det))
    det = _autostart_m.looks_like_vague_task(foto)
    check("detector fires: fotografi (plan + track)", det["fires"], str(det))
    check(
        "detector silent: memory write 'Ingat:'",
        not _autostart_m.looks_like_vague_task(
            "Ingat: jadwal futsalku tiap Kamis jam 20.00."
        )[("fires")],
    )
    check(
        "detector silent: correction 'Ralat:'",
        not _autostart_m.looks_like_vague_task(
            "Ralat: jadwal futsal pindah ke Jumat jam 19.00."
        )[("fires")],
    )
    check(
        "detector silent: pure question",
        not _autostart_m.looks_like_vague_task("berapa harga roti di toko sebelah?")[
            ("fires")
        ],
    )
    check(
        "detector silent: small talk",
        not _autostart_m.looks_like_vague_task("halo")[("fires")],
    )
    check(
        "detector silent: bare 'lanjutkan'",
        not _autostart_m.looks_like_vague_task("lanjutkan")[("fires")],
    )
    check(
        "detector silent: recall question, no action verb",
        not _autostart_m.looks_like_vague_task(
            "Jadwal futsalku kapan dan berapa biayanya?"
        )[("fires")],
    )

    # the hook auto-starts the task deterministically.
    inj = hooks.pre_llm_call(
        session_id="sess-p2-futsal", user_message=futsal, is_first_turn=True
    )
    check(
        "hook AUTO-STARTs on a vague instruction",
        inj is not None
        and "AUTO-START" in inj.get("context", "")
        and "mayo_task_start" in inj.get("context", ""),
        str(inj)[:160] if inj else "None",
    )
    task = store.active_task_for_session("sess-p2-futsal")
    check(
        "auto-started task row exists + active",
        task is not None and task["status"] == "active" and task["objective"] == futsal,
        str(task["id"]) if task else "None",
    )
    if task:
        check(
            "auto-started task has GATES.md",
            Path(task["gates_path"]).is_file(),
            task["gates_path"],
        )
        kinds = [e["kind"] for e in store.ledger_tail(task["id"], limit=5)]
        check("ledger task_start recorded", "task_start" in kinds, str(kinds))
    # Amendment: the same instruction in a new session no longer
    # resumes the old session's task as-is — the new session ADOPTS
    # it (a foreign id must not be presented as its own; evidence
    # (a)). The autostart injection holds the adopted id, now owned
    # by the new session.
    n_before = len([t for t in store.list_tasks(limit=200) if t["objective"] == futsal])
    old_ids = {t["id"] for t in store.list_tasks(limit=200) if t["objective"] == futsal}
    inj2 = hooks.pre_llm_call(
        session_id="sess-p2-futsal-2", user_message=futsal, is_first_turn=True
    )
    n_after = len([t for t in store.list_tasks(limit=200) if t["objective"] == futsal])
    ctx2 = (inj2 or {}).get("context", "")
    new_tasks = [
        t
        for t in store.list_tasks(limit=200)
        if t["objective"] == futsal and t["id"] not in old_ids
    ]
    check(
        "(Phase1) same vague instruction in a new session -> adoption "
        "of the old task, task count does not grow",
        inj2 is not None and n_before == 1 and n_after == 1 and len(new_tasks) == 0,
        f"before={n_before} after={n_after}",
    )
    check(
        "autostart injection holds the adoption id owned by the new session",
        bool(old_ids)
        and all(old in ctx2 for old in old_ids)
        and store.get_task(next(iter(old_ids)))["session_id"] == "sess-p2-futsal-2",
        ctx2[:300],
    )
    # autostart OFF -> no auto-start (falls back to silence for
    # a short vague message that is not 'complex').
    _ex3, _wd3, hooks3, _h3, store3, _s3 = _new_executor(
        tmp / "noauto", dbname="noauto.db", **{"autostart.enabled": False}
    )
    inj3 = hooks3.pre_llm_call(
        session_id="sess-p2-off", user_message=garasi, is_first_turn=True
    )
    check(
        "autostart OFF: no task started, no AUTO-START context",
        (inj3 is None or "AUTO-START" not in inj3.get("context", ""))
        and store3.active_task_for_session("sess-p2-off") is None,
        str(inj3)[:120] if inj3 else "None",
    )
    store3.close()
    # an 'Ingat:' setup turn never creates a task.
    inj4 = hooks.pre_llm_call(
        session_id="sess-p2-ingat",
        user_message="Ingat: jadwal futsalku tiap Kamis jam 20.00.",
        is_first_turn=True,
    )
    check(
        "'Ingat:' turn creates no task",
        store.active_task_for_session("sess-p2-ingat") is None,
        str(inj4)[:120] if inj4 else "None",
    )

    # =================: grant stall =================
    sess_p3 = "sess-p3-grant"
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "ls ~/garasi"},
        result=BLOCK_MSG,
        session_id=sess_p3,
    )
    reqs = store.pending_grant_requests(session_id=sess_p3)
    check(
        "blocked ask-tier call recorded as a grant request",
        len(reqs) == 1 and reqs[0]["tool"] == "terminal",
        str(reqs),
    )
    check(
        "grant hash recorded (operator handle; recomputed from args)",
        reqs
        and reqs[0]["args_hash"]
        == _loopbreak_m.observe_call_hash("terminal", {"command": "ls ~/garasi"}),
        str(reqs[0]["args_hash"]) if reqs else "none",
    )
    kinds = [e["kind"] for e in store.ledger_tail("", limit=5)]
    check("ledger grant_needed recorded", "grant_needed" in kinds, str(kinds))
    # the same blocked call 5x more -> still ONE request row.
    for _ in range(5):
        hooks.post_tool_call(
            tool_name="terminal",
            args={"command": "ls ~/garasi"},
            result=BLOCK_MSG,
            session_id=sess_p3,
        )
    reqs = store.pending_grant_requests(session_id=sess_p3)
    check(
        "repeat identical blocks do NOT flood grant_requests",
        len(reqs) == 1,
        f"rows={len(reqs)}",
    )
    # the next LLM call is told not to wait silently.
    inj = hooks.pre_llm_call(
        session_id=sess_p3, user_message="lanjutkan", is_first_turn=False
    )
    check(
        "GRANT-STALL injection ('do NOT wait silently')",
        inj is not None
        and "GRANT-STALL" in inj.get("context", "")
        and "do NOT wait silently" in inj.get("context", ""),
        str(inj)[:200] if inj else "None",
    )
    # the mayo_grant_request tool records + tells the agent to
    # continue with other work.: the agent passes the blocked
    # call's args (hash computed server-side); args_hash is no longer
    # a parameter.
    out = json.loads(
        handlers["mayo_grant_request"](
            {
                "tool": "terminal",
                "args": {"command": "ls ~/garasi"},
                "note": "mau baca isi garasi; sementara kerjakan daftar belanja dulu",
            },
            session_id=sess_p3,
        )
    )
    check(
        "mayo_grant_request ok + 'Do NOT wait'",
        out.get("ok") and "Do NOT wait" in out.get("note", ""),
        str(out)[:200],
    )
    reqs = store.pending_grant_requests(session_id=sess_p3)
    check(
        "explicit identical request de-duplicates into auto row (0.1.29)",
        len(reqs) == 1,
        f"rows={len(reqs)}",
    )
    kinds = [e["kind"] for e in store.ledger_tail("", limit=5)]
    check("ledger grant_requested recorded", "grant_requested" in kinds, str(kinds))
    # grantstall OFF -> no grant_requests row (loopbreak still counts).
    _ex4, _wd4, hooks4, _h4, store4, _s4 = _new_executor(
        tmp / "nogrant", dbname="nogrant.db", **{"grantstall.enabled": False}
    )
    hooks4.post_tool_call(
        tool_name="terminal",
        args={"command": "ls ~/garasi"},
        result=BLOCK_MSG,
        session_id="sess-p3-off",
    )
    check(
        "grantstall OFF: no grant request recorded",
        store4.pending_grant_requests(session_id="sess-p3-off") == [],
        str(store4.pending_grant_requests(session_id="sess-p3-off")),
    )
    store4.close()

    # =================: date grounding dates =================
    check(
        "contains_date: '3 Desember 2026'",
        _dates_m.contains_date("Jadwalnya 3 Desember 2026 jam 20.00."),
    )
    check(
        "contains_date: ISO '2026-12-03'",
        _dates_m.contains_date("catatan 2026-12-03"),
    )
    check(
        "contains_date: slash '03/12/2026'",
        _dates_m.contains_date("catatan 03/12/2026"),
    )
    check(
        "contains_date: month-year 'Desember 2026'",
        _dates_m.contains_date("mulai Desember 2026"),
    )
    check(
        "'kemarin' alone is NOT a date",
        not _dates_m.contains_date("kemarin kita bahas jadwal futsal"),
    )
    check(
        "'Kamis jam 19.00' alone is NOT a date",
        not _dates_m.contains_date("Lesnya Kamis jam 19.00."),
    )
    check(
        "'besok' alone is NOT a date",
        not _dates_m.contains_date("besok aku main futsal"),
    )
    chk = _dates_m.d32_check("", "Jadwal futsal pindah ke Kamis jam 20.00.")
    check(
        "d32_check: dateless date-relevant answer -> missing",
        chk["needs_date"] and chk["missing"],
        str(chk),
    )
    chk = _dates_m.d32_check(
        "", "Jadwal futsal pindah ke Kamis, 3 Desember 2026 jam 20.00."
    )
    check(
        "d32_check: dated answer -> not missing",
        chk["needs_date"] and not chk["missing"],
        str(chk),
    )
    chk = _dates_m.d32_check("", "Selesai, semua sudah disimpan.")
    check(
        "d32_check: non-date answer -> not needed",
        not chk["needs_date"] and not chk["missing"],
        str(chk),
    )
    # Objective phase names must not trigger it (regression).
    chk = _dates_m.d32_check(
        "Latihan catur: jadwal-latihan",
        "chord-dasar selesai, sisanya belum. Status: aktif.",
    )
    check(
        "d32_check: phase name 'jadwal-latihan' in objective "
        "does NOT trigger (response has no dated fact)",
        not chk["missing"],
        str(chk),
    )
    line, _dt = _dates_m.today_wib()
    check(
        "today_wib: Indonesian weekday + month + year",
        any(m in line for m in ("Desember", "Januari", "Februari", "November"))
        and "2026" in line,
        line,
    )
    # pre_verify CONTINUEs once on a dateless date-relevant answer.
    v = hooks.pre_verify(
        session_id="sess-p4",
        final_response="Jadwal futsal pindah ke Kamis jam 20.00.",
        attempt=0,
    )
    check(
        "pre_verify CONTINUEs a dateless date-relevant answer",
        bool(v) and v.get("action") == "continue" and "NO date" in v.get("message", ""),
        str(v)[:160] if v else "None",
    )
    v2 = hooks.pre_verify(
        session_id="sess-p4",
        final_response="Jadwal futsal pindah ke Kamis jam 20.00.",
        attempt=1,
    )
    check("pre_verify one-shot: attempt=1 lets it pass", v2 is None, str(v2))
    kinds = [e["kind"] for e in store.ledger_tail("", limit=5)]
    check(
        "ledger d32_missing_date recorded",
        "d32_missing_date" in kinds,
        str(kinds),
    )
    v = hooks.pre_verify(
        session_id="sess-p4",
        final_response="Jadwal futsal pindah ke Kamis, 3 Desember 2026 jam 20.00.",
        attempt=0,
    )
    check("pre_verify silent on a dated answer", v is None, str(v))
    v = hooks.pre_verify(
        session_id="sess-p4", final_response="Selesai, semua sudah disimpan.", attempt=0
    )
    # "Selesai, semua sudah disimpan" without task/evidence is now
    # caught by the receipt gate — no longer silent.
    check(
        "pre_verify catches artifact claim without task/evidence",
        bool(v) and v.get("action") == "continue",
        str(v),
    )
    # post_llm_call audits the same condition.
    hooks.post_llm_call(
        session_id="sess-p4",
        assistant_response="Jadwal futsal pindah ke Kamis jam 20.00.",
    )
    kinds = [e["kind"] for e in store.ledger_tail("", limit=5)]
    check(
        "post_llm_call audits d32_missing_date",
        "d32_missing_date" in kinds,
        str(kinds),
    )

    # =================: file-laundering =================
    prose = "Harga roti 25 ribu, rasa manis legit, jarak 500 meter dari rumah."
    f_launder = tmp / "launder.md"
    f_launder.write_bytes((prose + "\n").encode("utf-8"))
    f_crlf = tmp / "launder-crlf.md"
    f_crlf.write_bytes((prose.replace(" ", "  ") + "\r\n\r\n").encode("utf-8"))
    h_prose = _evidence_m.evidence_sha256(prose)
    h_file = _evidence_m.evidence_sha256(str(f_launder))
    h_crlf = _evidence_m.evidence_sha256(str(f_crlf))
    check(
        "prose hash == file hash (same prose + trailing newline)",
        h_prose == h_file and h_prose != "",
        f"{h_prose[:12]} vs {h_file[:12]}",
    )
    check(
        "CRLF + extra spaces + blank lines hash the same",
        h_prose == h_crlf,
        f"{h_prose[:12]} vs {h_crlf[:12]}",
    )
    check(
        "different prose hashes differently",
        h_prose
        != _evidence_m.evidence_sha256(
            "Harga roti 30 ribu, rasa asin, jarak 2 kilometer."
        ),
        "collision?!",
    )
    raw = _evidence_m.file_sha256(str(f_launder))
    canon = _evidence_m.canonical_file_sha256(str(f_launder))
    check(
        "canonical hash differs from raw byte hash (by design)",
        raw != canon,
        f"raw={raw[:12]} canon={canon[:12]}",
    )
    f_bin = tmp / "launder.bin"
    f_bin.write_bytes(b"\x00\x01\x02binary\x00data")
    check(
        "binary file: canonical hash == raw hash (no text folding)",
        _evidence_m.canonical_file_sha256(str(f_bin))
        == _evidence_m.file_sha256(str(f_bin)),
    )
    # live laundering replay — task A completes with prose;
    # task B writes the SAME prose to a file (+ newline) and completes
    # with the file. must refuse (it passed before 0.1.8).
    r_a = ex.start_task(
        "Perbandingan toko roti A", session_id="sess-p5", request_id="p5-a"
    )
    tid_a = r_a["task_id"]
    ex.checkpoint(tid_a, phase="tulis", note="catatan roti", evidence=prose)
    r = ex.complete(tid_a, evidence=prose)
    check(
        "task A completes with prose evidence (reconciled)",
        r.get("ok") and r.get("terminal_state") == "reconciled_completion",
        str(r),
    )
    f_b = tmp / "roti-b.md"
    r_b = ex.start_task(
        "Perbandingan toko roti B",
        session_id="sess-p5",
        request_id="p5-b",
        evidence_paths=[str(f_b)],
    )
    tid_b = r_b["task_id"]
    f_b.write_text(prose + "\n", encoding="utf-8")
    r = ex.checkpoint(tid_b, phase="tulis", note="catatan roti B", evidence=str(f_b))
    check(
        "task B checkpoint with the laundered file is ok (file "
        "evidence is judged at complete, not checkpoint)",
        r.get("ok"),
        str(r),
    )
    r = ex.complete(tid_b, evidence="gates_check lolos; catatan roti B terverifikasi")
    check(
        "task B complete REFUSED: laundered copy of task A evidence",
        not r.get("ok") and "another task" in str(r.get("error", "")),
        str(r),
    )
    # the scored file's metrics sha is the canonical hash.
    scored = _evidence_m.score_evidence_file(str(f_b))
    check(
        "score_evidence_file metrics sha is canonical",
        scored["metrics"]["sha256"] == canon
        or scored["metrics"]["sha256"] == _evidence_m.canonical_file_sha256(str(f_b)),
        str(scored["metrics"]["sha256"])[:16],
    )

    # =================: semantic evidence scoring =================
    obj_roti = (
        "Siapkan catatan perbandingan dua toko roti langgananku "
        "— harga, rasa, jarak — dan simpan."
    )
    aspects = _semantics_m.parse_aspects(obj_roti)
    check(
        "parse_aspects: em-dash list -> [harga, rasa, jarak]",
        aspects == ["harga", "rasa", "jarak"],
        str(aspects),
    )
    check(
        "parse_aspects: colon list",
        _semantics_m.parse_aspects("Bandingkan dua toko: harga, rasa, jarak.")
        == ["harga", "rasa", "jarak"],
    )
    check(
        "parse_aspects: 'dengan ... dan ...' list",
        _semantics_m.parse_aspects("Catat toko roti dengan harga, rasa, dan jarak.")
        == ["harga", "rasa", "jarak"],
    )
    check(
        "parse_aspects: no list -> []",
        _semantics_m.parse_aspects("Siapkan catatan toko roti.") == [],
    )
    check(
        "parse_aspects: single item -> [] (needs >= 2)",
        _semantics_m.parse_aspects("Catat harga — harga — saja.") == [],
    )
    check(
        "aspect_covered: 'harganya 25 ribu' covers harga",
        _semantics_m.aspect_covered("Harganya 25 ribu per potong.", "harga"),
    )
    check(
        "aspect_covered: synonym 'biaya' covers harga",
        _semantics_m.aspect_covered("Biayanya 25 ribu.", "harga"),
    )
    check(
        "aspect_covered: 'rasanya manis' covers rasa",
        _semantics_m.aspect_covered("Rasanya manis legit.", "rasa"),
    )
    check(
        "aspect_covered: no 'jarak' in price-only text",
        not _semantics_m.aspect_covered("Harganya 25 ribu.", "jarak"),
    )
    f_price = tmp / "roti-harga-saja.md"
    f_price.write_text("Harga roti 25 ribu per potong.\n", encoding="utf-8")
    sc = _semantics_m.score_evidence_file_semantics(
        str(f_price), ["harga", "rasa", "jarak"]
    )
    check(
        "price-only file: missing rasa + jarak",
        not sc["ok"]
        and sc["missing"] == ["rasa", "jarak"]
        and sc["covered"] == ["harga"],
        str(sc),
    )
    f_full = tmp / "roti-lengkap.md"
    f_full.write_text(
        "Harga roti 25 ribu. Rasanya manis legit. Jarak 500 meter dari rumah.\n",
        encoding="utf-8",
    )
    sc = _semantics_m.score_evidence_file_semantics(
        str(f_full), ["harga", "rasa", "jarak"]
    )
    check(
        "complete file: all aspects covered",
        sc["ok"] and sc["missing"] == [],
        str(sc),
    )
    # gates_check.py --covers as a shell gate.
    proc = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            "--covers",
            str(f_price),
            "--aspects",
            "harga,rasa,jarak",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    check(
        "gates_check --covers price-only -> exit 1 + names missing",
        proc.returncode == 1 and "rasa" in proc.stdout and "jarak" in proc.stdout,
        proc.stdout[:200],
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            "--covers",
            str(f_full),
            "--aspects",
            "harga,rasa,jarak",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    check(
        "gates_check --covers complete file -> exit 0",
        proc.returncode == 0,
        proc.stdout[:200],
    )
    # start_task auto-adds the covers gate.
    r = ex.start_task(
        obj_roti,
        session_id="sess-p6",
        request_id="p6-auto",
        evidence_paths=[str(f_price)],
    )
    gates = r.get("gates") or []
    check(
        "start_task adds an 'evidence covers:' gate",
        any((g.get("name") or "").startswith("evidence covers:") for g in gates),
        str([g.get("name") for g in gates]),
    )
    r2 = ex.start_task(
        "Siapkan catatan toko roti.",
        session_id="sess-p6",
        request_id="p6-noaspect",
        evidence_paths=[str(f_price)],
    )
    check(
        "no aspect list -> no covers gate",
        not any(
            (g.get("name") or "").startswith("evidence covers:")
            for g in (r2.get("gates") or [])
        ),
        str([g.get("name") for g in (r2.get("gates") or [])]),
    )
    # end-to-end — complete refuses price-only evidence,
    # accepts it once the file covers every aspect.
    tid_p6 = r["task_id"]
    ex.checkpoint(
        tid_p6, phase="tulis", note="catatan harga saja", evidence=str(f_price)
    )
    r = ex.complete(tid_p6, evidence="gates_check lolos; catatan roti terverifikasi")
    check(
        "complete REFUSED: price-only evidence (V5)",
        not r.get("ok")
        and "rasa" in str(r.get("error", ""))
        and "jarak" in str(r.get("error", "")),
        str(r),
    )
    f_price.write_text(
        "Harga roti 25 ribu. Rasanya manis legit. Jarak 500 meter dari rumah.\n",
        encoding="utf-8",
    )
    ex.checkpoint(
        tid_p6, phase="lengkapi", note="tambah rasa + jarak", evidence=str(f_price)
    )
    r = ex.complete(
        tid_p6, evidence="gates_check lolos; catatan roti lengkap terverifikasi"
    )
    check(
        "complete ACCEPTED once every aspect is covered",
        r.get("ok") and r.get("terminal_state") == "verified_completion",
        str(r),
    )
    # an agent-added covers gate is enforced too (additions are
    # allowed by the seal, and evaluate_task_gates runs them).
    # NOTE: the evidence file must be FRESH content for this task — the
    # bakery file is already task 's completed evidence, so reusing
    # it would (correctly) trip. The chess note covers the same
    # aspects with different words.
    f_catur = tmp / "catur.md"
    f_catur.write_text(
        "Harga keanggotaan klub 50 ribu per bulan. Suasananya hangat, "
        "rasanya seperti keluarga. Jarak klub 1 kilometer dari rumah.\n",
        encoding="utf-8",
    )
    r_c = ex.start_task(
        "Siapkan catatan klub catur.",
        session_id="sess-p6",
        request_id="p6-manual",
        evidence_paths=[str(f_catur)],
    )
    tid_c = r_c["task_id"]
    gates_path = Path(r_c["gates_path"])
    extra = _semantics_m.build_covers_gate(str(f_catur), ["harga", "rasa", "jarak"])
    text = gates_path.read_text(encoding="utf-8")
    text += (
        f"\n## gate 99 — {extra['name']}\nCHECK: {extra['check']}\n"
        f"EXPECT: {extra['expect']}\n"
    )
    gates_path.write_text(text, encoding="utf-8")
    ex.checkpoint(
        tid_c, phase="tulis", note="catatan klub catur", evidence=str(f_catur)
    )
    r = ex.complete(tid_c, evidence="gates_check lolos; catatan catur terverifikasi")
    check("agent-added covers gate passes on a complete file", r.get("ok"), str(r))

    # ================= version pin =================
    _yaml = (_PARENT / "plugin.yaml").read_text()
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in _yaml,
    )
    check("mayo_grant_request registered in plugin.yaml", "mayo_grant_request" in _yaml)

    store.close()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed; {len(failed)} failed")
    if failed:
        for name, _, detail in failed:
            print(f"  FAILED: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
