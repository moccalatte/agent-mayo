"""mayo-routing integration tests — router + curator in one plugin.

Stdlib unittest only, no Hermes, no network. Run with the other
suites: python3 -m unittest discover -s tests -v (from plugin dir).

Checks: plugin.yaml (name mayo-routing, exactly 8 tools, 2 hooks),
register() with a fake ctx (all 8 tools registered, toolset
mayo-routing, both hooks installed, both anchors verbatim), the
config switch (modules.curator off -> 5 curator tools +
post_tool_call hook gone, 3 router tools + pre_llm_call stay),
routing_status dispatch per subsystem (router/curator + refusal
when the curator is off / subsystem unknown), the pre_llm_call hook
end-to-end (JSONL audit grows in a temp data dir), and the
post_tool_call hook end-to-end (tool_evidence grows in a temp DB).
"""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

spec = importlib.util.spec_from_file_location(
    "mayo_routing",
    _PLUGIN / "__init__.py",
    submodule_search_locations=[str(_PLUGIN)],
)
mayo_routing = importlib.util.module_from_spec(spec)
sys.modules["mayo_routing"] = mayo_routing
spec.loader.exec_module(mayo_routing)

TOOLS_8 = [
    "router_route",
    "router_audit_tail",
    "routing_status",
    "curator_mine",
    "curator_list",
    "curator_variants",
    "curator_apply",
    "curator_rollback",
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
    def test_yaml_tools_hook_dan_versi(self):
        text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("name: mayo-routing", text)
        self.assertIn('version: "0.1.4"', text)
        self.assertIn("pre_llm_call", text)
        self.assertIn("post_tool_call", text)
        for name in TOOLS_8:
            self.assertIn(f"  - {name}", text)

    def test_tidak_ada_nama_plugin_lama_sebagai_nama(self):
        text = (_PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
        for old in ("name: mayo-router", "name: mayo-curator"):
            self.assertNotIn(old, text)
        # "mayo-router"/"mayo-curator" MAY appear in descriptions /
        # anchors — those are component/skill names, not plugin names.


class RegisterTest(unittest.TestCase):
    def test_8_tool_toolset_mayo_routing(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        self.assertEqual(sorted(ctx.tools), sorted(TOOLS_8))
        for name in TOOLS_8:
            self.assertEqual(ctx.tools[name]["toolset"], "mayo-routing")
            self.assertEqual(ctx.tools[name]["schema"]["name"], name)

    def test_kedua_hook_terpasang(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        self.assertIn("pre_llm_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["pre_llm_call"]), 1)
        self.assertIn("post_tool_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["post_tool_call"]), 1)

    def test_kedua_anchor_verbatim(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        self.assertIn("mayo-router-routing", ctx.anchors)
        self.assertIn("mayo-curator-collection", ctx.anchors)
        self.assertIn(
            "[mayo-router] If this turn carries a '## Mayo Router' line",
            ctx.anchors["mayo-router-routing"],
        )
        self.assertIn(
            "[mayo-curator] If the user asks about the Mayo skill collection",
            ctx.anchors["mayo-curator-collection"],
        )

    def test_saklar_curator_off(self):
        ctx = FakeCtx({"modules.curator": False})
        mayo_routing.register(ctx)
        self.assertEqual(
            sorted(ctx.tools),
            ["router_audit_tail", "router_route", "routing_status"],
        )
        self.assertIn("pre_llm_call", ctx.hooks)
        self.assertNotIn("post_tool_call", ctx.hooks)
        self.assertIn("mayo-router-routing", ctx.anchors)
        self.assertNotIn("mayo-curator-collection", ctx.anchors)
        # routing_status stays registered; the router branch works
        # and the curator branch refuses while disabled.
        out = json.loads(
            ctx.tools["routing_status"]["handler"]({"subsystem": "router"})
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["version"], "0.1.4")
        out = json.loads(
            ctx.tools["routing_status"]["handler"]({"subsystem": "curator"})
        )
        self.assertFalse(out["ok"])
        self.assertIn("disabled", out["error"])


class RoutingStatusTest(unittest.TestCase):
    """routing_status dispatches per subsystem."""

    def test_cabang_router_apa_adanya(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        out = json.loads(
            ctx.tools["routing_status"]["handler"]({"subsystem": "router"})
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["version"], "0.1.4")
        self.assertIn("catalog_size", out)
        self.assertIn("matrix_topics", out)

    def test_cabang_curator_apa_adanya(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        out = json.loads(
            ctx.tools["routing_status"]["handler"]({"subsystem": "curator"})
        )
        # Legacy curator payload: success True + plugin "mayo-routing <ver>".
        self.assertTrue(out["success"])
        self.assertEqual(out["plugin"], "mayo-routing 0.1.4")
        self.assertIn("evidence", out)
        self.assertIn("skills_total", out)

    def test_subsystem_wajib_dan_dikenal(self):
        ctx = FakeCtx()
        mayo_routing.register(ctx)
        for args in ({}, {"subsystem": ""}, {"subsystem": "bogus"}):
            out = json.loads(ctx.tools["routing_status"]["handler"](args))
            self.assertFalse(out["ok"], args)
            self.assertIn("subsystem", out["error"])


class HookEndToEndTest(unittest.TestCase):
    def _skill_md(self, name, description, tags=None):
        tag_block = ("tags: [%s]\n" % ", ".join(tags or [])) if tags else ""
        return '---\nname: %s\ndescription: "%s"\nversion: 0.1.0\n%s---\n\n# %s\n' % (
            name,
            description,
            tag_block,
            name,
        )

    def _fixture_catalog(self, root: Path) -> Path:
        skills = root / "skills"
        (skills / "mayo-memory-discipline").mkdir(parents=True)
        (skills / "mayo-memory-discipline" / "SKILL.md").write_text(
            self._skill_md(
                "mayo-memory-discipline",
                "WHEN the user asks about something from a past session — "
                "what they are learning, their goals or targets, their "
                "preferences — or asks you to remember, save, note down, "
                "correct, or recall a fact, preference, decision, or ",
                tags=["memory", "recall"],
            ),
            encoding="utf-8",
        )
        return skills

    def test_hook_pre_llm_call_menulis_audit(self):
        from mayo_routing import router as rmod

        tmp = Path(tempfile.mkdtemp(prefix="mayo-routing-hook-"))
        data_dir = tmp / "data"
        data_dir.mkdir()
        skills_dir = self._fixture_catalog(tmp)
        orig_catalog_fn = mayo_routing._catalog
        orig_matrix = mayo_routing._MATRIX
        orig_sessions = mayo_routing._SESSIONS
        orig_data_dir = mayo_routing._data_dir
        fixture_catalog = rmod.Catalog([skills_dir])
        mayo_routing._catalog = lambda: fixture_catalog
        mayo_routing._MATRIX = rmod.Matrix(_PLUGIN / "matrix.md")
        mayo_routing._SESSIONS = rmod.SessionStore()
        mayo_routing._data_dir = lambda: data_dir
        try:
            out = mayo_routing._on_pre_llm_call(
                session_id="sess-routing-1",
                user_message="tolong ingatkan aku apa preferensi makananku?",
            )
            self.assertIsNotNone(out)
            self.assertIn("mayo-memory-discipline", out["context"])
            audit = data_dir / "routing-audit.jsonl"
            events = [
                json.loads(line)
                for line in audit.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0]["injected"])
            self.assertEqual(events[0]["plugin_version"], "0.1.4")
        finally:
            mayo_routing._catalog = orig_catalog_fn
            mayo_routing._MATRIX = orig_matrix
            mayo_routing._SESSIONS = orig_sessions
            mayo_routing._data_dir = orig_data_dir

    def test_hook_post_tool_call_menulis_evidence(self):
        import sqlite3

        from mayo_routing.curator import CuratorDB

        tmp = Path(tempfile.mkdtemp(prefix="mayo-routing-evidence-"))
        data_dir = tmp / "data"
        data_dir.mkdir()
        orig_paths = mayo_routing._paths
        mayo_routing._paths = lambda: {
            "profile": tmp,
            "state_db": tmp / "state.db",
            "ledger_db": tmp / "ledger.db",
            "skills_dir": tmp / "skills",
            "data_dir": data_dir,
            "scripts_dir": tmp / "scripts",
        }
        try:
            mayo_routing._on_post_tool_call(
                tool_name="memory_recall", session_id="sess-ev-1"
            )
            con = sqlite3.connect(str(data_dir / "curator.db"))
            try:
                rows = con.execute(
                    "SELECT tool, session_id FROM tool_evidence"
                ).fetchall()
            finally:
                con.close()
            self.assertEqual(rows, [("memory_recall", "sess-ev-1")])
            # No tool name -> writes nothing.
            mayo_routing._on_post_tool_call(tool_name="", session_id="sess-ev-1")
            db = CuratorDB(data_dir / "curator.db")
            try:
                self.assertEqual(db.evidence_summary()["tool_calls"], 1)
            finally:
                db.close()
        finally:
            mayo_routing._paths = orig_paths


class PathResolverTest(unittest.TestCase):
    def test_default_paths_menunjuk_mayo_routing(self):
        import mayo_routing.evidence as ev

        paths = ev.default_paths("/tmp/tidak-ada-home-xyz")
        self.assertEqual(paths["data_dir"].name, "mayo-routing")
        self.assertEqual(paths["data_dir"].parent.name, "plugin-data")


if __name__ == "__main__":
    unittest.main()
