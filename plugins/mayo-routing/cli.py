"""mayo-curator CLI — used by cron (no agent) + operators via SSH.

Subcommands:
  mine       collect evidence -> queued candidates (no skill changes)
  variants   dry-run variants for one skill_update candidate
  list       show the review queue
  status     evidence summary + skill collection
  approve / reject   change candidate status (human review)
  apply      guarded apply (needs approved)
  rollback   undo one candidate's last apply
  validate   validate one SKILL.md (validation gate)
  expire     close stale pending candidates (explicit operator)

All paths use the Mayo profile; override HOME for staging
(``--home``). Stdlib only, no model calls.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

# Flat plugin modules in the plugin's own directory (the
# mayo-memory cli.py pattern): sys.path = plugin dir, top-level
# imports.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from curator import ApplyError, CuratorDB, sha256_text  # noqa: E402
import curator as core  # noqa: E402
import evidence as ev  # noqa: E402


def _paths(home: str | None) -> dict[str, Path]:
    return ev.default_paths(home)


def run_mine(paths: dict[str, Path]) -> tuple[int, int, dict[str, object]]:
    """One mining round. Returns (created, deduped, summary)."""
    data_dir = paths["data_dir"]
    data_dir.mkdir(parents=True, exist_ok=True)
    db = CuratorDB(data_dir / "curator.db")
    try:
        # 1. Ledger evidence -> evidence store (idempotent per run:
        #    delete, then refill from the ledger so nothing doubles).
        rows = ev.collect_ledger_rows(paths["ledger_db"])
        db.con.execute("DELETE FROM tool_evidence")
        for ts, sid, tool, dec in rows:
            db.con.execute(
                "INSERT INTO tool_evidence (ts, session_id, tool, decision) "
                "VALUES (?,?,?,?)",
                (ts, sid, tool, dec),
            )
        # 2. Session evidence (state.db read-only).
        try:
            sess = ev.collect_sessions(paths["state_db"])
        except ev.EvidenceError:
            sess = {
                "sessions": {},
                "user_prompts": [],
                "n_sessions": 0,
                "n_user_msgs": 0,
                "n_tool_msgs": 0,
            }
        db.con.execute("DELETE FROM session_evidence")
        for sid, s in sess["sessions"].items():
            db.record_session(
                sid, s["n_user"], s["n_tool"], s["first_ts"], s["last_ts"]
            )
        db.con.commit()
        # 3. Skill inventory + managed skill texts (for mining).
        skills = ev.inventory_skills(paths["skills_dir"])
        skill_texts = {}
        for s in skills:
            if s["provenance"] == "managed":
                text = ev.read_skill_text(paths["skills_dir"], s["name"])
                if text is not None:
                    skill_texts[s["name"]] = text
        # Plugin-bundled skills (mayo-executor) are observed too: text
        # is read from the plugin directory when present — no apply
        # there.
        plugin_skill = (
            paths["profile"]
            / "plugins"
            / "mayo-executor"
            / "skills"
            / "mayo-executor"
            / "SKILL.md"
        )
        if plugin_skill.is_file():
            skill_texts["mayo-executor"] = plugin_skill.read_text(
                encoding="utf-8", errors="replace"
            )
        # 4. Mining -> candidate upsert (dedupe inside the upsert).
        tool_rows = ev.collect_ledger(paths["ledger_db"])
        candidates = core.mine_candidates(tool_rows, sess["user_prompts"], skill_texts)
        created = deduped = 0
        for cand in candidates:
            target = cand["target"]
            target_hash = ""
            if target and target in skill_texts:
                target_hash = sha256_text(skill_texts[target])
            _cid, is_new = db.upsert_candidate(
                cand["kind"],
                target,
                cand["title"],
                cand["evidence_key"],
                cand["evidence_count"],
                cand["evidence_summary"],
                cand["payload"],
                provenance=cand["provenance"],
                needs_human_curation=cand["needs_human_curation"],
                target_hash=target_hash,
            )
            if is_new:
                created += 1
            else:
                deduped += 1
        summary = {
            "tool_calls_ledger": len(rows),
            "sessions": sess["n_sessions"],
            "user_msgs": sess["n_user_msgs"],
            "skills_managed": sorted(skill_texts),
            "candidates_mined": len(candidates),
            "evidence": db.evidence_summary(),
        }
        # Run trace — here (not only in main "mine") so the cron path
        # calling run_mine() directly is recorded too.
        log = data_dir / "cron.log"
        with log.open("a", encoding="utf-8") as fh:
            fh.write(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                + f" mine created={created} deduped={deduped} "
                f"sessions={summary['sessions']}\n"
            )
        return created, deduped, summary
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mayo-curator")
    ap.add_argument("--home", default=None, help="HOME override (staging)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("mine", help="collect evidence -> queued candidates")
    sub.add_parser("status", help="evidence summary + collection")
    p_list = sub.add_parser("list", help="show the review queue")
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--kind", default=None)
    p_list.add_argument("--format", default="text", choices=("text", "json"))
    p_var = sub.add_parser("variants", help="dry-run one candidate's variants")
    p_var.add_argument("candidate_id", type=int)
    p_var.add_argument("--format", default="text", choices=("text", "json"))
    p_appr = sub.add_parser("approve", help="approve a candidate (human review)")
    p_appr.add_argument("candidate_id", type=int)
    p_rej = sub.add_parser("reject", help="reject a candidate (human review)")
    p_rej.add_argument("candidate_id", type=int)
    p_app = sub.add_parser("apply", help="guarded apply (needs approved)")
    p_app.add_argument("candidate_id", type=int)
    p_app.add_argument("--variant", default=None)
    p_rb = sub.add_parser("rollback", help="undo the last apply")
    p_rb.add_argument("candidate_id", type=int)
    p_val = sub.add_parser("validate", help="validate one SKILL.md")
    p_val.add_argument(
        "skill", help="skill name in profile skills, e.g. mayo-session-search"
    )
    p_exp = sub.add_parser(
        "expire", help="close stale pending candidates (explicit operator)"
    )
    p_exp.add_argument(
        "--days",
        type=float,
        default=30.0,
        help="minimum age (days) before counting as stale",
    )
    sub.add_parser(
        "auto-review",
        help="close pending kind='ignore' candidates (the classifier "
        "decision was made at mining time; only kind ignore is "
        "auto-drained)",
    )

    args = ap.parse_args(argv)
    paths = _paths(args.home)

    if args.cmd == "mine":
        created, deduped, summary = run_mine(paths)
        print(
            f"mayo-curator mine: created={created} deduped={deduped} "
            f"tool_calls={summary['tool_calls_ledger']} "
            f"sessions={summary['sessions']} user_msgs={summary['user_msgs']} "
            f"candidates_mined={summary['candidates_mined']}"
        )
        return 0

    db = CuratorDB(paths["data_dir"] / "curator.db")
    try:
        if args.cmd == "status":
            print(
                json.dumps(
                    {
                        "plugin": "mayo-routing 0.1.1",
                        "evidence": db.evidence_summary(),
                        "skills": ev.inventory_skills(paths["skills_dir"]),
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0
        if args.cmd == "list":
            rows = db.list_candidates(status=args.status, kind=args.kind)
            if args.format == "json":
                print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
            else:
                if not rows:
                    print("queue empty")
                for r in rows:
                    print(
                        f"#{r['id']} [{r['kind']}] {r['status']} "
                        f"target={r['target'] or '-'} "
                        f"ev={r['evidence_count']} "
                        f"safety={r['score_safety']} quality={r['score_quality']} "
                        f"age={r.get('age_days', '?')}d "
                        f"human={bool(r['needs_human_curation'])} :: {r['title']}"
                    )
            return 0
        if args.cmd == "variants":
            cand = db.get_candidate(args.candidate_id)
            if cand is None:
                print(f"candidate {args.candidate_id} not found", file=sys.stderr)
                return 2
            if cand["kind"] != "skill_update":
                print(f"kind={cand['kind']!r} has no skill variants", file=sys.stderr)
                return 2
            text = ev.read_skill_text(paths["skills_dir"], cand["target"])
            if text is None:
                print(f"SKILL.md {cand['target']} not found", file=sys.stderr)
                return 2
            vs = core.generate_variants(text, cand)
            if args.format == "json":
                print(
                    json.dumps(
                        [
                            {
                                k: v[k]
                                for k in (
                                    "variant_id",
                                    "score_safety",
                                    "score_quality",
                                    "safety_fail",
                                    "disqualified",
                                    "winner",
                                )
                            }
                            for v in vs
                        ],
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                for v in vs:
                    print(
                        f"{v['variant_id']}: safety={v['score_safety']} "
                        f"quality={v['score_quality']} "
                        f"disqualified={v['disqualified']} winner={v['winner']} "
                        f"fail={v['safety_fail']}"
                    )
            return 0
        if args.cmd in ("approve", "reject"):
            ok = db.set_status(
                args.candidate_id, "approved" if args.cmd == "approve" else "rejected"
            )
            if not ok:
                print(f"candidate {args.candidate_id} not found", file=sys.stderr)
                return 2
            print(f"candidate {args.candidate_id} -> {args.cmd}d")
            return 0
        if args.cmd == "apply":
            try:
                out = core.guarded_apply(
                    db,
                    args.candidate_id,
                    paths["skills_dir"],
                    paths["data_dir"] / "backups",
                    variant_id=args.variant,
                )
            except ApplyError as exc:
                print(f"apply REFUSED: {exc}", file=sys.stderr)
                return 3
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "rollback":
            try:
                out = core.rollback_apply(db, args.candidate_id)
            except ApplyError as exc:
                print(f"rollback REFUSED: {exc}", file=sys.stderr)
                return 3
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "validate":
            text = ev.read_skill_text(paths["skills_dir"], args.skill)
            if text is None:
                print(f"SKILL.md {args.skill} not found", file=sys.stderr)
                return 2
            ok, errs = core.validate_skill_text(text)
            print(
                json.dumps(
                    {"skill": args.skill, "ok": ok, "errors": errs},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if ok else 4
        if args.cmd == "expire":
            expired = db.expire_stale(days=args.days)
            print(
                json.dumps(
                    {"expired": expired, "days": args.days},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.cmd == "auto-review":
            closed = db.auto_reject_ignore()
            print(
                json.dumps(
                    {"auto_rejected_ignore": closed}, ensure_ascii=False, indent=2
                )
            )
            return 0
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
