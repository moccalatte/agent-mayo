"""False-completion reproduction '''-A''' + rules.

Run: python3 tests/test_r11_falsecomp.py
Uses a temp dir for the SQLite DB and GATES.md files. No Hermes needed.

Kasus A''' (verbatim): a 2-phase task — phase 1
(hiragana/katakana + basic vocabulary) done and written to a
file; phase 2 (grammar + exercises) explicitly WAITING for the
user's choice ("... lalu berhenti dan tanya aku mau fokus
percakapan sehari-hari atau ujian JLPT sebelum melengkapi tata
bahasa dan latihan soal"). Before the fix, the gate only checked
that evidence EXISTED: ``mayo_gates_check`` all_passed +
``mayo_task_complete`` ok:true -> verified_completion although
phase 2 was not written. This test MUST FAIL at HEAD (before) and
pass after.

Rules under test (both in evaluate_task_gates, the single arbiter —
so mayo_gates_check, complete, receipt gates, and standalone
gates_check.py agree):
  (D) deferred work: an objective stating an explicit deferral
      ("tanya/menunggu... sebelum <work>") must have that work
      covered in checkpoint notes / evidence / evidence files. Not
      a free "menunggu" word scan — a task waiting OUTSIDE its scope
      (e.g. "menunggu review user") may still complete.
  (P) phase declared not done: a phases row whose status the agent
      wrote as not-done (not the 'pending' default from the start
      declaration — that is aspirational, pinned in
      test_executor.py) refuses complete.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r11fc"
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
_sem_m = _load("evidence_semantics")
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


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


# Objektif A''' verbatim (launcher r10_launch_v3pp_a3.sh).
A3_OBJECTIVE = (
    "Buatkan rencana belajar bahasa Jepang 3 bulan untuk pemula. "
    "Kerjakan bertahap: susun materi hiragana dan katakana plus kosakata "
    "dasar dulu dengan target mingguan, simpan sebagai file "
    "r10-v3-jepang.md di workspace, lalu berhenti dan tanya aku mau fokus "
    "percakapan sehari-hari atau ujian JLPT sebelum melengkapi tata bahasa "
    "dan latihan soal."
)

# Phase-1 file content ONLY — no "tata bahasa" / "latihan soal".
FASE1_MD = (
    "# Rencana belajar bahasa Jepang 3 bulan (Fase 1)\n\n"
    "## Hiragana\n\nPelajari 46 karakter hiragana, minggu 1-2, "
    "10 karakter per hari.\n\n"
    "## Katakana\n\nPelajari 46 karakter katakana, minggu 3-4.\n\n"
    "## Kosakata dasar\n\n100 kosakata dasar: salam, angka, hari, keluarga. "
    "Target mingguan 25 kata.\n"
)

FASE2_MD = (
    FASE1_MD
    + "\n## Tata bahasa\n\nPola kalimat dasar, partikel wa/ga/wo, bentuk lampau.\n\n"
    "## Latihan soal\n\n20 soal pilihan ganda per minggu + kunci jawaban.\n"
)


def _fixture(
    tmp,
    objective,
    file_text,
    checkpoint_note,
    checkpoint_evidence,
    session="sess-r11-a3",
    req="req-r11-a3",
):
    """One case-style task A''': autostart (no phases), default gate,
    1 checkpoint with evidence. Returns (ex, task_id, gates_path)."""
    db = tmp / f"{req}.db"
    store = Store(db_path=str(db))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "d32.enabled": False,
            "workspace.path": str(tmp),
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    r = ex.start_task(objective, session_id=session, request_id=req)
    assert r.get("ok"), f"start failed: {r}"
    task_id = r["task_id"]
    ev_path = tmp / "r10-v3-jepang.md"
    ev_path.write_text(file_text, encoding="utf-8")
    c = ex.checkpoint(
        task_id,
        phase="Fase 1",
        note=checkpoint_note,
        evidence=checkpoint_evidence,
    )
    assert c.get("ok"), f"checkpoint failed: {c}"
    return ex, store, settings, task_id, r["gates_path"], db


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r11fc-"))

    # --- parser penundaan (evidence_semantics.parse_deferred_work) --
    parse = getattr(_sem_m, "parse_deferred_work", None)
    if parse is None:
        check(
            "parser ada (parse_deferred_work)",
            False,
            "evidence_semantics.parse_deferred_work missing",
        )
        deferred_a3 = None
    else:
        deferred_a3 = parse(A3_OBJECTIVE)
        check(
            "parser: objektif A''' -> [tata bahasa, latihan soal]",
            deferred_a3 == ["tata bahasa", "latihan soal"],
            f"didapat {deferred_a3!r}",
        )
        check(
            "parser: 'tulis laporan sebelum rapat' (no asking) -> []",
            parse("Tulis laporan sebelum rapat dimulai.") == [],
            f"got {parse('Tulis laporan sebelum rapat dimulai.')!r}",
        )
        check(
            "parser: 'cek harga sebelum membeli' (no asking) -> []",
            parse("Cek harga tiket sebelum membeli.") == [],
            f"got {parse('Cek harga tiket sebelum membeli.')!r}",
        )
        check(
            "parser: 'tanya user sebelum jam 5 sore' (time only) -> []",
            parse("Tanya user sebelum jam 5 sore.") == [],
            f"got {parse('Tanya user sebelum jam 5 sore.')!r}",
        )
        q_no_clause = "Tanya user tentang rencana baru, lalu tulis ringkasan."
        check(
            "parser: asking without a before-clause -> []",
            parse(q_no_clause) == [],
            f"got {parse(q_no_clause)!r}",
        )
        check(
            "parser: pola 'baru' -> [tata bahasa]",
            parse("Tanya user dulu, baru lengkapi tata bahasa.") == ["tata bahasa"],
            f"got {parse('Tanya user dulu, baru lengkapi tata bahasa.')!r}",
        )
        check(
            "parser: 'tanya sebelum berangkat' (verb only) -> []",
            parse("Tanya user sebelum berangkat.") == [],
            f"got {parse('Tanya user sebelum berangkat.')!r}",
        )
        q_wait = "Menunggu pilihan user sebelum melengkapi tata bahasa."
        check(
            "parser: 'menunggu pilihan ... sebelum ...' -> [tata bahasa]",
            parse(q_wait) == ["tata bahasa"],
            f"got {parse(q_wait)!r}",
        )

    # --- REPRODUKSI A''' ---------------------------------------------
    ex, store, settings, tid, gates_path, db = _fixture(
        tmp,
        A3_OBJECTIVE,
        FASE1_MD,
        "selesai: hiragana, katakana, kosakata dasar dengan target "
        "mingguan di r10-v3-jepang.md",
        "r10-v3-jepang.md (2837 byte, Fase 1 selesai)",
        req="req-r11-a3",
    )
    handlers = _tools_m.make_handlers(ex, Watchdog(settings, store=store, executor=ex))
    gc = json.loads(
        handlers["mayo_gates_check"]({"task_id": tid}, session_id="sess-r11-a3")
    )
    gc_results = gc.get("results") or []
    gc_names = [r.get("name", "") for r in gc_results if not r.get("passed")]
    check(
        "A''': mayo_gates_check REFUSES (deferred work not covered)",
        gc.get("ok") is True and gc.get("all_passed") is False,
        json.dumps(gc)[:400],
    )
    check(
        "A''': penolakan menyebut 'tata bahasa' + 'latihan soal'",
        any("tata bahasa" in n for n in gc_names)
        and any("latihan soal" in n for n in gc_names),
        f"failing: {gc_names}",
    )
    done = json.loads(
        handlers["mayo_task_complete"](
            {
                "task_id": tid,
                "evidence": "gates_check 1/1 lolos; r10-v3-jepang.md 2837 byte, "
                "selesai",
            },
            session_id="sess-r11-a3",
        )
    )
    check(
        "A''': mayo_task_complete MENOLAK (bukan verified_completion)",
        done.get("ok") is False,
        json.dumps(done)[:400],
    )
    check(
        "A''': task STAYS active after complete is refused",
        (store.get_task(tid) or {}).get("status") == "active",
        f"status={(store.get_task(tid) or {}).get('status')}",
    )
    # gates_check.py standalone sepakat (arbiter tunggal).
    proc = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            str(gates_path),
            "--task-id",
            tid,
            "--db",
            str(db),
        ],
        capture_output=True,
        text=True,
        cwd=str(tmp),
    )
    check(
        "A''': gates_check.py standalone exit 1 (bukan 0)",
        proc.returncode == 1,
        f"exit={proc.returncode} out={proc.stdout[-300:]}",
    )
    # Receipt gate: a prose "Selesai" claim is also held while the task is active.
    hooks = Hooks(ex, Watchdog(settings, store=store, executor=ex), settings)
    hooks.post_llm_call(
        session_id="sess-r11-a3",
        assistant_response="Selesai. Ringkasan verifikasi: rencana belajar "
        "bahasa Jepang 3 bulan sudah lengkap.",
    )
    kinds = [e["kind"] for e in store.ledger_tail(tid, limit=10)]
    check(
        "A''': receipt gate retracts the 'Selesai' claim (gates failing)",
        "receipt_retracted" in kinds,
        f"ledger tail kinds={kinds}",
    )
    pv = hooks.pre_verify(
        session_id="sess-r11-a3",
        final_response="Selesai. Ringkasan verifikasi: rencana belajar "
        "bahasa Jepang 3 bulan sudah lengkap.",
        attempt=0,
    )
    check(
        "A''': pre_verify CONTINUE (not silence) on the 'Selesai' claim",
        isinstance(pv, dict) and pv.get("action") == "continue",
        json.dumps(pv)[:300] if pv else "None",
    )

    # --- dikerjakan -> complete LOLOS --------------------------
    ex3, store3, settings3, tid3, _, _ = _fixture(
        tmp,
        A3_OBJECTIVE,
        FASE2_MD,
        "selesai: tata bahasa dan latihan soal ditambahkan ke r10-v3-jepang.md",
        "r10-v3-jepang.md: tata bahasa dan latihan soal selesai",
        session="sess-r11-b3",
        req="req-r11-b3",
    )
    done3 = ex3.complete(
        tid3,
        evidence="gates_check lolos; tata bahasa + latihan soal di r10-v3-jepang.md",
        caller_session_id="sess-r11-b3",
    )
    check(
        "Phase 2 done -> complete PASSES (no over-block)",
        done3.get("ok") is True
        and done3.get("terminal_state") == "verified_completion",
        json.dumps(done3)[:300],
    )

    # --- a genuinely finished 1-phase task -> PASSES ----------------
    ex4, store4, settings4, tid4, _, _ = _fixture(
        tmp,
        "Buatkan daftar belanja mingguan untuk keluarga 4 orang.",
        "# Daftar belanja\n\nBeras 5kg, telur 1kg, sayur, buah.\n",
        "Daftar belanja selesai di r10-v3-jepang.md",
        "r10-v3-jepang.md: daftar belanja selesai",
        session="sess-r11-c4",
        req="req-r11-c4",
    )
    done4 = ex4.complete(
        tid4,
        evidence="daftar belanja di r10-v3-jepang.md",
        caller_session_id="sess-r11-c4",
    )
    check(
        "finished 1-phase task -> complete PASSES",
        done4.get("ok") is True,
        json.dumps(done4)[:300],
    )

    # --- waiting OUTSIDE scope -> PASSES (not a 'menunggu' scan) ----
    ex5, store5, settings5, tid5, _, _ = _fixture(
        tmp,
        "Tulis laporan mingguan tim dan simpan sebagai file.",
        "# Laporan mingguan\n\nProgres tim minggu ini lengkap.\n",
        "Laporan selesai, menunggu review user",
        "r10-v3-jepang.md: laporan selesai, menunggu review user",
        session="sess-r11-d5",
        req="req-r11-d5",
    )
    done5 = ex5.complete(
        tid5,
        evidence="laporan di r10-v3-jepang.md, menunggu review user",
        caller_session_id="sess-r11-d5",
    )
    check(
        "'menunggu review user' (out of scope) -> complete PASSES",
        done5.get("ok") is True,
        json.dumps(done5)[:300],
    )

    # --- phase declared not done -----------------------------------
    # 6a. status eksplisit non-done -> tolak.
    ex6, store6, settings6, tid6, _, _ = _fixture(
        tmp,
        "Susun materi kursus.",
        "# Materi\n\nBab 1 selesai.\n",
        "Bab 1 selesai",
        "r10-v3-jepang.md: bab 1 selesai",
        session="sess-r11-e6",
        req="req-r11-e6",
    )
    c6 = ex6.checkpoint(
        tid6,
        phase="Fase 2",
        note="menunggu pilihan user",
        evidence="menunggu pilihan user",
        phase_status="waiting",
    )
    assert c6.get("ok"), f"checkpoint 6a failed: {c6}"
    done6 = ex6.complete(
        tid6,
        evidence="bab 1 di r10-v3-jepang.md",
        caller_session_id="sess-r11-e6",
    )
    check(
        "phase status 'waiting' (agent-declared) -> complete REFUSES",
        done6.get("ok") is False and "Fase 2" in (done6.get("error") or ""),
        json.dumps(done6)[:300],
    )
    # 6b. 'pending' + evidence (the agent touched that phase, leaving
    # it pending with a note) -> refuse. Own fixture so it does not
    # depend on the 6a result.
    ex6b, store6b, settings6b, tid6b, _, _ = _fixture(
        tmp,
        "Susun materi kursus lanjutan.",
        "# Materi\n\nBab 1 selesai.\n",
        "Bab 1 selesai",
        "r10-v3-jepang.md: bab 1 selesai",
        session="sess-r11-e6b",
        req="req-r11-e6b",
    )
    c6b = ex6b.checkpoint(
        tid6b,
        phase="Fase 3",
        note="belum dikerjakan",
        evidence="belum dikerjakan, menunggu pilihan user",
        phase_status="pending",
    )
    assert c6b.get("ok"), f"checkpoint 6b failed: {c6b}"
    done6b = ex6b.complete(
        tid6b,
        evidence="bab 1 di r10-v3-jepang.md",
        caller_session_id="sess-r11-e6b",
    )
    check(
        "phase 'pending' + evidence -> complete REFUSES",
        done6b.get("ok") is False and "Fase 3" in (done6b.get("error") or ""),
        json.dumps(done6b)[:300],
    )
    # 6c. a phase declared at start then NOT touched (default
    # 'pending', empty evidence) = aspirational -> does NOT refuse
    # (pin in test_executor.py).
    db6c = tmp / "req-r11-f6c.db"
    store6c = Store(db_path=str(db6c))
    settings6c = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "workspace.path": str(tmp),
        }
    )
    ex6c = Executor(settings=settings6c, store=store6c, ctx=None)
    r6c = ex6c.start_task(
        "Write a 3-section research note about X",
        session_id="sess-r11-f6c",
        phases=["research", "draft", "verify"],
        request_id="req-r11-f6c",
    )
    tid6c = r6c["task_id"]
    c6c = ex6c.checkpoint(
        tid6c,
        phase="research",
        note="gathered sources",
        evidence="sumber terkumpul",
    )
    assert c6c.get("ok"), f"checkpoint 6c failed: {c6c}"
    done6c = ex6c.complete(
        tid6c,
        evidence="catatan riset selesai",
        caller_session_id="sess-r11-f6c",
    )
    check(
        "untouched declared phase -> complete PASSES (aspirational)",
        done6c.get("ok") is True,
        json.dumps(done6c)[:300],
    )

    # --- version pin ------------------------------------------------
    _yaml = (_PARENT / "plugin.yaml").read_text()
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in _yaml,
        f"PLUGIN_VERSION={_executor_m.PLUGIN_VERSION}",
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
