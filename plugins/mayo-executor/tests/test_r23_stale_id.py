#!/usr/bin/env python3
"""— stale-id source: cross-session objective dedup.

Run: python3 tests/test_r23_stale_id.py
Uses a temp dir for the SQLite DB. No Hermes needed.

Evidence ((a)): an identical prompt (strip+casefold) to an active
predecessor task's objective -> `start_task` resumed the old task
(dedup-by-objective) -> `AUTOSTART_BLOCK` injected a foreign id +
the "checkpoint each phase" instruction -> the gate rightly
refused. 5/5 cases + 3/3 negative controls.

Principle: another session's task id must NOT be presented to the
agent as its own id WITHOUT ownership moving. Durability amendment:
the old behaviour (always a NEW task) made a duplicate every time
an identical prompt was re-issued (56x dedup_foreign_skipped live).
Now an exactly-same-objective candidate is ADOPTED by the caller
(ownership moves first, ownership_transferred ledger, precedent)
before its id is returned — the caller's checkpoint is valid, no
duplicate. (b) (AUTOSTART_BLOCK without a foreign id) is NOT needed
separately: autostart calls `start_task` WITHOUT a request_id, so
the only dedup path it can take is the objective branch — already
fixed by (a); the autostart injection can now only hold the
caller's own id. Explicit request_id dedup (identity idempotency
the caller itself asked for) is NOT changed.

Amendment to the earlier decision: cross-session dedup is
DELIBERATELY kept — changing it for the objective branch (the pins
asserting cross-session resume are updated here + in their source
files). What stays INTACT: own-session dedup (resume),
cross-session request_id dedup, the ownership gate (an explicit
foreign id is still refused), checkpoint auto-create (b).
"""

import importlib.util
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r23"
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

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog
Hooks = _hooks_m.Hooks

RESULTS = []
TASK_DIRS = []

# Replica prompt (identical across sessions after strip+casefold):
# action verb + length -> autostart fires.
PROMPT = (
    "Buatkan kerangka rencana belajar piano dasar 2 bulan, lalu simpan "
    "ke berkas dan siapkan jadwal latihannya"
)


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _new_env(tmp, dbname="test.db"):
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
            "loopbreak.enabled": True,
            "grantstall.enabled": True,
            "autostart.enabled": True,
            "autostart.min_length": 60,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, wd, hooks, handlers, store, settings


