#!/usr/bin/env python3
"""— gates_check does not trust params.session_id.

 already refused a foreign id WHEN the caller is known (kwargs).
The remaining hole: `_session_id(kwargs, params)` used params as a
fallback — the agent PROVABLY copied a session_id from find results
into params and diverted a tool to another session (mayo-core:
kwargs win over params). The mayo_gates_check schema does not even
declare session_id, so that value in params can only come from the
agent copying it. gates_check reads the caller ONLY from kwargs
(harness); no kwargs = operator (allowed, as before).

Semantics pinned here (reason at each check):
  - foreign kwargs + params.session_id = owner -> STILL REFUSED
    (params must not divert; this is the point).
  - owner kwargs -> evaluated (old behaviour).
  - no kwargs + no params -> operator -> evaluated (old).
  - no kwargs + foreign params -> operator -> evaluated: without
    kwargs there is no trustworthy agent identity, so the call is
    treated as the operator — params is NEVER used as agent
    identity. (The old behaviour in this case was refuse; this
    change is deliberate + recorded: agent identity comes only from
    the host.)

Run: python3 tests/test_wb_gates_spoof.py
Uses a temp dir for the SQLite DB. No Hermes needed.
"""

import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_wb17"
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
_tools_m = _load("tools")

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-wb17-"))
    store = Store(db_path=str(tmp / "test.db"))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "loopbreak.enabled": True,
            "grantstall.enabled": True,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    handlers = _tools_m.make_handlers(ex, wd)

    r = ex.start_task(
        "Tugas milik sesi B",
        session_id="sess-WB-B",
        phases=["kerja"],
        verification="bukti ada",
    )
    assert r.get("ok") is True, json.dumps(r)[:200]
    tB = r["task_id"]
    ex.checkpoint(
        tB,
        phase="kerja",
        note="bukti gate",
        evidence="bukti-gate-B",
        caller_session_id="sess-WB-B",
    )

    # WB17-1: foreign kwargs + params.session_id = owner -> REFUSED.
    g1 = json.loads(
        handlers["mayo_gates_check"](
            {"task_id": tB, "session_id": "sess-WB-B"},
            session_id="sess-WB-A",
        )
    )
    check(
        "WB17-1 gates_check foreign kwargs + owner params REFUSED",
        g1.get("ok") is False
        and "task belongs to another session" in g1.get("error", ""),
        json.dumps(g1)[:200],
    )

    # WB17-2: owner kwargs -> evaluated (old behaviour).
    g2 = json.loads(
        handlers["mayo_gates_check"]({"task_id": tB}, session_id="sess-WB-B")
    )
    check(
        "WB17-2 gates_check kwargs pemilik dievaluasi",
        g2.get("ok") is True and "all_passed" in g2,
        json.dumps(g2)[:200],
    )

    # WB17-3: no kwargs + no params -> operator -> evaluated.
    g3 = json.loads(handlers["mayo_gates_check"]({"task_id": tB}))
    check(
        "WB17-3 gates_check without a session (operator) evaluated",
        g3.get("ok") is True and "all_passed" in g3,
        json.dumps(g3)[:200],
    )

    # WB17-4: no kwargs + foreign params -> operator -> evaluated
    # (params bukan identitas agen; tercatat sebagai perubahan
    # deliberate change from the old behaviour refusing this case).
    g4 = json.loads(
        handlers["mayo_gates_check"]({"task_id": tB, "session_id": "sess-WB-A"})
    )
    check(
        "WB17-4 gates_check no kwargs + foreign params = operator",
        g4.get("ok") is True and "another session" not in g4.get("error", ""),
        json.dumps(g4)[:200],
    )

    # WB17-5: foreign kwargs + empty params -> REFUSED (regression).
    g5 = json.loads(
        handlers["mayo_gates_check"]({"task_id": tB}, session_id="sess-WB-A")
    )
    check(
        "gates_check foreign kwargs REFUSED",
        g5.get("ok") is False
        and "task belongs to another session" in g5.get("error", ""),
        json.dumps(g5)[:200],
    )

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
