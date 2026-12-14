"""Evidence-based watchdog.

Heartbeat means evidence, not a timer: a task is alive
only when its evidence counter advances, an output file changes, or its
phase changes. A tick with no new evidence is a stale tick — never proof
of life. "Absence-only = review notice, not a stall verdict" until the
thresholds below are crossed.

Two-tier escalation (thresholds in minutes):
- soft (stale >= soft_after_stale): diagnosis — the next turn's
  pre_llm_call injection tells the model to diagnose from its last
  output and pivot (a forced pivot changes a structural constraint,
  not a tactical parameter).
- hard (stale >= hard_after_stale): pause the built-in goal, flag the
  human, mark the task blocked. Never silently restart work.

Dead man's switch: no evidence for deadman_seconds (default 2x a normal
task's expected gap, 1800s) -> tripped, ledger entry, task flagged.

Circuit breaker: N consecutive failures of the IDENTICAL tool call
(same tool + same args signature) trip the breaker; pre_tool_call then
BLOCKS that exact call until progress (a checkpoint) resets it. A retry
must change something — never repeat an identical command.
"""

from __future__ import annotations

import hashlib
import json
import time

from .executor import PLUGIN_VERSION
from .store import Store


def args_signature(tool, args):
    """Stable signature of a tool call. Volatile keys are excluded so a
    retry that only changes a timestamp does not dodge the breaker — and
    a retry that changes a real argument DOES get a fresh signature."""
    volatile = {"timestamp", "ts", "_ts", "request_id", "nonce"}
    clean = {k: v for k, v in (args or {}).items() if k not in volatile}
    blob = json.dumps({"tool": tool, "args": clean}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


class Watchdog:
    def __init__(self, settings, store=None, executor=None):
        self.settings = settings
        self._store = store
        self.executor = executor

    @property
    def store(self):
        if self._store is None:
            self._store = Store()
        return self._store

    def evaluate(self, task_id=None):
        """One deterministic evaluation pass. No model call. Returns a
        report dict; side effects (ledger, escalation, goal pause) are
        recorded in the store."""
        now = time.time()
        tasks = [self.store.get_task(task_id)] if task_id else self.store.open_tasks()
        tasks = [t for t in tasks if t]
        report = {"checked_at": now, "tasks": []}
        for task in tasks:
            report["tasks"].append(self._evaluate_one(task, now))
        return report

    def _evaluate_one(self, task, now):
        s = self.settings
        tid = task["id"]
        entry = {
            "task_id": tid,
            "objective": task["objective"][:100],
            "status": task["status"],
            "actions": [],
        }

        # -- evidence delta ------------------------------------------------
        new_evidence = task["evidence_count"] - task["last_watchdog_evidence"]
        if new_evidence > 0:
            stale = 0
            entry["actions"].append(f"evidence +{new_evidence} — alive")
        else:
            stale = task["stale_count"] + 1
            entry["actions"].append(f"stale tick #{stale} (no new evidence)")
        self.store.update_task(
            tid,
            stale_count=stale,
            last_watchdog_at=now,
            last_watchdog_evidence=task["evidence_count"],
        )
        entry["stale_count"] = stale

        # -- dead man's switch ---------------------------------------------
        gap = now - (task["last_evidence_at"] or task["created_at"])
        deadman = gap > s.deadman_seconds and task["status"] == "active"
        entry["seconds_without_evidence"] = int(gap)
        entry["deadman_tripped"] = deadman
        if deadman:
            entry["actions"].append(
                f"DEAD MAN'S SWITCH: no evidence for {int(gap)}s"
                f" (> {s.deadman_seconds}s)"
            )
            self.store.ledger_append(
                "deadman_tripped",
                f"no evidence for {int(gap)}s; task={tid}",
                task_id=tid,
                session_id=task["session_id"],
                plugin_version=PLUGIN_VERSION,
            )

        # -- unacked handoffs ------------------------------------------------
        for h in self.store.pending_handoffs(tid):
            age = now - h["created_at"]
            if age > s.handoff_ttl_seconds:
                entry["actions"].append(
                    f"handoff {h['id']} unacked for {int(age)}s"
                    f" (> TTL {s.handoff_ttl_seconds}s) — Unknown State risk"
                )
                self.store.ledger_append(
                    "handoff_unacked",
                    f"handoff={h['id']} age={int(age)}s to={h['to_profile']}",
                    task_id=tid,
                    session_id=task["session_id"],
                    plugin_version=PLUGIN_VERSION,
                )

        # -- two-tier escalation ---------------------------------------------
        if stale >= s.hard_after_stale or deadman:
            if task["escalation"] != "hard":
                self.store.update_task(tid, status="blocked", escalation="hard")
                if self.executor is not None:
                    self.executor._pause_builtin_goal(
                        task["session_id"],
                        "watchdog hard escalation: no evidence progress",
                    )
                self.store.ledger_append(
                    "escalation_hard",
                    f"stale={stale} deadman={deadman}; goal paused, human flagged",
                    task_id=tid,
                    session_id=task["session_id"],
                    plugin_version=PLUGIN_VERSION,
                )
                entry["actions"].append(
                    "HARD escalation: goal paused, task blocked — human needed"
                )
            entry["escalation"] = "hard"
        elif stale >= s.soft_after_stale:
            if task["escalation"] != "soft":
                self.store.update_task(tid, escalation="soft")
                self.store.ledger_append(
                    "escalation_soft",
                    f"stale={stale}; diagnosis requested",
                    task_id=tid,
                    session_id=task["session_id"],
                    plugin_version=PLUGIN_VERSION,
                )
                entry["actions"].append(
                    "SOFT escalation: diagnose from last output and pivot"
                )
            entry["escalation"] = "soft"
        else:
            entry["escalation"] = task["escalation"]
        return entry

    # -- circuit breaker ------------------------------------------------------
    def note_tool_result(self, task_id, tool, args, ok):
        """Called from post_tool_call. Returns breaker-tripped bool."""
        if not task_id:
            return False
        sig = args_signature(tool, args)
        if ok:
            self.store.record_success_reset(task_id, tool)
            return False
        n = self.store.record_failure(task_id, tool, sig)
        if n >= self.settings.breaker_after:
            state = self.store.breaker_state(task_id, tool, sig)
            if not state["breaker_tripped"]:
                self.store.trip_breaker(task_id, tool, sig)
                task = self.store.get_task(task_id)
                self.store.ledger_append(
                    "breaker_tripped",
                    f"tool={tool} sig={sig} identical_failures={n}",
                    task_id=task_id,
                    session_id=task["session_id"] if task else "",
                    plugin_version=PLUGIN_VERSION,
                )
            return True
        return False

    def breaker_blocks(self, task_id, tool, args):
        """True when this EXACT call is breaker-blocked."""
        if not task_id:
            return False
        sig = args_signature(tool, args)
        return self.store.breaker_state(task_id, tool, sig)["breaker_tripped"]
