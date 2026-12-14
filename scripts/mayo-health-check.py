#!/usr/bin/env python3
"""mayo-health-check.py — scheduled, read-only health check (Batch D).

Why: silent failures were only found by manual probing (a stale
browser lock for 12.9 h, a crashed curator cron, a stale council
fork_pending, an audit verify that is permanently red because of one
historic break). This script is the alarm that was missing. It only
READS state; it never fixes, deletes, grants, or messages anyone by
itself.

Checks (each fail-soft: one broken source reports "unknown", the rest
still run):

- plugins: versions of the mayo-* plugins installed in the profile
  (the registry surface: which code is actually serving).
- cron: Hermes cron jobs whose last run failed or whose next run is
  overdue, plus a stale cron ticker heartbeat.
- tasks: open executor tasks untouched for more than --stale-days,
  blocked tasks, and grant requests still pending after --grant-days.
- council: verdicts whose latest ledger entry is still
  fork_status=pending past --fork-hours, plus fork done/failed/
  skipped counts (value measurement, not just alarm).
- audit: memory hash-chain breaks, split into KNOWN historic breaks
  (operator-annotated, e.g. --known-audit-breaks 12428 — reported as
  a warning with the annotation, never a permanent critical alarm)
  and NEW breaks (critical). Observe audit event count + anchor age.
- browser_lock: lock files named by --browser-lock / MAYO_BROWSER_LOCK
  (the ambient-browser MCP owns the real lock; point this at its lock
  file) older than --lock-minutes. Not configured = "unknown", stated
  plainly, never silently ok.
- state_files: zero-byte .db files in plugin-data (confusing debris).
- usage_cost: token usage from state.db session_model_usage with
  cost_status counts — cost is reported as UNKNOWN when the provider
  does not report it, never as 0. Optional warning caps via
  --warn-input-tokens / MAYO_WARN_INPUT_TOKENS (warning only, never a
  hard stop).

Exit codes: 0 = ok, 1 = warning (or unknown), 2 = critical.
--json prints the full report as JSON. Notification: this script
sends nothing. With --notify-cmd CMD (explicit operator choice) the
one-line summary is piped to CMD's stdin when status != ok; the
default cron install uses --deliver local, so the report lands in
cron output only. --dry-run is accepted for symmetry and is the
default behaviour (there is no non-dry-run write path at all).

Profile resolution: --profile-dir > MAYO_PROFILE_DIR >
~/.hermes/profiles/$MAYO_PROFILE (default profile name "mayo").

Run it from Hermes cron (--no-agent, local delivery):

    hermes -p mayo cron create "*/30 * * * *" --name mayo-health-check \\
      --script mayo-health-check.py --no-agent --deliver local

(copy this file into the profile's scripts/ directory first, like the
other cron entry points).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

OK, WARN, CRITICAL, UNKNOWN = "ok", "warn", "critical", "unknown"
_RANK = {OK: 0, UNKNOWN: 1, WARN: 1, CRITICAL: 2}


def _check(name: str, status: str, detail: str, **data: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail, **data}


def _ro_db(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def check_plugins(profile: Path) -> dict[str, Any]:
    plugins_dir = profile / "plugins"
    if not plugins_dir.is_dir():
        return _check("plugins", UNKNOWN, f"no plugins dir at {plugins_dir}")
    versions: dict[str, str] = {}
    for pdir in sorted(plugins_dir.glob("mayo-*")):
        text = ""
        with contextlib.suppress(OSError):
            text = (pdir / "plugin.yaml").read_text(encoding="utf-8")[:4000]
        m = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", text, re.MULTILINE)
        versions[pdir.name] = m.group(1) if m else "unknown"
    if not versions:
        return _check("plugins", WARN, "no mayo-* plugins installed in profile")
    unknown = [n for n, v in versions.items() if v == "unknown"]
    status = WARN if unknown else OK
    detail = ", ".join(f"{n} {v}" for n, v in versions.items())
    if unknown:
        detail += f" (unreadable version: {', '.join(unknown)})"
    return _check("plugins", status, detail, versions=versions)


def check_cron(profile: Path, now: float, overdue_grace_s: float) -> dict[str, Any]:
    jobs_file = profile / "cron" / "jobs.json"
    if not jobs_file.is_file():
        return _check("cron", UNKNOWN, f"no cron jobs file at {jobs_file}")
    try:
        data = json.loads(jobs_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _check("cron", CRITICAL, f"cron jobs file unreadable: {exc}")
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    problems: list[str] = []
    for job in jobs:
        if not isinstance(job, dict) or not job.get("enabled", True):
            continue
        name = str(job.get("name") or job.get("id") or "?")
        last_status = str(job.get("last_status") or "")
        if last_status and last_status != "ok":
            problems.append(f"{name}: last run status={last_status}")
        next_run = _parse_ts(job.get("next_run_at") or job.get("next_run"))
        if next_run is not None and now - next_run > overdue_grace_s:
            problems.append(
                f"{name}: next run overdue by {(now - next_run) / 3600:.1f} h"
            )
    heartbeat = profile / "cron" / "ticker_heartbeat"
    if heartbeat.is_file():
        age = now - heartbeat.stat().st_mtime
        if age > 3600:
            problems.append(f"cron ticker heartbeat stale ({age / 3600:.1f} h)")
    if problems:
        return _check("cron", WARN, "; ".join(problems), jobs=len(jobs))
    return _check(
        "cron", OK, f"{len(jobs)} jobs, last runs ok, none overdue", jobs=len(jobs)
    )


def check_tasks(
    profile: Path, now: float, stale_days: float, grant_days: float
) -> dict[str, Any]:
    db = profile / "plugin-data" / "mayo-executor" / "mayo-executor.db"
    if not db.is_file():
        return _check("tasks", UNKNOWN, f"no executor DB at {db}")
    try:
        conn = _ro_db(db)
        try:
            open_total = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN"
                " ('active','paused','blocked')"
            ).fetchone()[0]
            stale = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN"
                " ('active','paused','blocked') AND updated_at < ?",
                (now - stale_days * 86400,),
            ).fetchone()[0]
            blocked = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='blocked'"
            ).fetchone()[0]
            pending, oldest = conn.execute(
                "SELECT COUNT(*), MIN(created_at) FROM grant_requests"
                " WHERE status='pending'"
            ).fetchone()
            done = dict(
                conn.execute(
                    "SELECT COALESCE(terminal_state,''), COUNT(*) FROM tasks"
                    " WHERE status='done' GROUP BY 1"
                ).fetchall()
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _check("tasks", CRITICAL, f"executor DB unreadable: {exc}")
    problems: list[str] = []
    if stale:
        problems.append(f"{stale} open tasks untouched > {stale_days:g} d")
    if blocked:
        problems.append(f"{blocked} blocked tasks")
    grant_age_d = (now - oldest) / 86400 if oldest else 0.0
    if pending and grant_age_d > grant_days:
        problems.append(
            f"{pending} grant requests pending, oldest {grant_age_d:.1f} d"
            " (human grant needed or let them expire)"
        )
    detail = (
        f"open={open_total} stale={stale} blocked={blocked}"
        f" grant_pending={pending} (oldest {grant_age_d:.1f} d);"
        f" done_verified={done.get('verified_completion', 0)}"
        f" done_reconciled={done.get('reconciled_completion', 0)}"
        " (reconciled = closed WITHOUT independent verification)"
    )
    if problems:
        detail += " — " + "; ".join(problems)
    return _check(
        "tasks",
        WARN if problems else OK,
        detail,
        open=open_total,
        stale=stale,
        blocked=blocked,
        grant_pending=pending,
        grant_oldest_days=round(grant_age_d, 1),
        done_verified=done.get("verified_completion", 0),
        done_reconciled=done.get("reconciled_completion", 0),
    )


def _council_ledger_path(profile: Path) -> Path | None:
    for cand in (
        profile / "plugin-data" / "mayo-council" / "council_ledger.jsonl",
        profile / "plugins" / "mayo-council" / "data" / "council_ledger.jsonl",
    ):
        if cand.is_file():
            return cand
    return None


def check_council(profile: Path, now: float, fork_hours: float) -> dict[str, Any]:
    path = _council_ledger_path(profile)
    if path is None:
        return _check("council", UNKNOWN, "no council ledger found")
    try:
        entries = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, ValueError) as exc:
        return _check("council", CRITICAL, f"council ledger unreadable: {exc}")
    latest: dict[str, dict] = {}
    for entry in entries:
        latest[str(entry.get("id"))] = entry
    counts = {"done": 0, "failed": 0, "skipped": 0, "pending": 0}
    stale_pending = 0
    for entry in latest.values():
        payload = entry.get("verdict_payload") or {}
        status = str(payload.get("fork_status") or "")
        if status in counts:
            counts[status] += 1
        if status == "pending":
            ts = _parse_ts(payload.get("ts_wib") or entry.get("ts_wib"))
            if ts is not None and now - ts > fork_hours * 3600:
                stale_pending += 1
    detail = (
        f"entries={len(entries)} verdicts={len(latest)}"
        f" fork done={counts['done']} failed={counts['failed']}"
        f" skipped={counts['skipped']} pending={counts['pending']}"
        " (no token/cost fields in ledger: council cost is unknown)"
    )
    if stale_pending:
        return _check(
            "council",
            WARN,
            detail + f" — {stale_pending} fork_pending stale"
            f" > {fork_hours:g} h (reconcile runs on next council use;"
            " deterministic verdict governs meanwhile)",
            **counts,
            stale_pending=stale_pending,
        )
    return _check("council", OK, detail, **counts, stale_pending=0)


def check_audit(profile: Path, now: float, known_breaks: set[int]) -> dict[str, Any]:
    problems: list[str] = []
    status = OK
    data: dict[str, Any] = {}
    mem_db = profile / "plugin-data" / "mayo-memory" / "mayo-memory.db"
    if mem_db.is_file() and mem_db.stat().st_size > 0:
        try:
            conn = _ro_db(mem_db)
            try:
                rows = conn.execute(
                    "SELECT seq, prev_hash, hash FROM audit ORDER BY seq"
                ).fetchall()
            finally:
                conn.close()
            prev = "GENESIS"
            breaks: list[int] = []
            for seq, prev_hash, row_hash in rows:
                if prev_hash != prev:
                    breaks.append(int(seq))
                prev = row_hash
            new_breaks = [b for b in breaks if b not in known_breaks]
            known = [b for b in breaks if b in known_breaks]
            data.update(
                memory_audit_entries=len(rows),
                breaks=breaks,
                known_historic_breaks=known,
                new_breaks=new_breaks,
            )
            if new_breaks:
                status = CRITICAL
                problems.append(
                    f"memory audit NEW chain break(s) at seq {new_breaks}"
                    " — investigate before trusting recall"
                )
            elif known:
                status = WARN
                problems.append(
                    f"memory audit known historic break(s) at seq {known}"
                    " (annotated by operator; history not rewritten;"
                    " verify ok=false forever is expected, not a new alarm)"
                )
        except sqlite3.Error as exc:
            status = CRITICAL
            problems.append(f"memory audit unreadable: {exc}")
    else:
        status = UNKNOWN
        problems.append("no mayo-memory DB found")
    obs_db = profile / "plugin-data" / "mayo-observe" / "mayo-observe-audit.db"
    if obs_db.is_file() and obs_db.stat().st_size > 0:
        try:
            conn = _ro_db(obs_db)
            try:
                events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                auto = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='auto_approve'"
                ).fetchone()[0]
            finally:
                conn.close()
            data.update(observe_audit_events=events, auto_approve_events=auto)
            anchors = (
                sorted((obs_db.parent / "anchors").glob("anchor-*.json"))
                if (obs_db.parent / "anchors").is_dir()
                else []
            )
            if anchors:
                age_d = (now - anchors[-1].stat().st_mtime) / 86400
                data["anchor_age_days"] = round(age_d, 1)
                if age_d > 2:
                    if _RANK[status] < _RANK[WARN]:
                        status = WARN
                    problems.append(f"latest audit anchor is {age_d:.1f} d old")
            else:
                if _RANK[status] < _RANK[WARN]:
                    status = WARN
                problems.append("no audit anchor found")
        except sqlite3.Error as exc:
            status = CRITICAL
            problems.append(f"observe audit unreadable: {exc}")
    detail = "; ".join(problems) if problems else "audit chains intact"
    return _check("audit", status, detail, **data)


def check_browser_lock(
    lock_paths: list[Path], now: float, lock_minutes: float
) -> dict[str, Any]:
    if not lock_paths:
        return _check(
            "browser_lock",
            UNKNOWN,
            "not configured: pass --browser-lock PATH or set"
            " MAYO_BROWSER_LOCK to the ambient-browser MCP lock file"
            " (the lock lives in that server, not in this repo)",
        )
    problems = []
    for path in lock_paths:
        if not path.exists():
            continue
        age_min = (now - path.stat().st_mtime) / 60
        if age_min > lock_minutes:
            problems.append(f"{path} held {age_min:.0f} min")
    if problems:
        return _check(
            "browser_lock",
            WARN,
            "stale browser lock: "
            + "; ".join(problems)
            + " — check the MCP server holder before deleting anything",
        )
    return _check("browser_lock", OK, "no stale browser lock")


def check_state_files(profile: Path) -> dict[str, Any]:
    plugin_data = profile / "plugin-data"
    if not plugin_data.is_dir():
        return _check("state_files", UNKNOWN, "no plugin-data dir")
    zero = [
        str(p.relative_to(profile))
        for p in sorted(plugin_data.rglob("*.db"))
        if p.is_file() and p.stat().st_size == 0
    ]
    if zero:
        return _check(
            "state_files",
            WARN,
            f"{len(zero)} zero-byte .db debris file(s): {', '.join(zero)}"
            " (not real databases; move aside after backup)",
            zero_byte_dbs=zero,
        )
    return _check("state_files", OK, "no zero-byte .db debris")


def check_usage_cost(profile: Path, warn_input_tokens: int) -> dict[str, Any]:
    db = profile / "state.db"
    if not db.is_file():
        return _check("usage_cost", UNKNOWN, "no state.db found")
    try:
        conn = _ro_db(db)
        try:
            rows = conn.execute(
                "SELECT COALESCE(cost_status,'null'), COUNT(*),"
                " COALESCE(SUM(input_tokens),0),"
                " COALESCE(SUM(output_tokens),0),"
                " COALESCE(SUM(estimated_cost_usd),0)"
                " FROM session_model_usage GROUP BY 1"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _check("usage_cost", UNKNOWN, f"usage table unreadable: {exc}")
    total_in = sum(r[2] for r in rows)
    total_out = sum(r[3] for r in rows)
    by_status = {r[0]: r[1] for r in rows}
    unknown_rows = by_status.get("unknown", 0) + by_status.get("null", 0)
    total_rows = sum(by_status.values())
    detail = (
        f"input_tokens={total_in} output_tokens={total_out}"
        f" usage_rows={total_rows} cost_unknown_rows={unknown_rows}"
        " (provider does not report cost: treat spend as UNKNOWN,"
        " never as 0)"
    )
    status = OK
    if warn_input_tokens and total_in > warn_input_tokens:
        status = WARN
        detail += (
            f" — input tokens above warning cap {warn_input_tokens}"
            " (warning only, not a hard stop)"
        )
    return _check(
        "usage_cost",
        status,
        detail,
        input_tokens=total_in,
        output_tokens=total_out,
        cost_status_rows=by_status,
        cost_unknown_rows=unknown_rows,
    )


def run_checks(
    profile: Path, args: argparse.Namespace, now: float | None = None
) -> dict[str, Any]:
    now = time.time() if now is None else now
    known = {
        int(x)
        for x in re.split(r"[,\s]+", args.known_audit_breaks or "")
        if x.strip().isdigit()
    }
    lock_paths = [Path(p).expanduser() for p in (args.browser_lock or [])]
    env_lock = os.environ.get("MAYO_BROWSER_LOCK", "")
    if env_lock:
        lock_paths += [Path(p).expanduser() for p in env_lock.split(":") if p]
    checks = [
        check_plugins(profile),
        check_cron(profile, now, args.cron_overdue_hours * 3600),
        check_tasks(profile, now, args.stale_days, args.grant_days),
        check_council(profile, now, args.fork_hours),
        check_audit(profile, now, known),
        check_browser_lock(lock_paths, now, args.lock_minutes),
        check_state_files(profile),
        check_usage_cost(profile, args.warn_input_tokens),
    ]
    worst = max(checks, key=lambda c: _RANK[c["status"]])["status"]
    overall = (
        CRITICAL if worst == CRITICAL else (WARN if worst in (WARN, UNKNOWN) else OK)
    )
    return {
        "profile": str(profile),
        "checked_at": datetime.fromtimestamp(now).astimezone().isoformat(),
        "overall": overall,
        "checks": checks,
    }


def summary_line(report: dict[str, Any]) -> str:
    bad = [c for c in report["checks"] if c["status"] != OK]
    if not bad:
        return f"mayo-health-check: OK ({len(report['checks'])} checks)"
    parts = "; ".join(f"{c['name']}={c['status']}: {c['detail']}" for c in bad)
    return f"mayo-health-check: {report['overall'].upper()} — {parts}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile-dir", default=os.environ.get("MAYO_PROFILE_DIR"))
    parser.add_argument("--profile", default=os.environ.get("MAYO_PROFILE", "mayo"))
    parser.add_argument("--stale-days", type=float, default=7.0)
    parser.add_argument("--grant-days", type=float, default=3.0)
    parser.add_argument("--fork-hours", type=float, default=1.0)
    parser.add_argument("--lock-minutes", type=float, default=30.0)
    parser.add_argument("--cron-overdue-hours", type=float, default=2.0)
    parser.add_argument(
        "--known-audit-breaks", default=os.environ.get("MAYO_KNOWN_AUDIT_BREAKS", "")
    )
    parser.add_argument("--browser-lock", action="append", default=[])
    parser.add_argument(
        "--warn-input-tokens",
        type=int,
        default=int(os.environ.get("MAYO_WARN_INPUT_TOKENS", "0")),
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--exit-zero-on-warn",
        action="store_true",
        help="exit 0 on WARN (critical still 2); for cron runners"
        " that treat nonzero as a crashed job",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="default behaviour; accepted for symmetry",
    )
    parser.add_argument(
        "--notify-cmd",
        default="",
        help="explicit operator command; summary is piped"
        " to its stdin when status != ok. Never set by"
        " default, so tests/cron send nothing.",
    )
    args = parser.parse_args(argv)
    if args.profile_dir:
        profile = Path(args.profile_dir).expanduser()
    else:
        profile = Path.home() / ".hermes" / "profiles" / args.profile
    # Operator config for cron runs (Hermes cron cannot pass script
    # args): <profile>/health-check.json with optional keys
    # known_audit_breaks [seq,...], browser_lock path|[paths],
    # warn_input_tokens int. CLI/env values win over the file.
    cfg_path = profile / "health-check.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text())
        except (OSError, ValueError):
            cfg = {}
        if not args.known_audit_breaks and cfg.get("known_audit_breaks"):
            args.known_audit_breaks = ",".join(
                str(x) for x in cfg["known_audit_breaks"]
            )
        if not args.browser_lock and cfg.get("browser_lock"):
            lock = cfg["browser_lock"]
            args.browser_lock = [lock] if isinstance(lock, str) else list(lock)
        if not args.warn_input_tokens and cfg.get("warn_input_tokens"):
            args.warn_input_tokens = int(cfg["warn_input_tokens"])
        # Hermes cron marks any nonzero exit as a failed job; a
        # standing WARN (stale tasks, historic break) must not read
        # as a crash every run. Critical still exits 2.
        if cfg.get("exit_zero_on_warn"):
            args.exit_zero_on_warn = True
    report = run_checks(profile, args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(summary_line(report))
        for check in report["checks"]:
            print(f"[{check['status']}] {check['name']}: {check['detail']}")
    if args.notify_cmd and report["overall"] != OK and not args.dry_run:
        subprocess.run(
            args.notify_cmd,
            shell=True,
            input=summary_line(report),
            text=True,
            timeout=30,
            check=False,
        )
    if args.exit_zero_on_warn and report["overall"] == WARN:
        return 0
    return {OK: 0, WARN: 1, CRITICAL: 2}[report["overall"]]


if __name__ == "__main__":
    sys.exit(main())
