#!/usr/bin/env python3
"""-12-13: lesson archive + reviewed lookup window."""

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lessons import LessonStore  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="b3-lesson-"))
    store = LessonStore(tmp / "lessons.db")
    # 1 lesson reviewed lama + 60 unreviewed baru (jendela lama penuh).
    old = store.save(
        session_id="s-old",
        topic="kopi tubruk",
        lesson="Kopi tubruk diseduh air mendidih langsung.",
        outcome="failure",
        reviewed=1,
    )["id"]
    ids = []
    for i in range(60):
        ids.append(
            store.save(
                session_id=f"s-{i}",
                topic=f"topik {i}",
                lesson=f"Successful task number {i}.",
                outcome="success",
                reviewed=0,
            )["id"]
        )
    rows = store.list(reviewed=1, archived=0, limit=50)
    check(
        "reviewed lookup finds the old lesson outside the 50 window",
        any(r["id"] == old for r in rows) and len(rows) == 1,
        str(len(rows)),
    )
    rows50 = store.list(limit=50)
    check(
        "the old window indeed lacks the reviewed lesson",
        not any(r["id"] == old for r in rows50),
    )
    check("mark_archived existing row", store.mark_archived(ids[0]) is True)
    check(
        "archived leaves the archived=0 list",
        not any(r["id"] == ids[0] for r in store.list(archived=0, limit=50)),
    )
    check(
        "archived stays in the archived=1 list (full trail)",
        any(r["id"] == ids[0] for r in store.list(archived=1, limit=50)),
    )
    check(
        "archiving does not activate reviewed",
        store.list(archived=1, limit=50)[0]["reviewed"] == 0,
    )
    check("mark_archived missing id False", store.mark_archived(999999) is False)
    store.close()
    # Migration: reopen the same DB (archived column already exists).
    store2 = LessonStore(tmp / "lessons.db")
    check("reopen after migration ok", len(store2.list(archived=1, limit=50)) == 1)
    store2.close()
    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
