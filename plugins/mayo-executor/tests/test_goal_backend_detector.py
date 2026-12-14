"""Breakage detector for the private-core coupling.

Also covers mark_done, which complete() now calls.

``mayo-executor`` calls the built-in goal machine through
``from hermes_cli.goals import GoalContract, GoalManager`` — an import
the plugin rules forbid, kept as a DOCUMENTED exception (DECISIONS.md)
because no public surface exists: there is no ``ctx.*`` goal API, no
``goal`` tool in ``toolsets.py`` (so ``ctx.dispatch_tool`` cannot reach
it), and ``hermes_cli/goal_command.py:dispatch_goal_command``
itself takes a ``GoalManager`` as its first argument, so the centralised
path does not remove the import either.

This test is the tripwire for that exception. It does NOT run the
executor — it probes the exact internal API surface the executor uses
(import + signatures + in-memory state machine + persistence round-trip)
so a Hermes upgrade that moves/renames/reshapes ``hermes_cli.goals``
fails LOUD here instead of silently degrading the executor to
``"unavailable:..."`` (fail-soft) live.

Run: python3 tests/test_goal_backend_detector.py
        (in the repo; skips when Hermes is not installed)
Staging (after EVERY Hermes upgrade, on the host, where Hermes IS
installed — hermes_cli importable from the installed tree):
        python3 tests/test_goal_backend_detector.py
        exit != 0 => BREAKAGE signal: do not deploy the executor
        onto the new Hermes until the coupling is re-verified.
        exit == 0 => API surface intact for this Hermes version.
        "SKIPPED" => hermes_cli not importable here; the test cannot
        speak — run it where Hermes is installed, do NOT read a skip
        as a pass.

Env:
  MAYO_DETECTOR_HERMES_PATH dir containing the hermes_cli package
        (only needed when Hermes is NOT installed in the standard
        location, e.g. pointing at a vendor checkout in the VM).
  MAYO_DETECTOR_REQUIRE_HERMES=1 fail (instead of skip) when
        hermes_cli cannot be imported — for staging runs where
        Hermes must be present.

The test only ever touches a scratch session id
(``b8-detector-<pid>-<ts>``) and clears its goal in a finally block;
it never touches Mayo's real goal or any other session. Tier 3
(persistence) runs only when a SessionDB is actually available
(``goals._get_session_db`` non-None); in an environment where the
goal state can only live in memory it is reported as SKIP, not failure.
"""

import inspect
import logging
import os
import sys
import time
import contextlib

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"  {'PASS' if cond else 'FAIL'}: {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _load_goals():
    """(goals_module, goal_command_module) or (None, None) + skip reason."""
    try:
        import hermes_cli.goals as goals
        import hermes_cli.goal_command as goal_command

        return goals, goal_command, None
    except ImportError:
        pass
    vendor_path = os.environ.get("MAYO_DETECTOR_HERMES_PATH", "").strip()
    if vendor_path and vendor_path not in sys.path:
        sys.path.insert(0, vendor_path)
        try:
            import hermes_cli.goals as goals
            import hermes_cli.goal_command as goal_command

            return goals, goal_command, None
        except ImportError as exc:
            return (
                None,
                None,
                (
                    "hermes_cli not importable even with MAYO_DETECTOR_HERMES_PATH="
                    f"{vendor_path}: {exc}"
                ),
            )
    return (
        None,
        None,
        (
            "hermes_cli not importable here "
            "(no installed Hermes; set MAYO_DETECTOR_HERMES_PATH "
            "to a checkout, or run on staging)"
        ),
    )


def _param_names(sig, skip_self=True):
    params = list(sig.parameters.values())
    if skip_self and params and params[0].name == "self":
        params = params[1:]
    return [p.name for p in params]


