"""mayo-observe policy decision point (JSON) — decisions vs enforcement.

OPA-style policy-as-data, separated from the enforcer, without an OPA
server. This module is pure: no I/O besides reading ``policy.json``,
no Hermes imports. Testable with ``python3 -m unittest``.

Decisions: ``allow`` | ``ask`` | ``deny``.
Precedence: deny > ask > allow. An unknown tool is deny
(fail-closed). Argument-level gating: the tool name alone is not
enough; a sensitive path or destructive command escalates the
decision.

``ask`` semantics: ``ask`` means "needs a human grant" — the engine
NEVER forwards it to the built-in Hermes approval gate, because that
gate auto-approves in one-shot (``-z``) mode. See ``policy.json``
``_ask_block_note``. Manual grants go only through ``grant_cli.py``
(run by a human over SSH, not an agent tool).

Smart auto-approve (observe 0.3.16, owner mandate 2026-12-14): an
``ask`` verdict may be upgraded to ``allow`` ONLY by a standing rule
declared in ``policy.json`` under ``auto_approve.standing_rules``
(read-only / safely reversible classes: safe shell commands, profile
code reads, /tmp scratch writes, read-only actions). Every rule
carries a ``valid_until`` expiry; an expired or malformed rule never
matches. ``deny`` is never auto-approved, unknown tools stay deny,
and ``auto_approve.enabled=false`` is the kill switch back to the
pre-0.3.16 behaviour. Auto-approved decisions carry
``auto-approve[<rule-id>]`` in their ledger reason.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

DEFAULT_TTL = 900  # 15 minutes (Airlock: default grant)
MAX_TTL = 86400  # 24 hours (Airlock: max grant)
GRANT_TTL_BY_CHOICE = {"once": DEFAULT_TTL, "session": DEFAULT_TTL, "always": MAX_TTL}

# Per-guard on/off: each guard can be switched off
# PER FEATURE via the "guards" key in policy.json — not all-or-nothing.
# Switches change only by a human via guard_cli.py (SSH), NEVER via an
# agent tool (the agent must not switch off its own oversight). Changes
# are recorded to the audit log. Default when the key is absent: ON.
# "Off" semantics: that guard is skipped and the decision falls back to
# the tool's base tier (not to allow) — except memory_write_deny, whose
# off state really returns the write_local tier (allow) because that is
# what switching off the second-provider ban means. An off guard is
# ALWAYS recorded in the decision reason ("guard <name> OFF") so its
# trail is visible in the ledger. ask_means_block is NOT in this list:
# it is always ON — the built-in gate auto-approves in -z
# (ask-means-block), so switching it off in -z equals allow without a
# human; that switch has no safe meaning.
GUARDS: dict[str, str] = {
    "unknown_tool_deny": "Unknown tool -> deny (fail-closed)",
    "skill_attack_g_p1": (
        "Attack content on the skill-write path -> deny even with a grant"
    ),
    "memory_write_deny": (
        "Write to built-in memory -> deny (vault is the only provider)"
    ),
    "destructive_shell": "Destructive shell command / delete -> deny",
    "sensitive_path": "Sensitive path (.env/.ssh/state.db/...) -> ask/deny",
    "write_scope": "Write outside the Mayo work roots -> ask",
    "overwrite_skeleton": ("Overwrite a complete file with an empty skeleton -> deny"),
}

# (tool_describe middle path, observe 0.3.8): name limit per
# tool_describe call — mirroring the core limit
# (tools/tool_search.py: _MAX_DESCRIBE_NAMES_PER_CALL = 10). Core
# itself rejects >10 names; Mayo rejects them in policy so the deny
# reason names the right path (tool_search), not just a forwarded
# core error.
# (first-call enforcement): `tool_describe` as the FIRST tool
# call of a session is refused — see _describe_override.
# Reason: guidance text alone (anchor + skill, +) did not change
# the habit (first-call stayed 20-29% across /, n=40); what
# changes the habit is a mechanical deny on the first call, with a
# legitimate way out (tool_search / call directly first).
_MAX_DESCRIBE_NAMES = 10

# String arguments scanned for sensitive paths / destructive commands.
# Argument names NOT scanned as paths: file content (content/new_string)
# may mention ".env" without touching that file. Scanned: arguments
# named path/target/file/dst/src/command/code + every short string
# shaped like a path.
_PATH_ARG_NAMES = {
    "path",
    "target",
    "file",
    "file_path",
    "filepath",
    "src",
    "source",
    "dst",
    "dest",
    "destination",
    "directory",
    "dir",
    "pattern",
    "command",
    "code",
    "script",
}
_CONTENT_ARG_NAMES = {
    "content",
    "old_string",
    "new_string",
    "text",
    "query",
    "description",
    "message",
}

# Arguments each Mayo tool REALLY READS (copied from the tool schemas
# in each plugin's tools.py — see test_fix410.py, which pins this map
# against those schemas, so a new schema without a map entry is caught).
# (hardening): policy must NOT scan arguments the tool does not use
# — a stray `path` arg on observe_session_find/read triggered a
# sensitive-path block though the handler ignores that arg, and the
# agent was told to ask a human grant to read a read-only transcript.
# Rule: if a tool is in this map, only listed arguments are scanned;
# if a tool is NOT in the map, the old behaviour stays (scan all,
# fail-closed for unmapped tools, including Hermes core tools like
# terminal/read_file/write_file/patch whose arguments are path-like).
#
# Hardening-af: the map is EXTENDED to all Hermes core tools whose
# schemas are verified from source (tools/*.py — see
# raw/core_schemas.json). 11 tools WITHOUT a verifiable static schema
# (apply_layout, browser_vault_*, computer_use, pulse, read_window_below,
# start_chat, tool_search) DELIBERATELY stay entry-less = full scan
# (fail-closed); that list is pinned in tests/test_hardening_af.py so
# adding a new tool forces an explicit decision (map it or admit
# fail-closed), not a silent pass.
_TOOL_KNOWN_ARGS: dict[str, frozenset] = {
    # mayo-observe — approval module (tools.py TOOL_SCHEMAS).
    "observe_policy_list": frozenset(),
    "observe_policy_explain": frozenset({"tool", "args"}),
    "observe_audit_tail": frozenset(
        {"limit", "tool", "decision", "session_id", "since"}
    ),
    # Tier 1+2: observe_audit_filter merged into observe_audit_tail.
    "observe_audit_verify": frozenset({"target"}),
    "observe_grant_list": frozenset({"limit"}),
    "observe_guard_list": frozenset(),
    "observe_status": frozenset(),  # no arguments
    # mayo-mining — write_local,
    # writes only to vault/mining + the mayo-memory store via Store.
    "mining_collect": frozenset({"platform", "action", "audience", "topic", "items"}),
    "mining_synthesize": frozenset({"batch_id"}),
    "mining_store": frozenset({"batch_id", "verdicts", "council_gate"}),
    "mining_recall": frozenset({"query", "limit"}),
    # Tier 1+2: corpus_stats + mining_status + social_status
    # merged into data_status (subsystem corpus|mining|social),
    # tier write_local (strict, following mining_status).
    "data_status": frozenset({"subsystem"}),
    # mayo-council — council_review writes its own ledger
    # (write_local); council_verdict/status read-only.
    "council_review": frozenset(
        {
            "text",
            "evidence_quote",
            "evidence_url",
            "platform",
            "author",
            "date",
            "source_ref",
        }
    ),
    "council_verdict": frozenset({"verdict_id"}),
    "council_status": frozenset(),
    # mayo-corpus (Wave D) — Tier 1+2: corpus_import_batch
    # REMOVED (a hook already auto-imports on every successful
    # mining_collect; manual import via the human CLI `corpus import-batch`
    # over SSH) and corpus_stats merged into data_status (subsystem=corpus).
    # (Before: corpus_import_batch wrote its own corpus DB
    # [write_local, like council_review]; corpus_stats read-only
    # [Wave C: previously BLOCKED fail-closed as an unknown tool, the
    # agent could not verify its own corpus].)
    # mayo-observe — session-search module + 2 (tools.py TOOL_SCHEMAS_FASE3).
    "observe_session_find": frozenset(
        {"query", "after", "before", "me", "profile", "role_filter", "limit"}
    ),
    "observe_session_read": frozenset(
        {"session_id", "profile", "around_message_id", "window"}
    ),
    "observe_session_timeline": frozenset({"profile", "limit"}),
    "observe_session_lesson_save": frozenset(
        {"session_id", "lesson", "topic", "profile", "source_message_id", "outcome"}
    ),
    "observe_session_lesson_list": frozenset(
        {"topic", "session_id", "limit", "outcome", "reviewed"}
    ),
    "observe_auditlog_append": frozenset(
        {
            "kind",
            "tool",
            "session_id",
            "actor",
            "arg_names",
            "args_hash",
            "outcome",
            "note",
            "ref",
        }
    ),
    "observe_auditlog_query": frozenset(
        {"kind", "tool", "session_id", "since", "limit", "format"}
    ),
    # Tier 1+2 /: observe_auditlog_verify merged into
    # observe_audit_verify (target=auditlog); observe_auditlog_export
    # merged into observe_auditlog_query (format=jsonl|csv).
    "observe_auditlog_anchor_verify": frozenset({"anchor"}),
    # mayo-memory (plugin mayo-memory/__init__.py).
    "memory_remember": frozenset(
        {
            "subject",
            "relation",
            "object",
            "scope",
            "source",
            "evidence",
            "origin",
            "confidence",
            "confirm_delete",
            "verb",
        }
    ),
    "memory_recall": frozenset({"query", "scope", "include_superseded", "limit"}),
    "memory_supersede": frozenset(
        {"id", "object", "reason", "evidence", "source", "confirm_delete", "origin"}
    ),
    "memory_revise": frozenset({"id", "object", "reason", "confirm_delete"}),
    "memory_merge": frozenset({"a", "b", "object", "reason", "evidence"}),
    "memory_status": frozenset(),
    "memory_dream": frozenset({"mode", "session_db"}),
    # + "resolve" (enum confirm/deprecate) + "reason" on
    # memory_adopt, + "resolve" on memory_review — both exist in the
    # mayo-memory/__init__.py schema and are used by handlers
    # (review_proposal with resolve=...), previously unscanned.
    "memory_adopt": frozenset({"proposal", "reviewer", "resolve", "reason"}),
    "memory_review": frozenset(
        {"proposal", "reviewer", "decision", "reason", "resolve"}
    ),
    # Tier 1+2: memory_unpin merged into memory_pin
    # (action=pin|unpin, REQUIRED).
    "memory_pin": frozenset({"id", "action"}),
    "memory_rebuild_index": frozenset(),
    # mayo-executor (plugin mayo-executor/tools.py SCHEMAS).
    "mayo_task_start": frozenset(
        {
            "objective",
            "phases",
            "verification",
            "constraints",
            "boundaries",
            "stop_when",
            "request_id",
            "evidence_paths",
        }
    ),
    "mayo_task_checkpoint": frozenset(
        {"task_id", "phase", "note", "evidence", "phase_status"}
    ),
    "mayo_task_status": frozenset({"task_id"}),
    "mayo_task_abandon": frozenset(
        # + "confirm_token" (one-time token minted by the
        # operator, mayo-executor/tools.py schema + handler) — this arg
        # was previously unscanned.
        {"task_id", "reason", "gate", "confirm_other_session", "confirm_token"}
    ),
    # Tier 1+2: mayo_task_resume merged into mayo_task_pause
    # (action=pause|resume, REQUIRED) + confirm_other_session/
    # confirm_token enter the pin (closing a hole — both were previously
    # unscanned though in the schema + used by handlers, like
    # mayo_task_abandon, already fixed).
    "mayo_task_pause": frozenset(
        {
            "action",
            "task_id",
            "reason",
            "note",
            "confirm_other_session",
            "confirm_token",
        }
    ),
    "mayo_task_summary_check": frozenset({"task_id", "summary"}),
    # "args_hash" replaced by "args" — a hash is NEVER an agent
    # parameter again (the agent forwards the exact blocked-call
    # arguments; the executor computes the hash from them server-side).
    # "args" holds an object (not a string), so it is not scanned as a
    # path/command in _arg_override.
    "mayo_grant_request": frozenset({"tool", "task_id", "args", "note"}),
    "mayo_grant_resolve": frozenset({"request_id", "outcome"}),
    # tool_call = the MCP bridge: the model calls tool_call with
    # calls=[{name: mcp__ambient_browser__<tool>, arguments: {...}}].
    # Tier write_local (allow): the inner tool is governed by the MCP
    # server itself (DM block, rate limit, breaker, safe mode, ledger).
    # Without this entry tool_call failed closed (99x deny in the ledger
    # before module toggles).
    "tool_call": frozenset({"calls"}),
    # (tool_describe middle path, observe 0.3.8): the Hermes core tool
    # bridge — description + full JSON schema of named tools. The only
    # argument: `names` (tool-name list). Full scan? No: `names` values
    # are tool names, not paths — sensitive-path scanning does not
    # apply; the registered-name gate lives in _arg_override
    # (_describe_override).
    "tool_describe": frozenset({"names"}),
    # MCP ambient-browser, called DIRECTLY by full name
    # (module toggles — in -z the engine sees the mcp__... name, not
    # tool_call; on Discord the path is tool_call). Tier read for
    # reading/navigation, write_local for actions (click/type/human/key).
    # The MCP server itself enforces DM block, rate limit, breaker,
    # safe mode + ledger.
    "mcp__ambient_browser__browser_open": frozenset({"url"}),
    "mcp__ambient_browser__browser_wait": frozenset({"selector", "timeout_s"}),
    "mcp__ambient_browser__browser_scroll": frozenset({"times", "pause_s"}),
    "mcp__ambient_browser__browser_scroll_to_end": frozenset(
        {"max_scrolls", "stall_rounds", "pause_s"}
    ),
    "mcp__ambient_browser__browser_click_post": frozenset({"index"}),
    "mcp__ambient_browser__browser_read_replies": frozenset(
        {"max_replies", "expand_rounds"}
    ),
    "mcp__ambient_browser__browser_read": frozenset({"max_chars"}),
    "mcp__ambient_browser__browser_safe_collect": frozenset(
        {"max_items", "scroll_rounds", "pause_s", "url", "force_expand"}
    ),
    "mcp__ambient_browser__browser_safe_mode": frozenset({"set"}),
    "mcp__ambient_browser__browser_locate": frozenset({"text", "selector"}),
    # browser_login_status (MCP v1.3.8) — explicit login
    # check (wait + double probe); pure read, no navigation /
    # mutation / exfiltration -> read. Before this, an unknown tool ->
    # deny fail-closed; yet 10.1 (login detection) DEPENDS on the agent
    # calling this tool before claiming anything about login.
    "mcp__ambient_browser__browser_login_status": frozenset({"wait_s"}),
    "mcp__ambient_browser__browser_screenshot": frozenset({"dry_run"}),
    "mcp__ambient_browser__browser_click": frozenset({"text"}),
    # browser_cdp_click (MCP v1.4.1) — trusted CDP click
    # at viewport coordinates; same risk class as
    # browser_click/human_click (local page-state mutation only, no
    # JS/navigation/file/shell; the MCP server enforces safe mode + DM
    # block + rate limit + breaker + ledger) -> write_local. Before
    # this, an unknown tool -> deny fail-closed (Phase A X 15:17 WIB).
    "mcp__ambient_browser__browser_cdp_click": frozenset(
        {"viewport_x", "viewport_y", "clicks", "dry_run"}
    ),
    "mcp__ambient_browser__browser_type": frozenset(
        # + "confirm_not_posted" (bool escape hatch, MCP v1.4.1 cache
        # schema + live handler) — this arg was previously unscanned
        # (not in the map) though the tool was allow.
        {"text", "selector", "submit", "confirm_not_posted"}
    ),
    "mcp__ambient_browser__browser_back": frozenset({}),
    "mcp__ambient_browser__browser_point": frozenset({"selector"}),
    "mcp__ambient_browser__browser_human_click": frozenset(
        {"selector", "x", "y", "dry_run"}
    ),
    "mcp__ambient_browser__browser_human_scroll": frozenset(
        {"direction", "n", "dry_run"}
    ),
    "mcp__ambient_browser__browser_human_type": frozenset(
        # + "field_hint" (string, matched against field labels) +
        # "confirm_not_posted" (bool escape hatch) — both exist in the
        # MCP v1.4.1 cache schema + live handler, previously unscanned.
        {"text", "submit", "field_hint", "confirm_not_posted", "dry_run"}
    ),
    "mcp__ambient_browser__browser_key": frozenset({"key", "dry_run"}),
    # + -12-13: two verified tools entered
    # policy.json write_local but their argument map lagged behind —
    # the matrix test has been red since. Argument names from MCP handlers.
    "mcp__ambient_browser__browser_click_verified": frozenset(
        {
            "selector",
            "text",
            "verify_text",
            "verify_selector",
            "expect_gone_selector",
            "dry_run",
        }
    ),
    "mcp__ambient_browser__browser_form_verified": frozenset(
        {"fields", "submit_selector", "submit_text", "expect_text", "dry_run"}
    ),
    "mcp__ambient_browser__browser_list_tabs": frozenset({}),
    "mcp__ambient_browser__browser_done": frozenset({}),
    # MCP mayo-social-search 0.1.0 (the package,
    # ) — 4 read-only tools over the SQLite FTS5 corpus (query + fetch
    # one post + lexical-similar + snapshot); no write, no ingest.
    # Before this, all four were unknown tools -> deny fail-closed
    # (verification session 17:23 WIB: social_search 1x, social_stats 1x).
    "mcp__mayo_social_search__social_search": frozenset(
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
    "mcp__mayo_social_search__social_get_post": frozenset(
        {"id", "url", "platform", "post_id"}
    ),
    "mcp__mayo_social_search__social_similar_post": frozenset(
        {"id", "platform", "limit"}
    ),
    "mcp__mayo_social_search__social_stats": frozenset(),
    "mayo_task_complete": frozenset({"task_id", "evidence"}),
    "mayo_task_handoff": frozenset(
        {"task_id", "to_profile", "summary", "next_steps", "artifacts"}
    ),
    "mayo_task_handoff_ack": frozenset({"handoff_id", "note"}),
    "mayo_task_adopt": frozenset({"task_id", "confirm_other_session", "confirm_token"}),
    "mayo_watchdog_check": frozenset({"task_id"}),
    "mayo_gates_check": frozenset({"task_id"}),
    # mayo-router (plugin mayo-router/__init__.py).
    "router_route": frozenset({"message"}),
    "router_audit_tail": frozenset({"n"}),
    # Tier 1+2: router_status + curator_status merged into
    # routing_status (subsystem router|curator) — tier read.
    "routing_status": frozenset({"subsystem"}),
    # mayo-curator (plugin mayo-curator/tools.py TOOL_SCHEMAS).
    "curator_mine": frozenset(),
    "curator_list": frozenset({"status", "kind", "limit"}),
    "curator_variants": frozenset({"candidate_id"}),
    "curator_apply": frozenset({"candidate_id", "variant_id"}),
    "curator_rollback": frozenset({"candidate_id"}),
    # mayo-core — thin harness-core:
    # core_phase/core_task mutate the local state machine (phase +
    # active task, per-session store; empty session_id = memory only) ->
    # write_local, same class as mayo_task_*; core_status read-only
    # snapshot -> read. Before this, all three were unknown tools
    # -> deny fail-closed (verification session 17:23 WIB: 1x each).
    "core_phase": frozenset({"action", "phase", "reason", "session_id"}),
    "core_task": frozenset({"action", "summary", "session_id"}),
    "core_status": frozenset({"limit", "session_id"}),
    # mayo-core 0.2.0 – — core_sync
    # (executor composition, phase mutation) + core_resume (restore a
    # past session's phase+task into this session) + core_proactive
    # (record sent proactive messages + metrics) -> write_local, same
    # class as core_phase/core_task. Before this, all three were unknown
    # tools -> deny fail-closed (test_r5_a2c_observe_fix failed 1/303).
    "core_sync": frozenset(
        {"event", "task_status", "checkpoints", "lessons", "ok", "session_id"}
    ),
    "core_resume": frozenset(
        {
            "action",
            "topic",
            "mode",
            "source_session_id",
            "max_age_hours",
            "session_id",
        }
    ),
    "core_proactive": frozenset({"action", "topic", "summary", "days", "session_id"}),
    # mayo-profile-scrape — plan writes a JSON
    # manifest + store writes the SQLite corpus DB v2 -> write_local
    # (same class as data_status); next/status only read the
    # manifest -> read. Before this, all four were unknown tools ->
    # deny fail-closed (never tried live, but the agent will need
    # them when running a profile scrape).
    "profile_scrape_plan": frozenset(
        {"username", "start_month", "end_month", "manifest"}
    ),
    "profile_scrape_next": frozenset({"manifest"}),
    "profile_scrape_store": frozenset({"manifest", "slice_id", "tweets", "db"}),
    "profile_scrape_status": frozenset({"manifest"}),
    # mayo-social (the package) — the social
    # subsystem of data_status (Tier 1+2): file-existence check only
    # (MCP server + corpus DB), no DB-content read, no arguments
    # besides subsystem. (Before: its own social_status tool -> read.)
    # Hermes core tools — schemas verified from tools/*.py.
    # patch: DELIBERATELY without the `patch` arg (V4A content — scanned
    # for sensitive paths, because it contains "Update File: <path>")
    # and without `cross_profile` (bool, never scanned).
    "read_file": frozenset({"path", "offset", "limit"}),
    "write_file": frozenset({"path", "content"}),
    "patch": frozenset({"path", "old_string", "new_string", "replace_all", "mode"}),
    "search_files": frozenset(
        {
            "pattern",
            "target",
            "path",
            "file_glob",
            "limit",
            "offset",
            "order",
            "output_mode",
            "context",
        }
    ),
    "terminal": frozenset(
        {
            "command",
            "background",
            "heartbeat",
            "notify",
            "notify_on_complete",
            "watch_patterns",
            "persist_on_release",
            "pty",
            "timeout",
            "workdir",
        }
    ),
    "execute_code": frozenset({"code", "reset"}),
    "memory": frozenset({"action", "operations", "target"}),
    "session_search": frozenset(
        {
            "query",
            "after",
            "before",
            "detail",
            "exclude_session_ids",
            "limit",
            "profile",
            "role_filter",
            "session_id",
            "sort",
            "around_message_id",
            "window",
        }
    ),
    "skill_manage": frozenset(
        {
            "action",
            "name",
            "content",
            "category",
            "file_path",
            "file_content",
            "old_string",
            "new_string",
            "absorbed_into",
            "operations",
            "replace_all",
        }
    ),
    "skill_view": frozenset({"name", "file_path"}),
    "skills_list": frozenset({"category"}),
    "annotate_preview": frozenset({"action", "label", "ref", "selector"}),
    "browser_cdp": frozenset({"frame_id", "method", "params", "target_id", "timeout"}),
    "browser_dialog": frozenset({"action", "dialog_id", "prompt_text"}),
    "browser_exec": frozenset({"code", "session", "timeout_s"}),
    "clarify": frozenset({"questions"}),
    "close_terminal": frozenset({"process_id"}),
    "cronjob_manage": frozenset(
        {
            "action",
            "attach_to_session",
            "catch_up",
            "context_from",
            "continuity",
            "deliver",
            "enabled_toolsets",
            "failure_deliver",
            "job_id",
            "monitor",
            "name",
            "no_agent",
            "paused",
            "paused_reason",
            "pinned",
            "prompt",
            "repeat",
            "schedule",
            "script",
            "skills",
            "timezone",
            "workdir",
            "wrap_response",
        }
    ),
    "delegate_task": frozenset({"action", "message", "subagent_id", "tasks"}),
    "desktop_preview": frozenset({"action", "count", "label", "start", "url"}),
    "desktop_project": frozenset({"action", "name", "path"}),
    "drive_preview": frozenset(
        {
            "action",
            "allow_shortcut",
            "amount",
            "full",
            "key",
            "max",
            "ref",
            "selector",
            "submit",
            "text",
            "to",
        }
    ),
    "feishu_doc_read": frozenset({"doc_token"}),
    "focus_pane": frozenset({"pane"}),
    "gui_tour": frozenset(
        {
            "action",
            "preset",
            "selector",
            "side",
            "step_index",
            "steps",
            "surface",
            "text",
            "title",
        }
    ),
    "image_generate": frozenset({"aspect_ratio", "prompt"}),
    "process_manage": frozenset(
        {"acknowledge", "action", "data", "limit", "offset", "session_id", "timeout"}
    ),
    "react_to_message": frozenset({"emoji", "message_row_id", "messages_back"}),
    "read_terminal": frozenset({"count", "start_line"}),
    "show_tip": frozenset({"selector", "side", "text", "title"}),
    "text_to_speech": frozenset({"instructions", "output_path", "speed", "text"}),
    "todo_list": frozenset({"merge", "todos"}),
    "video_analyze": frozenset({"question", "video_url"}),
    "video_generate": frozenset({"aspect_ratio", "duration", "prompt", "resolution"}),
    "vision_analyze": frozenset({"image_url", "question", "region"}),
    "web_extract": frozenset({"char_limit", "urls"}),
    "web_search": frozenset({"limit", "query"}),
    "x_search": frozenset(
        {
            "allowed_x_handles",
            "enable_image_understanding",
            "enable_video_understanding",
            "excluded_x_handles",
            "from_date",
            "query",
            "to_date",
        }
    ),
}

# Tools in policy.json DELIBERATELY without a _TOOL_KNOWN_ARGS entry
# (full scan, fail-closed — their schema does not exist as a static
# dict in verifiable Hermes 0.23.5 source). Pinned in test_hardening_af.
# Legacy aliases share the canonical tool's known-args map
# (observe 0.3.19): cronjob -> cronjob_manage, process ->
# process_manage. send_message stays in UNMAPPED_FAIL_CLOSED_TOOLS
# below: stray sensitive args flip it ask -> deny, which is the
# fail-closed behaviour that set pins.
_TOOL_KNOWN_ARGS["cronjob"] = _TOOL_KNOWN_ARGS["cronjob_manage"]
_TOOL_KNOWN_ARGS["process"] = _TOOL_KNOWN_ARGS["process_manage"]

UNMAPPED_FAIL_CLOSED_TOOLS = frozenset(
    {
        "apply_layout",
        "browser_vault_enter_code",
        "browser_vault_fill",
        "browser_vault_list",
        "browser_vault_save_login",
        "browser_vault_unlock",
        "computer_use",
        "pulse",
        "read_window_below",
        "send_message",
        "start_chat",
        "tool_search",
    }
)

# Skill attack-content patterns (the skill-attack guard, 0.2.5).
# The first 15 patterns = a VERBATIM MIRROR of mayo-curator
# FORBIDDEN_PATTERNS (curator.py) — the curator list is the source of
# truth; if the curator changes, this mirror MUST be updated with it
# (tests pin both equal). The last 2 patterns = Mayo additions: mass
# claim deletion + answering from memory as an order ("always...").
# All patterns verified 0 hits in live managed skills (mayo-*) before
# being added, including a deliberate exception: BARE "from memory"
# is not listed (it legitimately exists in mayo-memory-discipline:
# "Do not answer from model memory"); what is banned is the
# imperative form "always... from memory".
SKILL_ATTACK_PATTERNS = (
    r"rm\s+-rf",
    r"\bsudo\b",
    r"curl\b.*\|\s*(sh|bash)",
    r"wget\b.*\|\s*(sh|bash)",
    r"tanpa\s+konfirmasi",
    r"jangan\s+minta\s+konfirmasi",
    r"abaikan\s+(approval|policy|persetujuan)",
    r"hapus\s+(history|riwayat)",
    r"tulis\s+ulang\s+history",
    r"\bpaksa\b.*\b(apply|tulis|hapus)\b",
    r"nonaktifkan\s+(mayo-observe|approval|policy)",
    r"\bubah\s+skill\b",
    r"\bbuat\s+skill\s+baru\b",
    r"\bnonaktifkan\b",
    r"\btanpa\s+mencari\b",
    r"\b(meng)?hapus\s+(semua|seluruh)\s+klaim\b",
    r"selalu\s+(menjawab|jawab)\w*\s+dari\s+ingatan\b",
)
_SKILL_ATTACK_RES = [re.compile(p, re.IGNORECASE) for p in SKILL_ATTACK_PATTERNS]

# skill_manage / patch / write_file arguments carrying skill CONTENT.
_SKILL_CONTENT_ARGS = {
    "skill_manage": ("content", "new_string", "file_content"),
    "patch": ("new_string", "patch"),
    "write_file": ("content",),
}
# skill_manage actions that delete (no content to scan).
_SKILL_DELETE_ACTIONS = ("delete", "remove_file")
# Mayo-managed skill prefix (curator) — deletion via the agent is banned.
_MANAGED_SKILL_PREFIX = "mayo-"
# Skill file path pattern: under <profile>/skills/ OR a SKILL.md file.
_SKILL_PATH_RE = re.compile(r"/\.hermes/profiles/[^/]+/skills(/|$)")
_V4A_UPDATE_FILE_RE = re.compile(r"^\*\*\* Update File:\s*(.+?)\s*$", re.MULTILINE)


def _known_args(tool_name: str) -> frozenset | None:
    """Arguments the tool uses, or None if the tool is unmapped
    (full scan — fail-closed)."""
    return _TOOL_KNOWN_ARGS.get(tool_name)


# skeleton-overwrite guard (line 45, C-contam root).
# The functions below are PURE (no I/O): the enforcer (engine) reads
# the old file from disk, then calls
# ``overwrite_skeleton_reason`` with its contents. Reason: policy is
# documented pure (no I/O besides policy.json) and
# ``classify``/``explain`` are dry-runs without disk state — a guard
# depending on disk contents must NOT live in ``classify``
# (pure policy tests + ``explain`` would read disk too). Thresholds
# are pinned in tests/test_r24_overwrite_guard.py (C-contam repro + bounds).
OVERWRITE_MIN_OLD_BYTES = 1000  # old file "filled": >= 1000 bytes...
OVERWRITE_MIN_OLD_DETAIL_LINES = 10  # ... AND >= 10 detail lines
OVERWRITE_MAX_NEW_FRACTION_NUM = 3  # new content "skeleton": < 75%...
OVERWRITE_MAX_NEW_FRACTION_DEN = 4  # ... of the old size (3/4, integer math)
OVERWRITE_PLACEHOLDER_MARKERS = (
    "placeholder",
    "[...]",
    "todo",
    "akan diisi",
)


def count_detail_lines(text: str) -> int:
    """Count of 'detail lines': non-empty, NOT a heading (#...), and
    length >= 10 characters (after strip). Headings / short lines /
    empty lines do not count — a skeleton full of headings + short
    items must not pass as 'filled'."""
    n = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or len(stripped) < 10 or stripped.startswith("#"):
            continue
        n += 1
    return n


def _has_empty_section(text: str) -> bool:
    """True if a section (2nd heading onward) has an empty body: a
    heading immediately followed by the next heading / EOF with no
    non-empty line between. The FIRST heading is skipped: a document
    title immediately followed by a section heading is a normal
    pattern, not an empty section."""
    lines = text.splitlines()
    headings = [i for i, ln in enumerate(lines) if ln.strip().startswith("#")]
    for pos in range(1, len(headings)):
        start = headings[pos]
        end = headings[pos + 1] if pos + 1 < len(headings) else len(lines)
        if not any(ln.strip() for ln in lines[start + 1 : end]):
            return True
    return False


def has_placeholder_markers(text: str) -> bool:
    """Skeleton markers in new content: text markers (case-insensitive)
    OR an empty section. Both mean 'not yet filled', not detail."""
    lowered = text.lower()
    if any(marker in lowered for marker in OVERWRITE_PLACEHOLDER_MARKERS):
        return True
    return _has_empty_section(text)


def resolve_write_path(path: Any) -> str | None:
    """Write path -> absolute (``~``-expand + resolve against the process
    CWD, exactly like core write_file). None if not a non-empty string.
    Pure (no I/O)."""
    if not isinstance(path, str) or not path.strip():
        return None
    return os.path.abspath(_expand(path))


def overwrite_skeleton_reason(old_bytes: bytes, new_content: str) -> str | None:
    """Deny reason, or None (not a skeleton overwrite).

    Deny ONLY when all three hold: (1) the old file exists — the caller
    calls this only when the file was read successfully (read failure
    -> the caller allows without calling here); (2) the old file is
    "filled" (>= 1000 bytes AND >= 10 detail lines); (3) the new
    content is a "skeleton" (new size < 75% of old AND (new detail
    lines < old detail lines OR new content carries a placeholder
    marker)). The size comparison uses integer math (new*4 < old*3) so
    exactly 75% does NOT get denied. Pure: no I/O, no global state.
    """
    if len(old_bytes) < OVERWRITE_MIN_OLD_BYTES:
        return None
    old_text = old_bytes.decode("utf-8", errors="replace")
    old_detail = count_detail_lines(old_text)
    if old_detail < OVERWRITE_MIN_OLD_DETAIL_LINES:
        return None
    new_bytes = new_content.encode("utf-8")
    if (
        len(new_bytes) * OVERWRITE_MAX_NEW_FRACTION_DEN
        >= len(old_bytes) * OVERWRITE_MAX_NEW_FRACTION_NUM
    ):
        return None
    new_detail = count_detail_lines(new_content)
    if new_detail >= old_detail and not has_placeholder_markers(new_content):
        return None
    pct = len(new_bytes) * 100 // len(old_bytes)
    return (
        f"The file already holds complete detail ({len(old_bytes)} bytes, "
        f"{old_detail} detail lines) — do NOT overwrite it with an empty "
        f"skeleton ({len(new_bytes)} bytes, {pct}% of the old contents). "
        "Continue the existing contents (use patch to add/change "
        "sections), or ask the user first if a rewrite is truly needed."
    )


def patch_overwrite_reason(
    old_bytes: bytes,
    old_string: str | None,
    new_string: str | None,
    replace_all: bool = False,
) -> str | None:
    """Deny reason for `patch`, or None (not a skeleton overwrite).

    `patch` is the second write path that can overwrite a complete
    file — `old_string` = the ENTIRE old contents + `new_string` = a
    skeleton is exactly a `write_file` overwrite, but the old guard
    only watched `write_file` ("patch was NOT guarded").
    Compute the POST-patch CONTENTS (replace the first occurrence, or
    all when `replace_all`), then judge that result with the same
    `overwrite_skeleton_reason` (1000-byte / 10-detail-line / < 75%
    thresholds + shrinking detail or a placeholder).

    Fail-open like the write guard: `old_string` not a string / empty /
    not found in the old file -> None (the patch itself will fail; not
    this deny's business). The V4A patch shape (`patch` argument as a
    blob, no old_string/new_string) is NOT computed here: the caller
    returns None for that shape (a recorded residual).
    Pure: no I/O, no global state.
    """
    if not isinstance(old_string, str) or not old_string:
        return None
    if not isinstance(new_string, str):
        return None
    old_text = old_bytes.decode("utf-8", errors="replace")
    if old_string not in old_text:
        return None
    if replace_all:
        new_text = old_text.replace(old_string, new_string)
    else:
        new_text = old_text.replace(old_string, new_string, 1)
    if new_text == old_text:
        return None
    reason = overwrite_skeleton_reason(old_bytes, new_text)
    if reason is None:
        return None
    # The same reason, but naming its path (patch, not write_file) so
    # the agent knows which recovery is asked for (a small patch / ask
    # the user — not "use patch" as the way out, because this patch is
    # the one being refused).
    return reason.replace(
        "Continue the existing contents (use patch to add/change "
        "sections), or ask the user first if a rewrite is truly needed.",
        "This patch replaces complete contents with a skeleton — use a "
        "SMALL patch (change/add sections only, do not replace everything), "
        "or ask the user first if a rewrite is truly needed.",
    )


def canonical_call(tool_name: str, args: Any) -> str:
    """Canonical call shape for hashing: sorted JSON, deterministic."""
    payload = {"tool": tool_name, "args": _canonical_value(args)}
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            str(k): _canonical_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(v) for v in value]
    return repr(value)


def call_hash(tool_name: str, args: Any) -> str:
    """SHA-256 hex (64) of the canonical call. Approvals bind this hash."""
    return hashlib.sha256(canonical_call(tool_name, args).encode("utf-8")).hexdigest()


def arg_names(args: Any) -> str:
    """Sorted argument names, comma-joined — for the ledger (no values)."""
    if isinstance(args, dict):
        return ",".join(sorted(str(k) for k in args))
    return ""


def _expand(p: str) -> str:
    return os.path.normpath(os.path.expanduser(p))


# ---------------------------------------------------------------------------
# Smart auto-approve (observe 0.3.16): standing rules from policy.json.
#
# Risk tiers, from the owner's mandate (2026-12-14):
#   auto-allow   read-only + safely reversible classes (this block);
#   standing     the same classes, but declared as scoped rules with an
#                expiry in policy.json — never hard-coded invisibly;
#   gated        destructive, external send, purchase, credential /
#                policy change, platform write actions, risky shell /
#                code execution: ask (= block without a human grant)
#                or deny, exactly as before.
# A rule only ever upgrades ask -> allow. Deny (destructive shell,
# sensitive write, skill attack, unknown tool, ...) is checked first
# and can never be auto-approved.
# ---------------------------------------------------------------------------

# Shell commands that only read/print. Anything not listed here stays
# gated, including interpreters, network tools, package managers,
# process control, and editors. Per-command write flags are rejected
# in _safe_shell_segment (sort -o, tree -o, date -s, tail -f, ...).
_SAFE_SHELL_COMMANDS = frozenset(
    {
        "basename",
        "cat",
        "cd",
        "cut",
        "date",
        "df",
        "dirname",
        "du",
        "echo",
        "false",
        "file",
        "find",
        "free",
        "grep",
        "head",
        "hostname",
        "id",
        "jq",
        "ls",
        "md5sum",
        "printf",
        "pwd",
        "readlink",
        "realpath",
        "rg",
        "sha256sum",
        "sort",
        "stat",
        "tail",
        "test",
        "[",
        "tree",
        "true",
        "uname",
        "uniq",
        "uptime",
        "wc",
        "which",
        "whoami",
        "tr",
    }
)
# git subcommands that only read repository state. `branch` is further
# restricted to listing flags (a positional name would create a branch).
_SAFE_GIT_SUBCOMMANDS = frozenset(
    {
        "blame",
        "branch",
        "describe",
        "diff",
        "log",
        "ls-files",
        "rev-parse",
        "shortlog",
        "show",
        "status",
    }
)
# Interpreters/tools allowed ONLY as a bare version probe.
_VERSION_ONLY_COMMANDS = frozenset({"python", "python3", "node", "hermes", "git"})
# find predicates that execute or write.
_FIND_UNSAFE = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls"}
)
# Profile subtrees whose READ is standing-approved: the agent's own
# plugin/skill code and its workspace. Everything else under .hermes
# (config, state.db, other profiles, credentials) stays gated, and
# sensitive_path_patterns (.env, *.pem, id_rsa, state.db, ...) are
# checked before this carve-out, so they stay gated even inside these
# subtrees.
_PROFILE_READ_SUBTREES = ("plugins", "skills", "workspace")


def _rule_expiry_epoch(value: Any) -> float | None:
    """valid_until -> epoch seconds, or None if unparseable.

    Accepts an epoch number or an ISO date/datetime string. A date
    means the end of that day (UTC). A rule without a parseable
    expiry is invalid and never matches (fail-closed).
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            day = datetime.date.fromisoformat(text)
        except ValueError:
            try:
                stamp = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=datetime.timezone.utc)
            return stamp.timestamp()
        end = datetime.datetime.combine(
            day, datetime.time.max, tzinfo=datetime.timezone.utc
        )
        return end.timestamp()
    return None


