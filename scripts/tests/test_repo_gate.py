"""repo_gate drift checks: green on a consistent tree, red on mutation.

Builds a minimal fixture repo (one plugin, one skill, one test file)
in a temp dir, copies the real scripts/repo_gate.py into it, and
proves each drift class the gate claims to catch actually turns it
red: root README skill count / skill listing / test-file count /
plugin version, manifest-vs-code tools and hooks, and
PLUGIN_VERSION vs plugin.yaml. Restoring the mutation returns green.

Stdlib unittest only, no Hermes, no network, no git required.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_GATE = Path(__file__).resolve().parent.parent / "repo_gate.py"

_PLUGIN_YAML = """name: mayo-demo
version: "1.2.3"
provides_tools:
  - demo_tool
provides_hooks:
  - pre_tool_call
config_schema: {}
"""

_PLUGIN_CODE = """PLUGIN_VERSION = "1.2.3"


def register(ctx):
    def _tool(name, desc, props, required, handler):
        ctx.register_tool(name=name, schema={}, handler=handler)

    _tool("demo_tool", "d", {}, [], lambda p, **k: "{}")
    ctx.register_hook("pre_tool_call", lambda **k: None)
"""

_ROOT_README = """# Demo

A set of one plugins and one skills.

| Package | Plugin | Tools |
|---|---|---|
| Demo | `mayo-demo` 1.2.3 | 1 |

Skills (`skills/`): `mayo-demo-skill`.

- 1 standalone test files.

[CHANGELOG.md](CHANGELOG.md)
[CONTRIBUTING.md](CONTRIBUTING.md)
[docs/troubleshooting.md](docs/troubleshooting.md)
[docs/upgrading-hermes.md](docs/upgrading-hermes.md)
"""


class RepoGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="repo-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "scripts").mkdir()
        shutil.copy(_GATE, self.tmp / "scripts" / "repo_gate.py")
        plugin = self.tmp / "plugins" / "mayo-demo"
        (plugin / "tests").mkdir(parents=True)
        (plugin / "plugin.yaml").write_text(_PLUGIN_YAML)
        (plugin / "__init__.py").write_text(_PLUGIN_CODE)
        (plugin / "README.md").write_text("# mayo-demo\n\n**Version:** 1.2.3\n")
        (plugin / "tests" / "test_demo.py").write_text("# fixture\n")
        skill = self.tmp / "skills" / "mayo-demo-skill"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# demo skill\n")
        (self.tmp / "README.md").write_text(_ROOT_README)
        (self.tmp / "docs").mkdir()
        for rel in (
            "CHANGELOG.md",
            "CONTRIBUTING.md",
            "docs/troubleshooting.md",
            "docs/upgrading-hermes.md",
        ):
            (self.tmp / rel).write_text("# fixture\n")

    def _gate(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.tmp / "scripts" / "repo_gate.py")],
            capture_output=True,
            text=True,
        )

    def _mutate(self, rel: str, old: str, new: str) -> None:
        path = self.tmp / rel
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def test_consistent_tree_green(self):
        out = self._gate()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_skill_count_drift_red(self):
        self._mutate("README.md", "one skills", "two skills")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("claims two skills", out.stdout)

    def test_skill_listing_drift_red(self):
        self._mutate("README.md", "`mayo-demo-skill`", "`mayo-other`")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("skill mayo-demo-skill not listed", out.stdout)

    def test_test_count_drift_red(self):
        self._mutate("README.md", "1 standalone test files", "9 standalone test files")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("standalone test files", out.stdout)

    def test_root_plugin_version_drift_red(self):
        self._mutate("README.md", "`mayo-demo` 1.2.3", "`mayo-demo` 1.2.4")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("mayo-demo 1.2.3 not listed", out.stdout)

    def test_manifest_tool_drift_red(self):
        self._mutate(
            "plugins/mayo-demo/plugin.yaml",
            "- demo_tool",
            "- demo_tool\n  - ghost_tool",
        )
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("provides_tools drift", out.stdout)

    def test_manifest_hook_drift_red(self):
        self._mutate(
            "plugins/mayo-demo/__init__.py",
            'register_hook("pre_tool_call"',
            'register_hook("post_tool_call"',
        )
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("provides_hooks drift", out.stdout)

    def test_plugin_version_drift_red(self):
        self._mutate(
            "plugins/mayo-demo/__init__.py",
            'PLUGIN_VERSION = "1.2.3"',
            'PLUGIN_VERSION = "1.2.4"',
        )
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("PLUGIN_VERSION=1.2.4", out.stdout)

    def test_missing_doc_red(self):
        (self.tmp / "CHANGELOG.md").unlink()
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("required doc CHANGELOG.md missing", out.stdout)

    def test_unlinked_doc_red(self):
        self._mutate("README.md", "CHANGELOG.md", "CHANGES.md")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("does not link CHANGELOG.md", out.stdout)

    def test_missing_config_schema_red(self):
        self._mutate("plugins/mayo-demo/plugin.yaml", "config_schema: {}\n", "")
        out = self._gate()
        self.assertEqual(out.returncode, 1)
        self.assertIn("no config_schema", out.stdout)

    def test_restore_returns_green(self):
        self._mutate("README.md", "one skills", "two skills")
        self.assertEqual(self._gate().returncode, 1)
        self._mutate("README.md", "two skills", "one skills")
        self.assertEqual(self._gate().returncode, 0)


if __name__ == "__main__":
    unittest.main()
