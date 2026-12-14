#!/usr/bin/env python3
"""Grant-queue drain tests for mayo-executor.

Run: python3 tests/test_grants_r5a5.py
Uses a temp dir for the SQLite DB. No Hermes needed.

What failed live (measured, the host):
  * grant_requests: 248 pending, 0 resolved — store.resolve_grant_request
    existed since 0.1.8 but had NO caller (no CLI, no tool, no hook).
  * 136/248 rows carry an empty args_hash and can never be granted
    by-hash; 106/248 are `tool_describe` (unknown tool -> deny,
    fail-closed) recorded as if they were grantable ask->block rows.
  * CLI `grants` listed only the newest 20 with no total, so the
    operator could not even see the queue size.

Coverage (G-*):
    ask->block (message carries --hash) -> 1 row, hash recorded.
    deny block (unknown tool, no --hash) -> NO row (loop-breaker
      still counts the block; only the grant filing is skipped).
    executor breaker block -> NO row.
    fail-closed block (supervision failed) -> NO row.
    resolve_grant_request: resolve ok once, twice -> False,
      unknown id -> False; status + resolved_at set.
    grant_summary: totals by status/tool, with/without hash,
      oldest pending.
    CLI helper _grant_resolve: resolves + ledger grant_resolved +
      grant_cli_cmd when a hash exists, empty cmd without one; unknown
      id and already-resolved -> ok False.
    grants --oldest ordering via pending_grant_requests(oldest_first).
"""

import importlib.util
import sys
import tempfile
import time
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r5a5"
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
_loopbreak_m = _load("loopbreak")
_hooks_m = _load("hooks")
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


HASH = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
ASK_MSG = (
    "BLOCKED by mayo-observe [shell]: terminal is ask-tier and needs a "
    "human grant (tool 'terminal'). Manusia: jalankan grant_cli.py grant "
    f"--tool terminal --hash {HASH} "
    "(atau --args dengan argumen persis), lalu minta agen mengulang "
    "panggilan yang sama."
)
# Verbatim shape of the observe deny message (engine.py decide):
# no --hash, because no grant can open a deny.
DENY_MSG = (
    "BLOCKED by mayo-observe [unknown]: tool tak dikenal 'tool_describe' "
    "(fail-closed) (tool 'tool_describe'). Minta manusia menjalankan "
    "manual bila perlu."
)
BREAKER_MSG = "[mayo-executor] Circuit breaker: the identical call terminal failed 3x"
FAILCLOSED_MSG = "BLOCKED by mayo-observe: pengawasan gagal (ledger); fail-closed."


