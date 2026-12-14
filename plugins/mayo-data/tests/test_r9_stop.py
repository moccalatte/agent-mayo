"""Stopping-guard hook wiring on the live path, plus the atomic guard.

Two failures this covers:

  1. The pre_tool_call hook handled only the bridge ``tool_call``
     form, but on the one-shot worker path the host unwraps the bridge
     first: the hook sees the direct tool name
     (``mcp__mayo_social_search__social_search``) with no
     ``_session_id`` argument. Injection therefore never happened in
     one-shot sessions, the guard stayed inactive, and a third phrase
     passed. These tests prove the hook now handles both forms,
     direct and bridge.
  2. The guard budget lived in an in-process dict, resetting whenever
     the MCP server was spawned fresh per call and racing when three
     phrases ran in parallel. The budget now persists in a SQLite
     file, one BEGIN IMMEDIATE transaction per reservation. These
     tests prove the guard survives across processes (one fresh stdio
     process per search) and is atomic against one parallel block
     (three concurrent processes yield exactly one search_stop).

Also covered: honest fail-open. Without _session_id, or with an
unusable state file, the search result carries a guard_status saying
so instead of passing silently without a trace.

Run from the plugin directory:
  python3 -m unittest discover -s tests -v

The guard state file is redirected to this module's temp dir through
MAYO_SOCIAL_GUARD_DB (setUpModule); otherwise the guard would write
mayo-social-guard.sqlite3 beside mcp_server.py in the repo directory
while tests run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent))

import mcp_server  # noqa: E402
import test_mcp_server as tms  # noqa: E402

_PLUGIN = _TESTS.parent
spec = importlib.util.spec_from_file_location(
    "mayo_social_stop",
    _PLUGIN / "__init__.py",
    submodule_search_locations=[str(_PLUGIN)],
)
mayo_social = importlib.util.module_from_spec(spec)
sys.modules["mayo_social_stop"] = mayo_social
spec.loader.exec_module(mayo_social)
import guard as guard_mod  # noqa: E402

_SERVER = _PLUGIN / "mcp_server.py"

_GUARD_TMP = None


def setUpModule():
    """Point the guard state file at a temp dir, so tests never write
    mayo-social-guard.sqlite3 into the repo directory."""
    global _GUARD_TMP
    _GUARD_TMP = tempfile.TemporaryDirectory()
    os.environ["MAYO_SOCIAL_GUARD_DB"] = str(Path(_GUARD_TMP.name) / "guard.sqlite3")


def tearDownModule():
    global _GUARD_TMP
    os.environ.pop("MAYO_SOCIAL_GUARD_DB", None)
    if _GUARD_TMP is not None:
        _GUARD_TMP.cleanup()
        _GUARD_TMP = None


def _sid() -> str:
    return "stop-" + uuid.uuid4().hex[:12]


class TestHookDirectShape(unittest.TestCase):
    """Butir 1 — hook menangani pemanggilan LANGSUNG mcp__... (jalur
    worker oneshot), bukan hanya bridge tool_call."""

    def test_direct_call_injects_session_id(self):
        args = {"query": "CellGemma", "limit": 10}
        out = guard_mod.inject_session_id(
            "mcp__mayo_social_search__social_search", args, "local-abc"
        )
        self.assertEqual(
            out, {"action": "modify", "args": {**args, "_session_id": "local-abc"}}
        )
        # The input is not mutated.
        self.assertNotIn("_session_id", args)

    def test_direct_call_overwrites_fake_session_id(self):
        # The agent cannot rotate a fake id to slip past the guard.
        out = guard_mod.inject_session_id(
            "mcp__mayo_social_search__social_search",
            {"query": "kopi tubruk", "_session_id": "palsu"},
            "local-asli",
        )
        self.assertEqual(out["args"]["_session_id"], "local-asli")

    def test_direct_call_already_correct_is_noop(self):
        out = guard_mod.inject_session_id(
            "mcp__mayo_social_search__social_search",
            {"query": "kopi tubruk", "_session_id": "local-abc"},
            "local-abc",
        )
        self.assertIsNone(out)

    def test_direct_non_search_tool_untouched(self):
        # Only social_search is injected — get_post/similar_post
        # do not need _session_id.
        for name in (
            "mcp__mayo_social_search__social_get_post",
            "mcp__mayo_social_search__social_similar_post",
            "mcp__mayo_social_search__social_stats",
            "skill_view",
        ):
            self.assertIsNone(
                guard_mod.inject_session_id(name, {"query": "kopi tubruk"}, "local-abc")
            )

    def test_direct_empty_session_is_fail_open(self):
        self.assertIsNone(
            guard_mod.inject_session_id(
                "mcp__mayo_social_search__social_search",
                {"query": "kopi tubruk"},
                "",
            )
        )

    def test_bridge_parallel_block_all_injected(self):
        # One tool_call carrying three parallel entries: all three
        # must receive _session_id, not only the first entry.
        args = {
            "calls": [
                {
                    "name": "mcp__mayo_social_search__social_search",
                    "arguments": {"query": "CellGemma", "limit": 10},
                },
                {
                    "name": "mcp__mayo_social_search__social_search",
                    "arguments": {"query": "kopi tubruk", "limit": 10},
                },
                {
                    "name": "mcp__mayo_social_search__social_search",
                    "arguments": {"query": "Bitcoin", "limit": 10},
                },
                {"name": "skill_view", "arguments": {"name": "x"}},
            ]
        }
        out = guard_mod.inject_session_id("tool_call", args, "local-abc")
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "modify")
        for entry in out["args"]["calls"][:3]:
            self.assertEqual(entry["arguments"]["_session_id"], "local-abc")
        # Non-search entries are untouched.
        self.assertNotIn("_session_id", out["args"]["calls"][3]["arguments"])
        self.assertNotIn("_session_id", args["calls"][0]["arguments"])

    def test_plugin_pre_tool_call_handles_both_shapes(self):
        # The path register() actually registers: _pre_tool_call
        # forwards both forms to the guard.
        direct = mayo_social._pre_tool_call(
            tool_name="mcp__mayo_social_search__social_search",
            args={"query": "kopi tubruk"},
            session_id="local-abc",
        )
        self.assertEqual(direct["args"]["_session_id"], "local-abc")
        bridge = mayo_social._pre_tool_call(
            tool_name="tool_call",
            args={
                "calls": [
                    {
                        "name": "mcp__mayo_social_search__social_search",
                        "arguments": {"query": "kopi tubruk"},
                    }
                ]
            },
            session_id="local-abc",
        )
        self.assertEqual(
            bridge["args"]["calls"][0]["arguments"]["_session_id"], "local-abc"
        )


class TestGuardStatusHonest(tms.BaseCase):
    """Item (v) — HONEST fail-open: the search result marks the
    guard active / inactive, never silently passing untraced."""

    def test_with_session_guard_active(self):
        out = mcp_server.tool_search(
            {"query": "kopi tubruk", "db_path": str(self.v2), "_session_id": _sid()}
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["guard_status"], "active")

    def test_without_session_guard_inactive_marked(self):
        # Without _session_id the search runs (fail-open) but the
        # result marks the guard inactive. Without that trace, a
        # broken wiring only surfaces later in an audit ledger.
        for q in ("kopi tubruk", "manual brew", "espresso"):
            out = mcp_server.tool_search({"query": q, "db_path": str(self.v2)})
            self.assertTrue(out["ok"])
            self.assertEqual(out["guard_status"], "inactive-no-session")

    def test_guard_db_unavailable_is_marked_fail_open(self):
        # State file cannot be opened (here: its path is a
        # DIRECTORY) -> the search still runs, the result marks
        # it.
        guard_dir = Path(self.tmp.name) / "guarddir"
        guard_dir.mkdir()
        old = os.environ.get("MAYO_SOCIAL_GUARD_DB")
        os.environ["MAYO_SOCIAL_GUARD_DB"] = str(guard_dir)
        try:
            s = _sid()
            out = mcp_server.tool_search(
                {
                    "query": "kopi tubruk",
                    "db_path": str(self.v2),
                    "_session_id": s,
                }
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["guard_status"], "inactive-guard-error")
            # Without a writable guard even the 3rd phrase passes
            # (fail-open) — but VISIBLY, via guard_status.
            for q in ("manual brew", "espresso"):
                out = mcp_server.tool_search(
                    {
                        "query": q,
                        "db_path": str(self.v2),
                        "_session_id": s,
                    }
                )
                self.assertTrue(out["ok"])
                self.assertEqual(out["guard_status"], "inactive-guard-error")
        finally:
            if old is None:
                os.environ.pop("MAYO_SOCIAL_GUARD_DB", None)
            else:
                os.environ["MAYO_SOCIAL_GUARD_DB"] = old


def _stdio_search(guard_db: str, db_path: str, session: str, query: str) -> dict:
    """One search through one fresh MCP stdio process: initialize,
    tools/call, then stdin closes and the server exits. Returns the
    JSON body of the tools/call result."""
    frames = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "r9-test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "social_search",
                "arguments": {
                    "query": query,
                    "db_path": db_path,
                    "_session_id": session,
                },
            },
        },
    ]
    env = dict(os.environ)
    env["MAYO_SOCIAL_GUARD_DB"] = guard_db
    proc = subprocess.run(
        [sys.executable, str(_SERVER)],
        input="\n".join(json.dumps(f) for f in frames) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    self_check = proc.returncode
    assert self_check == 0, f"server exit {self_check}: {proc.stderr[:500]}"
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == 2:
            return json.loads(msg["result"]["content"][0]["text"])
    raise AssertionError(f"no tools/call answer: {proc.stdout[:500]}")


class TestGuardCrossProcess(tms.BaseCase):
    """Proven across processes, not only in-process: each search runs
    in a fresh MCP stdio process, so if the budget lived only in
    process memory, this test would fail."""

    def _guard_db(self) -> str:
        return str(Path(self.tmp.name) / "guard.sqlite3")

    def test_sequential_third_phrase_blocked_across_processes(self):
        # A sequential third phrase is search_stop, even though each
        # search ran in a new process.
        s = _sid()
        g = self._guard_db()
        first = _stdio_search(g, str(self.v2), s, "kopi tubruk")
        self.assertTrue(first["ok"])
        self.assertEqual(first["guard_status"], "active")
        second = _stdio_search(g, str(self.v2), s, "manual brew")
        self.assertTrue(second["ok"])
        third = _stdio_search(g, str(self.v2), s, "espresso")
        self.assertFalse(third["ok"])
        self.assertEqual(third["error_code"], "search_stop")
        self.assertIn("social_get_post", third["error"])

    def test_parallel_block_atomic_across_processes(self):
        # Three phrases at once, in three concurrent processes like
        # one parallel block: exactly one search_stop and two OK.
        # Without atomic reservation all three could pass in a race.
        s = _sid()
        g = self._guard_db()
        barrier = threading.Barrier(3)
        results: list[dict | None] = [None, None, None]

        def run(i: int, query: str) -> None:
            barrier.wait(timeout=30)
            results[i] = _stdio_search(g, str(self.v2), s, query)

        threads = [
            threading.Thread(target=run, args=(i, q))
            for i, q in enumerate(("kopi tubruk", "manual brew", "espresso"))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=90)
        self.assertTrue(all(r is not None for r in results))
        stops = [r for r in results if not r["ok"]]
        oks = [r for r in results if r["ok"]]
        self.assertEqual(len(oks), 2, f"harusnya 2 OK, dapat: {results}")
        self.assertEqual(len(stops), 1, f"harusnya 1 STOP, dapat: {results}")
        self.assertEqual(stops[0]["error_code"], "search_stop")
        for r in oks:
            self.assertEqual(r["guard_status"], "active")

    def test_retry_same_phrase_allowed_across_processes(self):
        # (iii) Same-phrase retry passes, across processes.
        s = _sid()
        g = self._guard_db()
        for _ in range(3):
            out = _stdio_search(g, str(self.v2), s, "kopi tubruk")
            self.assertTrue(out["ok"])
            self.assertEqual(out["total_hits"], 7)

    def test_budgets_separate_per_db_across_processes(self):
        # (iv) Distinct phrases in distinct DBs count separately.
        s = _sid()
        g = self._guard_db()
        for db, queries in (
            (self.v2, ("kopi tubruk", "manual brew")),
            (self.v1, ("kopi tubruk", "espresso")),
        ):
            for q in queries:
                out = _stdio_search(g, str(db), s, q)
                self.assertTrue(out["ok"], f"{db} {q}: {out}")
        for db, q in ((self.v2, "teh manis"), (self.v1, "teh manis")):
            out = _stdio_search(g, str(db), s, q)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error_code"], "search_stop")

    def test_failed_search_releases_budget_across_processes(self):
        # A failed search (invalid filter) does not spend the
        # budget — the reservation is released across processes.
        s = _sid()
        g = self._guard_db()
        env = dict(os.environ)
        env["MAYO_SOCIAL_GUARD_DB"] = g
        frames = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "r9-test", "version": "0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "social_search",
                    "arguments": {
                        "query": "kopi tubruk",
                        "platform": "bogus",
                        "db_path": str(self.v2),
                        "_session_id": s,
                    },
                },
            },
        ]
        proc = subprocess.run(
            [sys.executable, str(_SERVER)],
            input="\n".join(json.dumps(f) for f in frames) + "\n",
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        body = None
        for line in proc.stdout.splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 2:
                body = json.loads(msg["result"]["content"][0]["text"])
        self.assertIsNotNone(body)
        self.assertEqual(body["error_code"], "bad_platform")
        # After that failure, 2 phrases still pass, the 3rd is refused.
        self.assertTrue(_stdio_search(g, str(self.v2), s, "kopi tubruk")["ok"])
        self.assertTrue(_stdio_search(g, str(self.v2), s, "manual brew")["ok"])
        third = _stdio_search(g, str(self.v2), s, "espresso")
        self.assertEqual(third["error_code"], "search_stop")

    def test_best_hit_survives_across_processes(self):
        # The best hit (search_stop message) comes from the first
        # search — stored in the file, not process memory.
        s = _sid()
        g = self._guard_db()
        first = _stdio_search(g, str(self.v2), s, "kopi tubruk")
        best_id = first["hits"][0]["id"]
        _stdio_search(g, str(self.v2), s, "manual brew")
        third = _stdio_search(g, str(self.v2), s, "espresso")
        self.assertEqual(third["error_code"], "search_stop")
        self.assertIn(f"id {best_id}", third["error"])
        self.assertIn(str(self.v2.resolve()), third["error"])


if __name__ == "__main__":
    unittest.main()
