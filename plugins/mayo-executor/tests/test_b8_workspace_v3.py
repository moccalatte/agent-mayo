"""Tests for: workspace moved to plugin config.

Run: python3 tests/test_b8_workspace_v3.py
No Hermes needed. Precedence under test:
  config workspace.path (explicit) > MAYO_WORKSPACE env (DEPRECATED
  fallback, one warning per process) > derived from plugin-data > None.
Standalone gates_check.py / cli.py keep the env fallback (they have no
access to ctx/config); in-process callers pass the config value through.
"""

import importlib.util
import os
import sys
import types
import warnings
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_b8v3"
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


_config = _load("config")
_gates_m = _load("gates")
_executor_m = _load("executor")

Settings = _config.Settings
resolve_workspace = _gates_m.resolve_workspace
Executor = _executor_m.Executor

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"  {'PASS' if cond else 'FAIL'}: {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def main():
    old_env = os.environ.get("MAYO_WORKSPACE")
    if "MAYO_WORKSPACE" in os.environ:
        del os.environ["MAYO_WORKSPACE"]
    try:
        # -- config plumbing -------------------------------------------
        check(
            "Settings default workspace.path is empty", Settings().workspace_path == ""
        )
        check(
            "Settings override workspace.path is stripped",
            Settings(overrides={"workspace.path": "  /tmp/ws-x  "}).workspace_path
            == "/tmp/ws-x",
        )
        check(
            "Settings workspace.path falls back to DEFAULTS",
            Settings().get("workspace.path", None) == "",
        )

        # -- precedence: explicit (config) beats env -------------------
        os.environ["MAYO_WORKSPACE"] = "/tmp/env-ws"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                got = resolve_workspace("/tmp/cfg-ws")
            check(
                "explicit (config) beats MAYO_WORKSPACE env",
                str(got) == "/tmp/cfg-ws",
                f"got={got}",
            )
        finally:
            del os.environ["MAYO_WORKSPACE"]

        # -- env fallback still works, warns exactly once --------------
        os.environ["MAYO_WORKSPACE"] = "/tmp/env-ws"
        try:
            _gates_m._ENV_WARNED = False
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                got1 = resolve_workspace()
                got2 = resolve_workspace()
            dep = [
                w
                for w in caught
                if issubclass(w.category, DeprecationWarning)
                and "MAYO_WORKSPACE" in str(w.message)
            ]
            check(
                "env fallback still resolves the workspace",
                str(got1) == "/tmp/env-ws" and str(got2) == "/tmp/env-ws",
                f"got={got1}",
            )
            check(
                "env fallback warns DeprecationWarning exactly once",
                len(dep) == 1,
                f"warnings={len(dep)}",
            )
        finally:
            del os.environ["MAYO_WORKSPACE"]
            _gates_m._ENV_WARNED = False

        # -- no explicit, no env, plugin-local data/ -> None -----------
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            check(
                "no config/env + plugin-local data/ -> None",
                resolve_workspace() is None,
            )

        # -- plugin.yaml declares the key -------------------------------
        _yaml = (_PARENT / "plugin.yaml").read_text()
        check(
            'plugin.yaml has workspace.path {type: str, default: ""}',
            'workspace.path: {type: str, default: ""' in _yaml,
        )

        # -- executor threads config into the goal-machine gate cmd -----
        os.environ["MAYO_WORKSPACE"] = "/tmp/env-ws"
        try:
            ex = Executor(
                settings=Settings(overrides={"workspace.path": "/tmp/cfg-ws"})
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                cmd = ex._goal_gate_cmd("/tmp/x/GATES.md", "abc123", "t-1")
            check(
                "goal gate cmd carries --cwd from CONFIG, not env",
                "--cwd /tmp/cfg-ws" in cmd and "/tmp/env-ws" not in cmd,
                f"cmd={cmd}",
            )
        finally:
            del os.environ["MAYO_WORKSPACE"]

        # -- executor without config still honours env (fallback) -------
        os.environ["MAYO_WORKSPACE"] = "/tmp/env-ws"
        try:
            ex = Executor(settings=Settings())
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                cmd = ex._goal_gate_cmd("/tmp/x/GATES.md", "abc123", "t-1")
            check(
                "goal gate cmd falls back to env when config empty",
                "--cwd /tmp/env-ws" in cmd,
                f"cmd={cmd}",
            )
        finally:
            del os.environ["MAYO_WORKSPACE"]
    finally:
        if old_env is None:
            os.environ.pop("MAYO_WORKSPACE", None)
        else:
            os.environ["MAYO_WORKSPACE"] = old_env

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
