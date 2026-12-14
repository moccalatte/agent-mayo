#!/usr/bin/env python3
"""Tests — recall relevance + history bucket.

Run: python3 test_mandat13_recall_gate.py
(from plugins/mayo-memory/tests/; stdlib only; temp vault + DB.)

Measured root cause (40-query battery): 41% of should-be-empty
queries were contaminated with irrelevant claims (OR-token with no
threshold, the year token "2026", a common language token); the
history path presented deprecated claims as FACT:; a live deleted
tombstone sat as a draft; proposals_pending counted rejected files.

Coverage:
  Multi-token common-token-only query -> irrelevant claims dropped.
  The right query still Hit@1 (>=2 matching tokens).
  A single rare token (DF<=2) still passes.
  An explicit one-token query is not gated.
  Year tokens are dropped from the query.
  include_superseded: superseded in, deprecated NOT.
  History build_recall_context: deprecated never FACT.
  Confirmed tombstone supersede -> deprecated, not draft, and does
      not recall as a fact.
  proposals_pending counts drafts only; proposals_total all files.
  cleanup_deleted_markers catches an exact deleted-marker body.
"""

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(PLUGIN))

from store import Store  # noqa: E402
import recall as recall_mod  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="recall-gate-"))
    vault = tmp / "vault"
    db = tmp / "data" / "mayo-memory.db"
    st = Store(vault, db)

    # Contents: 1 real fact + 6 episodic claims sharing common words
    st.remember(
        "pengguna",
        "target belajar fotografi",
        "target bisa memotret manual dalam 6 bulan",
        scope="semantic",
        evidence="test:recall-gate",
        origin="user",
    )
    for i in range(6):
        st.remember(
            f"akun-x-{i}",
            f"laporan bitcoin {i}",
            f"postingan bahasa inggris soal harga bitcoin turun "
            f"ke 52 ribu dolar edisi {i} tahun 2026",
            scope="episodic",
            evidence="test:recall-gate",
            origin="agent",
        )

    # Meeting-notes query -> bitcoin matches only common/year tokens
    r1 = st.recall("rapat warga catatan November 2026 isinya apa", limit=5)
    check("year/common contamination dropped", r1 == [], str([x["id"] for x in r1]))

    # The right query is still found at position 1
    r2 = st.recall("target belajar fotografi berapa lama", limit=5)
    check(
        "Hit@1 the right fact",
        bool(r2) and "fotografi" in r2[0]["id"],
        str([x["id"] for x in r2]),
    )
    check(
        "bitcoin not included",
        all("bitcoin" not in x["id"] for x in r2),
        str([x["id"] for x in r2]),
    )

    # A single rare token in a multi-token query still passes
    r3 = st.recall("fotografi xyzzy tidakada", limit=5)
    check(
        "rare token passes",
        any("fotografi" in x["id"] for x in r3),
        str([x["id"] for x in r3]),
    )

    # An explicit single token is not gated
    r4 = st.recall("bitcoin", limit=5)
    check("explicit single token passes", len(r4) >= 3, str(len(r4)))

    # A year alone in a mixed query does not pull episodic claims
    r5 = st.recall("jadwal servis motor 2026", limit=5)
    check("year dropped", r5 == [], str([x["id"] for x in r5]))

    # Supersede then deprecate; history presents no false FACT
    old = st.remember(
        "pengguna",
        "target tabungan liburan",
        "target tabungan liburan 20 juta",
        scope="semantic",
        evidence="test:recall-gate",
        origin="user",
    )
    new = st.supersede(
        old["id"],
        "target tabungan liburan 30 juta",
        reason="test correction",
        evidence="test:recall-gate",
        origin="user",
    )
    st.deprecate(new["id"], actor="human", reason="test finished")
    hist = st.recall(
        "target tabungan rumah dulu berapa", include_superseded=True, limit=10
    )
    statuses = {x["status"] for x in hist}
    check("superseded enters the archive", "superseded" in statuses, str(statuses))
    check("deprecated does not enter", "deprecated" not in statuses, str(statuses))
    ctx, _ = recall_mod.build_recall_context(
        st, "target tabungan rumah saya dulu berapa, sekarang berapa?"
    )
    ctx = ctx or ""
    check(
        "deprecated is not FACT",
        "FACT: target tabungan liburan 30" not in ctx,
        ctx[:300],
    )
    check("old value labelled ARCHIVE", "ARCHIVE:" in ctx, ctx[:300])

    # Confirmed tombstone -> deprecated, does not recall
    pref = st.remember(
        "pengguna",
        "suka soto ayam",
        "lebih suka soto ayam daripada bakso",
        scope="preference",
        evidence="test:recall-gate",
        origin="user",
    )
    tomb = st.supersede(
        pref["id"],
        "dihapus",
        reason="user asked to delete",
        evidence="test:recall-gate",
        origin="user",
        confirm_delete=True,
    )
    check("tombstone deprecated", tomb["status"] == "deprecated", str(tomb))
    r8 = st.recall("soto ayam saya lebih suka yang mana", limit=5)
    check(
        "tombstone does not recall as FACT",
        all(x["claim"].strip() != "dihapus" for x in r8),
        str([(x["id"], x["claim"][:20]) for x in r8]),
    )

    # Cleanup of an exact deleted marker (hand-made live claim)
    legacy = st.remember(
        "pengguna",
        "suka nasi goreng",
        "lebih suka nasi goreng daripada mie",
        scope="preference",
        evidence="test:recall-gate",
        origin="user",
    )
    # Force the body into a tombstone bypassing the guard (legacy)
    p = Path(st.get(legacy["id"])["path"])
    text = p.read_text(encoding="utf-8")
    head, _, _ = text.partition("\n---\n")
    p.write_text(head + "\n---\n\ndihapus\n", encoding="utf-8")
    st.rebuild_index()
    found = st.cleanup_deleted_markers(dry_run=True)
    check(
        "exact marker detected",
        any(f["id"] == legacy["id"] for f in found["deprecated"]),
        str(found),
    )

    # proposals_pending counts drafts only
    prop = vault / "proposals"
    prop.mkdir(parents=True, exist_ok=True)
    (prop / "p-draft.md").write_text(
        "---\nid: p-draft\nstatus: draft\n---\n\nisi\n", encoding="utf-8"
    )
    (prop / "p-rejected.md").write_text(
        "---\nid: p-rejected\nstatus: rejected\n---\n\nisi\n", encoding="utf-8"
    )
    (prop / "p-deprecated.md").write_text(
        "---\nid: p-deprecated\nstatus: deprecated\n---\n\nisi\n", encoding="utf-8"
    )
    status = st.status()
    check(
        "proposals_pending=drafts only",
        status["proposals_pending"] == 1,
        str(status["proposals_pending"]),
    )
    check(
        "proposals_total=all",
        status["proposals_total"] == 3,
        str(status["proposals_total"]),
    )

    st.close()
    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
