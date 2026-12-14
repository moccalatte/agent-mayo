"""Grant flow wording for non-technical users.

The failure this fixes: the user asked for a weekly reminder; the
agent made the right note, then explained that ``cronjob_manage`` was
blocked and needed a grant — in operator language (``grant_cli.py``
plus a hash) that a non-technical user cannot act on — and marked the
task ``verified_completion`` even though the reminder was not active.

This module ONLY formulates wording and flow rules. It does not issue
grants, change tiers, or touch mayo-observe:

- ``plain_grant_message``: a plain-language permission explanation
  (WHAT is being asked, WHY, WHAT the risk is, HOW to approve or
  refuse) to relay to the user — no ``grant_cli.py``, no hash, no raw
  tool name. The operator part (the grant command) exists ONLY in
  ``operator_grant_text`` (operator CLI only) and is NEVER returned to
  the agent.
- The honesty this module keeps: the technical approval is still run
  by the operator on the server (``grant_cli.py``); all a
  non-technical user can do from chat is DECIDE (answer "yes, allow"
  / "no"). The message says so plainly — it is not "click to allow".

Used by the executor (``status`` + ``grant_request``) and the hooks
(grant-stall context + resume). Standard library only; no DB.

The grant hash NEVER leaves this module toward the agent:
``plain_grant_message`` once returned an ``operator_text`` (the
``grant_cli.py`` command plus the full hash) and an
``args_hash_short``, and both reached the agent through the
``mayo_grant_request`` tool result and
``mayo_task_status.grant_explanation`` — and the agent pasted exactly
that into its answer to the user. Operator text now exists only in
``operator_grant_text``, called ONLY by the operator CLI (``grants``
/ ``grant-resolve``), never from a tool/hook path the agent reads.
The only reference the agent sees is ``req-N`` (the numeric grant
request id — already visible and harmless).
"""

from __future__ import annotations

# tool -> (what is being asked, what the risk is), in plain language.
# Only ask-tier tools the agent commonly meets; other tools use the
# generic fallback in describe_tool — do not invent a specific risk
# for an unknown tool.
GRANT_TOOL_PLAIN = {
    "cronjob_manage": (
        "create an automatic reminder / schedule (e.g. every Monday at 08.00)",
        "This schedule will run by itself every week and remind you "
        "at the right time. I only create the schedule you asked for — "
        "and you can ask me to turn it off at any time.",
    ),
    "terminal": (
        "run a command on the computer",
        "A command can change files or settings on the computer. I only "
        "run the command I wrote above — no other command "
        "runs along with it.",
    ),
    "execute_code": (
        "run program code",
        "Code that runs can change files or data. I only "
        "run code for the task you asked for.",
    ),
    "browser_exec": (
        "control the browser (open pages, click)",
        "I can open pages and click on your behalf in the browser "
        "that is already logged in. I only open what relates to this task.",
    ),
    "browser_cdp": (
        "read the content of the page open in the browser",
        "Read-only — it changes nothing on the page or in your account.",
    ),
    "write_file": (
        "write / create a file",
        "A new file will be created in the workspace. I only write the file "
        "I already named for this task.",
    ),
    "patch": (
        "change the content of a file",
        "The file I named will change. No other change happens along with it.",
    ),
    "skill_manage": (
        "change my abilities (skills)",
        "The way I work could change. This change needs checking first "
        "before it is allowed.",
    ),
    "delete": (
        "delete something",
        "What is deleted cannot come back. Make sure what gets deleted is "
        "really what you meant.",
    ),
    "send": (
        "send a message on your behalf",
        "The message will go to someone else in your name. I only "
        "send a message whose content you already approved.",
    ),
    "purchase": (
        "buy something",
        "This spends money. Check the price and the item first before allowing it.",
    ),
}

_AUTO_NOTE = "ask->block: needs a human grant"


def describe_tool(tool: str) -> tuple[str, str]:
    """(what, risk) in plain language for one tool."""
    tool = (tool or "").strip()
    if tool in GRANT_TOOL_PLAIN:
        return GRANT_TOOL_PLAIN[tool]
    if tool:
        return (
            f"use the tool '{tool}'",
            "This tool can make changes — I only use it "
            "for what I already explained above.",
        )
    return (
        "do something that needs permission",
        "This action can make changes — I only use it "
        "for what I already explained above.",
    )