def _run_behavioural_tiers(goals, gm, session_id):
    """Tier 2 (in-memory state machine) + tier 3 (persistence).

    Raises on the first unexpected error — the caller records that as
    one clean FAIL check instead of letting the detector crash, so a
    broken API surface still yields a readable report + exit 1.
    The scratch goal is always cleared (finally), whatever happens.
    """
    GoalContract = goals.GoalContract
    GoalManager = goals.GoalManager
    try:
        check("fresh manager: has_goal() False", gm.has_goal() is False)
        st = gm.set(
            "uji detektor B8",
            max_turns=7,
            contract=GoalContract(
                outcome="o",
                verification="v",
                constraints="c",
                boundaries="b",
                stop_when="s",
            ),
        )
        check(
            "set() -> active, max_turns=7, turns_used=0",
            st.status == "active" and st.max_turns == 7 and st.turns_used == 0,
            f"status={st.status}",
        )
        check(
            "set() keeps the contract",
            st.contract.outcome == "o" and st.contract.stop_when == "s",
        )
        check(
            "after set: has_goal() + is_active()",
            gm.has_goal() is True and gm.is_active() is True,
        )
        gm.add_gate("true")
        check(
            "add_gate('true') -> 1 gate on state",
            len(gm.state.gates) == 1 and gm.state.gates[0].command == "true",
        )
        gm.pause("alasan uji")
        check(
            "pause() -> status paused + reason kept",
            gm.state.status == "paused" and gm.state.paused_reason == "alasan uji",
        )
        check(
            "paused goal still has_goal() but not is_active()",
            gm.has_goal() is True and gm.is_active() is False,
        )
        st2 = gm.resume(reset_budget=True)
        check(
            "resume(reset_budget=True) -> active, turns_used reset to 0",
            st2.status == "active" and st2.turns_used == 0,
            f"status={st2.status} turns={st2.turns_used}",
        )

        # mark_done is the call complete now makes — the goal
        # must reach status done (and stop being active) through it.
        gm.mark_done("uji detektor: tugas selesai")
        check(
            "mark_done(reason) -> status done + last_verdict done",
            gm.state.status == "done"
            and gm.state.last_verdict == "done"
            and gm.state.last_reason == "uji detektor: tugas selesai",
            f"status={gm.state.status}",
        )
        check(
            "done goal: has_goal() False + not is_active() "
            "(done is terminal — has_goal() only counts "
            "active/paused, so a done goal stops continuation)",
            gm.has_goal() is False and gm.is_active() is False,
        )

        # ---- tier 3: persistence round-trip (only if SessionDB exists)
        probe = getattr(goals, "_get_session_db", None)
        db = probe() if callable(probe) else None
        if db is None:
            print(
                "SKIP tier 3 (persistence): no SessionDB available in "
                "this environment — goal state is in-memory only here. "
                "Re-run on staging (real HERMES_HOME) for the full check."
            )
        else:
            gm2 = GoalManager(session_id)
            check(
                "persistence: fresh manager sees the same goal",
                gm2.state is not None
                and gm2.state.status == "done"
                and gm2.has_goal() is False
                and len(gm2.state.gates) == 1
                and gm2.state.contract.outcome == "o",
                f"has_goal={gm2.has_goal()} state={gm2.state}",
            )
    finally:
        with contextlib.suppress(Exception):
            gm.clear()
    check(
        "clear() -> has_goal() False afterwards",
        GoalManager(session_id).has_goal() is False,
    )


