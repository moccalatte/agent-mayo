#!/usr/bin/env python3
"""Tests — audit hash-chain race + verify segmentation.

Run: python3 test_mandat13_audit_chain.py
(from plugins/mayo-memory/tests/; stdlib only; temp vault + DB.)

Root cause under test: the live audit chain broke at an old
sequence because two concurrent INJECT turns read the same tail
hash and both appended (a fork). Fix 0.3.28: appends are
serialised by flock + commit before releasing the lock;
audit_verify is segment-aware (one historic break does not blind
later verification).

Coverage:
  T1 8 processes x 50 concurrent appends -> 400 entries, verify
      ok, 0 forks.
  T2 8 threads (separate Stores) x 50 appends -> verify ok.
  T3 Synthetic fork -> breaks=[seq], segments=2, last_segment_ok,
      ok=False, broken_at_seq back-compatible.
  T4 Tampering a detail in the last segment -> hash_mismatches,
      last segment not ok.
  T5 Appends after a break chain from the tail (breaks do not grow).
  T6 Caller DML uncommitted -> _audit flushes, no error, the audit
      row + the DML are both committed.
"""

import hashlib
import multiprocessing as mp
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(PLUGIN))

from store import Store  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def _worker(vault: str, db: str, tag: str, n: int):
    st = Store(Path(vault), Path(db))
    for i in range(n):
        st._audit("pre_llm_call", "INJECT", f"semantic/tes-{tag}", f"turn={tag} i={i}")
    st.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="audit-chain-"))
    vault = tmp / "vault"
    db = tmp / "data" / "mayo-memory.db"

    # T1 — multiprocess race (the exact shape of the old incident)
    procs = [
        mp.Process(target=_worker, args=(str(vault), str(db), f"p{k}", 50))
        for k in range(8)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
    check(
        "T1 all processes finished",
        all(p.exitcode == 0 for p in procs),
        str([p.exitcode for p in procs]),
    )
    st = Store(vault, db)
    v = st.audit_verify()
    check("T1 400 entries", v["entries"] == 400, str(v))
    check("T1 verify ok, 0 breaks", v["ok"] and v["breaks"] == [], str(v))
    raw = sqlite3.connect(str(db))
    forks = raw.execute(
        "SELECT prev_hash,COUNT(*) c FROM audit GROUP BY prev_hash HAVING c>1"
    ).fetchall()
    check("T1 0 fork prev_hash", forks == [], str(forks))
    raw.close()

    # T2 — concurrent threads, a separate Store per thread
    db2 = tmp / "data2" / "mayo-memory.db"
    threads = [
        threading.Thread(target=_worker, args=(str(vault), str(db2), f"t{k}", 50))
        for k in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    st2 = Store(vault, db2)
    v2 = st2.audit_verify()
    check("T2 400 entries, verify ok", v2["entries"] == 400 and v2["ok"], str(v2))
    st2.close()

    # T3 — synthetic fork (known break) + segmentation
    for i in range(5):
        st._audit("agent", "ADD", f"semantic/tes-{i}", f"i={i}")
    stale_prev = st._db.execute(
        "SELECT hash FROM audit ORDER BY seq LIMIT 1 OFFSET 10"
    ).fetchone()[0]
    ts = 1796643181
    payload = f"{stale_prev}|{ts}|pre_llm_call|INJECT|semantic/fork|turn=fork|0.3.25"
    fh = hashlib.sha256(payload.encode()).hexdigest()
    cur = st._db.execute(
        "INSERT INTO audit(ts,actor,action,claim_id,detail,prev_hash,hash,"
        "plugin_version) VALUES (?,?,?,?,?,?,?,?)",
        (
            ts,
            "pre_llm_call",
            "INJECT",
            "semantic/fork",
            "turn=fork",
            stale_prev,
            fh,
            "0.3.25",
        ),
    )
    fork_seq = cur.lastrowid
    st._db.commit()
    v3 = st.audit_verify()
    check("T3 ok=False", v3["ok"] is False, str(v3))
    check("T3 breaks=[fork_seq]", v3["breaks"] == [fork_seq], str(v3))
    check("T3 broken_at_seq compatible", v3.get("broken_at_seq") == fork_seq)
    check("T3 segments=2", v3["segments"] == 2, str(v3))
    check("T3 last_segment_ok", v3["last_segment_ok"] is True, str(v3))
    check("T3 hash_mismatches empty", v3["hash_mismatches"] == [], str(v3))

    # T5 — appends after a break chain from the tail, breaks stay
    st._audit("agent", "ADD", "semantic/after-fork", "continue")
    st._audit("agent", "ADD", "semantic/after-fork-2", "continue2")
    v5 = st.audit_verify()
    check("T5 breaks stay at 1", v5["breaks"] == [fork_seq], str(v5))
    check("T5 last segment grows", v5["last_segment_entries"] == 3, str(v5))
    check("T5 last_segment_ok", v5["last_segment_ok"] is True, str(v5))

    # T4 — tampering a last-segment row detail is detected
    last_seq = st._db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
    st._db.execute(
        "UPDATE audit SET detail='changed silently' WHERE seq=?", (last_seq,)
    )
    st._db.commit()
    v4 = st.audit_verify()
    check("T4 hash_mismatches=[last]", v4["hash_mismatches"] == [last_seq], str(v4))
    check("T4 last_segment_ok=False", v4["last_segment_ok"] is False, str(v4))

    # T6 — caller DML uncommitted: _audit flushes without error
    st._db.execute(
        "INSERT INTO claims(id,ckey,subject,relation,scope,status,path,"
        "created,updated,confidence,superseded_by,supersedes,last_verified)"
        " VALUES ('semantic/flush-tes','k','s','r','semantic','draft','/tmp/x',"
        "1,1,0.5,'','[]',1)"
    )
    check("T6 transaction open before audit", st._db.in_transaction)
    st._audit("agent", "ADD", "semantic/flush-tes", "flush")
    row = st._db.execute(
        "SELECT COUNT(*) FROM claims WHERE id='semantic/flush-tes'"
    ).fetchone()[0]
    check("T6 caller DML committed too", row == 1)
    other = sqlite3.connect(str(db))
    seen = other.execute(
        "SELECT COUNT(*) FROM claims WHERE id='semantic/flush-tes'"
    ).fetchone()[0]
    check("T6 visible to another connection", seen == 1)
    other.close()
    st.close()

    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
