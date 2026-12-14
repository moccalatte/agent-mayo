#!/usr/bin/env python3
"""M3 — Periodic turn-vs-guard-log reconciliation for claims.

An audit safety net OUTSIDE the hook path.
Closes two holes M2 does not close:
  (a) two turns with EXACTLY identical answer text — M2 layer 3
      (resp-hash in the log) holds back the 2nd turn once the 1st
      was judged; M3 judges per msg_id, so each turn counts alone;
  (b) `on_session_end` itself does not fire — M2 never runs; M3
      depends on no hook event, only state.db + the guard log.

How it works (read-only toward Hermes data):
  1. Take candidates = final assistant messages from state.db
     (mode=ro): role=assistant, non-empty content, NO tool_calls,
     inside the [since, until] window. (A message with tool_calls
     is a mid-turn step, not a final answer — post_llm_call only
     fires for the final answer.)
     v1.2: each session is split into SEGMENTS by REAL user
     messages; harness-injection user rows (prefixes
     [CONTEXT COMPACTION, [mayo-executor], "You've reached the
     maximum number of tool-calling iterations") do NOT break a
     segment, and neither does a user message that is a compaction
     copy (backdated stamp + content identical to an earlier user
     message).
     Default: a user message = a segment boundary (fail-safe: a
     cut segment -> intermediate text may be recorded as a miss
     (noise), NOT a hidden gap). Each candidate records its
     segment; only a segment's LAST text is "final".
  2. Match each candidate to the guard log (v1.2: per LOG LINE, not
     per candidate — each line picks its best candidate: nearest
     stamp, then turn-final, then smallest msg_id): one `checked`
     OR `catchup checked` line in the same session, same resp-hash,
     log timestamp within [msg_ts-600, msg_ts+300]. The resp-hash
     is tried BOTH ways (see strip_memory_footer): hash of the full
     content (what guard v3.3 records today — post_llm_call fires
     AFTER the footer transform, so the log hash ALREADY contains
     the footer) OR hash of the content after the footer is
     stripped (for log lines from a guard that strips the footer
     before hashing, or a hook firing BEFORE the transform). One
     log line serves one candidate only — identical-text turns need
     their own line. The "before" window is 600s (was 30): a stored
     message's stamp can be much younger than the live evaluation
     time when the original copy is overwritten by a flush/
     compaction (observed live: copies stamped minutes after the
     guard judged that answer, lag 98-282s — if only that copy
     remains, a 30s window fails to link it even though its hash
     MATCHES).
     In that data the original copy still existed, so what linked
     them was the DUPLICATE rule in step 3, not this window; the
     600s window is hardening for the single-copy case.
  3. An unmatched candidate that is its segment's LAST text = MISS
     (post_llm_call was not recorded for that turn). An unmatched
     candidate that is NOT its segment's last text = INTERMEDIATE
     (intermediate text in a turn with 2+ final texts;
     post_llm_call only fires for the last — v1.2; recorded in the
     `intermediate` bucket with the same fields as a miss, for
     human audit).
     For each miss, replay check_general_claims over the session
     history up to that message to judge whether the miss MATTERS
     (a claim that should have been recorded). Misses are further
     distinguished: if an ORPHAN `checked` line sits in that turn's
     window (the hook fired, but on other, unstored text — the
     resp-hash matches no message), that is the second miss mode:
     "evaluated, but not the stored text".

     Exception: compaction DUPLICATES. Hermes sometimes stores the
     SAME turn twice — the original copy (production timestamp) + a
     flush/compaction copy (batch stamp, the same second as dozens
     of other rows) — proven live: one copy range was byte-identical
     to its original range (same hash, same length), 25 rows
     sharing one stamp second, while the `checked` line for each
     hash existed only ONCE (used by the original copy). Without
     this handling those copies were recorded missed_clean even
     though their turn HAD been judged. A candidate with no free
     line BUT identical (same full hash) to an ALREADY-linked
     same-session candidate AND whose stamp is part of a write
     batch (>=5 same-session rows sharing one second — normal live
     traffic is <=2-3 rows/second; an observed batch was 24) counts
     as a DUPLICATE, not a miss and not evaluated: it is not a turn
     the guard missed, only a copy. This does NOT reopen hole (a):
     a turn genuinely produced twice (identical text, normal
     production stamps) is still a miss when its second line is
     absent — its batch_n is 1. Duplicates are recorded separately
     (evaluated_duplicate + the duplicates list) so an auditor can
     inspect each copy. (v1.2: the duplicate rule is checked BEFORE
     intermediate/miss, so compaction copies stay duplicates.)
  4. Audit bonus: for EVALUATED candidates, compare the replay
     prediction vs `claims=` on their `checked` line — if replay
     predicts MISMATCH but the log recorded claims=0, report it as
     "disagree" (needs human review, NOT a confirmed miss — see
     the caveat).

WHAT M3 DOES NOT DO (deliberately, for safety):
  - It does NOT write flags, does NOT write to state.db, does NOT
    write to the guard log. Only a JSON report + a watermark in its
    own directory.
    Reason: replay uses CURRENT LIVE VERSION FACTS. If a fact
    changes mid-window (e.g. an MCP version bump), a version claim
    that was CORRECT at the time is predicted wrong. Writing a flag
    from a stale prediction = injecting a false correction into a
    user session. So `version`-class predictions (and `recorded`
    when it cites a path that has since changed) are recorded with
    an explicit caveat in the report, and never turned into action.
  - The tab-close class is NOT replayed (needs CDP + the baseline
    from back then — cannot be reconstructed). If a miss candidate
    contains a tab claim (find_claim), that is noted only.
  - The done-task class cannot be predicted (no kanban_task in
    state.db) — same as M2.

Window: candidates with ts < V3_DEPLOY_EPOCH are skipped — guard v2
wrote no `checked` lines, so "unmatched" in that era is not a miss.
Default since = the previous run's watermark (minus a 600s
overlap), or --since-hours if there is no watermark yet. Default
until = now-180 (grace: a turn still running has not had a chance
to be recorded in the log).

Exit: 0 when the run completes (a miss is a FINDING, not a script
error); 2 when the script itself fails (bad arguments / unreadable
DB / log).
"""

