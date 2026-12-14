"""mayo-observe tools — read-only, for the owner.

Every tool here is read-only. There is NO approve/grant/deny tool:
the agent cannot approve its own request; a grant is born only from
``grant_cli.py`` (human over SSH) or ``post_approval_response`` (a
human decision at the built-in gate — a fallback). Every reply is a
JSON string; argument values from tool calls are never echoed back.

Session-search tools (5): search/read/timeline over the FTS5 index in
``state.db`` (read-only, mode=ro) plus saving/listing session
lessons. The primary path stays the built-in ``session_search`` tool
(see ``search.py``); these tools are the thin layer for typed
filters, cross-profile reads, and lessons.

Audit-log tools (3): append/query audit events (SHA-256 hash chain,
tamper-evident) plus cross-verification against the external anchor.
Audit chain verification is ``observe_audit_verify(target=auditlog)``;
JSONL/CSV export is ``observe_auditlog_query(format=jsonl|csv)``. A
failed append is soft: it returns ``success:false``, NEVER raises,
and NEVER blocks the turn.
"""

from __future__ import annotations

import csv
import io
import json
import time
from typing import Any

from .audit import AuditError
from .engine import PLUGIN_VERSION, Engine
from .ledger import LedgerError
from .lessons import LessonError
from .policy import PolicyError
from . import search as search_mod
from .status import collect_status
import contextlib


def _ok(payload: dict[str, Any]) -> str:
    return json.dumps({"success": True, **payload}, ensure_ascii=False)


def _err(message: str) -> str:
    return json.dumps({"success": False, "error": message}, ensure_ascii=False)


def _int_arg(params: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(params.get(key, default))))
    except (TypeError, ValueError):
        return default


def _public_row(row: dict[str, Any]) -> dict[str, Any]:
    """Ledger row for the agent: no hash, no raw values.

    : the old version returned ``args_hash`` (12 hex)
        AND ``rule_key`` (which contains the full 64-hex hash) — both
        reached the agent via observe_audit_tail, and the agent in the
        grant-hash leak incident proved it pastes any hash it sees into
        the user answer. Argument hashes are not the agent's right: the
        operator reads them from the DB/CLI.
    """
    return {
        "id": row["id"],
        "ts": row["ts"],
        "session_id": row["session_id"],
        "tool": row["tool"],
        "arg_names": row["arg_names"],
        "decision": row["decision"],
        "tier": row["tier"],
        "reason": row["reason"],
    }


