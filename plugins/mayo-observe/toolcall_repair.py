#!/usr/bin/env python3
"""Tool-call repair as a Hermes ``pre_tool_call`` hook.

Not a core patch. Mechanism (verified in the Hermes source): the
``pre_tool_call`` hook (plugin + shell) runs BEFORE the bridge tool
normalizes the batch, and a ``{"action": "modify", "args":...}``
directive is shallow-merged into the arguments, while
``{"action": "block", "message"}`` becomes the tool result. So the
hook sees the ``tool_call`` invocation as-is AND can rewrite
``args["calls"]`` before normalization — the claim "hooks only
allow/block, never mutate" is wrong at this layer; it holds only
inside ``handle_function_call``, where the bridge has already run.

Contents:
- ``repair_calls_string`` (unchanged original): repairs the common
  malformed shapes — a calls array serialized as a string, trailing
  prose, and similar — covering most of the measured corpus. That
  corpus is a biased sample, so the number is a floor, not a rate.
- ``repair_calls_string_extended``: additionally takes a valid array
  prefix when the tail is not another call, and removes a first
  premature array closer. On the full measured population of
  malformed batch calls, the extended repair recovers roughly two
  thirds; the remainder cannot be repaired safely and gets a
  diagnostic block message, never a guessed repair.
- ``toolcall_repair_directive(tool_name, args)``: the hook entry
  point. tool_name == "tool_call" with a string calls -> modify
  (when the repair passes re-parse + structural check) / diagnostic
  block (when it does not) / None (calls already an array, legacy
  single shape, or another tool).

Standard library only. Deterministic, stateless, no model calls, no
I/O.
"""

import json
import re

_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_]+(__[A-Za-z0-9_]+)*$")


def _looks_like_tool_name(s):
    return isinstance(s, str) and bool(_TOOL_NAME_RE.match(s)) and len(s) <= 128


def _valid_entries(parsed):
    """Structural check: a list of {name, arguments-dict} with plausible names."""
    if not isinstance(parsed, list) or not parsed:
        return False
    for e in parsed:
        if not isinstance(e, dict):
            return False
        if not _looks_like_tool_name(e.get("name")):
            return False
        if not isinstance(e.get("arguments"), dict):
            return False
    return True


def _try_parse(s):
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError:
        return None
    return parsed if _valid_entries(parsed) else None


