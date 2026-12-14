#!/usr/bin/env python3
"""mayo-observe anchor cron (cron B/F, --no-agent deterministic job).

Rewrites the audit anchor on a schedule and backs it up off-machine.
The anchor is the only thing that detects a TOTAL audit wipe including
the watermark meta (fix410 caveat #2, closed by anchors in 0.2.5) —
but it only protects up to the event count it was written at. The
latest anchor was 194 events while the audit had already grown past
202, so without a periodic rewrite the anchor goes stale within hours
of normal agent activity.

What one run does (in order, under one flock):
  1. Read the current audit event count (verify() must pass — a
     broken chain refuses the anchor, it must never be papered over).
  2. If the newest anchor already covers this exact event count AND
     its files are already backed up with matching md5 -> log
     "skip: anchor up to date" and exit 0 (idempotent; no anchor
     spam when nothing happened since the last run).
  3. Else run audit_cli.py anchor (writes anchor-<n>-<ts>.json +
     audit-export-<n>-<ts>.jsonl into <plugin-data>/mayo-observe/anchors/).
  4. Run audit_cli.py verify-anchor on the new anchor (cross-check
     DB vs anchor + export hash). A failure here exits 1 — the
     backup step never runs on an unverified anchor.
  5. Backfill-copy every anchor/export file missing from
     ~/backups/mayo-observe-anchors/ (md5-verified after copy), so
     the off-machine backup converges even if a previous run died
     between steps 3 and 5.

Concurrency: the script holds an exclusive flock on
plugin-data/mayo-observe/anchor-cron.lock for the whole run (timeout
300 s). The anchor job only ever contends with itself (hourly /
nightly memory crons touch a different DB and a different lock), but
a scheduler double-fire or a manual run overlapping the cron must
never write two anchors over each other.

Schedule (created by the maintainer at deploy time):
  hermes -p mayo cron create --name mayo-observe-anchor-daily \
      --script mayo-observe-anchor.py --no-agent '0 5 * * *'
  (05:00 WIB daily — after the 03:00 nightly + 04:00 curator runs,
  so the anchor covers a full night of activity; --catch-up left at
  the profile default: a missed 05:00 is booked 'missed' in
  `hermes cron runs` and the NEXT run backfills, because the anchor
  is derived from live state — nothing is lost by a missed firing,
  only delayed.)

Every run appends one line to
plugin-data/mayo-observe/anchor-cron.log. Exit 0 on success
(including skips). Exit 1 on error, after logging, so cron marks
the run failed.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
import contextlib

PROFILE = Path(
    os.environ.get("MAYO_OBSERVE_PROFILE")
    or str(
        Path.home()
        / ".hermes"
        / "profiles"
        / (os.environ.get("MAYO_PROFILE", "").strip() or "mayo")
    )
)
OBSERVE_DIR = PROFILE / "plugin-data" / "mayo-observe"
AUDIT_CLI = PROFILE / "plugins" / "mayo-observe" / "audit_cli.py"
AUDIT_DB = OBSERVE_DIR / "mayo-observe-audit.db"
ANCHOR_DIR = OBSERVE_DIR / "anchors"
BACKUP_DIR = Path(
    os.environ.get(
        "MAYO_OBSERVE_BACKUP_DIR", str(Path.home() / "backups/mayo-observe-anchors")
    )
)
LOG = OBSERVE_DIR / "anchor-cron.log"
LOCK = OBSERVE_DIR / "anchor-cron.lock"
PY = os.environ.get(
    "MAYO_HERMES_PY",
    str(Path.home() / ".hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3"),
)
JOB = "mayo-observe-anchor"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{_now()} {JOB} {line}\n")
    except Exception:
        pass  # logging must never fail the job


def _md5(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _acquire_lock(timeout: float = 300.0) -> int:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(fd)
                raise RuntimeError(
                    f"anchor cron lock timeout after {timeout}s ({LOCK})"
                ) from None
            time.sleep(1.0)


def _release_lock(fd: int) -> None:
    with contextlib.suppress(Exception):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(Exception):
        os.close(fd)


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PY, str(AUDIT_CLI), "--db", str(AUDIT_DB), *args],
        capture_output=True,
        text=True,
        timeout=300,
    )


def _latest_anchor() -> dict | None:
    """Newest anchor record in ANCHOR_DIR (by created_ts), or None."""
    best = None
    best_ts = -1.0
    if not ANCHOR_DIR.is_dir():
        return None
    for fp in ANCHOR_DIR.glob("anchor-*.json"):
        try:
            rec = json.loads(fp.read_text(encoding="utf-8"))
            ts = float(rec.get("created_ts", 0) or 0)
        except (OSError, ValueError, TypeError):
            continue
        if ts > best_ts:
            best_ts = ts
            best = rec
            best["_path"] = str(fp)
    return best


def _audit_event_count() -> int:
    """Current event count from the audit DB (read-only, WAL-safe:
    sqlite3 connect in mode=ro never creates -shm/-wal sidecars)."""
    import sqlite3

    conn = sqlite3.connect(f"file:{AUDIT_DB}?mode=ro", uri=True, timeout=10)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='event_count'").fetchone()
        if row is not None:
            return int(row[0])
        return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    finally:
        conn.close()


def _backfill_backup() -> tuple[int, int]:
    """Copy every anchor/export file missing from BACKUP_DIR, md5-verified.
    Returns (copied, already_present). Raises on a copy or md5 mismatch."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    copied = 0
    present = 0
    for fp in sorted(ANCHOR_DIR.glob("anchor-*.json")) + sorted(
        ANCHOR_DIR.glob("audit-export-*.jsonl")
    ):
        dst = BACKUP_DIR / fp.name
        if dst.exists() and _md5(dst) == _md5(fp):
            present += 1
            continue
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.write_bytes(fp.read_bytes())
        if _md5(tmp) != _md5(fp):
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"backup md5 mismatch: {fp.name}")
        os.replace(tmp, dst)
        copied += 1
    return copied, present