def make_handlers(engine: Engine) -> dict[str, Any]:
    def policy_list(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            policy = engine._policy_or_raise()
        except PolicyError as exc:
            return _err(f"policy unavailable: {exc}")
        data = dict(policy.data)
        data.pop("_comment", None)
        data.pop("_ask_block_note", None)
        data.pop("_grant_ttl_note", None)
        data.pop("_promote_note", None)
        data.pop("_tools_note", None)
        return _ok({"policy": data})

    def policy_explain(params: dict[str, Any], **kwargs: Any) -> str:
        tool = params.get("tool", "")
        args = params.get("args", {})
        if not isinstance(tool, str) or not tool:
            return _err("needs 'tool' (string, tool name). 'args' optional (object).")
        if not isinstance(args, dict):
            return _err("'args' must be a JSON object.")
        out = engine.explain(tool, args)
        # explain computes call_hash for internal purposes
        # (dry-run); that hash must NOT reach the agent — an agent
        # given a hash will paste it into the user answer (the grant-hash
        # leak incident).
        out.pop("call_hash", None)
        return _ok(out)

    def audit_tail(params: dict[str, Any], **kwargs: Any) -> str:
        # Tier 1+2: observe_audit_filter merged in here — tail +
        # 4 optional filter params. The handler ALWAYS uses ledger.filter
        # (no WHERE clause = tail); default limit unified at 20.
        try:
            ledger = engine._ledger_or_raise()
            rows = [
                _public_row(r)
                for r in ledger.filter(
                    tool=str(params.get("tool", "") or ""),
                    decision=str(params.get("decision", "") or ""),
                    session_id=str(params.get("session_id", "") or ""),
                    since=float(params.get("since", 0) or 0),
                    limit=_int_arg(params, "limit", 20, 1, 200),
                )
            ]
        except (LedgerError, TypeError, ValueError) as exc:
            return _err(f"audit tail failed: {exc}")
        return _ok({"rows": rows, "count": len(rows)})

    def audit_verify(params: dict[str, Any], **kwargs: Any) -> str:
        # Tier 1+2: observe_auditlog_verify merged in here — target
        # param (decisions|auditlog, default decisions). Return as-is;
        # grants_checked exists only for decisions.
        target = str(params.get("target", "decisions") or "decisions")
        if target not in ("decisions", "auditlog"):
            return _err(f"target must be 'decisions' or 'auditlog' (got {target!r}).")
        if target == "auditlog":
            if (e := _gate(engine, "audit_log")) is not None:
                return e
            try:
                log = engine._audit_or_raise()
                return _ok(log.verify())
            except AuditError as exc:
                return _err(f"audit verify failed (fail-soft): {exc}")
            except Exception as exc:
                return _err(
                    f"audit verify failed (fail-soft): {type(exc).__name__}: {exc}"
                )
        try:
            ledger = engine._ledger_or_raise()
            result = ledger.verify()
        except LedgerError as exc:
            return _err(f"ledger unavailable: {exc}")
        return _ok(result)

    def grant_list(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            ledger = engine._ledger_or_raise()
            now = time.time()
            grants = [
                {
                    "tool": g["tool"],
                    "choice": g["choice"],
                    "expires_in_s": int(g["expires"] - now),
                }
                for g in ledger.list_grants(_int_arg(params, "limit", 20, 1, 100))
            ]
        except LedgerError as exc:
            return _err(f"ledger unavailable: {exc}")
        return _ok(
            {
                "grants": grants,
                "count": len(grants),
                "note": (
                    "A grant binds ONE exact call (tool + argument hash) + TTL. "
                    "choice=manual means a human has ALREADY granted it and "
                    "it is ACTIVE now — no activation step; repeat the "
                    "exact same call and it is allowed. A grant only opens "
                    "ask-tier calls; deny-tier stays denied even with a "
                    "grant. Grants are given by the operator on the server, "
                    "not through the built-in gate. Grant hashes are not "
                    "shown here — the operator reads them from the CLI/DB."
                ),
            }
        )

    def guard_list(params: dict[str, Any], **kwargs: Any) -> str:
        """Read-only: on/off status of every guard.

        The agent may SEE the switches, never change them — there is
        no set-guard tool; switches change only by a human via
        guard_cli.py (SSH). When a guard is OFF,
        observe_policy_explain shows the new decision for a call it
        used to block.
        """
        try:
            policy = engine._policy_or_raise()
        except PolicyError as exc:
            return _err(f"policy unavailable: {exc}")
        return _ok(
            {
                "policy_enabled": policy.enabled,
                "guards": policy.guard_status(),
                "auto_approve": policy.auto_approve_status(),
                "note": "Switches are changed only by a human via guard_cli.py "
                "(SSH): guard_cli.py set <guard> on|off --confirm "
                "<guard>. Autonomous mining (mining_*) runs fully "
                "with all guards on.",
            }
        )

    def status(params: dict[str, Any], **kwargs: Any) -> str:
        """One observability snapshot (0.3.1): plugin + policy +
        guards + ledger + audit + anchor + hooks + plugin list.
        Read-only, fail-soft per section — never changes a switch.
        """
        try:
            return _ok(collect_status(engine))
        except Exception as exc:  # status must never raise
            return _err(f"observe_status failed: {exc}")

    return {
        "observe_policy_list": policy_list,
        "observe_policy_explain": policy_explain,
        "observe_audit_tail": audit_tail,
        "observe_audit_verify": audit_verify,
        "observe_grant_list": grant_list,
        "observe_guard_list": guard_list,
        "observe_status": status,
    }


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "observe_policy_list": {
        "name": "observe_policy_list",
        "description": (
            "Show the mayo-observe approval policy (tier per tool, sensitive "
            "patterns, grant TTL). Read-only. For the owner checking oversight rules."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "observe_policy_explain": {
        "name": "observe_policy_explain",
        "description": (
            "Explain the policy decision for one tool call WITHOUT executing it "
            "(dry-run). Give the tool name + its arguments; returns tier + "
            "decision (allow/ask/deny) + reason. Never echoes argument "
            "values or the call hash. Read-only."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool": {
                    "type": "string",
                    "description": "Tool name, e.g. 'read_file'.",
                },
                "args": {
                    "type": "object",
                    "description": "Call arguments (JSON object).",
                },
            },
            "required": ["tool"],
        },
    },
    "observe_audit_tail": {
        "name": "observe_audit_tail",
        "description": (
            "Show the last N approval decisions from the mayo-observe ledger "
            "(redacted: tool name + argument names only, no hash). "
            "Optional filters: tool, decision (allow/deny/escalated/granted), "
            "session_id, or since a UNIX timestamp. Read-only."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Row count (default 20, max 200).",
                },
                "tool": {"type": "string"},
                "decision": {"type": "string"},
                "session_id": {"type": "string"},
                "since": {"type": "number", "description": "UNIX timestamp (seconds)."},
            },
            "required": [],
        },
    },
    "observe_audit_verify": {
        "name": "observe_audit_verify",
        "description": (
            "Verify the SHA-256 hash chain from GENESIS. "
            "target=decisions (default): the mayo-observe ledger; returns "
            "ok/rows_checked/first_bad_id/grants_checked. "
            "target=auditlog: the Mayo audit log; returns "
            "ok/rows_checked/first_bad_id (no grants_checked). "
            "Read-only. If a row was changed, first_bad_id names the "
            "first damaged entry."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["decisions", "auditlog"],
                    "description": "Chain to verify (default decisions).",
                }
            },
            "required": [],
        },
    },
    "observe_grant_list": {
        "name": "observe_grant_list",
        "description": (
            "Show live approval grants (one human approval = a time-boxed "
            "allowance for ONE exact call). Read-only; only tool + remaining "
            "TTL, no argument values and no hash."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Grant count (default 20, max 100).",
                }
            },
            "required": [],
        },
    },
    "observe_guard_list": {
        "name": "observe_guard_list",
        "description": (
            "Show the on/off status of each mayo-observe guard: which guards "
            "are on, which a human switched off, and what each guard "
            "protects. Read-only — the agent MAY see the switches, must NOT "
            "change them; switches change only by a human via guard_cli.py (SSH)."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "observe_status": {
        "name": "observe_status",
        "description": (
            "One mayo-observe observability snapshot (B5): plugin version + "
            "policy (enabled/modules/guards) + ledger verify + audit verify + "
            "anchor + registered hooks (incl. K5) with their allowlist status + "
            "enabled/disabled plugin list with versions. Read-only — a one-call "
            "answer to 'is its on/off state present and healthy?'. Changes no switch."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


def slash_observe(engine: Engine, raw_args: str) -> str | None:
    """Handler for /observe — a mini review page (permission-canvas pattern).

    Subcommands: (empty) = summary, tail [n], verify, grants, policy <tool>.
    """
    argv = raw_args.strip().split()
    try:
        ledger = engine._ledger_or_raise()
    except LedgerError as exc:
        return f"mayo-observe: ledger unavailable: {exc}"
    if not argv or argv[0] in {"help", "-h", "--help"}:
        return (
            "mayo-observe — approval review\n"
            "/observe            summary (verify + last 5)\n"
            "/observe tail [n]   last N decisions\n"
            "/observe verify     verify the ledger hash chain\n"
            "/observe grants     live grants\n"
            "/observe policy <tool>  explain the decision for one tool"
        )
    cmd = argv[0]
    if cmd == "verify":
        r = ledger.verify()
        return (
            f"ledger verify: ok={r['ok']} rows={r['rows_checked']} "
            f"first_bad_id={r['first_bad_id']}"
        )
    if cmd == "grants":
        now = time.time()
        rows = ledger.list_grants(20)
        if not rows:
            return "no live grants."
        return "\n".join(
            f"- {g['tool']} choice={g['choice']} remaining={int(g['expires'] - now)}s"
            for g in rows
        )
    if cmd == "tail":
        n = 20
        if len(argv) > 1:
            with contextlib.suppress(ValueError):
                n = max(1, min(50, int(argv[1])))
        rows = ledger.tail(n)
        if not rows:
            return "ledger empty."
        return "\n".join(
            f"#{r['id']} {r['decision']} {r['tool']} [{r['tier']}] {r['reason']}"
            for r in rows
        )
    if cmd == "policy" and len(argv) > 1:
        out = engine.explain(argv[1], {})
        return (
            f"{argv[1]}: tier={out['tier']} decision={out['decision']} "
            f"({out['reason']})"
        )
    if cmd == "policy":
        try:
            policy = engine._policy_or_raise()
        except PolicyError as exc:
            return f"mayo-observe: policy unavailable: {exc}"
        tiers = ", ".join(f"{t}={d}" for t, d in sorted(policy.tiers.items()))
        return (
            f"policy enabled={policy.enabled} trust={policy.data.get('trust_level')}"
            f" tiers: {tiers}"
        )
    rows = ledger.tail(5)
    ver = ledger.verify()
    lines = [
        f"ledger verify: ok={ver['ok']} rows={ver['rows_checked']}",
        f"live grants: {len(ledger.list_grants(100))}",
    ]
    lines += [f"#{r['id']} {r['decision']} {r['tool']} [{r['tier']}]" for r in rows]
    return "\n".join(lines)


# ======================================================================
# session-search module (session search) + audit module (audit log)
# ======================================================================


def _gate(engine: Engine, module: str) -> str | None:
    """On/off per module. Return an error message if the module is off."""
    try:
        if not engine.module_enabled(module):
            return _err(
                f"module '{module}' is switched off via policy.json "
                f"(modules.{module}=false)."
            )
    except Exception:
        pass  # broken policy -> let the handler run and fail on its own path
    return None


def _profile_arg(params: dict[str, Any]) -> str | None:
    """Explicit profile from params, or None (= derive from the plugin
    layout in ``resolve_state_db`` — /, no hardcoded 'mayo')."""
    prof = params.get("profile")
    return prof if isinstance(prof, str) and prof.strip() else None


def make_handlers_dispatch(engine: Engine, dispatch_tool=None) -> dict[str, Any]:
    """Handlers for 9 tools. All fail-soft: exception -> JSON error,
    never raises to the dispatcher (the agent turn must not die because
    of observability).

    ``dispatch_tool`` (optional): a callable ``(name, args) -> str``
    — in production ``ctx.dispatch_tool`` from ``register``. When present,
    session_find/read/timeline run through the built-in ``session_search``
    tool (no SQL over state.db); when None, the legacy SQL path is used
    (fail-LOUD on an unrecognized schema). ``register`` in
    ``__init__.py`` does not inject it yet (owned elsewhere — activation
    needs 1 line there, see the design notes); until then handlers stay
    on the legacy path.
    """

    def session_find(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "session_search")) is not None:
            return e
        try:
            raw_q = str(params.get("query", "") or "")
            f = search_mod.parse_query_filters(raw_q)
            after = params.get("after") or f["after"]
            before = params.get("before") or f["before"]
            me = bool(params.get("me")) or f["me"]
            source = f["source"]
            profile = _profile_arg(params)
            if dispatch_tool is not None:
                out = search_mod.find_via_dispatch(
                    dispatch_tool,
                    f["query"],
                    after=after,
                    before=before,
                    me=me,
                    source=source,
                    role_filter=str(
                        params.get("role_filter", "user,assistant") or "user,assistant"
                    ),
                    limit=_int_arg(params, "limit", 5, 1, 10),
                    recent_first=bool(params.get("recent_first", False)),
                    profile=profile,
                    exclude_session_ids=[kwargs["session_id"]]
                    if kwargs.get("session_id")
                    else None,
                )
                for r in out["results"]:
                    r["link"] = f"@session:{profile or 'mayo'}/{r['session_id']}"
                return _ok(
                    {
                        "profile": profile or "mayo",
                        "via": out["via"],
                        "results": out["results"],
                        "count": out["count"],
                        "note": (
                            "Primary path: the built-in session_search tool "
                            "via ctx.dispatch_tool (B7, no SQL "
                            "over state.db)."
                        ),
                    }
                )
            db = search_mod.resolve_state_db(profile)
            out = search_mod.find(
                db,
                f["query"],
                after=after,
                before=before,
                me=me,
                source=source,
                role_filter=str(
                    params.get("role_filter", "user,assistant") or "user,assistant"
                ),
                limit=_int_arg(params, "limit", 5, 1, 10),
            )
            for r in out["results"]:
                r["link"] = f"@session:{profile or 'mayo'}/{r['session_id']}"
            return _ok(
                {
                    "profile": profile or "mayo",
                    "via": out["via"],
                    "results": out["results"],
                    "count": out["count"],
                    "note": (
                        "LEGACY (deprecated B7): reads FTS5 state.db "
                        "read-only — enable the session_search path "
                        "by injecting ctx.dispatch_tool in "
                        "register()."
                    ),
                }
            )
        except search_mod.SearchError as exc:
            return _err(f"session search failed (fail-soft): {exc}")
        except Exception as exc:  # observability fails soft
            return _err(
                f"session search failed (fail-soft): {type(exc).__name__}: {exc}"
            )

    def session_read(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "session_search")) is not None:
            return e
        try:
            sid = str(params.get("session_id", "") or "").strip()
            if not sid:
                return _err("needs 'session_id'.")
            profile = _profile_arg(params)
            around = params.get("around_message_id")
            around_i = int(around) if around is not None else None
            if dispatch_tool is not None:
                out = search_mod.read_via_dispatch(
                    dispatch_tool,
                    sid,
                    around_message_id=around_i,
                    window=_int_arg(params, "window", 5, 1, 20),
                    profile=profile,
                )
                return _ok(out)
            db = search_mod.resolve_state_db(profile)
            out = search_mod.read_session(
                db,
                sid,
                around_message_id=around_i,
                window=_int_arg(params, "window", 5, 1, 20),
                profile=profile or "mayo",
            )
            return _ok(out)
        except (search_mod.SearchError, ValueError, TypeError) as exc:
            return _err(f"session read failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(f"session read failed (fail-soft): {type(exc).__name__}: {exc}")

    def session_timeline(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "session_search")) is not None:
            return e
        try:
            profile = _profile_arg(params)
            if dispatch_tool is not None:
                out = search_mod.timeline_via_dispatch(
                    dispatch_tool,
                    limit=_int_arg(params, "limit", 10, 1, 20),
                    profile=profile,
                )
                return _ok({"profile": profile or "mayo", **out})
            db = search_mod.resolve_state_db(profile)
            out = search_mod.timeline(
                db,
                limit=_int_arg(params, "limit", 10, 1, 20),
                profile=profile or "mayo",
            )
            return _ok({"profile": profile or "mayo", **out})
        except search_mod.SearchError as exc:
            return _err(f"timeline failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(f"timeline failed (fail-soft): {type(exc).__name__}: {exc}")

    def lesson_save(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "session_search")) is not None:
            return e
        try:
            store = engine._lessons_or_raise()
            src = params.get("source_message_id")
            # (Lesson 378): the agent must not declare
            # outcome='success' itself — that is a claim, not independent
            # evidence. Downgraded to '' (a note without outcome);
            # success is born only from executor complete as a
            # reviewed=0 candidate and is used only after review.
            claimed = str(params.get("outcome", "") or "").strip().lower()
            outcome = "" if claimed == "success" else claimed
            row = store.save(
                session_id=str(params.get("session_id", "") or ""),
                lesson=str(params.get("lesson", "") or ""),
                topic=str(params.get("topic", "") or ""),
                profile=_profile_arg(params) or "mayo",
                source_message_id=int(src) if src is not None else None,
                outcome=outcome,
            )
            note = "Lesson saved (agent note, not audit evidence)."
            if claimed == "success":
                note += (
                    " outcome 'success' downgraded to empty: success "
                    "needs independent evidence/review, not an agent claim."
                )
            return _ok({"id": row["id"], "note": note, "outcome": outcome})
        except (LessonError, ValueError, TypeError) as exc:
            return _err(f"lesson save failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(f"lesson save failed (fail-soft): {type(exc).__name__}: {exc}")

    def lesson_list(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "session_search")) is not None:
            return e
        try:
            store = engine._lessons_or_raise()
            reviewed = params.get("reviewed")
            rows = store.list(
                topic=str(params.get("topic", "") or ""),
                session_id=str(params.get("session_id", "") or ""),
                outcome=str(params.get("outcome", "") or ""),
                reviewed=(int(reviewed) if reviewed is not None else None),
                limit=_int_arg(params, "limit", 20, 1, 50),
            )
            return _ok({"lessons": rows, "count": len(rows)})
        except (LessonError, ValueError, TypeError) as exc:
            return _err(f"lesson read failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(f"lesson read failed (fail-soft): {type(exc).__name__}: {exc}")

    def audit_append(params: dict[str, Any], **kwargs: Any) -> str:
        if (e := _gate(engine, "audit_log")) is not None:
            return e
        try:
            log = engine._audit_or_raise()
            row = log.append(
                kind=str(params.get("kind", "note") or "note"),
                tool=str(params.get("tool", "") or ""),
                session_id=str(
                    params.get("session_id", "") or kwargs.get("session_id", "") or ""
                ),
                actor=str(params.get("actor", "agent") or "agent"),
                arg_names=str(params.get("arg_names", "") or ""),
                args_hash=str(params.get("args_hash", "") or ""),
                outcome=str(params.get("outcome", "info") or "info"),
                note=str(params.get("note", "") or ""),
                ref=str(params.get("ref", "") or ""),
                plugin_version=PLUGIN_VERSION,
            )
            return _ok(
                {
                    "id": row["id"],
                    "event_hash": row["event_hash"][:12],
                    "note": (
                        "Audit append-only + hash chain (tamper-evident, not "
                        "tamper-proof)."
                    ),
                }
            )
        except (AuditError, ValueError, TypeError) as exc:
            return _err(f"audit append failed (fail-soft, turn continues): {exc}")
        except Exception as exc:  # audit failure must NOT kill the turn
            return _err(
                (
                    "audit append failed (fail-soft, turn continues): "
                    f"{type(exc).__name__}: {exc}"
                )
            )

    def audit_query(params: dict[str, Any], **kwargs: Any) -> str:
        # Tier 1+2: observe_auditlog_export merged in here — format
        # param (inline|jsonl|csv, default inline). Filters APPLY
        # to jsonl/csv (export used to be unfiltered); own serialization
        # from log.query results — audit.export is NOT used
        # (args_hash dropped, matching inline).
        if (e := _gate(engine, "audit_log")) is not None:
            return e
        try:
            log = engine._audit_or_raise()
            fmt = str(params.get("format", "inline") or "inline").strip().lower()
            if fmt not in ("inline", "jsonl", "csv"):
                return _err(
                    f"format must be 'inline', 'jsonl', or 'csv' (got {fmt!r})."
                )
            if fmt == "inline":
                limit = _int_arg(params, "limit", 50, 1, 200)
            else:
                # Wart (Tier 1+2, W-deploy ruling):
                # the HONEST max is 200, not 500. log.query clamps
                # limit to 200 (audit.py) — the old audit.export was
                # effectively max 200 too, though its docstring said 500.
                limit = _int_arg(params, "limit", 200, 1, 200)
            since = params.get("since", 0) or 0
            rows = log.query(
                kind=str(params.get("kind", "") or ""),
                tool=str(params.get("tool", "") or ""),
                session_id=str(params.get("session_id", "") or ""),
                since=float(since),
                limit=limit,
            )
            # "args_hash" is NOT included — audit rows the
            # agent reads must not contain argument hashes (the grant-hash
            # leak incident).
            # event_hash/prev_hash are audit chain hashes (integrity
            # evidence, not a grant handle) and stay shortened.
            rows = [
                {
                    **{k: v for k, v in r.items() if k != "args_hash"},
                    "event_hash": r["event_hash"][:12],
                    "prev_hash": r["prev_hash"][:12],
                }
                for r in rows
            ]
            if fmt == "inline":
                return _ok({"events": rows, "count": len(rows)})
            cols = (
                "id",
                "ts",
                "session_id",
                "actor",
                "kind",
                "tool",
                "arg_names",
                "outcome",
                "note",
                "ref",
                "prev_hash",
                "event_hash",
                "plugin_version",
            )
            if fmt == "csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(cols)
                for r in rows:
                    w.writerow([r[c] for c in cols])
                return _ok({"format": "csv", "data": buf.getvalue()})
            data = "\n".join(
                json.dumps({k: r[k] for k in cols}, ensure_ascii=False) for r in rows
            )
            return _ok({"format": "jsonl", "data": data})
        except (AuditError, ValueError, TypeError) as exc:
            return _err(f"audit query failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(f"audit query failed (fail-soft): {type(exc).__name__}: {exc}")

    def audit_anchor_verify(params: dict[str, Any], **kwargs: Any) -> str:
        """Cross-verify audit vs the external anchor (read-only).

        No argument: use the newest anchor in <plugin-data>/anchors/.
        With `anchor`: an anchor file name (not a free path — must be in
        the anchors directory, anti-traversal) or an absolute path inside
        that directory. NEVER writes: anchor writing + prune happen
        only via audit_cli.py (human via SSH)."""
        if (e := _gate(engine, "audit_log")) is not None:
            return e
        try:
            from pathlib import Path as _Path

            log = engine._audit_or_raise()
            anchor_dir = log.default_anchor_dir()
            raw = str(params.get("anchor", "") or "").strip()
            if not raw:
                anchor_path = log.latest_anchor(anchor_dir)
                if anchor_path is None:
                    return _err(
                        "no anchor yet in the anchors directory — "
                        "write one first via audit_cli.py anchor (human via SSH).",
                    )
            else:
                cand = _Path(raw)
                if not cand.is_absolute():
                    cand = anchor_dir / cand
                try:
                    resolved = cand.resolve()
                    anchor_resolved = anchor_dir.resolve()
                except OSError as exc:
                    return _err(f"invalid anchor path: {exc}")
                if resolved.parent != anchor_resolved or resolved.suffix != ".json":
                    return _err(
                        "anchor must be a .json file inside the anchors directory "
                        "(not a free path).",
                    )
                anchor_path = resolved
            result = log.verify_against_anchor(anchor_path)
            return _ok({"anchor": str(anchor_path), **result})
        except (AuditError, ValueError, TypeError) as exc:
            return _err(f"anchor verification failed (fail-soft): {exc}")
        except Exception as exc:
            return _err(
                f"anchor verification failed (fail-soft): {type(exc).__name__}: {exc}"
            )

    return {
        "observe_session_find": session_find,
        "observe_session_read": session_read,
        "observe_session_timeline": session_timeline,
        "observe_session_lesson_save": lesson_save,
        "observe_session_lesson_list": lesson_list,
        "observe_auditlog_append": audit_append,
        "observe_auditlog_query": audit_query,
        "observe_auditlog_anchor_verify": audit_anchor_verify,
    }


TOOL_SCHEMAS_FASE3: dict[str, dict[str, Any]] = {
    "observe_session_find": {
        "name": "observe_session_find",
        "description": (
            "Search messages in past Mayo sessions via FTS5 state.db (read-only, "
            "fail-soft). Typed filters in the query: in:<source>, after:<7d/ISO>, "
            "before:<...>, me: (user messages only). The primary path stays the "
            "built-in session_search; use this tool when you need typed filters / "
            "cross-profile / when the built-in fails. Returns snippets + "
            "@session:profile/id links."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Free text + optional in:/after:/before:/me: filters."
                    ),
                },
                "after": {
                    "type": "string",
                    "description": "Lower time bound: ISO or relative (7d/24h/2w).",
                },
                "before": {
                    "type": "string",
                    "description": "Upper time bound: ISO or relative (7d/24h/2w).",
                },
                "me": {
                    "type": "boolean",
                    "description": "True = user messages only.",
                },
                "profile": {
                    "type": "string",
                    "description": (
                        "Profile to read (default mayo; another profile only when "
                        "the user names it)."
                    ),
                },
                "role_filter": {
                    "type": "string",
                    "description": (
                        "Roles to search, e.g. 'user,assistant' (default)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Result count (default 5, max 10).",
                },
            },
            "required": ["query"],
        },
    },
    "observe_session_read": {
        "name": "observe_session_read",
        "description": (
            "Read one past session (read-only, fail-soft): the whole session "
            "(head 20 + tail 10) or a window around one message "
            "(around_message_id + window). Content cut to 2000 chars/message "
            "(tool 500). Returns session meta + @session:profile/id link."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID (without the @session: prefix).",
                },
                "around_message_id": {
                    "type": "integer",
                    "description": "Anchor message ID for scrolling (optional).",
                },
                "window": {
                    "type": "integer",
                    "description": (
                        "Scroll window around the anchor (default 5, max 20)."
                    ),
                },
                "profile": {
                    "type": "string",
                    "description": "Session-owner profile (default mayo).",
                },
            },
            "required": ["session_id"],
        },
    },
    "observe_session_timeline": {
        "name": "observe_session_timeline",
        "description": (
            "List the newest Mayo sessions (browse, read-only, fail-soft): id, "
            "title, source, start time (UTC + WIB), message count, "
            "@session:profile/id link. Kanban/subagent/tool sessions are hidden."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Session count (default 10, max 20).",
                },
                "profile": {"type": "string", "description": "Profile (default mayo)."},
            },
            "required": [],
        },
    },
    "observe_session_lesson_save": {
        "name": "observe_session_lesson_save",
        "description": (
            "Save one lesson extracted from a past session to the Mayo lesson "
            "store (separate from state.db; an agent note, NOT audit "
            "evidence). Requires session_id (evidence link) + lesson (max 1000 "
            "characters). Optional outcome: 'success' or 'failure' when the "
            "lesson was born from a task outcome."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Source session ID of the lesson.",
                },
                "topic": {
                    "type": "string",
                    "description": "Lesson topic (e.g. 'approval').",
                },
                "lesson": {
                    "type": "string",
                    "description": "Lesson text (max 1000 characters).",
                },
                "source_message_id": {
                    "type": "integer",
                    "description": "Source message ID (optional).",
                },
                "outcome": {
                    "type": "string",
                    "description": "'success' or 'failure' (optional).",
                },
                "profile": {
                    "type": "string",
                    "description": "Session-owner profile (default mayo).",
                },
            },
            "required": ["session_id", "lesson"],
        },
    },
    "observe_session_lesson_list": {
        "name": "observe_session_lesson_list",
        "description": (
            "List lessons from past sessions (read-only): filter by topic and/or "
            "session_id, outcome ('success'/'failure'), reviewed (0 = unreviewed, "
            "1 = reviewed). Each lesson links to its source session."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string"},
                "session_id": {"type": "string"},
                "outcome": {
                    "type": "string",
                    "description": "'success' or 'failure' (optional).",
                },
                "reviewed": {
                    "type": "integer",
                    "description": "0 = unreviewed, 1 = reviewed (optional).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Count (default 20, max 50).",
                },
            },
            "required": [],
        },
    },
    "observe_auditlog_append": {
        "name": "observe_auditlog_append",
        "description": (
            "Record one event to the Mayo audit log (append-only + SHA-256 "
            "hash chain, tamper-evident NOT tamper-proof). Only tool name + "
            "argument names + argument hash + outcome + a short note (max 280 "
            "characters, do NOT write secrets/values). A failed write does NOT "
            "fail the turn (fail-soft)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "description": (
                        "Event kind [a-z0-9_], e.g. note/tool_call/decision/task "
                        "(default note)."
                    ),
                },
                "tool": {
                    "type": "string",
                    "description": "Related tool name (optional).",
                },
                "outcome": {
                    "type": "string",
                    "description": "ok/fail/denied/escalated/info (default info).",
                },
                "note": {
                    "type": "string",
                    "description": "Short note, max 280 characters, no secrets.",
                },
                "ref": {
                    "type": "string",
                    "description": "Reference (e.g. task/ledger id, optional).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID (default: current session).",
                },
                "actor": {
                    "type": "string",
                    "description": "agent/human/system (default agent).",
                },
                "arg_names": {
                    "type": "string",
                    "description": "Argument names, comma-joined (optional).",
                },
                "args_hash": {
                    "type": "string",
                    "description": "Argument SHA-256 hex 64 (optional).",
                },
            },
            "required": [],
        },
    },
    "observe_auditlog_query": {
        "name": "observe_auditlog_query",
        "description": (
            "Search events in the Mayo audit log (read-only): filter by kind, "
            "tool, session_id, or since a UNIX timestamp. Argument hashes are "
            "not shown; audit chain hashes are shortened (12 hex). "
            "format=inline (default): returns events+count (limit default 50, "
            "max 200). format=jsonl/csv: exports filtered rows as a data string "
            "(limit default 200, max 200)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "tool": {"type": "string"},
                "session_id": {"type": "string"},
                "since": {"type": "number", "description": "UNIX timestamp (seconds)."},
                "limit": {
                    "type": "integer",
                    "description": (
                        "Count (default 50 inline / 200 jsonl-csv, max 200)."
                    ),
                },
                "format": {
                    "type": "string",
                    "enum": ["inline", "jsonl", "csv"],
                    "description": "'inline' (default), 'jsonl', or 'csv'.",
                },
            },
            "required": [],
        },
    },
    "observe_auditlog_anchor_verify": {
        "name": "observe_auditlog_anchor_verify",
        "description": (
            "Cross-verify the Mayo audit log against the external anchor "
            "(read-only): anchor hash + JSONL export hash chain + DB vs "
            "anchor. Detects a total wipe including meta (a fresh DB whose "
            "anchor records events = FAIL). No argument: use the newest anchor "
            "in the anchors directory. Anchor writing + prune happen only via "
            "audit_cli.py (human via SSH), not this tool."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "anchor": {
                    "type": "string",
                    "description": (
                        "Anchor .json file name in the anchors directory (optional; "
                        "empty = newest)."
                    ),
                }
            },
            "required": [],
        },
    },
}


# Backwards-compatible alias (renamed in Batch D, m2: the old name
# carried an internal phase label). New code uses
# make_handlers_dispatch; the alias keeps older tests/imports working.
make_handlers_fase3 = make_handlers_dispatch
