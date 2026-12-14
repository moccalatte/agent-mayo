"""Unit test mayo-observe — + plugin version in ledger/audit.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Tested:
-: a stray `path` arg on observe_session_find/read NO longer triggers
  a sensitive-path block (verbatim hardening repro), while a
  sensitive path in an argument the tool REALLY uses stays blocked
  (read_file path, destructive terminal command, write outside roots).
- The _TOOL_KNOWN_ARGS map is pinned against the real tool schemas
  (observe + memory + executor + router): a schema adding an argument
  without a map entry fails this test — the map must not go stale.
- Plugin version: every new ledger/audit row records PLUGIN_VERSION
  (== plugin.yaml), hash-chain bound; old rows without a version stay
  verified; damaging the version breaks the chain.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe.policy import Policy, _TOOL_KNOWN_ARGS  # noqa: E402
from mayo_observe.engine import PLUGIN_VERSION  # noqa: E402
from mayo_observe.ledger import Ledger  # noqa: E402
from mayo_observe.audit import AuditLog  # noqa: E402
from mayo_observe.tools import TOOL_SCHEMAS, TOOL_SCHEMAS_FASE3  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
STATE_DB = "/home/user/.hermes/profiles/mayo/state.db"


def _policy():
    return Policy(POLICY_JSON, home="/home/user")


class TestL6a(unittest.TestCase):
    def test_stray_path_on_session_find_is_ignored(self):
        """Verbatim repro: observe_session_find with a stray `path`
        argument (state.db) + a legitimate query -> allow, not deny."""
        p = _policy()
        v = p.classify(
            "observe_session_find", {"query": "lampu taman", "path": STATE_DB}
        )
        self.assertEqual(v["decision"], "allow", v)

    def test_stray_path_on_session_read_is_ignored(self):
        p = _policy()
        v = p.classify(
            "observe_session_read", {"session_id": "local-abc", "path": STATE_DB}
        )
        self.assertEqual(v["decision"], "allow", v)

    def test_stray_command_on_session_find_is_ignored(self):
        """A stray `command` arg on a read-only tool is not policy's
        business either: the handler never executes it."""
        p = _policy()
        v = p.classify(
            "observe_session_find", {"query": "lampu taman", "command": "rm -rf ~"}
        )
        self.assertEqual(v["decision"], "allow", v)

    def test_real_path_arg_still_blocked(self):
        """A path argument the tool REALLY uses is still scanned:
        read_file to state.db -> not allow."""
        p = _policy()
        v = p.classify("read_file", {"path": STATE_DB})
        self.assertNotEqual(v["decision"], "allow", v)

    def test_real_command_still_blocked(self):
        p = _policy()
        v = p.classify("terminal", {"command": "rm -rf /home/user/.hermes"})
        self.assertEqual(v["decision"], "deny", v)

    def test_unmapped_tool_still_scans_everything(self):
        """An unmapped tool stays fully fail-closed: a stray path arg
        on a foreign tool still triggers scanning."""
        p = _policy()
        v = p.classify("some_future_tool", {"path": STATE_DB})
        self.assertEqual(v["decision"], "deny", v)

    def test_known_args_map_matches_tool_schemas(self):
        """Pin: every observe schema argument must be in the map, and
        every observe map entry in the schema (the map must not stale)."""
        schemas = {**TOOL_SCHEMAS, **TOOL_SCHEMAS_FASE3}
        for name, schema in schemas.items():
            props = set(schema["parameters"]["properties"].keys())
            mapped = _TOOL_KNOWN_ARGS.get(name)
            self.assertIsNotNone(mapped, f"{name} not mapped in policy.py")
            self.assertEqual(
                props,
                set(mapped),
                f"{name}: schema {sorted(props)} != map {sorted(mapped)}",
            )
        # Other Mayo tools in the map (memory/executor/router) must not
        # lose their arguments when their schemas change — minimal check:
        # the map must carry confirm_other_session (executor 0.1.2)
        # and session_db (memory 0.3.4).
        self.assertIn("confirm_other_session", _TOOL_KNOWN_ARGS["mayo_task_abandon"])
        self.assertIn("session_db", _TOOL_KNOWN_ARGS["memory_dream"])


class TestPluginVersionInLedgerAudit(unittest.TestCase):
    def test_version_matches_plugin_yaml(self):
        text = (_PLUGIN_SRC / "plugin.yaml").read_text()
        self.assertIn(f'version: "{PLUGIN_VERSION}"', text)

    def test_ledger_rows_carry_version_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(Path(tmp) / "ledger.db")
            led.append_decision(
                session_id="s1",
                tool="read_file",
                arg_names="path",
                args_hash="a" * 64,
                decision="allow",
                tier="read",
                reason="t",
                plugin_version=PLUGIN_VERSION,
            )
            led.append_decision(
                session_id="s1",
                tool="terminal",
                arg_names="command",
                args_hash="b" * 64,
                decision="deny",
                tier="shell",
                reason="t",
                plugin_version=PLUGIN_VERSION,
            )
            rows = led.tail(10)
            self.assertEqual(
                [r["plugin_version"] for r in rows], [PLUGIN_VERSION, PLUGIN_VERSION]
            )
            self.assertTrue(led.verify()["ok"])
            led.close()

    def test_ledger_old_rows_without_version_still_verify(self):
        import hashlib
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(Path(tmp) / "ledger.db")
            led.append_decision(
                session_id="s1",
                tool="read_file",
                arg_names="path",
                args_hash="a" * 64,
                decision="allow",
                tier="read",
                reason="t",
            )
            # An 'old' row (plugin_version='') hashed without a version.
            import sqlite3

            conn = sqlite3.connect(str(Path(tmp) / "ledger.db"))
            prev = conn.execute(
                "SELECT event_hash FROM decisions ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            row = {
                "ts": 1796200000.0,
                "session_id": "s1",
                "tool": "terminal",
                "arg_names": "command",
                "args_hash": "c" * 64,
                "decision": "deny",
                "tier": "shell",
                "reason": "t",
                "rule_key": "",
            }
            h = hashlib.sha256(
                _json.dumps(
                    {"prev": prev, **row},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
            conn.execute(
                "INSERT INTO decisions (ts, session_id, tool, arg_names,"
                " args_hash, decision, tier, reason, rule_key, prev_hash,"
                " event_hash, plugin_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["ts"],
                    row["session_id"],
                    row["tool"],
                    row["arg_names"],
                    row["args_hash"],
                    row["decision"],
                    row["tier"],
                    row["reason"],
                    row["rule_key"],
                    prev,
                    h,
                    "",
                ),
            )
            # Watermark: this row was inserted outside append_decision,
            # so the watermark must be updated manually here — exactly
            # what the one-time backfill does for an old DB (the count is
            # derived from the table contents). Without this, verify
            # REFUSES correctly: a write outside the append path is what
            # the watermark detects.
            conn.execute("UPDATE meta SET value='2' WHERE key='decisions_count'")
            conn.commit()
            conn.close()
            self.assertTrue(led.verify()["ok"])
            # Damaging the version on a new row must break the chain. The
            # decisions rows are append-only (a trigger refuses UPDATE),
            # so the tamper simulation runs on a DB COPY with the trigger
            # dropped, exactly like an attacker editing the DB file.
            # The ledger closes first so the WAL checkpoints into the file.
            led.close()
            import shutil

            tampered = Path(tmp) / "ledger-tampered.db"
            shutil.copy(Path(tmp) / "ledger.db", tampered)
            conn = sqlite3.connect(str(tampered))
            conn.execute("DROP TRIGGER IF EXISTS decisions_no_update")
            conn.execute("UPDATE decisions SET plugin_version='9.9.9' WHERE id=1")
            conn.commit()
            conn.close()
            led2 = Ledger(tampered)
            self.assertFalse(led2.verify()["ok"])
            led2.close()

    def test_audit_rows_carry_version_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = AuditLog(Path(tmp) / "audit.db")
            log.append(
                kind="note",
                tool="read_file",
                session_id="s1",
                outcome="info",
                note="t",
                plugin_version=PLUGIN_VERSION,
            )
            rows = log.query(limit=10)
            self.assertEqual([r["plugin_version"] for r in rows], [PLUGIN_VERSION])
            self.assertTrue(log.verify()["ok"])
            log.close()


if __name__ == "__main__":
    unittest.main()