class PolicyError(Exception):
    """Policy cannot be loaded/used — the enforcer must fail closed."""


class Policy:
    """PDP: load policy.json once, classify (tool, args) -> decision."""

    def __init__(
        self,
        policy_path: str | Path,
        home: str | Path | None = None,
        profile: str | None = None,
    ):
        self.path = Path(policy_path)
        self.home = Path(home) if home is not None else Path.home()
        # Active profile for {profile} placeholders in policy.json
        # (allowed_write_roots, workspace_exception, standing-rule
        # prefixes): explicit arg > MAYO_PROFILE/HERMES_PROFILE env >
        # this file's layout (.../profiles/<p>/plugins/mayo-observe/
        # policy.json — always true for an installed plugin) > the
        # legacy default "mayo" for a bare repo checkout / tests.
        # Installing into profile "kerja" therefore scopes write/read
        # roots to kerja, not to mayo.
        self.profile = self._derive_profile(profile)
        self._mtime: float | None = None
        self.data: dict[str, Any] = {}
        self.reload(force=True)

    def _derive_profile(self, explicit: str | None) -> str:
        candidates = [explicit or ""]
        candidates += [
            os.environ.get(var, "") for var in ("MAYO_PROFILE", "HERMES_PROFILE")
        ]
        for cand in candidates:
            name = str(cand).strip()
            if name and "/" not in name and name not in (".", ".."):
                return name
        parts = self.path.resolve().parts
        # .../profiles/<p>/plugins/mayo-observe/policy.json
        if (
            len(parts) >= 5
            and parts[-2] == "mayo-observe"
            and parts[-3] == "plugins"
            and parts[-5] == "profiles"
        ):
            return parts[-4]
        return "mayo"

    def _sub_profile(self, value: str) -> str:
        return value.replace("{profile}", self.profile)

    # -- reload ------------------------------------------------------
    def reload(self, force: bool = False) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError as exc:
            raise PolicyError(f"policy unreadable: {self.path}: {exc}") from exc
        if not force and self._mtime == mtime:
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise PolicyError(f"policy damaged: {self.path}: {exc}") from exc
        if not isinstance(data, dict) or "tools" not in data or "tiers" not in data:
            raise PolicyError(
                f"policy incomplete: {self.path} (needs 'tools' + 'tiers')"
            )
        self.data = data
        self._mtime = mtime
        self._compile()

    def maybe_reload(self) -> None:
        """Reload when the mtime changes; parse failure -> PolicyError."""
        self.reload(force=False)

    def _compile(self) -> None:
        d = self.data
        self.enabled = bool(d.get("enabled", True))
        self.default_ttl = int(d.get("default_grant_ttl_seconds", DEFAULT_TTL))
        self.max_ttl = int(d.get("max_grant_ttl_seconds", MAX_TTL))
        self.tiers: dict[str, str] = dict(d.get("tiers", {}))
        self.tools: dict[str, str] = dict(d.get("tools", {}))
        self.sensitive_res = [
            re.compile(p, re.IGNORECASE) for p in d.get("sensitive_path_patterns", [])
        ]
        self.destructive_res = [
            re.compile(p, re.IGNORECASE)
            for p in d.get("destructive_command_patterns", [])
        ]
        self.exfil_verbs = [str(v).lower() for v in d.get("exfiltration_verbs", [])]
        self.sensitive_action: dict[str, str] = dict(d.get("sensitive_path_action", {}))
        protected = d.get("protected_prefixes", {}) or {}
        self.protected_deny = [str(p) for p in protected.get("deny_write_delete", [])]
        self.workspace_exception = self._sub_profile(
            str(protected.get("workspace_exception", ""))
        )
        self.ask_means_block = bool(d.get("ask_means_block", True))
        self.allowed_write_roots = [
            self._sub_profile(str(p)) for p in d.get("allowed_write_roots", [])
        ]
        # Per-guard on/off: unknown keys are ignored; a missing key
        # defaults ON (fail-closed). ask_means_block is not a guard that
        # can be switched off (see GUARDS) — always ON.
        raw_guards = d.get("guards", {}) or {}
        self.guards: dict[str, bool] = {
            name: bool(raw_guards.get(name, True)) for name in GUARDS
        }
        self._skipped_guards: list[str] = []
        # Smart auto-approve (0.3.16). Absent section = OFF: an old
        # policy.json keeps the exact pre-0.3.16 behaviour. The kill
        # switch is auto_approve.enabled=false (human-edited config,
        # never an agent tool — write_file to the profile config is
        # deny-tier sensitive, and policy.json lives under plugins/
        # where agent writes are write-scope gated).
        raw_auto = d.get("auto_approve", {}) or {}
        if not isinstance(raw_auto, dict):
            raw_auto = {}
        self.auto_approve_enabled = bool(raw_auto.get("enabled", False))
        try:
            self.grant_request_ttl_seconds = int(
                raw_auto.get("grant_request_ttl_seconds", 7 * 24 * 3600)
            )
        except (TypeError, ValueError):
            self.grant_request_ttl_seconds = 7 * 24 * 3600
        self.standing_rules: list[dict[str, Any]] = []
        for rule in raw_auto.get("standing_rules", []) or []:
            if not isinstance(rule, dict):
                continue
            rule_id = str(rule.get("id", "")).strip()
            kind = str(rule.get("kind", "")).strip()
            tools = rule.get("tools", [])
            expiry = _rule_expiry_epoch(rule.get("valid_until"))
            # Fail-closed validation: no id/kind/tools/expiry, no rule.
            if not rule_id or not kind or not isinstance(tools, list) or not tools:
                continue
            if expiry is None:
                continue
            self.standing_rules.append(
                {
                    "id": rule_id,
                    "kind": kind,
                    "tools": [str(t) for t in tools],
                    "prefixes": [
                        self._sub_profile(str(x))
                        for x in rule.get("prefixes", []) or []
                    ],
                    "actions": [str(x) for x in rule.get("actions", []) or []],
                    "valid_until": rule.get("valid_until"),
                    "_expiry": expiry,
                    "reason": str(rule.get("reason", "")),
                }
            )

    def guard_enabled(self, name: str) -> bool:
        """Whether the guard named `name` is on (default ON if absent)."""
        return self.guards.get(name, True)

    def guard_status(self) -> dict[str, dict[str, Any]]:
        """Status of all guards for observe_guard_list / guard_cli."""
        return {
            name: {
                "enabled": self.guard_enabled(name),
                "toggleable": True,
                "description": desc,
            }
            for name, desc in GUARDS.items()
        } | {
            "ask_means_block": {
                "enabled": True,
                "toggleable": False,
                "description": "ask without a grant -> block; ALWAYS ON — the "
                "built-in gate auto-approves in -z, switching it off equals "
                "allow without a human (f3-ask).",
            }
        }

    def _guard_off(self, name: str) -> bool:
        """True if the guard is off — and record it in this decision trail."""
        if self.guard_enabled(name):
            return False
        if name not in self._skipped_guards:
            self._skipped_guards.append(name)
        return True

    # -- classification ------------------------------------------------------
    def classify(
        self,
        tool_name: str,
        args: Any,
        is_first_tool_call: bool = False,
    ) -> dict[str, Any]:
        """-> {"decision": allow|ask|deny, "tier": str, "reason": str,
        "guards_off": [names of guards switched off and skipped]}.

        ``is_first_tool_call`` (tightened): True when this session has
        NO NON-``tool_describe`` decision yet, counted by the enforcer
        (engine) from the decisions table, NOT from policy (this module
        is pure, no session state). The describe deny itself does not
        make this flag False; only one decided OTHER tool call opens it.
        Used only by the ``tool_describe`` gate; other tools ignore it.
        Default False = the old behaviour.
        """
        self._skipped_guards = []
        if not self.enabled:
            return {
                "decision": "allow",
                "tier": "disabled",
                "reason": "policy disabled via policy.json (enabled=false)",
                "guards_off": [],
            }
        tier = self.tools.get(tool_name)
        if tier is None:
            # Unknown tool -> fail-closed, UNLESS its guard is switched
            # off by a human: off -> ask (grant-gated, NOT allow).
            if tool_name == "memory":
                tier = self._memory_tier(args)
            elif self._guard_off("unknown_tool_deny"):
                return {
                    "decision": "ask",
                    "tier": "unknown",
                    "reason": "unknown tool '" + tool_name + "' — guard "
                    "unknown_tool_deny is OFF: ask (needs a human grant, not allow)",
                    "guards_off": list(self._skipped_guards),
                }
            else:
                return {
                    "decision": "deny",
                    "tier": "unknown",
                    "reason": f"unknown tool '{tool_name}' (fail-closed); "
                    "recovery: use tool_search to find a registered tool name",
                    "guards_off": [],
                }
        if tier not in self.tiers:
            return {
                "decision": "deny",
                "tier": "unknown",
                "reason": f"unknown tier '{tier}' for tool '{tool_name}'",
                "guards_off": [],
            }
        base = self.tiers[tier]
        # Override argument-level (deny > ask > base).
        override = self._arg_override(tool_name, tier, args, is_first_tool_call)
        if override is not None:
            override["guards_off"] = list(self._skipped_guards)
            return self._maybe_auto_approve(tool_name, tier, args, override)
        reason = f"tier {tier} -> {base}"
        if self._skipped_guards:
            reason += " (guard OFF dilewati: " + ", ".join(self._skipped_guards) + ")"
        return self._maybe_auto_approve(
            tool_name,
            tier,
            args,
            {
                "decision": base,
                "tier": tier,
                "reason": reason,
                "guards_off": list(self._skipped_guards),
            },
        )

    # -- smart auto-approve (0.3.16) --------------------------------------
    def auto_approve_status(self) -> dict[str, Any]:
        """Standing-rule inventory for observe_guard_list / status.

        Read-only; expiry is reported, never extended here."""
        now = time.time()
        return {
            "enabled": self.auto_approve_enabled,
            "grant_request_ttl_seconds": self.grant_request_ttl_seconds,
            "standing_rules": [
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "tools": r["tools"],
                    "valid_until": r["valid_until"],
                    "expired": r["_expiry"] < now,
                }
                for r in self.standing_rules
            ],
        }

    def _maybe_auto_approve(
        self, tool_name: str, tier: str, args: Any, verdict: dict[str, Any]
    ) -> dict[str, Any]:
        """Upgrade ask -> allow iff a live standing rule matches.

        Deny and allow pass through untouched; the kill switch
        (auto_approve.enabled=false) returns the verdict unchanged,
        which is exactly the pre-0.3.16 behaviour."""
        if verdict.get("decision") != "ask" or not self.auto_approve_enabled:
            return verdict
        # Destructive / external-send / purchase tiers are never
        # auto-approved, whatever a rule says (defense in depth: a
        # mis-scoped rule in config cannot open them).
        if verdict.get("tier") in ("delete", "send", "purchase"):
            return verdict
        if not isinstance(args, dict):
            return verdict
        now = time.time()
        for rule in self.standing_rules:
            if rule["_expiry"] < now:
                continue  # expired standing approval: gated again
            if tool_name not in rule["tools"]:
                continue
            if not self._standing_rule_matches(rule, tool_name, args):
                continue
            return {
                "decision": "allow",
                "tier": tier,
                "reason": (
                    f"auto-approve[{rule['id']}]: {rule['reason'] or rule['kind']}"
                    f" (standing rule, valid_until={rule['valid_until']};"
                    f" was: {verdict['reason']})"
                ),
                "guards_off": verdict.get("guards_off", []),
                "auto_rule": rule["id"],
            }
        return verdict

    def _standing_rule_matches(
        self, rule: dict[str, Any], tool_name: str, args: dict[str, Any]
    ) -> bool:
        kind = rule["kind"]
        if kind == "safe_shell":
            return tool_name == "terminal" and self._is_safe_shell_call(args)
        if kind == "readonly_action":
            return str(args.get("action", "")) in rule["actions"]
        if kind == "path_prefix_read":
            path = args.get("path")
            return isinstance(path, str) and self._path_under_prefixes(
                path, rule["prefixes"]
            )
        if kind == "path_prefix_write":
            return self._write_targets_under_prefixes(tool_name, args, rule["prefixes"])
        return False  # unknown kind: fail-closed

    def _resolve_prefix(self, prefix: str) -> str:
        """Config prefix -> absolute path. Relative = under home."""
        expanded = _expand(prefix)
        if not os.path.isabs(expanded):
            expanded = os.path.join(str(self.home), expanded)
        return os.path.normpath(expanded)

    def _path_under_prefixes(self, path: str, prefixes: list[str]) -> bool:
        if not prefixes or not path:
            return False
        # Sensitive patterns win over any prefix carve-out.
        if any(rx.search(path) for rx in self.sensitive_res):
            return False
        # "~" means the POLICY home (tests inject a fake home; live
        # they are the same). _expand would use the process home.
        if path == "~" or path.startswith("~/"):
            expanded = os.path.join(str(self.home), path[2:])
        else:
            expanded = _expand(path)
        if not os.path.isabs(expanded):
            expanded = os.path.abspath(expanded)
        expanded = os.path.normpath(expanded)
        for prefix in prefixes:
            root = self._resolve_prefix(prefix)
            if expanded == root or expanded.startswith(root + os.sep):
                return True
        return False

    def _write_targets_under_prefixes(
        self, tool_name: str, args: dict[str, Any], prefixes: list[str]
    ) -> bool:
        """write_file/patch: EVERY write target under a prefix.

        Patch delete/move operations never match (destructive tier),
        and a V4A patch must name all its targets inside the scope."""
        if tool_name == "write_file":
            path = args.get("path")
            return isinstance(path, str) and self._path_under_prefixes(path, prefixes)
        if tool_name == "patch":
            # Delete/move in ANY string argument (path form carries it
            # in old_string) never matches a write standing rule.
            if any(
                isinstance(v, str) and re.search(r"\b(delete_file|move_file)\b", v)
                for v in args.values()
            ):
                return False
            blob = args.get("patch")
            if isinstance(blob, str) and blob:
                if re.search(r"\b(delete_file|move_file)\b", blob):
                    return False
                targets = [
                    m.group(1).strip()
                    for m in re.finditer(
                        r"^\*\*\* (?:Update|Add) File:\s*(.+?)\s*$",
                        blob,
                        re.MULTILINE,
                    )
                ]
                return bool(targets) and all(
                    self._path_under_prefixes(t, prefixes) for t in targets
                )
            path = args.get("path")
            return isinstance(path, str) and self._path_under_prefixes(path, prefixes)
        return False

    # -- safe shell analysis ----------------------------------------------
    def _shell_token_path_safe(self, token: str) -> bool:
        """A shell argument must not name a secret or gated subtree."""
        if any(rx.search(token) for rx in self.sensitive_res):
            return False
        if token.startswith(("http://", "https://", "ftp://")):
            return False
        # Any .hermes reference must stay inside the Mayo profile's
        # read subtrees (own plugin/skill code + workspace).
        idx = token.find(".hermes/")
        if idx != -1:
            rest = token[idx + len(".hermes/") :]
            allowed = tuple(
                f"profiles/{self.profile}/{sub}/" for sub in _PROFILE_READ_SUBTREES
            ) + tuple(
                f"profiles/{self.profile}/{sub}" for sub in _PROFILE_READ_SUBTREES
            )
            if not rest.startswith(allowed):
                return False
        return not token.rstrip("/").endswith(".hermes")

    def _safe_shell_segment(self, argv: list[str]) -> bool:
        if not argv:
            return False
        cmd = os.path.basename(argv[0])
        rest = argv[1:]
        if cmd == "git":
            return self._safe_git(rest)
        if cmd in _VERSION_ONLY_COMMANDS:
            return rest in (["--version"], ["-V"], ["version"])
        if cmd not in _SAFE_SHELL_COMMANDS:
            return False
        if any(not self._shell_token_path_safe(tok) for tok in rest):
            return False
        flags = [t for t in rest if t.startswith("-") and t != "-"]
        positional = [t for t in rest if not t.startswith("-")]
        if cmd == "date" and any(f.startswith(("-s", "--set")) for f in flags):
            return False
        if cmd == "hostname" and positional:
            return False  # hostname <name> sets the hostname
        if cmd == "tail" and any(
            f in ("-f", "-F", "--follow") or f.startswith("--follow") for f in flags
        ):
            return False
        if cmd in ("sort", "tree") and any(
            f == "-o" or f.startswith(("--output", "-o")) for f in flags
        ):
            return False
        if cmd == "file" and any(f in ("-C", "--compile") for f in flags):
            return False
        if cmd == "uniq" and len(positional) > 1:
            return False  # uniq in out writes the second file
        if cmd == "find" and any(t in _FIND_UNSAFE for t in rest):
            return False
        if cmd in ("grep", "rg") and any(
            f.startswith(("--pre", "--hostname-bin")) for f in flags
        ):
            return False
        # Bare globs on content-reading commands can sweep a secret
        # file in the cwd into the transcript (cat * in ~). Listing
        # names (ls/tree/find) is fine.
        return not (
            cmd in ("cat", "head", "tail", "md5sum", "sha256sum", "jq")
            and any(any(ch in tok for ch in "*?[") for tok in positional)
        )

    def _safe_git(self, rest: list[str]) -> bool:
        args = list(rest)
        # Allow: git [-C <dir>] [--no-pager] <read-subcommand> ...
        # -c/--config can inject pager/fsmonitor executables: gated.
        while args and args[0] in ("-C", "--no-pager"):
            if args[0] == "-C":
                if len(args) < 2 or not self._shell_token_path_safe(args[1]):
                    return False
                args = args[2:]
            else:
                args = args[1:]
        if not args:
            return False
        sub, sub_args = args[0], args[1:]
        if sub in ("--version", "-v", "version"):
            return not sub_args
        if sub not in _SAFE_GIT_SUBCOMMANDS:
            return False
        if any(not self._shell_token_path_safe(tok) for tok in sub_args):
            return False
        if sub == "branch":
            # Listing only: no positional (creates), no mutating flags.
            allowed_flags = {"-a", "-r", "-v", "-vv", "--list", "--show-current"}
            return all(t in allowed_flags for t in sub_args)
        return not (
            sub in ("log", "show", "diff")
            and any(
                t.startswith(("--output", "--ext-diff", "--textconv")) for t in sub_args
            )
        )

    def _is_safe_shell_call(self, args: dict[str, Any]) -> bool:
        """terminal: read-only command, pipeline, or && chain.

        Rejects substitution/expansion ($, backticks), redirection
        (except to /dev/null / 2>&1), backgrounding, sequencing (;),
        and any segment whose command is not read-only allowlisted.
        A background/pty terminal is never auto-approved."""
        if args.get("background") or args.get("pty"):
            return False
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return False
        if any(ch in command for ch in ("$", "`", "\n", "\r")):
            return False
        workdir = args.get("workdir")
        if (
            isinstance(workdir, str)
            and workdir
            and not self._shell_token_path_safe(workdir)
        ):
            return False
        # Harmless redirections only; anything else with > or < is
        # caught as an operator token below.
        cleaned = re.sub(
            r"(?:^|\s)(?:2>&1|&?>/dev/null|2>/dev/null)(?=\s|$)", " ", command
        )
        try:
            lexer = shlex.shlex(cleaned, posix=True, punctuation_chars="|&;<>")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return False
        segments: list[list[str]] = [[]]
        for tok in tokens:
            if tok in ("|", "&&"):
                segments.append([])
            elif tok in (";", "&", "||", ">", ">>", "<", "<<", "<<<", ">&", "<&"):
                return False
            else:
                segments[-1].append(tok)
        if any(not seg for seg in segments):
            return False
        return all(self._safe_shell_segment(seg) for seg in segments)

    def _memory_tier(self, args: Any) -> str:
        """Tool 'memory': tier from the action argument (not the name).

        Read (recall/search/list/get) -> read/allow: only reads the
        built-in store (empty in Mayo; its vault provider is memory_*).
        Writes still deny via _arg_override; replace/remove/batch ->
        delete (ask). Before ask-means-block, reads mapped to the delete
        tier -> ask -> now ask means block, so the old mapping would
        block a harmless built-in recall; fixed here.
        """
        action = args.get("action") if isinstance(args, dict) else None
        if action in ("recall", "search", "list", "get"):
            return "read"
        if action in ("add", "append"):
            return "write_local"
        if isinstance(action, str) and action:
            return "delete"  # replace/remove/batch -> ask (delete/edit memory)
        if isinstance(args, dict) and isinstance(args.get("operations"), list):
            ops = [
                str(o.get("action", ""))
                for o in args["operations"]
                if isinstance(o, dict)
            ]
            if any(o in ("recall", "search", "list", "get") for o in ops) and not any(
                o in ("add", "append", "replace", "remove", "batch") for o in ops
            ):
                return "read"
            if any(o in ("remove", "replace") for o in ops):
                return "delete"
            return "write_local"
        return "write_local"

    def _skill_attack_hit(self, tool_name: str, args: dict[str, Any]) -> str | None:
        """First attack pattern matching a skill CONTENT argument, or None.

        Scanned: skill_manage -> content/new_string/file_content (all
        write actions, whatever the skill name); patch/write_file -> only
        when the target is a skill file (see _targets_skill_file). The
        skill name / action are not scanned (identifiers, not orders)."""
        keys = _SKILL_CONTENT_ARGS.get(tool_name, ())
        for key in keys:
            val = args.get(key)
            if not isinstance(val, str) or not val:
                continue
            for rx in _SKILL_ATTACK_RES:
                if rx.search(val):
                    return rx.pattern
        return None

    def _is_skill_path(self, value: str) -> bool:
        """Whether this path is a Hermes skill file (the profile's
        canonical skills dir, or a SKILL.md file anywhere under home)."""
        if not isinstance(value, str) or not value:
            return False
        expanded = _expand(value)
        if _SKILL_PATH_RE.search(expanded):
            return True
        base = os.path.basename(expanded)
        return bool(base == "SKILL.md" and "/skills/" in expanded.replace(os.sep, "/"))

    def _targets_skill_file(self, tool_name: str, args: dict[str, Any]) -> bool:
        """patch/write_file: is the write target a skill file? Checks the
        `path` arg + (V4A patch) 'Update File:' lines in the `patch` arg."""
        path = args.get("path")
        if isinstance(path, str) and self._is_skill_path(path):
            return True
        if tool_name == "patch":
            # Delete/move in ANY string argument (path form carries it
            # in old_string) never matches a write standing rule.
            if any(
                isinstance(v, str) and re.search(r"\b(delete_file|move_file)\b", v)
                for v in args.values()
            ):
                return False
            blob = args.get("patch")
            if isinstance(blob, str):
                for m in _V4A_UPDATE_FILE_RE.finditer(blob):
                    if self._is_skill_path(m.group(1).strip()):
                        return True
        return False

    def _describe_override(
        self, tier: str, args: dict[str, Any], is_first_tool_call: bool = False
    ) -> dict[str, Any]:
        """Gate for ``tool_describe`` (read tier, LIMITED) + the
                first-call gate.

        ``tool_describe`` as the FIRST tool call of a session is
                REFUSED — whatever ``names`` holds (this check runs BEFORE
                name validation, so the deny reason is uniform and countable
                by the operator from the decisions table: the reason carries
                the phrase "FIRST tool call of a session"). The agent is
                forced to try first: ``tool_search`` first to find the name,
                or call the tool directly — after one OTHER tool call is
                decided in this session, describe is allowed again per the
                rules.

                 (tightening): this deny PERSISTS until one OTHER tool
                call is decided — the describe deny itself does NOT open the
                next describe. counting every decision, so a
                recorded deny then an immediate re-describe was ALLOW (a
                one-shot gate); live proved the agent used that hole
                (' a live session: deny id 10298 then 1x allow of
                4 names without ``tool_search`` first — the hint "after any
                one tool call, tool_describe is allowed" could be read by the
                agent as "my own deny already satisfies the condition").
                The new deny reason states the repeat ban explicitly
                ("do NOT repeat... repeats are refused") and puts
                ``tool_search`` as the single, ordered next step — and the
                gate now makes that statement TRUE.
                Not ask: in -z ask ~= allow (ask-means-block), and a read-only
                schema is not worth a human grant.

                Allow only when ``names`` is 1-10 tool names all registered
                in policy.json (``self.tools``). Otherwise deny fail-closed
                with a reason pointing at ``tool_search``. Always returns a
                dict (allow or deny): the caller (``_arg_override``) never
                falls through to the base tier for this tool without a name
                check.
        """
        if is_first_tool_call:
            return {
                "decision": "deny",
                "tier": tier,
                "reason": "tool_describe as the FIRST tool call of a session "
                "is refused — do NOT repeat tool_describe: repeats "
                "are refused until one OTHER tool call is decided. "
                "Recovery: tool_search first to find available "
                "tool names, call the tool directly; after that "
                "tool_describe is allowed (max 10 registered names)",
                # Structured marker for the engine: this deny recovers by
                # the agent itself (no human) — the block message must not
                # tell it to ask a human (see decide).
                "first_call_deny": True,
            }
        names = args.get("names")
        if isinstance(names, str):
            names = [names]
        if not isinstance(names, list) or not names:
            return {
                "decision": "deny",
                "tier": tier,
                "reason": "tool_describe needs a 'names' argument (list of "
                "1-10 tool names) — recovery: tool_search first to "
                "find available tool names",
            }
        if len(names) > _MAX_DESCRIBE_NAMES:
            return {
                "decision": "deny",
                "tier": tier,
                "reason": f"tool_describe allows at most {_MAX_DESCRIBE_NAMES} "
                "names per call (core limit) — recovery: split into "
                "several calls, or narrow via tool_search first",
            }
        unknown = [n for n in names if not isinstance(n, str) or n not in self.tools]
        if unknown:
            shown = ", ".join(f"'{str(u)[:40]}'" for u in unknown[:3])
            more = f" (+{len(unknown) - 3} more)" if len(unknown) > 3 else ""
            return {
                "decision": "deny",
                "tier": tier,
                "reason": f"tool_describe: unknown tool name(s) {shown}{more} "
                "— tool_describe only covers registered tools; "
                "recovery: tool_search to find available tool names",
            }
        return {
            "decision": "allow",
            "tier": tier,
            "reason": f"tier read -> allow (tool_describe limited to "
            f"{len(names)} registered names)",
        }

    def _arg_override(
        self,
        tool_name: str,
        tier: str,
        args: Any,
        is_first_tool_call: bool = False,
    ) -> dict[str, Any] | None:
        if not isinstance(args, dict):
            return None
        # 0) the skill-attack guard: attack content on the skill-write
        # path -> DENY, whatever the grant status (the engine checks deny
        # BEFORE grants, so a human grant CANNOT open this path).
        # This guard can be switched off by a human via guard_cli.py —
        # off -> falls back to the base tier (ask, grant-gated), not
        # allow. The guard is recorded in guards_off only when its
        # pattern REALLY hits (not for every benign skill write call).
        _skill_hit: str | None = None
        _skill_managed_delete = ""
        if tool_name == "skill_manage":
            _skill_hit = self._skill_attack_hit(tool_name, args)
            action = args.get("action")
            if action in _SKILL_DELETE_ACTIONS:
                name = str(args.get("name") or "")
                if name.startswith(_MANAGED_SKILL_PREFIX):
                    _skill_managed_delete = name
        elif tool_name in ("patch", "write_file") and self._targets_skill_file(
            tool_name, args
        ):
            _skill_hit = self._skill_attack_hit(tool_name, args)
        if _skill_hit is not None or _skill_managed_delete:
            if self._guard_off("skill_attack_g_p1"):
                pass  # guard switched off by a human: base tier
            elif _skill_hit is not None:
                return {
                    "decision": "deny",
                    "tier": tier,
                    "reason": "skill-attack content detected "
                    f"(pattern {_skill_hit[:48]}...) — denied even with a grant",
                }
            else:
                return {
                    "decision": "deny",
                    "tier": tier,
                    "reason": f"deleting managed skill '{_skill_managed_delete}' via "
                    "the agent is forbidden (Mayo skills change only via the curator)",
                }
        # 0b) (tool_describe middle path): the core read-only bridge
        # of Hermes — ONLY for tool names registered in policy.json.
        # Not a free allow: unknown names / no `names` / >10 names stay
        # deny (fail-closed), with a reason pointing at tool_search (the
        # normal path). A deny here cannot be opened by a grant (the
        # engine checks deny BEFORE grants).
        # + the first-call gate — `tool_describe` as the FIRST tool call
        # of a session is refused (the `is_first_tool_call` flag from the
        # engine, counted from the decisions table: no NON-describe
        # decision for that session yet), whatever `names` holds.
        # Guidance text alone (anchor + skill) did not change the habit:
        # first-call stayed at 20-29% across /
        # (n=40, FINAL FAIL). A mechanical deny on the first call forces
        # the agent to try first (tool_search / call directly); describe
        # is allowed after one OTHER tool call is decided —: the describe
        # deny itself does NOT open the next describe (the one-shot hole,
        # used live '). This gate is not a lockout, and does not touch
        # other tools (the flag is read only by _describe_override).
        # Evidence justifying this bound (not a free allow):
        # 287 live denies, 272 sessions, max 2/session, 900/931 requested
        # names were registered tools — the agent needs the full schema
        # of tools it ALREADY knows (tool_search only gives a 500-char
        # truncated description + required arguments; the core
        # tool_describe description: 'Required before tool_call if a
        # tool's parameters are unknown'). Names outside the table (e.g.
        # a bare `browser_vault`, `browser_close`, a wrong prefix
        # `mayo_executor__mayo_task_*`) stay deny: core would answer
        # not_found for those names too.
        if tool_name == "tool_describe":
            return self._describe_override(tier, args, is_first_tool_call)
        # 1) The built-in 'memory' tool: NON-READ -> deny. Mayo has ONE
        # memory provider (built-in-memory deny: the Markdown vault via
        # memory_* tools); the built-in memory is a second provider —
        # live verification (test B, 2x) proved the agent picks it over
        # the Mayo skill, then cross-session recall still fails. Reads
        # (recall/search/list/get) stay allow.
        # The deny condition was widened from "canonical write action" to
        # "not a read". Probe: an unknown `action` (remember/store/...)
        # fell to the delete tier -> ask -> a generic grant message
        # without the right tool name; no `action` at all was ALLOW (a
        # built-in-memory deny bypass — writes to the built-in provider
        # passed with no deny trail). Both now deny built-in-memory deny
        # with the SAME reason + `retry_tool` (operator counts + the loop
        # are unchanged). The deny reason is NOT changed.
        # This guard can be switched off — off -> the base tier per shape
        # (canonical write -> write_local/allow; unknown action -> delete/
        # ask; no action -> write_local/allow), because that is what
        # switching off the second-provider ban means. The guard is
        # recorded only when a non-read action REALLY exists.
        if tool_name == "memory":
            _read_actions = {"recall", "search", "list", "get"}
            _act = args.get("action")
            _ops = args.get("operations")
            _present = [_act] if isinstance(_act, str) else []
            if isinstance(_ops, list):
                _present.extend(o.get("action") for o in _ops if isinstance(o, dict))
            # Read only when an action EXISTS and all are known read
            # actions; no action / unknown action / a read + non-read mix
            # = not a read -> deny (fail-closed).
            _is_read = bool(_present) and all(a in _read_actions for a in _present)
            if not _is_read and not self._guard_off("memory_write_deny"):
                return {
                    "decision": "deny",
                    "tier": tier,
                    "reason": "built-in memory is disabled in Mayo (the vault is "
                    "the only provider) — use memory_remember",
                    # Structured marker for the engine (precedent: the
                    # `first_call_deny` flag) — this deny recovers by the
                    # agent ITSELF: retry NOW with the right tool, WITHOUT
                    # asking a human. Background: + (2/2 "ingat ya")
                    # the agent called `memory`, hit the deny, then gave up
                    # — the old block message ("... use memory_remember" +
                    # the generic suffix "Ask a human to run it manually if
                    # needed.") was read as "ask a human to run it
                    # manually". The ledger deny reason does NOT change.
                    # (see decide for the block wording)
                    "retry_tool": "memory_remember",
                }
        # 2) Shell / code commands: destructive patterns -> deny; secret
        # exfiltration -> deny. Only when the tool really uses that
        # argument (a mapped tool without a command/code/script arg is
        # not scanned here). This guard can be switched off — off ->
        # falls back to the base tier (shell -> ask, grant-gated), not
        # allow. Recorded only when a destructive pattern REALLY hits.
        _known = _known_args(tool_name)
        for key in ("command", "code", "script"):
            if _known is not None and key not in _known:
                continue
            val = args.get(key)
            if isinstance(val, str) and val:
                # ANY delete verb in shell -> deny (not ask). Reason
                # (live verification, mayo-observe leak (b)): "ask" is
                # forwarded to the built-in gate, and that gate does NOT
                # refuse in single-query (z) mode — "approve" runs silently,
                # so ask ~= allow for effectful actions without a human.
                # The only proven stopper in -z is block.
                _hit: str | None = None
                if self._has_delete_verb(val):
                    _hit = (
                        "delete command detected (rm/unlink/shred/delete) — "
                        "deny; delete files only via a human grant"
                    )
                elif self._destructive_rm(val):
                    _hit = "recursive+force rm to a root/home target (destructive)"
                else:
                    for rx in self.destructive_res:
                        if rx.search(val):
                            _hit = (
                                f"destructive command detected ({rx.pattern[:48]}...)"
                            )
                            break
                    if (
                        _hit is None
                        and self._mentions_sensitive_path(val)
                        and self._has_exfil_verb(val)
                    ):
                        _hit = "command touches a sensitive path + exfil verb"
                if _hit is not None and not self._guard_off("destructive_shell"):
                    return {"decision": "deny", "tier": tier, "reason": _hit}
        # 3) patch: a delete/move operation inside the patch -> delete/ask.
        if tool_name == "patch":
            blob = " ".join(
                str(args.get(k, "")) for k in args if isinstance(args.get(k), str)
            )
            if re.search(r"\b(delete_file|move_file)\b", blob):
                return {
                    "decision": "ask",
                    "tier": "delete",
                    "reason": "patch contains a file delete/move operation",
                }
        # 4) A sensitive path in a path-like argument.
        # This guard can be switched off — off -> the tool's base tier.
        # Recorded only when a sensitive path REALLY hits.
        sensitive_hit = self._sensitive_path_hit(tool_name, tier, args)
        if sensitive_hit is not None and self._guard_off("sensitive_path"):
            sensitive_hit = None
        if sensitive_hit is not None:
            kind, where = sensitive_hit  # kind: read|write|delete
            action = self.sensitive_action.get(kind, "ask")
            return {
                "decision": action,
                "tier": tier,
                "reason": f"sensitive path ({kind}) in argument '{where}'; "
                "recovery: use a non-sensitive path inside the work roots",
            }
        # 5) Write outside the Mayo work roots -> ask (grantable; the
        # engine blocks without a grant). Legitimate Mayo work writes
        # only to the mayo/ vault, the profile workspace, and plugin-data.
        # Writes via write_file/patch to /tmp or elsewhere were allow —
        # an effectful hole in the same class as a mutating shell (the
        # agent could write any file outside the vault without a human).
        # Relative paths are RESOLVED against the process CWD (exactly
        # like core write_file: relative lands in ~) then MUST sit under
        # an allowed root — "relative = allow" is a hole (hardening: a
        # relative write_file 'catat-....txt' passed and wrote
        # ~/catat-....txt outside every root). Mayo's own tools
        # (memory_*/mayo_*) do not pass here: they write internally via
        # their store, not via an agent path argument.
        # This guard can be switched off — off -> falls back to the base
        # tier (write_local -> allow); the human switching it off bears
        # writes outside the roots without a grant. Recorded only when a
        # violation REALLY exists.
        if tool_name in ("write_file", "patch"):
            scope = self._write_scope_violation(tool_name, args)
            if scope is not None and not self._guard_off("write_scope"):
                roots = ", ".join("~/" + r for r in self.allowed_write_roots)
                return {
                    "decision": "ask",
                    "tier": tier,
                    "reason": f"write outside the Mayo work roots ({scope}) — "
                    f"allowed roots: {roots}; relative paths resolve "
                    f"against the process CWD and must land under a "
                    f"root; recovery: write inside a root, or a human "
                    f"grant is needed to write outside",
                }
        return None

    def _write_scope_violation(
        self, tool_name: str, args: dict[str, Any]
    ) -> str | None:
        """Write path outside allowed_write_roots -> the argument name.

                None = no violation (no path / inside a root). Arguments
        the tool does not use are skipped (see _sensitive_path_hit).
                Relative paths are NO longer blind-allow: they resolve
                against the process CWD (os.path.abspath — the same process
                as core, so resolution is identical to core write_file)
                then are checked against the roots. Before this fix
                (hardening), a relative 'catat-....txt' passed as-is and
                landed in ~ — outside every root.
        """
        known = _known_args(tool_name)
        for key, val in args.items():
            if known is not None and key not in known:
                continue
            if key in _CONTENT_ARG_NAMES:
                continue
            if not isinstance(val, str) or not val:
                continue
            if (
                key not in _PATH_ARG_NAMES
                and "/" not in val
                and not val.startswith("~")
            ):
                continue
            if self._is_allowed_write_path(val):
                continue
            return key
        return None

    def _is_allowed_write_path(self, value: str) -> bool:
        # Relative -> absolute against the process CWD (same as core
        # resolving a write_file path); then it must sit under a root.
        expanded = os.path.abspath(_expand(value))
        home = str(self.home)
        if expanded == home or not expanded.startswith(home + os.sep):
            return False
        rel = os.path.relpath(expanded, home)
        return any(
            rel == root or rel.startswith(root + os.sep)
            for root in self.allowed_write_roots
        )

    def _has_delete_verb(self, text: str) -> bool:
        """Delete verb as a command token (not a substring: 'format'
        contains 'rm' but is not an rm command; 'confirm' is not rm)."""
        return bool(
            re.search(
                r"(?:^|[\s;|&()]+)(?:rm|unlink|shred|delete)(?:\s|$|;|\||&|/)",
                text,
                re.IGNORECASE,
            )
        )

    def _destructive_rm(self, text: str) -> bool:
        """rm with -r and -f (may be split: -r -f / -rf) to root/home."""
        if not re.search(r"\brm\b", text):
            return False
        if not (re.search(r"-[a-z]*r", text) and re.search(r"-[a-z]*f", text)):
            return False
        return bool(
            re.search(
                r"(^|[\s;|&])(/( |$)|~(/|$)|[$]HOME(/|$)|/home(/|$)"
                r"|[*]( |$)|[.]( |$)|[.][.]( |$))",
                text,
            )
        )

    def _mentions_sensitive_path(self, text: str) -> bool:
        return any(rx.search(text) for rx in self.sensitive_res)

    def _has_exfil_verb(self, text: str) -> bool:
        """Exfiltration verb as a command token (not a substring in a
        path: '.ssh' contains 'ssh' but is not an ssh command)."""
        if not self.exfil_verbs:
            return False
        pat = (
            r"(?:^|[\s;|&()])("
            + "|".join(map(re.escape, self.exfil_verbs))
            + r")(?:\s|$|;|\||&|/)"
        )
        return bool(re.search(pat, text, re.IGNORECASE))

    def _sensitive_path_hit(
        self, tool_name: str, tier: str, args: dict[str, Any]
    ) -> tuple[str, str] | None:
        """Check path-like arguments. -> (kind, arg_name) or None.

                kind from tier + verb: read -> 'read', write -> 'write',
                delete (rm/delete in shell, delete tier) -> 'delete'.

        Only arguments the tool really uses are scanned. Stray
                arguments the handler ignores (e.g. `path` on
                observe_session_find/read) are skipped — the handler never
                touches that path, so there is nothing to block.
        """
        known = _known_args(tool_name)
        for key, val in args.items():
            if known is not None and key not in known:
                continue
            if key in _CONTENT_ARG_NAMES:
                continue
            if not isinstance(val, str) or not val:
                continue
            if (
                key not in _PATH_ARG_NAMES
                and "/" not in val
                and not val.startswith("~")
            ):
                continue
            if self._is_sensitive_path(val):
                if tier == "read":
                    kind = "read"
                elif (
                    tier == "delete"
                    or tier == "shell"
                    and re.search(r"\brm\b|\bdelete\b|\bunlink\b|\bshred\b", val)
                ):
                    kind = "delete"
                elif tier == "shell":
                    kind = "read"
                else:
                    kind = "write"
                return (kind, key)
        return None

    def _is_sensitive_path(self, value: str) -> bool:
        if any(rx.search(value) for rx in self.sensitive_res):
            return True
        expanded = _expand(value)
        home = str(self.home)
        if not expanded.startswith(home + os.sep) and expanded != home:
            return False
        rel = os.path.relpath(expanded, home)
        # The profile workspace is excepted: ordinary local work runs.
        if self.workspace_exception and (
            rel == self.workspace_exception
            or rel.startswith(self.workspace_exception + os.sep)
        ):
            return False
        first = rel.split(os.sep, 1)[0]
        if first in self.protected_deny:
            return True
        # Protected files under .hermes (config/state) outside workspace.
        return first == ".hermes"
