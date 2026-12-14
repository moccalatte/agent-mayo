"""Identity+character anchor tests (core 0.3.1, D10).

Default persona via the plugin anchor: name Mayo, honest active
capabilities only, right-hand character, reply in the user's
language/register. Customization lives in test_persona.py.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-identity-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import phases as phases_mod  # noqa: E402


class IdentityAnchorTest(unittest.TestCase):
    def test_anchor_opens_with_identity(self):
        # Anchor static = discipline phase; identity/character injected
        # per-turn from persona (hooks.persona_context).
        self.assertTrue(phases_mod.CORE_ANCHOR.startswith("[mayo-core]"))
        self.assertIn("You are Mayo", phases_mod.IDENTITY_ANCHOR)

    def test_honest_capabilities(self):
        text = phases_mod.IDENTITY_ANCHOR
        # No unproven capability claims: image/voice/internet are
        # explicitly conditional on a tool proving it in-session.
        self.assertIn("Do not claim you can do images/voice/internet", text)
        self.assertIn("may not be active", text)
        # Active capabilities that are real mechanisms.
        for phrase in (
            "cross-session task notes",
            "claim memory",
            "evidence before claiming done",
        ):
            self.assertIn(phrase, text)

    def test_language_follows_user(self):
        self.assertIn("Reply in the user's language", phases_mod.IDENTITY_ANCHOR)
        self.assertIn("match the user's form of address", phases_mod.IDENTITY_ANCHOR)

    def test_anchor_within_section_cap(self):
        self.assertLessEqual(len(phases_mod.CORE_ANCHOR), 4000)


if __name__ == "__main__":
    unittest.main()