def _tail_kinds(store, task_id):
    return [r["kind"] for r in store.ledger_tail(task_id, limit=20)]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r23-test-"))
    ex, wd, hooks, handlers, store, _s = _new_env(tmp)

    # ----: prompt identik lintas sesi -> ADOPSI, bukan duplikat ----
    r_old = ex.start_task(PROMPT, session_id="sess-R23-A")
    t_old = r_old.get("task_id", "")
    assert r_old.get("ok") and t_old, json.dumps(r_old)[:200]
    TASK_DIRS.append(t_old)
    check(
        "predecessor created (active task owned by session A)",
        store.get_task(t_old)["session_id"] == "sess-R23-A"
        and store.get_task(t_old)["status"] == "active",
        t_old,
    )
    # Caps/space variant (strip+casefold) from another session.
    r_new = ex.start_task("  " + PROMPT.upper() + " ", session_id="sess-R23-B")
    t_new = r_new.get("task_id", "")
    check(
        "identical prompt across sessions -> dedup adoption, same id",
        r_new.get("ok") is True
        and r_new.get("dedup") is True
        and r_new.get("adopted") is True
        and t_new == t_old,
        json.dumps(r_new)[:300],
    )
    check(
        "adopted task owned by the caller session",
        bool(t_new) and store.get_task(t_new)["session_id"] == "sess-R23-B",
        t_new,
    )
    if t_new:
        TASK_DIRS.append(t_new)
    check(
        "kepemilikan pindah A->B, task tetap aktif",
        store.get_task(t_old)["session_id"] == "sess-R23-B"
        and store.get_task(t_old)["status"] == "active",
        t_old,
    )
    check(
        "adopsi dijejak (ownership_transferred, bukan dedup_foreign_skipped)",
        "ownership_transferred" in _tail_kinds(store, t_old)
        and "dedup_foreign_skipped" not in _tail_kinds(store, t_old),
        str(_tail_kinds(store, t_old)),
    )

    # ----: cross-session autostart injection without a foreign id ----
    inj = hooks.pre_llm_call(
        session_id="sess-R23-C", user_message=PROMPT, is_first_turn=True
    )
    ctx = (inj or {}).get("context", "")
    check(
        "autostart fires for the replica prompt in a new session",
        inj is not None and "AUTO-START" in ctx,
        ctx[:200],
    )
    check(
        "injection holds the adoption id that NOW belongs to the caller",
        t_old in ctx and store.get_task(t_old)["session_id"] == "sess-R23-C",
        ctx[:300],
    )
    own_c = None
    m = re.search(r"task (t-[0-9a-f]{12})", ctx)
    if m:
        own_c = m.group(1)
    check(
        "injection holds a task id OWNED by the caller session (adoption)",
        bool(own_c)
        and own_c == t_old
        and store.get_task(own_c)["session_id"] == "sess-R23-C",
        ctx[:300],
    )
    if own_c:
        TASK_DIRS.append(own_c)

    # ----: own-session dedup STILL resumes (pin intact) -----------
    r_same = ex.start_task(PROMPT, session_id="sess-R23-A")
    check(
        "dedup sesi-sendiri tetap resume task sendiri",
        r_same.get("dedup") is True and r_same.get("task_id") == t_old,
        json.dumps(r_same)[:200],
    )
    r_same2 = ex.start_task("  " + PROMPT.lower() + " ", session_id="sess-R23-B")
    check(
        "dedup sesi-sendiri (varian kapital/spasi) tetap resume",
        r_same2.get("dedup") is True and r_same2.get("task_id") == t_new,
        json.dumps(r_same2)[:200],
    )
    check(
        "own-session dedup does NOT write a new dedup_resumed",
        _tail_kinds(store, t_old).count("dedup_resumed") == 0
        and _tail_kinds(store, t_new).count("dedup_resumed") == 0,
        str(_tail_kinds(store, t_old)),
    )

    # ----: cross-session request_id dedup KEPT (unchanged) -------
    rc6 = ex.start_task(
        "request_id lintas sesi",
        session_id="sess-R23-M",
        request_id="req-r23-c6",
    )
    rc6b = ex.start_task(
        "request_id lintas sesi",
        session_id="sess-R23-N",
        request_id="req-r23-c6",
    )
    check(
        "same explicit request_id from another session -> resume (idempotency intact)",
        rc6b.get("dedup") is True and rc6b.get("task_id") == rc6.get("task_id"),
        json.dumps(rc6b)[:200],
    )
    TASK_DIRS.append(rc6.get("task_id", ""))

    # ----: ownership gate UNCHANGED (foreign id still refused) ----
    refused = ex.checkpoint(
        t_old,
        phase="kerja",
        note="coba checkpoint task orang",
        evidence="bukti",
        caller_session_id="sess-R23-Q",
    )
    check(
        "explicit foreign-id checkpoint still refused",
        refused.get("ok") is not True
        and "another session" in str(refused.get("error", "")),
        json.dumps(refused)[:200],
    )

    # ----: auto-create (b) UNCHANGED ----
    r_auto = ex.checkpoint(
        "",
        phase="kerja",
        note="langkah pertama",
        evidence="bukti-awal",
        caller_session_id="sess-R23-Z",
    )
    check(
        "checkpoint without task_id -> new task owned by caller (auto-create intact)",
        r_auto.get("ok") is True
        and r_auto.get("created") is True
        and store.get_task(r_auto.get("task_id", ""))["session_id"] == "sess-R23-Z",
        json.dumps(r_auto)[:200],
    )
    if r_auto.get("task_id"):
        TASK_DIRS.append(r_auto["task_id"])

    # ---- Pin versi executor 0.1.29 ----
    yaml_text = (_PARENT / "plugin.yaml").read_text(encoding="utf-8")
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in yaml_text,
        _executor_m.PLUGIN_VERSION,
    )

    # Ledger hash chain intact after all scenarios.
    ok_v, n_v, bad_v = store.ledger_verify()
    check(f"LEDGER hash chain utuh ({n_v} entri)", ok_v is True and bad_v is None)

    fails = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed")
    if fails:
        print("FAILURES:")
        for name, _c, detail in fails:
            print(f"  - {name}: {detail[:200]}")
    for tid in TASK_DIRS:
        if tid:
            shutil.rmtree(
                Path(__file__).parent.parent / "data" / "tasks" / tid,
                ignore_errors=True,
            )
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