import argparse
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

V3_DEPLOY_EPOCH = 1796304401  # guard v3 deploy epoch (log lines before it are v2)
MATCH_BEFORE_S = 600
MATCH_AFTER_S = 300
DUP_BATCH_MIN = 5
GRACE_S = 180
OVERLAP_S = 600
MAX_WINDOW_H = 48

LOG_TS_RE = re.compile(r"^(\S+) claim-guard session=(\S+): (.*)$")
TAG_RE = re.compile(r"\[turn=(\S+) resp=([0-9a-f]{12})\]")
CHECKED_RE = re.compile(r"^checked .*claims=(\d+) tab=(\S+)")
CATCHUP_CHECKED_RE = re.compile(r"^catchup checked .*claims=(\d+) msg_id=(\d+)")

# v1.2 — user-row prefixes that are harness injections (NOT real
# user messages): they do not break a segment. This list holds only
# stable, live-observed patterns; an unknown new pattern STILL
# breaks the segment (fail-safe toward noise, not a gap).
HARNESS_USER_PREFIXES = (
    "[CONTEXT COMPACTION",
    "[mayo-executor]",
    "You've reached the maximum number of tool-calling iterations",
)


def _is_harness_injection(content: str) -> bool:
    return (content or "").lstrip().startswith(HARNESS_USER_PREFIXES)