def _new_hooks(tmp, dbname="test.db"):
    store = Store(db_path=str(tmp / dbname))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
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


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r5a5-test-"))
    _ex, _wd, hooks, store, _s = _new_hooks(tmp)

    # ask->block records a grant request with its hash — the hash is
    # recomputed server-side from the call args, never parsed
    # out of the agent-visible message (the HASH in ASK_MSG is a
    # fabricated stand-in; the stored value is the canonical hash of
    # the actual args).
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "ls ~/garasi"},
        result=ASK_MSG,
        session_id="sess-g1",
    )
    reqs = store.pending_grant_requests(session_id="sess-g1")
    check("ask->block recorded (1 row)", len(reqs) == 1, str(reqs))
    check(
        "hash recorded (canonical hash of the blocked call args)",
        reqs
        and reqs[0]["args_hash"]
        == _loopbreak_m.observe_call_hash("terminal", {"command": "ls ~/garasi"}),
        str(reqs[0]["args_hash"]) if reqs else "none",
    )

    # deny block (tool_describe, unknown -> fail-closed) -> no row,
    # but the loop-breaker still counts it.
    hooks.post_tool_call(
        tool_name="tool_describe",
        args={"tool": "terminal"},
        result=DENY_MSG,
        session_id="sess-g2",
    )
    check(
        "deny block records NO grant request",
        store.pending_grant_requests(session_id="sess-g2") == [],
        str(store.pending_grant_requests(session_id="sess-g2")),
    )
    counts = store.blocked_counts(
        "sess-g2",
        "tool_describe",
        _watchdog_m.args_signature("tool_describe", {"tool": "terminal"}),
    )
    check(
        "deny block still counted by loop-breaker",
        counts["identical"] >= 1,
        str(counts),
    )

    # /: breaker + fail-closed blocks -> no rows either.
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "ls"},
        result=BREAKER_MSG,
        session_id="sess-g3",
    )
    check(
        "breaker block records NO grant request",
        store.pending_grant_requests(session_id="sess-g3") == [],
    )
    hooks.post_tool_call(
        tool_name="terminal",
        args={"command": "ls"},
        result=FAILCLOSED_MSG,
        session_id="sess-g4",
    )
    check(
        "fail-closed block records NO grant request",
        store.pending_grant_requests(session_id="sess-g4") == [],
    )

    # resolve semantics on the store.
    rid = reqs[0]["id"]
    check("resolve pending -> True", store.resolve_grant_request(rid))
    row = store.conn.execute(
        "SELECT status, resolved_at FROM grant_requests WHERE id=?", (rid,)
    ).fetchone()
    check(
        "status granted + resolved_at set",
        row["status"] == "granted" and row["resolved_at"] is not None,
        str(tuple(row)),
    )
    check("resolve again -> False", not store.resolve_grant_request(rid))
    check("resolve unknown id -> False", not store.resolve_grant_request(999999))
    check(
        "pending now 0",
        store.grant_summary()["pending"] == 0,
        str(store.grant_summary()),
    )

    # summary on a fresh store with mixed rows.
    store2 = Store(db_path=str(tmp / "s2.db"))
    for tool, h in [
        ("terminal", HASH),
        ("terminal", HASH),
        ("tool_describe", ""),
        ("read_file", HASH),
    ]:
        store2.record_grant_request("s", "t", tool, args_hash=h)
    time.sleep(0.01)
    store2.record_grant_request("s", "t", "browser_exec", args_hash=HASH)
    s = store2.grant_summary()
    # 0.1.26: identical (tool,args_hash) pending rows de-duplicate
    check("summary pending=4 (dedup)", s["pending"] == 4, str(s))
    check(
        "by_tool terminal=1 (dedup)",
        s["pending_by_tool"].get("terminal") == 1,
        str(s["pending_by_tool"]),
    )
    check(
        "with_hash=3 without_hash=1 (dedup)",
        s["pending_with_hash"] == 3 and s["pending_without_hash"] == 1,
        str(s),
    )
    check(
        "oldest is the first terminal row",
        s["oldest_pending"] is not None and s["oldest_pending"]["tool"] == "terminal",
        str(s["oldest_pending"]),
    )
    check(
        "newest is browser_exec",
        s["newest_pending"] is not None
        and s["newest_pending"]["tool"] == "browser_exec",
        str(s["newest_pending"]),
    )

    # CLI helper _grant_resolve.
    target = store2.pending_grant_requests(oldest_first=True)[0]
    out = _cli_m._grant_resolve(store2, target["id"], decision="granted")
    check(
        "resolve helper ok + grant_cli_cmd carries hash",
        out.get("ok") and HASH in out.get("grant_cli_cmd", ""),
        str(out),
    )
    check(
        "warning says bookkeeping only",
        "does NOT issue" in out.get("warning", ""),
        str(out),
    )
    kinds = [e["kind"] for e in store2.ledger_tail("", limit=5)]
    check("ledger grant_resolved appended", "grant_resolved" in kinds, str(kinds))
    check(
        "resolve same id again -> ok False",
        not _cli_m._grant_resolve(store2, target["id"])["ok"],
    )
    check(
        "resolve unknown id -> ok False",
        not _cli_m._grant_resolve(store2, 999999)["ok"],
    )
    nohash = [r for r in store2.pending_grant_requests(limit=10) if not r["args_hash"]][
        0
    ]
    out2 = _cli_m._grant_resolve(store2, nohash["id"], decision="denied")
    check(
        "hash-less row: ok + empty grant_cli_cmd",
        out2.get("ok")
        and out2.get("grant_cli_cmd") == ""
        and out2.get("decision") == "denied",
        str(out2),
    )

    # oldest-first ordering.
    rows = store2.pending_grant_requests(oldest_first=True)
    check(
        "oldest-first is ascending by created_at",
        [r["id"] for r in rows] == sorted(r["id"] for r in rows),
        str([r["id"] for r in rows]),
    )
    rows_new = store2.pending_grant_requests()
    check(
        "default is newest-first (descending id)",
        [r["id"] for r in rows_new]
        == sorted((r["id"] for r in rows_new), reverse=True),
        str([r["id"] for r in rows_new]),
    )

    store.close()
    store2.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n== {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS ==")
    if failed:
        print("FAILED:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
