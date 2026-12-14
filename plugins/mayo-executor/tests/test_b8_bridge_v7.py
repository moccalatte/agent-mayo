"""Tests for: the mayo-observe bridge loads ONE copy.

Run: python3 tests/test_b8_bridge_v7.py
No Hermes needed — the sibling-directory loader (repo layout) is the
same path production uses when ``hermes_plugins.mayo_observe`` is
absent; the hermes-package path is exercised with a fake package
injected into sys.modules.

What is locked here (.2):
  1. load_observe returns identical module objects across calls
     no second copy of search/lessons/session_inject.
  2. The synthetic sibling package ``mayo_observe_bridge`` is created
     at most once.
  3. When ``hermes_plugins.mayo_observe`` IS importable it wins and
     no synthetic package is created at all.
  4. The dependency is declared explicitly in plugin.yaml
     (requires_plugins: mayo-observe) — advisory per Hermes docs, but
     load order + a clear warning when observe is missing.

Deliberately NOT a byte-identical shared copy (mayo_text.py
precedent): search/lessons/session_inject are whole subsystems that
OWN observe state (lessons.db; search reads state.db). Copying them
into executor would fork that state — two LessonStores on one file,
two searches that can drift — and would move the state.db
dependency into executor. See lessons_bridge.py docstring.
"""

import importlib.util
import sys
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_b8v7"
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


_bridge = _load("lessons_bridge")
load_observe = _bridge.load_observe

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"  {'PASS' if cond else 'FAIL'}: {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _fake_hermes_pkg():
    """Inject a fake hermes_plugins.mayo_observe into sys.modules."""
    saved = {}
    for name in (
        "hermes_plugins",
        "hermes_plugins.mayo_observe",
        "hermes_plugins.mayo_observe.search",
        "hermes_plugins.mayo_observe.lessons",
        "hermes_plugins.mayo_observe.session_inject",
    ):
        saved[name] = sys.modules.get(name, None)
    root = types.ModuleType("hermes_plugins")
    root.__path__ = []
    pkg = types.ModuleType("hermes_plugins.mayo_observe")
    pkg.__path__ = []
    search = types.ModuleType("hermes_plugins.mayo_observe.search")
    lessons = types.ModuleType("hermes_plugins.mayo_observe.lessons")
    inject = types.ModuleType("hermes_plugins.mayo_observe.session_inject")
    for m in (search, lessons, inject):
        m._b8_fake = True
    sys.modules["hermes_plugins"] = root
    sys.modules["hermes_plugins.mayo_observe"] = pkg
    sys.modules["hermes_plugins.mayo_observe.search"] = search
    sys.modules["hermes_plugins.mayo_observe.lessons"] = lessons
    sys.modules["hermes_plugins.mayo_observe.session_inject"] = inject
    return saved


def _remove_fake_hermes_pkg(saved):
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


def main():
    # -- 3. hermes package path wins, no synthetic package created ----
    saved = _fake_hermes_pkg()
    try:
        sys.modules.pop("mayo_observe_bridge", None)
        got = load_observe()
        check(
            "hermes package path wins over sibling fallback",
            got is not None and all(getattr(m, "_b8_fake", False) for m in got),
            f"got={got}",
        )
        check(
            "no synthetic bridge package created on hermes path",
            "mayo_observe_bridge" not in sys.modules,
        )
    finally:
        _remove_fake_hermes_pkg(saved)

    # -- 1+2. sibling fallback: one copy, created once -----------------
    sys.modules.pop("mayo_observe_bridge", None)
    first = load_observe()
    check(
        "sibling fallback loads (search, lessons, session_inject)",
        first is not None and len(first) == 3,
        f"got={first}",
    )
    pkg_first = sys.modules.get("mayo_observe_bridge")
    check(
        "synthetic bridge package created exactly once (first load)",
        pkg_first is not None,
    )
    second = load_observe()
    check(
        "repeated load_observe() returns IDENTICAL module objects",
        second is not None and all(a is b for a, b in zip(first, second, strict=False)),
    )
    check(
        "synthetic bridge package object unchanged on second load",
        sys.modules.get("mayo_observe_bridge") is pkg_first,
    )
    check(
        "bridge modules are the real observe modules (not fakes)",
        first is not None and not any(getattr(m, "_b8_fake", False) for m in first),
    )

    # -- 4. dependency declared in the manifest -------------------------
    _yaml = (_PARENT / "plugin.yaml").read_text()
    check(
        "plugin.yaml declares requires_plugins: mayo-observe",
        "requires_plugins:" in _yaml and "id: mayo-observe" in _yaml,
        "requires_plugins / id: mayo-observe missing",
    )
    check(
        "plugin.yaml pins the observe range the bridge was built on",
        'version_range: ">=0.3.0,<0.4.0"' in _yaml,
    )

    # -- sanity: the sibling target is real ------------------------------
    odir = _bridge.observe_dir()
    check(
        "observe_dir() points at a real mayo-observe/ with search.py",
        (odir / "search.py").is_file(),
        f"dir={odir}",
    )

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