def _mengapa(req: dict, task_objective: str = "") -> str:
    """The reason in task language: the agent's note if informative,
    otherwise the task objective. The hook's automatic note
    ("ask->block:...") is not a reason — never show it to the user."""
    note = (req.get("note") or "").strip()
    if note and note != _AUTO_NOTE:
        return note[:200]
    objective = (task_objective or "").strip()
    if objective:
        return objective[:200]
    return "finish the task that is currently running"


def request_ref(req: dict) -> str:
    """Opaque reference to one grant request for the agent: ``req-N``.

    The numeric id is already visible in tool results and harmless —
    it only means something to the operator (who maps N -> hash in
    the DB/CLI). The agent uses it for ``mayo_grant_resolve`` and to
    refer to the request without a hash.
    """
    req_id = req.get("id", "")
    return f"req-{req_id}" if req_id != "" and req_id is not None else ""


def operator_grant_text(req: dict) -> str:
    """Technical grant command for the OPERATOR ONLY (CLI ``grants`` /
    ``grant-resolve``) — carries the full hash + the grant_cli.py command.

    NEVER return this string through a tool/hook/context the agent
    reads. Its only user is the operator CLI (``cli.py``); use from
    an agent path is a bug.
    """
    tool = (req.get("tool") or "").strip()
    args_hash = (req.get("args_hash") or "").strip()
    req_id = req.get("id", "")
    lines = [
        f"[operator] grant needed: tool={tool or '?'} req-{req_id}",
    ]
    if args_hash:
        lines.append(
            "1) mark the request done + print the grant command: "
            "hermes mayo-executor grant-resolve --id "
            f"{req_id} --decision granted"
        )
        lines.append(
            "2) run the printed grant_cli.py command "
            f"(grant_cli.py grant --tool {tool} --hash {args_hash})"
        )
    else:
        lines.append(
            "No hash: a by-hash grant is impossible — the operator must "
            "grant with --args and the exact arguments (see the transcript)."
        )
    lines.append(
        "After the grant is given, the agent retries the blocked call on the next turn."
    )
    return "\n".join(lines)


def redact_grant_hashes(text: str, rows: list) -> str:
    """Replace occurrences of KNOWN grant hashes (full + 12-char prefix)
    in a text with the ``req-N`` reference.

    Second line of defence for ``mayo_task_status``: ledger_tail can
    hold checkpoint detail the agent wrote — and the agent (before)
    once pasted a hash it had seen into a checkpoint note/evidence.
    UNKNOWN hashes (not from a granted grant row) are left alone —
    this function is not a general hex censor.
    """
    out = text or ""
    for row in rows or []:
        h = ((row or {}).get("args_hash") or "").strip()
        ref = request_ref(row or {})
        if not h or not ref:
            continue
        # ORDER MATTERS: full hash first, then the 12-char prefix — if the
        # prefix went first, the hash tail would stick behind "req-N".
        out = out.replace(h, ref)
        if len(h) >= 12:
            out = out.replace(h[:12], ref)
    return out


def plain_grant_message(req: dict, task_objective: str = "") -> dict:
    """Permission explanation for one grant request.

    req: a grant_requests row (dict) — needs tool, note, id.
    Returns {"user_text", "tool", "request_ref"}.

    ``user_text``: plain language, no grant_cli.py / hash / raw tool
    name — this is what the agent relays to a non-technical user.
    ``request_ref``: "req-N" — the only technical handle the agent
    sees. There is NO ``operator_text`` / ``args_hash_short`` here any
    more: both leaked to the user in the grant-hash leak incident via
    a tool result. Operator text lives in
    :func:`operator_grant_text` (CLI only).
    """
    tool = (req.get("tool") or "").strip()
    apa, risiko = describe_tool(tool)
    mengapa = _mengapa(req, task_objective)
    user_text = (
        "I need your permission first before I can continue:\n"
        f"\n• What I am asking: {apa}."
        f"\n• Why: {mengapa}."
        f"\n• The risk: {risiko}."
        '\n\nTo approve: reply "yes, allow it". The permission is '
        "activated from the server by the operator, then I try again "
        "in the next message and tell you the result."
        '\nTo refuse: reply "no". I will close this task '
        'as "cannot do it without permission" — nothing gets activated '
        "quietly."
    )
    return {
        "user_text": user_text,
        "tool": tool,
        "request_ref": request_ref(req),
    }


def waiting_line(req: dict, task_objective: str = "") -> str:
    """One honest status line: task still active, waiting for permission."""
    apa, _risiko = describe_tool((req.get("tool") or "").strip())
    return f"Task still active — waiting for permission: {apa}."
