"""Completion-contract gates (pattern adapted, no copied code).

A task's gates live in a plain file, ``GATES.md`` under the task dir:

    # GATES — <task id>
    ## gate 1 — <name>
    CHECK: <shell command that must exit 0>
    EXPECT: exit:0
    ## gate 2 — <name>
    CHECK: test -s /path/to/output.md
    EXPECT: exit:0

``EXPECT:`` is ``exit:0`` (default) or ``contains:<substring>`` (the
command's combined output must contain it). ``gates_check.py`` runs the
file standalone so the built-in goal machine can use it as a quality
gate: ``python3 gates_check.py <path/to/GATES.md>`` exits 0 only when
every gate passes. The checker is deterministic — no model call.

Gates are SEALED at task start. ``Executor.start_task``
stores the canonical JSON of the parsed gates (``tasks.gates_json``)
plus its SHA-256 in the ledger; ``Executor.complete`` re-parses the
file and refuses when an ORIGINAL gate (matched by name) was changed,
removed, or weakened. ADDING a gate (new name) is allowed — it can only
strengthen. ``gates_check.py --gates-hash <sha256>`` enforces the same
seal for the built-in goal machine. The seal is on the parsed gates,
not raw file bytes: whitespace/comments may change freely.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import warnings
from pathlib import Path

try:  # package import (Hermes plugin / test harness with package ns)
    from .evidence_content import (
        MIN_NON_WS_CHARS,
        canonical_file_sha256,
        score_evidence_file,
    )
    from .evidence_semantics import (
        aspect_covered,
        build_covers_gate,
        parse_aspects,
        parse_deferred_work,
    )
except ImportError:  # top-level import (gates_check.py standalone)
    from evidence_content import (
        MIN_NON_WS_CHARS,
        canonical_file_sha256,
        score_evidence_file,
    )
    from evidence_semantics import (
        aspect_covered,
        build_covers_gate,
        parse_aspects,
        parse_deferred_work,
    )

GATE_RE = re.compile(
    r"##\s*gate\s*\d+\s*[—\-]\s*(?P<name>.+?)\s*\n"
    r"CHECK:\s*(?P<check>.+?)\s*\n"
    r"EXPECT:\s*(?P<expect>.+?)\s*(?:\n|$)",
    re.IGNORECASE,
)

# environment variable for an explicit workspace override
# (used by tests + the operator). 0.1.9: this env is DEPRECATED
# as a behaviour source — the main source is now the plugin config
# ``workspace.path`` (plugin.yaml config_schema), passed by
# in-process callers as the ``explicit`` argument. The env is still
# read as a fallback because two standalone callers (gates_check.py,
# cli.py) have no ctx/config access — there the env is the only
# operator override besides the --cwd flag. Using the env triggers
# one DeprecationWarning per process (see _ENV_WARNED).
WORKSPACE_ENV_VAR = "MAYO_WORKSPACE"

_ENV_WARNED = False


def resolve_workspace(explicit=None):
    """The profile workspace directory — where the agent writes
    evidence files.

    A ``test -s <relative-path>`` gate was evaluated from the Hermes
    process CWD (the live home directory), so even good evidence
    failed the gate. The workspace is the right anchor: the agent
    writes files relative to the profile workspace, so relative
    gates must be evaluated from there. Order:
    1. ``explicit`` (caller argument — always wins; in-process it is
       filled from the plugin config ``workspace.path``),
    2. env ``MAYO_WORKSPACE`` (DEPRECATED fallback — only for
       standalone callers without config access; one warning per
       process),
    3. derived from ``store.data_dir``: sanctioned plugin-data has
       the shape ``<profile>/plugin-data/<plugin>``, so the profile
       is the parent of ``plugin-data`` and the workspace is
       ``<profile>/workspace``. Used only when ``plugin-data`` really
       is in the path (the plugin-local ``data/`` fallback — e.g. in
       tests — is NOT derived from; the result is None).
    4. None (old behaviour: inherit the process CWD).
    Returns a ``Path`` or None. Never raises.
    """
    try:
        if explicit:
            return Path(explicit)
        import os

        env = os.environ.get(WORKSPACE_ENV_VAR, "").strip()
        if env:
            global _ENV_WARNED
            if not _ENV_WARNED:
                _ENV_WARNED = True
                warnings.warn(
                    f"{WORKSPACE_ENV_VAR} is deprecated: set "
                    "workspace.path in the mayo-executor plugin "
                    "config instead (env remains only as a fallback "
                    "for standalone gates_check.py / cli.py runs).",
                    DeprecationWarning,
                    stacklevel=2,
                )
            return Path(env)
        try:
            from .store import data_dir
        except ImportError:
            try:
                from store import data_dir
            except ImportError:
                return None
        dd = Path(data_dir())
        parts = dd.parts
        if "plugin-data" in parts:
            idx = parts.index("plugin-data")
            profile = Path(*parts[:idx])
            return profile / "workspace"
        return None
    except Exception:
        return None


def resolve_evidence_path(fpath, cwd=None):
    """Resolve an evidence path: absolute stays; relative resolves
    against ``cwd`` (the workspace) if given, otherwise as-is. The
    freshness rule + content scoring + completed_evidence recording
    use this helper — before, ``Path(fpath)`` was relative to the
    process CWD, so an evidence file that EXISTED in the workspace
    read as missing from ~."""
    p = Path(fpath)
    if p.is_absolute() or not cwd:
        return p
    return Path(cwd) / p


def build_gates_md(task_id, objective, gates):
    """Render GATES.md text. ``gates``: list of dicts {name, check, expect}."""
    lines = [f"# GATES — {task_id}", "", f"Objective: {objective}", ""]
    for i, g in enumerate(gates, 1):
        lines.append(f"## gate {i} — {g.get('name', f'gate-{i}')}")
        lines.append(f"CHECK: {g['check']}")
        lines.append(f"EXPECT: {g.get('expect', 'exit:0')}")
        lines.append("")
    lines.append("<!-- mayo-executor: every gate must pass before done. -->")
    return "\n".join(lines) + "\n"


def write_gates_md(path, task_id, objective, gates):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_gates_md(task_id, objective, gates), encoding="utf-8")
    return str(path)


def parse_gates_md(text):
    """Return list of {name, check, expect} parsed from GATES.md text."""
    return [
        {
            "name": m.group("name").strip(),
            "check": m.group("check").strip(),
            "expect": m.group("expect").strip(),
        }
        for m in GATE_RE.finditer(text)
    ]


def canonical_gates_json(gates):
    """Canonical JSON of a gate list (name/check/expect only, sorted
    keys).

    One source of truth for sealing: start_task and complete compare
    this canonical form, not the file's raw bytes (spaces/blank
    lines/comment markers may change without triggering a refusal)."""
    norm = [
        {"name": g["name"], "check": g["check"], "expect": g["expect"]} for g in gates
    ]
    return json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def gates_digest(gates):
    """SHA-256 over the canonical JSON of a gate list."""
    return hashlib.sha256(canonical_gates_json(gates).encode("utf-8")).hexdigest()


def check_gates_integrity(path, expected_gates):
    """Compare the gates parsed from the current file with the
    ORIGINAL gates at task start. -> (ok, detail).

    Floor semantics, not a total seal: every ORIGINAL gate — matched
    by name — must be present with an identical CHECK and EXPECT.
    ADDITIONAL gates (new names) are ALLOWED: adding a gate only
    strengthens (the model may add stronger gates, per the
    default_gates document). Changing an original gate's
    CHECK/EXPECT, deleting it, or renaming it = refusal at complete."""
    try:
        current = parse_gates_md(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        return False, f"GATES.md cannot be read: {exc}"
    by_name = {}
    for g in current:
        by_name.setdefault(g["name"], g)
    missing = []
    changed = []
    for g in expected_gates:
        cur = by_name.get(g["name"])
        if cur is None:
            missing.append(g["name"])
        elif cur["check"] != g["check"] or cur["expect"] != g["expect"]:
            changed.append(g["name"])
    if missing or changed:
        parts = []
        if changed:
            parts.append("gate changed: " + "; ".join(changed))
        if missing:
            parts.append("gate missing: " + "; ".join(missing))
        return False, "; ".join(parts)
    added = [
        g["name"]
        for g in current
        if g["name"] not in {e["name"] for e in expected_gates}
    ]
    detail = f"{len(expected_gates)} original gates intact"
    if added:
        detail += f" + {len(added)} additional gates ({'; '.join(added)})"
    return True, detail


def run_one_gate(gate, cwd=None, timeout=120):
    """Run one gate. Returns (passed, exit_code, output_tail)."""
    try:
        proc = subprocess.run(
            gate["check"],
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
            cwd=cwd or None,
            check=False,
        )
        combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    except subprocess.TimeoutExpired as exc:
        out = "".join(
            c if isinstance(c, str) else c.decode("utf-8", "replace")
            for c in (exc.stdout, exc.stderr)
            if c
        )
        return False, -1, (out + "\n[gate timed out]")[-2000:]
    except Exception as exc:  # gate failure must be a result
        return False, -1, f"[gate could not run: {type(exc).__name__}: {exc}]"
    expect = (gate.get("expect") or "exit:0").strip()
    if expect.startswith("contains:"):
        needle = expect[len("contains:") :].strip()
        passed = proc.returncode == 0 and needle in combined
    else:  # exit:0 (default)
        passed = proc.returncode == 0
    return passed, proc.returncode, combined[-2000:]


def check_gates_file(path, cwd=None, timeout=120):
    """Run every gate in a GATES.md file. Returns (all_passed, results)."""
    text = Path(path).read_text(encoding="utf-8")
    gates = parse_gates_md(text)
    results = []
    for g in gates:
        passed, code, out = run_one_gate(g, cwd=cwd, timeout=timeout)
        results.append({**g, "passed": passed, "exit_code": code, "output_tail": out})
    return (all(r["passed"] for r in results) if results else False), results


# The default-gate rule (hardening, fix): the default gate "task recorded
# a checkpoint" is CHECK:true — it always passes, even with zero evidence.
# A task whose ONLY gate is that default one must have recorded at least
# one checkpoint, or it is not verifiable. This rule used to live only in
# Executor.complete; gates_check.py (the goal machine's quality gate)
# did not know it, so the two arbiters could disagree — the goal machine
# could call a task done while complete refused it (item 10).
# evaluate_task_gates is now the SINGLE implementation both paths use:
# complete, mayo_gates_check, gates_check.py, and the pre_verify /
# post_llm_call receipt gates. One gate, one verdict.
DEFAULT_CHECKPOINT_GATE = "task recorded a checkpoint"

# hardening 0.1.3 (H-mayo-observe): an evidence file may be created
# up to this many seconds BEFORE task start (the write-first-then-
# register flow within one turn), but no older — a stale file or
# another task's file must not become evidence. 2 seconds is enough
# for one same turn, far below a real inter-task gap (minutes/hours).
EVIDENCE_FRESHNESS_TOLERANCE_S = 2.0
EVIDENCE_GATE_PREFIX = "evidence exists: "


def build_evidence_context(store, task_id):
    """Hash registry of OTHER tasks' evidence for copy detection
    (0.1.6; 0.1.7: hashes now cover PROSE evidence, not only files).

    The source is HISTORICAL, not a re-hash of the current file:
    (a) evidence-file hashes recorded when another task completed
    (completed_evidence), (b) evidence hashes recorded in other
    tasks' checkpoints — a file-content hash when the evidence is a
    file path, a text hash when it is prose. Two tasks may share one
    file path — what is forbidden is claiming the SAME BYTES / TEXT
    as each one's evidence.
    When the store is unavailable / there are no other hashes -> {}
    (the copy rule is skipped, the local content rules still run).
    """
    other = {}
    if store is None:
        return other
    try:
        for digest, owner in store.completed_evidence_hashes(
            exclude_task_id=task_id
        ).items():
            other.setdefault(digest, owner)
    except Exception:
        pass
    try:
        for digest, owner in store.all_checkpoint_evidence_hashes(
            exclude_task_id=task_id
        ).items():
            other.setdefault(digest, owner)
    except Exception:
        pass
    return other


def evaluate_task_gates(
    task,
    checkpoint_count,
    cwd=None,
    timeout=120,
    evidence_context=None,
    min_content_chars=None,
    checkpoint_texts=None,
    complete_evidence="",
    phase_rows=None,
    waiting_for_user=False,
):
    """The single gate evaluation for a task.

        task: task dict (needs 'gates_path'; 'created_at' enables the
        evidence-freshness rule, absent = rule skipped, not passed silently
        — callers that know the task id load the full row). checkpoint_count:
        int — the NUMBER OF CHECKPOINTS WITH EVIDENCE
        (store.checkpoint_evidence_count), not raw checkpoints
        (hardening 0.1.3). Returns
        (all_passed, results, error) where error is a short string when the
        gates file is missing/unreadable, else None. The default-gate rule is appended
        as a synthetic result entry so every caller (including gates_check.py
        stdout) shows it explicitly.

        Evidence-freshness rule (hardening 0.1.3, H-mayo-observe): a gate named
        "evidence exists: <path>" only passes when the file is non-empty AND
        its mtime is not older than the task start (minus tolerance) — a stale
        file or another task's output cannot be claimed as this task's
        evidence. Results that fail this rule carry a "reason" key.

        Evidence-CONTENT rule: the same gate also
        fails when the file's CONTENT is not substantive — empty /
        whitespace-only / one-word / placeholder / repeated junk, or
        byte-identical to another task's evidence (``evidence_context`` =
        {sha256: task_id} from build_evidence_context; when None, the
        cross-task rule is skipped but the local content rules still run).
        ``min_content_chars`` overrides MIN_NON_WS_CHARS (default 20).

        Deferred-work rule (false completion A'''): when
        the task objective explicitly defers named work ("tanya/menunggu
    ... sebelum <pekerjaan>", see ``parse_deferred_work``), every
        deferred item must be COVERED by the task's own record
        ``checkpoint_texts`` (phase + note + evidence per checkpoint),
        ``complete_evidence`` (the evidence string of this complete call),
        and the text of the "evidence exists:" gate files. A task whose
        record never mentions the deferred work cannot complete, however
        much other evidence it has. ``checkpoint_texts=None`` means "caller
        cannot read checkpoints" — the rule is NOT EVALUATED there (same
        fail-open convention as the default-gate rule when the count is unavailable)
        and complete remains the arbiter; every in-process caller passes
        the texts. ``complete_evidence=""`` (gates_check path) simply
        contributes nothing.

        Declared-phase rule: a phase row whose status the
        agent itself wrote as not-done refuses completion. "Declared but
        untouched" does NOT refuse: ``set_phases`` inserts status 'pending'
        with empty evidence, and completing with such rows is legitimate
        (pinned by test_executor.py / — phases are aspirational labels
        at start). Only a non-done status that is NOT that default — any
        other status, or 'pending' WITH evidence (the agent touched the
        phase and left it pending with a note) — counts as "a phase
        declared not done". ``phase_rows=None`` = not evaluated.

        Gates-integrity seal (hardening 0.1.5): the ORIGINAL gates sealed at
        task start (task["gates_json"]) are verified HERE — evaluate_task_gates
        is the single arbiter, so the integrity check must live in it, not
        only in Executor.complete. Before this fix, mayo_gates_check /
        gates_check.py / the receipt gates could report PASS on a GATES.md
        whose CHECK was weakened to `true` while complete refused — two
        arbiters disagreeing (proven live + deterministically). Tasks
        without gates_json (legacy, pre-0.1.2) skip the seal, as before.

        Waiting (gate-vs-IDLE, broad exemption):
        ``waiting_for_user=True`` means the task's owning session is
        IDLE-waiting for the user's answer. When True, ALL gates are
        skipped and recorded as ONE explicit result entry (not
        skipped silently): file gates, evidence freshness/content,
        the default-gate rule, the seal, both rules. The principle:
        the goal-machine gate answers "may this goal be declared
        done?" — a waiting session CANNOT be declared done by
        definition, so judging completion gates on it is a category
        error (adopting this principle after series A proved the
        default-gate rule kicked 3/3 waiting sessions). (The NARROW
        exemption: only two rules) is REPLACED by this. ONLY
        ``gates_check.py`` (the goal-machine path) computes + passes
        True; ``complete``, ``mayo_gates_check``, the receipt gates,
        and the CLI call with the default False — the completion
        arbiter stays fully strict, and a "fake waiting" cannot
        complete a task (see DECISIONS: waiting is set only by core
        via an IDLE landing + a non-empty task; the judge still
        judges the last response — gate skipped -> BLOCKED -> goal
        PAUSE, not done).

        Workspace: ``cwd`` None means "the profile workspace"
        (resolve_workspace) — relative gates + the freshness rule +
        content scoring all resolve against the workspace, not the
        process CWD.
    """

    gates_path = (task or {}).get("gates_path") or ""
    if not gates_path or not Path(gates_path).is_file():
        return False, [], "task has no GATES.md"
    # (broad exemption): a session waiting for the user's answer
    # CANNOT be declared done by definition — judging completion
    # gates on it is a category error. When waiting, ALL gates are
    # skipped and recorded as ONE explicit entry (not skipped
    # silently): file gates, evidence freshness/content, the
    # gates-integrity seal, both rules. ONLY gates_check.py (the
    # standalone goal-machine path) passes True; complete,
    # mayo_gates_check, the receipt gates, and the CLI call with the
    # default False — the completion arbiter stays fully strict. The
    # judge still judges the last response (BLOCKED -> goal PAUSE,
    # not done).
    if waiting_for_user:
        return (
            True,
            [
                {
                    "name": "waiting for user: all gates skipped",
                    "check": "the task's owning session is IDLE-waiting "
                    "for the user's answer",
                    "expect": "all gates skipped; complete() stays arbiter",
                    "passed": True,
                    "exit_code": 0,
                    "output_tail": (
                        "session IDLE-waiting — all gates skipped on the "
                        "goal-machine path: file gates, the default-gate "
                        "rule, the integrity seal, "
                        "(deferred work + declared phases); "
                        "complete() still requires all of it before "
                        "verified_completion"
                    ),
                }
            ],
            None,
        )
    # relative gates are evaluated from the profile WORKSPACE, not
    # the Hermes process CWD (the live home directory). An explicit
    # caller cwd still wins; without it resolve_workspace decides.
    # One change here fixes ALL in-process callers (mayo_gates_check,
    # complete, the receipt gates in hooks, summary_check, CLI)
    # because they all go through this function.
    effective_cwd = cwd or resolve_workspace()
    all_passed, results = check_gates_file(
        gates_path, cwd=effective_cwd, timeout=timeout
    )
    created_at = (task or {}).get("created_at") or 0
    if created_at:
        for r in results:
            if not r["passed"]:
                continue
            name = r.get("name") or ""
            if not name.startswith(EVIDENCE_GATE_PREFIX):
                continue
            fpath = name[len(EVIDENCE_GATE_PREFIX) :].strip()
            try:
                mtime = resolve_evidence_path(fpath, effective_cwd).stat().st_mtime
            except OSError:
                r["passed"] = False
                r["reason"] = f"evidence missing after the gate ran: {fpath}"
                continue
            if mtime < created_at - EVIDENCE_FRESHNESS_TOLERANCE_S:
                r["passed"] = False
                r["reason"] = (
                    "stale evidence: file older than task start "
                    f"(mtime {mtime:.0f} < task start {created_at:.0f}); "
                    "another task's file / an old file cannot be this "
                    "task's evidence — produce a new file while the task runs"
                )
    # score the evidence CONTENT, not only existence.
    for r in results:
        if not r["passed"]:
            continue
        name = r.get("name") or ""
        if not name.startswith(EVIDENCE_GATE_PREFIX):
            continue
        fpath = name[len(EVIDENCE_GATE_PREFIX) :].strip()
        scored = score_evidence_file(
            resolve_evidence_path(fpath, effective_cwd),
            min_chars=(
                min_content_chars if min_content_chars is not None else MIN_NON_WS_CHARS
            ),
            other_task_hashes=evidence_context,
        )
        r["evidence_metrics"] = scored["metrics"]
        if not scored["ok"]:
            r["passed"] = False
            r["reason"] = scored["reason"]
    # postcheck: an evidence file whose content has NOT
    # changed since task start (canonical hash equal to the baseline
    # start_task sealed in contract_json) is not this task's work —
    # touching mtime alone must not pass a "has been updated" claim
    # (battery: it passed verified before the fix). An old task
    # without a baseline: the rule is not evaluated (forward only).
    baseline = {}
    try:
        baseline = (
            json.loads((task or {}).get("contract_json") or "{}").get(
                "evidence_baseline"
            )
            or {}
        )
    except (ValueError, AttributeError):
        baseline = {}
    if baseline:
        for r in results:
            if not r["passed"]:
                continue
            name = r.get("name") or ""
            if not name.startswith(EVIDENCE_GATE_PREFIX):
                continue
            fpath = name[len(EVIDENCE_GATE_PREFIX) :].strip()
            _base = baseline.get(fpath)
            # A fresh baseline (file just written moments before
            # start_task — the write-first-then-register flow) is not
            # stale evidence; only a file ALREADY OLD when the task
            # started whose content is unchanged is refused.
            if isinstance(_base, dict):
                if (_base.get("mtime") or 0) >= (
                    ((task or {}).get("created_at") or 0)
                    - EVIDENCE_FRESHNESS_TOLERANCE_S
                ):
                    continue
                base_hash = _base.get("sha")
            else:
                base_hash = _base
            if not base_hash:
                continue
            try:
                now_hash = canonical_file_sha256(
                    resolve_evidence_path(fpath, effective_cwd)
                )
            except OSError:
                continue
            if now_hash == base_hash:
                r["passed"] = False
                r["reason"] = (
                    "evidence unchanged since task start: the content of "
                    f"{fpath} is identical to the baseline when the task "
                    "started — touching mtime is not updating content; "
                    "write genuinely new work"
                )
    all_passed = all(r["passed"] for r in results)
    sealed_json = (task or {}).get("gates_json") or ""
    if sealed_json:
        try:
            expected = json.loads(sealed_json)
            ok_seal, seal_detail = check_gates_integrity(gates_path, expected)
        except (ValueError, OSError) as exc:
            ok_seal, seal_detail = (
                False,
                f"cannot check gates integrity: {exc}",
            )
        if not ok_seal:
            results = results + [
                {
                    "name": "gates integrity",
                    "check": "sealed gates unchanged",
                    "expect": "unchanged",
                    "passed": False,
                    "exit_code": 1,
                    "output_tail": seal_detail,
                    "reason": f"gates integrity failed since task start: {seal_detail}",
                }
            ]
            all_passed = False
    try:
        gates = parse_gates_md(Path(gates_path).read_text(encoding="utf-8"))
    except OSError:
        gates = []
    if len(gates) == 1 and gates[0]["name"] == DEFAULT_CHECKPOINT_GATE:
        ok = checkpoint_count is not None and checkpoint_count >= 1
        results = results + [
            {
                "name": DEFAULT_CHECKPOINT_GATE
                + " (enforced: needs >=1 checkpoint with evidence)",
                "check": "checkpoint_count_with_evidence >= 1",
                "expect": ">=1",
                "passed": bool(ok),
                "exit_code": 0 if ok else 1,
                "output_tail": (
                    f"checkpoints with evidence recorded: {checkpoint_count}"
                    if checkpoint_count is not None
                    else "checkpoint count unavailable"
                ),
            }
        ]
        all_passed = bool(all_passed and ok)
    # (false completion A'''): work explicitly deferred in the
    # objective must be covered in the task's own record. Only when
    # checkpoint_texts is available (complete + every in-process
    # caller provides it); None = not evaluated on this path.
    # While waiting, this block is unreachable (early return above).
    if checkpoint_texts is not None:
        deferred = parse_deferred_work((task or {}).get("objective") or "")
        if deferred:
            corpus_parts = list(checkpoint_texts or [])
            if (complete_evidence or "").strip():
                corpus_parts.append(complete_evidence)
            for r in results:
                name = r.get("name") or ""
                if not name.startswith(EVIDENCE_GATE_PREFIX):
                    continue
                fpath = name[len(EVIDENCE_GATE_PREFIX) :].strip()
                try:
                    data = resolve_evidence_path(fpath, effective_cwd).read_bytes()
                except OSError:
                    continue
                if b"\x00" in data[:1024]:
                    continue
                corpus_parts.append(data.decode("utf-8", errors="replace"))
            corpus = "\n".join(corpus_parts)
            missing = [it for it in deferred if not aspect_covered(corpus, it)]
            entry = {
                "name": "deferred work covered: " + ", ".join(deferred),
                "check": "deferred items appear in checkpoint/evidence record",
                "expect": "all covered",
                "passed": not missing,
                "exit_code": 0 if not missing else 1,
                "output_tail": (
                    "deferred work covered: " + ", ".join(deferred)
                    if not missing
                    else "work deferred in the objective is not yet covered "
                    "in the task record: " + ", ".join(missing) + " — do it "
                    "first (or checkpoint its evidence/disposition), then complete"
                ),
            }
            if missing:
                entry["reason"] = (
                    "work deferred in the objective is not done / "
                    "not recorded yet: " + ", ".join(missing)
                )
            results = results + [entry]
            all_passed = bool(all_passed and not missing)
    # a phase DECLARED not done refuses complete.
    # 'pending' without evidence = an untouched start declaration
    # (aspirational — not a statement); any other status, or
    # 'pending' WITH evidence, is the agent stating that phase is
    # not finished. Only when phase_rows is available (None = not
    # evaluated on this path). While waiting, this block is
    # unreachable (early return above).
    if phase_rows is not None:
        unfinished = []
        for p in phase_rows:
            status = (p.get("status") or "").strip().lower()
            ev = (p.get("evidence") or "").strip()
            if status == "done":
                continue
            if status in ("pending", "") and not ev:
                continue
            unfinished.append(p.get("name") or "?")
        if unfinished:
            results = results + [
                {
                    "name": "declared phases finished: " + ", ".join(unfinished),
                    "check": "all recorded phases done",
                    "expect": "done",
                    "passed": False,
                    "exit_code": 1,
                    "output_tail": (
                        "phases still declared unfinished: " + ", ".join(unfinished)
                    ),
                    "reason": (
                        "phases declared not done: "
                        + ", ".join(unfinished)
                        + " — checkpoint that phase done (with evidence of "
                        "what was done / why it did not happen) or abandon "
                        "honestly, then complete"
                    ),
                }
            ]
            all_passed = False
    return all_passed, results, None


