#!/usr/bin/env python3
"""mayo-memory nightly Dreaming (cron B, --no-agent deterministic job).

Runs the plugin's deterministic ``dream deep`` then ``dream rem`` passes.
Each also re-runs the light triage (capture queue + stale check + chain
integrity). Zero model calls. Proposals only — nothing goes live, and
adoption needs a reviewer different from the author.

- deep: same-subject clusters (>=3 claims) -> merge-candidate proposals;
  drafts older than 7 days -> confirm-or-deprecate proposals.
- rem: claims recalled >=3 times -> pin proposals. No new memory text.

Post-hoc dedupe: in-store dedupe (follow-up B) already prevents
re-proposing within a run, but a run can still rewrite a file under a
new name; this wrapper snapshots the
draft proposals before the run, and deletes any file the run created
that duplicates an already-existing draft proposal (same kind + action
+ target). Unparseable new files are kept (fail-open). So the nightly
run is silent and writes nothing new when there is nothing new to
propose, and never accumulates duplicates. (The hourly script guards
the same problem before the run instead; deep/rem cannot be split
from the light section, so post-hoc is the only shape that works here.)

Concurrency : this script and the hourly script share
one flock (``plugin-data/mayo-memory/cron.lock``), held for the whole
run — the 03:00 triple firing (hourly + nightly deep + rem) used to run
dream() concurrently and corrupt the capture queue. The light triage
inside deep/rem now also passes --session-db, so capture proposals it
creates carry real topics (previously they fell back to session ids).

Every run appends one line per mode to
``plugin-data/mayo-memory/cron.log`` (the sanctioned store location,
not the plugin install dir).

Exit 0 on success. Exit 1 on error, after logging and printing a
one-line error, so cron marks the run failed.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
import contextlib

VAULT = Path.home() / "vault/mayo"
# Active profile: MAYO_PROFILE env (cron for another profile sets it);
# default "mayo" keeps the original operator cron unchanged.
_PROFILE = os.environ.get("MAYO_PROFILE", "").strip() or "mayo"
_PROFILE_DIR = Path.home() / ".hermes" / "profiles" / _PROFILE
CLI = _PROFILE_DIR / "plugins/mayo-memory/cli.py"
DB = _PROFILE_DIR / "plugin-data/mayo-memory/mayo-memory.db"
STATE_DB = _PROFILE_DIR / "state.db"  # read-only, for proposal topics
# Interim exception, as in the hourly script: cron runs outside the
# agent with no official replacement surface; --session-db (legacy SQL)
# stays but fail-LOUD. See the note in mayo-memory-hourly.py.
LOG = _PROFILE_DIR / "plugin-data/mayo-memory/cron.log"
LOCK = _PROFILE_DIR / "plugin-data/mayo-memory/cron.lock"
JOB = "mayo-memory-nightly"

_FM_KEY = re.compile(r"^(subject|relation|source|status):\s*(.+?)\s*$")


def _unquote(v: str) -> str:
    """Unquote one frontmatter scalar: double-quoted (JSON escaping,
    e.g. embedded quotes) or single-quoted, else bare."""
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        try:
            return json.loads(v)
        except Exception:
            return v[1:-1]
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _acquire_lock(timeout: float = 300.0) -> int:
    """Exclusive flock for the whole run — see
    mayo-memory-hourly.py for the full rationale (03:00 triple firing
    corrupted the capture queue). Raises RuntimeError on timeout."""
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
                    f"cron lock timeout after {timeout}s ({LOCK})"
                ) from None
            time.sleep(1.0)


def _release_lock(fd: int) -> None:
    with contextlib.suppress(Exception):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(Exception):
        os.close(fd)


def _log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{_now()} {JOB} {line}\n")
    except Exception:
        pass  # logging must never fail the job


def _proposal_key(path: Path) -> tuple[str, str, str] | None:
    """(kind, action, target) of a draft dream proposal, else None."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return None
    if not lines or lines[0].strip() != "---":
        return None
    fm: dict[str, str] = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        m = _FM_KEY.match(ln)
        if m:
            fm[m.group(1)] = _unquote(m.group(2))
    if (
        fm.get("status") != "draft"
        or not (fm.get("source") or "").startswith("dream:")
        or not fm.get("relation")
        or not fm.get("subject")
    ):
        return None
    kind = fm["source"][len("dream:") :]
    return (kind, fm["relation"], fm["subject"])


