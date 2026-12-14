#!/usr/bin/env python3
"""— missing_task_files: files referenced by non-terminal tasks
but not on disk.

Root cause of the missing weekly disk-check script: test artifacts
deleted by a cleanup (WIB, recorded in a coord log) — NOT Hermes
cleaning the workspace and NOT a mysterious process. Safety net:
before any artifact cleanup/deletion, sweep active/paused/blocked
tasks and report referenced-but-missing paths (gates_path +
checkpoint text + phase evidence). Read-only.

Also pins the _missing_evidence_path -> _iter_evidence_paths
refactor (no behaviour change: stays green in the executor suite).

Run: python3 tests/test_wb_task_files.py
Uses a temp dir for the SQLite DB + temp files. No Hermes needed.
"""

import importlib.util
import sys
import tempfile
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_wb19"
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

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog
missing_task_files = _executor_m.missing_task_files
_missing_evidence_path = _executor_m._missing_evidence_path

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-wb19-"))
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
    _wd = Watchdog(settings, store=store, executor=ex)

    # WB19-1: the refactor does not change _missing_evidence_path.
    gone = str(tmp / "tidak-ada-wb19.md")
    check(
        "WB19-1 _missing_evidence_path tetap menemukan path hilang",
        _missing_evidence_path(f"Berkas ditulis di {gone}") == gone,
        gone,
    )
    here = tmp / "ada-wb19.md"
    here.write_text("isi bukti", encoding="utf-8")
    check(
        "WB19-2 _missing_evidence_path silent for an existing path",
        _missing_evidence_path(f"Berkas ditulis di {here}") is None,
        str(here),
    )

    # Task A (active): checkpoint evidence names a missing script
    # (a replica of the grant-hash leak incident) + one existing file.
    r = ex.start_task(
        "Tugas A dengan skrip hilang",
        session_id="sess-WB19",
        phases=["kerja"],
        verification="bukti ada",
    )
    assert r.get("ok") is True, str(r)[:200]
    tA = r["task_id"]
    script_gone = str(tmp / "cek-disk-mingguan.sh")
    c = ex.checkpoint(
        tA,
        phase="kerja",
        note="skrip ditulis",
        evidence=f"Skrip cek disk di {script_gone} dan catatan di {here}",
        caller_session_id="sess-WB19",
    )
    assert c.get("ok") is True, str(c)[:200]

    # Task B (active): all files exist -> not reported.
    r2 = ex.start_task(
        "Tugas B semua berkas ada",
        session_id="sess-WB19",
        phases=["kerja"],
        verification="bukti ada",
    )
    tB = r2["task_id"]
    ex.checkpoint(
        tB,
        phase="kerja",
        note="semua ada",
        evidence=f"Catatan di {here}",
        caller_session_id="sess-WB19",
    )

    out = missing_task_files(store)
    check(
        "WB19-3 checked counts non-terminal tasks",
        out.get("checked", 0) >= 2,
        str(out.get("checked")),
    )
    flagged = {f["task_id"]: f for f in out.get("tasks_with_missing", [])}
    check(
        "WB19-4 task A reported with the missing script",
        tA in flagged and script_gone in flagged[tA]["missing"],
        str(flagged),
    )
    check(
        "WB19-5 task B not reported",
        tB not in flagged,
        str(flagged),
    )
    check(
        "WB19-6 daftar missing unik memuat skrip hilang",
        script_gone in out.get("missing", []),
        str(out.get("missing")),
    )

    # WB19-7: gates_path hilang ikut dilaporkan.
    store.conn.execute("UPDATE tasks SET gates_path=? WHERE id=?", (gone, tB))
    store.conn.commit()
    out2 = missing_task_files(store)
    flagged2 = {f["task_id"]: f for f in out2.get("tasks_with_missing", [])}
    check(
        "WB19-7 gates_path hilang dilaporkan",
        tB in flagged2 and gone in flagged2[tB]["missing"],
        str(flagged2),
    )

    # WB19-8: a terminal (abandoned) task is not swept.
    ex.abandon(tB, "selesai tes", caller_session_id="sess-WB19")
    out3 = missing_task_files(store)
    flagged3 = {f["task_id"]: f for f in out3.get("tasks_with_missing", [])}
    check(
        "WB19-8 abandoned task not swept (its gates_path not reported)",
        tB not in flagged3,
        str(flagged3),
    )

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
