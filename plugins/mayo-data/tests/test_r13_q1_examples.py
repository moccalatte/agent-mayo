"""Parameter examples in the social_search tool description.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background: social_search was described repeatedly without a JSON
parameter example, so the agent had to guess the argument shape. The
fix is a short JSON example right after the first sentence of the
description, in the "Example: {...}" form.

The social_search description is already longer than the 500
character tool-search cap, so the example cannot bring the total
under the cap without rewriting the whole description. What is
tested here: the example exists, its JSON is valid, it carries the
required parameter (query), and it sits inside the first 500
characters so it survives tool-search truncation. The other MCP tool
descriptions are pinned unchanged.

Honest limit: this test proves the example is in the description,
not that a live agent stops re-describing the tool; only live data
can prove that.
"""

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_server  # noqa: E402

TOOL_SEARCH_CAP = 500  # tool search truncates descriptions at 500 chars


def _descriptions():
    return {name: desc for name, desc, _schema in mcp_server._TOOLS}


def _example_json(desc: str) -> dict:
    """Take the first JSON object after the 'Example:' marker; it
    must be valid."""
    m = re.search(r"Example[^:]*:\s*(\{[^}]*\})", desc)
    assert m, "description has no example JSON after 'Example:'"
    return json.loads(m.group(1))


class SocialExampleTest(unittest.TestCase):
    def test_social_search_has_example_within_cap(self):
        desc = _descriptions()["social_search"]
        ex = _example_json(desc)
        self.assertIn("query", ex)
        # The example must survive tool-search truncation: the whole
        # example (marker plus JSON) sits in the first 500 chars.
        m = re.search(r"Example[^:]*:\s*\{[^}]*\}", desc)
        self.assertLess(m.end(), TOOL_SEARCH_CAP)

    def test_other_mcp_descriptions_unchanged_shape(self):
        # Control: the other MCP descriptions stay example-free; only
        # social_search changed on this server.
        descs = _descriptions()
        for name in ("social_get_post", "social_similar_post", "social_stats"):
            self.assertNotIn("Example:", descs[name], name)


if __name__ == "__main__":
    unittest.main()
