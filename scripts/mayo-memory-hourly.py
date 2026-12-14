#!/usr/bin/env python3
"""mayo-memory hourly capture (cron B, --no-agent deterministic job).

Runs the plugin's deterministic ``dream light`` pass, which triages the
session-end capture queue (``_staging/queue.jsonl``, filled by the
``on_session_end`` hook) into draft proposals in ``~/vault/mayo/proposals/``.
Zero model calls. Proposals are staging only — nothing goes live, and
adoption needs a reviewer different from the author.

Dedupe, two layers: (1) a pre-guard skips the run entirely when the
queue is empty; and (2) a post-hoc dedupe deletes any file the run
created/rewrote that duplicates an already-existing draft proposal
(same kind + action + target). In-store dedupe (follow-up B) already
prevents re-proposing within a run; the post-hoc layer guards against
filename collisions across runs. Since fix410 0.3.4, dream() itself is
the queue consumer: every triaged entry is marked processed, so the
queue drains. (the old pre-guard skipped whenever
every pending session already had a draft proposal — that stranded
duplicate-session entries pending forever, so it was removed; the run
is cheap and idempotent.) Capture proposals carry a topic (first user
message, read from state.db read-only via --session-db) so a reviewer
can triage without opening every session.
Stale-claim reverify proposals are covered by the nightly deep run
instead (half-lives are 14+ days; an hourly re-check adds nothing).

Concurrency : this script and the nightly script share
one flock (``plugin-data/mayo-memory/cron.lock``), held for the whole
run — the 03:00 triple firing (hourly + nightly deep + rem) used to run
dream() concurrently and corrupt the capture queue.

Every run appends one line to ``plugin-data/mayo-memory/cron.log``
(the sanctioned store location, not the plugin install dir).

Exit 0 on success (including skips). Exit 1 on error, after logging
and printing a one-line error, so cron marks the run failed.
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
# Interim exception, deliberate: cron runs outside the agent — there is
# no ctx.dispatch_tool and no official read-only CLI surface for
# session_search (``hermes sessions export`` opens the DB read-write).
# So --session-db (legacy SQL) stays, but fail-LOUD: an unrecognized
# schema raises SchemaMismatchError -> CLI exit 2 -> the cron failure is
# visible, never a silent neutral score. Long-term replacement: record
# transcripts via a hook into Mayo's own DB.
LOG = _PROFILE_DIR / "plugin-data/mayo-memory/cron.log"
LOCK = _PROFILE_DIR / "plugin-data/mayo-memory/cron.lock"
JOB = "mayo-memory-hourly"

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
    """Exclusive flock for the whole run (hardening-af B3).

    The 03:00 triple firing (hourly light + nightly deep + rem) used to
    run dream() concurrently; the capture queue is a single JSONL file
    read-modify-rewritten per session, and concurrent runs corrupted it
    in repro (queue 277 -> 284 lines with duplicated entries, 2
    unparseable lines = silently lost sessions, 40/40 duplicate
    proposals). Holding one lock across both cron scripts serialises
    them. flock is released on process death, so there is no stale lock
    to clean up. Raises RuntimeError on timeout — the caller logs it and
    exits 1, the queue persists, the next firing retries."""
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


def _pending_sessions() -> list[str] | None:
    """Pending (unprocessed) session ids from the capture queue.

    Returns None when the queue is unreadable (fail-open: run dream)."""
    q = VAULT / "_staging" / "queue.jsonl"
    if not q.exists():
        return []
    try:
        out = []
        for line in q.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            if not e.get("processed") and e.get("session_id"):
                out.append(str(e["session_id"]))
        return out
    except Exception:
        return None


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


def _dedupe(
    before_hash: dict[str, str], before_keys: dict[tuple[str, str, str], set[str]]
) -> tuple[int, int]:
    """Post-hoc dedupe after a dream run. Returns (deduped, kept_new).

    A file the run created/rewrote is a duplicate iff its key already
    existed before under ANY filename other than its own — i.e. at most
    one draft file per key survives, the oldest. A file whose key
    existed before only under its own name is a refresh of that same
    proposal: keep it, do not count it as new. Only a key never seen
    before counts as new. Unparseable files are kept (fail-open)."""
    deduped = 0
    kept_new = 0
    d = VAULT / "proposals"
    if not d.exists():
        return deduped, kept_new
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
    return deduped, kept_new


def _run_dream(mode: str) -> dict:
    before_hash = _snapshot()
    before_keys = _draft_keys()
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
    deduped, kept_new = _dedupe(before_hash, before_keys)
    out["deduped"] = deduped
    out["kept_new"] = kept_new
    return out


def main() -> int:
    try:
        fd = _acquire_lock()
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-memory hourly capture FAILED: {exc}")
        return 1
    try:
        pending = _pending_sessions()
        if pending is None:
            _log("queue unreadable, fail-open: running dream light")
        elif not pending:
            # the old pre-guard skipped whenever every
            # pending session already had a draft proposal — but that
            # stranded duplicate-session entries pending forever (a
            # re-ended session already has a proposal, so no new session
            # ever triggers a run to drain it), and it gated the stale /
            # chain checks on new sessions arriving. dream() itself is
            # idempotent and drains the queue, so run it whenever
            # anything is pending; skip only on an empty queue.
            _log("skip: queue empty")
            return 0
        out = _run_dream("light")
        n = out.get("kept_new", 0)
        stale = len(out.get("stale", []))
        broken = len(out.get("chain_broken", []))
        # fix410: queue_pending = the queue BEFORE the run; what is
        # still queued after the run is queue_pending_after (0 when
        # every entry was triaged).
        q = out.get("queue_pending_after", out.get("queue_pending"))
        _log(
            f"dream light: proposed={len(out.get('proposed', []))} "
            f"new={n} deduped={out.get('deduped', 0)} "
            f"triaged_junk={len(out.get('triaged_junk', []))} stale={stale} "
            f"chain_broken={broken} queue_pending={q}"
        )
        if n or broken:
            print(
                f"mayo-memory hourly capture: {n} new proposal(s), "
                f"{stale} stale claim(s), {broken} chain break(s), "
                f"{q} session(s) still queued"
            )
        return 0
    except Exception as exc:
        _log(f"ERROR: {exc}")
        print(f"mayo-memory hourly capture FAILED: {exc}")
        return 1
    finally:
        _release_lock(fd)


if __name__ == "__main__":
    raise SystemExit(main())