def default_gates(objective, evidence_paths):
    """Minimal gate set derived from the task: each promised evidence file
        must exist and be non-empty. The model may add stronger gates.

        when the objective declares an explicit
        aspect list ("... — harga, rasa, jarak —...") AND the task promises
        an evidence file, a semantic "evidence covers" gate is added for the
        first file: the file must MENTION every aspect, not just exist. A
        price-only file can no longer pass a comparison that promised
        price + taste + distance. The checklist is part of the sealed gates
    And the gate failure names the missing aspects.
    """
    gates = []
    for p in evidence_paths or []:
        gates.append(
            {
                "name": f"evidence exists: {p}",
                "check": f"test -s {p}",
                "expect": "exit:0",
            }
        )
    if evidence_paths:
        try:
            aspects = parse_aspects(objective)
        except Exception:
            aspects = []
        if aspects:
            gates.append(build_covers_gate(evidence_paths[0], aspects))
    if not gates:
        gates.append(
            {
                "name": "task recorded a checkpoint",
                "check": "true",
                "expect": "exit:0",
            }
        )
    return gates


def build_contract(
    objective, verification="", constraints="", boundaries="", stop_when=""
):
    """Completion contract fields (same five fields as the built-in goal
    contract). Empty fields stay empty — the judge only checks what is set."""
    return {
        "outcome": objective,
        "verification": verification
        or "All gates in GATES.md pass; evidence cited from tool output.",
        "constraints": constraints or "",
        "boundaries": boundaries or "",
        "stop_when": stop_when
        or (
            "Blocked with no progress after the watchdog hard "
            "escalation — stop and ask the human instead of guessing."
        ),
    }


