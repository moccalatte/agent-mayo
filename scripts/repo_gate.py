#!/usr/bin/env python3
"""Repository gate — stdlib only, no ruff.

Called by pre-commit, CI, and manually. Checks:
  1. Version drift: every plugins/mayo-*/README.md must mention the
     version from its plugin.yaml (same number, anywhere in the README).
  2. Root README truth: every plugin (name + version) and every skill
     directory is listed, and the stated plugin/skill/test-file
     counts match the tree.
  3. Manifest vs code: provides_tools / provides_hooks in plugin.yaml
     equal the tools/hooks the code actually registers (AST scan:
     ``_tool("name", ...)`` calls, ``TOOL_SCHEMAS``/``SCHEMAS`` dict
     keys, ``register_hook("name", ...)`` calls).
  4. PLUGIN_VERSION (or _VERSION / VERSION where that is the plugin
     version constant) in code equals plugin.yaml.
  5. Oversized files: tracked files over 500 KB are rejected (raw
     transcripts/dumps do not belong in the repo).
  6. Docs surface: CHANGELOG.md, CONTRIBUTING.md,
     docs/troubleshooting.md and docs/upgrading-hermes.md exist and
     are linked from the root README; every plugin.yaml declares a
     config_schema (empty {} is a stated "no config keys" contract).

Exit 0 when everything passes; 1 plus a findings list otherwise.
Ruff (check + format) runs as a separate hook, not here.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 500 * 1024

_WORD_NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


def plugin_version(plugin_yaml: Path) -> str:
    m = re.search(
        r'^version:\s*["\']?([0-9]+\.[0-9]+\.[0-9]+)', plugin_yaml.read_text(), re.M
    )
    if not m:
        raise ValueError(f"no version found in {plugin_yaml}")
    return m.group(1)


def _manifest_list(yaml_text: str, key: str) -> list[str]:
    m = re.search(rf"^{key}:\n((?:  - .+\n)+)", yaml_text, re.M)
    if not m:
        return []
    return [line.strip()[2:].strip() for line in m.group(1).splitlines()]


def _code_surface(plugin_dir: Path) -> tuple[set[str], set[str], dict[str, str]]:
    """Tools/hooks registered in code + version constants, via AST."""
    tools: set[str] = set()
    hooks: set[str] = set()
    versions: dict[str, str] = {}
    for path in sorted(plugin_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    if name == "_tool":
                        tools.add(first.value)
                    elif name == "register_hook":
                        hooks.add(first.value)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                value = node.value
                for target in targets:
                    if not isinstance(target, ast.Name):
                        continue
                    if "SCHEMA" in target.id and isinstance(value, ast.Dict):
                        for key in value.keys:
                            if isinstance(key, ast.Constant) and isinstance(
                                key.value, str
                            ):
                                tools.add(key.value)
                    if target.id in ("PLUGIN_VERSION", "_VERSION", "VERSION") and (
                        isinstance(value, ast.Constant) and isinstance(value.value, str)
                    ):
                        versions.setdefault(target.id, value.value)
    return tools, hooks, versions


def check_drift() -> list[str]:
    problems = []
    for yaml_path in sorted((ROOT / "plugins").glob("mayo-*/plugin.yaml")):
        name = yaml_path.parent.name
        version = plugin_version(yaml_path)
        readme = yaml_path.parent / "README.md"
        if not readme.is_file():
            problems.append(f"{name}: README.md missing")
            continue
        if version not in readme.read_text():
            problems.append(
                f"{name}: README does not mention version {version} "
                f"(plugin.yaml) — drift"
            )
    return problems


def check_manifest_vs_code() -> list[str]:
    problems = []
    for yaml_path in sorted((ROOT / "plugins").glob("mayo-*/plugin.yaml")):
        plugin_dir = yaml_path.parent
        name = plugin_dir.name
        yaml_text = yaml_path.read_text()
        tools, hooks, versions = _code_surface(plugin_dir)
        for label, manifest, code in (
            ("provides_tools", set(_manifest_list(yaml_text, "provides_tools")), tools),
            ("provides_hooks", set(_manifest_list(yaml_text, "provides_hooks")), hooks),
        ):
            if manifest != code:
                problems.append(
                    f"{name}: {label} drift — manifest-only "
                    f"{sorted(manifest - code)}, code-only {sorted(code - manifest)}"
                )
        version = plugin_version(yaml_path)
        # PLUGIN_VERSION is authoritative where present; _VERSION next;
        # bare VERSION only when it is the plugin's sole version
        # constant (mayo-memory), not per-module versions (mayo-data).
        for const in ("PLUGIN_VERSION", "_VERSION", "VERSION"):
            if const in versions:
                if versions[const] != version:
                    problems.append(
                        f"{name}: {const}={versions[const]} != plugin.yaml "
                        f"version {version} — drift"
                    )
                break
    return problems


def _test_file_count() -> int:
    patterns = (
        "plugins/*/tests/test_*.py",
        "skills/*/tests/test_*.py",
        "agent-hooks/tests/test_*.py",
        "scripts/tests/test_*.py",
    )
    return sum(len(list(ROOT.glob(p))) for p in patterns)


def check_root_readme() -> list[str]:
    problems = []
    readme_path = ROOT / "README.md"
    if not readme_path.is_file():
        return ["root README.md missing"]
    readme = readme_path.read_text()

    plugins = sorted((ROOT / "plugins").glob("mayo-*/plugin.yaml"))
    for yaml_path in plugins:
        name = yaml_path.parent.name
        version = plugin_version(yaml_path)
        if f"`{name}` {version}" not in readme:
            problems.append(
                f"root README: plugin {name} {version} not listed "
                f"as `{name}` {version} — drift"
            )

    skills = sorted(p.name for p in (ROOT / "skills").glob("mayo-*") if p.is_dir())
    for skill in skills:
        if f"`{skill}`" not in readme:
            problems.append(f"root README: skill {skill} not listed — drift")

    m = re.search(r"(\w+) plugins and (\w+) skills", readme)
    if not m:
        problems.append("root README: '<n> plugins and <n> skills' claim missing")
    else:
        claimed_plugins = _WORD_NUMBERS.get(m.group(1).lower())
        claimed_skills = _WORD_NUMBERS.get(m.group(2).lower())
        if claimed_plugins != len(plugins):
            problems.append(
                f"root README: claims {m.group(1)} plugins, "
                f"tree has {len(plugins)} — drift"
            )
        if claimed_skills != len(skills):
            problems.append(
                f"root README: claims {m.group(2)} skills, "
                f"tree has {len(skills)} — drift"
            )

    m = re.search(r"(\d+) standalone test files", readme)
    if not m:
        problems.append("root README: '<n> standalone test files' claim missing")
    elif int(m.group(1)) != _test_file_count():
        problems.append(
            f"root README: claims {m.group(1)} standalone test files, "
            f"tree has {_test_file_count()} — drift"
        )
    return problems


_REQUIRED_DOCS = (
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "docs/troubleshooting.md",
    "docs/upgrading-hermes.md",
)


def check_docs() -> list[str]:
    problems = []
    readme_path = ROOT / "README.md"
    readme = readme_path.read_text() if readme_path.is_file() else ""
    for rel in _REQUIRED_DOCS:
        if not (ROOT / rel).is_file():
            problems.append(f"required doc {rel} missing")
        elif rel not in readme:
            problems.append(f"root README does not link {rel} — drift")
    for yaml_path in sorted((ROOT / "plugins").glob("mayo-*/plugin.yaml")):
        if not re.search(r"^config_schema:", yaml_path.read_text(), re.M):
            problems.append(
                f"{yaml_path.parent.name}: plugin.yaml has no "
                "config_schema (declare {} if there are no config keys)"
            )
    return problems


def check_size() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True)
    if out.returncode == 0:
        rels = out.stdout.decode().split("\0")
    else:
        # No git checkout (archive extract / gate test fixture): walk
        # the product tree instead of crashing.
        rels = [
            str(p.relative_to(ROOT))
            for base in ("plugins", "skills", "scripts", "agent-hooks")
            for p in (ROOT / base).rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        ]
    problems = []
    for rel in rels:
        if not rel or rel.startswith("build/"):
            # build/ is the internal work archive, excluded from lint
            # and from the public tree; the size guard protects the
            # product tree (plugins/, skills/, scripts/, agent-hooks/).
            continue
        p = ROOT / rel
        try:
            size = p.stat().st_size
        except FileNotFoundError:
            continue  # tracked but deleted in the working tree
        if size > MAX_BYTES:
            problems.append(f"{rel}: {size} byte (>500 KB)")
    return problems


def main() -> int:
    problems = (
        check_drift()
        + check_manifest_vs_code()
        + check_root_readme()
        + check_docs()
        + check_size()
    )
    if problems:
        print("repo_gate: FAIL")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(
        "repo_gate: OK (no version/manifest/README drift, no oversized product files)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
