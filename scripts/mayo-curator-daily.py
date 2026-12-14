#!/usr/bin/env python3
"""Daily curator cron: mine session evidence into the review queue.

Called by Hermes cron --no-agent (no model). Mining only (dry-run
against skills): never applies, never writes memory, never edits a
skill. Stdlib only.
"""

import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent / "plugins" / "mayo-routing")
)

from cli import run_mine  # noqa: E402
import evidence as ev  # noqa: E402


def main() -> int:
    paths = ev.default_paths()
    created, deduped, summary = run_mine(paths)
    # Print only when there are new candidates (empty hour = silent).
    if created:
        print(
            f"mayo-curator daily: {created} new candidates, "
            f"{deduped} deduped, {summary['sessions']} sessions, "
            f"{summary['user_msgs']} user messages"
        )
    # Drain kind='ignore': the classifier already decided during mining
    # that these are not skill-curator work; the queue only records that
    # decision. Other kinds are never auto-decided.
    from curator import CuratorDB  # noqa: E402

    db = CuratorDB(paths["data_dir"] / "curator.db")
    try:
        closed = db.auto_reject_ignore()
    finally:
        db.close()
    if closed:
        print(
            f"mayo-curator daily: {len(closed)} 'ignore' candidates "
            f"auto-closed: {closed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