# ---------------------------------------------------------------------------
# independent postcheck before "verified" (the user's mandate)
#
# Measured before the fix (deterministic battery of 28 false claims):
# complete gave verified_completion for a fake prose checkpoint, a
# nonexistent evidence path, an objective path never written, and a
# file only touched — because the default gate CHECK:true + >=1
# checkpoint with evidence (the agent's own prose) counted as
# verification. Live: 318/331 verified_completion had only the
# default gate.
#
# New rule: verified_completion ONLY when the independent postcheck
# passes — the real state is re-read by the mechanism, not the
# agent's claim:
# (a) a STRONG gate passes: an evidence-file gate (content re-read +
# scored in evaluate_task_gates) or a non-trivial shell CHECK the
# arbiter re-runs; `true`/echo gates and synthetic gates
# (deferred/declared/integrity) are NOT independent evidence; or
# (b) an artifact cited by checkpoint/complete evidence is re-read
# here: the file exists, is fresh (mtime >= task start - tolerance),
# has substantive content, is not a copy of another task's evidence,
# and changed from the task-start baseline when a baseline exists.
# Without that the task may still close, but its honest terminal is
# reconciled_completion (recorded done, not independently verified)
# and there is no success lesson. Evidence citing a local path that
# does NOT EXIST is refused by complete (a fake artifact claim),
# except in a deletion context.
# ---------------------------------------------------------------------------

