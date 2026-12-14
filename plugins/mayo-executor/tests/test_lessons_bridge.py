"""Tests for the executor learning loop (the lesson bridge, 0.1.6) — pre-task lesson
lookup + post-task lesson recording via mayo-observe (mayo-observe).

Run: python3 tests/test_lessons_bridge.py
Uses temp dirs for the executor DB, a fake state.db, and a fake
lessons.db. No Hermes needed. The observe modules are loaded through
the bridge's own sibling-directory loader (repo layout) — the same
path production uses when ``hermes_plugins.mayo_observe`` is absent.

Scenarios are NEW (LB-*) — none reuse //T-//// or
the payung/sepeda/monstera/anggrek fixtures. Fresh fixtures: a past
session about a motor-service summary that went stale, an untitled
session about a chilli harvest plan, and a titled session whose
messages do NOT contain the query words (title fallback).

Coverage (brief):
  LB-1 lookup hit: lesson + past session injected into start_task
  LB-2 lookup empty: unrelated objective -> no injection, still ok
  LB-3 title fallback: titled-session title found when content misses
  LB-4 untitled session: search works without a title
  LB-5 observe missing: start_task still works, lookup marked unavailable
  LB-6 record failure: abandon auto-records failure lesson; run 2 sees it
  LB-7 record success: complete records success lesson pending review
  LB-8 record dedup: same lesson twice -> one row
  LB-9 lookup with no FTS table -> LIKE fallback still finds
  LB-10 lessons.db absent -> empty lessons, no crash
  LB-11 invalid outcome rejected; lessons off via setting skips both paths
  LB-12 precision: substring is not a match; single-token overlap is not
        enough (live-probe false positive: "catatan" inside "dicatat")
"""

import importlib.util
import json
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_lb"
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
# lessons_bridge MUST load BEFORE executor: executor does
# `from. import lessons_bridge` and holds that module object — if
# the bridge loaded after it, _load would overwrite the sys.modules
# entry with a second object and the test patches
# (resolve_lessons_db/load_observe) would never reach the executor.
_bridge_m = _load("lessons_bridge")
_executor_m = _load("executor")

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
bridge = _bridge_m

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


NOW = 1796192000.0  # WIB


