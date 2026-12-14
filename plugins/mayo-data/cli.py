"""mayo-data CLI for manual testing over SSH, merging three CLIs.

Subcommands keep their original names, except the profile ones, which
carry a prefix because `status` and `store` collide with mining:
  corpus : stats | claims | backfill | import-batch | import-jsonl | check
           (needs --db; without it, exit 2, fail-loud, no fallback)
  mining : collect | synthesize | store | recall | status
           (needs --vault; --db is optional and kept only for caller
           compatibility, no longer used for writing; the corpus DB
           comes from --corpus-db, MAYO_CORPUS_DB, or plugin storage)
  profile: profile-plan | profile-next | profile-status | profile-split
           | profile-store (offline, no host or browser needed)

Usage (from the plugin dir, or with PYTHONPATH pointing at it):
    python3 cli.py --db /tmp/c.db stats
    python3 cli.py --vault ~/vault/mayo --db <mayo-memory.db> \\
        collect --platform x --action read --items @items.json
    python3 cli.py profile-plan --username example_user --start 2021-01 \\
        --end 2026-12 --manifest /tmp/job.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import corpus  # noqa: E402
import profile_scrape as ps  # noqa: E402
from corpus import CorpusError  # noqa: E402
from corpus_store import R41SchemaStore  # noqa: E402
from mining import collect, synthesize, store, recall, status, MiningError  # noqa: E402


def _fail(msg: str) -> int:
    print(f"mayo-data: {msg}", file=sys.stderr)
    return 2


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="mayo-data")
    p.add_argument(
        "--db",
        default="",
        help="corpus DB (corpus cmds, REQUIRED) / legacy mayo-memory "
        "DB (mining cmds, optional — no longer used for writing)",
    )
    p.add_argument(
        "--vault",
        default="",
        help="Mayo vault (mining cmds, REQUIRED; corpus import-batch "
        "uses its own subcommand --vault when given)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # ---- corpus ----
    b = sub.add_parser("import-batch")
    b.add_argument("--batch-id", required=True)
    b.add_argument(
        "--vault",
        default="",
        help="Mayo vault (default: $MAYO_VAULT or ~/vault/mayo)",
    )
    j = sub.add_parser("import-jsonl")
    j.add_argument("--platform", required=True)
    j.add_argument("--provenance", required=True)
    j.add_argument("--file", required=True)
    j.add_argument("--batch-id", default="")
    j.add_argument("--source-sha256", default="")
    sub.add_parser("stats")
    sub.add_parser(
        "claims",
        help="mining_claims table counts (total, per platform, per "
        "memory_status, group/author attribution coverage)",
    )
    sub.add_parser(
        "backfill",
        help="backfill mining-claim group_name/author_name from "
        "evidence markers '[grup: ...]' / '[oleh: ...]' "
        "(idempotent, no marker -> empty, never overwrites)",
    )
    c = sub.add_parser("check")
    c.add_argument(
        "--query", required=True, help="one FTS5 query (evidence tool, not search)"
    )

    # ---- mining ----
    mc = sub.add_parser("collect")
    mc.add_argument("--platform", required=True)
    mc.add_argument("--action", default="read")
    mc.add_argument("--audience", default="")
    mc.add_argument("--topic", default="")
    mc.add_argument(
        "--require-dom-provenance",
        action="store_true",
        help="only accept items stamped provenance 'live-dom' "
        "(browser_safe_collect); anything else fails the call",
    )
    mc.add_argument(
        "--items",
        required=True,
        help="JSON list of {url,title,text} (or @file.json); "
        "optional per item: author_name, author_handle, "
        "group_name, group_slug, created_at, provenance",
    )
    ms = sub.add_parser("synthesize")
    ms.add_argument("batch_id")
    mt = sub.add_parser("store")
    mt.add_argument("batch_id")
    mt.add_argument(
        "--verdicts",
        default="",
        help='JSON map draft number -> council verdict_id, e.g. \'{"1": "c-..."}\'',
    )
    mt.add_argument(
        "--no-council-gate",
        action="store_true",
        help="Disable the council gate (only when the council is off)",
    )
    mt.add_argument(
        "--council-data",
        default="",
        help=(
            "Council data dir (ledger) — default: env MAYO_COUNCIL_DATA "
            "/ sibling plugins/mayo-council/data"
        ),
    )
    mt.add_argument(
        "--corpus-db",
        default="",
        help=(
            "Corpus SQLite DB (new mining claims go to the corpus, "
            "not the vault) — default: env MAYO_CORPUS_DB / "
            "plugin_storage mayo-corpus/corpus.db"
        ),
    )
    mt.add_argument(
        "--destination",
        default="corpus",
        choices=["corpus", "vault"],
        help=(
            "Store destination (default corpus). 'vault' is REFUSED "
            "fail-loud (the vault path is disabled)."
        ),
    )
    mr = sub.add_parser("recall")
    mr.add_argument("query")
    mr.add_argument("--limit", type=int, default=10)
    mr.add_argument(
        "--corpus-db",
        default="",
        help="Corpus SQLite DB (recall reads mining_claims) — "
        "default: env MAYO_CORPUS_DB / plugin_storage "
        "mayo-corpus/corpus.db",
    )
    mst = sub.add_parser("status")
    mst.add_argument(
        "--corpus-db",
        default="",
        help="Corpus SQLite DB (status reports corpus counts) — "
        "default: env MAYO_CORPUS_DB / plugin_storage "
        "mayo-corpus/corpus.db",
    )

    # ---- profile-scrape (profile- prefix: status/store collide) ----
    pp = sub.add_parser("profile-plan", help="create a new job manifest")
    pp.add_argument("--username", required=True)
    pp.add_argument("--start", required=True, help="start YYYY-MM")
    pp.add_argument("--end", required=True, help="end YYYY-MM")
    pp.add_argument("--manifest", required=True)
    ps_ = sub.add_parser("profile-status", help="job summary + next slice")
    ps_.add_argument("--manifest", required=True)
    pn = sub.add_parser("profile-next", help="next slice + search URL")
    pn.add_argument("--manifest", required=True)
    psp = sub.add_parser("profile-split", help="split a month slice into 2 halves")
    psp.add_argument("--manifest", required=True)
    psp.add_argument("--slice", required=True)
    pst = sub.add_parser("profile-store", help="store captured tweets to the v2 corpus")
    pst.add_argument("--manifest", required=True)
    pst.add_argument("--slice", required=True)
    pst.add_argument("--tweets", required=True, help="raw tweets JSONL")
    pst.add_argument("--db", required=True, help="corpus SQLite DB path")

    args = p.parse_args(argv)

    corpus_cmds = {
        "stats",
        "claims",
        "backfill",
        "import-batch",
        "import-jsonl",
        "check",
    }
    mining_cmds = {"collect", "synthesize", "store", "recall", "status"}
    if args.cmd in corpus_cmds and not args.db:
        p.error("--db is required for corpus subcommands (no silent fallback)")
    if args.cmd in mining_cmds and not args.vault:
        p.error("--vault is required for mining subcommands (no silent fallback)")

    try:
        if args.cmd in corpus_cmds:
            return _run_corpus(args)
        if args.cmd in mining_cmds:
            return _run_mining(args)
        return _run_profile(args)
    except CorpusError as exc:
        return _fail(str(exc))
    except MiningError as exc:
        return _fail(str(exc))


def _run_corpus(args) -> int:
    try:
        conn = corpus.connect(args.db)
    except Exception as exc:  # fail loud, exit 2
        return _fail(f"cannot open DB {args.db}: {exc}")
    try:
        if args.cmd == "stats":
            print(json.dumps(corpus.stats(conn), ensure_ascii=False, indent=2))
        elif args.cmd == "claims":
            print(json.dumps(corpus.claims_stats(conn), ensure_ascii=False, indent=2))
        elif args.cmd == "backfill":
            print(
                json.dumps(
                    corpus.backfill_claim_attribution(conn),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.cmd == "import-batch":
            vault = Path(
                args.vault or os.environ.get("MAYO_VAULT", "~/vault/mayo")
            ).expanduser()
            path = (
                vault / "mining" / "raw" / args.batch_id[:10] / f"{args.batch_id}.json"
            )
            out = corpus.import_batch_file(conn, path, batch_id=args.batch_id)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "import-jsonl":
            out = corpus.import_jsonl(
                conn,
                args.file,
                args.platform,
                args.provenance,
                batch_id=args.batch_id,
                source_sha256=args.source_sha256,
            )
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "check":
            out = corpus.fts_check(conn, args.query)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


def _run_mining(args) -> int:
    vault = Path(args.vault).expanduser()
    db = Path(args.db).expanduser() if args.db else None
    if args.cmd == "collect":
        raw = args.items[1:] if args.items.startswith("@") else args.items
        items = json.loads(
            Path(raw).read_text(encoding="utf-8") if args.items.startswith("@") else raw
        )
        out = collect(
            vault,
            args.platform,
            args.action,
            items,
            topic=args.topic,
            audience=args.audience,
            require_dom_provenance=args.require_dom_provenance
            if args.require_dom_provenance
            else None,
        )
    elif args.cmd == "synthesize":
        out = synthesize(vault, args.batch_id)
    elif args.cmd == "store":
        out = store(
            vault,
            args.batch_id,
            db_path=db,
            verdicts=args.verdicts or None,
            council_gate=not args.no_council_gate,
            council_data_dir=Path(args.council_data).expanduser()
            if args.council_data
            else None,
            destination=args.destination,
            corpus_db_path=Path(args.corpus_db).expanduser()
            if args.corpus_db
            else None,
        )
    elif args.cmd == "recall":
        out = recall(
            vault,
            args.query,
            db_path=db,
            limit=args.limit,
            corpus_db_path=Path(args.corpus_db).expanduser()
            if args.corpus_db
            else None,
        )
    else:  # status
        out = status(
            vault,
            corpus_db_path=Path(args.corpus_db).expanduser()
            if args.corpus_db
            else None,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


def _run_profile(args) -> int:
    if args.cmd == "profile-plan":
        manifest = ps.plan_job(args.username, args.start, args.end)
        ps.save_manifest(manifest, args.manifest)
        print(
            json.dumps(
                {
                    "ok": True,
                    "job_id": manifest["job_id"],
                    "slices": len(manifest["slices"]),
                    "first_slice": manifest["slices"][0]["slice_id"],
                    "last_slice": manifest["slices"][-1]["slice_id"],
                    "manifest": args.manifest,
                },
                indent=2,
            )
        )
        return 0
    manifest = ps.load_manifest(args.manifest)
    if args.cmd == "profile-status":
        print(json.dumps(ps.status_report(manifest), indent=2))
        return 0
    if args.cmd == "profile-next":
        nxt = ps.next_slice(manifest)
        if nxt is None:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "next_slice": None,
                        "note": "all slices done / capped",
                    },
                    indent=2,
                )
            )
            return 0
        print(
            json.dumps(
                {
                    "ok": True,
                    "slice_id": nxt["slice_id"],
                    "since": nxt["since"],
                    "until": nxt["until"],
                    "status": nxt["status"],
                    "search_url": ps.search_url(
                        manifest["username"], nxt["since"], nxt["until"]
                    ),
                },
                indent=2,
            )
        )
        return 0
    if args.cmd == "profile-split":
        rec = next((s for s in manifest["slices"] if s["slice_id"] == args.slice), None)
        if rec is None:
            print(f"no such slice: {args.slice}", file=sys.stderr)
            return 2
        halves = ps.split_slice(rec)
        idx = manifest["slices"].index(rec)
        manifest["slices"][idx : idx + 1] = halves
        ps.save_manifest(manifest, args.manifest)
        print(
            json.dumps(
                {
                    "ok": True,
                    "replaced": args.slice,
                    "halves": [h["slice_id"] for h in halves],
                    "bounds": [(h["since"], h["until"]) for h in halves],
                },
                indent=2,
            )
        )
        return 0
    # profile-store
    raw: list[dict] = []
    for line in Path(args.tweets).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            raw.append(json.loads(line))
    with R41SchemaStore(args.db) as store_obj:
        result = ps.store_slice(manifest, args.slice, raw, store_obj)
    ps.save_manifest(manifest, args.manifest)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