_TRIVIAL_CHECK_RE = re.compile(
    r"^\s*(true|:|exit\s+0|echo\b[^|;&]*|printf\b[^|;&]*)\s*$", re.IGNORECASE
)
_SYNTHETIC_GATE_MARKERS = (
    "(enforced:",
    "deferred work covered",
    "declared phases finished",
    "gates integrity",
    "waiting for user",
    "menunggu user",  # legacy gate name in old ledgers
)


def is_trivial_check(check):
    """A CHECK that always passes without reading any state."""
    return bool(_TRIVIAL_CHECK_RE.match(check or ""))


def _is_strong_gate_result(result):
    if not result.get("passed"):
        return False
    name = result.get("name") or ""
    if name == DEFAULT_CHECKPOINT_GATE:
        return False
    if any(marker in name for marker in _SYNTHETIC_GATE_MARKERS):
        return False
    if name.startswith(EVIDENCE_GATE_PREFIX) or name.startswith("evidence covers:"):
        return True
    return not is_trivial_check(result.get("check") or "")


# Local-path extraction from evidence text — the same rule as
# executor._iter_evidence_paths (only what looks like a local
# filesystem path; URLs + short segments excluded; in doubt -> skip).
_PC_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_PC_ABS_PATH_RE = re.compile(r"/(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]*")
_PC_TILDE_PATH_RE = re.compile(r"~/(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]*")
_PC_LOCAL_PREFIXES = ("/home/", "/tmp/", "~/")
_PC_LOCAL_EXTS = (".md", ".txt", ".json")


