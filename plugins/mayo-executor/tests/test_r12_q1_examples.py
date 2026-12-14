"""Parameter examples in the most-described mayo-executor tool
descriptions — mayo_task_checkpoint + mayo_gates_check.

Run: python3 tests/test_r12_q1_examples.py
No Hermes needed. This test MUST FAIL at HEAD (before) and pass after.

Background (live data, n=21 sessions): 18 tool_describe calls
(16 allow + 2 deny first-call), 54 names. mayo_gates_check 10x +
mayo_task_checkpoint 9x = 19/54 names (35%); these two executor
tools + core_phase/core_task (9x/6x) form the routine learning
bundle described repeatedly, including again in the same session
(A'''). Of 65 audited MAYO tool descriptions (45 via AST + 20
inline), ONLY core_resume carried a complete CALL example.

Both descriptions carry a short JSON parameter example, the
core_resume pattern ("Example:..."). Requirement: the example must
sit WITHIN the first 500 characters of the description so it
survives tool_search truncation — mayo_task_checkpoint was already
587 characters before, so its example is inserted after the first
sentence, not at the tail. mayo_gates_check stays <= 500 characters
in total.
"""

import json
import re
import sys
import types
from pathlib import Path

import importlib.util

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r12q1"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns


def _load(mod_name):
    spec = importlib.util.spec_from_file_location(
        f"{_PKG}.{mod_name}", _PARENT / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_tools_m = _load("tools")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'OK' if ok else 'FAIL'}] {name} {detail}")


def _example_json(desc):
    """First JSON object after the 'Example:' marker; None if absent."""
    m = re.search(r"Example[^:]*:\s*(\{[^}]*\})", desc)
    if not m:
        return None, -1
    try:
        return json.loads(m.group(1)), m.start(1)
    except json.JSONDecodeError:
        return None, -1


def main():
    print("checkpoint + gates_check parameter examples")
    schemas = _tools_m.SCHEMAS

    desc = schemas["mayo_gates_check"]["description"]
    ex, off = _example_json(desc)
    check("gates_check: JSON example present", ex is not None)
    check(
        "gates_check: example carries task_id",
        isinstance(ex, dict) and "task_id" in ex,
        f"ex={ex}",
    )
    check(
        "gates_check: total description <= 500 characters",
        len(desc) <= 500,
        f"len={len(desc)}",
    )

    desc = schemas["mayo_task_checkpoint"]["description"]
    ex, off = _example_json(desc)
    check("checkpoint: JSON example present", ex is not None)
    check(
        "checkpoint: example carries task_id + phase + phase_status",
        isinstance(ex, dict) and {"task_id", "phase", "phase_status"} <= set(ex),
        f"ex={ex}",
    )
    check(
        "checkpoint: example starts WITHIN the first 500 characters",
        0 <= off < 500,
        f"offset={off} len={len(desc)}",
    )
    check(
        "checkpoint: old content intact (cross-session confirm + token still named)",
        "confirm_other_session" in desc and "confirm_token" in desc,
    )

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
