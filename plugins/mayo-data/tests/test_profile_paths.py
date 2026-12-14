"""Active-profile path parameterization (B2): no hardcoded "mayo".

Simulates installing the plugins into a non-mayo profile
(``profiles/kerja/plugins/...`` in a temp home) and proves every
live path resolves under kerja — corpus DB defaults, manifests,
social status, the MCP server's default DB dir, and the mayo-memory
DB hint. Also proves the mayo profile itself resolves exactly as
before, and that an undeterminable profile fails loud / shows a
<profile> placeholder instead of silently targeting mayo.

Stdlib unittest only, no Hermes, no network.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
_PLUGINS = _PLUGIN.parent
_CLEAN_ENV = {"MAYO_PROFILE": "", "HERMES_PROFILE": "", "HERMES_HOME": ""}


def _load(name: str, path: Path, package_dir: Path | None = None):
    spec = importlib.util.spec_from_file_location(
        name,
        path,
        submodule_search_locations=[str(package_dir)] if package_dir else None,
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _install(tmp: Path, profile: str, plugin: str) -> Path:
    dest = tmp / ".hermes" / "profiles" / profile / "plugins" / plugin
    shutil.copytree(
        _PLUGINS / plugin,
        dest,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    return dest


class NonMayoProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-profile-paths-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data_dir = _install(self.tmp, "kerja", "mayo-data")
        self.memory_dir = _install(self.tmp, "kerja", "mayo-memory")
        self.kerja = self.tmp / ".hermes" / "profiles" / "kerja"
        env = {**_CLEAN_ENV, "HOME": str(self.tmp)}
        patcher = unittest.mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Unique module names per test: layout is baked into __file__.
        self.data = _load(
            f"mayo_data_kerja_{id(self)}", self.data_dir / "__init__.py", self.data_dir
        )

    def test_corpus_defaults_under_kerja_not_mayo(self):
        self.assertEqual(self.data._profile_root(), self.kerja)
        self.assertEqual(
            self.data._v2_db_default(),
            self.kerja
            / "plugin-data"
            / "mayo-corpus"
            / "corpus-v2-r42b-profile-scrape.db",
        )
        self.assertEqual(
            self.data._resolve_db_path({}, None), self.data._v2_db_default()
        )
        self.assertEqual(
            self.data._default_manifest("job1"),
            self.kerja
            / "plugin-data"
            / "mayo-profile-scrape"
            / "manifests"
            / "job1.json",
        )
        self.assertIn("profiles/kerja/", self.data._live_db_hint())
        self.assertNotIn("profiles/mayo/", self.data._live_db_hint())
        payload = self.data.social_status_payload()
        self.assertIn("profiles/kerja/", payload["corpus_db_hint"])
        for db in payload["corpus_dbs"]:
            self.assertIn("profiles/kerja/", db["path"])

    def test_guard_refuses_any_profiles_v1_db(self):
        other_v1 = (
            self.tmp
            / ".hermes"
            / "profiles"
            / "mayo"
            / "plugin-data"
            / "mayo-corpus"
            / "corpus.db"
        )
        with self.assertRaises(ValueError):
            self.data._guard_v2_db(other_v1)

    def test_mcp_default_dir_under_kerja(self):
        mcp = _load(f"mayo_mcp_kerja_{id(self)}", self.data_dir / "mcp_server.py")
        self.assertEqual(
            mcp._default_db_dir(),
            self.kerja / "plugin-data" / "mayo-corpus",
        )

    def test_memory_hint_under_kerja(self):
        sys.path.insert(0, str(self.memory_dir))
        self.addCleanup(sys.path.remove, str(self.memory_dir))
        store = _load(
            f"mayo_memory_store_kerja_{id(self)}", self.memory_dir / "store.py"
        )
        hint = store._live_db_hint()
        self.assertIn("profiles/kerja/", hint)
        self.assertNotIn("profiles/mayo/", hint)


class MayoProfileUnchangedTest(unittest.TestCase):
    """The live mayo profile must resolve byte-identically to before."""

    def test_mayo_layout_paths(self):
        tmp = Path(tempfile.mkdtemp(prefix="mayo-profile-mayo-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        data_dir = _install(tmp, "mayo", "mayo-data")
        env = {**_CLEAN_ENV, "HOME": str(tmp)}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            data = _load(
                f"mayo_data_mayo_{id(self)}", data_dir / "__init__.py", data_dir
            )
            root = tmp / ".hermes" / "profiles" / "mayo"
            self.assertEqual(data._profile_root(), root)
            self.assertEqual(data._live_db_dir(), root / "plugin-data" / "mayo-corpus")
            self.assertEqual(
                data._v2_db_default(),
                root
                / "plugin-data"
                / "mayo-corpus"
                / "corpus-v2-r42b-profile-scrape.db",
            )


class UndeterminableProfileTest(unittest.TestCase):
    """Bare repo checkout: placeholder hints, fail-loud write defaults,
    ambiguous MCP corpus profiles refused — never a silent mayo."""

    def test_repo_checkout_placeholder_and_fail_loud(self):
        env = {**_CLEAN_ENV, "HOME": tempfile.mkdtemp(prefix="mayo-home-")}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            data = _load(f"mayo_data_repo_{id(self)}", _PLUGIN / "__init__.py", _PLUGIN)
            self.assertIsNone(data._profile_root())
            self.assertIn("profiles/<profile>/", data._live_db_hint())
            with self.assertRaises(ValueError):
                data._v2_db_default()
            with self.assertRaises(ValueError):
                data._default_manifest("job1")
            # Explicit paths still work without a detectable profile.
            self.assertEqual(
                data._resolve_db_path({"db": "/tmp/x-v2.db"}, None),
                Path("/tmp/x-v2.db"),
            )

    def test_mcp_ambiguous_corpus_profiles_refused(self):
        tmp = Path(tempfile.mkdtemp(prefix="mayo-mcp-ambig-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for prof in ("kerja", "mayo"):
            d = tmp / ".hermes" / "profiles" / prof / "plugin-data" / "mayo-corpus"
            d.mkdir(parents=True)
            (d / "corpus.db").write_bytes(b"")
        env = {**_CLEAN_ENV, "HOME": str(tmp), "MAYO_SOCIAL_CORPUS_DB": ""}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            mcp = _load(f"mayo_mcp_ambig_{id(self)}", _PLUGIN / "mcp_server.py")
            self.assertIsNone(mcp._default_db_dir())
            with self.assertRaises(mcp.SearchError):
                mcp.resolve_db_path()
            # Explicit MAYO_PROFILE disambiguates.
            with unittest.mock.patch.dict(
                os.environ, {"MAYO_PROFILE": "kerja"}, clear=False
            ):
                self.assertIn("profiles/kerja/", str(mcp._default_db_dir()))

    def test_mcp_single_corpus_profile_used(self):
        tmp = Path(tempfile.mkdtemp(prefix="mayo-mcp-single-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        d = tmp / ".hermes" / "profiles" / "kerja" / "plugin-data" / "mayo-corpus"
        d.mkdir(parents=True)
        (d / "corpus.db").write_bytes(b"")
        env = {**_CLEAN_ENV, "HOME": str(tmp)}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            mcp = _load(f"mayo_mcp_single_{id(self)}", _PLUGIN / "mcp_server.py")
            self.assertEqual(mcp._default_db_dir(), d)


if __name__ == "__main__":
    unittest.main()
