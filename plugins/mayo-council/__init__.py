"""mayo-council plugin: on-demand consensus before storing an insight.

Tools wrap :mod:`council` (stdlib only, zero model calls for the
synchronous verdict). An independent model council runs as one
session fork per turn (capability ``llm.session_fork``: one
side-question lease buys exactly one fork, so the single fork
deliberates as all three roles and returns JSON votes), plus
enforcement at ``mining_store`` on that side and a fail-soft memory
cross-check through ``ctx.dispatch_tool`` to ``memory_recall``.

Flow:

1. The agent calls ``council_review`` during a turn and gets a
   deterministic verdict, provisional when a fork is queued, plus a
   ledger entry with fork_status "pending".
2. The turn ends and the ``post_llm_call`` hook receives the
   ``side_question_token``. It spends the token on one fork for the
   oldest pending claim of that session, waits with a bound (default
   150 s), parses the fork's JSON votes, tallies them with the same
   ``decide()``, and amends the ledger entry (same verdict_id,
   kind="fork"). Until the fork lands the verdict is provisional and
   ``mining_store`` refuses the claim; on fork failure the
   deterministic verdict stands and is recorded.
3. On a later turn the agent reads ``council_verdict`` (final) and
   stores only APPROVE claims through ``mining_store``, which
   enforces the verdict there.

A ``pre_llm_call`` nudge covers curation sessions: the gate above only
fires on store/post, so a session that merely delivers a curation
judgement in chat ("just judge it, do not post yet") would never
trigger the council. The hook detects a feed-curation request in the
user message and injects one short context line telling the agent to
council_review each candidate first. Skill-collection curation is
excluded; that belongs to the curator, not the council.

Module switches (config_schema in plugin.yaml): modules.council
(master), modules.verifier (evidence gate), modules.ledger
(recording), modules.fork (model fork). Disable this plugin and all
three tools disappear; nothing else breaks.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import council
from .council import CouncilError

logger = logging.getLogger(__name__)

_VERSION = "0.2.6"

# Pending fork queue, keyed by session id (in-process only — the hook
# reconciles stale "pending" ledger entries after a restart, so a
# verdict never stays provisional forever). One token buys one fork
# per turn: the hook spends it on the OLDEST pending claim of the
# session; the rest wait for later turns.
_PENDING: dict[str, list[dict]] = {}
_PENDING_LOCK = threading.Lock()
_PENDING_MAX_PER_SESSION = 10
# A "pending" ledger entry older than this without a fork is declared
# failed by the hook (deterministic verdict governs) — bounds the
# damage when a process exits mid-fork (CLI) or a token never comes.
STALE_PENDING_SECONDS = 600

# Short static anchor (the register_system_prompt_section surface):
# the council gate rule, present in every session prompt, independent
# of skill loading. The gate also covers presenting a curation
# judgement to the user, because a trigger naming only store/post
# lets a judge-only session assess candidates itself without ever
# hearing about the council. The anchor text is length-capped at 636
# characters (a test pins the exact length, since system-prompt
# sections share a total budget): widening its coverage must stay
# net-zero, trimming filler words elsewhere to pay for new clauses.
_COUNCIL_ANCHOR = (
    "[mayo-council] BEFORE storing or acting on a single browsing/mining "
    "insight (mining_store, memory write, post/comment/send), or giving "
    "the user a curation judgement (what is worth posting), call "
    "council_review for that claim — one call per claim, with quote + URL "
    "+ date + author. Obey that verdict without any exception: APPROVE = "
    "may store, REVISE = store only with the named fix, REJECT = do not "
    "store it. A verdict may be PROVISIONAL (fork still running) — do not "
    "mining_store before a final council_verdict; the store refuses "
    "provisional claims. Never verify on your own as a council "
    "substitute; never ever store without a verdict."
)

# Curation trigger for the pre_llm_call nudge. A feed-curation
# request asks the agent to judge which posts are worth posting; the
# static gate above names store/post, so without this nudge the agent
# never hears "council" in such a session. Skill-collection curation
# is excluded: any message mentioning "skill" belongs to the curator,
# not the council.
_CURATION_NUDGE = (
    "[mayo-council] This request asks for curation: what is worth "
    "posting. BEFORE giving those criteria or that judgement to the "
    "user, call council_review per candidate/draft — one call per "
    "claim, with quote + URL + date + author when available; no "
    "evidence = REJECT. Obey the verdict; judging on your own without "
    "the council is not enough."
)

# Sessions already nudged once (in-process only — a restart may repeat
# the nudge once, which is harmless). Bounded so the set cannot grow
# without limit across a long-lived gateway process.
_NUDGED_SESSIONS: set[str] = set()
_NUDGED_LOCK = threading.Lock()
_NUDGED_MAX_SESSIONS = 5000


def is_curation_request(user_message: str) -> bool:
    """True when the user message asks for curation / a worth-posting
    judgement on posts/content — NOT skill-collection curation (that
    is mayo-curator).

    Deterministic keyword match (no model) on the Indonesian trigger
    words below: "kurasi", "layak diposting", or "layak"/"nilai"
    together with "posting"/"post"/"draf"/"threads". A message
    mentioning "skill" is excluded — "kurasi skill" is a
    mayo-curator topic. The trigger words are functional matching
    strings for Indonesian user messages and stay as they are.
    """
    text = (user_message or "").lower()
    if not text.strip():
        return False
    if "skill" in text:
        return False
    if "kurasi" in text:
        return True
    if "layak diposting" in text or "layak di-posting" in text:
        return True
    if "layak" in text and (
        "posting" in text or "post" in text or "draf" in text or "threads" in text
    ):
        return True
    return "nilai" in text and ("posting" in text or "post" in text or "draf" in text)


def _on_pre_llm_call(session_id: str = "", user_message: str = "", **kwargs):
    """pre_llm_call hook: inject the council nudge once per
    session when the user message is a feed-curation request.

    Returns {"context": ...} (the mayo-router pattern) or None. Pure string
    match, no I/O, never raises, never blocks the turn.
    """
    try:
        sid = str(session_id or "")
        if not sid or not is_curation_request(user_message):
            return None
        with _NUDGED_LOCK:
            if sid in _NUDGED_SESSIONS:
                return None
            if len(_NUDGED_SESSIONS) >= _NUDGED_MAX_SESSIONS:
                _NUDGED_SESSIONS.clear()
            _NUDGED_SESSIONS.add(sid)
        return {"context": _CURATION_NUDGE}
    except Exception as exc:  # hook must never raise
        logger.warning("[mayo-council] curation nudge failed: %s", exc)
        return None


def _data_dir(ctx) -> Path:
    """Ledger home (Batch D C9/C16).

    Preference: MAYO_COUNCIL_DATA override > profile plugin-data
    (``<profile>/plugin-data/mayo-council`` — survives plugin
    update/remove, unlike data inside the plugin dir) > legacy
    ``<plugin>/data`` ONLY when a ledger already lives there and
    plugin-data has none yet, so an existing ledger is never split
    or orphaned by the move. The operator migrates by copying the
    ledger into plugin-data (health-check reads both locations).
    """
    override = os.environ.get("MAYO_COUNCIL_DATA", "")
    if override:
        return Path(override).expanduser()
    try:
        base = Path(ctx.manifest.path)
    except Exception:  # fall back to cwd-adjacent data
        base = Path.cwd()
    legacy = base / "data"
    # <profile>/plugins/mayo-council -> <profile>/plugin-data/mayo-council
    if base.parent.name == "plugins":
        plugin_data = base.parent.parent / "plugin-data" / "mayo-council"
        if (plugin_data / "council_ledger.jsonl").is_file():
            return plugin_data
        if (legacy / "council_ledger.jsonl").is_file():
            return legacy
        return plugin_data
    return legacy


def _cfg(ctx, key: str, default: Any) -> Any:
    try:
        return ctx.get_config(key, default)
    except Exception:  # fail-soft to defaults
        return default


def _json_ok(**kw):
    return json.dumps({"ok": True, **kw}, ensure_ascii=False)


def _json_err(exc: Exception):
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


def _pending_add(session_id: str, item: dict) -> bool:
    """Queue one fork request. False when the session queue is full."""
    with _PENDING_LOCK:
        queue = _PENDING.setdefault(session_id, [])
        if len(queue) >= _PENDING_MAX_PER_SESSION:
            return False
        queue.append(item)
        return True


def _pending_peek(session_id: str) -> dict | None:
    with _PENDING_LOCK:
        queue = _PENDING.get(session_id) or []
        return queue[0] if queue else None


def _pending_count() -> int:
    with _PENDING_LOCK:
        return sum(len(q) for q in _PENDING.values())


def _reconcile_stale_pending(data_dir: Path) -> int:
    """Amend "pending" ledger entries older than STALE_PENDING_SECONDS
    to failed (deterministic verdict governs). Delegates to
    council.reconcile_stale_pending, which skips entries already
    superseded by a fork amendment, so an already-final verdict is
    never amended twice. Returns how many were
    amended. Never raises — the hook must never die on bookkeeping."""
    try:
        return council.reconcile_stale_pending(
            data_dir, max_age_seconds=STALE_PENDING_SECONDS
        )
    except Exception:  # reconciliation is best-effort
        logger.warning("[mayo-council] reconcile stale pending failed", exc_info=True)
        return 0


def _vault_check(dispatch, text: str) -> tuple[str | None, str]:
    """Cross-check the claim against stored vault claims via the memory
    recall tool (fail-soft). Returns (duplicate_claim_id | None, note).
    A stored claim covering >= 60% of the claim's content words counts
    as a duplicate candidate — the contrarian then rejects on it."""
    if dispatch is None:
        return None, "skipped: dispatch_tool unavailable"
    try:
        raw = dispatch("memory_recall", {"query": text, "limit": 5})
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict) or not data.get("ok"):
            return None, "skipped: memory_recall not ok"
        best_id, best_overlap = None, 0.0
        for row in data.get("results", []) or []:
            stored = row.get("object") or row.get("claim") or ""
            overlap = council.vault_overlap(text, stored)
            if overlap > best_overlap:
                best_overlap, best_id = overlap, row.get("id")
        if best_id is not None and best_overlap >= council.VAULT_DUPLICATE_MIN:
            return best_id, (
                f"duplicate candidate in vault: claim {best_id} "
                f"(overlap {best_overlap:.2f})"
            )
        return None, (
            f"no duplicate in vault (highest overlap {best_overlap:.2f})"
            if best_id is not None
            else "no duplicate in vault (empty recall)"
        )
    except Exception as exc:  # fail-soft by design
        return None, f"skipped: {exc.__class__.__name__}: {exc}"


def register(ctx):
    data_dir = _data_dir(ctx)

    # B7 pattern (mayo-memory / mayo-observe): capture the official
    # dispatcher for the vault cross-check. Fail-soft when absent.
    try:
        _dispatch = ctx.dispatch_tool
    except Exception:
        _dispatch = None

    def _has_fork_capability() -> bool:
        try:
            return bool(ctx.has_capability("llm.session_fork"))
        except Exception:  # probe failure = assume off
            return False

    def _tool(name, desc, props, required, handler):
        ctx.register_tool(
            name=name,
            toolset="mayo-council",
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

    def _review(params, **kwargs):
        try:
            if not _cfg(ctx, "modules.council", True):
                return _json_err(
                    CouncilError(
                        "council OFF (modules.council=false) — no verdict "
                        "given. Turn it back on in the plugin config; do "
                        "not store this insight without the council."
                    )
                )
            # Parameter aliases the agent guesses, trying `quote`,
            # `url`, or `evidence` before finding the canonical
            # `evidence_quote` and `evidence_url`. The canonical names
            # stay the schema; aliases are only a fallback when the
            # canonical value is empty.
            quote = (
                params.get("evidence_quote", "")
                or params.get("quote", "")
                or params.get("evidence", "")
            )
            url = params.get("evidence_url", "") or params.get("url", "")
            text = (params.get("text", "") or "").strip()
            session_id = str(kwargs.get("session_id") or "")

            # Memory cross-check (fail-soft): a stored duplicate is
            # passed as duplicate_of for the contrarian role.
            vault_dup, vault_note = (None, "skipped: vault_check off")
            if _cfg(ctx, "vault_check", True):
                vault_dup, vault_note = _vault_check(_dispatch, text)

            # Fork decision — BEFORE review() writes the entry, so the
            # entry already carries the right fork_status.
            fork_on = bool(_cfg(ctx, "modules.fork", True))
            has_cap = _has_fork_capability()
            no_evidence = (
                not quote.strip()
                and not url.strip()
                and bool(_cfg(ctx, "require_evidence", True))
            )
            # Idempotency first — but reconcile stale pendings so a
            # re-review of a claim whose fork never landed returns the
            # FINAL verdict (deterministic governs), not a stale provisional.
            _reconcile_stale_pending(data_dir)
            already = (
                council.find_by_hash(data_dir, council.claim_hash(text))
                if text
                else None
            )
            if already is not None:
                fork_status, fork_note = (
                    already["verdict_payload"].get("fork_status", "off"),
                    "claim already reviewed (idempotent)",
                )
                queue_fork = False
            elif no_evidence:
                # The model cannot invent evidence that does not exist.
                fork_status = "skipped"
                fork_note = (
                    "no evidence — fork not run (nothing for the model to judge)"
                )
                queue_fork = False
            elif not fork_on:
                fork_status, fork_note = "off", "modules.fork=false"
                queue_fork = False
            elif not has_cap:
                fork_status = "off"
                fork_note = (
                    "capability llm.session_fork not granted yet — "
                    "the deterministic verdict stands"
                )
                queue_fork = False
            else:
                fork_status = "pending"
                fork_note = "independent council fork scheduled (post_llm_call)"
                queue_fork = True
                with _PENDING_LOCK:
                    queued = len(_PENDING.get(session_id, []))
                if queued >= _PENDING_MAX_PER_SESSION:
                    fork_status = "skipped"
                    fork_note = "session fork queue full — deterministic verdict stands"
                    queue_fork = False

            out = council.review(
                data_dir=data_dir,
                text=text,
                quote=quote,
                url=url,
                platform=params.get("platform", ""),
                author=params.get("author", ""),
                date_str=params.get("date", ""),
                source_ref=params.get("source_ref", ""),
                quorum=int(_cfg(ctx, "quorum", 2)),
                verifier_on=bool(_cfg(ctx, "modules.verifier", True)),
                ledger_on=bool(_cfg(ctx, "modules.ledger", True)),
                require_evidence=bool(_cfg(ctx, "require_evidence", True)),
                fork_status=fork_status,
                fork_note=fork_note,
                vault_duplicate_of=vault_dup,
            )
            out["vault_check"] = vault_note
            if queue_fork and not out.get("duplicate"):
                item = {
                    "verdict_id": out["verdict_id"],
                    "text": text,
                    "quote": quote,
                    "url": url,
                    "platform": params.get("platform", ""),
                    "author": params.get("author", ""),
                    "date": params.get("date", ""),
                    "checks": out.get("checks", {}),
                    "vault_note": vault_note,
                    "quorum": int(_cfg(ctx, "quorum", 2)),
                    "handle": None,
                    "started_at": None,
                }
                if not _pending_add(session_id, item):
                    council.amend_fork(
                        data_dir,
                        out["verdict_id"],
                        fork_status="skipped",
                        fork_outcome="queue_full",
                        fork_note=(
                            "session fork queue full at review — the "
                            "deterministic verdict stands"
                        ),
                    )
                    out["fork_status"] = "skipped"
                    out["verdict_final"] = True
                else:
                    out["fork_next"] = (
                        "this verdict is PROVISIONAL — an independent council "
                        "fork runs at the end of the turn. Do not mining_store "
                        "before council_verdict("
                        f"{out['verdict_id']}) shows fork done/failed; "
                        "the store refuses provisional claims."
                    )
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:  # tool must never raise
            return _json_err(exc)

    _tool(
        "council_review",
        "COUNCIL GATE — MUST be called BEFORE mining_store, BEFORE "
        "writing a claim to memory, BEFORE any post/comment/send based "
        "on a single browsing/mining insight, and BEFORE giving "
        "curation criteria/judgement (what is worth posting) to the "
        "user. 'Just judge it, do not post yet' is NOT an exception — "
        "judging worth posting or not is acting on the insight, so "
        "council first, per candidate/draft. One call per claim: 10 "
        "draft claims = 10 council_review calls, not one. Never verify "
        "on your own via the browser as a council substitute — your "
        "own verification is evidence material, not the council; "
        "storing without a verdict = storing unchecked. A 3-role "
        "council (pragmatist/skeptic/contrarian) + a deterministic "
        "external verifier (quote/URL/date/attribution) + a vault "
        "cross-check + an independent model fork (1 fork per turn, "
        "result in council_verdict) gives the verdict: APPROVE = may "
        "store, REVISE = store only with the named fix, REJECT = do "
        "not store. No quote AND no URL = automatic REJECT. A verdict "
        "may be PROVISIONAL (fork_status pending) — do NOT mining_store "
        "before council_verdict shows fork done/failed; the store "
        "refuses provisional, REJECT, and REVISE claims and claims "
        "without a verdict. When calling mining_store, include each "
        "draft claim's verdict_id in the verdicts param. Verdicts are "
        "recorded in a hash-chained ledger (tamper-evident) and are "
        "idempotent per claim — the same claim returns the old "
        "verdict, not a new one (do not change the claim text with a "
        "suffix to get a new verdict). Obey the verdict; on REJECT, "
        "do not store that claim. The mayo-council skill explains "
        "when and how to call this, with real examples.",
        {
            "text": {
                "type": "string",
                "description": (
                    "The claim/insight to judge (original post/claim text). "
                    "One claim per call."
                ),
            },
            "evidence_quote": {
                "type": "string",
                "description": (
                    "Verbatim evidence quote (original post text). One of "
                    "quote/URL is required. Aliases `quote` / `evidence` "
                    "are also accepted."
                ),
            },
            "evidence_url": {
                "type": "string",
                "description": (
                    "Source URL (original post). One of quote/URL is "
                    "required. The alias `url` is also accepted."
                ),
            },
            "platform": {
                "type": "string",
                "enum": ["facebook", "x", "threads", "reddit", "linkedin", "instagram"],
                "description": "Evidence source platform.",
            },
            "author": {"type": "string", "description": "Original post author name."},
            "date": {
                "type": "string",
                "description": "Evidence date, format YYYY-MM-DD (WIB).",
            },
            "source_ref": {
                "type": "string",
                "description": (
                    "Origin reference, e.g. a mining batch "
                    "(2026-12-03-xxxx) or a session."
                ),
            },
        },
        ["text"],
        _review,
    )

    def _verdict(params, **_):
        try:
            # Read finalizes stale pendings first (0.2.1): a provisional
            # verdict older than STALE_PENDING_SECONDS becomes final
            # (deterministic governs) when anyone reads it, so the agent
            # need not wait for a turn end to see a final verdict.
            _reconcile_stale_pending(data_dir)
            entry = council.find_verdict(data_dir, params.get("verdict_id", ""))
            if entry is None:
                return _json_err(
                    CouncilError(f"verdict not found: {params.get('verdict_id', '')!r}")
                )
            return _json_ok(
                verdict=entry["verdict_payload"],
                seq=entry["seq"],
                kind=entry.get("kind"),
                event_hash=entry["event_hash"],
            )
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "council_verdict",
        "Read one council verdict from the ledger by verdict_id "
        "(from council_review). Use it to re-check each role's reasons "
        "and votes before acting on that verdict — including whether "
        "the independent fork has finished (fork_status done/failed) "
        "before mining_store.",
        {"verdict_id": {"type": "string"}},
        ["verdict_id"],
        _verdict,
    )

    def _status(params, **_):
        try:
            stats = council.ledger_stats(data_dir)
            return _json_ok(
                version=_VERSION,
                council_on=bool(_cfg(ctx, "modules.council", True)),
                verifier_on=bool(_cfg(ctx, "modules.verifier", True)),
                ledger_on=bool(_cfg(ctx, "modules.ledger", True)),
                fork_on=bool(_cfg(ctx, "modules.fork", True)),
                fork_capability=_has_fork_capability(),
                vault_check=bool(_cfg(ctx, "vault_check", True)),
                quorum=int(_cfg(ctx, "quorum", 2)),
                require_evidence=bool(_cfg(ctx, "require_evidence", True)),
                fork_pending=_pending_count(),
                ledger=stats,
            )
        except Exception as exc:
            return _json_err(exc)

    _tool(
        "council_status",
        "Council status: module switches (council/verifier/ledger/"
        "fork), llm.session_fork capability, quorum, ledger verdict "
        "counts (APPROVE/REVISE/REJECT), the waiting fork queue, and "
        "the ledger hash-chain verification result (verify_ok).",
        {},
        [],
        _status,
    )

    # -- post_llm_call: spend the turn's side-question token on ONE fork
    def _on_post_llm_call(session_id: str = "", side_question_token=None, **_kwargs):
        """One token buys one fork per turn: run the oldest pending
        council fork for this session, wait bounded, amend the ledger.
        Never raises — a failing hook must not break turn finalization.
        """
        sid = str(session_id or "")
        try:
            _reconcile_stale_pending(data_dir)
            item = _pending_peek(sid)
            if item is None:
                return
            handle = item.get("handle")
            if handle is not None:
                # A fork started on an earlier turn: settle it if done,
                # otherwise leave it running (do not spend a new token).
                if not handle.done:
                    return
                _settle_fork(data_dir, item)
                with _PENDING_LOCK:
                    queue = _PENDING.get(sid) or []
                    if queue and queue[0] is item:
                        queue.pop(0)
                return
            if side_question_token is None:
                # No lease for this turn (cron / subagent / unattended):
                # the deterministic verdict stands.
                _fail_pending(
                    data_dir,
                    sid,
                    "no token (turn without a lease: cron/subagent) — "
                    "the deterministic verdict stands",
                )
                return
            prompt = council.fork_prompt(
                text=item["text"],
                quote=item["quote"],
                url=item["url"],
                platform=item["platform"],
                author=item["author"],
                date_str=item["date"],
                checks=item.get("checks") or {},
                vault_note=item.get("vault_note") or "",
            )
            try:
                handle = ctx.fork_session(
                    side_question_token,
                    prompt,
                    tools=(),
                    max_iterations=int(_cfg(ctx, "fork_max_iterations", 3)),
                    input_budget=int(_cfg(ctx, "fork_input_budget", 6000)),
                    timeout=float(_cfg(ctx, "fork_timeout_seconds", 120)),
                )
            except Exception as exc:  # fail-soft
                logger.warning("[mayo-council] fork_session raised: %s", exc)
                handle = None
            if handle is None:
                _fail_pending(
                    data_dir,
                    sid,
                    "fork refused (capability/token unavailable) — "
                    "the deterministic verdict stands",
                )
                return
            item["handle"] = handle
            item["started_at"] = time.monotonic()
            done = handle.wait(timeout=float(_cfg(ctx, "fork_wait_seconds", 150)))
            if not done:
                # Still running after the bounded wait: leave it queued;
                # a later turn's hook settles it from the handle.
                logger.info(
                    "[mayo-council] fork %s still running after wait — "
                    "settled on a later turn",
                    item["verdict_id"],
                )
                return
            _settle_fork(data_dir, item)
            with _PENDING_LOCK:
                queue = _PENDING.get(sid) or []
                if queue and queue[0] is item:
                    queue.pop(0)
        except Exception:  # hook must never raise
            logger.warning("[mayo-council] post_llm_call hook failed", exc_info=True)

    def _settle_fork(data_dir: Path, item: dict) -> None:
        """Amend the ledger from a finished fork handle. Fail-soft."""
        vid = item["verdict_id"]
        handle = item.get("handle")
        started = item.get("started_at") or time.monotonic()
        latency = round(time.monotonic() - started, 1)
        try:
            if handle is None:
                raise CouncilError("no fork handle")
            outcome = handle.outcome
            if outcome != "ok":
                council.amend_fork(
                    data_dir,
                    vid,
                    fork_status="failed",
                    fork_outcome=outcome,
                    fork_note=(
                        f"fork {outcome} after {latency}s "
                        f"(actions: {','.join(handle.actions) or '-'}) — "
                        "the deterministic verdict stands"
                    ),
                )
                return
            roles = council.parse_fork_result(handle.result or "")
            if roles is None:
                council.amend_fork(
                    data_dir,
                    vid,
                    fork_status="failed",
                    fork_outcome="bad_result",
                    fork_note=(
                        f"fork result is not valid JSON votes "
                        f"after {latency}s — the deterministic verdict stands"
                    ),
                )
                return
            verdict, _why = council.tally_fork_votes(
                roles, quorum=int(item.get("quorum", 2))
            )
            council.amend_fork(
                data_dir,
                vid,
                fork_status="done",
                fork_verdict=verdict,
                fork_roles=roles,
                fork_outcome="ok",
                fork_note=(
                    f"fork finished in {latency}s "
                    f"(actions: {','.join(handle.actions) or '-'})"
                ),
            )
        except Exception as exc:  # settle is best-effort
            logger.warning("[mayo-council] settle fork %s failed: %s", vid, exc)
            with contextlib.suppress(Exception):  # best-effort
                council.amend_fork(
                    data_dir,
                    vid,
                    fork_status="failed",
                    fork_outcome="settle_error",
                    fork_note=(
                        f"settle fork failed ({exc}) — deterministic verdict stands"
                    ),
                )

    def _fail_pending(data_dir: Path, session_id: str, note: str) -> None:
        """Amend ALL pending items of a session to failed (no token /
        no capability this turn). Best-effort, never raises."""
        with _PENDING_LOCK:
            items = list(_PENDING.get(session_id) or [])
            _PENDING[session_id] = []
        for item in items:
            try:
                council.amend_fork(
                    data_dir,
                    item["verdict_id"],
                    fork_status="failed",
                    fork_outcome="no_token",
                    fork_note=note,
                )
            except Exception:
                continue

    # Static anchor: a second layer, not load-bearing; if registering
    # it fails, the plugin still runs.
    try:
        ctx.register_system_prompt_section("mayo-council-gate", _COUNCIL_ANCHOR)
    except Exception as exc:
        logger.warning("[mayo-council] system prompt anchor skipped: %s", exc)

    # Curation nudge: pre_llm_call injects the council reminder
    # once per session when the user message asks for feed curation.
    # Fail-soft when the hook surface is absent.
    try:
        ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    except Exception as exc:
        logger.warning("[mayo-council] pre_llm_call hook skipped: %s", exc)

    # Fork hook: post_llm_call carries the turn's
    # side_question_token. Fail-soft when the hook surface is absent.
    try:
        ctx.register_hook("post_llm_call", _on_post_llm_call)
    except Exception as exc:
        logger.warning("[mayo-council] post_llm_call hook skipped: %s", exc)