def main():
    goals, goal_command, skip_reason = _load_goals()
    if goals is None:
        print(f"SKIPPED: {skip_reason}")
        if os.environ.get("MAYO_DETECTOR_REQUIRE_HERMES") == "1":
            print(
                "MAYO_DETECTOR_REQUIRE_HERMES=1: Hermes must be "
                "importable here — treating skip as FAILURE."
            )
            return 1
        print(
            "This is NOT a pass — run this test where Hermes is "
            "installed (staging, after every Hermes upgrade)."
        )
        return 0

    print(f"hermes_cli.goals loaded from: {goals.__file__}")
    # Keep the "goal not persisted" warnings out of the test output;
    # persistence (or its absence) is asserted explicitly in tier 3.
    logging.getLogger("hermes_cli.goals").setLevel(logging.CRITICAL)

    GoalContract = goals.GoalContract
    GoalManager = goals.GoalManager

    # ---- tier 1: API surface the executor depends on ----------------
    check(
        "GoalContract has the 5 fields executor passes",
        all(
            hasattr(GoalContract(), f)
            for f in (
                "outcome",
                "verification",
                "constraints",
                "boundaries",
                "stop_when",
            )
        ),
    )
    try:
        c = GoalContract(
            **{
                k: "x"
                for k in (
                    "outcome",
                    "verification",
                    "constraints",
                    "boundaries",
                    "stop_when",
                )
            }
        )
        check(
            "GoalContract(**5 executor keys) constructs",
            c.outcome == "x" and c.stop_when == "x",
        )
    except Exception as exc:
        check("GoalContract(**5 executor keys) constructs", False, str(exc))

    for meth in (
        "set",
        "add_gate",
        "pause",
        "resume",
        "has_goal",
        "is_active",
        "clear",
        "mark_done",
    ):
        check(f"GoalManager.{meth} exists", callable(getattr(GoalManager, meth, None)))
    check(
        "GoalManager.state property exists",
        isinstance(getattr(GoalManager, "state", None), property),
    )

    def _sig_or_fail(name, want, detail_fn=None):
        """Signature check that degrades to a clean FAIL (not a crash)
        when the method itself is already gone."""
        meth = getattr(GoalManager, name, None)
        if not callable(meth):
            check(
                f"GoalManager.{name} signature: {want}",
                False,
                "method missing — see existence check above",
            )
            return
        try:
            got = detail_fn(meth)
        except Exception as exc:  # signature probe
            check(f"GoalManager.{name} signature: {want}", False, str(exc))
            return
        check(f"GoalManager.{name} signature: {want}", bool(got))

    sig = inspect.signature(GoalManager.__init__)
    check(
        "GoalManager(session_id) — first arg named session_id",
        _param_names(sig)[0] == "session_id",
    )
    _sig_or_fail(
        "set",
        "set(goal, *, max_turns, contract)",
        lambda m: (
            _param_names(inspect.signature(m)) == ["goal", "max_turns", "contract"]
            and all(
                p.kind == inspect.Parameter.KEYWORD_ONLY
                for p in list(inspect.signature(m).parameters.values())[2:]
            )
        ),
    )
    _sig_or_fail(
        "resume",
        "resume(*, reset_budget=True)",
        lambda m: (
            _param_names(inspect.signature(m)) == ["reset_budget"]
            and inspect.signature(m).parameters["reset_budget"].default is True
        ),
    )

    def _add_gate_ok(m):
        # Executor calls add_gate(command) only. The first three params
        # must stay; extra params are compatible ONLY when keyword-only
        # with defaults (Hermes v1.0.1 added freeze=None — verified
        # 2026-12-14 on the host, detector REQUIRE=1).
        params = list(inspect.signature(m).parameters.values())[1:]
        if [p.name for p in params[:3]] != [
            "command",
            "timeout_seconds",
            "max_retries",
        ]:
            return False
        return all(
            p.kind == inspect.Parameter.KEYWORD_ONLY
            and p.default is not inspect.Parameter.empty
            for p in params[3:]
        )

    _sig_or_fail(
        "add_gate",
        "add_gate(command, *, timeout_seconds, max_retries[, optional...])",
        _add_gate_ok,
    )
    _sig_or_fail(
        "pause",
        "pause(reason) takes a reason",
        lambda m: "reason" in _param_names(inspect.signature(m)),
    )

    # does NOT remove the import: dispatch_goal_command itself
    # takes a GoalManager as its first argument.
    dg_sig = inspect.signature(goal_command.dispatch_goal_command)
    dg_params = list(dg_sig.parameters.values())
    check(
        "dispatch_goal_command first param is mgr (a GoalManager)",
        dg_params
        and dg_params[0].name == "mgr"
        and "GoalManager" in str(dg_params[0].annotation),
        f"params={[p.name for p in dg_params]}",
    )

    # ---- tier 2+3: behaviour (guarded: a broken API must FAIL the
    # detector cleanly, never crash it mid-run) -----------------------
    session_id = f"b8-detector-{os.getpid()}-{int(time.time())}"
    try:
        gm = GoalManager(session_id)
        _run_behavioural_tiers(goals, gm, session_id)
    except Exception as exc:  # detector must fail clean
        check(
            "detector ran to completion (no mid-run crash)",
            False,
            f"{type(exc).__name__}: {exc}",
        )

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print(
            "FAILED — BREAKAGE SIGNAL: the hermes_cli.goals surface "
            "the executor depends on has changed. Do NOT deploy "
            "mayo-executor onto this Hermes version until the "
            "coupling is re-verified (see DECISIONS.md)."
        )
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    print(
        "Detector GREEN: hermes_cli.goals surface intact for the "
        "executor's use (this Hermes version)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
