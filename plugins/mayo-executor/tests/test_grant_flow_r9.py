#!/usr/bin/env python3
"""Grant-flow tests for mayo-executor.

Run: python3 tests/test_grant_flow_r9.py
Uses a temp dir for the SQLite DB + GATES.md files. No Hermes needed.

What failed live (the grant-hash leak incident, a live session):
  * the user asked for a weekly dependency-check reminder (Monday
    08.00 WIB); the agent made the right note, explained the grant
    block in operator language (grant_cli.py + hash), then marked
    the task verified_completion although the cronjob was never made.
  * The AUTOMATIC reminder was not active; nothing would remind the
    next Monday; a lay user cannot run that grant command.

Coverage:
    grant-hash leak replay: cronjob blocked -> plain-language
        explanation in status (no grant_cli.py/hash/raw tool names)
        + stall context + resume notice + complete REFUSES + task
        stays active + a "waiting for permission" summary consistent
        with the ledger.
    After the grant is given (operator simulation + the retried call
        succeeds) -> cronjob "created" + the task can complete.
        Success with DIFFERENT arguments does not close the request.
    Grant refused by the user -> honest abandon (Controlled Stop,
        not complete) + the pending request closes too.
    An ordinary task without a grant -> unaffected (clean status,
        complete passes; failing gates still refused).
    Self-grant refused: the agent cannot mark granted/denied; pivot
        (not_needed) allowed; cross-session refused; the complete
        gate only closes the task whose request is pending.
    Pure grant_flow: plain text per tool + generic fallback.
    Version pinned: executor 0.1.29 == plugin.yaml; the new tool
        registered in SCHEMAS + handlers + plugin.yaml.
"""

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r9"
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
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
_tools_m = _load("tools")
_grant_flow_m = _load("grant_flow")
_summary_m = _load("summary")
_loopbreak_m = _load("loopbreak")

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


HASH = "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3"
CRON_ARGS = {
    "action": "create",
    "name": "pengingat-dependency-alfa",
    "schedule": "every monday 8am",
    "timezone": "Asia/Jakarta",
    "prompt": (
        "ingatkan cek dependency Alfa: npm outdated, "
        "composer outdated, pip list --outdated"
    ),
}
# Verbatim shape of the observe ask->block message (engine.py decide,
# hash-free — the agent never sees a hash anymore;
# wording distinguishes "this call has no grant yet" from "a grant
# was already given by a human and is active").
CRON_BLOCK_MSG = (
    "BLOCKED by mayo-observe [spin]: tier spin -> ask (tool 'cronjob_manage'). "
    "Aksi efektful/sensitif butuh grant manusia — gerbang approval bawaan "
    "TIDAK dipakai (auto-approve di -z). PANGGILAN INI belum punya grant "
    "hidup: bila sudah ada, panggilan ini langsung diizinkan (tidak ada "
    "langkah aktivasi). Permintaan izin untuk panggilan ini sudah "
    "tercatat untuk operator. Grant yang SUDAH diberi manusia "
    "(lihat observe_grant_list: choice=manual, belum kedaluwarsa) "
    "berlaku langsung — ulangi panggilan yang persis sama maka "
    "diizinkan; grant TIDAK membuka panggilan deny-tier. Kamu tidak "
    "perlu — dan tidak bisa — menjalankan perintah apa pun untuk ini."
)
# Old-format message (pre-, WITH hash) — only for the fallback
# path: hook with no args extracts the hash from the message text.
OLD_CRON_BLOCK_MSG = (
    "BLOCKED by mayo-observe [spin]: tier spin -> ask (tool 'cronjob_manage'). "
    "Aksi efektful/sensitif butuh grant manusia — gerbang approval bawaan "
    "TIDAK dipakai (auto-approve di -z). Manusia: jalankan grant_cli.py grant "
    f"--tool cronjob_manage --hash {HASH} "
    "(atau --args dengan argumen persis), lalu minta agen mengulang "
    "panggilan yang sama."
)
CRON_OK_MSG = json.dumps({"ok": True, "job_id": "j-r9-cron-1"})


def _new_stack(tmp):
    store = Store(db_path=str(tmp / "test.db"))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "loopbreak.enabled": True,
            "loopbreak.after_identical_blocks": 3,
            "loopbreak.after_tool_blocks": 10,
            "loopbreak.session_budget": 50,
            "grantstall.enabled": True,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    return ex, wd, hooks, store, settings