def _pc_looks_local(cand):
    if cand.startswith(_PC_LOCAL_PREFIXES):
        return True
    low = cand.lower()
    if any(ext in low for ext in _PC_LOCAL_EXTS):
        return True
    return "vault/" in cand


def _pc_short_segments(cand):
    parts = [p for p in cand.split("/") if p not in ("", "~", ".")]
    if not parts:
        return True
    if any("." in p for p in parts):
        return False
    return all(len(p) <= 2 for p in parts)


def unwrap_wrapped_paths(text):
    """Rejoin a path cut by model line wrapping
    (".../browser-\\ntools/receipts/x.json" — measured live: a
    complete was refused because a receipt path was cut at the
    hyphen). Only when the character before the hyphen is a path
    character and the next line starts with a path character."""
    return re.sub(
        r"([A-Za-z0-9_.\-/])-\s*\n\s*(?=[A-Za-z0-9_.\-/])",
        r"\1-",
        text or "",
    )


def iter_cited_local_paths(text):
    """Local-path candidates cited by evidence text (in order)."""
    seen = []
    body = _PC_URL_RE.sub(" ", unwrap_wrapped_paths(text))
    for cand in _PC_TILDE_PATH_RE.findall(body):
        cand = cand.rstrip(".,;:!?)\"'”’")
        if (
            cand
            and _pc_looks_local(cand)
            and not _pc_short_segments(cand)
            and cand not in seen
        ):
            seen.append(cand)
    body = _PC_TILDE_PATH_RE.sub(" ", body)
    for cand in _PC_ABS_PATH_RE.findall(body):
        cand = cand.rstrip(".,;:!?)\"'”’")
        if not cand or cand == "/":
            continue
        if _pc_looks_local(cand) and not _pc_short_segments(cand) and cand not in seen:
            seen.append(cand)
    return seen


