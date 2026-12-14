"""Standalone CLI for mayo-council (no Hermes, no gateway).

Usage (from the plugin dir):
    python3 cli.py review --data DIR --text "..." --quote "..." \
        --url https://... --platform facebook --author "..." --date 2026-12-03
    python3 cli.py verdict --data DIR --id c-20261203-223000-ab12cd34
    python3 cli.py status --data DIR
    python3 cli.py verify --data DIR
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import council  # noqa: E402


def _out(obj) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="council")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("review", help="request a verdict on one claim")
    r.add_argument("--data", required=True)
    r.add_argument("--text", required=True)
    r.add_argument("--quote", default="")
    r.add_argument("--url", default="")
    r.add_argument("--platform", default="")
    r.add_argument("--author", default="")
    r.add_argument("--date", default="")
    r.add_argument("--source-ref", default="")
    r.add_argument("--quorum", type=int, default=2)
    r.add_argument("--no-verifier", action="store_true")
    r.add_argument("--no-ledger", action="store_true")
    r.add_argument("--allow-no-evidence", action="store_true")

    v = sub.add_parser("verdict", help="read one verdict from the ledger")
    v.add_argument("--data", required=True)
    v.add_argument("--id", required=True)

    s = sub.add_parser("status", help="status + ledger statistics")
    s.add_argument("--data", required=True)

    vf = sub.add_parser("verify", help="verify the ledger hash-chain")
    vf.add_argument("--data", required=True)

    a = sub.add_parser("amend", help="amend the fork on one verdict (for testing)")
    a.add_argument("--data", required=True)
    a.add_argument("--id", required=True)
    a.add_argument("--status", required=True, choices=["done", "failed", "skipped"])
    a.add_argument("--verdict", default="", choices=["", "APPROVE", "REVISE", "REJECT"])
    a.add_argument(
        "--roles",
        default="",
        help=(
            "JSON fork votes, e.g. "
            '\'{"pragmatist":{"vote":"approve","reasons":[]},...}\''
        ),
    )
    a.add_argument("--note", default="")

    args = ap.parse_args(argv)
    if args.cmd == "review":
        try:
            return _out(
                council.review(
                    data_dir=args.data,
                    text=args.text,
                    quote=args.quote,
                    url=args.url,
                    platform=args.platform,
                    author=args.author,
                    date_str=args.date,
                    source_ref=args.source_ref,
                    quorum=args.quorum,
                    verifier_on=not args.no_verifier,
                    ledger_on=not args.no_ledger,
                    require_evidence=not args.allow_no_evidence,
                )
            )
        except council.CouncilError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
    if args.cmd == "verdict":
        entry = council.find_verdict(args.data, args.id)
        if entry is None:
            print(
                json.dumps(
                    {"ok": False, "error": f"verdict not found: {args.id}"},
                    ensure_ascii=False,
                )
            )
            return 2
        return _out(
            {
                "ok": True,
                "verdict": entry["verdict_payload"],
                "seq": entry["seq"],
                "event_hash": entry["event_hash"],
            }
        )
    if args.cmd == "status":
        return _out(
            {
                "ok": True,
                "version": council.VERSION,
                "ledger": council.ledger_stats(args.data),
            }
        )
    if args.cmd == "verify":
        return _out(council.verify_ledger(args.data))
    if args.cmd == "amend":
        try:
            roles = json.loads(args.roles) if args.roles else None
            entry = council.amend_fork(
                args.data,
                args.id,
                fork_status=args.status,
                fork_verdict=args.verdict or None,
                fork_roles=roles,
                fork_outcome="cli",
                fork_note=args.note,
            )
            return _out({"ok": True, "entry": entry})
        except council.CouncilError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
