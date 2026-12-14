"""mayo-observe engine — enforcement point (PEP) + grant recording.

The ``pre_tool_call`` flow (Hermes calls it for EVERY tool call):
  broken policy / failed ledger -> BLOCK (fail-closed)
  policy.enabled=false -> ALLOW (module switched off in config)
  decision allow -> ALLOW
  decision deny -> BLOCK (hard; a grant cannot open a deny)
  decision ask + live grant -> ALLOW (grant: exact call hash + TTL)
  decision ask without grant -> BLOCK (ask means block; NEVER
  "approve").

  WHY NEVER "approve": ``hermes -z`` is an unattended one-shot —
  gateway admission sets ``unattended=True``, so the core approval
  gate returns ``approved`` on its first line, BEFORE checking
  ``approvals.single_query_mode`` (default deny) and BEFORE the
  ``fail_closed_when_no_human`` that ``request_tool_approval`` asks
  for. In -z, an ``approve`` from this plugin would be a silent
  auto-approve for every ask tier. ``single_query_mode: deny`` does
  not apply in -z because -z is not -q (single-query); -z is the
  one-shot auto-approve contract. The plugin host also cannot
  distinguish -z from an interactive session (gateway env, hook
  kwargs carry no finite/unattended flag), so the only correct guard
  is to never ask the built-in gate to decide anything. The price:
  in interactive sessions a human cannot approve through the gate
  card either — grants go only through ``grant_cli.py`` (run by a
  human over SSH, not an agent tool). That trade-off is deliberate.

The ``post_approval_response`` flow (observer; a human already
decided at the built-in gate): when the pattern_key belongs to this
plugin and the choice is once/session/always, store a grant (tool,
full call_hash, TTL from the choice). This is only a fallback in case
the core gate is fixed one day; the main grant path is
``grant_cli.py``. The agent can NEVER approve its own request — there
is no grant path from a tool.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from .audit import AuditLog, AuditError
from .ledger import LOOP_BLOCK_REASON_PREFIX, Ledger, LedgerError
from .lessons import LessonStore, LessonError
from .policy import (
    GRANT_TTL_BY_CHOICE,
    Policy,
    PolicyError,
    arg_names,
    call_hash,
    overwrite_skeleton_reason,
    patch_overwrite_reason,
    resolve_write_path,
)

# Plugin version in force — recorded in every ledger/audit row
# (item 10). MUST match plugin.yaml (pinned by tests).
PLUGIN_VERSION = "0.3.20"

logger = logging.getLogger(__name__)

RULE_KEY_PREFIX = "mayo-observe"

# "ingat ya" forced loop: after a built-in-memory deny, ALL other tools
# are held until `memory_remember` is called (see _remember_loop).
# Escape: memory_remember itself (saving), plus
# tool_describe + tool_search — the path PROVEN live (the agent
# learns the memory_remember schema via describe, then remembers).
# Cap: max 5 loop blocks per episode, then release (fail-open).
LOOP_ESCAPE_TOOLS = frozenset({"memory_remember", "tool_describe", "tool_search"})
LOOP_MAX_BLOCKS = 5
LOOP_ECHO_MAX_CHARS = 400


def _summarize_denied_args(args: Any) -> str:
    """Compact summary of the `memory` arguments a built-in-memory deny
    refused (max LOOP_ECHO_MAX_CHARS) — echoed in the loop block message
    so the agent need not remember its own content. In-memory only
    (engine `_loop_echo`); the agent itself already wrote the content
    in the same session, so there is no new disclosure."""
    try:
        text = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:
        return ""
    if len(text) > LOOP_ECHO_MAX_CHARS:
        text = text[:LOOP_ECHO_MAX_CHARS] + "…"
    return text


def _data_dir(plugin_dir: Path) -> Path:
    """Sanctioned plugin-data dir (survives plugin update/remove);
    fallback to plugin-local data/ if the helper is unavailable.
    (Coordinator fix — same pattern as mayo-executor.)"""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir("mayo-observe")
    except Exception:
        fallback = plugin_dir / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


class Engine:
    def __init__(self, plugin_dir: str | Path):
        self.plugin_dir = Path(plugin_dir)
        self.policy_path = self.plugin_dir / "policy.json"
        self.db_path = _data_dir(self.plugin_dir) / "mayo-observe.db"
        # SEPARATE store per module (rule F): audit and lessons
        # have their own file, connection, and failure path; one failing
        # does not touch the approval-module ledger or other modules.
        self.audit_db_path = _data_dir(self.plugin_dir) / "mayo-observe-audit.db"
        self.lessons_db_path = _data_dir(self.plugin_dir) / "mayo-observe-lessons.db"
        self._policy: Policy | None = None
        self._policy_error: str | None = None
        self._ledger: Ledger | None = None
        self._ledger_error: str | None = None
        self._audit: AuditLog | None = None
        self._audit_error: str | None = None
        self._lessons: LessonStore | None = None
        self._lessons_error: str | None = None
        # Content echo of the `memory` call a built-in-memory deny refused,
        # per session — IN-MEMORY only. The durable part (loop episode
        # active or not) is derived from the decisions table (see
        # Ledger.pending_remember_state); if the process restarts, the echo
        # is lost and the loop message falls back to the generic shape
        # ("with the same content"), enforcement keeps working.
        self._loop_echo: dict[str, str] = {}
        self._load_policy()
        self._load_ledger()

    # -- boot ---------------------------------------------------------------
    def _load_policy(self) -> None:
        try:
            self._policy = Policy(self.policy_path)
            self._policy_error = None
        except PolicyError as exc:
            self._policy = None
            self._policy_error = str(exc)
            logger.warning("mayo-observe: %s", exc)

    def _load_ledger(self) -> None:
        try:
            self._ledger = Ledger(self.db_path)
            self._ledger_error = None
        except LedgerError as exc:
            self._ledger = None
            self._ledger_error = str(exc)
            logger.warning("mayo-observe: %s", exc)

    def _policy_or_raise(self) -> Policy:
        if self._policy is None:
            self._load_policy()
        if self._policy is None:
            raise PolicyError(self._policy_error or "policy unavailable")
        try:
            self._policy.maybe_reload()
        except PolicyError:
            self._policy = None
            raise
        return self._policy

    def _ledger_or_raise(self) -> Ledger:
        if self._ledger is None:
            self._load_ledger()
        if self._ledger is None:
            raise LedgerError(self._ledger_error or "ledger unavailable")
        return self._ledger

    # -- modules: on/off + separate loaders ---------------------------
    def module_enabled(self, name: str) -> bool:
        """On/off per module from the 'modules' key in policy.json.

        Default ON when the key/module is absent. A switched-off module:
        its tools refuse with a clear message (not silently). The approval
        module (policy) does NOT go through here — it is switched off via
        the 'enabled' key (kill-switch).
        """
        try:
            policy = self._policy_or_raise()
        except PolicyError:
            return True  # broken policy -> fail-closed elsewhere;
            # here, do not block the message
        mods = policy.data.get("modules")
        if not isinstance(mods, dict):
            return True
        return bool(mods.get(name, True))

    def _audit_or_raise(self) -> AuditLog:
        """Audit loader — separate from the decision ledger (own file
        and error path)."""
        if self._audit is None:
            try:
                self._audit = AuditLog(self.audit_db_path)
                self._audit_error = None
            except AuditError as exc:
                self._audit = None
                self._audit_error = str(exc)
                logger.warning("mayo-observe: audit %s", exc)
        if self._audit is None:
            raise AuditError(self._audit_error or "audit log unavailable")
        return self._audit

    def _lessons_or_raise(self) -> LessonStore:
        """Lesson loader — SEPARATE from ledger + audit (own file + error)."""
        if self._lessons is None:
            try:
                self._lessons = LessonStore(self.lessons_db_path)
                self._lessons_error = None
            except LessonError as exc:
                self._lessons = None
                self._lessons_error = str(exc)
                logger.warning("mayo-observe: lessons %s", exc)
        if self._lessons is None:
            raise LessonError(self._lessons_error or "lesson store unavailable")
        return self._lessons

    # -- rule_key -----------------------------------------------------------
    def rule_key_for(self, tool_name: str, chash: str) -> str:
        """rule_key binds the exact call hash + a TTL window.

        Window = floor(now / default_ttl): a stored built-in '[a]lways'
        entry in the Hermes allowlist expires when the window rolls, so
        the plugin TTL still applies even if a human chose 'always'.
        The grant store itself is authoritative (explicit expires).
        """
        policy = self._policy_or_raise()
        window = int(time.time() // max(1, policy.default_ttl))
        return f"{RULE_KEY_PREFIX}:{tool_name}:{chash}:{window}"

    @staticmethod
    def parse_rule_key(rule_key: str) -> tuple[str, str] | None:
        """'mayo-observe:<tool>:<call_hash64>:<window>' -> (tool, call_hash)."""
        if not isinstance(rule_key, str):
            return None
        parts = rule_key.split(":")
        if len(parts) != 4 or parts[0] != RULE_KEY_PREFIX:
            return None
        tool, chash = parts[1], parts[2]
        if (
            not tool
            or len(chash) != 64
            or any(c not in "0123456789abcdef" for c in chash)
        ):
            return None
        return (tool, chash)

    def _audit_append_best_effort(
        self,
        *,
        kind: str,
        tool: str = "",
        session_id: str = "",
        args_hash: str = "",
        outcome: str = "info",
        note: str = "",
        ref: str = "",
    ) -> None:
        """Best-effort audit auto-append (audit is no longer
        manual-only for important decisions).

        Called for: deny (including ask→block), grant (given),
        grant_used (allow via a live grant). Ordinary allows are NOT
        appended (volume: every tool call; ledger decisions record them).
        An audit failure NEVER fails the turn or changes the decision
        (fail-soft, per the audit.py contract). An explicitly disabled
        audit module (modules.audit_log=false) is respected: no
        automatic append."""
        try:
            if not self.module_enabled("audit_log"):
                return
            log = self._audit_or_raise()
            log.append(
                kind=kind,
                tool=tool,
                session_id=session_id,
                args_hash=args_hash,
                outcome=outcome,
                note=note,
                ref=ref,
            )
        except Exception as exc:  # audit fail-soft by design
            logger.warning(
                "mayo-observe: auto-audit %s failed (%r); turn continues", kind, exc
            )

    def _is_first_tool_call(self, session_id: str, ledger: Ledger) -> bool:
        """True if no OTHER tool call has been decided for this session yet.

         (tool_describe first-call gate): source of truth = the
        decisions table (durable — survives a gateway restart;
        in-memory state would be wrong after a mid-session restart).
        Empty session_id = unknown session identity -> gate skipped
        (False): this gate is about habit, not a security boundary —
        fail-open here is safer than blocking a legitimate describe in a
        context without session_id. Counted BEFORE the current decision
        is appended (see decide).

         (tightening): ONLY NON-``tool_describe`` decisions count —
        the describe deny itself does NOT open the next describe.
        counted ALL decisions, so a recorded first-call deny then a
        repeated describe directly ALLOWed (one-shot gate); live use
        proved the agent exploits that hole (': deny then 1x allow
        without ``tool_search`` first). Now describe is allowed only
        after one OTHER tool call is decided (allow OR deny — the agent
        has tried something besides describe).
        sesuatu selain describe).
        """
        if not session_id:
            return False
        return ledger.count_non_describe_decisions_for_session(session_id) == 0

    # -- "ingat ya" forced loop --------------------------------------
    @staticmethod
    def _tool_call_names(args: Any) -> set[str] | None:
        """Tool names inside a `tool_call` batch ({name, arguments});
        None if the shape is not a readable batch list."""
        if not isinstance(args, dict):
            return None
        calls = args.get("calls")
        if not isinstance(calls, list):
            return None
        names: set[str] = set()
        for entry in calls:
            if not isinstance(entry, dict):
                return None
            name = entry.get("name")
            if not isinstance(name, str):
                return None
            names.add(name)
        return names

    @staticmethod
    def _tool_call_entry_args(args: Any, wanted: str) -> dict[str, Any] | None:
        """Arguments of the first `wanted` entry in a `tool_call` batch;
        None if absent."""
        if not isinstance(args, dict):
            return None
        calls = args.get("calls")
        if not isinstance(calls, list):
            return None
        for entry in calls:
            if isinstance(entry, dict) and entry.get("name") == wanted:
                inner = entry.get("arguments")
                return inner if isinstance(inner, dict) else {}
        return None

    @staticmethod
    def _tool_call_all_entry_args(args: Any, wanted: str) -> list[dict[str, Any]]:
        """Arguments of ALL `wanted` entries in a `tool_call` batch
                (array form only); [] if absent / not a readable batch.

        The skeleton-overwrite guard must
                check EVERY write_file/patch entry inside the batch, not
                only direct calls — one batch can carry several writes.
                String-form `calls` (line 55, authority) is NOT read
                here: `_tool_call_names` returns None for it, so the
                guard fails open for string-form (the bridge rejects
                every string-form seen live so far).
        """
        if not isinstance(args, dict):
            return []
        calls = args.get("calls")
        if not isinstance(calls, list):
            return []
        out: list[dict[str, Any]] = []
        for entry in calls:
            if isinstance(entry, dict) and entry.get("name") == wanted:
                inner = entry.get("arguments")
                out.append(inner if isinstance(inner, dict) else {})
        return out

    def _is_loop_escape(self, tool_name: str, args: Any) -> bool:
        """True if this call MAY run while a loop episode is active:
        `memory_remember` (saving — clears the episode),
        `tool_describe` / `tool_search` (the path: learn the schema first),
        or a `tool_call` batch containing `memory_remember` / holding
        only escape tools. A mixed batch WITHOUT `memory_remember`
        stays held."""
        if tool_name in LOOP_ESCAPE_TOOLS:
            return True
        if tool_name == "tool_call":
            names = self._tool_call_names(args)
            if names is None:
                return False
            if "memory_remember" in names:
                return True
            return bool(names) and names <= LOOP_ESCAPE_TOOLS
        return False

    def _remember_loop(
        self,
        tool_name: str,
        args: Any,
        session_id: str,
        ledger: Ledger,
    ) -> tuple[dict[str, Any] | None, bool]:
        """The "ingat ya" forced loop. -> (block, armed).

        Basis: the official hook catalog
        (`references/hermes-boleh-tidak-boleh-disentuh.md`): `pre_tool_call`
        is the only hook that can block (588); no hook filters/hides
        tools from the agent list — the toolset is a session property
        that must not change mid-session (279-281), `check_fn` is only
        reachability/opt-in (90), `pre_api_request` returns are ignored
        (543).

        `armed` True = the session is in a loop episode (built-in-memory
        deny not yet retried, under the cap) — decide uses it for the
        synthetic loop-clear row on a `tool_call` batch (allow branch).
        Loop blocks are recorded in decisions with a reason prefixed by
        LOOP_BLOCK_REASON_PREFIX (not the built-in-memory deny reason) + audit.
        """
        if not session_id:
            return None, False
        deny_id, loop_blocks = ledger.pending_remember_state(session_id)
        if deny_id is None:
            return None, False
        if loop_blocks >= LOOP_MAX_BLOCKS:
            # Cap: release (fail-open). The episode stays "pending" by
            # derivation, but enforcement stops — the agent already got
            # 5 explicit orders; the loop must not burn turns endlessly.
            # A NEW built-in-memory deny opens a new episode (count
            # restarts from 0).
            return None, False
        if self._is_loop_escape(tool_name, args):
            return None, True
        reason = (
            f"{LOOP_BLOCK_REASON_PREFIX} built-in memory refusal "
            f"not yet retried via memory_remember — tool "
            f"'{tool_name}' held"
        )
        chash = call_hash(tool_name, args)
        ledger.append_decision(
            session_id=session_id,
            tool=tool_name,
            plugin_version=PLUGIN_VERSION,
            arg_names=arg_names(args),
            args_hash=chash,
            decision="deny",
            tier="write_local",
            reason=reason,
        )
        self._audit_append_best_effort(
            kind="deny",
            tool=tool_name,
            session_id=session_id,
            args_hash=chash,
            outcome="denied",
            note=reason,
        )
        echo = self._loop_echo.get(session_id, "")
        echo_part = (
            f" The refused content was: {echo}"
            if echo
            else " with the same content as the refused memory call"
        )
        return {
            "action": "block",
            "message": (
                "BLOCKED by mayo-observe [write_local] (loop ingat-ya): "
                "the 'ingat ya' save is NOT done yet — "
                "the earlier memory call was refused and not yet repeated "
                "via memory_remember. Call the 'memory_remember' tool "
                f"NOW{echo_part}; do NOT call another tool first, "
                "do NOT answer yet. (tool "
                f"'{tool_name}' is held until memory_remember "
                "is called.)"
            ),
        }, True

    def _check_overwrite_skeleton(self, policy: Policy, args: Any) -> str | None:
        """Deny reason, or None (not a skeleton overwrite / fail-open).

        Reads the old file from disk — the ONLY I/O here (the enforcer
        already does I/O to ledger/audit; policy stays pure). Fail-open:
        file absent / unreadable (any OSError, including a directory
        path) -> None (allow, do not block on uncertainty). Arguments
        not a dict / no `content` string / no `path` -> None. The pure
        decision lives in policy.overwrite_skeleton_reason.
        """
        if not isinstance(args, dict):
            return None
        content = args.get("content")
        if not isinstance(content, str):
            return None
        path = resolve_write_path(args.get("path"))
        if path is None:
            return None
        try:
            with open(path, "rb") as fh:
                old = fh.read()
        except OSError:
            return None
        return overwrite_skeleton_reason(old, content)

    def _check_overwrite_patch(self, policy: Policy, args: Any) -> str | None:
        """Deny reason for `patch`, or None (not a
                skeleton overwrite / fail-open / uncomputed shape).

        A patch replacing the ENTIRE contents of a
                complete file with a skeleton is the same overwrite as
                `write_file` — only the path differs. Post-patch content
                is computed in policy.patch_overwrite_reason (pure). The
                V4A patch shape (`patch` argument as a blob) -> None: its
                result cannot be computed reliably here (a recorded
                residual, not a blind deny).
        """
        if not isinstance(args, dict):
            return None
        path = resolve_write_path(args.get("path"))
        if path is None:
            return None
        try:
            with open(path, "rb") as fh:
                old = fh.read()
        except OSError:
            return None
        return patch_overwrite_reason(
            old,
            args.get("old_string"),
            args.get("new_string"),
            replace_all=bool(args.get("replace_all", False)),
        )

    def _overwrite_reason_for(
        self, policy: Policy, tool_name: str, args: Any
    ) -> str | None:
        """Deny reason for a write call of any shape, or None.
        Skeleton-overwrite guard dispatcher:

        - direct `write_file` -> check new content vs the old file.
        - direct `patch` -> check POST-patch content vs the old file.
        - `tool_call` (array-form batch) -> check EVERY write_file/patch
          entry inside; the first triggering entry wins.
          String-form `calls` is not read (authority, line 55).
        """
        if tool_name == "write_file":
            return self._check_overwrite_skeleton(policy, args)
        if tool_name == "patch":
            return self._check_overwrite_patch(policy, args)
        if tool_name == "tool_call":
            for inner in self._tool_call_all_entry_args(args, "write_file"):
                reason = self._check_overwrite_skeleton(policy, inner)
                if reason is not None:
                    return reason
            for inner in self._tool_call_all_entry_args(args, "patch"):
                reason = self._check_overwrite_patch(policy, inner)
                if reason is not None:
                    return reason
        return None

    # -- pre_tool_call ------------------------------------------------------
    def decide(
        self,
        tool_name: str,
        args: Any,
        session_id: str = "",
        task_id: str = "",
        _hook_kwargs: dict | None = None,
    ) -> dict[str, Any] | None:
        """Return None = proceed; a {"action": "block",...} dict = hold.

        NEVER returns {"action": "approve"} (ask-means-block): the built-in
        gate auto-approves in -z (unattended/yolo), so "approve" equals
        allow without a human. The only way through for an "ask" decision
        is a live manual grant (grant_cli.py / human approval).
        NEVER raises: any oversight failure -> block (fail-closed).
        """
        # Turn context (-z/cron vs interactive) CANNOT be detected here:
        # the plugin host uses the gateway env (not the -z env) and hook
        # kwargs carry no finite/unattended flag (middleware_trace empty).
        # See the mayo-observe leak note (b) in the module docstring.
        try:
            policy = self._policy_or_raise()
            ledger = self._ledger_or_raise()
        except (PolicyError, LedgerError) as exc:
            return {
                "action": "block",
                "message": (
                    f"BLOCKED by mayo-observe: oversight failed ({exc}); fail-closed."
                ),
            }
        try:
            # "ingat ya" forced loop — BEFORE classify. The episode is
            # armed by a built-in-memory deny (see the deny branch below);
            # while the episode is active, non-escape calls are held here
            # and NEVER reach classify (so they add no second built-in-memory
            # deny and spend no grant). The kill-switch is respected:
            # policy.enabled=false switches the loop off (classify then
            # allows everything).
            loop_block: dict[str, Any] | None = None
            loop_armed = False
            if policy.enabled:
                loop_block, loop_armed = self._remember_loop(
                    tool_name, args, session_id, ledger
                )
            if loop_block is not None:
                return loop_block
            # counted BEFORE the current decision is appended:
            # 0 NON-describe decisions = the agent has not tried another
            # tool in this session (the describe deny itself does not
            # open the next describe).
            # Count failure -> LedgerError -> block (fail-closed, below);
            # the gate never fails open silently.
            is_first = self._is_first_tool_call(session_id, ledger)
            verdict = policy.classify(tool_name, args, is_first_tool_call=is_first)
            # skeleton-overwrite guard (line 45, C-contam root):
            # a hard deny (like the built-in-memory deny / skill-attack
            # guard — a grant CANNOT open it) when a write overwrites a
            # complete file with an empty skeleton.
            # Deny > ask > allow: this override runs even when classify
            # gives allow OR ask (e.g. write_scope outside the root) but
            # does NOT override an existing deny (the old deny reason wins,
            # e.g. the skill-attack guard / a sensitive path).
            # The guard now covers ALL write paths: direct `write_file`,
            # a `patch` replacing the whole contents, and write_file/patch
            # entries inside a `tool_call` batch (array-form). A small
            # surgical `patch` still passes (by design — only a patch whose
            # end result is a skeleton is refused). policy.enabled=false
            # (kill-switch) switches this guard off too.
            if (
                verdict["decision"] != "deny"
                and tool_name in ("write_file", "patch", "tool_call")
                and policy.enabled
            ):
                ow_reason = self._overwrite_reason_for(policy, tool_name, args)
                if ow_reason is not None:
                    if not policy.guard_enabled("overwrite_skeleton"):
                        # guard switched off by a human -> falls back to the
                        # base tier, but recorded in the trail (reason + guards_off).
                        verdict["guards_off"] = [
                            *verdict.get("guards_off", []),
                            "overwrite_skeleton",
                        ]
                        verdict["reason"] = (
                            verdict["reason"]
                            + " (guard OFF skipped: overwrite_skeleton)"
                        )
                    else:
                        verdict = {
                            "decision": "deny",
                            "tier": verdict["tier"],
                            "reason": ow_reason,
                            "guards_off": verdict.get("guards_off", []),
                            "overwrite_deny": True,
                        }
            chash = call_hash(tool_name, args)
            names = arg_names(args)
            decision = verdict["decision"]
            if decision == "allow":
                ledger.append_decision(
                    session_id=session_id,
                    tool=tool_name,
                    plugin_version=PLUGIN_VERSION,
                    arg_names=names,
                    args_hash=chash,
                    decision="allow",
                    tier=verdict["tier"],
                    reason=verdict["reason"],
                )
                # Smart auto-approve (0.3.16): every standing-rule
                # allow is ALSO an audit-log entry (decision + tier +
                # rule in the reason), not only a ledger row.
                if verdict.get("auto_rule"):
                    self._audit_append_best_effort(
                        kind="auto_approve",
                        tool=tool_name,
                        session_id=session_id,
                        args_hash=chash,
                        outcome="ok",
                        note=f"tier={verdict['tier']} {verdict['reason']}",
                    )
                # Direct `memory_remember` clears the loop episode
                # (this allow row is what the pending derivation sees)
                # + drops the content echo.
                if tool_name == "memory_remember":
                    self._loop_echo.pop(session_id, None)
                elif loop_armed and tool_name == "tool_call":
                    # A `tool_call` batch containing `memory_remember`:
                    # decide records only ONE row (tool_call), so the
                    # pending derivation would never see memory_remember —
                    # record a synthetic allow row for the call inside
                    # that batch (loop-clear reason, not a false claim:
                    # this batch really was allowed and holds
                    # memory_remember).
                    inner = self._tool_call_entry_args(args, "memory_remember")
                    if inner is not None:
                        ledger.append_decision(
                            session_id=session_id,
                            tool="memory_remember",
                            plugin_version=PLUGIN_VERSION,
                            arg_names=arg_names(inner),
                            args_hash=call_hash("memory_remember", inner),
                            decision="allow",
                            tier=verdict["tier"],
                            reason="allow via tool_call batch (loop-clear)",
                        )
                        self._loop_echo.pop(session_id, None)
                return None
            if decision == "deny":
                ledger.append_decision(
                    session_id=session_id,
                    tool=tool_name,
                    plugin_version=PLUGIN_VERSION,
                    arg_names=names,
                    args_hash=chash,
                    decision="deny",
                    tier=verdict["tier"],
                    reason=verdict["reason"],
                )
                # denies are auto-recorded in audit (not manual-only).
                self._audit_append_best_effort(
                    kind="deny",
                    tool=tool_name,
                    session_id=session_id,
                    args_hash=chash,
                    outcome="denied",
                    note=verdict["reason"],
                )
                # A built-in-memory deny (built-in `memory` tool) is
                # recovered by the agent ITSELF — retry NOW with the
                # right tool. The block message orders that explicitly
                # and does not use the generic "ask a human to run it
                # manually if needed" suffix (that suffix is what the
                # agent read in / as "ask a human", then gave up
                # without retrying). The ledger deny reason is unchanged.
                retry_tool = verdict.get("retry_tool")
                if isinstance(retry_tool, str) and retry_tool:
                    # A built-in-memory deny arms the loop episode:
                    # save the refused-content echo (in-memory only)
                    # for the next loop block message.
                    if retry_tool == "memory_remember" and session_id:
                        self._loop_echo[session_id] = _summarize_denied_args(args)
                    return {
                        "action": "block",
                        "message": f"BLOCKED by mayo-observe [{verdict['tier']}] "
                        f"[mayo-policy:deny]: {verdict['reason']} "
                        f"(tool '{tool_name}'). Recovery: retry NOW with "
                        f"tool '{retry_tool}' — call it directly with the "
                        f"same content; do NOT ask a human to run it "
                        f"manually, do NOT give up, do NOT answer yet.",
                    }
                # A first-call tool_describe deny is recovered by the
                # agent ITSELF (tool_search / call directly first); the
                # block message does NOT order asking a human. Its deny
                # reason also states a repeated describe is refused too —
                # and the gate really works that way (a describe deny
                # does not open the next describe).
                if verdict.get("first_call_deny"):
                    return {
                        "action": "block",
                        "message": f"BLOCKED by mayo-observe [{verdict['tier']}] "
                        f"[mayo-policy:deny]: {verdict['reason']} "
                        f"(tool '{tool_name}').",
                    }
                # A skeleton-overwrite deny is recovered by the agent
                # ITSELF (patch / ask the user) — the block message does
                # NOT order asking a human to run it manually: its deny
                # reason already carries full instructions (precedent: the
                # first-call deny above; lesson: the generic "ask a
                # human..." suffix is read by the agent as "give up
                # without retrying").
                if verdict.get("overwrite_deny"):
                    return {
                        "action": "block",
                        "message": f"BLOCKED by mayo-observe [{verdict['tier']}] "
                        f"[mayo-policy:deny]: {verdict['reason']} "
                        f"(tool '{tool_name}').",
                    }
                return {
                    "action": "block",
                    "message": f"BLOCKED by mayo-observe [{verdict['tier']}] "
                    f"[mayo-policy:deny]: {verdict['reason']} "
                    f"(tool '{tool_name}'). This is a deny: no grant can "
                    f"open it. Recovery: change the call (safer tool, "
                    f"path, or arguments) or tell the user plainly it "
                    f"cannot be done this way.",
                }
            # ask: a live grant for this exact call? (A grant means a
            # human has ALREADY approved this call — it still applies
            # even with no human in this session.)
            grant = ledger.find_live_grant(tool_name, chash)
            if grant is not None:
                grant_reason = (
                    f"live grant (choice={grant['choice']}, "
                    f"expires in {int(grant['expires'] - time.time())}s)"
                )
                ledger.append_decision(
                    session_id=session_id,
                    tool=tool_name,
                    plugin_version=PLUGIN_VERSION,
                    arg_names=names,
                    args_hash=chash,
                    decision="allow",
                    tier=verdict["tier"],
                    reason=grant_reason,
                )
                # grant use is auto-recorded in audit.
                self._audit_append_best_effort(
                    kind="grant_used",
                    tool=tool_name,
                    session_id=session_id,
                    args_hash=chash,
                    outcome="ok",
                    note=grant_reason,
                )
                return None
            # ask WITHOUT a grant -> BLOCK. "approve" to the built-in gate
            # is NEVER returned (ask-means-block): in -z that gate
            # auto-approves silently (unattended/yolo), so approve ~= allow.
            # A human gives a grant via grant_cli.py, then the agent
            # repeats the exact same call.
            # This message is READ BY THE AGENT (tool result) — so it
            # must NOT contain a hash / grant_cli.py command anymore. The
            # grant-hash leak incident proved it: the agent pasted that
            # hash + command verbatim into its answer to the user
            # ("Hash grant yang perlu Anda jalankan lewat
            # `grant_cli.py grant --tool... --hash ...`"). The hash stays
            # recorded in ledger/audit (DB, operator only) + the rule_key
            # below; the operator takes the grant command from the queue
            # (`grants --summary` / `grant show`), not from this text.
            # rule_key is STILL returned as a dict key (not text): it is
            # metadata for the Hermes allowlist machinery, and live
            # evidence (state.db) shows the tool result the agent sees
            # holds only {"error": message} — without rule_key. If Hermes
            # ever serializes the whole dict to the agent, this rule_key
            # leaks — see the limit in the REPORT.
            rule_key = self.rule_key_for(tool_name, chash)
            ledger.append_decision(
                session_id=session_id,
                tool=tool_name,
                plugin_version=PLUGIN_VERSION,
                arg_names=names,
                args_hash=chash,
                decision="deny",
                tier=verdict["tier"],
                reason=f"ask→block: {verdict['reason']} "
                "(built-in gate auto-approves in -z; "
                "needs a manual grant)",
                rule_key=rule_key,
            )
            # ask→block is auto-recorded in audit (not manual-only).
            self._audit_append_best_effort(
                kind="deny",
                tool=tool_name,
                session_id=session_id,
                args_hash=chash,
                outcome="denied",
                note=f"ask→block: {verdict['reason']}",
                ref=rule_key,
            )
            return {
                "action": "block",
                "message": f"BLOCKED by mayo-observe [{verdict['tier']}] "
                f"[mayo-policy:ask]: {verdict['reason']} "
                f"(tool '{tool_name}'). This effectful/sensitive call needs "
                f"a human grant — the built-in approval gate is NOT used "
                f"(it auto-approves in -z). Safe classes are auto-approved "
                f"by standing rules; this call is not in one. THIS call has "
                f"no live grant yet: if one existed, the call would simply "
                f"be allowed (no activation step). A permission request for "
                f"this call has been recorded for the operator. A grant a "
                f"human has ALREADY given (see observe_grant_list: "
                f"choice=manual, not expired) applies immediately — repeat "
                f"the exact same call and it is allowed; a grant never "
                f"opens a deny-tier call. You do not need to — and cannot — "
                f"run any command for this. Recovery: continue other work "
                f"that does not need this call, or tell the user in plain "
                f"language that permission for this call is being "
                f"requested, then repeat the same call once granted.",
                "rule_key": rule_key,
            }
        except LedgerError as exc:
            return {
                "action": "block",
                "message": (
                    f"BLOCKED by mayo-observe [mayo-policy:deny]: ledger failed "
                    f"({exc}); fail-closed. Recovery: operator checks "
                    f"the observe ledger DB on the host."
                ),
            }
        except Exception as exc:  # oversight failure = block
            logger.warning("mayo-observe: decide failed (%r); fail-closed", exc)
            return {
                "action": "block",
                "message": (
                    f"BLOCKED by mayo-observe [mayo-policy:deny]: policy check "
                    f"error ({type(exc).__name__}); fail-closed. "
                    f"Recovery: operator checks observe_status/logs."
                ),
            }

    def explain(self, tool_name: str, args: Any) -> dict[str, Any]:
        """Classification dry-run (no ledger write, no argument-value echo).

        This dry-run has NO session context, so the tool_describe
                first-call gate is not applied here (is_first_tool_call
                defaults False) — an explain result for tool_describe can
                be "allow" while the first live call is refused; that is
                deliberate, not a bug: explain answers "may this tool run?",
                not "may it run NOW?".
        """
        try:
            policy = self._policy_or_raise()
        except PolicyError as exc:
            return {
                "tool": tool_name,
                "tier": "unknown",
                "decision": "deny",
                "reason": f"policy unavailable ({exc}); fail-closed",
                "call_hash": call_hash(tool_name, args),
            }
        verdict = policy.classify(tool_name, args)
        return {
            "tool": tool_name,
            "tier": verdict["tier"],
            "decision": verdict["decision"],
            "reason": verdict["reason"],
            "guards_off": verdict.get("guards_off", []),
            "auto_rule": verdict.get("auto_rule"),
            "call_hash": call_hash(tool_name, args),
        }

    # -- post_approval_response ---------------------------------------------
    def on_approval_response(
        self, pattern_key: str = "", choice: str = "", **kwargs: Any
    ) -> None:
        """Record grants only from human decisions at the built-in gate.

        Since v0.2.0 this is only a fallback: the engine never asks the
        built-in gate to decide anymore (ask→block), so this hook
        practically never fires — unless core one day fixes the gate.
        The main grant path is grant_cli.py (human via SSH).

        pattern_key shape 'plugin_rule:mayo-observe:<tool>:<hash>:<window>'.
        choice: once|session|always -> grant; deny/timeout/etc -> no grant.
        """
        if not isinstance(pattern_key, str) or not pattern_key.startswith(
            "plugin_rule:"
        ):
            return
        parsed = self.parse_rule_key(pattern_key[len("plugin_rule:") :])
        if parsed is None:
            return
        tool, chash = parsed
        if choice not in GRANT_TTL_BY_CHOICE:
            return  # deny / timeout / transport_* -> no grant
        try:
            ledger = self._ledger_or_raise()
            ttl = GRANT_TTL_BY_CHOICE[choice]
            ledger.grant(
                tool=tool,
                call_hash=chash,
                choice=choice,
                rule_key=pattern_key[len("plugin_rule:") :],
                ttl_seconds=ttl,
            )
            ledger.append_decision(
                session_id=str(kwargs.get("session_key", "")),
                tool=tool,
                arg_names="",
                args_hash=chash,
                plugin_version=PLUGIN_VERSION,
                decision="granted",
                tier="grant",
                reason=f"human approval choice={choice}, TTL {ttl}s",
                rule_key=pattern_key[len("plugin_rule:") :],
            )
            # given grants are auto-recorded in audit.
            self._audit_append_best_effort(
                kind="grant",
                tool=tool,
                session_id=str(kwargs.get("session_key", "")),
                args_hash=chash,
                outcome="ok",
                note=f"human approval choice={choice}, TTL {ttl}s",
                ref=pattern_key[len("plugin_rule:") :],
            )
        except LedgerError as exc:
            logger.warning("mayo-observe: failed to save grant (%s)", exc)
        except Exception as exc:  # observer; do not disturb the turn
            logger.warning("mayo-observe: on_approval_response failed (%r)", exc)