def repair_calls_string(s):
    """Try to repair a malformed `calls` JSON string.

    Returns (entries, None) on success, (None, defect_description) on failure.
    Repairs are conservative: every candidate must re-parse AND pass the
    structural check before it is accepted.
    """
    if not isinstance(s, str):
        return None, "calls is not a string"
    text = s.strip()
    if not text:
        return None, "calls is an empty string (no entries to dispatch)"

    # as-is.
    parsed = _try_parse(text)
    if parsed is not None:
        return parsed, None

    # truncated tail — the model drops the final `]` (msgs 13897, 13921,
    # 13925: error column == string length, parser hits EOF inside the array)
    # or the element close + `]` (msg 11973-class would need a name too, so
    # only try the bracket(s) — never invent a missing "name").
    for suffix in ("]", "}]"):
        parsed = _try_parse(text + suffix)
        if parsed is not None:
            return parsed, None

    # extra `}` at the exact spot the parser chokes on. The model closes
    # the outer {"calls":...} object inside the string as well (35/43 end
    # with `}}]`), or over-closes a nested object (msg 13807: `}}}],` inside
    # a nested {"calls": [...]}). Delete the offending `}` and re-parse;
    # repeat up to 4 times. Each candidate must re-parse AND pass the
    # structural check.
    candidate = text
    for _ in range(4):
        try:
            parsed = json.loads(candidate)
            if _valid_entries(parsed):
                return parsed, None
            break
        except json.JSONDecodeError as e:
            if (
                e.msg == "Expecting ',' delimiter"
                and candidate[e.pos : e.pos + 1] == "}"
            ):
                candidate = candidate[: e.pos] + candidate[e.pos + 1 :]
                continue
            break
    else:
        parsed = _try_parse(candidate)
        if parsed is not None:
            return parsed, None
    parsed = _try_parse(candidate)
    if parsed is not None:
        return parsed, None

    # premature array close — `[{...}], "name": "<same>"}, {...}]` or
    # `[{...}],\n}, {...}` (array closed after the first element, entries
    # continue). Remove the stray close + duplicated name, re-parse.
    candidate = re.sub(
        r"\}\]\s*,\s*\"name\"\s*:\s*\"([^\"]+)\"\s*\}\s*,",
        lambda m: "}, ",
        text,
        count=1,
    )
    if candidate != text:
        candidate2 = candidate.rstrip()
        if not candidate2.endswith("]"):
            candidate2 += "]"
        parsed = _try_parse(candidate2)
        if parsed is not None:
            return parsed, None
    candidate = re.sub(r"\}\]\s*,\s*\}\s*,", "}, ", text, count=1)
    if candidate != text:
        candidate2 = candidate.rstrip()
        if not candidate2.endswith("]"):
            candidate2 += "]"
        parsed = _try_parse(candidate2)
        if parsed is not None:
            return parsed, None

    # terminal premature array close — single entry, name written AFTER
    # the array close: `[{"arguments": {...}], "name": "X"}]` (5 occurrences
    # in turn 2, msgs 13863–13871: the agent re-sent a SHORTER copy each
    # retry, columns 601→525→471→375→272, same defect every time). Move the
    # name back inside the element. (msg 13863 also drops the final `]`
    # the array is never closed — so the trailing `]` is optional here.)
    candidate = re.sub(
        r"\}\s*\]\s*,\s*\"name\"\s*:\s*\"([^\"]+)\"\s*\}\s*\]?$",
        lambda m: '}, "name": "%s"}]' % m.group(1),
        text,
        count=1,
    )
    if candidate != text:
        parsed = _try_parse(candidate)
        if parsed is not None:
            return parsed, None

    # `name` nested inside `arguments` instead of as a sibling key.
    # Parse leniently: pull the element apart with a regex, hoist the name out.
    m = re.fullmatch(
        r"\[\s*\{\s*\"arguments\"\s*:\s*(\{.*\})\s*(?:\}\s*)?\]",
        text,
        flags=re.DOTALL,
    )
    if m:
        try:
            args = json.loads(m.group(1))
        except json.JSONDecodeError:
            args = None
        if isinstance(args, dict) and _looks_like_tool_name(args.get("name")):
            name = args.pop("name")
            entries = [{"name": name, "arguments": args}]
            if _valid_entries(entries):
                return entries, None

    # Unrepairable: describe the defect precisely instead of the bare
    # JSONDecodeError (the model repeated the identical mistake 8x in a row
    # in t1 — the old message teaches nothing).
    text[-60:]
    if text.endswith("}}]"):
        defect = "your calls string ends with '}}]' — one '}' too many"
    elif text.endswith('"}]') and '"name"' not in text:
        defect = "your calls entry has no 'name' key and its object is never closed"
    elif text.startswith('",'):
        defect = (
            "your calls string starts mid-object ('\", ...') — it is a fragment, not "
            "an array"
        )
    else:
        try:
            json.loads(text)
            defect = (
                "your calls string parses as JSON but is not a [{name, arguments}] "
                "array"
            )
        except json.JSONDecodeError as e:
            defect = (
                f"your calls string is not valid JSON ({e.msg} at column {e.colno})"
            )
    retry = (
        '{"calls":[{"name":"<exact tool name>","arguments":{...}}]} — '
        "'calls' must be a JSON ARRAY (not a string), one object per call, "
        "each with 'name' and 'arguments' as sibling keys."
    )
    return None, f"tool_call 'calls' rejected: {defect}. Retry with only: {retry}"


