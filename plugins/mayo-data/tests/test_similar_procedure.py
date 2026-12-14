"""The "similar post" procedure end to end, on synthetic DBs.

The failure path this mirrors: an agent reaches the right answer
through ten keyword social_search calls and zero social_get_post /
social_similar_post calls, so the get+similar capability, including
the db_path trap, stays unproven. This test runs the exact procedure
steps over the synthetic DB builders from test_mcp_server.py, with a
cross-DB id-4 trap:

  v1 id 4 = a sweet-tea post (x.com/anon/status/203)
  v2 id 4 = a coffee reply (x.com/tehmanis/status/113)
  Same id, different posts. Worse, searching v2 for the tea phrase
  also returns id 4, matched through the indexed author name, so
  identification from search alone is ambiguous and only get_post
  with an explicit db_path distinguishes the true source.

Steps:
  1. search the tea phrase in v1 -> hit id 4 (the true source)
  2. search it in v2 -> hit id 4 as well (another post: ambiguity)
  3. get_post id 4 without db_path (default v2) -> the wrong post
  4. get_post id 4 with the v1 db_path -> verified true source
  5. similar_post id 4 with the v1 db_path -> source_url is v1
  6. similar_post id 4 without db_path -> source_url is v2, a
     similar answer for the wrong post when db_path is forgotten

Plus TestSkillText: the real SKILL.md carries the procedure, the
stopping rule, and the similar_post hint.

Run from the plugin directory:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent))

import mcp_server  # noqa: E402
import test_mcp_server as tms  # noqa: E402

_SKILL = _TESTS.parent.parent.parent / "skills" / "mayo-social-search" / "SKILL.md"


class TestSimilarProcedure(tms.BaseCase):
    """The procedure over synthetic DBs, with v2 as the default."""

    def setUp(self):
        super().setUp()
        self._old_env = os.environ.get("MAYO_SOCIAL_CORPUS_DB")
        os.environ["MAYO_SOCIAL_CORPUS_DB"] = str(self.v2)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("MAYO_SOCIAL_CORPUS_DB", None)
        else:
            os.environ["MAYO_SOCIAL_CORPUS_DB"] = self._old_env
        super().tearDown()

    def test_1_search_v1_identifies_source(self):
        out = mcp_server.tool_search({"query": "teh manis", "db_path": str(self.v1)})
        self.assertTrue(out["ok"])
        ids = [h["id"] for h in out["hits"]]
        self.assertIn(4, ids)
        hit4 = next(h for h in out["hits"] if h["id"] == 4)
        self.assertEqual(hit4["text_excerpt"], "Teh manis hangat sore hari")

    def test_2_search_v2_same_id_different_post(self):
        # Trap: id 4 EXISTS in v2 too — search alone is not enough
        # to identify the source (FTS matches via author_name
        # "Teh Manis").
        out = mcp_server.tool_search({"query": "teh manis", "db_path": str(self.v2)})
        self.assertTrue(out["ok"])
        hit4 = next(h for h in out["hits"] if h["id"] == 4)
        self.assertEqual(hit4["text_excerpt"], "Balasan: kopi tubruk memang juara")
        self.assertEqual(hit4["author_name"], "Teh Manis")

    def test_3_get_post_without_db_path_returns_wrong_post(self):
        # Note: since the two-DB ambiguity guard exists, this test
        # exercises the fail-open path, not the live trap. The
        # fixtures are named v2.db/v1.db (not canonical), so the guard
        # finds no sibling DB and the old behaviour applies, the v2
        # post silently, plus an honest db_note. The live trap with
        # canonical names, yielding ambiguous_id, is covered in
        # test_r8_guards.py.
        out = mcp_server.tool_get_post({"id": 4})
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "Balasan: kopi tubruk memang juara")
        self.assertEqual(out["url"], "https://x.com/tehmanis/status/113")
        self.assertNotEqual(out["text"], "Teh manis hangat sore hari")

    def test_4_get_post_with_v1_db_path_verifies_source(self):
        out = mcp_server.tool_get_post({"id": 4, "db_path": str(self.v1)})
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "Teh manis hangat sore hari")
        self.assertEqual(out["url"], "https://x.com/anon/status/203")
        self.assertEqual(out["db_path"], str(self.v1.resolve()))

    def test_5_similar_post_with_v1_db_path(self):
        out = mcp_server.tool_similar({"id": 4, "db_path": str(self.v1)})
        self.assertTrue(out["ok"])
        self.assertEqual(out["source_url"], "https://x.com/anon/status/203")
        self.assertEqual(out["source_id"], 4)
        self.assertIn("lexical", out["method"])
        # The source is not in its own results; every hit shares a word.
        self.assertNotIn(4, [h["id"] for h in out["hits"]])
        self.assertEqual([h["id"] for h in out["hits"]], [5])
        self.assertEqual(out["hits"][0]["shared_terms"], ["hari"])

    def test_6_similar_post_without_db_path_answers_wrong_source(self):
        # Same as test_3: the fail-open path, with non-canonical
        # fixtures so the guard finds no sibling. The live similar
        # trap is covered in test_r8_guards.py.
        out = mcp_server.tool_similar({"id": 4})
        self.assertTrue(out["ok"])
        # The source is the v2 coffee post, not the v1 tea post: a
        # "similar" answer to the wrong question, with no error.
        self.assertEqual(out["source_url"], "https://x.com/tehmanis/status/113")
        self.assertNotEqual(out["source_url"], "https://x.com/anon/status/203")
        self.assertIn("kopi", out["terms_used"])
        self.assertEqual(len(out["hits"]), 5)


class TestSkillText(unittest.TestCase):
    """The real SKILL.md carries the procedure, not only the tests."""

    def setUp(self):
        self.text = _SKILL.read_text(encoding="utf-8")

    def test_version_0_1_6(self):
        # The social-search skill version is pinned here.
        self.assertIn("version: 0.1.7", self.text)

    def test_hint_routes_similar_to_similar_post(self):
        # The hint is read from the raw frontmatter block.
        self.assertIn("social_similar_post", self.text.split("---")[1])
        self.assertIn("social_get_post", self.text.split("---")[1])
        self.assertIn("do NOT keep searching keywords", self.text)

    def test_hint_orders_skill_load_before_memory_recall(self):
        # The hint orders loading the skill before memory_recall:
        # routing already pointed the right way; the failure was the
        # agent never loading the skill.
        self.assertIn("skill_view", self.text.split("---")[1])
        self.assertIn("BEFORE memory_recall", self.text.split("---")[1])

    def test_section_7_is_procedure_not_just_definition(self):
        self.assertIn("## 7. Similar posts = the get_post", self.text)
        self.assertIn("Verify identity", self.text)
        self.assertIn("Find the similar ones", self.text)
        self.assertIn("v2 id 4", self.text)

    def test_stop_rule_in_section_3(self):
        self.assertIn("STOP searching once the source is identified", self.text)
        self.assertIn("At most two", self.text)
        self.assertIn("10×", self.text)

    def test_section_8_separates_similar_from_general_search(self):
        self.assertIn('"Posts similar to post Y" questions', self.text)
        self.assertIn("only for IDENTIFYING", self.text)

    def test_anti_patterns_cover_keyword_only_answer(self):
        self.assertIn("from `social_search` results alone", self.text)
        self.assertIn("social_similar_post", self.text)


if __name__ == "__main__":
    unittest.main()
