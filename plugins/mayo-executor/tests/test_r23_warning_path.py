#!/usr/bin/env python3
"""— tighten the path-warning heuristic.

Run: python3 tests/test_r23_warning_path.py
Uses a temp dir for the SQLite DB. No Hermes needed.

Evidence: 5 false positives — "/Rabu/Minggu", "/B/C/D", "/3/4",
"/lalapan/sambal", "/exampleaccount/status/…" (a real URL path).
Warning-only; the checkpoint still records.

New rule: warn ONLY when the path candidate looks like a local
filesystem path — starts with `/home/` or `/tmp/` or `~/` or
contains `.md`/`.txt`/`.json` OR a `vault/` pattern — and is NOT a
URL (contains `://` or starts with `http`) and NOT a short single
segment (`/X/Y` with components <= 2 letters, no extension). When
in doubt -> do NOT warn (better to lose 1 true warning than 5 false
positives). An existing disk path still gets no warning; prose
without a path still gets no warning (pin).
"""

import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r23w"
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

RESULTS = []
TASK_DIRS = []

# 5 false positives (verbatim from the operator log).
FALSE_POSITIVES = [
    "Jadwal Senin/Rabu/Minggu sudah dibuat",
    "Pilihan A/B/C/D sudah ditulis",
    "Latihan 2/3/4 kali per minggu",
    "Menu /lalapan/sambal sudah dicatat",
    "Lihat exampleaccount/status/1234567890123456789 untuk detail",
]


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
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    return ex, wd, store, settings


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r23w-test-"))
    ex, wd, store, _s = _new_env(tmp)
    missing = _executor_m._missing_evidence_path

    r = ex.start_task(
        "tugas warning path",
        session_id="sess-R23-W",
        request_id="req-r23-warn",
    )
    t = r.get("task_id", "")
    assert r.get("ok") and t, json.dumps(r)[:200]
    TASK_DIRS.append(t)

    def _ckpt(evidence):
        return ex.checkpoint(
            t,
            phase="kerja",
            note="bukti",
            evidence=evidence,
            caller_session_id="sess-R23-W",
        )

    # ----: 5 false positives -> no warning ------------------------
    for _i, ev in enumerate(FALSE_POSITIVES, start=1):
        res = _ckpt(ev)
        check(
            f"false positive without warning: {ev[:40]!r}",
            res.get("ok") is True and "warning" not in res,
            json.dumps(res)[:200],
        )
        check(
            "helper langsung -> None",
            missing(ev) is None,
            repr(missing(ev)),
        )

    # ----: nonexistent local path -> warning stays ----------------
    home_missing = "/home/user/vault/kerangka-tidak-ada-r23.md"
    res = _ckpt(f"Berkas ditulis di {home_missing}")
    check(
        "path /home/user/vault/... tak-ada -> warning tetap",
        res.get("ok") is True and "warning" in res and home_missing in res["warning"],
        json.dumps(res)[:300],
    )
    tmp_missing = str(tmp / "tidak-ada-r23.md")
    res = _ckpt(f"Berkas ditulis di {tmp_missing}")
    check(
        "path /tmp/... tak-ada -> warning tetap",
        res.get("ok") is True and "warning" in res and tmp_missing in res["warning"],
        json.dumps(res)[:300],
    )
    tilde_missing = "~/vault/tidak-ada-r23.md"
    res = _ckpt(f"Berkas ditulis di {tilde_missing}")
    check(
        "path ~/vault/... tak-ada -> warning tetap",
        res.get("ok") is True and "warning" in res,
        json.dumps(res)[:300],
    )
    vault_missing = "/data/vault/notes/tidak-ada-r23.txt"
    res = _ckpt(f"Berkas ditulis di {vault_missing}")
    check(
        "path mengandung vault/ + .txt tak-ada -> warning tetap",
        res.get("ok") is True and "warning" in res,
        json.dumps(res)[:300],
    )

    # ----: path exists on disk -> no warning ----------------------
    real = tmp / "ada-r23.md"
    real.write_text("isi bukti", encoding="utf-8")
    res = _ckpt(f"Berkas ditulis di {real}")
    check(
        "path exists on disk -> no warning",
        res.get("ok") is True and "warning" not in res,
        json.dumps(res)[:300],
    )

    # ----: prose without a path -> no warning (pin) ---------------
    res = _ckpt("Hasil diskusi dengan tim, tanpa berkas")
    check(
        "prose without a path -> no warning",
        res.get("ok") is True and "warning" not in res,
        json.dumps(res)[:300],
    )

    # ----: whole URL -> no warning (pin) --------------------------
    res = _ckpt(
        "Lihat https://x.com/exampleaccount/status/1234567890123456789 untuk detail"
    )
    check(
        "whole URL -> no warning",
        res.get("ok") is True and "warning" not in res,
        json.dumps(res)[:300],
    )

    # ----: short segment without extension -> no warning -----------
    res = _ckpt("Rute ab/cd sudah dicatat")
    check(
        "short single segment (/ab/cd) -> no warning",
        res.get("ok") is True and "warning" not in res,
        json.dumps(res)[:300],
    )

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
