"""Hooks for mayo-executor. All callbacks are observers first: they never
raise (fail-soft — a broken hook must not wedge the agent), and only two
return values steer the run:

- pre_tool_call: BLOCK an identical tool call whose circuit breaker tripped.
- pre_verify: CONTINUE (one-shot) when the turn claims completion without
  evidence or with failing gates (receipt gate).
- pre_llm_call: inject short context only when there is something to say
  (intake protocol, retraction, escalation, resume). Silence is
  otherwise the frugal default.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time

from .autostart import autostart_context, looks_like_vague_task
from .dates import d32_check, d32_continue_message, date_line, is_date_relevant
from .executor import PLUGIN_VERSION, claims_completion

logger = logging.getLogger(__name__)


def is_ask_block_text(text: str) -> bool:
    """Ask-vs-deny discrimination for a policy block message (M3).

    Primary signal is the structured code mayo-observe stamps on
    every block message: ``[mayo-policy:ask]`` means a human grant
    can open this exact call; ``[mayo-policy:deny]`` means no grant
    ever can. Legacy text markers stay as fallback for messages
    from an older observe during a deploy window. Wording changes
    in observe must keep the code; that is the contract
    (docs/plugin-contracts.md).
    """
    if not text:
        return False
    if "[mayo-policy:ask]" in text:
        return True
    if "[mayo-policy:deny]" in text:
        return False
    return "-> ask" in text or "ask\u2192block" in text or "grant_cli.py grant" in text


# a completion claim naming an artifact/recording — a false-done
# shape that must be backed by tool evidence even with no active task.
_ARTIFACT_CLAIM_RE = re.compile(
    r"\b(tersimpan|tercatat|dicatat|sudah ditulis|sudah disimpan|"
    r"sudah dibuat|berkas|file)\b",
    re.IGNORECASE,
)
# A past-artifact claim without the word "selesai" ("File X sudah
# diperbarui" = file X has been updated) — the battery shape that
# passed the memory footer (file exception) and used to pass the
# receipt gate because it is not a completion claim.
_ARTIFACT_DONE_RE = re.compile(
    r"\b(sudah|telah)\s+(diperbarui|ditulis|disimpan|dicatat|dibuat|"
    r"diupdate)\b|\b(tersimpan|tercatat)\b",
    re.IGNORECASE,
)
# Recounting history is not claiming this turn's work.
_RECOUNT_MARKER_RE = re.compile(
    r"\b(kemarin|tadi|sebelumnya|minggu lalu|bulan lalu|"
    r"hari lalu|sesi lalu)\b",
    re.IGNORECASE,
)


def _artifact_done_claim(text):
    """A past-artifact claim that is not negated and not a recount
    of history. "belum tersimpan" (not stored yet) is an honest
    answer, not a claim (battery)."""
    body = text or ""
    if _RECOUNT_MARKER_RE.search(body):
        return False
    for m in _ARTIFACT_DONE_RE.finditer(body):
        window = body[max(0, m.start() - 30) : m.start()]
        if re.search(r"\b(belum|tidak|tak|nggak|gagal)\b", window, re.IGNORECASE):
            continue
        return True
    return False


# Sibling imports stay grouped below the claim helper: executor,
# gates and watchdog cross-import each other, so reordering this
# block to the top risks an import cycle for no gain.
from .gates import build_evidence_context, evaluate_task_gates  # noqa: E402
from .grant_flow import plain_grant_message, waiting_line  # noqa: E402
from .loopbreak import (  # noqa: E402
    LoopBreaker,
    extract_grant_hash,
    is_blocked_result,
    observe_call_hash,
)
from .summary import check_summary  # noqa: E402
from .watchdog import args_signature  # noqa: E402

_COMPLEX_MARKERS = (
    "langkah",
    "tahap",
    "kemudian",
    "lalu",
    "setelah itu",
    "riset",
    "tulis",
    "bandingkan",
    "revisi",
    "buat",
    "cari",
    "kumpulkan",
    "steps",
    "then",
    "research",
    "write",
    "compare",
    "revise",
)
_NUMBERED_LIST_RE = re.compile(r"(?m)^\s*\d+[.)]\s+\S")

PROTOCOL_BLOCK = (
    "[mayo-executor] This looks like a multi-step task. Before doing the work, "
    "call mayo_task_start with the objective, phases, verification, and the files "
    "it must produce. Work the phases; checkpoint each with evidence via "
    "mayo_task_checkpoint. Before claiming done, run mayo_gates_check and cite "
    "its output. A completion claim without tool evidence in the same turn is "
    "retracted. If the task is cancelled or has reached a dead end with no "
    "possible way forward, call mayo_task_abandon with the reason instead "
    "of guessing. Never abandon to pause or wait — checkpoint and return "
    "to IDLE instead."
)


def _looks_complex(message, min_chars):
    if not message:
        return False
    text = message.lower()
    if len(message) >= min_chars:
        return True
    if _NUMBERED_LIST_RE.search(message):
        return True
    hits = sum(1 for m in _COMPLEX_MARKERS if m in text)
    return hits >= 3


def _message_text(user_message):
    if isinstance(user_message, str):
        return user_message
    if isinstance(user_message, list):
        parts = []
        for p in user_message:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text", "")))
            elif isinstance(p, str):
                parts.append(p)
        return "\n".join(parts)
    return str(user_message or "")


def _parse_result_dict(result):
    """A tool result as a dict, or None if it is not a dict (mirror
    of ``mayo-core/hooks.py:_parse_result_dict`` — deliberate
    duplication, no cross-plugin import). Accepts a JSON string OR
    a dict."""
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def _parse_batch_calls(args):
    """Inner calls of a string-form batch ``tool_call``, or None
    (mirror of ``mayo-core/hooks.py:_parse_batch_calls`` — deliberate
    duplication, no cross-plugin import). Only the STRING form is
    parsed: a ``calls`` list (array-form) -> None — Hermes dispatches
    each array-form inner call through the normal path, so the hook
    already sees them one by one; observing again would double the
    adoption. The string is parsed repeatedly (max 3x) while the
    result is still a string — double-escaped tolerant. Parse
    failure / not a list / empty -> None."""
    data = _parse_result_dict(args)
    if data is None:
        return None
    calls = data.get("calls")
    if not isinstance(calls, str):
        return None
    parsed = calls
    for _ in range(3):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except (ValueError, TypeError):
            return None
    if not isinstance(parsed, list) or not parsed:
        return None
    return [c for c in parsed if isinstance(c, dict)]


def _batch_result_for(result, index, count):
    """The per-inner-call result from a batch ``tool_call`` result
    (mirror of ``mayo-core/hooks.py:_batch_result_for``). The
    single-call success shape = the inner result FLAT; two defensive
    containers (a list of length ``count`` / a dict keyed
    ``"results"``) in case Hermes returns one some day; no container
    -> the flat result as-is."""
    parsed = result
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (ValueError, TypeError):
            return result
    if isinstance(parsed, list) and len(parsed) == count:
        return parsed[index]
    if isinstance(parsed, dict):
        results = parsed.get("results")
        if isinstance(results, list) and len(results) == count:
            return results[index]
    return result


class Hooks:
    def __init__(self, executor, watchdog, settings):
        self.executor = executor
        self.watchdog = watchdog
        self.settings = settings
        # session-scoped loop-break — works
        # with no active task (the runaway never started one).
        self.loopbreak = LoopBreaker(executor.store, settings)

    @property
    def store(self):
        return self.executor.store

    # -- pre_llm_call: inject only when there is something to say ---------
    def pre_llm_call(
        self, session_id="", user_message="", is_first_turn=False, **kwargs
    ):
        try:
            return self._pre_llm_call(session_id, user_message, is_first_turn)
        except Exception:
            return None

    def _grant_stall_context(self, session_id):
        """'Do not wait silently' injection.

        Fires when this session has a FRESH pending grant request
        (recorded by post_tool_call when a call was ask->blocked, <=
        600s ago). The reminder is time-boxed on purpose: after 10
        minutes the agent has either pivoted or the turn is over, and
        repeating it every turn would be noise. Returns None when
        there is nothing fresh to say.

        The injection also carries the plain-language explanation for
        the user (what / why / risk / how to approve or refuse) plus
        the honest-status rule: in the grant-hash leak incident the
        agent told the user about the block in operator language
        (grant_cli.py + hash) and then marked the task done anyway.

        The injection carries NO hash and NO grant command — that
        incident proved the agent copies whatever hash it is shown
        into its answer. The old text kept "tool+hash stays (the
        OPERATOR needs it)"; that was the leak: this context IS read
        by the agent, so anything in it is agent-visible. The agent
        sees only the opaque request reference (req-N); the hash
        lives in the DB/CLI only.
        """
        if not self.settings.grantstall_on or not session_id:
            return None
        try:
            pending = self.store.pending_grant_requests(session_id=session_id, limit=5)
        except Exception:
            return None
        now = time.time()
        fresh = [r for r in (pending or []) if now - (r.get("created_at") or 0) <= 600]
        if not fresh:
            return None
        latest = fresh[0]
        tool = latest.get("tool") or ""
        try:
            task = self.store.get_task(latest.get("task_id") or "")
            objective = (task or {}).get("objective") or ""
        except Exception:
            objective = ""
        explanation = plain_grant_message(latest, objective)
        req_ref = explanation.get("request_ref") or ""
        return (
            "[mayo-executor] GRANT-STALL — do NOT wait silently. Your "
            f"call to '{tool}' was BLOCKED: it needs a human grant"
            + (f" (request {req_ref})" if req_ref else "")
            + ". The grant request is already recorded for the operator. "
            "Continue NOW with other work that does not need that call. "
            "If nothing else can proceed, tell the user with the "
            "plain-language text below (NOT tool+hash — that is operator "
            "language a lay user cannot act on), then finish the turn "
            "with a clear status — do not end the turn with a vague "
            "'waiting for grant'.\n\n"
            "--- text for the user (relay verbatim, in your own voice "
            "if you must, but keep APA / MENGAPA / risiko / "
            "cara menyetujui-menolak) ---\n"
            + explanation["user_text"]
            + "\n--- end of user text ---\n\n"
            "STATUS RULE: the task stays ACTIVE, waiting for the "
            "grant — do NOT complete it. mayo_task_complete REFUSES while "
            "this request is undecided. If the user declines the grant, "
            "close the task HONESTLY with mayo_task_abandon (gate "
            "user-stop, reason naming the refused grant) — never as "
            "complete. If the blocked call turns out unneeded, close the "
            "request with mayo_grant_resolve (outcome not_needed"
            + (f", request_id {latest.get('id')}" if latest.get("id") else "")
            + ") — never mark it granted yourself. NEVER quote a hash "
            "or a grant command to the user: you have not been given "
            "one, and a lay user cannot run one — the operator grants "
            "it from the server."
        )

    def _pending_grant_notice(self, task):
        """,: one-line notice for the resume branch — a task
        whose pending grant request is OLDER than the 600s stall window
        still cannot proceed or complete. Fires on the first turn of a
        resumed task only (the caller gates it to is_first_turn), so it
        never nags mid-task. Returns None when nothing is pending."""
        if not self.settings.grantstall_on or not task:
            return None
        try:
            pending = self.store.pending_grant_requests(task_id=task["id"], limit=1)
        except Exception:
            return None
        if not pending:
            return None
        return (
            "[mayo-executor] "
            + waiting_line(pending[0], task.get("objective") or "")
            + " If the grant has been given since the last turn, retry "
            "the blocked call first (the identical call — success closes "
            "the request automatically); if it is still blocked, explain "
            "again in plain words (mayo_task_status -> grant_explanation). "
            "Do NOT complete while the request is undecided."
        )

    def _try_autostart(self, message, session_id):
        """0.1.8 deterministically start the task
        the vague instruction implies. Returns the start_task result
        dict on success, None on any failure (caller falls back to the
        advisory PROTOCOL_BLOCK). Never raises."""
        try:
            res = self.executor.start_task(message, session_id=session_id)
        except Exception:
            return None
        if not isinstance(res, dict) or not res.get("ok"):
            return None
        return res

    def _pre_llm_call(self, session_id, user_message, is_first_turn):
        if not self.settings.state_on:
            return None
        msg = _message_text(user_message)
        if msg.lstrip().startswith("/"):
            return None  # slash commands are not tasks
        task = self.store.active_task_for_session(session_id) if session_id else None
        # today's date, for grounding — only injected
        # where there is something date-relevant to say (task turns,
        # protocol/autostart blocks, date-relevant questions). A
        # trivial message stays silent, as before. The task objective
        # counts too: a resumed date-relevant task grounds its turn
        # even when the user's message is just "lanjutkan".
        today = ""
        if self.settings.d32_on:
            texts = [msg]
            if task is not None:
                texts.append(task.get("objective") or "")
            if is_date_relevant(*texts):
                today = date_line()
        grant_block = self._grant_stall_context(session_id)
        # session-wide blocked totals, task or not.
        lb_state = None
        if self.settings.loopbreak_on and session_id:
            try:
                lb_state = self.loopbreak.session_state(session_id)
            except Exception:
                lb_state = None

        if task is not None:
            # PAUSED takes priority over everything else — a paused
            # task must not be worked on until resumed.
            if task["status"] == "paused":
                return {
                    "context": (
                        "[mayo-executor] PAUSED: task "
                        f"{task['id']} is paused at its last checkpoint. Do NOT "
                        "continue the work, do NOT checkpoint, do NOT claim it "
                        "done. If the user wants to continue, resume it first "
                        "with mayo_task_pause(action=resume); if the work is "
                        "no longer wanted, "
                        "abandon it honestly with mayo_task_abandon. "
                        "Check mayo_task_status for the phases done so far."
                    )
                }
            # a session that already burned its
            # blocked budget stops repeating blocked calls — this outranks
            # the routine notices below (but not PAUSED above).
            if lb_state and lb_state.get("budget_exceeded"):
                worst = lb_state.get("worst") or {}
                return {
                    "context": self.loopbreak.stop_message(
                        session_id,
                        worst.get("tool", ""),
                        {
                            "session_total": lb_state.get("session_total", 0),
                            "tool_total": worst.get("failures", 0),
                            "identical": 0,
                        },
                    )
                }
            # Retraction / escalation notices take priority over the protocol.
            last = self.store.ledger_tail(task["id"], limit=5)
            kinds = [e["kind"] for e in last]
            if (
                "receipt_retracted" in kinds
                and "checkpoint" not in kinds[: kinds.index("receipt_retracted")]
            ):
                ctx = (
                    "[mayo-executor] RETRACTED: your previous turn claimed the task "
                    f"({task['id']}) was done, but no tool evidence or passing gates "
                    "backed it. The claim does not count. Keep working the phases, "
                    "run mayo_gates_check, and cite its output — or abandon honestly "
                    "with mayo_task_abandon if the task is cancelled or has reached "
                    "a dead end with no possible way forward. Never abandon to pause "
                    "or wait — checkpoint and return to IDLE instead."
                )
                if grant_block:
                    ctx += "\n\n" + grant_block
                return {"context": ctx}
            if task["escalation"] == "hard":
                ctx = (
                    "[mayo-executor] HARD ESCALATION: task "
                    f"{task['id']} is blocked — no evidence progress, goal paused. "
                    "Stop retrying. Diagnose from your last tool output, state what "
                    "is missing, and ask the human for it. Do not guess a completion."
                )
                if grant_block:
                    ctx += "\n\n" + grant_block
                return {"context": ctx}
            if task["escalation"] == "soft":
                ctx = (
                    "[mayo-executor] SOFT ESCALATION: task "
                    f"{task['id']} shows no new evidence. Diagnose from your last "
                    "output: what changed, what is the actual blocker, and pivot the "
                    "approach (change a structural constraint, not a parameter). "
                    "If the pivot fails, abandon honestly."
                )
                if grant_block:
                    ctx += "\n\n" + grant_block
                return {"context": ctx}
            if is_first_turn:
                ctx = (
                    "[mayo-executor] Resuming task "
                    f"{task['id']}: {task['objective'][:160]} "
                    f"(status {task['status']}, gates at {task['gates_path']}). "
                    "Check mayo_task_status, continue the next unfinished phase, "
                    "and checkpoint with evidence."
                )
                if today:
                    ctx += f" {today}"
                if grant_block:
                    ctx += "\n\n" + grant_block
                grant_notice = self._pending_grant_notice(task)
                if grant_notice:
                    ctx += "\n\n" + grant_notice
                return {"context": ctx}
            if grant_block:
                return {"context": grant_block}
            return None

        # No active task for this session.
        # same stop, task or not — the runaway
        # never had a task, so the task branch above could not save it.
        if lb_state and lb_state.get("budget_exceeded"):
            worst = lb_state.get("worst") or {}
            return {
                "context": self.loopbreak.stop_message(
                    session_id,
                    worst.get("tool", ""),
                    {
                        "session_total": lb_state.get("session_total", 0),
                        "tool_total": worst.get("failures", 0),
                        "identical": 0,
                    },
                )
            }
        # a vague instruction to DO
        # something starts the task DETERMINISTICALLY instead of hoping
        # the model calls mayo_task_start. On failure (e.g. persistence
        # gated) fall through to the advisory protocol block.
        if self.settings.autostart_on:
            det = looks_like_vague_task(
                msg, min_length=self.settings.autostart_min_length
            )
            if det["fires"]:
                started = self._try_autostart(msg, session_id)
                if started is not None:
                    blocks = [
                        autostart_context(started["task_id"], msg, date_line=today)
                    ]
                    if grant_block:
                        blocks.append(grant_block)
                    return {"context": "\n\n".join(blocks)}
        if is_first_turn:
            blocks = []
            # the "Stored sleep" block was REMOVED — it
            # offered recent_open_tasks(limit=3) GLOBALLY (other
            # sessions' tasks) + told the agent to resume them, and
            # that triggered a live bug: a session (with no task of
            # its own) made those 3 foreign tasks its first tool
            # calls, then completed another session's task. A version
            # scoped to the own session CANNOT fire in this branch: if
            # this session has an open task, the task branch above
            # already took it (active_task_for_session) — so an
            # own-session list here is always empty. Resuming an own
            # task stays alive via the task branch ("Resuming task")
            # + an explicit mayo_task_status. Another session's task
            # is NEVER offered to the agent; continuing a foreign task
            # uses the official path (handoff / confirmation token).
            if self.settings.goal_on and _looks_complex(
                msg, self.settings.min_task_chars
            ):
                block = PROTOCOL_BLOCK
                if today:
                    block += f" {today}"
                blocks.append(block)
            if grant_block:
                blocks.append(grant_block)
            if not blocks and today:
                # Date-relevant question with no task: ground the answer
                # with today's date (date grounding) and nothing else.
                blocks.append(f"[mayo-executor] {today}")
            if blocks:
                return {"context": "\n\n".join(blocks)}
            return None
        if self.settings.goal_on and _looks_complex(msg, self.settings.min_task_chars):
            block = PROTOCOL_BLOCK
            if today:
                block += f" {today}"
            if grant_block:
                block += "\n\n" + grant_block
            return {"context": block}
        if grant_block:
            return {"context": grant_block}
        if today:
            return {"context": f"[mayo-executor] {today}"}
        return None

    # -- pre_tool_call: circuit breaker + pause enforcement --------------
    def pre_tool_call(self, tool_name="", args=None, task_id="", **kwargs):
        try:
            if not self.settings.watchdog_on or not self.settings.state_on:
                return None
            session_id = kwargs.get("session_id") or task_id or ""
            # a deterministically blocked
            # call is refused session-wide — WITH OR WITHOUT an active
            # task. The - runaway (1,424x blocked `memory`, 54 min)
            # never started a task, so the old task-gated check below
            # could not see it. mayo_* tools are never recorded as
            # blocked, so they can never trip this.
            if (
                self.settings.loopbreak_on
                and session_id
                and not (tool_name or "").startswith("mayo_")
            ) and self.loopbreak.is_tripped(session_id, tool_name, args or {}):
                counts = self.loopbreak.counts(session_id, tool_name, args or {})
                task = (
                    self.store.active_task_for_session(session_id)
                    if session_id
                    else None
                )
                with contextlib.suppress(Exception):
                    self.store.ledger_append(
                        "loopbreak_blocked",
                        f"tool={tool_name} identical={counts['identical']} "
                        f"tool_total={counts['tool_total']} "
                        f"session_total={counts['session_total']}",
                        task_id=task["id"] if task else "",
                        session_id=session_id,
                        plugin_version=PLUGIN_VERSION,
                    )
                return {
                    "action": "block",
                    "message": self.loopbreak.stop_message(
                        session_id, tool_name, counts
                    ),
                }
            task = (
                self.store.active_task_for_session(session_id) if session_id else None
            )
            if not task:
                return None
            # pause is a STATE, enforced here — checkpoint/complete
            # are refused while the task is paused, whatever the model says.
            if task["status"] == "paused" and tool_name in (
                "mayo_task_checkpoint",
                "mayo_task_complete",
            ):
                return {
                    "action": "block",
                    "message": (
                        f"[mayo-executor] Task {task['id']} is PAUSED. "
                        f"{tool_name} is refused while paused. Resume it "
                        "first with mayo_task_pause(action=resume), or abandon "
                        "it honestly "
                        "with mayo_task_abandon if the work is no longer wanted."
                    ),
                }
            if self.watchdog.breaker_blocks(task["id"], tool_name, args or {}):
                return {
                    "action": "block",
                    "message": (
                        f"[mayo-executor] Circuit breaker: the identical call "
                        f"{tool_name} failed {self.settings.breaker_after}x in a row "
                        f"for task {task['id']}. Do NOT repeat it. Change an argument, "
                        "use a different tool, checkpoint what you learned with "
                        "mayo_task_checkpoint, or abandon honestly with "
                        "mayo_task_abandon."
                    ),
                }
            return None
        except Exception:
            return None

    # -- resume-adoption ------------------------------
    def _adopt_from_result(self, session_id, result):
        """Adopt from ONE ``core_resume`` result (the design).

        Only an ok result + a non-empty ``resumed_from`` triggers
        adoption — a failed result / find / list / no source = silent.
        The evidence is the tool result core itself wrote; the agent
        supplies no adoption parameter. Fail-soft: parse failure /
        adoption failure -> silent (a hook must not fail the turn).
        """
        try:
            parsed = _parse_result_dict(result)
            if not isinstance(parsed, dict):
                return
            if parsed.get("ok") is not True:
                return
            src = parsed.get("resumed_from")
            if not isinstance(src, str) or not src.strip():
                return
            if not session_id:
                return
            self.executor.adopt_after_resume(src.strip(), session_id)
        except Exception:
            pass

    def _maybe_adopt_after_resume(self, session_id, tool_name, args, result):
        """Observe a successful ``core_resume`` -> adopt the source task.

        Direct call: ``tool_name == "core_resume"``. String-form batch
        ``tool_call``: Hermes dispatches only ONE ``tool_call`` call to
        the hook — parse its inner calls and observe each inner
        ``core_resume`` with its per-call result. The array form is
        NOT parsed here (Hermes already dispatches its inners one by
        one)."""
        try:
            if not session_id:
                return
            if (tool_name or "") == "core_resume":
                self._adopt_from_result(session_id, result)
                return
            if (tool_name or "") == "tool_call":
                inner = _parse_batch_calls(args)
                if inner:
                    for i, call in enumerate(inner):
                        if (call.get("name") or "") == "core_resume":
                            self._adopt_from_result(
                                session_id,
                                _batch_result_for(result, i, len(inner)),
                            )
        except Exception:
            pass

    # -- post_tool_call: evidence + breaker bookkeeping ----------------------
    def post_tool_call(
        self, tool_name="", args=None, result="", task_id="", duration_ms=0, **kwargs
    ):
        try:
            if not self.settings.state_on:
                return
            session_id = kwargs.get("session_id") or task_id or ""
            task = (
                self.store.active_task_for_session(session_id) if session_id else None
            )
            task_pk = task["id"] if task else ""
            blocked = is_blocked_result(result)
            ok = True
            try:
                # Fence fix (riding a restart): a fenced browser
                # result <untrusted_tool_result...>...</...> is not
                # JSON — json.loads fails and the old fallback was
                # ok=True, so a FAILED call was recorded as ok
                # evidence. Peel the fence before parsing so the
                # {"error":...} inside it is read.
                raw = result
                if isinstance(raw, str) and "untrusted_tool_result" in raw:
                    m = re.search(
                        r"<untrusted_tool_result[^>]*>(.*?)</untrusted_tool_result>",
                        raw,
                        re.DOTALL,
                    )
                    if m:
                        raw = m.group(1).strip()
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, dict) and "error" in parsed:
                    ok = False
            except Exception:
                ok = True
            if blocked:
                ok = False
            # a BLOCK is not evidence of
            # work — it is a refusal. Before this fix a blocked call was
            # recorded as ok=True "evidence" (the block message is plain
            # text, not JSON), so 1,424 blocks looked like 1,424 pieces
            # of progress to the watchdog and the receipt gate. Blocked
            # calls are counted by the loop-breaker instead, and a
            # blocked ask-tier call is recorded as a grant request
            # deterministically, even when the agent
            # never calls mayo_grant_request.
            if blocked and not (tool_name or "").startswith("mayo_"):
                if self.settings.loopbreak_on:
                    try:
                        counts = self.loopbreak.note_blocked(
                            session_id, tool_name, args or {}
                        )
                        if (
                            counts["identical"] == self.loopbreak.identical_after
                            or counts["tool_total"] == self.loopbreak.tool_after
                            or counts["session_total"] == self.loopbreak.session_budget
                        ):
                            self.store.ledger_append(
                                "loopbreak_tripped",
                                f"tool={tool_name} identical={counts['identical']} "
                                f"tool_total={counts['tool_total']} "
                                f"session_total={counts['session_total']}",
                                task_id=task_pk,
                                session_id=session_id,
                                plugin_version=PLUGIN_VERSION,
                            )
                    except Exception:
                        pass
                if self.settings.grantstall_on:
                    try:
                        sig = args_signature(tool_name, args or {})
                        if self.settings.loopbreak_on:
                            identical = self.loopbreak.counts(
                                session_id, tool_name, args or {}
                            )["identical"]
                        else:
                            identical = 1
                        # Record once per distinct blocked call (first
                        # block of that exact call) — a runaway repeat
                        # must not flood grant_requests with 1,424 rows.
                        # (discriminator): record ONLY ask->block
                        # a human CAN unblock that exact call — never
                        # a deny ("tool tak dikenal...", fail-closed,
                        # breaker block), which no grant can ever open.
                        # Before this fix every blocked call was
                        # recorded, so 106/248 live rows are
                        # `tool_describe` (unknown -> deny, fail-closed)
                        # with an empty hash — a queue of requests
                        # nobody can grant.
                        # the discriminator is NO LONGER "the
                        # block message carries a hash" — the message is
                        # agent-visible and must not carry one (the grant-hash leak
                        # incident).
                        # Two changes: (1) ask vs deny is read from the
                        # message TEXT ("tier... -> ask" / "ask→block"
                        # appear only in ask->block messages); (2) the
                        # hash is RECOMPUTED server-side from the call
                        # args (observe_call_hash — the same canonical
                        # hash observe binds the grant to), never parsed
                        # out of agent-visible text. The old-format
                        # extractor stays only as a fallback when the
                        # hook has no args (deploy window where live
                        # observe still prints the hash). The
                        # loop-breaker counting above is untouched:
                        # deny blocks are still counted, just not filed
                        # as grantable requests. The explicit
                        # mayo_grant_request tool path is untouched too.
                        if identical <= 1:
                            text = result
                            if isinstance(result, dict):
                                text = str(result.get("error", "") or "")
                            if not isinstance(text, str):
                                text = ""
                            # Old-format message (pre- observe): the
                            # Indonesian "Human: run grant_cli.py grant
                            # --tool X --hash..." — the grant command
                            # itself marks an ask-tier block. Deny
                            # messages never carry it.
                            is_ask_block = is_ask_block_text(text)
                            grant_hash = ""
                            if isinstance(args, dict) and args:
                                grant_hash = observe_call_hash(tool_name, args)
                            if not grant_hash:
                                grant_hash = extract_grant_hash(text)
                            if grant_hash and is_ask_block:
                                req_id = self.store.record_grant_request(
                                    session_id,
                                    task_pk,
                                    tool_name,
                                    args_sig=sig,
                                    args_hash=grant_hash,
                                    note="ask->block: needs a human grant",
                                )
                                self.store.ledger_append(
                                    "grant_needed",
                                    f"tool={tool_name} req={req_id}",
                                    task_id=task_pk,
                                    session_id=session_id,
                                    plugin_version=PLUGIN_VERSION,
                                )
                    except Exception:
                        logger.warning(
                            "mayo-executor: grant request recording failed",
                            exc_info=True,
                        )
                # Defense in depth: the task-scoped breaker also sees a
                # block as a failure (3 identical blocks trip it too).
                # But NO record_evidence: a block is not work done.
                if task and self.settings.watchdog_on:
                    with contextlib.suppress(Exception):
                        self.watchdog.note_tool_result(
                            task_pk, tool_name, args or {}, False
                        )
                return
            # a successful core_resume -> adopt the source task
            # (success path only — a blocked/failed result never
            # adopts). Run BEFORE record_evidence so the caller's
            # checkpoint/complete in the same turn already sees the
            # new ownership.
            self._maybe_adopt_after_resume(session_id, tool_name, args, result)
            self.store.record_evidence(
                session_id, task_pk, tool_name, ok, duration_ms or 0
            )
            # a call that succeeds after being blocked
            # closes the wait for THAT exact call (same tool + args_sig
            # as recorded when it was blocked) — the grant must exist
            # (or the policy allows it), so there is nothing left to
            # wait for and complete is unblocked. This also heals the
            # case where the operator ran grant_cli.py but never ran
            # grant-resolve: the bookkeeping follows the real outcome.
            # Only exact-signature matches close: a different call of
            # the same tool leaves its own request pending.
            if (
                ok
                and self.settings.grantstall_on
                and not (tool_name or "").startswith("mayo_")
            ):
                try:
                    sig = args_signature(tool_name, args or {})
                    n = self.store.resolve_grant_requests_by_sig(
                        session_id, tool_name, sig, status="granted"
                    )
                    if n:
                        self.store.ledger_append(
                            "grant_resolved",
                            f"auto: {tool_name} call succeeded after block; "
                            f"{n} request(s) closed",
                            task_id=task_pk,
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                except Exception:
                    pass
            # a success pivots the agent — reset that tool's
            # blocked counters; a checkpoint is progress — reset the
            # whole session's blocked state.
            if ok and self.settings.loopbreak_on:
                try:
                    if tool_name == "mayo_task_checkpoint":
                        self.loopbreak.reset_session(session_id)
                    elif not (tool_name or "").startswith("mayo_"):
                        self.loopbreak.note_success(session_id, tool_name)
                except Exception:
                    pass
            if task and self.settings.watchdog_on:
                if tool_name.startswith("mayo_"):
                    return  # executor's own tools never trip the breaker
                self.watchdog.note_tool_result(task_pk, tool_name, args or {}, ok)
        except Exception:
            pass

    # -- post_llm_call: receipt audit (non-code turns) -----------------------
    def post_llm_call(
        self, session_id="", user_message="", assistant_response="", **kwargs
    ):
        try:
            if not self.settings.state_on or not session_id:
                return
            # summary-vs-ledger audit — a response whose verifiable
            # claims contradict the ledger is recorded (audit only; the
            # correction is injected next turn / enforced in pre_verify).
            task = self.store.active_task_for_session(session_id)
            if task:
                try:
                    phases = self.store.get_phases(task["id"])
                    verdict = check_summary(
                        task,
                        phases,
                        assistant_response or "",
                        checkpoint_evidence_count=self.store.checkpoint_evidence_count(
                            task["id"]
                        ),
                        evaluate_fn=lambda t, n: evaluate_task_gates(
                            t,
                            n,
                            evidence_context=build_evidence_context(
                                self.store, t["id"]
                            ),
                            cwd=self.settings.workspace_path or None,
                            # checkpoint texts + phase rows so the
                            # summary check judges remaining work the
                            # same way complete does.
                            checkpoint_texts=self.store.get_checkpoint_texts(t["id"]),
                            phase_rows=self.store.get_phases(t["id"]),
                        ),
                    )
                    if verdict["mismatches"]:
                        self.store.ledger_append(
                            "summary_mismatch",
                            "; ".join(verdict["mismatches"])[:400],
                            task_id=task["id"],
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                except Exception:
                    pass
            # audit — a date-relevant response that states
            # no absolute date is recorded (task or not). Enforcement
            # lives in pre_verify (CONTINUE once); this is the audit
            # trail that lets the date grounding rate be measured from the ledger.
            if self.settings.d32_on:
                try:
                    chk = d32_check(
                        (task or {}).get("objective", "") if task else "",
                        assistant_response or "",
                    )
                    if chk["missing"]:
                        self.store.ledger_append(
                            "d32_missing_date",
                            "response date-relevant but states no absolute date",
                            task_id=task["id"] if task else "",
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                except Exception:
                    pass
            _artifact_done = _artifact_done_claim(assistant_response or "")
            if not claims_completion(assistant_response) and not _artifact_done:
                return
            if not task:
                # (battery): a completion+artifact claim with no
                # active task used to pass without a trace. Audit
                # only here (the answer is already sent); CONTINUE
                # enforcement lives in pre_verify. Without tool
                # evidence from this session in <600s, the artifact
                # claim is backed by nothing.
                if (
                    _ARTIFACT_CLAIM_RE.search(assistant_response or "")
                    or _artifact_done
                ):
                    recent = self.store.last_evidence_ts(session_id)
                    if not recent or (time.time() - recent) >= 600:
                        self.store.ledger_append(
                            "receipt_retracted",
                            "post_llm_call: completion+artifact claim "
                            "with no active task and no tool evidence "
                            "this session; claim retracted (audit)",
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                return
            # Gates are the arbiter: passing gates + a claim = legitimate.
            # Single gate (item 10): same evaluation as complete,
            # including the checkpoint rule (hardening 0.1.3: counts
            # checkpoints WITH evidence).
            if task["gates_path"]:
                try:
                    all_passed, _, _ = evaluate_task_gates(
                        task,
                        self.store.checkpoint_evidence_count(task["id"]),
                        cwd=self.settings.workspace_path or None,
                        # the receipt gate judges deferred-work +
                        # declared-phase as complete does — without
                        # this a prose claim passes though unwritten.
                        checkpoint_texts=self.store.get_checkpoint_texts(task["id"]),
                        phase_rows=self.store.get_phases(task["id"]),
                    )
                except Exception:
                    all_passed = False
                if all_passed:
                    # a completion claim + passing gates but complete
                    # never called = an orphaned ACTIVE task.
                    # Deterministic reconciliation (the phase/grant/
                    # waiting guards in executor.reconcile_completion).
                    self.executor.reconcile_completion(task, assistant_response or "")
                    return
                # hardening 0.1.3: gates FAILED -> the claim is still
                # retracted even with recent tool evidence. Before,
                # the "recent evidence < 600s" escape hatch let a
                # completion claim with failing gates pass without a
                # trace, though fresh tool evidence means "just did
                # something", not "task done". pre_verify already
                # behaved this way; post_llm_call is aligned.
                self.store.ledger_append(
                    "receipt_retracted",
                    "completion claim with failing gates; claim retracted",
                    task_id=task["id"],
                    session_id=session_id,
                    plugin_version=PLUGIN_VERSION,
                )
                return
            # No passing gates: was there tool evidence recently?
            recent = self.store.last_evidence_ts(session_id)
            if recent and (time.time() - recent) < 600:
                return
            self.store.ledger_append(
                "receipt_retracted",
                (
                    "completion claim without tool evidence / passing gates; claim "
                    "retracted"
                ),
                task_id=task["id"],
                session_id=session_id,
                plugin_version=PLUGIN_VERSION,
            )
        except Exception:
            pass

    # -- pre_verify: receipt gate for code-edit turns (one-shot) --------------
    def pre_verify(
        self, session_id="", final_response="", attempt=0, changed_paths=None, **kwargs
    ):
        try:
            if not self.settings.state_on or attempt:
                return None  # one-shot per turn; Hermes caps at 3 anyway
            task = (
                self.store.active_task_for_session(session_id) if session_id else None
            )
            if task:
                # summary-vs-ledger enforcement — when the final
                # response makes verifiable claims that contradict the
                # ledger, CONTINUE with the ledger facts so the agent
                # corrects the summary instead of sending a wrong one.
                # Only fires on explicit claims (check_summary is
                # conservative); a response with no verifiable claims
                # passes through untouched.
                try:
                    phases = self.store.get_phases(task["id"])
                    verdict = check_summary(
                        task,
                        phases,
                        final_response or "",
                        checkpoint_evidence_count=self.store.checkpoint_evidence_count(
                            task["id"]
                        ),
                        evaluate_fn=lambda t, n: evaluate_task_gates(
                            t,
                            n,
                            evidence_context=build_evidence_context(
                                self.store, t["id"]
                            ),
                            cwd=self.settings.workspace_path or None,
                            # seperti summary check post_llm_call.
                            checkpoint_texts=self.store.get_checkpoint_texts(t["id"]),
                            phase_rows=self.store.get_phases(t["id"]),
                        ),
                    )
                    if verdict["mismatches"]:
                        self.store.ledger_append(
                            "summary_mismatch",
                            "pre_verify: " + "; ".join(verdict["mismatches"])[:400],
                            task_id=task["id"],
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                        facts = "; ".join(f"{p['name']}={p['status']}" for p in phases)
                        return {
                            "action": "continue",
                            "message": (
                                "[mayo-executor] Summary check: your final "
                                "summary contradicts the ledger: "
                                + "; ".join(verdict["mismatches"])
                                + f". Ledger facts — task status={task['status']}; "
                                + (f"phases: {facts}. " if facts else "")
                                + "Correct the summary to match the ledger, "
                                "or state explicitly that you are uncertain — "
                                "do not send a summary the ledger disproves."
                            ),
                        }
                except Exception:
                    pass
            # a plain answer (not a completion claim) that
            # talks about dated/scheduled facts but states no absolute
            # date gets ONE continue with the date instruction. Completion
            # claims go through the gates path below, where the same
            # check runs after the gates pass — gates first, dates
            # second. One-shot: attempt>0 returns None above.
            if self.settings.d32_on and not claims_completion(final_response or ""):
                objective = (task or {}).get("objective", "") if task else ""
                if d32_check(objective, final_response or "")["missing"]:
                    self.store.ledger_append(
                        "d32_missing_date",
                        (
                            "pre_verify: response date-relevant but states no "
                            "absolute date"
                        ),
                        task_id=task["id"] if task else "",
                        session_id=session_id,
                        plugin_version=PLUGIN_VERSION,
                    )
                    return {"action": "continue", "message": d32_continue_message()}
            _artifact_done = _artifact_done_claim(final_response or "")
            if not claims_completion(final_response) and not _artifact_done:
                return None
            if not task:
                # (battery): a completion claim naming an
                # artifact/recording, with no active task and no tool
                # evidence this session, must not be sent as fact. An
                # ordinary chat answer ("the explanation is done")
                # names no artifact -> passes. Real work outside a
                # task leaves tool evidence -> passes.
                if _ARTIFACT_CLAIM_RE.search(final_response or "") or _artifact_done:
                    recent = self.store.last_evidence_ts(session_id)
                    if not recent or (time.time() - recent) >= 600:
                        self.store.ledger_append(
                            "receipt_retracted",
                            "pre_verify: completion+artifact claim with "
                            "no active task and no tool evidence this "
                            "session; claim retracted",
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                        return {
                            "action": "continue",
                            "message": (
                                "[mayo-executor] Receipt gate: you claim "
                                "completion with a stored/written "
                                "artifact, but this session has no "
                                "active task and no tool-call evidence "
                                "backing it. Do the work with tools "
                                "first and cite the output, or correct "
                                "the claim honestly — do not present "
                                "unperformed work as done."
                            ),
                        }
                return None
            if task["gates_path"]:
                try:
                    all_passed, results, _ = evaluate_task_gates(
                        task,
                        self.store.checkpoint_evidence_count(task["id"]),
                        cwd=self.settings.workspace_path or None,
                        # as in the post_llm_call receipt gate.
                        checkpoint_texts=self.store.get_checkpoint_texts(task["id"]),
                        phase_rows=self.store.get_phases(task["id"]),
                    )
                except Exception:
                    all_passed, results = False, []
                if not all_passed:
                    failed = [r["name"] for r in results if not r["passed"]]
                    self.store.ledger_append(
                        "receipt_retracted",
                        "pre_verify: claim with failing gates: " + "; ".join(failed),
                        task_id=task["id"],
                        session_id=session_id,
                        plugin_version=PLUGIN_VERSION,
                    )
                    return {
                        "action": "continue",
                        "message": (
                            "[mayo-executor] Receipt gate: you claim this task is done "
                            "but these gates fail: "
                            + "; ".join(failed)
                            + (
                                ". Keep working until the gates pass, then claim "
                                "done with the gate output as evidence. If the task "
                                "is cancelled or has reached a dead end with no "
                                "possible way forward, abandon honestly with "
                                "mayo_task_abandon instead. Never abandon to pause "
                                "or wait — checkpoint and return to IDLE instead."
                            )
                        ),
                    }
                # reconciliation before the final answer is sent: a
                # completion claim + passing gates closes
                # deterministically (terminal reconciled_completion)
                # when the guards pass; when a guard refuses (e.g.
                # still waiting for the user), the task stays open
                # as-is.
                self.executor.reconcile_completion(task, final_response or "")
                # work done + gates pass but a pending grant (a
                # blocked call already pivoted around) holds complete
                # back — do not stay silent: give the agent one turn
                # to close the request as not_needed then complete, or
                # explain that the grant really is still needed.
                fresh = self.store.get_task(task["id"]) or task
                if self.executor.ready_blocker(fresh, final_response or ""):
                    self.store.ledger_append(
                        "ready_to_complete",
                        "completion claim + gates pass + phases done, "
                        "held back by a pending grant",
                        task_id=task["id"],
                        session_id=session_id,
                        plugin_version=PLUGIN_VERSION,
                    )
                    return {
                        "action": "continue",
                        "message": (
                            "[mayo-executor] Receipt gate: gates pass and "
                            "your phases are done, but a pending grant "
                            "request blocks completion. If you pivoted "
                            "around the blocked call and it is no longer "
                            "needed, close it with mayo_grant_resolve "
                            "(outcome not_needed), then call "
                            "mayo_task_complete with your evidence. If "
                            "the blocked call IS still needed, do not "
                            "claim done — tell the user plainly what "
                            "permission is waiting. Never abandon to "
                            "pause or wait — checkpoint and return to "
                            "IDLE instead. If the task is cancelled or "
                            "has reached a dead end with no possible way "
                            "forward, abandon honestly with "
                            "mayo_task_abandon instead."
                        ),
                    }
                # gates pass but the claim states no date for
                # date-relevant facts — CONTINUE once with the date
                # instruction (one-shot: attempt>0 returns None above).
                if self.settings.d32_on:
                    chk = d32_check(task.get("objective", ""), final_response or "")
                    if chk["missing"]:
                        self.store.ledger_append(
                            "d32_missing_date",
                            "pre_verify: completion claim date-relevant but dateless",
                            task_id=task["id"],
                            session_id=session_id,
                            plugin_version=PLUGIN_VERSION,
                        )
                        return {"action": "continue", "message": d32_continue_message()}
                return None
            recent = self.store.last_evidence_ts(session_id)
            if not recent or (time.time() - recent) >= 600:
                self.store.ledger_append(
                    "receipt_retracted",
                    "pre_verify: completion claim with no tool evidence this turn",
                    task_id=task["id"],
                    session_id=session_id,
                    plugin_version=PLUGIN_VERSION,
                )
                return {
                    "action": "continue",
                    "message": (
                        "[mayo-executor] Receipt gate: you claim completion but this "
                        "turn shows no tool-call evidence for the task. Run the "
                        "verification (tests / checks / file writes) and cite the tool "
                        "output, or abandon honestly with mayo_task_abandon."
                    ),
                }
            return None
        except Exception:
            return None

    # -- on_session_start: audit boundary --------------------------------------
    def on_session_start(self, session_id="", **kwargs):
        try:
            if self.settings.state_on and session_id:
                self.store.ledger_append(
                    "session_start",
                    "",
                    session_id=session_id,
                    plugin_version=PLUGIN_VERSION,
                )
        except Exception:
            pass