def _make_task(ex, tmp, session, objective, request_id, note_text):
    """Complete-ready task (gates pass): evidence file + checkpoint."""
    note_path = tmp / f"{request_id}.md"
    note_path.write_text(note_text, encoding="utf-8")
    r = ex.start_task(
        objective,
        session_id=session,
        phases=["siapkan", "aktifkan", "verifikasi"],
        verification="catatan ada + pengingat aktif",
        request_id=request_id,
        evidence_paths=[str(note_path)],
    )
    assert r.get("ok") is True, json.dumps(r)[:300]
    task_id = r["task_id"]
    c = ex.checkpoint(
        task_id, phase="siapkan", note="catatan dibuat", evidence=str(note_path)
    )
    assert c.get("ok") is True, json.dumps(c)[:300]
    return task_id, note_path


def _block_cron(hooks, session):
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args=dict(CRON_ARGS),
        result=CRON_BLOCK_MSG,
        session_id=session,
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r9-grantflow-"))
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    ex, wd, hooks, store, _s = _new_stack(tmp)
    handlers = _tools_m.make_handlers(ex, wd)

    # Grant-hash leak replay — blocked, honest, not complete
    t1, _n1 = _make_task(
        ex,
        tmp,
        "sess-r9",
        "Buatkan pengingat mingguan cek dependency Alfa setiap Senin jam 08.00 WIB",
        "r9-1",
        "# Tugas berulang cek dependency Alfa\n\nTujuan: cek dependency "
        "setiap Senin 08.00 WIB. Aksi: npm outdated, composer outdated, "
        "pip list --outdated. Status: menunggu izin pengingat otomatis.\n",
    )
    _block_cron(hooks, "sess-r9")
    reqs = store.pending_grant_requests(task_id=t1)
    check("cronjob block recorded (1 row)", len(reqs) == 1, str(reqs))
    check(
        "tool + hash recorded (hash computed server-side from args)",
        reqs
        and reqs[0]["tool"] == "cronjob_manage"
        and reqs[0]["args_hash"]
        == _loopbreak_m.observe_call_hash("cronjob_manage", CRON_ARGS),
        str(reqs[0]) if reqs else "none",
    )
    st = ex.status(task_id=t1)
    check(
        "status carries pending_grants",
        len(st.get("pending_grants") or []) == 1,
        json.dumps(st.get("pending_grants"))[:200],
    )
    expl = st.get("grant_explanation") or {}
    utext = expl.get("user_text", "")
    check(
        "user_text plain language (names reminder + permission)",
        "reminder" in utext and "permission" in utext,
        utext[:200],
    )
    check(
        "user_text WITHOUT grant_cli.py / hash / raw tool names",
        "grant_cli.py" not in utext
        and HASH not in utext
        and HASH[:12] not in utext
        and "cronjob_manage" not in utext,
        utext[:300],
    )
    check(
        "grant_explanation WITHOUT operator_text / hash / grant_cli.py",
        "operator_text" not in expl
        and "args_hash_short" not in expl
        and HASH not in json.dumps(expl)
        and HASH[:12] not in json.dumps(expl)
        and "grant_cli.py" not in json.dumps(expl)
        and expl.get("request_ref") == f"req-{reqs[0]['id']}",
        json.dumps(expl)[:200],
    )
    stall = hooks._grant_stall_context("sess-r9") or ""
    check(
        "stall context carries the plain text + status rule",
        "What I am asking" in stall and "do NOT complete" in stall,
        stall[:200],
    )
    resumed = (
        hooks.pre_llm_call(
            session_id="sess-r9", user_message="lanjutkan", is_first_turn=True
        )
        or {}
    )
    check(
        "first resume turn reminds about waiting for permission",
        "waiting for permission" in (resumed.get("context") or ""),
        str(resumed.get("context"))[:200],
    )
    done1 = ex.complete(t1, evidence="catatan tugas-berulang 23 baris; gates lolos")
    check(
        "complete REFUSES while a grant is pending",
        done1.get("ok") is False and "grant" in done1.get("error", ""),
        json.dumps(done1)[:300],
    )
    check(
        "task stays active (not done)",
        (store.get_task(t1) or {}).get("status") == "active",
        str(store.get_task(t1)),
    )
    refused = [
        e for e in store.ledger_tail(t1, limit=10) if e["kind"] == "complete_refused"
    ]
    check("complete refusal recorded in the ledger", len(refused) == 1)
    verdict = _summary_m.check_summary(
        store.get_task(t1),
        store.get_phases(t1),
        "Tugas masih aktif, menunggu izin — pengingat belum jalan sampai "
        "izin diberikan.",
    )
    check(
        "'waiting for permission' summary consistent with the ledger",
        verdict["consistent"],
        str(verdict["mismatches"]),
    )

    # fallback: OLD-format message (with hash) + hook WITHOUT args ->
    # the hash is still extracted from the text (deploy window).
    # Separate session so its rows do not disturb t1.
    t1f, _n1f = _make_task(
        ex,
        tmp,
        "sess-r9fb",
        "Buatkan pengingat mingguan cek disk setiap Sabtu jam 10.00 WIB",
        "r9-1fb",
        "# Tugas berulang cek disk\n\nTujuan: cek disk setiap Sabtu 10.00 "
        "WIB. Aksi: baca pemakaian disk + tandai yang penuh. Status: "
        "menunggu izin.\n",
    )
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args={},
        result=OLD_CRON_BLOCK_MSG,
        session_id="sess-r9fb",
    )
    reqs_fb = store.pending_grant_requests(task_id=t1f)
    check(
        "old-message fallback without args: hash extracted into the DB",
        len(reqs_fb) == 1 and reqs_fb[0]["args_hash"] == HASH,
        str(reqs_fb),
    )

    # ============: grant given -> cronjob + complete ===============
    rid = reqs[0]["id"]
    check(
        "operator resolve (grant-resolve) ok",
        store.resolve_grant_request(rid, status="granted"),
    )
    done1b = ex.complete(t1, evidence="catatan tugas-berulang 23 baris; gates lolos")
    check(
        "complete PASSES after the grant is given",
        done1b.get("ok") is True
        and done1b.get("terminal_state") == "verified_completion",
        json.dumps(done1b)[:200],
    )
    check(
        "task done",
        (store.get_task(t1) or {}).get("status") == "done",
        str(store.get_task(t1)),
    )

    # Auto-resolve: the retried call succeeding closes the request.
    t2, _n2 = _make_task(
        ex,
        tmp,
        "sess-r9b",
        "Buatkan pengingat mingguan cek backup setiap Jumat jam 09.00 WIB",
        "r9-2",
        "# Tugas berulang cek backup\n\nTujuan: cek backup setiap Jumat "
        "09.00 WIB. Aksi: cek snapshot terakhir + ukuran arsip. Status: "
        "menunggu izin pengingat otomatis.\n",
    )
    _block_cron(hooks, "sess-r9b")
    check(
        "second block recorded",
        len(store.pending_grant_requests(task_id=t2)) == 1,
    )
    # Success with DIFFERENT arguments: the request must NOT close.
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args={"action": "list"},
        result=CRON_OK_MSG,
        session_id="sess-r9b",
    )
    check(
        "different-argument success does NOT close the request",
        len(store.pending_grant_requests(task_id=t2)) == 1,
    )
    # Success with the EXACT blocked arguments: the request closes.
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args=dict(CRON_ARGS),
        result=CRON_OK_MSG,
        session_id="sess-r9b",
    )
    check(
        "exact-call success closes the request automatically",
        store.pending_grant_requests(task_id=t2) == [],
        str(store.pending_grant_requests(task_id=t2)),
    )
    done2 = ex.complete(t2, evidence="catatan cek backup; gates lolos")
    check(
        "complete PASSES after the retried call succeeds",
        done2.get("ok") is True
        and done2.get("terminal_state") == "verified_completion",
        json.dumps(done2)[:200],
    )
    # an explicit grant_request (no task) returns plain text too; the
    # hash is computed server-side from args — NEVER from agent params.
    term_args = {"command": "df -h", "timeout": 30}
    gr = ex.grant_request(
        "terminal",
        session_id="sess-r9b",
        task_id="",
        args=dict(term_args),
        note="menjalankan perintah cek disk",
        caller_session_id="sess-r9b",
    )
    check(
        "explicit grant_request carries plain user_text",
        gr.get("ok") is True
        and "grant_cli.py" not in gr.get("user_text", "")
        and "permission" in gr.get("user_text", "")
        and "args_hash" not in gr
        and "operator_text" not in gr
        and HASH not in json.dumps(gr),
        json.dumps(gr)[:300],
    )
    row_term = store.pending_grant_requests(session_id="sess-r9b")
    check(
        "explicit grant_request: stored hash = canonical args hash",
        len(row_term) == 1
        and row_term[0]["args_hash"]
        == _loopbreak_m.observe_call_hash("terminal", term_args),
        str(row_term),
    )

    # ============: grant refused by user -> honest abandon ========
    t3, _n3 = _make_task(
        ex,
        tmp,
        "sess-r9c",
        "Buatkan pengingat mingguan cek stok gudang setiap Rabu jam 10.00 WIB",
        "r9-3",
        "# Tugas berulang cek stok gudang\n\nTujuan: cek stok setiap Rabu "
        "10.00 WIB. Aksi: baca laporan stok + tandai yang menipis. Status: "
        "menunggu izin pengingat otomatis.\n",
    )
    _block_cron(hooks, "sess-r9c")
    req3 = store.pending_grant_requests(task_id=t3)
    check(
        "third block recorded",
        len(req3) == 1,
    )
    req3_id = req3[0]["id"]
    ab = ex.abandon(
        t3,
        reason="pengguna menolak izin membuat pengingat otomatis — pengingat "
        "tidak bisa diaktifkan tanpa izin",
        gate="user-stop",
        caller_session_id="sess-r9c",
    )
    check(
        "abandon ok, terminal Controlled Stop (not complete)",
        ab.get("ok") is True and ab.get("terminal_state") == "controlled_stop",
        json.dumps(ab)[:200],
    )
    check(
        "task abandoned, not done",
        (store.get_task(t3) or {}).get("status") == "abandoned",
        str(store.get_task(t3)),
    )
    check(
        "pending request closes too on abandon",
        store.pending_grant_requests(task_id=t3) == [],
    )
    row3 = store.get_grant_request(req3_id)
    check(
        "t3 grant row has abandoned status",
        row3 is not None and row3["status"] == "abandoned",
        str(row3),
    )

    # ============: ordinary task without a grant -> unaffected ====
    t4, _n4 = _make_task(
        ex,
        tmp,
        "sess-r9d",
        "Tulis catatan perbandingan tiga router",
        "r9-4",
        "# Perbandingan tiga router\n\nBagian A: harga. Bagian B: jangkauan. "
        "Bagian C: kesimpulan — router kedua paling seimbang.\n",
    )
    st4 = ex.status(task_id=t4)
    check(
        "ordinary task status: no pending grant + no explanation",
        st4.get("pending_grants") == [] and st4.get("grant_explanation") is None,
        json.dumps({k: st4.get(k) for k in ("pending_grants", "grant_explanation")}),
    )
    done4 = ex.complete(t4, evidence="catatan perbandingan router; gates lolos")
    check(
        "ordinary task complete still passes",
        done4.get("ok") is True
        and done4.get("terminal_state") == "verified_completion",
        json.dumps(done4)[:200],
    )
    # Failing gates are still refused (not because of a grant).
    r5 = ex.start_task(
        "Tugas tanpa bukti",
        session_id="sess-r9d",
        request_id="r9-5",
        evidence_paths=[str(tmp / "hilang.md")],
    )
    t5 = r5["task_id"]
    done5 = ex.complete(t5, evidence="tidak ada bukti")
    check(
        "complete still refuses when gates fail",
        done5.get("ok") is False and "gates failing" in done5.get("error", ""),
        json.dumps(done5)[:200],
    )

    # ============: self-grant refused; pivot allowed ===============
    t6, _n6 = _make_task(
        ex,
        tmp,
        "sess-r9e",
        "Buatkan pengingat mingguan cek harga pasar setiap Kamis jam 07.00 WIB",
        "r9-6",
        "# Tugas berulang cek harga pasar\n\nTujuan: cek harga setiap Kamis "
        "07.00 WIB. Aksi: baca daftar harga + catat perubahan. Status: "
        "menunggu izin pengingat otomatis.\n",
    )
    _block_cron(hooks, "sess-r9e")
    req6 = store.pending_grant_requests(task_id=t6)[0]
    res_g = ex.grant_resolve(
        req6["id"], outcome="granted", caller_session_id="sess-r9e"
    )
    check(
        "agent marking granted REFUSED (self-grant)",
        res_g.get("ok") is False,
        json.dumps(res_g)[:200],
    )
    res_d = ex.grant_resolve(req6["id"], outcome="denied", caller_session_id="sess-r9e")
    check(
        "agent marking denied REFUSED",
        res_d.get("ok") is False,
        json.dumps(res_d)[:200],
    )
    res_x = ex.grant_resolve(
        req6["id"], outcome="not_needed", caller_session_id="sess-lain"
    )
    check(
        "resolve on another session's task REFUSED",
        res_x.get("ok") is False,
        json.dumps(res_x)[:200],
    )
    res_u = ex.grant_resolve(999999, outcome="not_needed", caller_session_id="sess-r9e")
    check("resolve id tak dikenal DITOLAK", res_u.get("ok") is False)
    res_n = ex.grant_resolve(
        req6["id"], outcome="not_needed", caller_session_id="sess-r9e"
    )
    check(
        "pivot not_needed DITERIMA",
        res_n.get("ok") is True and res_n.get("outcome") == "not_needed",
        json.dumps(res_n)[:200],
    )
    check(
        "row berstatus not_needed",
        (store.get_grant_request(req6["id"]) or {}).get("status") == "not_needed",
    )
    done6 = ex.complete(t6, evidence="catatan cek harga pasar; gates lolos")
    check(
        "complete PASSES after the pivot",
        done6.get("ok") is True
        and done6.get("terminal_state") == "verified_completion",
        json.dumps(done6)[:200],
    )
    # Scoping: task A's pending grant does not block task B's complete.
    t7, _n7 = _make_task(
        ex,
        tmp,
        "sess-r9f",
        "Buatkan pengingat mingguan cek kurs setiap Senin jam 07.30 WIB",
        "r9-7",
        "# Tugas berulang cek kurs\n\nTujuan: cek kurs setiap Senin 07.30 "
        "WIB. Aksi: baca kurs + catat. Status: menunggu izin.\n",
    )
    _block_cron(hooks, "sess-r9f")
    t8, _n8 = _make_task(
        ex,
        tmp,
        "sess-r9f",
        "Tulis catatan tiga buku yang dibaca",
        "r9-8",
        "# Tiga buku yang dibaca\n\nBagian A: buku pertama. Bagian B: buku "
        "kedua. Bagian C: buku ketiga — ketiganya selesai dibaca.\n",
    )
    done8 = ex.complete(t8, evidence="catatan tiga buku; gates lolos")
    check(
        "another task's pending grant does NOT block this task's complete",
        done8.get("ok") is True,
        json.dumps(done8)[:200],
    )
    check(
        "blocking task stays active + pending",
        (store.get_task(t7) or {}).get("status") == "active"
        and len(store.pending_grant_requests(task_id=t7)) == 1,
    )

    # ============: grant_flow murni ==================================
    msg = _grant_flow_m.plain_grant_message(
        {"id": 1, "tool": "cronjob_manage", "args_hash": HASH, "note": ""},
        "pengingat mingguan cek dependency Alfa",
    )
    check(
        "cronjob user_text: no technicals, names reminder + risk",
        "grant_cli.py" not in msg["user_text"]
        and "cronjob_manage" not in msg["user_text"]
        and HASH not in msg["user_text"]
        and "reminder" in msg["user_text"]
        and "The risk" in msg["user_text"]
        and "refuse" in msg["user_text"],
        msg["user_text"][:300],
    )
    check(
        "operator_text NOT in the agent payload; operator text "
        "(CLI only) carries the grant command + full hash",
        "operator_text" not in msg
        and "args_hash_short" not in msg
        and msg.get("request_ref") == "req-1"
        and "grant_cli.py grant --tool cronjob_manage --hash " + HASH
        in _grant_flow_m.operator_grant_text(
            {"id": 1, "tool": "cronjob_manage", "args_hash": HASH}
        ),
        json.dumps(msg)[:300],
    )
    msg_unknown = _grant_flow_m.plain_grant_message(
        {"id": 2, "tool": "teleport", "args_hash": "", "note": ""}, ""
    )
    check(
        "unknown tool: generic fallback, no crash",
        "teleport" in msg_unknown["user_text"]
        and "grant_cli.py" not in msg_unknown["user_text"],
        msg_unknown["user_text"][:200],
    )
    check(
        "waiting_line: honest one-line status",
        "still active" in _grant_flow_m.waiting_line({"tool": "cronjob_manage"}, "")
        and "waiting for permission"
        in _grant_flow_m.waiting_line({"tool": "cronjob_manage"}, ""),
    )

    # ============: tool + versi terdaftar =============================
    check(
        "mayo_grant_resolve in SCHEMAS + handlers",
        "mayo_grant_resolve" in _tools_m.SCHEMAS and "mayo_grant_resolve" in handlers,
    )
    tool_out = json.loads(
        handlers["mayo_grant_resolve"](
            {"request_id": 999999, "outcome": "granted"},
            session_id="sess-r9e",
        )
    )
    check(
        "mayo_grant_resolve tool refuses granted (tool path)",
        tool_out.get("ok") is False,
        str(tool_out)[:200],
    )
    yaml_text = (_PARENT / "plugin.yaml").read_text(encoding="utf-8")
    check(
        "plugin.yaml versi 0.1.29 + tool terdaftar",
        "version: 0.1.29" in yaml_text and "mayo_grant_resolve" in yaml_text,
    )
    check(
        "PLUGIN_VERSION executor == 0.1.29",
        _executor_m.PLUGIN_VERSION == "0.1.29",
        _executor_m.PLUGIN_VERSION,
    )

    store.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n== {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS ==")
    if failed:
        print("FAILED:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
