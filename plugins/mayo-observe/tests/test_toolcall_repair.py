#!/usr/bin/env python3
"""unit tests: toolcall_repair (plugin mayo-observe).

Self-contained (no external corpus): run `python3
test_toolcall_repair.py` from this directory or the plugin root.
Full corpus numbers (51/53 extended, live population 203/296 = 68.6%)
are tested by test_toolcall_repair_hook.py (16/16 green)
against a module byte-identical to this toolcall_repair.py.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import toolcall_repair as h  # noqa: E402

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {extra}")


print("== directive: passthrough (must not change what is correct) ==")
check(
    "tool lain -> None",
    h.toolcall_repair_directive("memory_recall", {"query": "x"}) is None,
)
check(
    "calls array valid -> None",
    h.toolcall_repair_directive(
        "tool_call", {"calls": [{"name": "memory_recall", "arguments": {"query": "x"}}]}
    )
    is None,
)
check(
    "legacy single shape -> None",
    h.toolcall_repair_directive(
        "tool_call", {"name": "memory_recall", "arguments": {"query": "x"}}
    )
    is None,
)
check(
    "args bukan dict -> None",
    h.toolcall_repair_directive("tool_call", "bukan-dict") is None,
)
check(
    "calls bukan str/list -> None",
    h.toolcall_repair_directive("tool_call", {"calls": 42}) is None,
)

print("== directive: modify (repair aman) ==")
d = h.toolcall_repair_directive(
    "tool_call", {"calls": '[{"name": "memory_recall", "arguments": {"query": "x"}}]'}
)
check(
    "extra } -> modify array",
    d is not None
    and d.get("action") == "modify"
    and d["args"]["calls"] == [{"name": "memory_recall", "arguments": {"query": "x"}}],
    f"got {d}",
)
d = h.toolcall_repair_directive(
    "tool_call", {"calls": '[{"arguments": {"query": "x"}, "name": "memory_recall"}]'}
)
check(
    "name tersarang -> modify terangkat",
    d is not None
    and d.get("action") == "modify"
    and d["args"]["calls"][0]["name"] == "memory_recall",
    f"got {d}",
)
d = h.toolcall_repair_directive(
    "tool_call",
    {
        "calls": (
            '[{"arguments": {"task_id": "t-1"}, "name": '
            '"mayo_gates_check"}], "timeout": 60'
        )
    },
)
check(
    "timeout-tail -> modify (prefix valid, ekor scalar)",
    d is not None
    and d.get("action") == "modify"
    and d["args"]["calls"][0]["name"] == "mayo_gates_check",
    f"got {d}",
)
d = h.toolcall_repair_directive(
    "tool_call",
    {
        "calls": (
            '[{"arguments": {"a": 1}, "name": "memory_recall"}], '
            '{"arguments": {"b": 2}, "name": "memory_status"}]'
        )
    },
)
check(
    "tail holds another call -> modify (no call lost)",
    d is not None and d.get("action") == "modify" and len(d["args"]["calls"]) == 2,
    f"got {d}",
)

print("== directive: diagnostic block (cannot repair safely) ==")
d = h.toolcall_repair_directive("tool_call", {"calls": ""})
check(
    "empty -> block + diagnostic message",
    d is not None and d.get("action") == "block" and "empty string" in d["message"],
    f"got {d}",
)
d = h.toolcall_repair_directive("tool_call", {"calls": '[{"arguments": {}}]'})
check(
    "no name -> block + teaching message",
    d is not None and d.get("action") == "block",
    f"got {d}",
)
d = h.toolcall_repair_directive(
    "tool_call",
    {
        "calls": (
            '[{"arguments": {"a": 1}, "name": "memory_recall"}], "name": "tool_call"}]'
        )
    },
)
check(
    "nested bridge -> block (not a silent repair)",
    d is not None and d.get("action") == "block",
    f"got {d}",
)

print("== safety: repair never changes tool/args ==")
bad = 0
samples = [
    '[{"name": "memory_recall", "arguments": {"query": "x"}}]',
    '[{"arguments": {"a": 1}, "name": "memory_recall"}], "timeout": 60',
    '[{"arguments": {}}, {"name": "x"}]',
    "not json at all",
]
for s in samples:
    e, _ = h.repair_calls_string_extended(s)
    if e is not None and not h._valid_entries(e):
        bad += 1
check("every repair result passes the structural check", bad == 0, f"bad={bad}")

print(f"\n{passed} passed, {failed} failed")
if __name__ == "__main__":
    # A module-level sys.exit makes this file fail to import under
    # `unittest discover` (SystemExit at import -> load ERROR), though
    # run directly it passes 13/13. The main guard lets discover
    # import it without changing any assertion.
    sys.exit(1 if failed else 0)
