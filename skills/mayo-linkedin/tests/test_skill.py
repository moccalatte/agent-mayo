#!/usr/bin/env python3
"""Content tests for skills/mayo-linkedin/SKILL.md (stdlib unittest).

Run: python3 skills/mayo-linkedin/tests/test_skill.py
"""

import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "SKILL.md"


class LinkedInSkillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text()

    def test_frontmatter(self):
        head = self.text.split("---")[1]
        self.assertIn("name: mayo-linkedin", head)
        self.assertIn("READ-ONLY", head)
        self.assertIn("mayo-browser", head)

    def test_d40_rules(self):
        for phrase in (
            "NO post",
            "NO comment/reply",
            "NO DM",
            "NO\n  share/repost",
            "no job apply",
            "ONLY when the user asks separately",
            "tightening 2026-12-13",
        ):
            self.assertIn(phrase, self.text)

    def test_surfaces_and_urls(self):
        for phrase in (
            "linkedin.com/feed/",
            "/feed/update/urn:li:activity:",
            "/search/results/people/",
            "/jobs/search/",
            "invite-connect/connections",
            "/my-items/saved-posts/",
        ):
            self.assertIn(phrase, self.text)

    def test_dom_anchors(self):
        for phrase in (
            "update-card-focus",
            "expandable-text-box",
            "replaceableComment_urn:li:comment:",
            "job-card-component-ref-",
            "ConnectionCardProfileImage_0-",
            "0 `<article>`",
        ):
            self.assertIn(phrase, self.text)

    def test_network_and_provenance(self):
        for phrase in (
            "rsc-action/actions/pagination",
            "live-dom",
            "Never\nfetch LinkedIn endpoints",
        ):
            self.assertIn(phrase, self.text)

    def test_corpus_mapping(self):
        for phrase in (
            'mining_collect(platform="linkedin"',
            "linkedin:<kind>",
            "card_token",
            "truncated_text",
        ):
            self.assertIn(phrase, self.text)

    def test_wall_stop(self):
        self.assertIn("Authwall / checkpoint / captcha", self.text)
        self.assertIn("STOP", self.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