_SAFE_TAIL_RE = re.compile(
    r"""\s*[}\]]*\s*(,\s*"[A-Za-z0-9_]+":\s*("[^"]*"|\d+|true|false|null))*\s*"""
)


def repair_calls_string_extended(s):
    """repair + +. Same contract as repair_calls_string."""
    entries, _err = repair_calls_string(s)
    if entries is not None:
        return entries, None
    if not isinstance(s, str):
        return None, "calls is not a string"
    text = s.strip()
    # valid [{name, arguments}] prefix + tail that holds NO further
    # call (no "name"/"tool"/"arguments" key) and nothing but stray closers
    # and scalar key-values (e.g. ', "timeout": 60'). Dropping such a tail
    # cannot lose a call; a tail with a call in it is NOT dropped here.
    try:
        val, end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        val, end = None, None
    if _valid_entries(val):
        tail = text[end:]
        if not re.search(r'"(name|tool|arguments)"', tail) and _SAFE_TAIL_RE.fullmatch(
            tail
        ):
            return val, None
    # remove the FIRST premature array close ('}]' + ',') and
    # re-parse; the structural check still guards every acceptance.
    candidate = re.sub(r"\}\]\s*,", "}, ", text, count=1)
    if candidate != text:
        candidate2 = candidate.rstrip()
        if not candidate2.endswith("]"):
            candidate2 += "]"
        parsed = _try_parse(candidate2)
        if parsed is not None:
            return parsed, None
    _, err = repair_calls_string(s)
    return None, err


def toolcall_repair_directive(tool_name, args):
    """Hook entry point. Returns a pre_tool_call directive dict or None.

    - tool_name != "tool_call" -> None (not this hook's business).
    - calls already a list / legacy single shape -> None (core handles it).
    - calls string + repair succeeds -> {"action": "modify",
      "args": {"calls": <array>}} (shallow-merge: only the "calls" key
      is replaced; other keys are kept).
    - calls string + repair fails -> {"action": "block", "message":
      <diagnostic: defect name + the correct retry shape>}.
    - args not a dict / calls neither str nor list -> None.
    """
    if tool_name != "tool_call" or not isinstance(args, dict):
        return None
    calls = args.get("calls")
    if not isinstance(calls, str):
        return None
    entries, err = repair_calls_string_extended(calls)
    if entries is not None:
        return {"action": "modify", "args": {"calls": entries}}
    # Every block must teach: if the diagnostic does not yet carry the
    # retry shape (empty case), attach the same correct shape. The block
    # message becomes the tool result — a model given only "error" will
    # repeat the identical defect (8x). Hook layer, not a base-repair change.
    msg = err or "tool_call 'calls' rejected: unrepairable malformed string."
    if "Retry with only" not in msg:
        msg += (
            ' Retry with only: {"calls":[{"name":"<exact tool name>",'
            "\"arguments\":{...}}]} — 'calls' must be a JSON ARRAY (not a "
            "string), one object per call, each with 'name' and 'arguments' "
            "as sibling keys."
        )
    return {"action": "block", "message": msg}


if __name__ == "__main__":
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else "runs/toolcall-calls-corpus.json"
    with open(path) as f:
        corpus = json.load(f)
    from collections import Counter

    outcomes = Counter()
    failures = []
    for item in corpus:
        s = item["calls"]
        entries, err = repair_calls_string(s)
        if entries is not None:
            outcomes["repaired"] += 1
        else:
            outcomes["unrepairable"] += 1
            failures.append((item["err_msg_id"], item["session"][:14], err))
    print("corpus size:", len(corpus))
    print("outcomes:", dict(outcomes))
    print("repair rate: %.1f%%" % (100.0 * outcomes["repaired"] / len(corpus)))
    print("== unrepairable ==")
    for f in failures:
        print(f)
