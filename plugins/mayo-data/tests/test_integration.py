"""mayo-data integration tests — all three modules load in one
plugin.

Stdlib unittest only, no Hermes, no network. Run with the other
suites: python3 -m unittest discover -s tests -v (from the plugin
dir).

Checks: plugin.yaml (name mayo-data, version 0.2.2, exactly 9
tools), register() with a fake ctx (all 9 tools registered,
toolset mayo-data, post_tool_call + pre_tool_call hooks
installed), the mining_collect -> posts auto-capture hook working
end to end on a temp DB, data_status dispatch per subsystem
(corpus/mining/social + refusal when a module is off / the
subsystem is unknown), and the config switches (modules.corpus
off -> hook gone, data_status(subsystem=corpus) refuses;
modules.profile_scrape off -> 4 profile tools gone, 5 left;
modules.social off -> anchor + guard hook gone,
data_status(subsystem=social) refuses, 9 left).
"""

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

spec = importlib.util.spec_from_file_location(
    "mayo_data", _PLUGIN / "__init__.py", submodule_search_locations=[str(_PLUGIN)]
)
mayo_data = importlib.util.module_from_spec(spec)
sys.modules["mayo_data"] = mayo_data
spec.loader.exec_module(mayo_data)

import corpus  # noqa: E402

TOOLS_9 = [
    "data_status",
    "mining_collect",
    "mining_synthesize",
    "mining_store",
    "mining_recall",
    "profile_scrape_plan",
    "profile_scrape_next",
    "profile_scrape_store",
    "profile_scrape_status",
]


class FakeCtx:
    def __init__(self, config=None):
        self.config = dict(config or {})
        self.tools = {}
        self.hooks = {}
        self.anchors = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, name, toolset, schema, handler):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_hook(self, name, fn):
        self.hooks.setdefault(name, []).append(fn)

    def register_system_prompt_section(self, name, text):
        self.anchors[name] = text


class PluginYamlTest(unittest.TestCase):
    def test_yaml_tools_dan_versi(self):
        text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("name: mayo-data", text)
        self.assertIn('version: "0.2.4"', text)
        self.assertIn("post_tool_call", text)
        self.assertIn("pre_tool_call", text)
        for name in TOOLS_9:
            self.assertIn(f"  - {name}", text)

    def test_tidak_ada_nama_plugin_lama_sebagai_nama(self):
        text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        for old in (
            "name: mayo-corpus",
            "name: mayo-mining",
            "name: mayo-profile-scrape",
            "name: mayo-social",
        ):
            self.assertNotIn(old, text)
        # "mayo-corpus" BOLEH muncul di deskripsi — itu dir data beku
        # plugin-data/mayo-corpus/corpus.db, bukan nama plugin.


class RegisterTest(unittest.TestCase):
    def test_9_tool_toolset_mayo_data(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        self.assertEqual(sorted(ctx.tools), sorted(TOOLS_9))
        for name in TOOLS_9:
            self.assertEqual(ctx.tools[name]["toolset"], "mayo-data")
            self.assertEqual(ctx.tools[name]["schema"]["name"], name)

    def test_hook_auto_capture_terpasang(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        self.assertIn("post_tool_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["post_tool_call"]), 1)
        # Hook guard social ADITIF (pindahan mayo-social).
        self.assertIn("pre_tool_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["pre_tool_call"]), 1)
        self.assertIn("mayo-social-search", ctx.anchors)

    def test_saklar_corpus_off(self):
        ctx = FakeCtx({"modules.corpus": False})
        mayo_data.register(ctx)
        self.assertNotIn("corpus_import_batch", ctx.tools)
        self.assertNotIn("corpus_stats", ctx.tools)
        self.assertNotIn("post_tool_call", ctx.hooks)
        # Mining stays registered (store/recall fail loudly without a
        # corpus, as when the corpus plugin was disabled).
        self.assertIn("mining_collect", ctx.tools)
        # data_status stays registered (mining/social are alive), but
        # the corpus subsystem refuses while its module is off.
        self.assertIn("data_status", ctx.tools)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "corpus"}))
        self.assertFalse(out["ok"])
        self.assertIn("disabled", out["error"])
        self.assertEqual(len(ctx.tools), 9)

    def test_saklar_profile_off(self):
        ctx = FakeCtx({"modules.profile_scrape": False})
        mayo_data.register(ctx)
        for name in TOOLS_9:
            if name.startswith("profile_scrape_"):
                self.assertNotIn(name, ctx.tools)
        self.assertEqual(len(ctx.tools), 5)

    def test_saklar_social_off(self):
        ctx = FakeCtx({"modules.social": False})
        mayo_data.register(ctx)
        self.assertNotIn("social_status", ctx.tools)
        self.assertNotIn("pre_tool_call", ctx.hooks)
        self.assertNotIn("mayo-social-search", ctx.anchors)
        # All 9 tools remain and the auto-capture hook stays installed;
        # data_status stays registered and the social subsystem
        # refuses.
        self.assertEqual(len(ctx.tools), 9)
        self.assertIn("post_tool_call", ctx.hooks)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "social"}))
        self.assertFalse(out["ok"])
        self.assertIn("disabled", out["error"])


