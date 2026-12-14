"""Inject ``_session_id`` into ``social_search`` calls.

The two-distinct-phrases-per-DB stopping rule is enforced on the tool
side (the MCP server's ``_SearchGuard``, keyed by
(session_id, db_path), with persistent SQLite state). The MCP server
does not receive a session id from the host, so this plugin's
``pre_tool_call`` hook injects ``_session_id`` into the arguments of
every ``social_search`` call through a ``{"action": "modify", ...}``
directive.

Two call shapes must both be handled, because ``pre_tool_call`` does
not always see the bridge form. On the one-shot worker path the host
unwraps the bridge ``tool_call`` first and calls the hook per inner
tool, so the hook sees ``mcp__mayo_social_search__social_search``
directly, with no ``_session_id``; the bridge ``tool_call`` form is
only visible on the chat-bridge path. Handling only the bridge form
would leave the guard inactive in every one-shot session:

  (A) direct: tool_name is ``mcp__mayo_social_search__social_search``
      (or bare ``social_search``, defensively) -> modify that tool's
      own arguments;
  (B) bridge: tool_name is ``tool_call`` with a ``calls`` list ->
      modify ``args["calls"]``.

Both branches are idempotent: if the hook runs twice for the same
call (bridge, then per inner tool), it writes the same session id,
so there is no double effect. The value is always overwritten with
the hook's session id, never kept from the agent, so the agent
cannot rotate a forged id to escape the guard.

Why injection instead of blocking in the hook: the hook knows the
session id but not the search results (the best hit so far), while
the MCP server knows the results but not the session. Injecting one
argument connects the two without fragile parsing of bridge results
and without re-running the search in the gateway process.

Fail-open: anything malformed (unknown tool name, ``calls`` not a
list, arguments not a dict, empty session id) returns None, so search
runs without the guard instead of failing. This function never
blocks; the MCP server blocks a third distinct phrase with the
``search_stop`` error.

Composition with other hooks: a repair hook that only modifies a
malformed string ``calls`` value and this hook, which only modifies
an already-list ``calls``, can never both modify the same bridge
invocation, so their directives cannot overwrite each other. For the
direct form, other hooks return allow, not modify.

Stdlib only; imports no plugin package, so tests can import it
without a host context.
"""

from __future__ import annotations

from typing import Any

# social_search tool names as seen through the bridge (B) and as the
# hook sees them after a one-shot worker unwraps the bridge (A). The
# bare form is covered defensively.
MCP_SOCIAL_SEARCH_NAMES = frozenset(
    {
        "mcp__mayo_social_search__social_search",
        "social_search",
    }
)


def inject_session_id(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
) -> dict[str, Any] | None:
    """Inject ``_session_id`` into every ``social_search`` call.

    Returns a modify directive, or None when there is nothing to
    change or the input is malformed (fail-open; see the module
    docstring). Two shapes: (A) the direct MCP tool name modifies
    that tool's arguments; (B) ``tool_call`` with a ``calls`` list
    modifies ``args["calls"]``. ``_session_id`` is always overwritten
    with the hook's session id: only the hook knows the real one, and
    keeping an agent-supplied value would let the agent rotate forged
    ids past the guard.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if not isinstance(args, dict):
        return None
    sid = session_id.strip()
    if tool_name in MCP_SOCIAL_SEARCH_NAMES:
        # (A) Direct call (one-shot worker / cron path): args are the
        # social_search arguments themselves; the shallow-merge
        # modify adds _session_id to them.
        new_args = dict(args)
        new_args["_session_id"] = sid
        if new_args == args:
            return None
        return {"action": "modify", "args": new_args}
    if tool_name != "tool_call":
        return None
    calls = args.get("calls")
    if not isinstance(calls, list):
        # A malformed string is the repair hook's job; never return a
        # modify that would overwrite its fix.
        return None
    changed = False
    new_calls: list[Any] = []
    for entry in calls:
        if not isinstance(entry, dict):
            new_calls.append(entry)
            continue
        if entry.get("name") not in MCP_SOCIAL_SEARCH_NAMES:
            new_calls.append(entry)
            continue
        inner = entry.get("arguments")
        if not isinstance(inner, dict):
            new_calls.append(entry)
            continue
        new_entry = dict(entry)
        new_inner = dict(inner)
        new_inner["_session_id"] = sid
        new_entry["arguments"] = new_inner
        new_calls.append(new_entry)
        changed = True
    if not changed:
        return None
    return {"action": "modify", "args": {"calls": new_calls}}