def _draft_keys() -> dict[tuple[str, str, str], set[str]]:
    """Draft proposal key -> set of filenames holding it. A set, not a
    single name: duplicates may already exist, and the dedupe rule
    (below) must see all of them."""
    d = VAULT / "proposals"
    out: dict[tuple[str, str, str], set[str]] = {}
    if not d.exists():
        return out
    for path in d.glob("*.md"):
        key = _proposal_key(path)
        if key:
            out.setdefault(key, set()).add(path.name)
    return out


def _snapshot() -> dict[str, str]:
    """{proposal filename: sha256} — detects files dream created OR
    rewrote, even when the run lands in the same minute (filenames
    collide: ``YYYY-MM-DD-HHMM-...``) and a name-only diff would miss
    the rewrite entirely."""
    d = VAULT / "proposals"
    snap: dict[str, str] = {}
    if not d.exists():
        return snap
    for path in d.glob("*.md"):
        with contextlib.suppress(Exception):
            snap[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snap


def _run_dream(mode: str) -> dict:
    before_hash = _snapshot()
    before_keys = _draft_keys()  # key -> filename that already holds it
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--vault",
            str(VAULT),
            "--db",
            str(DB),
            "dream",
            "--mode",
            mode,
            "--session-db",
            str(STATE_DB),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dream {mode} exit={proc.returncode}: "
            f"{(proc.stdout + proc.stderr).strip()[-300:]}"
        )
    try:
        out = json.loads(proc.stdout)
    except Exception as exc:
        raise RuntimeError(f"dream {mode}: unparsable stdout: {exc}") from exc
    if not out.get("ok"):
        raise RuntimeError(f"dream {mode}: rejected: {out.get('error')}")
    # Post-hoc dedupe: drop files this run created/rewrote that duplicate
    # an already-existing draft proposal (same kind + action + target).
    # A file whose key already existed before under ANY filename other
    # than its own is a duplicate — at most one draft file per key
    # survives, the oldest. A file whose key existed before only under
    # its own name is a refresh of that same proposal: keep it, and do
    # NOT count it as new. Only a key never seen before counts as new.
    deduped = 0
    kept_new = 0
    d = VAULT / "proposals"
    if d.exists():
        after_hash = _snapshot()
        for name, h in after_hash.items():
            if before_hash.get(name) == h:
                continue  # untouched by this run
            path = d / name
            key = _proposal_key(path)
            if key and key in before_keys and (before_keys[key] - {name}):
                try:
                    path.unlink()
                    deduped += 1
                except Exception:
                    kept_new += 1
            elif key and key in before_keys:
                pass  # refresh of the same proposal, same filename
            else:
                kept_new += 1
    out["deduped"] = deduped
    out["kept_new"] = kept_new
    return out


def main() -> int:
    try:
        fd = _acquire_lock()
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-memory nightly dreaming FAILED: {exc}")
        return 1
    try:
        total_new = 0
        total_stale = 0
        total_broken = 0
        total_deduped = 0
        queue_pending = 0
        for mode in ("deep", "rem"):
            out = _run_dream(mode)
            n = out.get("kept_new", 0)
            stale = len(out.get("stale", []))
            broken = len(out.get("chain_broken", []))
            # fix410: queue_pending = the queue BEFORE the run; what
            # is still queued after the run is queue_pending_after.
            queue_pending = out.get("queue_pending_after", out.get("queue_pending", 0))
            total_new += n
            total_stale = max(total_stale, stale)
            total_broken = max(total_broken, broken)
            total_deduped += out.get("deduped", 0)
            _log(
                f"dream {mode}: proposed={len(out.get('proposed', []))} "
                f"new={n} deduped={out.get('deduped', 0)} "
                f"triaged_junk={len(out.get('triaged_junk', []))} "
                f"stale={stale} chain_broken={broken} "
                f"queue_pending={queue_pending}"
            )
        if total_new or total_broken:
            print(
                f"mayo-memory nightly dreaming: {total_new} new proposal(s), "
                f"{total_stale} stale claim(s), {total_broken} chain break(s), "
                f"{queue_pending} session(s) still queued"
            )
        return 0
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-memory nightly dreaming FAILED: {exc}")
        return 1
    finally:
        _release_lock(fd)


if __name__ == "__main__":
    raise SystemExit(main())