def _ts(s: str) -> float:
    return (
        datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_guard(path: str):
    spec = importlib.util.spec_from_file_location("m3_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_guard_log(path: Path):
    """Return (checked, catchup_checked): lists of dicts
    {session, resp, ts, claims, msg_id?} — tagged v3 lines only."""
    checked, catchup = [], []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError as exc:
        raise RuntimeError(f"guard log unreadable: {path}: {exc}") from exc
    for line in lines:
        m = LOG_TS_RE.match(line.strip())
        if not m:
            continue
        try:
            ts = _ts(m.group(1))
        except ValueError:
            continue
        session, rest = m.group(2), m.group(3)
        tag = TAG_RE.search(rest)
        if not tag:
            continue  # v2 / untagged line — not M1 evaluation evidence
        resp = tag.group(2)
        cm = CHECKED_RE.match(rest)
        if cm:
            checked.append(
                {
                    "session": session,
                    "resp": resp,
                    "ts": ts,
                    "claims": int(cm.group(1)),
                    "tab": cm.group(2),
                }
            )
            continue
        km = CATCHUP_CHECKED_RE.match(rest)
        if km:
            catchup.append(
                {
                    "session": session,
                    "resp": resp,
                    "ts": ts,
                    "claims": int(km.group(1)),
                    "msg_id": int(km.group(2)),
                }
            )
    return checked, catchup


def load_candidates(con, since: float, until: float):
    """Final assistant messages in the window + per-session history.

    History MUST be whole from the session start (not just the
    window): evidence (memory_remember, a tool call) can occur
    before the window starts — truncated history = false-positive
    replay predictions. So: first find sessions with a candidate in
    the window, then load ALL of that session's rows up to `until`
    and build the complete history."""
    sess_rows = con.execute(
        "SELECT DISTINCT session_id FROM messages WHERE timestamp >= ? "
        "AND timestamp <= ? AND role = 'assistant' "
        "AND trim(coalesce(content, '')) <> '' "
        "AND (tool_calls IS NULL OR tool_calls = '' OR tool_calls = '[]')",
        (since, until),
    ).fetchall()
    candidates = []
    for (sess,) in sess_rows:
        if sess.startswith("test-"):
            continue
        rows = con.execute(
            "SELECT id, role, content, tool_calls, tool_name, timestamp "
            "FROM messages WHERE session_id = ? AND timestamp <= ? "
            "ORDER BY id ASC",
            (sess, until),
        ).fetchall()
        # Write batch: how many same-session rows share one second.
        # Flush/compaction writes dozens of rows in one second
        # (observed: 25 rows in one second); normal live traffic 1-3.
        per_second: dict[int, int] = {}
        for r in rows:
            per_second[int(r[5])] = per_second.get(int(r[5]), 0) + 1
        last_user = ""
        hist = []
        # v1.2 — turn segmentation: segments split on REAL user
        # messages. Harness injections (HARNESS_USER_PREFIXES) do NOT
        # break a segment; neither do compaction copies of a user
        # message (backdated stamp + content identical to an earlier
        # user message). Default: user message = segment boundary
        # (fail-safe toward noise, not a gap).
        segment = 0
        max_ts_seen = float("-inf")
        seen_user_texts = set()
        seg_of_row = []
        for _mid, role, content, _tc, _tname, ts in rows:
            if role == "user":
                text = content or ""
                stripped = text.strip()
                if not _is_harness_injection(text):
                    reinsert = (
                        stripped != ""
                        and ts < max_ts_seen
                        and stripped in seen_user_texts
                    )
                    if not reinsert:
                        segment += 1
                        if stripped:
                            seen_user_texts.add(stripped)
            seg_of_row.append(segment)
            if ts > max_ts_seen:
                max_ts_seen = ts
        for (mid, role, content, tc, tname, ts), seg in zip(
            rows, seg_of_row, strict=False
        ):
            m = {"role": role, "content": content or ""}
            if tc:
                m["tool_calls"] = tc
            if tname:
                m["tool_name"] = tname
            if role == "user":
                last_user = content or ""
                hist.append(m)
                continue
            hist.append(m)
            if (
                role == "assistant"
                and (content or "").strip()
                and not tc
                and since <= ts <= until
            ):
                # Candidate = this turn's final answer. History =
                # all session rows up to this message (inclusive).
                candidates.append(
                    {
                        "session": sess,
                        "msg_id": mid,
                        "ts": ts,
                        "content": content,
                        "batch_n": per_second.get(int(ts), 1),
                        "segment": seg,
                        "is_final": False,
                        "history": list(hist),
                        "user_message": last_user,
                    }
                )
    # v1.2 — only each segment's LAST text is "final" (what the
    # guard judged); earlier texts are intermediate. Last = the
    # largest (ts, msg_id) in the segment.
    last_in_seg = {}
    for cand in candidates:
        key = (cand["session"], cand["segment"])
        prev = last_in_seg.get(key)
        if prev is None or (cand["ts"], cand["msg_id"]) > (prev["ts"], prev["msg_id"]):
            last_in_seg[key] = cand
    for cand in last_in_seg.values():
        cand["is_final"] = True
    candidates.sort(key=lambda c: c["ts"])
    return candidates


def _best_candidate_for_line(line, candidates, used):
    """Best candidate for one log line: nearest stamp, then
    turn-final, then smallest msg_id. Return an index or None.

    v1.2 — attribution no longer goes to the earliest candidate
    (greedy v1.1 attached a log line to an earlier message when the
    guard had judged the turn-final one stamped at exactly the same
    second). Nearest stamp first: a batch-stamped compaction copy
    must not steal the line belonging to the original text whose
    stamp matches the log line exactly."""
    best = None
    best_key = None
    for i, cand in enumerate(candidates):
        if i in used or cand["session"] != line["session"]:
            continue
        if line["resp"] not in _resp_hashes(cand["content"]):
            continue
        if not (
            cand["ts"] - MATCH_BEFORE_S <= line["ts"] <= cand["ts"] + MATCH_AFTER_S
        ):
            continue
        key = (
            abs(cand["ts"] - line["ts"]),
            0 if cand.get("is_final") else 1,
            cand["msg_id"],
        )
        if best_key is None or key < best_key:
            best_key = key
            best = i
    return best


def match_candidates(candidates, checked, catchup):
    """Per LOG LINE (v1.2): each `checked`/`catchup checked` line
    picks its best candidate (nearest stamp, then turn-final, then
    smallest msg_id); one line serves one candidate.
    Remaining candidates (time order): compaction duplicates first,
    then intermediate (not the segment's last text) or miss (final
    text). Return (evaluated, caught_up, missed, duplicates,
    intermediate, used_checked, pool_checked) — each entry a
    candidate + its paired log line (if any); duplicates =
    (candidate, linked-original-candidate)."""
    pool_c = sorted(checked, key=lambda e: e["ts"])
    pool_k = sorted(catchup, key=lambda e: e["ts"])
    used_cand = set()
    used_c = set()
    evaluated, caught_up = [], []
    for j, e in enumerate(pool_c):
        i = _best_candidate_for_line(e, candidates, used_cand)
        if i is not None:
            used_cand.add(i)
            used_c.add(j)
            evaluated.append((candidates[i], e))
    for e in pool_k:
        i = _best_candidate_for_line(e, candidates, used_cand)
        if i is not None:
            used_cand.add(i)
            caught_up.append((candidates[i], e))
    missed, duplicates, intermediate = [], [], []
    for idx, cand in enumerate(candidates):
        if idx in used_cand:
            continue
        # Compaction duplicate (checked BEFORE intermediate/miss so
        # compaction copies stay duplicates): byte-identical content
        # (same FULL hash) to an ALREADY-linked same-session
        # candidate, and this candidate's stamp is part of a write
        # batch (batch_n >= DUP_BATCH_MIN). Not a miss: its turn was
        # judged via the original copy. A normally-produced repeat
        # turn (small batch_n) stays miss/intermediate — hole (a)
        # stays closed.
        dup = None
        if cand.get("batch_n", 1) >= DUP_BATCH_MIN:
            full = _resp(cand["content"])
            for c0, _e0 in evaluated:
                if c0["session"] == cand["session"] and _resp(c0["content"]) == full:
                    dup = c0
                    break
        if dup is not None:
            duplicates.append((cand, dup))
        elif cand.get("is_final"):
            missed.append(cand)
        else:
            intermediate.append(cand)
    return evaluated, caught_up, missed, duplicates, intermediate, used_c, pool_c


_RESP_CACHE = {}


def _resp(text: str) -> str:
    import hashlib

    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]


_FOOTER_MARKER = "[Koreksi jujur dari mayo-memory:"
_FOOTER_TAIL_RE = re.compile(r"\[Koreksi jujur dari mayo-memory:.*?\]\s*$", re.DOTALL)


def strip_memory_footer(text: str) -> str:
    """Strip the mayo-memory honest-correction footer off the end.

    The footer is appended by ``false_done_rewrite``
    (plugins/mayo-memory/recall.py, ``transform_llm_output``) to
    stored replies — two variants (a recorded/updated-claim one and
    a remember-request one; the marker text itself is Indonesian
    and functional, kept verbatim above), separator ``\n\n`` in the
    repo but observed live as a single ``\n`` — and it can attach
    TWICE. Strip ONLY a trailing block starting with the exact
    marker above; a marker mid-text (an agent quote) is kept. Loop
    until no trailing footer remains. Text without a footer is
    returned as-is. Fail-safe: use here is only for the linking
    HASH — ``match_candidates`` tries the full hash AND the stripped
    hash, so over-stripping never breaks a link that matched, and
    the footer correction function itself (shown to the user,
    stored in state.db) is NOT touched.
    """
    out = text or ""
    while True:
        i = out.rfind(_FOOTER_MARKER)
        if i < 0:
            return out
        if not _FOOTER_TAIL_RE.search(out[i:]):
            return out
        out = out[:i].rstrip()
    return out


def _resp_hashes(text: str) -> set:
    """Two candidate linking hashes: full + footer-stripped.

    Live guard v3.3 records the FULL content hash (footer included)
    because post_llm_call fires after the transform — today's links
    use the full hash. The stripped hash covers the other side: a
    guard that strips the footer before hashing, or a hook firing
    before the transform. Either one matching = linked.
    """
    return {_resp(text), _resp(strip_memory_footer(text))}


def replay_findings(guard, cand):
    """check_general_claims predictions + tab claim (note only)."""
    out = guard.check_general_claims(
        cand["content"], cand["history"], "", cand["user_message"]
    )
    preds = [
        {"class": c, "severity": s, "claim": cl, "detail": d} for (c, s, cl, d) in out
    ]
    tab = guard.find_claim(cand["content"] or "")
    return preds, tab


def main() -> int:
    ap = argparse.ArgumentParser(
        description="M3 turn-vs-guard-log claim reconciliation"
    )
    ap.add_argument(
        "--db",
        default=str(
            Path.home()
            / ".hermes"
            / "profiles"
            / (os.environ.get("MAYO_PROFILE", "").strip() or "mayo")
            / "state.db"
        ),
    )
    ap.add_argument(
        "--log",
        default=str(
            Path.home() / ".local/share/browser-tools/hook-tab-claim-guard.log"
        ),
    )
    ap.add_argument(
        "--guard",
        default=str(Path.home() / ".hermes/agent-hooks/mayo-tab-claim-guard.py"),
    )
    ap.add_argument("--since-hours", type=float, default=25.0)
    ap.add_argument("--since-epoch", type=float, default=None)
    ap.add_argument("--until-epoch", type=float, default=None)
    ap.add_argument(
        "--watermark",
        default=None,
        help="watermark file (default: <out-dir>/.watermark)",
    )
    ap.add_argument(
        "--out-dir", default=str(Path.home() / ".local/share/browser-tools/m3-reports")
    )
    ap.add_argument("--no-watermark-update", action="store_true")
    args = ap.parse_args()

    now = time.time()
    until = args.until_epoch if args.until_epoch is not None else now - GRACE_S
    out_dir = Path(args.out_dir)
    wm_path = Path(args.watermark) if args.watermark else out_dir / ".watermark"
    if args.since_epoch is not None:
        since = args.since_epoch
    elif wm_path.exists():
        try:
            since = float(wm_path.read_text().strip()) - OVERLAP_S
        except (OSError, ValueError):
            since = now - args.since_hours * 3600
    else:
        since = now - args.since_hours * 3600
    since = max(since, V3_DEPLOY_EPOCH)
    if until - since > MAX_WINDOW_H * 3600:
        since = until - MAX_WINDOW_H * 3600
        since = max(since, V3_DEPLOY_EPOCH)
    if since >= until:
        print(
            f"M3: empty window (since={_iso(since)} until={_iso(until)})",
            file=sys.stderr,
        )
        return 2

    guard = load_guard(args.guard)
    facts = guard._read_version_facts()
    checked, catchup = parse_guard_log(Path(args.log))

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=10)
    con.execute("PRAGMA query_only=ON")
    candidates = load_candidates(con, since, until)
    con.close()

    evaluated, caught_up, missed, duplicates, intermediate, used_c, pool_c = (
        match_candidates(candidates, checked, catchup)
    )

    miss_rows = []
    for cand in missed:
        preds, tab = replay_findings(guard, cand)
        # Orphan `checked` line: the hook DID fire in this turn's
        # window but on other text (resp-hash matches no stored
        # message) — a different miss mode from "never fired". A
        # line already used by another candidate is not an orphan.
        orphans = [
            {
                "ts": _iso(e["ts"]),
                "resp": e["resp"],
                "claims": e["claims"],
                "tab": e["tab"],
            }
            for i, e in enumerate(pool_c)
            if i not in used_c
            and e["session"] == cand["session"]
            and cand["ts"] - MATCH_BEFORE_S <= e["ts"] <= cand["ts"] + MATCH_AFTER_S
        ]
        miss_rows.append(
            {
                "session": cand["session"],
                "msg_id": cand["msg_id"],
                "ts": _iso(cand["ts"]),
                "resp_hash": _resp(cand["content"]),
                "resp_hash_stripped": _resp(strip_memory_footer(cand["content"])),
                "preview": (cand["content"] or "")[:160].replace("\n", " "),
                "predicted": preds,
                "tab_claim": tab,
                "finding_classes": [p["class"] for p in preds],
                "orphan_checked_in_window": orphans,
            }
        )

    disagree_rows = []
    for cand, entry in evaluated:
        if entry["claims"] != 0:
            continue  # a finding is already recorded — not a disagree
        preds, _tab = replay_findings(guard, cand)
        mism = [p for p in preds if p["severity"] == "MISMATCH"]
        if mism:
            disagree_rows.append(
                {
                    "session": cand["session"],
                    "msg_id": cand["msg_id"],
                    "ts": _iso(cand["ts"]),
                    "resp_hash": _resp(cand["content"]),
                    "preview": (cand["content"] or "")[:160].replace("\n", " "),
                    "predicted": mism,
                }
            )

    report = {
        "tool": "m3-reconcile",
        "version": "1.2",
        "run_at_utc": _iso(now),
        "window": {
            "since_utc": _iso(since),
            "until_utc": _iso(until),
            "since_epoch": since,
            "until_epoch": until,
        },
        "facts_used": facts,
        "facts_caveat": (
            "Predictions for the 'version' class use live facts "
            "as of THIS run. If a fact changed mid-window, that "
            "prediction may be stale — do not act on it."
        ),
        "counts": {
            "candidates": len(candidates),
            "evaluated_post_llm": len(evaluated),
            "evaluated_duplicate": len(duplicates),
            "caught_up_m2": len(caught_up),
            "missed": len(missed),
            "intermediate": len(intermediate),
            "missed_with_predicted_finding": sum(
                1 for m in miss_rows if m["predicted"]
            ),
            "missed_clean": sum(1 for m in miss_rows if not m["predicted"]),
            "missed_with_orphan_eval": sum(
                1 for m in miss_rows if m["orphan_checked_in_window"]
            ),
            "evaluated_but_disagree": len(disagree_rows),
        },
        "misses": miss_rows,
        "intermediate": [
            {
                "session": cand["session"],
                "msg_id": cand["msg_id"],
                "ts": _iso(cand["ts"]),
                "resp_hash": _resp(cand["content"]),
                "resp_hash_stripped": _resp(strip_memory_footer(cand["content"])),
                "preview": (cand["content"] or "")[:160].replace("\n", " "),
            }
            for cand in intermediate
        ],
        "duplicates": [
            {
                "session": c["session"],
                "msg_id": c["msg_id"],
                "ts": _iso(c["ts"]),
                "resp_hash": _resp(c["content"]),
                "duplicate_of_msg_id": c0["msg_id"],
                "batch_n": c.get("batch_n", 1),
            }
            for c, c0 in duplicates
        ],
        "caught_up": [
            {"session": c["session"], "msg_id": c["msg_id"], "ts": _iso(c["ts"])}
            for c, _e in caught_up
        ],
        "evaluated_but_disagree": disagree_rows,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = out_dir / f"m3-{stamp}.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    if not args.no_watermark_update:
        wm_path.write_text(f"{until}\n")

    c = report["counts"]
    print(f"M3 window {_iso(since)}..{_iso(until)} facts={facts}")
    print(
        f"M3 candidates={c['candidates']} evaluated={c['evaluated_post_llm']} "
        f"duplicates={c['evaluated_duplicate']} "
        f"caught_up_m2={c['caught_up_m2']} missed={c['missed']} "
        f"intermediate={c['intermediate']} "
        f"(with_finding={c['missed_with_predicted_finding']} "
        f"clean={c['missed_clean']} "
        f"with_orphan_eval={c['missed_with_orphan_eval']}) "
        f"disagree={c['evaluated_but_disagree']}"
    )
    for m in miss_rows:
        print(
            f"M3 MISS {m['session'][:18]} msg={m['msg_id']} {m['ts']} "
            f"classes={m['finding_classes']} tab={bool(m['tab_claim'])} "
            f"orphan={m['orphan_checked_in_window']} "
            f"preview={m['preview'][:100]!r}"
        )
    for m in report["intermediate"]:
        print(
            f"M3 INTERMEDIATE {m['session'][:18]} msg={m['msg_id']} {m['ts']} "
            f"resp={m['resp_hash']} preview={m['preview'][:100]!r}"
        )
    for c, c0 in duplicates:
        print(
            f"M3 DUPLICATE {c['session'][:18]} msg={c['msg_id']} {_iso(c['ts'])} "
            f"of_msg={c0['msg_id']} batch_n={c.get('batch_n', 1)} "
            f"resp={_resp(c['content'])}"
        )
    for d in disagree_rows:
        print(
            f"M3 DISAGREE {d['session'][:18]} msg={d['msg_id']} {d['ts']} "
            f"predicted={[p['class'] for p in d['predicted']]} "
            f"preview={d['preview'][:100]!r}"
        )
    print(f"M3 report: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
