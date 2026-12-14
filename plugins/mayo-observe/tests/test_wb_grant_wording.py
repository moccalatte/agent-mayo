"""Unit tests (item) — `choice=manual` grant wording.

Root (grant 439 retry attempt 1): the agent read
`choice=manual` + the grant_list note ("deny stays deny even with a
grant") + the BLOCKED error text ("the operator activates it from
the server") as "the grant needs operator activation first" — though
a ledger grant applies immediately (no activation step). The agent
stopped before trying create; it only succeeded on attempt 2 after a
fact correction in the prompt.

 wording (no mechanism change):
  (1) the observe_grant_list note now states choice=manual = permission
      ALREADY given by a human and ACTIVE now; repeat the exact same
      call and it is allowed; grants only open the ask tier.
  (2) the ask->block BLOCKED message now says THIS CALL has no live
      grant yet + points at observe_grant_list to check grants already
      given — so one call's refusal (e.g. a `list` whose grant
      expired) is not generalised to other live grants (e.g. `create`).
  (see engine.decide for the exact wording).

Run from the plugin dir:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-wbx1-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import engine as engine_mod  # noqa: E402
from mayo_observe import policy as policy_mod  # noqa: E402
from mayo_observe import tools as tools_mod  # noqa: E402


def _make_home(tmp: Path) -> Path:
    home = tmp / "home"
    (home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    return home


def _make_engine(tmp: Path):
    home = _make_home(tmp)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    plugdir = tmp / "mayo-observe"
    shutil.copytree(
        _PLUGIN_SRC,
        plugdir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "data"),
    )
    eng = engine_mod.Engine(plugdir)
    return eng, home, old_home


class GrantListNoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-wbx1-"))
        self.eng, self.home, self.old_home = _make_engine(self.tmp)
        self.handlers = tools_mod.make_handlers(self.eng)

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_note_says_manual_is_already_active(self):
        out = json.loads(self.handlers["observe_grant_list"]({}))
        note = out.get("note", "")
        self.assertIn("choice=manual", note, note)
        self.assertIn("ALREADY granted", note, note)
        self.assertIn("ACTIVE now", note, note)
        self.assertIn("no activation step", note, note)
        self.assertIn("repeat the exact same call", note, note)
        self.assertIn("only opens ask-tier calls", note, note)
        self.assertNotIn("deny tetap denied even with a grant", note, note)

    def test_note_lists_live_manual_grant(self):
        led = self.eng._ledger_or_raise()
        led.grant(
            tool="cronjob_manage",
            call_hash="b" * 64,
            choice="manual",
            rule_key="manual:cronjob_manage:" + "b" * 12,
            ttl_seconds=900,
        )
        out = json.loads(self.handlers["observe_grant_list"]({}))
        self.assertEqual(out.get("count"), 1, out)
        self.assertEqual(out["grants"][0]["tool"], "cronjob_manage", out)
        self.assertEqual(out["grants"][0]["choice"], "manual", out)


class AskBlockMessageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-wbx1-msg-"))
        self.eng, self.home, self.old_home = _make_engine(self.tmp)

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ask_block_scopes_to_this_call(self):
        # terminal (shell tier -> ask) without a grant -> BLOCK.
        r = self.eng.decide(
            "terminal", {"command": "python3 script.py"}, session_id="sess-wbx1"
        )
        self.assertEqual((r or {}).get("action"), "block", r)
        msg = (r or {}).get("message") or ""
        self.assertIn("THIS call has no live grant yet", msg, msg)
        self.assertIn("[mayo-policy:ask]", msg, msg)
        self.assertIn("observe_grant_list", msg, msg)
        self.assertIn("no activation step", msg, msg)
        self.assertIn("repeat the exact same call", msg, msg)
        self.assertNotIn("operator mengaktifkannya dari server", msg, msg)
        # No hash / grant command (still applies).
        self.assertNotIn("grant_cli", msg, msg)

    def test_live_grant_opens_ask_call(self):
        # Meaning safety net: a live grant for the exact call DOES
        # open the ask (the mechanism the wording explains).
        args = {"command": "python3 script.py"}
        chash = policy_mod.call_hash("terminal", args)
        led = self.eng._ledger_or_raise()
        led.grant(
            tool="terminal",
            call_hash=chash,
            choice="manual",
            rule_key="manual:terminal:" + chash[:12],
            ttl_seconds=900,
        )
        r = self.eng.decide("terminal", args, session_id="sess-wbx1-g")
        self.assertIsNone(r, r)


if __name__ == "__main__":
    unittest.main()
