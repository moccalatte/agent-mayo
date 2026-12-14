#!/usr/bin/env python3
"""Frontmatter YAML validity for every skill in this repo.

Root cause it pins: skill 0.1.2 shipped
`author: Mayo build (notes: FB group attribution ...)`
— a BARE COLON inside an unquoted plain scalar. ruamel (Hermes'
hermes_yaml.safe_load) rejects the whole frontmatter with
"mapping values are not allowed in this context" (line 6, col 44);
Hermes' parse_frontmatter then SILENTLY falls back to key:value
line-splitting, which turns `platforms: [linux]` into the STRING
"[linux]"; skill_matches_platform_list wraps it as ["[linux]"] and
"linux".startswith("[linux]") is False — so skill_view reports
"Skill 'mayo-browser' is not supported on this platform."
(every skill_view after that deploy failed the same way).
mayo-mining had the same defect (an author note with a bare colon).

The fix is quoting the value; THIS test makes it unshippable again:
every SKILL.md under skills/ must parse as real YAML, and a
`platforms:` key — when present — must parse as a LIST of known
platform names (never the string "[linux]"), and must match this
host (the same startswith rule Hermes applies).

Stdlib + PyYAML. CI installs PyYAML so this really runs there;
without it the file exits labelled SKIPPED (not a pass). Run:
    python3 test_frontmatter_yaml.py
"""

import re
import sys
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    print(
        "SKIPPED: PyYAML not installed (CI installs it; "
        "frontmatter YAML validity NOT verified here)"
    )
    raise SystemExit(0) from None

SKILLS_DIR = Path(__file__).resolve().parent.parent.parent
KNOWN_PLATFORMS = {"linux", "macos", "windows", "darwin", "win32"}
PLATFORM_MAP = {"macos": "darwin", "linux": "linux", "windows": "win32"}


def frontmatter_of(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError(f"{path}: closing frontmatter fence not found")
    return yaml.safe_load(text[3:end]) or {}


def matches_platform(frontmatter: dict) -> bool:
    """Mirror of Hermes agent/skill_utils.skill_matches_platform_list."""
    platforms = frontmatter.get("platforms")
    if not platforms:
        return True
    if not isinstance(platforms, list):
        platforms = [platforms]
    current = sys.platform
    for platform in platforms:
        normalized = str(platform).lower().strip()
        mapped = PLATFORM_MAP.get(normalized, normalized)
        if current.startswith(mapped):
            return True
    return False


class FrontmatterYamlTest(unittest.TestCase):
    def test_all_repo_skills_parse_as_yaml(self):
        skills = sorted(SKILLS_DIR.glob("*/SKILL.md"))
        self.assertTrue(skills, "no skills found under skills/")
        for skill in skills:
            with self.subTest(skill=skill.parent.name):
                try:
                    fm = frontmatter_of(skill)
                except yaml.YAMLError as exc:
                    self.fail(f"{skill}: frontmatter is not valid YAML: {exc}")
                self.assertIsInstance(
                    fm, dict, f"{skill}: frontmatter is not a mapping"
                )
                self.assertIn("name", fm, f"{skill}: frontmatter has no name")

    def test_platforms_is_a_list_of_known_names(self):
        for skill in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            fm = frontmatter_of(skill)
            if "platforms" not in fm:
                continue
            with self.subTest(skill=skill.parent.name):
                plats = fm["platforms"]
                self.assertIsInstance(
                    plats,
                    list,
                    f"{skill}: platforms parsed as {type(plats).__name__} "
                    f"({plats!r}) — a string here means the YAML fell back "
                    "to line-splitting and skill_view will report "
                    "'not supported on this platform'",
                )
                for p in plats:
                    self.assertIn(
                        str(p).lower(),
                        KNOWN_PLATFORMS,
                        f"{skill}: unknown platform {p!r}",
                    )

    def test_platforms_match_this_host(self):
        for skill in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            fm = frontmatter_of(skill)
            with self.subTest(skill=skill.parent.name):
                self.assertTrue(
                    matches_platform(fm),
                    f"{skill}: platforms {fm.get('platforms')!r} do not "
                    f"match this host ({sys.platform}) — skill_view would "
                    "refuse it as unsupported",
                )

    def test_mayo_browser_regression(self):
        """The exact 0.1.2 defect: author line with a bare colon."""
        fm = frontmatter_of(SKILLS_DIR / "mayo-browser" / "SKILL.md")
        self.assertEqual(fm.get("platforms"), ["linux"])
        self.assertTrue(matches_platform(fm))
        author = str(fm.get("author", ""))
        self.assertEqual(author, "Mayo")
        # No unquoted ': ' inside any plain-scalar frontmatter line:
        # that is what broke the YAML parse.
        raw = (
            (SKILLS_DIR / "mayo-browser" / "SKILL.md")
            .read_text(encoding="utf-8")
            .split("---")[1]
        )
        for line in raw.strip().splitlines():
            if (
                re.match(r"^[a-z_]+: [^\"'\[{]", line)
                and ": " in line.split(": ", 1)[1]
            ):
                self.fail(f"mayo-browser frontmatter has an unquoted ': ' in: {line!r}")


if __name__ == "__main__":
    unittest.main()
