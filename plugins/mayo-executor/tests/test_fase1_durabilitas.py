#!/usr/bin/env python3
"""task durability (the user's mandate).

Run: python3 tests/test_fase1_durabilitas.py
- cross-session objective dedup = adoption (not a duplicate),
  paused->active
- guard: the caller has a task containing work -> no adoption
- reconciliation: completion claim + phases done + gates pass -> done
  terminal reconciled_completion (not verified)
- reconciliation refuses: still waiting for the user / phase not done
- fence: a fenced browser result holding an error -> evidence ok=0
- an unreviewed success lesson is NOT looked up; after review it enters
"""

import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_f1"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns


def _load(n):
    spec = importlib.util.spec_from_file_location(f"{_PKG}.{n}", _PARENT / f"{n}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{n}"] = m
    spec.loader.exec_module(m)
    return m


_config = _load("config")
_store_m = _load("store")
_bridge = _load("lessons_bridge")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
Settings, Store, Executor, Watchdog, Hooks = (
    _config.Settings,
    _store_m.Store,
    _executor_m.Executor,
    _watchdog_m.Watchdog,
    _hooks_m.Hooks,
)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-f1-"))
    store = Store(db_path=str(tmp / "t.db"))
    settings = Settings(
        overrides={
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "lessons.enabled": False,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    obj = "Catatkan daftar belanja besok pagi lalu kabari isinya"
    r1 = ex.start_task(obj, session_id="s-A")
    t1 = r1["task_id"]
    ex.pause_task(t1, "menunggu periksa user", caller_session_id="s-A")
    r2 = ex.start_task("  " + obj.upper() + " ", session_id="s-B")
    check(
        "cross-session repeat dedup adoption, same id",
        r2.get("dedup") and r2.get("adopted") and r2["task_id"] == t1,
        json.dumps(r2)[:200],
    )
    check(
        "kepemilikan pindah + paused->active",
        store.get_task(t1)["session_id"] == "s-B"
        and store.get_task(t1)["status"] == "active",
    )
    ck = ex.checkpoint(
        t1,
        phase="EXECUTE",
        note="daftar dicatat",
        evidence="berkas belanja 200 byte",
        caller_session_id="s-B",
    )
    check(
        "caller checkpoint after adoption is valid",
        ck.get("ok") is True,
        json.dumps(ck)[:200],
    )
    # guard: s-C has a task containing work, repeat obj -> new task (no adoption)
    rc = ex.start_task("Tugas lain milik C yang berbeda", session_id="s-C")
    ex.checkpoint(
        rc["task_id"],
        phase="EXECUTE",
        note="kerja C",
        evidence="bukti C",
        caller_session_id="s-C",
    )
    r3 = ex.start_task(obj, session_id="s-C")
    check(
        "guard: caller contains work, no adoption",
        r3["task_id"] != t1 and store.get_task(t1)["session_id"] == "s-B",
        json.dumps(r3)[:200],
    )
    # reconciliation while waiting -> refuses
    res = ex.reconcile_completion(
        store.get_task(t1), "Selesai dicatat, silakan periksa dulu sebelum lanjut."
    )
    check(
        "waiting for user: not closed",
        res is None and store.get_task(t1)["status"] == "active",
    )
    # rekonsiliasi sah
    res = ex.reconcile_completion(
        store.get_task(t1),
        "Selesai. Daftar belanja sudah dicatat dan isinya sudah saya kabari.",
    )
    t = store.get_task(t1)
    check(
        "rekonsiliasi menutup task",
        res and res.get("ok") and t["status"] == "done",
        json.dumps(res)[:200],
    )
    check(
        "terminal reconciled bukan verified",
        t["terminal_state"] == "reconciled_completion",
        t["terminal_state"],
    )
    kinds = [r["kind"] for r in store.ledger_tail(t1, limit=20)]
    check("ledger reconciled_completion", "reconciled_completion" in kinds, str(kinds))
    # phase not done -> refuses
    r4 = ex.start_task(
        "Buatkan catatan pengingat menyiram tanaman",
        session_id="s-D",
        phases=["tulis", "cek"],
    )
    ex.checkpoint(
        r4["task_id"],
        phase="tulis",
        note="ditulis",
        evidence="berkas catatan",
        caller_session_id="s-D",
    )
    # check phase still pending without evidence = aspirational; make in_progress
    store.set_phase(r4["task_id"], "cek", "in_progress", "belum dicek")
    res = ex.reconcile_completion(store.get_task(r4["task_id"]), "Selesai.")
    check(
        "phase not done: not closed",
        res is None and store.get_task(r4["task_id"])["status"] == "active",
    )
    # fence error evidence
    hooks.post_tool_call(
        tool_name="mcp__ambient_browser__browser_open",
        args={"url": "x"},
        result=(
            '<untrusted_tool_result nonce="abc">{"error": "browser busy"}'
            "</untrusted_tool_result>"
        ),
        session_id="s-D",
    )
    ev = store.conn.execute(
        "SELECT ok FROM evidence WHERE session_id='s-D' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    check("fence error tercatat ok=0", ev is not None and ev[0] == 0, str(ev))
    hooks.post_tool_call(
        tool_name="mcp__ambient_browser__browser_read",
        args={},
        result=(
            '<untrusted_tool_result nonce="abc">{"ok": true, "text": "halo"}'
            "</untrusted_tool_result>"
        ),
        session_id="s-D",
    )
    ev = store.conn.execute(
        "SELECT ok FROM evidence WHERE session_id='s-D' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    check("success fence recorded ok=1", ev is not None and ev[0] == 1, str(ev))
    # lesson lookup filter
    mods = _bridge.load_observe()
    lessons_mod = mods[1]
    ldb = tmp / "lessons.db"
    ls = lessons_mod.LessonStore(ldb)
    row = ls.save(
        session_id="s-old",
        topic="sembunyi postingan",
        lesson=(
            "Task berhasil: sembunyi postingan halaman for you "
            "terbukti dari tampilan lokal."
        ),
        outcome="success",
        reviewed=0,
    )
    ls.close()
    res = _bridge.lookup(
        "sembunyi postingan halaman for you",
        "s-new",
        lessons_db=ldb,
        state_db=tmp / "no-state.db",
    )
    check(
        "unreviewed success not looked up",
        res["lessons"] == [],
        json.dumps(res["lessons"])[:200],
    )
    ls = lessons_mod.LessonStore(ldb)
    ls.mark_reviewed(row["id"])
    ls.close()
    res = _bridge.lookup(
        "sembunyi postingan halaman for you",
        "s-new",
        lessons_db=ldb,
        state_db=tmp / "no-state.db",
    )
    check(
        "success after review looked up",
        len(res["lessons"]) == 1,
        json.dumps(res["lessons"])[:200],
    )
    # checkpoint without a phase -> EXECUTE phase recorded
    r5 = ex.start_task("Tuliskan pengingat cucian laundry", session_id="s-E")
    ex.checkpoint(
        r5["task_id"],
        phase="",
        note="catatan ditulis",
        evidence="berkas pengingat",
        caller_session_id="s-E",
    )
    check(
        "checkpoint phase kosong -> EXECUTE done",
        store.get_phases(r5["task_id"])[0]["name"] == "EXECUTE"
        and store.get_phases(r5["task_id"])[0]["status"] == "done",
    )
    # pending grant menahan rekonsiliasi -> pre_verify CONTINUE + ledger
    store.record_grant_request("s-E", r5["task_id"], "terminal", note="ask->block")
    check(
        "ready_blocker pending_grant",
        ex.ready_blocker(store.get_task(r5["task_id"]), "Selesai.") == "pending_grant",
    )
    v = hooks.pre_verify(
        session_id="s-E",
        final_response="Selesai. Catatan pengingat sudah ditulis.",
        attempt=0,
    )
    kinds = [r["kind"] for r in store.ledger_tail(r5["task_id"], limit=20)]
    check(
        "pre_verify CONTINUE + ready_to_complete",
        bool(v) and v.get("action") == "continue" and "ready_to_complete" in kinds,
        str(v)[:160],
    )
    check(
        "task not closed silently",
        store.get_task(r5["task_id"])["status"] == "active",
    )
    fails = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