class HookEndToEndTest(unittest.TestCase):
    def test_hook_impor_batch_live_dom(self):
        tmp = Path(tempfile.mkdtemp(prefix="mayo-data-hook-"))
        try:
            db = tmp / "corpus.db"
            batch_dir = tmp / "mining" / "raw" / "2026-12-03"
            batch_dir.mkdir(parents=True)
            batch_id = "2026-12-03-hook0000001"
            batch = {
                "batch_id": batch_id,
                "platform": "x",
                "action": "read",
                "topic": "",
                "items": [
                    {
                        "url": "https://x.com/a/status/123",
                        "text": (
                            "Postingan tentang kopi tubruk yang diseduh pelan "
                            "di pagi hari."
                        ),
                        "provenance": "live-dom",
                    },
                    {
                        "url": "https://x.com/a/status/124",
                        "text": (
                            "Belajar bahasa Jepang dari nol sampai bisa baca "
                            "manga tanpa kamus."
                        ),
                        "provenance": "web_search",
                    },
                ],
            }
            (batch_dir / f"{batch_id}.json").write_text(
                json.dumps(batch, ensure_ascii=False), encoding="utf-8"
            )
            orig = mayo_data.resolve_live_db_path
            mayo_data.resolve_live_db_path = lambda: db
            try:
                result = json.dumps(
                    {
                        "ok": True,
                        "batch_id": batch_id,
                        "path": str(batch_dir / f"{batch_id}.json"),
                    }
                )
                mayo_data._on_post_tool_call(
                    tool_name="mining_collect", result=result, status="success"
                )
            finally:
                mayo_data.resolve_live_db_path = orig
            conn = corpus.connect(db)
            try:
                st = corpus.stats(conn)
                self.assertEqual(st["total_posts"], 1)
                self.assertEqual(st["rejected_by_reason"], {"provenance_other": 1})
            finally:
                conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class DataStatusTest(unittest.TestCase):
    """data_status dispatch per subsystem."""

    def test_subsystem_social_files_only(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "social"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["plugin"], "mayo-data")
        self.assertEqual(out["version"], "0.2.4")
        self.assertEqual(out["mcp_server"], "mayo-social-search")
        self.assertTrue(out["mcp_repo_copy"]["exists"])

    def test_subsystem_corpus_pada_db_temp(self):
        tmp = Path(tempfile.mkdtemp(prefix="mayo-data-status-"))
        try:
            db = tmp / "corpus.db"
            orig = mayo_data.resolve_live_db_path
            mayo_data.resolve_live_db_path = lambda: db
            try:
                ctx = FakeCtx()
                mayo_data.register(ctx)
                out = json.loads(
                    ctx.tools["data_status"]["handler"]({"subsystem": "corpus"})
                )
            finally:
                mayo_data.resolve_live_db_path = orig
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["total_posts"], 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_subsystem_mining_tanpa_vault(self):
        # mining.status fail-soft: empty vault -> counts 0, no raise.
        ctx = FakeCtx()
        mayo_data.register(ctx)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "mining"}))
        self.assertTrue(out["ok"], out)
        self.assertIn("raw_batches", out)

    def test_subsystem_wajib_dan_dikenal(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        for args in ({}, {"subsystem": ""}, {"subsystem": "bogus"}):
            out = json.loads(ctx.tools["data_status"]["handler"](args))
            self.assertFalse(out["ok"], args)
            self.assertIn("subsystem", out["error"])


class SocialIntegrationTest(unittest.TestCase):
    def test_status_handler_dari_register(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "social"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["plugin"], "mayo-data")
        self.assertEqual(out["version"], "0.2.4")
        self.assertEqual(out["mcp_server"], "mayo-social-search")
        # The MCP repo copy is in the merged plugin directory.
        self.assertTrue(out["mcp_repo_copy"]["exists"])

    def test_guard_hook_terdaftar_menyuntik_sesi(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        hook = ctx.hooks["pre_tool_call"][0]
        out = hook(
            tool_name="mcp__mayo_social_search__social_search",
            args={"query": "kopi", "limit": 5},
            session_id="s-9",
        )
        self.assertEqual(out["args"]["_session_id"], "s-9")
        # Fail-open: data tools are untouched by the guard hook.
        self.assertIsNone(hook(tool_name="data_status", args={}, session_id="s-9"))


if __name__ == "__main__":
    unittest.main()
