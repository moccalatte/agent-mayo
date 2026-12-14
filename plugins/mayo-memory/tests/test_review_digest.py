#!/usr/bin/env python3
"""Tests for the mayo-memory review digest.

Run: python3 test_review_digest.py
(from plugins/mayo-memory/tests/; imports the LIVE plugin dir.)
Stdlib only. Temp vault + temp DB; nothing live is touched.

Coverage (D-*):
  digest separates the two universes: proposal files vs claim rows.
  draft counts by status/relation; rejected files are counted,
      not listed as waiting.
  test-candidate flag fires on tesku / -tes / kopi tes subjects
      and NOT on ordinary subjects; ambiguous "ikan cupang" (no "tes")
      is flagged as a candidate, never auto-decided.
  draft claims in the DB are listed separately with their own
      test-candidate split.
  suggested reject commands exist only for test-candidate draft
      proposals, carry a <REVIEWER> placeholder, and the digest
      performs no writes (proposal files + DB unchanged after run).
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import Store, emit_frontmatter
from digest import review_digest, is_test_candidate

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def _proposal(vault, pid, status, relation, subject, source="dream:light"):
    fm = {
        "id": pid,
        "subject": subject,
        "relation": relation,
        "scope": "semantic",
        "status": status,
        "created": 1796200000,
        "updated": 1796200000,
        "source": source,
        "evidence": "queue:x",
        "confidence": 0.8,
        "last_verified": 1796200000,
        "supersedes": [],
        "superseded_by": "",
        "ai_generated": True,
    }
    body = (
        "# Proposal\n\n**Reason:** test fixture.\n\n**Payload:**\n"
        '```json\n{"session_id": "local-abc"}\n```\n'
    )
    (vault / "proposals" / f"{pid}.md").write_text(
        emit_frontmatter(fm) + "\n" + body, encoding="utf-8"
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r5a5-digest-"))
    vault = tmp / "vault"
    st = Store(vault, tmp / "mem.db")

    # --- proposal files: 2 draft (1 test, 1 real capture), 1 rejected.
    _proposal(
        vault,
        "2026-12-02-120322-semantic-kopi-tes-minuman-favorit-pagi-rem",
        "draft",
        "pin",
        "semantic/kopi-tes--minuman-favorit-pagi",
        source="dream:rem",
    )
    _proposal(
        vault, "2026-12-02-150101-local-aaa-light", "draft", "capture", "local-aaa"
    )
    _proposal(
        vault, "2026-12-02-0718-local-bbb-light", "rejected", "capture", "local-bbb"
    )

    # --- claim rows: 1 draft test, 1 draft real, 1 confirmed real.
    st.remember(
        "kopi tes",
        "minuman favorit",
        "kopi tubruk",
        scope="semantic",
        source="agent:test",
        evidence="test fixture",
        origin="agent",
    )
    st.remember(
        "jadwal les piano",
        "jadwal",
        "Selasa jam 16.00",
        scope="semantic",
        source="agent:test",
        evidence="test fixture",
        origin="agent",
    )
    st.remember(
        "rute lari pagi",
        "rute",
        "Taman Kota",
        scope="semantic",
        source="user:direct",
        evidence="test fixture",
        origin="user",
    )
    # confirm the real one so drafts = 2 (test + piano), confirmed = 1
    row = st._db.execute(
        "SELECT id FROM claims WHERE subject='rute lari pagi'"
    ).fetchone()
    st.confirm(row[0], actor="human-test")

    before_files = {p.name: p.read_bytes() for p in (vault / "proposals").glob("*.md")}
    before_claims = st._db.execute(
        "SELECT id, status FROM claims ORDER BY id"
    ).fetchall()

    d = review_digest(st)

    # proposal universe.
    check(
        "D1a total proposal files = 3",
        d["proposals"]["total_files"] == 3,
        str(d["proposals"]),
    )
    check(
        "D1b by_status draft=2 rejected=1",
        d["proposals"]["by_status"] == {"draft": 2, "rejected": 1},
        str(d["proposals"]["by_status"]),
    )
    check(
        "D2a drafts=2, by relation capture=1 pin=1",
        d["proposals"]["drafts"] == 2
        and d["proposals"]["by_relation"].get("capture") == 2
        and d["proposals"]["by_relation"].get("pin") == 1,
        str(d["proposals"]["by_relation"]),
    )
    check(
        "D2b draft_list holds only drafts (no rejected)",
        len(d["proposals"]["draft_list"]) == 2
        and all(p["status"] == "draft" for p in d["proposals"]["draft_list"]),
    )

    # test-candidate flag.
    check(
        "D3a kopi-tes draft flagged test_candidate",
        d["proposals"]["drafts_test_candidate"] == 1
        and d["proposals"]["drafts_other"] == 1,
        str(d["proposals"]),
    )
    check(
        "D3b is_test_candidate: tesku/-tes/tes-word fire",
        is_test_candidate("payung tesku")
        and is_test_candidate("buku-tes-dune")
        and is_test_candidate("jadwal tes gym")
        and not is_test_candidate("jadwal les piano")
        and not is_test_candidate("rute lari pagi"),
    )
    check(
        "D3c ikan cupang (no 'tes') is a CANDIDATE flag, not a verdict",
        is_test_candidate("ikan cupang"),
    )

    # claim universe, separate from proposals.
    check(
        "D4a claims total=3 by_status draft=2 confirmed=1",
        d["claims"]["total"] == 3
        and d["claims"]["by_status"].get("draft") == 2
        and d["claims"]["by_status"].get("confirmed") == 1,
        str(d["claims"]),
    )
    check(
        "D4b draft claims: 1 test-candidate, 1 other",
        d["claims"]["drafts_test_candidate"] == 1 and d["claims"]["drafts_other"] == 1,
        str(d["claims"]),
    )

    # suggestions are text-only; digest writes nothing.
    cmds = d["suggested_reject_commands"]
    check(
        "D5a exactly 1 suggested command (the test draft only)",
        len(cmds) == 1 and "kopi-tes" in cmds[0],
        str(cmds),
    )
    check(
        "D5b command carries <REVIEWER> placeholder + reject",
        "<REVIEWER>" in cmds[0] and "--decision reject" in cmds[0],
        str(cmds),
    )
    after_files = {p.name: p.read_bytes() for p in (vault / "proposals").glob("*.md")}
    after_claims = st._db.execute(
        "SELECT id, status FROM claims ORDER BY id"
    ).fetchall()
    check(
        "D5c digest wrote nothing (files + DB unchanged)",
        before_files == after_files and before_claims == after_claims,
    )

    st.close()
    print(f"\n== {PASS}/{PASS + FAIL} PASS ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