def main() -> int:
    try:
        fd = _acquire_lock(
            timeout=float(os.environ.get("MAYO_ANCHOR_LOCK_TIMEOUT", "300"))
        )
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-observe anchor cron FAILED: {exc}")
        return 1
    try:
        n = _audit_event_count()
        latest = _latest_anchor()
        if latest is not None and int(latest.get("event_count", -1)) == n:
            # Anchor already covers this count — but only skip when
            # the backup also has it (else this run is the backfill).
            anchor_name = Path(latest["_path"]).name
            export_name = latest.get("export_file", "")
            backed = (BACKUP_DIR / anchor_name).exists() and (
                not export_name or (BACKUP_DIR / export_name).exists()
            )
            if backed:
                # Verify the backed-up copies byte-match before skipping.
                ok = _md5(BACKUP_DIR / anchor_name) == _md5(Path(latest["_path"]))
                if export_name:
                    ok = ok and _md5(BACKUP_DIR / export_name) == _md5(
                        ANCHOR_DIR / export_name
                    )
                if ok:
                    _log(f"skip: anchor up to date (event_count={n})")
                    return 0
            copied, _ = _backfill_backup()
            _log(
                f"backfill: anchor up to date (event_count={n}), "
                f"copied {copied} missing backup file(s)"
            )
            return 0
        # 1. verify() must pass before any anchor is written.
        v = _run_cli("verify")
        if v.returncode != 0:
            raise RuntimeError(
                f"audit verify failed, anchor refused: "
                f"{(v.stdout + v.stderr).strip()[-300:]}"
            )
        # 2. Write the anchor + export.
        a = _run_cli("anchor")
        if a.returncode != 0:
            raise RuntimeError(
                f"audit anchor failed: {(a.stdout + a.stderr).strip()[-300:]}"
            )
        anchor_path = None
        for line in a.stdout.splitlines():
            if line.startswith("jangkar OK: "):
                anchor_path = line[len("jangkar OK: ") :].strip()
        if not anchor_path:
            raise RuntimeError(f"anchor wrote no path: {a.stdout[-300:]}")
        # 3. Cross-verify DB vs the new anchor before backing it up.
        va = _run_cli("verify-anchor", "--anchor", anchor_path)
        if va.returncode != 0:
            raise RuntimeError(
                f"verify-anchor failed for {anchor_path}: "
                f"{(va.stdout + va.stderr).strip()[-300:]}"
            )
        # 4. Back up (backfill copies every missing file, md5-checked).
        copied, present = _backfill_backup()
        rec = json.loads(Path(anchor_path).read_text(encoding="utf-8"))
        _log(
            f"anchor OK: event_count={rec['event_count']} "
            f"anchor={Path(anchor_path).name} "
            f"backup_copied={copied} backup_present={present}"
        )
        print(
            f"mayo-observe anchor: event_count={rec['event_count']} "
            f"({Path(anchor_path).name}), backup {copied} new / "
            f"{present} already present"
        )
        return 0
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-observe anchor cron FAILED: {exc}")
        return 1
    finally:
        _release_lock(fd)


if __name__ == "__main__":
    raise SystemExit(main())
