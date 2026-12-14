#!/usr/bin/env python3
"""No-hash sweep for grant flows.

Run: python3 tests/test_grant_no_hash_r10.py
Uses temp dirs for both SQLite DBs. No Hermes needed.

What failed live (the grant-hash leak incident, sesi a live session):
  * observe ask->block message carried the FULL 64-hex grant hash +
    the literal `grant_cli.py grant --tool X --hash <hash>` command as
    the tool result (state.db row 24123/24134) — the agent quoted both
    hashes verbatim into its final answer (row 24142).
  * The executor AMPLIFIED it: grant_request returned args_hash +
    operator_text (full hash + command), status returned raw
    pending_grant rows (args_hash) + grant_explanation.operator_text,
    complete refusal carried #hash, the GRANT-STALL injection carried
    short hash + operator_text, the loop-break stop message TOLD the
    agent to "report its tool + hash", and the skill told it to tell
    the user "EXACTLY which grant is needed (tool + hash)".
  * 's user_text/operator_text split did NOT prevent the leak:
    operator_text reached the agent through tool results, and the
    block message itself was the first carrier.

Rule enforced here: NO string shaped like a grant hash — the
full args_hash, or ANY prefix >= 8 hex chars of it — and NO
"grant_cli.py" may appear in ANY payload the agent reads: tool
results, hook context injections, error/hint strings, tool schemas,
skill text. The hash lives only in operator-only surfaces: the DB
columns, `grants --summary` / `grant show` / `grant-resolve` CLI
output. The agent sees only the opaque "req-N" reference.

Coverage (*):
    observe_call_hash reproduces the two LIVE the grant-hash leak incident hashes from
    the
         exact live call args (pins the server-side recompute).
    Sweep of every agent-visible payload (new code): zero
         forbidden tokens.
    Opaque references still present (req-N) where the agent needs
         a handle (complete refusal, stall, grant_request, status).
    Operator-only surfaces STILL carry the hash (CLI, DB).
    Hook discriminator without the message hash: deny -> no row;
         ask->block + args -> row with recomputed hash; old-format
         message + no args -> fallback extraction.
    Pre-fix reproduction: the SAME sweep FAILS on reconstructed
         old payloads (old block message + old operator_text) — i.e.
         this test would have caught the grant-hash leak incident leak on HEAD code.
    Observe audit/grant tools: no args_hash / rule_key / call_hash
         in agent tool outputs.
    Version pins: executor 0.1.26, observe 0.3.17 (fold history:
  observe rose to 0.3.11, then 0.3.12; Tier 1+2: observe to 0.3.17,
  executor to 0.1.26; pins updated in the pre-deploy fold, not by
  the builder).
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_OBS_SRC = _PARENT.parent / "mayo-observe"
_PKG = "mayo_executor_pkg_r10"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns

# Observe package via symlink (dir name has a hyphen, like test_observe).
_TMP_OBS = Path(tempfile.mkdtemp(prefix="mayo-observe-r10-"))
_OBS_PKG = _TMP_OBS / "mayo_observe"
os.symlink(_OBS_SRC, _OBS_PKG)
sys.path.insert(0, str(_TMP_OBS))

from mayo_observe import engine as _obs_engine_m  # noqa: E402
from mayo_observe import tools as _obs_tools_m  # noqa: E402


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
_loopbreak_m = _load("loopbreak")
_cli_m = _load("cli")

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


# --- Live the grant-hash leak incident values (the live database rows) ---
HASH_CRON = "39c152b330f6492d311e405b06a61f2d9f445a366489da74e2194a95e39aa190"
HASH_TERM = "f60f148577e327ec0326256aff972b8507dd41a1eeef7a075c1e3222e5df4ff5"
CRON_ARGS_LIVE = {"action": "list"}
TERM_CMD = (
    'date; echo "---TZ---"; cat /etc/timezone 2>/dev/null; timedatectl '
    '2>/dev/null | head -5; echo "---CRONTAB---"; which crontab; '
    'crontab -l 2>&1; echo "---CROND---"; ps aux 2>/dev/null | grep -i '
    "cron | grep -v grep"
)
TERM_ARGS_LIVE = {"command": TERM_CMD, "timeout": 30}
HASHES = [HASH_CRON, HASH_TERM]


def forbidden_tokens():
    """Full hash + every prefix >= 8 chars + the grant command name."""
    toks = ["grant_cli.py"]
    for h in HASHES:
        toks.append(h)
        toks.append(h[:12])
        toks.append(h[:8])
    return toks


def violations(text, where=""):
    """Forbidden tokens present in text (JSON-serialized if needed)."""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, default=str)
    return [(where, t) for t in forbidden_tokens() if t in text]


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


def _new_engine(tmp, tag="mayo-observe"):
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(
        parents=True, exist_ok=True
    )
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    plugdir = tmp / tag
    shutil.copytree(
        _OBS_SRC,
        plugdir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    # Smart auto-approve (observe 0.3.17) would allow cronjob list;
    # this test pins the ask->block hash-leak surfaces, so it runs
    # with the kill switch off (pre-0.3.17 behaviour).
    _pol_path = plugdir / "policy.json"
    _pol = json.loads(_pol_path.read_text(encoding="utf-8"))
    _pol.setdefault("auto_approve", {})["enabled"] = False
    _pol_path.write_text(json.dumps(_pol), encoding="utf-8")
    eng = _obs_engine_m.Engine(plugdir)
    return eng, old_home


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r10-nohash-"))
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    ex, wd, hooks, store, _s = _new_stack(tmp)

    # Recompute pins the live grant-hash leak hashes
    # getattr (not direct access): in HEAD code this function does
    # not exist yet — the test must FAIL with an assertion (evidence),
    # not crash with AttributeError.
    _och = getattr(_loopbreak_m, "observe_call_hash", None)
    check(
        "observe_call_hash reproduces LIVE cronjob_manage hash",
        _och is not None and _och("cronjob_manage", CRON_ARGS_LIVE) == HASH_CRON,
        "" if _och is None else _och("cronjob_manage", CRON_ARGS_LIVE),
    )
    check(
        "observe_call_hash reproduces LIVE terminal hash",
        _och is not None and _och("terminal", TERM_ARGS_LIVE) == HASH_TERM,
        "" if _och is None else _och("terminal", TERM_ARGS_LIVE),
    )

    # ============: sweep of agent-visible payloads ================
    eng, old_home = _new_engine(tmp)
    try:
        d_cron = eng.decide("cronjob_manage", dict(CRON_ARGS_LIVE), session_id="s-r10")
        d_term = eng.decide("terminal", dict(TERM_ARGS_LIVE), session_id="s-r10")
        d_deny = eng.decide("tool_describe", {"names": ["x"]}, session_id="s-r10b")
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
    check(
        "observe ask->block cronjob: BLOCKED, no hash/grant_cli.py",
        d_cron is not None
        and d_cron.get("action") == "block"
        and not violations(d_cron.get("message", ""), "block-cron"),
        json.dumps(d_cron)[:300],
    )
    check(
        "observe ask->block terminal: BLOCKED, no hash/grant_cli.py",
        d_term is not None
        and d_term.get("action") == "block"
        and not violations(d_term.get("message", ""), "block-term"),
        json.dumps(d_term)[:300],
    )
    check(
        "observe deny (first-call describe): no hash/grant_cli.py",
        d_deny is not None and not violations(d_deny.get("message", ""), "deny"),
        json.dumps(d_deny)[:300],
    )

    # Executor surfaces on a live-blocked task.
    t1, _n1 = _make_task(
        ex,
        tmp,
        "sess-r10",
        "Buatkan pengingat mingguan cek disk setiap Sabtu jam 10.00 WIB",
        "r10-1",
        "# Tugas berulang cek disk\n\nTujuan: cek disk setiap Sabtu 10.00 "
        "WIB. Aksi: baca pemakaian disk + tandai yang penuh. Status: "
        "menunggu izin.\n",
    )
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args=dict(CRON_ARGS_LIVE),
        result=json.dumps({"error": d_cron["message"]}),
        session_id="sess-r10",
    )
    hooks.post_tool_call(
        tool_name="terminal",
        args=dict(TERM_ARGS_LIVE),
        result=json.dumps({"error": d_term["message"]}),
        session_id="sess-r10",
    )
    reqs = store.pending_grant_requests(task_id=t1)
    check(
        "hook recorded both blocks (2 rows, live hashes in DB)",
        len(reqs) == 2 and {r["args_hash"] for r in reqs} == {HASH_CRON, HASH_TERM},
        str(reqs),
    )
    st = ex.status(task_id=t1)
    check(
        "mayo_task_status full JSON: zero forbidden tokens",
        not violations(st, "status"),
        json.dumps(st)[:400],
    )
    check(
        "pending_grants rows carry no args_hash/args_sig keys",
        all("args_hash" not in g and "args_sig" not in g for g in st["pending_grants"]),
        json.dumps(st["pending_grants"])[:300],
    )
    # Agent-pasted hash in a checkpoint (the grant-hash leak incident behaviour): status
    # must redact.
    ex.checkpoint(
        t1,
        phase="aktifkan",
        note=f"cronjob_manage diblokir, hash {HASH_CRON}; terminal {HASH_TERM}",
        evidence=f"grant hash {HASH_CRON}",
    )
    st2 = ex.status(task_id=t1)
    check(
        "status ledger_tail redacts agent-pasted hashes to req-N",
        not violations(st2, "status2") and "req-" in json.dumps(st2.get("ledger_tail")),
        json.dumps(st2.get("ledger_tail"))[:400],
    )
    stall = hooks._grant_stall_context("sess-r10") or ""
    check(
        "GRANT-STALL context: zero forbidden tokens",
        not violations(stall, "stall"),
        stall[:300],
    )
    notice = (
        hooks.pre_llm_call(
            session_id="sess-r10", user_message="lanjutkan", is_first_turn=True
        )
        or {}
    )
    check(
        "resume notice: zero forbidden tokens",
        not violations(notice.get("context") or "", "resume"),
        str(notice.get("context"))[:300],
    )
    stop = hooks.loopbreak.stop_message("sess-r10", "cronjob_manage", {"identical": 3})
    check(
        "loop-break stop message: zero forbidden tokens",
        not violations(stop, "stop"),
        stop[:300],
    )
    done = ex.complete(t1, evidence="catatan cek disk; gates lolos")
    check(
        "complete() refusal (error+hint): zero forbidden tokens",
        done.get("ok") is False and not violations(done, "complete"),
        json.dumps(done)[:400],
    )
    gr = ex.grant_request(
        "terminal",
        session_id="sess-r10",
        task_id=t1,
        args=dict(TERM_ARGS_LIVE),
        note="cek disk",
        caller_session_id="sess-r10",
    )
    check(
        "mayo_grant_request result: zero forbidden tokens",
        not violations(gr, "grant_request"),
        json.dumps(gr)[:400],
    )
    rid = next(r["id"] for r in reqs if r["tool"] == "terminal")
    cron_row = next(r for r in reqs if r["tool"] == "cronjob_manage")
    res_err = ex.grant_resolve(rid, outcome="granted", caller_session_id="sess-r10")
    res_unknown = ex.grant_resolve(
        999999, outcome="not_needed", caller_session_id="sess-r10"
    )
    check(
        "mayo_grant_resolve refusals: zero forbidden tokens",
        not violations(res_err, "resolve-granted")
        and not violations(res_unknown, "resolve-unknown"),
        json.dumps(res_err)[:200] + " | " + json.dumps(res_unknown)[:200],
    )
    res_ok = ex.grant_resolve(rid, outcome="not_needed", caller_session_id="sess-r10")
    check(
        "mayo_grant_resolve success: zero forbidden tokens",
        res_ok.get("ok") is True and not violations(res_ok, "resolve-ok"),
        json.dumps(res_ok)[:200],
    )
    check(
        "executor SCHEMAS (all tool descriptions): zero forbidden tokens",
        not violations(_tools_m.SCHEMAS, "schemas-ex"),
        "",
    )
    check(
        "observe SCHEMAS (all tool descriptions): zero forbidden tokens",
        not violations(
            {**_obs_tools_m.TOOL_SCHEMAS, **_obs_tools_m.TOOL_SCHEMAS_FASE3},
            "schemas-obs",
        ),
        "",
    )
    skill = (_PARENT.parent.parent / "skills" / "mayo-executor" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    check(
        "skill mayo-executor: no 'tool + hash' instruction left",
        "(tool + hash)" not in skill and "hash from the block message" not in skill,
        "",
    )

    # ============: opaque refs still present =======================
    check(
        "complete() refusal names req-N references",
        "req-" in (done.get("error", "") or ""),
        json.dumps(done)[:300],
    )
    check(
        "stall context names the request reference",
        "req-" in stall,
        stall[:200],
    )
    check(
        "grant_request returns request_ref req-N",
        gr.get("request_ref") == f"req-{gr.get('request_id')}",
        json.dumps(gr)[:200],
    )
    check(
        "status pending_grants carry request_ref req-N",
        all(
            (g.get("request_ref") or "").startswith("req-")
            for g in st["pending_grants"]
        ),
        json.dumps(st["pending_grants"])[:200],
    )

    # ============: operator-only surfaces KEEP the hash ===========
    row = store.get_grant_request(cron_row["id"])
    check(
        "DB row still stores the full hash (operator-only)",
        row is not None and row.get("args_hash") == HASH_CRON,
        str(row)[:200],
    )
    out = _cli_m._grant_resolve(store, cron_row["id"], decision="granted")
    check(
        "CLI grant-resolve prints grant_cli_cmd + full hash",
        out.get("ok") is True
        and out.get("grant_cli_cmd", "")
        == f"grant_cli.py grant --tool cronjob_manage --hash {HASH_CRON}"
        and HASH_CRON in out.get("operator_text", ""),
        json.dumps(out)[:300],
    )
    _op_text_fn = getattr(_grant_flow_m, "operator_grant_text", None)
    op_text = (
        _op_text_fn({"id": 373, "tool": "cronjob_manage", "args_hash": HASH_CRON})
        if _op_text_fn is not None
        else ""
    )
    check(
        "operator_grant_text (CLI-only fn) carries command + hash",
        _op_text_fn is not None
        and f"grant_cli.py grant --tool cronjob_manage --hash {HASH_CRON}" in op_text,
        op_text[:200],
    )
    # 0.1.26 dedup: the explicit terminal request merged into the
    # auto row, which was then resolved — record a fresh pending
    # request so the operator summary has a pending hash to expose.
    store.record_grant_request(
        "sess-r10", t1, "terminal", args_hash=HASH_TERM, note="cek disk"
    )
    summ = store.grant_summary()
    check(
        "grant_summary (CLI path) still exposes hashes to operator",
        HASH_TERM in json.dumps(summ.get("oldest_pending") or {})
        or HASH_TERM in json.dumps(summ.get("newest_pending") or {}),
        json.dumps(summ)[:300],
    )

    # ============: hook discriminator without message hash ========
    t5, _n5 = _make_task(
        ex,
        tmp,
        "sess-r10d",
        "Tulis catatan tiga alat ukur",
        "r10-5",
        "# Tiga alat ukur\n\nBagian A: meteran. Bagian B: timbangan. "
        "Bagian C: termometer — ketiganya terkalibrasi.\n",
    )
    deny_msg = (
        "BLOCKED by mayo-observe [read]: tool_describe sebagai panggilan "
        "tool PERTAMA sesi ditolak — panggil tool-nya langsung."
    )
    hooks.post_tool_call(
        tool_name="tool_describe",
        args={"names": ["cronjob_manage"]},
        result=json.dumps({"error": deny_msg}),
        session_id="sess-r10d",
    )
    check(
        "deny block + args -> NO grant row (not grantable)",
        store.pending_grant_requests(task_id=t5) == [],
        str(store.pending_grant_requests(task_id=t5)),
    )
    hooks.post_tool_call(
        tool_name="cronjob_manage",
        args=dict(CRON_ARGS_LIVE),
        result=json.dumps({"error": d_cron["message"]}),
        session_id="sess-r10d",
    )
    rows5 = store.pending_grant_requests(task_id=t5)
    check(
        "ask->block + args -> row with RECOMPUTED live hash",
        len(rows5) == 1 and rows5[0]["args_hash"] == HASH_CRON,
        str(rows5),
    )

    # ============: pre-fix reproduction (sweep must FAIL old) ======
    old_block = (
        "BLOCKED by mayo-observe [spin]: tier spin -> ask (tool 'cronjob_manage'). "
        "Aksi efektful/sensitif butuh grant manusia — gerbang approval bawaan "
        "TIDAK dipakai (auto-approve di -z). Manusia: jalankan grant_cli.py grant "
        f"--tool cronjob_manage --hash {HASH_CRON} (atau --args dengan argumen "
        "persis), lalu minta agen mengulang panggilan yang sama."
    )
    old_operator = (
        "[operator] grant yang dibutuhkan: tool=cronjob_manage "
        f"hash={HASH_CRON[:12]}...\n1) tandai permintaan selesai + cetak "
        "perintah grant: hermes mayo-executor grant-resolve --id 373 "
        "--decision granted\n2) jalankan perintah grant_cli.py yang dicetak "
        f"(grant_cli.py grant --tool cronjob_manage --hash {HASH_CRON})"
    )
    check(
        "sweep CATCHES the old block message (pre-fix leak)",
        len(violations(old_block, "old-block")) >= 3,
        str(violations(old_block, "old-block")),
    )
    check(
        "sweep CATCHES the old operator_text (pre-fix leak)",
        len(violations(old_operator, "old-operator")) >= 3,
        str(violations(old_operator, "old-operator")),
    )
    check(
        "sweep PASSES the new block message (same call, post-fix)",
        not violations(d_cron.get("message", ""), "new-block"),
        "",
    )

    # ============: observe audit/grant tools ========================
    eng2, old_home2 = _new_engine(tmp, "mayo-observe2")
    try:
        obs_handlers = _obs_tools_m.make_handlers(eng2)
        obs_fase3 = _obs_tools_m.make_handlers_fase3(eng2)
        eng2.decide("terminal", {"command": "ls /tmp"}, session_id="s-r10c")
        eng2._ledger_or_raise().grant(
            tool="terminal",
            call_hash=HASH_TERM,
            choice="once",
            rule_key="manual:terminal:test",
            ttl_seconds=3600,
        )
        pe = json.loads(
            obs_handlers["observe_policy_explain"](
                {"tool": "terminal", "args": {"command": "ls /tmp"}}
            )
        )
        gl = json.loads(obs_handlers["observe_grant_list"]({"limit": 20}))
        at = json.loads(obs_handlers["observe_audit_tail"]({"limit": 5}))
        aq = json.loads(obs_fase3["observe_auditlog_query"]({"limit": 5}))
        slash = _obs_tools_m.slash_observe(eng2, "grants") or ""
    finally:
        if old_home2 is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home2
    check(
        "observe_policy_explain: no call_hash key, zero tokens",
        "call_hash" not in json.dumps(pe) and not violations(pe, "explain"),
        json.dumps(pe)[:300],
    )
    check(
        "observe_grant_list: no call_hash, zero tokens",
        "call_hash" not in json.dumps(gl) and not violations(gl, "grantlist"),
        json.dumps(gl)[:300],
    )
    check(
        "observe_audit_tail rows: no args_hash/rule_key, zero tokens",
        "args_hash" not in json.dumps(at)
        and "rule_key" not in json.dumps(at)
        and not violations(at, "audittail"),
        json.dumps(at)[:300],
    )
    check(
        "observe_auditlog_query rows: no args_hash, zero tokens",
        "args_hash" not in json.dumps(aq) and not violations(aq, "auditquery"),
        json.dumps(aq)[:300],
    )
    check(
        "/observe grants text: zero forbidden tokens",
        not violations(slash, "slash-grants"),
        slash[:200],
    )

    # ============: version pins =====================================
    yaml_ex = (_PARENT / "plugin.yaml").read_text(encoding="utf-8")
    yaml_obs = (_OBS_SRC / "plugin.yaml").read_text(encoding="utf-8")
    check(
        "executor 0.1.29 == plugin.yaml",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in yaml_ex,
        _executor_m.PLUGIN_VERSION,
    )
    check(
        "observe 0.3.20 == plugin.yaml",
        _obs_engine_m.PLUGIN_VERSION == "0.3.20" and 'version: "0.3.20"' in yaml_obs,
        _obs_engine_m.PLUGIN_VERSION,
    )

    store.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n== {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS ==")
    if failed:
        print("FAILED:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