_WRITE_INTENT_RE = re.compile(
    r"\b(tulis|tuliskan|simpan|buatkan|buat|catat|catatkan|perbarui|"
    r"write|save|create|update)\b",
    re.IGNORECASE,
)
_DEST_PREFIX_RE = re.compile(r"(ke|di|pada|to|into|berkas|file)\s+`?$", re.IGNORECASE)
_REL_FILE_RE = re.compile(
    r"\b(?:berkas|file)\s+`?([A-Za-z0-9_.\-/]+\.(?:md|txt|json|csv))`?",
    re.IGNORECASE,
)


def derive_evidence_paths(objective):
    """Artifact paths that can be derived from the objective.

    Autostart never supplies evidence_paths, so even a task whose
    objective names an explicit destination file only got a `true`
    gate (battery). Conservative derivation: only when the objective
    intends to WRITE and the path is destination-shaped (preceded by
    ke/di/pada/berkas/file/to/into) or the relative "berkas X.md"
    pattern. An input path merely named for reading is not a gate.
    """
    text = objective or ""
    if not _WRITE_INTENT_RE.search(text):
        return []
    out = []
    for cand in iter_cited_local_paths(text):
        idx = text.find(cand)
        before = text[max(0, idx - 40) : idx] if idx >= 0 else ""
        if (
            _DEST_PREFIX_RE.search(before.rstrip()) or "berkas" in before.lower()
        ) and cand not in out:
            out.append(cand)
    # The relative "berkas X.md" pattern is DELIBERATELY not derived:
    # historical fixtures // + the risk of an input file merely
    # named. A relative artifact can still be verified via an
    # absolute-path citation in checkpoint/complete evidence
    # (postcheck re-read).
    return out[:4]


