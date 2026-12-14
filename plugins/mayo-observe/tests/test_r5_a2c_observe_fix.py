"""Unit tests - (mayo-observe 0.3.6) — stdlib unittest.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Background: the post-deploy verification session (a live session…,
 – WIB) PROVED mayo-observe 0.3.5 (live) blocked ALL new tools with
`unknown_tool_deny` (fail-closed):
(fail-closed): mcp__mayo_social_search__social_search 1x,
mcp__mayo_social_search__social_stats 1x, core_phase 1x, core_status
1x, core_task 1x (terverifikasi dari agent.log, bukan klaim).
corpus_stats (the old plugin) ran normally 1x. The SAME family as
(cdp_click/login_status): new tools registered in plugin/MCP but not
yet in either observe policy map.

The systemic audit found 12 holes (not just the 7 blocked live):
4 MCP social + 3 mayo-core + 4 mayo-profile-scrape + 1 social_status
(plugin) missing from BOTH maps; plus 3 schema args handlers already
used but unmapped (mayo_task_abandon confirm_token, memory_adopt
resolve+reason, memory_review resolve) — the same class as #3/#4
(an arg outside the map is not scanned, ).
).

Tested:
(a) the seven tools blocked in the 17:23 WIB session are now allowed
    with the right tier (exact session-argument replay);
(b) the COMPLETE audit table is pinned against BOTH maps (tier +
    arguments): 27 MCP tools (23 ambient v1.4.1 + 4 social, cache
    fingerprint 3b4b43769a40cf26) + 70 Mayo plugin tools (schemas
    extracted from plugin source, see the design notes);
(c) unknown tools STILL fail closed (deny), including similar names
    and names without the mcp__ prefix — the guard is not weakened.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mayo_observe import policy as policy_mod  # noqa: E402
from test_r5_a2b_cdp_click import MCP_V141  # noqa: E402

# Audit table of 4 mayo-social-search 0.1.0 MCP tools — NAME -> (tier, args).
# Source: the host MCP cache schema
# ~/.hermes/profiles/mayo/cache/mcp_schema_cache.json, server
# mayo_social_search, fingerprint 3b4b43769a40cf26 — cross-checked with
# TOOL_SCHEMAS in plugins/mayo-social/mcp_server.py (identical args).
# Read tier: a read-only server over the SQLite FTS5 corpus (query +
# snapshot only; no write, no ingest — ingest = mining/scraping).
MCP_SOCIAL = {
    "mcp__mayo_social_search__social_search": (
        "read",
        frozenset(
            {
                "query",
                "platform",
                "author",
                "since",
                "until",
                "kind",
                "status",
                "insight_only",
                "sort",
                "limit",
            }
        ),
    ),
    "mcp__mayo_social_search__social_get_post": (
        "read",
        frozenset({"id", "url", "platform", "post_id"}),
    ),
    "mcp__mayo_social_search__social_similar_post": (
        "read",
        frozenset({"id", "platform", "limit"}),
    ),
    "mcp__mayo_social_search__social_stats": ("read", frozenset()),
}

# Tabel audit LENGKAP 27 tool MCP = 23 ambient (v1.4.1) + 4 social.
MCP_ALL = dict(MCP_V141)
MCP_ALL.update(MCP_SOCIAL)

# COMPLETE audit table of 70 Mayo plugin tools — NAME -> (tier, args).
# Argument source: tool schemas in plugin source (register_tool /
# TOOL_SCHEMAS / _tool); tier source: policy.json for 62 existing
# tools + the decisions below for 8 new tools. When a plugin adds a
# tool/arg, this test FAILS deliberately: register the new tool in
# policy.json + _TOOL_KNOWN_ARGS (with a tier proven from its risk),
# then update this table — never let a new tool fail closed silently
# like social_*/core_* in the 17:23 WIB session.
PLUGIN_ALL = {
    "core_phase": (
        "write_local",
        frozenset({"action", "phase", "reason", "session_id"}),
    ),
    "core_proactive": (
        "write_local",
        frozenset({"action", "topic", "summary", "days", "session_id"}),
    ),
    "core_resume": (
        "write_local",
        frozenset(
            {
                "action",
                "topic",
                "mode",
                "source_session_id",
                "max_age_hours",
                "session_id",
            }
        ),
    ),
    "core_status": ("read", frozenset({"limit", "session_id"})),
    "core_sync": (
        "write_local",
        frozenset(
            {"event", "task_status", "checkpoints", "lessons", "ok", "session_id"}
        ),
    ),
    "core_task": ("write_local", frozenset({"action", "session_id", "summary"})),
    "council_review": (
        "write_local",
        frozenset(
            {
                "author",
                "date",
                "evidence_quote",
                "evidence_url",
                "platform",
                "source_ref",
                "text",
            }
        ),
    ),
    "council_status": ("read", frozenset()),
    "council_verdict": ("read", frozenset({"verdict_id"})),
    "curator_apply": ("write_local", frozenset({"candidate_id", "variant_id"})),
    "curator_list": ("read", frozenset({"kind", "limit", "status"})),
    "curator_mine": ("read", frozenset()),
    "curator_rollback": ("write_local", frozenset({"candidate_id"})),
    "curator_variants": ("read", frozenset({"candidate_id"})),
    "data_status": (
        "write_local",
        frozenset({"subsystem"}),
    ),
    "mayo_gates_check": ("write_local", frozenset({"task_id"})),
    "mayo_grant_request": (
        "write_local",
        # "args_hash" -> "args" (hash bukan parameter agen).
        frozenset({"args", "note", "task_id", "tool"}),
    ),
    "mayo_grant_resolve": (
        "write_local",
        frozenset({"outcome", "request_id"}),
    ),
    "mayo_task_abandon": (
        "write_local",
        frozenset(
            {"confirm_other_session", "confirm_token", "gate", "reason", "task_id"}
        ),
    ),
    "mayo_task_checkpoint": (
        "write_local",
        frozenset({"evidence", "note", "phase", "phase_status", "task_id"}),
    ),
    "mayo_task_complete": ("write_local", frozenset({"evidence", "task_id"})),
    "mayo_task_handoff": (
        "write_local",
        frozenset({"task_id", "to_profile", "summary", "next_steps", "artifacts"}),
    ),
    "mayo_task_adopt": (
        "write_local",
        frozenset({"task_id", "confirm_other_session", "confirm_token"}),
    ),
    "mayo_task_handoff_ack": ("write_local", frozenset({"handoff_id", "note"})),
    "mayo_task_pause": (
        "write_local",
        frozenset(
            {
                "action",
                "task_id",
                "reason",
                "note",
                "confirm_other_session",
                "confirm_token",
            }
        ),
    ),
    "mayo_task_start": (
        "write_local",
        frozenset(
            {
                "boundaries",
                "constraints",
                "evidence_paths",
                "objective",
                "phases",
                "request_id",
                "stop_when",
                "verification",
            }
        ),
    ),
    "mayo_task_status": ("write_local", frozenset({"task_id"})),
    "mayo_task_summary_check": ("write_local", frozenset({"summary", "task_id"})),
    "mayo_watchdog_check": ("write_local", frozenset({"task_id"})),
    "memory_adopt": (
        "write_local",
        frozenset({"proposal", "reason", "resolve", "reviewer"}),
    ),
    "memory_dream": ("write_local", frozenset({"mode", "session_db"})),
    "memory_merge": (
        "write_local",
        frozenset({"a", "b", "evidence", "object", "reason"}),
    ),
    "memory_pin": ("write_local", frozenset({"action", "id"})),
    "memory_rebuild_index": ("write_local", frozenset()),
    "memory_recall": (
        "write_local",
        frozenset({"include_superseded", "limit", "query", "scope"}),
    ),
    "memory_remember": (
        "write_local",
        frozenset(
            {
                "confidence",
                "confirm_delete",
                "evidence",
                "object",
                "origin",
                "relation",
                "scope",
                "source",
                "subject",
                "verb",
            }
        ),
    ),
    "memory_review": (
        "write_local",
        frozenset({"decision", "proposal", "reason", "resolve", "reviewer"}),
    ),
    "memory_revise": (
        "write_local",
        frozenset({"confirm_delete", "id", "object", "reason"}),
    ),
    "memory_status": ("write_local", frozenset()),
    "memory_supersede": (
        "write_local",
        frozenset(
            {"confirm_delete", "evidence", "id", "object", "origin", "reason", "source"}
        ),
    ),
    "mining_collect": (
        "write_local",
        frozenset({"action", "audience", "items", "platform", "topic"}),
    ),
    "mining_recall": ("write_local", frozenset({"limit", "query"})),
    "mining_store": (
        "write_local",
        frozenset({"batch_id", "council_gate", "verdicts"}),
    ),
    "mining_synthesize": ("write_local", frozenset({"batch_id"})),
    "observe_audit_tail": (
        "read",
        frozenset({"decision", "limit", "session_id", "since", "tool"}),
    ),
    "observe_audit_verify": ("read", frozenset({"target"})),
    "observe_auditlog_anchor_verify": ("read", frozenset({"anchor"})),
    "observe_auditlog_append": (
        "write_local",
        frozenset(
            {
                "actor",
                "arg_names",
                "args_hash",
                "kind",
                "note",
                "outcome",
                "ref",
                "session_id",
                "tool",
            }
        ),
    ),
    "observe_auditlog_query": (
        "read",
        frozenset({"format", "kind", "limit", "session_id", "since", "tool"}),
    ),
    "observe_grant_list": ("read", frozenset({"limit"})),
    "observe_guard_list": ("read", frozenset()),
    "observe_policy_explain": ("read", frozenset({"args", "tool"})),
    "observe_policy_list": ("read", frozenset()),
    "observe_session_find": (
        "read",
        frozenset(
            {"after", "before", "limit", "me", "profile", "query", "role_filter"}
        ),
    ),
    "observe_session_lesson_list": (
        "read",
        frozenset({"limit", "outcome", "reviewed", "session_id", "topic"}),
    ),
    "observe_session_lesson_save": (
        "write_local",
        frozenset(
            {"lesson", "outcome", "profile", "session_id", "source_message_id", "topic"}
        ),
    ),
    "observe_session_read": (
        "read",
        frozenset({"around_message_id", "profile", "session_id", "window"}),
    ),
    "observe_session_timeline": ("read", frozenset({"limit", "profile"})),
    "observe_status": ("read", frozenset()),
    "profile_scrape_next": ("read", frozenset({"manifest"})),
    "profile_scrape_plan": (
        "write_local",
        frozenset({"end_month", "manifest", "start_month", "username"}),
    ),
    "profile_scrape_status": ("read", frozenset({"manifest"})),
    "profile_scrape_store": (
        "write_local",
        frozenset({"db", "manifest", "slice_id", "tweets"}),
    ),
    "router_audit_tail": ("read", frozenset({"n"})),
    "router_route": ("read", frozenset({"message"})),
    "routing_status": ("read", frozenset({"subsystem"})),
}


# Dummy value per argument for classify — shape only, not behaviour.
# classify does not validate type/content; the scanner only sees
# strings (non-string values skipped) and only when they contain "/"
# or "~" (except path args). The dummies below are deliberately
# benign: no "/", no destructive pattern, no sensitive path.
_BOOL_ARGS = {
    "dry_run",
    "submit",
    "force_expand",
    "set",
    "confirm_not_posted",
    "confirm_other_session",
    "confirm_delete",
    "include_superseded",
    "insight_only",
    "council_gate",
    "me",
    "replace_all",
    "ok",  # core_sync: False = a failed event -> phase unchanged
}
_INT_ARGS = {
    "limit",
    "index",
    "max_chars",
    "max_items",
    "scroll_rounds",
    "max_replies",
    "expand_rounds",
    "max_scrolls",
    "stall_rounds",
    "viewport_x",
    "viewport_y",
    "clicks",
    "wait_s",
    "timeout_s",
    "times",
    "pause_s",
    "n",
    "x",
    "y",
    "id",
    "window",
    "start_line",
    "count",
    "duration",
    "offset",
    "around_message_id",
    "candidate_id",
    "source_message_id",
    "reviewed",
    "confidence",
    "checkpoints",  # core_sync: jumlah checkpoint tugas
    "max_age_hours",  # core_resume: batas basi kandidat (jam)
    "days",  # core_proactive: jendela ringkasan (hari)
}
_LIST_ARGS = {
    # arg name -> dummy list value (exact schema type)
    "status": ["active"],  # social_search: array[str]
    "tweets": [{"text": "halo"}],  # profile_scrape_store: array[obj]
    "items": [{"text": "halo"}],  # mining_collect: array[obj]
    "phases": ["COLLECT"],  # mayo_task_start: array[str]
    "evidence_paths": ["x"],  # mayo_task_start: array[str]
}
_DICT_ARGS = {
    "verdicts": {"1": "c-20261204-090000-ab12cd34"},  # mining_store: obj
    "args": {},  # observe_policy_explain: object
}
_STR_OVERRIDES = {
    "action": "get",  # core_phase / core_task: the read path
    "decision": "approve",  # memory_review: enum approve/reject
    "resolve": "confirm",  # memory_adopt/review: enum confirm/deprecate
    "sort": "relevance",
    "since": "2026-01-01",
    "until": "2026-12-31",
    "start_month": "2026-01",
    "end_month": "2026-11",
}


def _sample_args(arg_names):
    out = {}
    for name in arg_names:
        if name in _BOOL_ARGS:
            out[name] = True
        elif name in _INT_ARGS:
            out[name] = 1
        elif name in _LIST_ARGS:
            out[name] = _LIST_ARGS[name]
        elif name in _DICT_ARGS:
            out[name] = _DICT_ARGS[name]
        elif name in _STR_OVERRIDES:
            out[name] = _STR_OVERRIDES[name]
        else:
            out[name] = "x"
    return out


class R5A2cObserveFixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r5a2c-"))
        self.home = self.tmp / "home"
        (self.home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
        self.policy = policy_mod.Policy(_PLUGIN_SRC / "policy.json", home=self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # (a) replay of the 7 tools blocked in the 17:23 WIB session ------
    def test_social_search_allow_read(self):
        v = self.policy.classify(
            "mcp__mayo_social_search__social_search",
            {"query": "shopee", "limit": 5},
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_social_stats_allow_read(self):
        v = self.policy.classify("mcp__mayo_social_search__social_stats", {})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_core_phase_allow_write_local(self):
        v = self.policy.classify("core_phase", {"action": "set", "phase": "COLLECT"})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_core_status_allow_read(self):
        v = self.policy.classify("core_status", {"limit": 10})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_core_task_allow_write_local(self):
        v = self.policy.classify("core_task", {"action": "set", "summary": "test"})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_core_phase_get_only_reads(self):
        # action=get only reads the phase — still via the write_local
        # tier (the tier is set by the tool, not the action; same as
        # mayo_task_status, write_local though it only reads).
        v = self.policy.classify("core_phase", {"action": "get"})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_data_status_allow_write_local(self):
        # Tier 1+2: social_status (was read) merged into data_status
        # (write_local, strict, following mining_status).
        v = self.policy.classify("data_status", {"subsystem": "social"})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_routing_status_allow_read(self):
        # Tier 1+2: router_status + curator_status -> routing_status.
        v = self.policy.classify("routing_status", {"subsystem": "curator"})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_social_get_post_allow_minimal_args(self):
        # Only one key (id) — exactly the schema (no required).
        v = self.policy.classify("mcp__mayo_social_search__social_get_post", {"id": 42})
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_social_similar_post_allow_minimal_args(self):
        # Only the required arg (id).
        v = self.policy.classify(
            "mcp__mayo_social_search__social_similar_post", {"id": 42}
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_profile_scrape_tools_allow(self):
        cases = [
            (
                "profile_scrape_plan",
                {
                    "username": "example_user",
                    "start_month": "2026-01",
                    "end_month": "2026-11",
                },
                "write_local",
            ),
            ("profile_scrape_next", {"manifest": "m.json"}, "read"),
            (
                "profile_scrape_store",
                {
                    "manifest": "m.json",
                    "slice_id": "2026-11",
                    "tweets": [{"text": "halo"}],
                },
                "write_local",
            ),
            ("profile_scrape_status", {"manifest": "m.json"}, "read"),
        ]
        for name, args, tier in cases:
            v = self.policy.classify(name, args)
            self.assertEqual(v["decision"], "allow", f"{name}: {v}")
            self.assertEqual(v["tier"], tier, f"{name}: {v}")

    def test_drift_args_now_scanned(self):
        # 3 schema args previously unmapped (not scanned) — now in the
        # map, and benign calls still allow.
        cases = [
            (
                "mayo_task_abandon",
                {
                    "task_id": "t-1",
                    "reason": "stuck",
                    "confirm_other_session": True,
                    "confirm_token": "tok-x",
                },
                "write_local",
            ),
            (
                "memory_adopt",
                {
                    "proposal": "p-1",
                    "reviewer": "owner",
                    "resolve": "confirm",
                    "reason": "ok",
                },
                "write_local",
            ),
            (
                "memory_review",
                {
                    "proposal": "p-1",
                    "reviewer": "owner",
                    "decision": "approve",
                    "resolve": "confirm",
                },
                "write_local",
            ),
        ]
        for name, args, tier in cases:
            v = self.policy.classify(name, args)
            self.assertEqual(v["decision"], "allow", f"{name}: {v}")
            self.assertEqual(v["tier"], tier, f"{name}: {v}")

    # (b) tabel audit LENGKAP -------------------------------------------
    def test_audit_tables_have_expected_counts(self):
        self.assertEqual(len(MCP_ALL), 27)
        self.assertEqual(len(MCP_SOCIAL), 4)
        # Tier 1+2: 74 - 11 old names + 2 new names = 65.
        self.assertEqual(len(PLUGIN_ALL), 66)  # +mayo_task_adopt (Batch D)

    def test_audit_tables_match_policy_json_tiers(self):
        tools = json.loads((_PLUGIN_SRC / "policy.json").read_text())["tools"]
        for table in (MCP_ALL, PLUGIN_ALL):
            for name, (tier, _args) in table.items():
                self.assertIn(name, tools, name)
                self.assertEqual(tools[name], tier, name)

    def test_audit_tables_match_known_args_map(self):
        for table in (MCP_ALL, PLUGIN_ALL):
            for name, (_tier, args) in table.items():
                mapped = policy_mod._TOOL_KNOWN_ARGS.get(name)
                self.assertIsNotNone(mapped, name)
                self.assertEqual(set(mapped), set(args), name)

    def test_all_audit_tools_allow_with_correct_tier(self):
        for table in (MCP_ALL, PLUGIN_ALL):
            for name, (tier, args) in sorted(table.items()):
                v = self.policy.classify(name, _sample_args(args))
                self.assertEqual(v["decision"], "allow", f"{name}: {v}")
                self.assertEqual(v["tier"], tier, f"{name}: {v}")

    def test_no_registered_tool_missing_from_tables(self):
        # Every tool the Mayo plugins + both MCP servers register must
        # be in the pin table — a new tool missing from the table fails
        # here (not silently blocked live). This list is generated from
        # provides_tools plugin.yaml + the MCP cache.
        import re

        provided = set()
        repo = _PLUGIN_SRC.parent
        for f in sorted((repo).glob("mayo-*/plugin.yaml")):
            txt = f.read_text()
            m = re.search(r"provides_tools:\n((?:  - .+\n)+)", txt)
            if m:
                provided.update(re.findall(r"- (\S+)", m.group(1)))
        self.assertEqual(provided, set(PLUGIN_ALL), "plugin tools")
        self.assertEqual(set(MCP_ALL), set(MCP_V141) | set(MCP_SOCIAL))

    # (c) unknown tool TETAP fail-closed --------------------------------
    def test_unknown_tool_still_deny(self):
        for name in (
            "mcp__mayo_social_search__social_list",
            "mcp__mayo_social_search__social_search_v2",
            "social_search",
            "social_stats",
            "social_status_v2",
            "core_phase2",
            "core_task_status",
            "profile_scrape",
            "mcp__mayo_core__core_phase",
            "some_random_tool",
        ):
            v = self.policy.classify(name, {"query": "x"})
            self.assertEqual(v["decision"], "deny", f"{name}: {v}")
            self.assertEqual(v["tier"], "unknown", f"{name}: {v}")

    def test_unknown_tool_deny_even_with_sensitive_args(self):
        v = self.policy.classify(
            "mcp__mayo_social_search__social_zzz",
            {"path": str(self.home / ".hermes" / "state.db")},
        )
        self.assertEqual(v["decision"], "deny", v)


if __name__ == "__main__":
    unittest.main()
