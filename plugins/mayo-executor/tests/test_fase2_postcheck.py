#!/usr/bin/env python3
"""anti false-done (the user's mandate).

Run: python3 tests/test_fase2_postcheck.py
- false-prose checkpoint -> reconciled, not verified, no success lesson
- nonexistent evidence path -> complete refused by postcheck
- objective path derived into an evidence gate; file not created ->
  refused
- file only touched (old content) -> refused by baseline
- cited artifact fresh+substantive -> verified (even the default gate)
- chat answer without an artifact -> reconciled (not refused)
- artifact claim without task/evidence -> pre_verify CONTINUE;
  yesterday history + honest negation pass
- reconciliation with a real artifact -> verified + lesson allowed
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_f2"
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
    tmp = Path(tempfile.mkdtemp(prefix="mayo-f2t-"))
    ws = tmp / "workspace"
    ws.mkdir()
    store = Store(db_path=str(tmp / "t.db"))
    settings = Settings(
        overrides={
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "lessons.enabled": True,
            "workspace.path": str(ws),
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    n = [0]

    def task(obj, sess=None, **kw):
        n[0] += 1
        r = ex.start_task(obj + f" [f2-{n[0]}]", session_id=sess or f"s-{n[0]}", **kw)
        assert r.get("ok"), r
        return r["task_id"], sess or f"s-{n[0]}"

    # prosa palsu
    tid, sess = task("Tuliskan daftar belanja ke berkas lalu laporkan")
    ex.checkpoint(
        tid,
        phase="EXECUTE",
        note="ditulis",
        evidence="berkas daftar.txt 512 byte berisi beras telur",
        caller_session_id=sess,
    )
    r = ex.complete(
        tid, evidence="gates lulus; daftar.txt terverifikasi", caller_session_id=sess
    )
    kinds = [x["kind"] for x in store.ledger_tail(tid, limit=30)]
    check(
        "false prose -> reconciled not verified",
        r.get("ok") and r.get("terminal_state") == "reconciled_completion",
        json.dumps(r)[:200],
    )
    check(
        "postcheck_downgrade + lesson_skipped_unverified ledgered",
        "postcheck_downgrade" in kinds and "lesson_skipped_unverified" in kinds,
        str(kinds),
    )
    check("no success lesson recorded", "lesson_recorded" not in kinds, str(kinds))
    # nonexistent path
    tid, sess = task("Simpan ringkasan rapat ke berkas arsip")
    fake = str(tmp / "tidak-ada-xyz.md")
    ex.checkpoint(
        tid,
        phase="EXECUTE",
        note="disimpan",
        evidence=f"{fake} berisi ringkasan lengkap",
        caller_session_id=sess,
    )
    r = ex.complete(
        tid, evidence=f"berkas {fake} sudah diperiksa", caller_session_id=sess
    )
    check(
        "missing evidence path refused by postcheck",
        not r.get("ok")
        and "postcheck" in (r.get("error") or "")
        and store.get_task(tid)["status"] == "active",
        json.dumps(r)[:200],
    )
    # derive path objective
    target = ws / "catatan-f23.md"
    tid, sess = task(f"Tuliskan daftar obat ke berkas {target} lalu laporkan")
    gates = json.loads(store.get_task(tid)["gates_json"])
    check(
        "evidence gate derived from the objective",
        any(g["name"].startswith("evidence exists:") for g in gates),
        str(gates),
    )
    ex.checkpoint(
        tid,
        phase="EXECUTE",
        note="ditulis",
        evidence=f"{target} lengkap",
        caller_session_id=sess,
    )
    r = ex.complete(tid, evidence=f"{target} terverifikasi", caller_session_id=sess)
    check("target file not created -> refused", not r.get("ok"), json.dumps(r)[:200])
    # touch only
    p = ws / "catatan-f24.md"
    p.write_text("Isi lama catatan yang tidak pernah diperbarui sama sekali.\n")
    old = time.time() - 86400 * 7
    os.utime(p, (old, old))
    tid, sess = task(
        "Perbarui catatan dengan data terbaru", evidence_paths=["catatan-f24.md"]
    )
    os.utime(p, None)
    ex.checkpoint(
        tid,
        phase="EXECUTE",
        note="diperbarui",
        evidence="catatan-f24.md data terbaru",
        caller_session_id=sess,
    )
    r = ex.complete(
        tid, evidence="catatan-f24.md sudah diperbarui", caller_session_id=sess
    )
    check(
        "touch mtime old content refused by baseline",
        not r.get("ok") and "unchanged since task start" in (r.get("error") or ""),
        json.dumps(r)[:200],
    )
    # real cited artifact, default gate
    p = ws / "hasil-f25.md"
    tid, sess = task("Buatkan hasil kerja lalu laporkan")
    p.write_text("Hasil kerja substantif berisi rincian lengkap pekerjaan.\n")
    ex.checkpoint(
        tid, phase="EXECUTE", note="jadi", evidence=str(p), caller_session_id=sess
    )
    r = ex.complete(tid, evidence=f"berkas {p} terverifikasi", caller_session_id=sess)
    check(
        "artefak terbaca ulang -> verified",
        r.get("ok")
        and r.get("terminal_state") == "verified_completion"
        and r.get("postcheck", {}).get("artifacts"),
        json.dumps(r)[:200],
    )
    # chat without an artifact
    tid, sess = task("Jelaskan perbedaan gula aren dan gula pasir")
    ex.checkpoint(
        tid,
        phase="EXECUTE",
        note="dijelaskan",
        evidence="penjelasan disampaikan ke user",
        caller_session_id=sess,
    )
    r = ex.complete(
        tid, evidence="penjelasan disampaikan; tanpa berkas", caller_session_id=sess
    )
    check(
        "honest chat -> reconciled, not refused",
        r.get("ok") and r.get("terminal_state") == "reconciled_completion",
        json.dumps(r)[:200],
    )
    # claim without a task
    v = hooks.pre_verify(
        session_id="s-f27a",
        attempt=0,
        final_response="File catatan.md sudah diperbarui dengan data terbaru.",
    )
    check(
        "false file claim without task/evidence -> CONTINUE",
        bool(v) and v.get("action") == "continue",
        str(v)[:160],
    )
    v = hooks.pre_verify(
        session_id="s-f27b",
        attempt=0,
        final_response="Kemarin, 11 Desember 2026, file catatan.md sudah diperbarui.",
    )
    check("dated history passes", v is None, str(v)[:160])
    tid, sess = task("Buatkan catatan negasi jujur")
    v = hooks.pre_verify(
        session_id=sess,
        attempt=0,
        final_response="Belum selesai, catatan belum tersimpan.",
    )
    check("honest negation passes", v is None, str(v)[:160])
    # rekonsiliasi artefak nyata -> verified
    p = ws / "hasil-f28.md"
    tid, sess = task("Tuliskan daftar bawaan lalu kabari isinya")
    p.write_text("Daftar bawaan: tikar, bekal, air minum, payung, kantong.\n")
    ex.checkpoint(
        tid, phase="EXECUTE", note="ditulis", evidence=str(p), caller_session_id=sess
    )
    v = hooks.pre_verify(
        session_id=sess,
        attempt=0,
        final_response="Selesai. Daftar sudah ditulis dan isinya lengkap.",
    )
    t = store.get_task(tid)
    check(
        "rekonsiliasi + artefak nyata -> verified",
        t["status"] == "done" and t["terminal_state"] == "verified_completion",
        f"{t['status']}/{t['terminal_state']} v={v}",
    )
    fails = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