def receipts_dir():
    """Directory holding browser-mechanism receipts (ambient-browser MCP).

    Form/click-verified receipts are artifacts written by the
    mechanism, not agent prose, so postcheck must be able to resolve
    a receipt the agent cited by bare filename. MAYO_RECEIPTS_DIR
    overrides the default ~/.local/share/browser-tools/receipts.
    """
    env = os.environ.get("MAYO_RECEIPTS_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "share" / "browser-tools" / "receipts"


def receipt_verdict(path):
    """(is_receipt, ok, reason) for a file in the receipts directory.
    form-verified is valid only when submitted + every readback
    matches; click-verified only when a check is true. An invalid
    receipt must NOT become a verified artifact."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, False, "receipt JSON unreadable"
    kind = data.get("kind") if isinstance(data, dict) else None
    if kind == "form-verified":
        if not data.get("submitted"):
            return True, False, "form receipt submitted=false"
        readback = data.get("readback") or []
        if readback and not all(
            isinstance(r, dict) and r.get("match") for r in readback
        ):
            return True, False, "form receipt readback not all matching"
        return True, True, "form receipt submitted+readback match"
    if kind == "click-verified":
        checks = data.get("checks") or {}
        if isinstance(checks, dict) and any(checks.values()):
            return True, True, "click receipt check passed"
        return True, False, "click receipt without a passing check"
    return False, False, ""


def postcheck_completion(
    task,
    results,
    checkpoint_evidence_texts=None,
    complete_evidence="",
    cwd=None,
    evidence_context=None,
    min_content_chars=None,
):
    """Independent postcheck: -> {verified, strong_gates, artifacts,
    missing_cited, reasons}. Purely reads state (files on disk + gate
    results the arbiter already re-ran); writes nothing."""
    strong = [r["name"] for r in (results or []) if _is_strong_gate_result(r)]
    artifacts = []
    missing = []
    reasons = []
    effective_cwd = cwd or resolve_workspace()
    created_at = (task or {}).get("created_at") or 0
    baseline = {}
    try:
        baseline = (
            json.loads((task or {}).get("contract_json") or "{}").get(
                "evidence_baseline"
            )
            or {}
        )
    except (ValueError, AttributeError):
        baseline = {}
    cited = []
    for blob in list(checkpoint_evidence_texts or []) + [complete_evidence or ""]:
        for cand in iter_cited_local_paths(blob):
            if cand not in cited:
                cited.append(cand)
    # A cited relative filename ("r10-v3-jepang.md 2837 byte") is
    # also an artifact that can be re-read from the workspace — but
    # only when it really exists; a missing one is ignored (too noisy
    # for a missing_cited refusal, unlike an absolute path).
    for blob in list(checkpoint_evidence_texts or []) + [complete_evidence or ""]:
        for cand in re.findall(
            r"\b([A-Za-z0-9_][A-Za-z0-9_.\-]*\.(?:md|txt|json|csv))\b", blob or ""
        ):
            if cand in cited or "/" in cand:
                continue
            if resolve_evidence_path(cand, effective_cwd).is_file():
                cited.append(cand)
            elif (receipts_dir() / cand).is_file():
                # a bare receipt name cited by the agent resolves
                # to the mechanism's receipts directory.
                cited.append(str(receipts_dir() / cand))
    for cand in cited:
        import os

        path = resolve_evidence_path(os.path.expanduser(cand), effective_cwd)
        if path.is_dir():
            continue
        if not path.is_file():
            missing.append(cand)
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            missing.append(cand)
            continue
        if created_at and mtime < created_at - EVIDENCE_FRESHNESS_TOLERANCE_S:
            reasons.append(f"cited artifact stale (pre-task): {cand}")
            continue
        _base = baseline.get(cand)
        base_hash = _base.get("sha") if isinstance(_base, dict) else _base
        if isinstance(_base, dict) and (_base.get("mtime") or 0) >= (
            created_at - EVIDENCE_FRESHNESS_TOLERANCE_S
        ):
            base_hash = None
        if base_hash:
            try:
                if canonical_file_sha256(path) == base_hash:
                    reasons.append(f"cited artifact unchanged from baseline: {cand}")
                    continue
            except OSError:
                continue
        scored = score_evidence_file(
            path,
            min_chars=(
                min_content_chars if min_content_chars is not None else MIN_NON_WS_CHARS
            ),
            other_task_hashes=evidence_context,
        )
        if not scored["ok"]:
            reasons.append(
                f"cited artifact not substantive: {cand} ({scored['reason']})"
            )
            continue
        # a file in the receipts directory must pass the receipt
        # verdict; a failed receipt (submitted=false/readback
        # mismatch) is not evidence.
        try:
            _in_receipts = path.resolve().parent == receipts_dir().resolve()
        except OSError:
            _in_receipts = False
        if _in_receipts:
            _is_rcpt, _rcpt_ok, _rcpt_reason = receipt_verdict(path)
            if _is_rcpt and not _rcpt_ok:
                reasons.append(f"cited receipt invalid: {cand} ({_rcpt_reason})")
                continue
            if _is_rcpt:
                reasons.append(f"valid mechanism receipt: {cand} ({_rcpt_reason})")
        artifacts.append(cand)
    verified = bool(strong or artifacts)
    if strong:
        reasons.append(
            "strong gate passed (state re-read by the arbiter): " + "; ".join(strong)
        )
    if artifacts:
        reasons.append(
            "cited artifact re-read fresh+substantive: " + "; ".join(artifacts)
        )
    if not verified:
        reasons.append(
            "no strong gate / re-readable artifact — "
            "the completion claim is backed only by agent prose checkpoints"
        )
    return {
        "verified": verified,
        "strong_gates": strong,
        "artifacts": artifacts,
        "missing_cited": missing,
        "reasons": reasons,
    }