def _make_state_db(path, *, with_fts=True):
    """Fake state.db: titled session + untitled session + title-only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL,"
        " title TEXT, started_at REAL, model TEXT, message_count INTEGER DEFAULT 0)"
    )
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT,"
        " tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,"
        " timestamp REAL NOT NULL)"
    )
    sessions = [
        (
            "s-motor-01",
            "oneshot",
            "ringkasan servis motor \u00b7 02-12-26",
            NOW - 3600,
            "model-x",
            3,
        ),
        ("s-cabai-01", "oneshot", "", NOW - 7200, "model-x", 2),
        (
            "s-judul-01",
            "oneshot",
            "jadwal servis motor matic",
            NOW - 10800,
            "model-x",
            2,
        ),
    ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?)", sessions)
    msgs = [
        (
            "s-motor-01",
            "user",
            "Tolong buatkan ringkasan catatan servis motor matic",
            NOW - 3600,
        ),
        (
            "s-motor-01",
            "assistant",
            (
                "Ringkasan dibuat dari transkrip lama, ternyata basi — file sudah "
                "diperbarui."
            ),
            NOW - 3500,
        ),
        (
            "s-motor-01",
            "user",
            (
                "Lain kali baca file terbaru dulu sebelum menulis ringkasan, jangan "
                "dari ingatan."
            ),
            NOW - 3400,
        ),
        (
            "s-cabai-01",
            "user",
            "rencana panen cabai minggu depan, petik tiap Rabu",
            NOW - 7200,
        ),
        ("s-cabai-01", "assistant", "ok, dicatat.", NOW - 7100),
        ("s-judul-01", "user", "tolong ingatkan saya besok pagi", NOW - 10800),
        ("s-judul-01", "assistant", "baik, diingatkan.", NOW - 10700),
    ]
    con.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
        msgs,
    )
    if with_fts:
        con.execute(
            (
                "CREATE VIRTUAL TABLE messages_fts USING fts5(content, tool_name, "
                "tool_calls)"
            )
        )
        for mid, content in con.execute("SELECT id, content FROM messages").fetchall():
            con.execute(
                "INSERT INTO messages_fts (rowid, content, tool_name, tool_calls)"
                " VALUES (?, ?, '', '')",
                (mid, content),
            )
    con.commit()
    con.close()


def _seed_lessons(lessons_db):
    """Two lessons via the REAL observe LessonStore (sibling loader)."""
    mods = bridge.load_observe()
    assert mods is not None, "observe modules should load from sibling dir"
    _search, lessons_mod, _inject = mods
    store = lessons_mod.LessonStore(lessons_db)
    # reviewed=1 explicit: since the lookup only injects reviewed &
    # unarchived lessons (SQL filter reviewed=1, archived=0). This
    # fixture represents a past lesson that MAY be injected; the save
    # default reviewed=0 would be filtered out and LB-1/LB-4 would
    # fail not from a lookup bug but from a stale assumption.
    store.save(
        session_id="s-motor-01",
        topic="ringkasan catatan",
        lesson="Saat membuat ringkasan, baca isi file terbaru dulu sebelum menulis "
        "— ringkasan dari transkrip lama bisa basi dan salah.",
        reviewed=1,
    )
    store.save(
        session_id="s-cabai-01",
        topic="panen cabai",
        lesson="Panen cabai tiap Rabu pagi sebelum panas.",
        reviewed=1,
    )
    # L3 (precision trap, live probe): "catatan" appears only as a
    # substring of "dicatat" — this lesson must NOT match the
    # objective "ringkasan catatan servis motor" (substring score = 1).
    # reviewed=1 too: the LB-12 trap must pass the reviewed filter
    # and then be refused by token score — not pass the test by being
    # silently filtered out.
    store.save(
        session_id="s-motor-01",
        topic="jadwal",
        lesson="Perubahan dicatat dalam ralat jadwal les.",
        reviewed=1,
    )
    store.close()
    return lessons_mod


def _make_executor(tmp):
    db = tmp / "exec.db"
    store = Store(db_path=str(db))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "lessons.enabled": True,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    return ex, store


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-exec-lb-"))
    state_db = tmp / "state.db"
    _make_state_db(state_db)
    lessons_db = tmp / "lessons.db"
    lessons_mod = _seed_lessons(lessons_db)

    # Point the bridge at the fixtures (monkeypatch, test-only).
    bridge.resolve_lessons_db = lambda: lessons_db
    mods = bridge.load_observe()
    search_mod = mods[0]
    _orig_resolve_state_db = search_mod.resolve_state_db
    search_mod.resolve_state_db = lambda profile="mayo": state_db

    ex, store = _make_executor(tmp)

    # --- LB-1: lookup hit (lesson + session) ------------------------------
    obj = "Buat ringkasan catatan servis motor matic dari file terbaru"
    res = bridge.lookup(obj, "s-baru", lessons_db=lessons_db, state_db=state_db)
    check("LB-1 lookup available", res.get("available") is True, json.dumps(res)[:200])
    check(
        "LB-1 lesson found (ringkasan catatan)",
        any(
            "baca isi file terbaru" in (lesson.get("lesson") or "")
            for lesson in res["lessons"]
        ),
        json.dumps(res["lessons"])[:300],
    )
    check(
        "LB-1 past session found (s-motor-01, via fts5)",
        any(s.get("session_id") == "s-motor-01" for s in res["sessions"])
        and res.get("via") == "fts5",
        json.dumps(res["sessions"])[:300],
    )
    ctx = bridge.format_context(res)
    check(
        "LB-1 format_context carries lesson + session",
        ctx is not None
        and "LESSON" in ctx
        and "baca isi file terbaru" in ctx
        and "PAST SESSION" in ctx,
        (ctx or "")[:200],
    )

    # start_task injects the lesson into the instruction + ledger
    r = ex.start_task(
        obj,
        session_id="s-baru",
        phases=["baca", "tulis", "verifikasi"],
        verification="file ringkasan ada dan non-empty",
        request_id="lb-001",
    )
    check("LB-1 start_task ok", r.get("ok") is True, json.dumps(r)[:300])
    check(
        "LB-1 instruction contains injected lesson",
        "baca isi file terbaru" in r.get("instruction", ""),
        r.get("instruction", "")[:300],
    )
    check(
        "LB-1 return carries lessons summary",
        r.get("lessons", {}).get("lessons", 0) >= 1
        and r.get("lessons", {}).get("injected") is True,
        json.dumps(r.get("lessons"))[:200],
    )
    tail = store.ledger_tail(r["task_id"], limit=5)
    check(
        "LB-1 ledger has lesson_lookup event",
        any(e["kind"] == "lesson_lookup" for e in tail),
        json.dumps(tail)[:300],
    )
    r["task_id"]

    # --- LB-2: lookup empty ------------------------------------------------
    res2 = bridge.lookup(
        "Susun jadwal piket kebersihan kandang ayam",
        "s-baru",
        lessons_db=lessons_db,
        state_db=state_db,
    )
    check(
        "LB-2 unrelated objective: no lessons, no sessions",
        res2.get("available") is True
        and res2["lessons"] == []
        and res2["sessions"] == [],
        json.dumps(res2)[:200],
    )
    check(
        "LB-2 format_context None when nothing relevant",
        bridge.format_context(res2) is None,
    )
    r2 = ex.start_task(
        "Susun jadwal piket kebersihan kandang ayam",
        session_id="s-baru-2",
        request_id="lb-002",
    )
    check(
        "LB-2 start_task ok without injection",
        r2.get("ok") is True and r2.get("lessons", {}).get("injected") is False,
        json.dumps(r2.get("lessons"))[:200],
    )

    # --- LB-3: title fallback (titled-session title, content misses) ---------
    res3 = bridge.lookup(
        "jadwal servis motor matic", "s-baru", lessons_db=lessons_db, state_db=state_db
    )
    check(
        "LB-3 title fallback finds titled session",
        any(s.get("session_id") == "s-judul-01" for s in res3["sessions"])
        and res3.get("via") == "title",
        json.dumps(res3)[:300],
    )

    # --- LB-4: untitled session --------------------------------------------
    res4 = bridge.lookup(
        "rencana panen cabai minggu depan",
        "s-baru",
        lessons_db=lessons_db,
        state_db=state_db,
    )
    hit4 = [s for s in res4["sessions"] if s.get("session_id") == "s-cabai-01"]
    check(
        "LB-4 untitled session found via content",
        len(hit4) == 1
        and hit4[0].get("title") == ""
        and "panen cabai" in hit4[0].get("snippet", ""),
        json.dumps(res4["sessions"])[:300],
    )
    check(
        "LB-4 lesson for panen cabai found too",
        any("Rabu pagi" in (lesson.get("lesson") or "") for lesson in res4["lessons"]),
        json.dumps(res4["lessons"])[:200],
    )

    # --- LB-5: observe missing -> fail-soft ---------------------------------
    res5 = bridge.lookup(obj, "s-baru", observe_modules=False)
    check(
        "LB-5 lookup unavailable when observe missing",
        res5.get("available") is False
        and res5["lessons"] == []
        and res5["sessions"] == [],
    )
    _orig_load = bridge.load_observe
    bridge.load_observe = lambda: None
    try:
        r5 = ex.start_task(
            "Buat ringkasan catatan servis motor matic dari file terbaru",
            session_id="s-baru-5",
            request_id="lb-005",
        )
        check(
            "LB-5 start_task still ok without observe",
            r5.get("ok") is True and r5.get("lessons", {}).get("available") is False,
            json.dumps(r5.get("lessons"))[:200],
        )
        tail5 = store.ledger_tail(r5["task_id"], limit=5)
        check(
            "LB-5 ledger records lesson_lookup_unavailable",
            any(
                e["kind"] == "lesson_lookup" and "skipped" in e["detail"] for e in tail5
            ),
            json.dumps(tail5)[:300],
        )
    finally:
        bridge.load_observe = _orig_load

    # --- LB-6: record failure on abandon; run 2 sees it --------------------
    r6 = ex.start_task(
        "Buat ringkasan catatan servis motor matic dari file terbaru",
        session_id="s-run6",
        request_id="lb-006",
    )
    t6 = r6["task_id"]
    ab = ex.abandon(
        t6,
        "Bengkel langganan tutup; tidak ada file harga terbaru.",
        caller_session_id="s-run6",
    )
    check("LB-6 abandon ok", ab.get("ok") is True, json.dumps(ab)[:200])
    st = lessons_mod.LessonStore(lessons_db)
    rows6 = [
        x
        for x in st.list(session_id="s-run6", limit=50)
        if x.get("outcome") == "failure"
    ]
    check(
        "LB-6 failure lesson recorded (outcome=failure, reviewed=1)",
        len(rows6) == 1
        and rows6[0]["reviewed"] == 1
        and "Bengkel langganan tutup" in rows6[0]["lesson"],
        json.dumps(rows6)[:300],
    )
    st.close()
    tail6 = store.ledger_tail(t6, limit=5)
    check(
        "LB-6 ledger has lesson_recorded after abandon",
        any(e["kind"] == "lesson_recorded" for e in tail6),
        json.dumps(tail6)[:300],
    )
    # Run 2, same objective, new session: the failure lesson is injected.
    res6b = bridge.lookup(obj, "s-run6b", lessons_db=lessons_db, state_db=state_db)
    check(
        "LB-6 run 2 lookup sees run 1 failure lesson",
        any(
            "Bengkel langganan tutup" in (lesson.get("lesson") or "")
            for lesson in res6b["lessons"]
        ),
        json.dumps(res6b["lessons"])[:300],
    )

    # --- LB-7: record success on complete (pending review) ------------------
    # Objective differs from LB-2 (its task is still active — objective
    # dedup would resume that task if the objective were identical).
    r7 = ex.start_task(
        "Susun jadwal piket kebersihan kandang ayam blok B",
        session_id="s-run7",
        phases=["susun", "tulis"],
        verification="file jadwal ada",
        request_id="lb-007",
    )
    t7 = r7["task_id"]
    # a success lesson only from verified_completion (postcheck
    # re-reads the artifact) — the fixture writes a real file and
    # mengutip path absolutnya sebagai evidence.
    jadwal = tmp / "jadwal-piket.md"
    jadwal.write_text(
        "Jadwal piket kebersihan kandang ayam blok B: Senin Andi, Selasa Budi.\n"
    )
    ex.checkpoint(t7, phase="susun", note="jadwal disusun", evidence=str(jadwal))
    ex.checkpoint(t7, phase="tulis", note="jadwal ditulis", evidence=str(jadwal))
    done = ex.complete(
        t7, evidence=f"mayo_gates_check lolos; berkas {jadwal} non-empty"
    )
    check("LB-7 complete ok", done.get("ok") is True, json.dumps(done)[:200])
    st = lessons_mod.LessonStore(lessons_db)
    rows7 = [
        x
        for x in st.list(session_id="s-run7", limit=50)
        if x.get("outcome") == "success"
    ]
    check(
        "LB-7 success lesson recorded (outcome=success, reviewed=0)",
        len(rows7) == 1
        and rows7[0]["reviewed"] == 0
        and "kandang ayam" in rows7[0]["lesson"],
        json.dumps(rows7)[:300],
    )
    lid7 = rows7[0]["id"]
    check(
        "LB-7 mark_reviewed flips the flag",
        st.mark_reviewed(lid7) is True
        and st.list(session_id="s-run7")[0]["reviewed"] == 1,
    )
    st.close()

    # --- LB-8: record dedup --------------------------------------------------
    task_fake = {
        "id": "t-fake",
        "objective": obj,
        "session_id": "s-run6",
        "terminal_state": "partial_execution",
    }
    rec1 = bridge.record(
        task_fake,
        "failure",
        "Bengkel langganan tutup; tidak ada file harga terbaru.",
        lessons_db=lessons_db,
    )
    check(
        "LB-8 re-record of identical lesson dedups (no second row)",
        rec1.get("ok") is True and rec1.get("dedup") is True,
        json.dumps(rec1)[:200],
    )
    st = lessons_mod.LessonStore(lessons_db)
    n6 = len(
        [
            x
            for x in st.list(session_id="s-run6", limit=50)
            if x.get("outcome") == "failure"
        ]
    )
    st.close()
    check("LB-8 still exactly 1 failure lesson for s-run6", n6 == 1, str(n6))

    # --- LB-9: no FTS table -> LIKE fallback ---------------------------------
    state_nofts = tmp / "state-nofts.db"
    _make_state_db(state_nofts, with_fts=False)
    res9 = bridge.lookup(
        "rencana panen cabai minggu depan",
        "s-baru",
        lessons_db=lessons_db,
        state_db=state_nofts,
    )
    check(
        "LB-9 LIKE fallback finds session without FTS5",
        res9.get("via") == "like"
        and any(s.get("session_id") == "s-cabai-01" for s in res9["sessions"]),
        json.dumps(res9)[:300],
    )

    # --- LB-10: lessons.db absent --------------------------------------------
    res10 = bridge.lookup(
        obj, "s-baru", lessons_db=tmp / "no-such-lessons.db", state_db=state_db
    )
    check(
        "LB-10 missing lessons.db: empty lessons, still available",
        res10.get("available") is True
        and res10["lessons"] == []
        and any(s.get("session_id") == "s-motor-01" for s in res10["sessions"]),
        json.dumps(res10)[:300],
    )

    # --- LB-11: invalid outcome + lessons off --------------------------------
    bad = bridge.record(task_fake, "bogus", "x", lessons_db=lessons_db)
    check(
        "LB-11 invalid outcome rejected",
        bad.get("ok") is False and "outcome" in bad.get("error", ""),
    )
    settings_off = Settings(
        overrides={
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "lessons.enabled": False,
        }
    )
    ex_off = Executor(settings=settings_off, store=store, ctx=None)
    r11 = ex_off.start_task(obj, session_id="s-off", request_id="lb-011")
    check(
        "LB-11 lessons.enabled=false: no lookup, no lessons key data",
        r11.get("ok") is True and r11.get("lessons", {}).get("available") is False,
        json.dumps(r11.get("lessons"))[:200],
    )
    tail11 = store.ledger_tail(r11["task_id"], limit=5)
    check(
        "LB-11 no lesson_lookup event when disabled",
        not any(e["kind"] == "lesson_lookup" for e in tail11),
        json.dumps(tail11)[:200],
    )

    # --- LB-12: presisi — substring bukan kecocokan -------------------------
    # L3 ("Perubahan dicatat dalam ralat jadwal les") contains "catatan"
    # only as a substring of "dicatat": whole-token score = 0, and one
    # token is not enough anyway (MIN_LESSON_SCORE = 2). The motor
    # objective must not pull in the lesson-schedule lesson.
    check(
        "LB-12 substring trap: lesson jadwal les NOT matched by motor objective",
        not any(
            "dicatat dalam ralat" in (lesson.get("lesson") or "")
            for lesson in res["lessons"]
        ),
        json.dumps(res["lessons"])[:300],
    )
    res12 = bridge.lookup(
        "Tulis catatan harian", "s-baru", lessons_db=lessons_db, state_db=state_db
    )
    check(
        "LB-12 single-token overlap is not enough (no lesson injected)",
        res12["lessons"] == [],
        json.dumps(res12["lessons"])[:200],
    )

    # --- version pin ---------------------------------------------------------
    _yaml = (_PARENT / "plugin.yaml").read_text()
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in _yaml,
    )

    search_mod.resolve_state_db = _orig_resolve_state_db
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
