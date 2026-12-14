"""mayo-memory plugin: a deterministic claim store over a Markdown vault.

Tools wrap :mod:`store` (stdlib only, zero model calls, zero similarity
thresholds). Hooks add per-turn recall injection, a false-done guard on
the final reply, a write guard for direct claim-file edits, and a
session-end capture queue. All writes go through the deterministic
writer (atomic write, re-parse, validate; a rejected write writes
nothing).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .store import (
    MemoryError as MemoryError,
    Store,
    VERSION as VERSION,
    resolve_live_data_dir,
    vault_write_blocked,
    is_destructive_object,
    _DELETE_ALL_REASON_RE,
)
from .review import review_proposal
from .recall import (
    TurnTracker,
    build_recall_context,
    false_done_rewrite,
    _WRITE_TOOLS,
    user_explicitly_requests_delete,
    guard_bodies,
    SYSTEM_PROMPT_ANCHOR,
    is_remember_request,
    is_recall_question,
    results_answer_question,
    REMEMBER_DIRECTIVE,
    RESUME_FALLBACK_NOTE,
)
import contextlib

# The static anchor lives in recall.py (single source of truth, so the
# registered text is exactly the text the unit tests pin); this alias
# keeps the register call below unchanged.
_SYSTEM_PROMPT_ANCHOR = SYSTEM_PROMPT_ANCHOR

logger = logging.getLogger(__name__)

# Per-turn memory state for the false-done guard (in-process only;
# see recall.py). Keyed by (session_id, turn_id).
_TURN_TRACKER = TurnTracker()

_VAULT_ENV = "MAYO_VAULT"

# every memory_recall result carries this steering note.
# Rationale: the agent answered a corpus question ("how many
# CellGemma posts do you have saved") from recall claims + the vault
# (6 posts; corpus ground truth 10) — memory claims are user
# facts/decisions, NOT a list of stored posts. This note is the last
# chance to catch the agent AFTER it calls recall but BEFORE it
# answers from the claims. Deliberately NO condition on the query
# text: the agent's recall query for a corpus question is usually
# just the topic word ("CellGemma") — a query-based filter would
# miss exactly the case this must catch. One line, without changing
# claim contents/fields.
RECALL_CORPUS_NOTE = (
    "Note: the claims above are user facts/decisions, NOT a list of "
    "corpus posts — if your question is about posts stored in the "
    "corpus, answer from social_search (the mayo-social-search "
    "skill, both DBs), not from these claims."
)

# vault from the plugin config_schema (filled by register() from
# ctx.get_config("vault")); the MAYO_VAULT env is only a deprecated
# fallback.
_VAULT_OVERRIDE: str | None = None
_VAULT_ENV_WARNED = False


def _vault() -> Path:
    import os

    if _VAULT_OVERRIDE:
        return Path(_VAULT_OVERRIDE).expanduser()
    global _VAULT_ENV_WARNED
    if _VAULT_ENV in os.environ:
        if not _VAULT_ENV_WARNED:
            logger.warning(
                "[mayo-memory] the MAYO_VAULT env is deprecated — move "
                "to plugin config (plugins.entries.mayo-memory.settings."
                "vault / config_schema 'vault')."
            )
            _VAULT_ENV_WARNED = True
        return Path(os.environ.get(_VAULT_ENV, "~/vault/mayo")).expanduser()
    return Path("~/vault/mayo").expanduser()


def _data_dir() -> Path:
    """Sanctioned plugin-data dir (survives plugin update/remove).

    Fail-loud (3-DB): NO silent fallback to
    plugin-local data/ any more — that fallback wrote the shadow DB
    (16 claims vs 22 live, WIB mtime). If
    plugin_storage cannot be imported or resolves outside a profile,
    resolve_live_data_dir() raises MemoryError; every tool handler
    catches it and returns {"ok": false} instead of writing anywhere.
    Hooks stay fail-soft by design (they catch all exceptions).
    """
    return resolve_live_data_dir()


def _store() -> Store:
    return Store(_vault(), _data_dir() / "mayo-memory.db")


def _json_ok(**kw):
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _json_err(exc: Exception):
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


_DISPATCH_TOOL = None  # ctx.dispatch_tool, captured in register()


def register(ctx):
    # capture the official session_search dispatcher + the vault
    # from config_schema. Both fail-soft when ctx does not provide
    # them (tests without ctx / older Hermes).
    global _DISPATCH_TOOL, _VAULT_OVERRIDE
    try:
        _DISPATCH_TOOL = ctx.dispatch_tool
    except Exception:
        _DISPATCH_TOOL = None
    try:
        _VAULT_OVERRIDE = ctx.get_config("vault", "") or None
    except Exception:
        _VAULT_OVERRIDE = None

    def _tool(name, desc, props, required, handler):
        ctx.register_tool(
            name=name,
            toolset="mayo-memory",
            schema={
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
            },
            handler=handler,
        )

    def _remember(params, **_):
        try:
            st = _store()
            try:
                out = st.remember(
                    params["subject"],
                    params["relation"],
                    params["object"],
                    scope=params.get("scope", "semantic"),
                    source=params.get("source", "agent"),
                    evidence=params.get("evidence", ""),
                    origin=params.get("origin", "agent"),
                    confidence=float(params.get("confidence", 0.8)),
                    verb=params.get("verb", "assert"),
                    confirm_delete=bool(params.get("confirm_delete", False)),
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:  # MemoryError or store failure: fail soft
            return _json_err(exc)

    _tool(
        "memory_remember",
        "Store one atomic fact in the Mayo vault claim store. Example: "
        '{"subject": "savings", "relation": "target", "object": '
        '"Rp7,777,777", "scope": "episodic", "evidence": '
        '"local-abc123"}. Decides '
        "ADD / NOOP / REVISE / SUPERSEDE by the deterministic key "
        "(scope, subject, relation) — never by similarity. Requires "
        "evidence (session/message/file id). Episodic facts are never "
        "overwritten; procedural facts need an explicit supersede call. "
        "Preference is plural: new one ADDS a sibling; retract via supersede.",
        {
            "subject": {"type": "string"},
            "relation": {"type": "string"},
            "object": {"type": "string", "description": "The atomic claim text."},
            "scope": {
                "type": "string",
                "enum": [
                    "semantic",
                    "episodic",
                    "procedural",
                    "preference",
                    "identity",
                ],
            },
            "source": {"type": "string"},
            "evidence": {
                "type": "string",
                "description": "Evidence id — required. No evidence, no write.",
            },
            "origin": {"type": "string", "enum": ["user", "agent", "dream"]},
            "confidence": {"type": "number"},
            "confirm_delete": {
                "type": "boolean",
                "description": (
                    "Only for an explicit user-confirmed deletion; never set it on a "
                    "correction."
                ),
            },
            "verb": {"type": "string", "enum": ["assert", "revise"]},
        },
        ["subject", "relation", "object", "evidence"],
        _remember,
    )

    def _recall(params, **_):
        try:
            st = _store()
            try:
                results = st.recall(
                    params["query"],
                    scope=params.get("scope"),
                    include_superseded=bool(params.get("include_superseded", False)),
                    limit=int(params.get("limit", 10)),
                )
                for r in results:
                    st._audit(
                        "recall", "RECALL", r["id"], f"query={params['query'][:80]!r}"
                    )
                st._db.commit()
            finally:
                st.close()
            return _json_ok(results=results, note=RECALL_CORPUS_NOTE)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_recall",
        "Keyword recall over the Mayo vault (FTS5, zero model calls). "
        "Returns current claims first, pinned claims first; superseded "
        "claims only when include_superseded is true. Always call this "
        "before answering from memory — never answer from bare recall.",
        {
            "query": {"type": "string"},
            "scope": {"type": "string"},
            "include_superseded": {"type": "boolean"},
            "limit": {"type": "integer"},
        },
        ["query"],
        _recall,
    )

    def _supersede(params, **_):
        try:
            st = _store()
            try:
                out = st.supersede(
                    params["id"],
                    params["object"],
                    params["reason"],
                    params["evidence"],
                    source=params.get("source", "agent"),
                    origin=params.get("origin", "agent"),
                    confirm_delete=bool(params.get("confirm_delete", False)),
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_supersede",
        "The world changed: replace a claim. The old claim is archived "
        "(status superseded, still searchable) and linked from the new "
        "one. Requires a reason and evidence. Revise (wording only) is a "
        "different verb — use memory_revise for that. ONLY call this on "
        "an EXPLICIT user correction (correction word + a new value); a "
        "confirmation question ('X, kan?') is NOT a correction. "
        "DESTRUCTIVE supersede is refused by the store: an object that "
        "voids the fact ('dihapus', 'tidak ada fakta', 'hapus semua "
        "klaim') is rejected unless the user explicitly asked for that "
        "claim to be deleted and confirmed it — then pass "
        "confirm_delete=true.",
        {
            "id": {"type": "string"},
            "object": {"type": "string"},
            "reason": {"type": "string"},
            "evidence": {"type": "string"},
            "source": {"type": "string"},
            "confirm_delete": {
                "type": "boolean",
                "description": (
                    "Set true ONLY after the user explicitly asked for this claim to "
                    "be deleted and confirmed it. Never set it on a correction."
                ),
            },
            "origin": {"type": "string", "enum": ["user", "agent", "dream"]},
        },
        ["id", "object", "reason", "evidence"],
        _supersede,
    )

    def _revise(params, **_):
        try:
            st = _store()
            try:
                out = st.revise(
                    params["id"],
                    params["object"],
                    params["reason"],
                    confirm_delete=bool(params.get("confirm_delete", False)),
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_revise",
        "Wording improved, meaning unchanged: revise a claim in place, "
        "keeping its id and validity window. Never use for a world change "
        "— that is memory_supersede. A revise that voids the fact "
        "('dihapus', 'tidak ada fakta') is refused like a destructive "
        "supersede.",
        {
            "id": {"type": "string"},
            "object": {"type": "string"},
            "reason": {"type": "string"},
            "confirm_delete": {"type": "boolean"},
        },
        ["id", "object", "reason"],
        _revise,
    )

    def _merge(params, **_):
        try:
            st = _store()
            try:
                out = st.merge(
                    params["a"],
                    params["b"],
                    params["object"],
                    params["reason"],
                    params["evidence"],
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_merge",
        "Merge two claims into one combined claim; both old claims are "
        "archived (still searchable) and linked. Requires reason + evidence.",
        {
            "a": {"type": "string"},
            "b": {"type": "string"},
            "object": {"type": "string"},
            "reason": {"type": "string"},
            "evidence": {"type": "string"},
        },
        ["a", "b", "object", "reason", "evidence"],
        _merge,
    )

    def _status(params, **_):
        try:
            st = _store()
            try:
                out = st.status()
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_status",
        "Deterministic telemetry computed from the index and audit log: "
        "claim counts by status/scope, pins, queue depth, pending "
        "proposals, audit-chain verification. Numbers are computed, "
        "never invented.",
        {},
        [],
        _status,
    )

    def _dream(params, **_):
        try:
            st = _store()
            try:
                # primary path — transcript via the built-in
                # session_search tool (ctx.dispatch_tool), no SQL over
                # state.db. The agent's session_db param (legacy) is
                # deliberately ignored when dispatch is available;
                # without dispatch (e.g. tests without ctx) it falls
                # back to the old behaviour.
                dispatch = _DISPATCH_TOOL
                if dispatch is not None:
                    from .triage import (
                        fetch_last_user_ts_via_dispatch,
                        fetch_transcript_via_dispatch,
                    )

                    provider = lambda sid: fetch_transcript_via_dispatch(  # noqa: E731
                        dispatch, sid
                    )
                    last_ts = lambda sid: fetch_last_user_ts_via_dispatch(  # noqa: E731
                        dispatch, sid
                    )
                    out = st.dream(
                        params.get("mode", "light"),
                        session_db=None,
                        transcript_provider=provider,
                        last_user_ts_provider=last_ts,
                    )
                else:
                    out = st.dream(
                        params.get("mode", "light"),
                        session_db=params.get("session_db") or None,
                    )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_dream",
        "Deterministic dream pass (light hourly / deep nightly / rem). "
        "Writes PROPOSALS to the staging area only — never live vault. "
        "Proposals need a different reviewer to adopt (memory_adopt). "
        "This pass is the capture-queue consumer: every pending queue "
        "entry it triages is marked processed (proposal written or "
        "duplicate skipped).",
        {
            "mode": {"type": "string", "enum": ["light", "deep", "rem"]},
            "session_db": {
                "type": "string",
                "description": (
                    "DEPRECATED: path to state.db (read-only legacy, fail-loud "
                    "on an unrecognised schema). Inside the agent, transcripts "
                    "come via the built-in session_search tool and this param "
                    "is ignored."
                ),
            },
        },
        [],
        _dream,
    )

    def _adopt(params, **_):
        try:
            st = _store()
            try:
                out = st.adopt(
                    params["proposal"],
                    params["reviewer"],
                    resolve=params.get("resolve"),
                    reason=params.get("reason", ""),
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_adopt",
        "Adopt a dream proposal. The reviewer must differ from the "
        "proposal author — self-confirm is refused. The proposal file is "
        "kept as a record (status deprecated). For a confirm-or-deprecate "
        "proposal, pass resolve=confirm or resolve=deprecate — the "
        "reviewer decides the draft's fate; adopting without resolve is "
        "refused (it used to silently refresh last_verified and change "
        "nothing).",
        {
            "proposal": {"type": "string"},
            "reviewer": {"type": "string"},
            "resolve": {"type": "string", "enum": ["confirm", "deprecate"]},
            "reason": {"type": "string"},
        },
        ["proposal", "reviewer"],
        _adopt,
    )

    def _review(params, **_):
        try:
            st = _store()
            try:
                out = review_proposal(
                    st,
                    params["proposal"],
                    params["reviewer"],
                    params["decision"],
                    reason=params.get("reason", ""),
                    resolve=params.get("resolve"),
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_review",
        "Review a dream proposal: approve or reject. Approve runs a "
        "staleness gate first (a proposal whose target claim is "
        "superseded or unknown is refused, nothing written). Reject "
        "keeps the proposal file as a record (status rejected) and "
        "frees its key so the target can be proposed again. The "
        "reviewer must differ from the proposal author — self-confirm "
        "is refused. Approve of a capture proposal creates NO claim: "
        "apply extracted facts by hand via memory_remember. For a "
        "confirm-or-deprecate proposal, pass resolve=confirm or "
        "resolve=deprecate on approve — the reviewer decides.",
        {
            "proposal": {"type": "string"},
            "reviewer": {"type": "string"},
            "decision": {"type": "string", "enum": ["approve", "reject"]},
            "reason": {"type": "string"},
            "resolve": {"type": "string", "enum": ["confirm", "deprecate"]},
        },
        ["proposal", "reviewer", "decision"],
        _review,
    )

    def _pin(params, **_):
        # memory_unpin is folded in here — the `action` param
        # (pin|unpin) is REQUIRED, no default. The store.pin/unpin
        # methods are UNCHANGED: pin is STRICT (the claim must be
        # draft/confirmed, else MemoryError), unpin is LENIENT (never
        # errors on an unknown / not-pinned id).
        try:
            action = str(params.get("action", "") or "").strip()
            if action not in ("pin", "unpin"):
                return _json_err(
                    ValueError("memory_pin: 'action' must be one of pin|unpin")
                )
            st = _store()
            try:
                out = (
                    st.pin(params["id"]) if action == "pin" else st.unpin(params["id"])
                )
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_pin",
        "Pin/unpin a claim: action=pin — pin a "
        "claim so it survives context compression (pin_context); "
        "action=unpin — remove a pin. Param 'action' is REQUIRED (pin|unpin).",
        {
            "id": {"type": "string"},
            "action": {
                "type": "string",
                "enum": ["pin", "unpin"],
                "description": "pin = set a pin; unpin = remove a pin.",
            },
        },
        ["id", "action"],
        _pin,
    )

    def _rebuild(params, **_):
        try:
            st = _store()
            try:
                out = st.rebuild_index()
            finally:
                st.close()
            return _json_ok(**out)
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "memory_rebuild_index",
        "Rebuild the FTS5 index from the vault files (vault is truth, "
        "index is cache). Use after manual vault edits or corruption.",
        {},
        [],
        _rebuild,
    )

    # -- hooks ---------------------------------------------------------------
    def _on_pre_tool_call(tool_name: str = "", args=None, **kwargs):
        """Guard the live claim store: direct write_file/patch (or terminal
        redirect) into claims/ or archive/ is blocked with a redirect to
        the memory tools / CLI. Returns the block directive, or None.
        Never raises (a guard error fails open + logs; the deterministic
        writer + audit log remain the integrity layer).
        Also marks the turn when a memory_* write tool runs, so the
        false-done guard (transform_llm_output) knows a write happened.
        Fix123: destructive supersede/revise/merge is ALSO blocked here,
        before the handler runs — the store guard alone can be passed a
        fabricated confirm_delete=true by the model, so the hook checks
        the USER's own message (via the turn tracker): a destructive
        write may proceed only when confirm_delete=true AND the user
        directly asked for that claim to be deleted (not a skill-creation
        request, not a fabricated reason). Fail-closed when the turn
        tracker has no user message.
        """
        try:
            msg = vault_write_blocked(tool_name, args or {}, _vault())
            if msg:
                return {"action": "block", "message": msg}
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] write guard failed: %s", exc)
        try:
            if tool_name in ("memory_supersede", "memory_revise", "memory_merge"):
                _a = args or {}
                _obj = str(_a.get("object") or "")
                _reason = str(_a.get("reason") or "")
                if is_destructive_object(_obj) or (
                    _reason and _DELETE_ALL_REASON_RE.search(_reason)
                ):
                    _entry = _TURN_TRACKER.get(
                        str(kwargs.get("session_id") or ""),
                        str(kwargs.get("turn_id") or ""),
                    )
                    _umsg = (_entry or {}).get("user_message", "")
                    if not (
                        bool(_a.get("confirm_delete", False))
                        and user_explicitly_requests_delete(_umsg)
                    ):
                        # v0.3.5 (hardening): a hook-level
                        # block used to leave NO trace in the memory
                        # audit — SUPERSEDE_BLOCKED only incremented
                        # when the call reached the store handler, so a
                        # real live blocked attempt (livefire-b) was
                        # invisible in the metric the caveat is measured
                        # by. Audit the block here too (best-effort,
                        # fail-soft: a broken audit must never break
                        # the block itself). Actor "hook" distinguishes
                        # it from a store-level block ("agent"/"user").
                        try:
                            _st = _store()
                            try:
                                _st._audit(
                                    "hook",
                                    "SUPERSEDE_BLOCKED",
                                    str(_a.get("id") or _a.get("id_a") or ""),
                                    f"hook blocked destructive {tool_name}; "
                                    f"reason={_reason[:120]}",
                                )
                                _st._db.commit()
                            finally:
                                _st.close()
                        except Exception:
                            pass
                        return {
                            "action": "block",
                            "message": (
                                "[mayo-memory] REFUSED: a supersede/revise/merge "
                                "that voids the fact ('dihapus' / 'tidak ada "
                                "fakta' / 'hapus semua klaim') without an "
                                "explicit user delete order + confirmation. "
                                "The user's message this turn does not ask "
                                "for that claim to be deleted. Answer from "
                                "the stored claims; if the user really asks "
                                "for this claim to be deleted, first ask for "
                                "explicit confirmation naming the claim, then "
                                "call again with confirm_delete=true."
                            ),
                        }
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] destructive guard failed: %s", exc)
        try:
            if tool_name in _WRITE_TOOLS:
                _TURN_TRACKER.mark_write(
                    str(kwargs.get("session_id") or ""),
                    str(kwargs.get("turn_id") or ""),
                )
        except Exception as exc:  # tracking must never break a call
            logger.warning("[mayo-memory] turn tracking failed: %s", exc)
        return None

    def _on_pre_llm_call(
        session_id: str = "", user_message: str = "", turn_id: str = "", **kwargs
    ):
        """Recall injection (follow-up B, structural fix for the failed
        agent-level gate): run deterministic FTS5 recall over the user's
        message and inject matching claims + the correction rule into
        this turn's user message. Returns {"context":...} or None.
        Fail-soft by design: any error (or no match) -> None, the turn
        proceeds normally. Never raises. Audits each injected claim as
        INJECT (traceable; distinct from tool RECALL so dream REM
        frequency counts real recall calls, not injections)."""
        sid = str(session_id or "")
        tid = str(turn_id or "")
        try:
            st = _store()
            try:
                text, results = build_recall_context(st, str(user_message or ""))
                # Guard bodies: FULL live-only sentences — see
                # recall.guard_bodies (object-only before, which killed
                # the restatement exception live; turn hardening).
                _TURN_TRACKER.begin(
                    sid,
                    tid,
                    str(user_message or ""),
                    [r["id"] for r in results],
                    guard_bodies(results),
                )
                # Layer 1 (prevention): an explicit storage request
                # ("ingat ya") gets a deterministic directive in this
                # turn's context — memory_remember BEFORE answering;
                # core_task alone is not memory. Mechanical (regex),
                # not relying on the static anchor that failed live.
                # Layer 3 (recovery): a memory question that recall
                # does NOT ANSWER -> remind about core_resume find
                # BEFORE answering "no record" (D5b).
                # The old trigger (`not results`) MEASURED THE WRONG
                # THING — `results` is deterministic FTS5 recall, not
                # the agent's recall result; FTS5 almost always
                # returns irrelevant mining claims (live), so the note
                # was never injected. What is measured now is
                # RELEVANCE (results_answer_question): empty OR
                # irrelevant -> inject; relevant -> stay silent.
                parts = []
                if text is not None:
                    parts.append(text)
                if is_remember_request(str(user_message or "")):
                    parts.append(REMEMBER_DIRECTIVE)
                elif is_recall_question(
                    str(user_message or "")
                ) and not results_answer_question(results, str(user_message or "")):
                    parts.append(RESUME_FALLBACK_NOTE)
                if text is None and not parts:
                    return None
                for r in results:
                    with contextlib.suppress(Exception):
                        st._audit(
                            "pre_llm_call",
                            "INJECT",
                            r["id"],
                            f"turn={tid[:16]} query={str(user_message or '')[:80]!r}",
                        )
                st._db.commit()
                return {"context": "\n".join(parts)}
            finally:
                st.close()
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] recall injection failed: %s", exc)
            with contextlib.suppress(Exception):
                _TURN_TRACKER.begin(sid, tid, str(user_message or ""), [])
            return None

    def _on_transform_llm_output(
        response_text: str = "", session_id: str = "", turn_id: str = "", **kwargs
    ):
        """False-done guard: if the reply claims a fact was
        recorded ("dicatat"/"diperbarui"/...) but no memory_* write tool
        ran this turn, append an honest correction footer instead of
        letting the false claim stand. Returns the rewritten reply, or
        None to leave it unchanged. Never raises."""
        try:
            entry = _TURN_TRACKER.get(str(session_id or ""), str(turn_id or ""))
            if entry is None:
                return None
            # SESSION-scoped stored_claims — bodies injected in
            # earlier turns take part too, merged with this turn's
            # bodies (deduped). A reply restating a claim stored in
            # an early turn is a correct restatement, not false-done
            # (live misfire).
            stored_claims = list(entry.get("injected_claims") or [])
            for body in _TURN_TRACKER.session_claims(str(session_id or "")):
                if body not in stored_claims:
                    stored_claims.append(body)
            return false_done_rewrite(
                str(response_text or ""),
                entry.get("user_message", ""),
                bool(entry.get("injected_ids")),
                bool(entry.get("write_called")),
                stored_claims,
            )
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] false-done guard failed: %s", exc)
            return None

    def _on_transform_tool_result(
        result=None,
        tool_name: str = "",
        session_id: str = "",
        turn_id: str = "",
        **kwargs,
    ):
        """Layer 3, same turn: attach RESUME_FALLBACK_NOTE to the
        agent's memory_recall tool result when that recall does NOT
        ANSWER this turn's memory question (empty, or only
        irrelevant claims) — right before the result enters the
        conversation, i.e. when the agent decides its answer. Once
        per turn (TurnTracker.resume_note_sent).

        Why this hook, not post_tool_call + pre_llm_call (the first
        suggestion): pre_llm_call runs ONCE per turn BEFORE the tool
        loop, so state recorded by post_tool_call on turn N is only
        read by pre_llm_call on turn N+1 — too late for one-turn
        Q&A (2 API calls, session over). post_tool_call itself is a
        pure observer (its return is ignored), so it cannot deliver
        a note. transform_tool_result is the official hook that
        RUNS in the same turn after post_tool_call and BEFORE the
        result enters the conversation — the first string returned
        replaces the result. The note is attached to the JSON
        result's "note" field (not replacing results), so the
        agent's recall contents stay intact. Fail-soft: anything
        unrecognised (no turn entry, not memory_recall, not a memory
        question, relevant recall, non-JSON result) -> None, result
        unchanged."""
        try:
            if str(tool_name or "") != "memory_recall":
                return None
            entry = _TURN_TRACKER.get(str(session_id or ""), str(turn_id or ""))
            if entry is None:
                return None
            user_message = str(entry.get("user_message") or "")
            if not is_recall_question(user_message):
                return None
            if entry.get("resume_note_sent"):
                return None
            if isinstance(result, dict):
                data = dict(result)  # do not mutate the caller dict
            elif isinstance(result, str):
                try:
                    data = json.loads(result)
                except Exception:
                    return None
                if not isinstance(data, dict):
                    return None
            else:
                return None
            results = data.get("results")
            if not isinstance(results, list):
                results = []
            if results_answer_question(results, user_message):
                return None
            if not _TURN_TRACKER.mark_resume_note(
                str(session_id or ""), str(turn_id or "")
            ):
                return None
            note = str(data.get("note") or "")
            data["note"] = (
                (note + "\n\n" + RESUME_FALLBACK_NOTE) if note else RESUME_FALLBACK_NOTE
            )
            return json.dumps(data, ensure_ascii=False)
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] recall-result transform failed: %s", exc)
            return None

    def _on_session_end(session_id: str = "", **kwargs):
        """Capture queue only: record that a session ended. No transcript
        copy, no model call, never raises (fail-soft by design)."""
        try:
            sid = session_id or kwargs.get("session_key") or "unknown"
            st = _store()
            try:
                st.queue_session(str(sid), note="session_end")
            finally:
                st.close()
        except Exception as exc:  # hook must never raise
            logger.warning("[mayo-memory] queue append failed: %s", exc)

    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("transform_llm_output", _on_transform_llm_output)
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
    # Static anchor: fail-soft on purpose — if the section id is ever
    # taken (e.g. a stale host re-registering), the plugin must still
    # load; recall injection above is the primary layer.
    try:
        ctx.register_system_prompt_section(
            "mayo-memory-discipline", _SYSTEM_PROMPT_ANCHOR
        )
    except Exception as exc:  # anchor is layer 2, not load-bearing
        logger.warning("[mayo-memory] system prompt anchor skipped: %s", exc)

    # -- CLI: hermes -p mayo mayo-memory <subcommand> -------------
    # Same pattern as mayo-executor (register_cli_command, fail-soft):
    # vault/DB are injected from plugin config; the operator never
    # points --db manually on this path. The python3 cli.py script
    # still runs (cron uses the script); deleting this block = the
    # CLI disappears, plugin and tools unchanged.
    try:
        from .memory_cli import _handle as _cli_handle
        from .memory_cli import _setup_argparse as _cli_setup

        def _memory_cli_handle(args, _h=_cli_handle):
            return _h(args, vault=str(_vault()))

        ctx.register_cli_command(
            name="mayo-memory",
            help="Deterministic memory operations over the Mayo vault "
            "(same subcommands as cli.py; vault/DB from plugin config)",
            setup_fn=_cli_setup,
            handler_fn=_memory_cli_handle,
        )
    except Exception as exc:
        logger.warning("mayo-memory: CLI registration failed: %s", exc)
