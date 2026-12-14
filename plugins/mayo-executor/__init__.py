"""mayo-executor — execution engine for the Mayo agent.

One plugin, three modules, each toggleable via
``plugins.entries.mayo-executor.settings.modules.<goal|watchdog|state>``:

- goal: automatic trigger on top of the BUILT-IN goal machine (judge,
  completion contract, quality gates, 20-turn budget). Intake gate ->
  task + contract + GATES.md -> built-in goal set programmatically.
- watchdog: evidence-based stall detection (never a timer tick), dead
  man's switch, two-tier escalation, circuit breaker, hash-chained ledger.
- state: the plugin's OWN SQLite (plugin-data dir, never state.db):
  task graph, per-phase checkpoints, request-id dedup,
  acked handoffs, 4 terminal states.

Persistence gate (hard): task state is not persisted until the
mayo-observe approval plugin is active, unless the explicit test override
``gates.f3_test_override`` is set — every ledger entry under the
override is tagged `F3-OVERRIDE`.
"""

import logging

from .config import Settings
from .executor import Executor
from .hooks import Hooks
from .store import Store
from .tools import SCHEMAS, make_handlers
from .watchdog import Watchdog

logger = logging.getLogger(__name__)

# NOTE: the mayo-executor skill does NOT live here anymore.
# It is a profile-level skill at <repo>/skills/mayo-executor/SKILL.md,
# installed to ~/.hermes/profiles/mayo/skills/mayo-executor/ like
# mayo-memory-discipline / mayo-session-search / mayo-curator.
# The plugin-side skill registration was removed: it only registered
# the namespaced name `mayo-executor:mayo-executor`, which
# skill_view('mayo-executor') never finds (proven live 3x,
# the design notes). Do NOT re-add it — deploy the repo skill to the
# profile skills dir instead.


def register(ctx):
    settings = Settings(ctx)
    store = Store(grant_request_ttl_seconds=settings.grant_request_ttl_seconds)
    executor = Executor(settings=settings, store=store, ctx=ctx)
    watchdog = Watchdog(settings, store=store, executor=executor)
    hooks = Hooks(executor, watchdog, settings)

    # -- tools (goal + state modules) ------------------------------------
    if settings.goal_on or settings.state_on:
        handlers = make_handlers(executor, watchdog)
        for name, schema in SCHEMAS.items():
            if name == "mayo_watchdog_check" and not settings.watchdog_on:
                continue
            ctx.register_tool(
                name=name,
                toolset="mayo_executor",
                schema=schema,
                handler=handlers[name],
            )

    # -- hooks -------------------------------------------------------------
    if settings.goal_on or settings.state_on:
        ctx.register_hook("pre_llm_call", hooks.pre_llm_call)
        ctx.register_hook("post_llm_call", hooks.post_llm_call)
        ctx.register_hook("pre_verify", hooks.pre_verify)
        ctx.register_hook("on_session_start", hooks.on_session_start)
    if settings.state_on:
        ctx.register_hook("post_tool_call", hooks.post_tool_call)
    if settings.watchdog_on and settings.state_on:
        ctx.register_hook("pre_tool_call", hooks.pre_tool_call)

    # -- CLI -----------------------------------------------------------------
    try:
        from .cli import _handle, _setup_argparse

        ctx.register_cli_command(
            name="mayo-executor",
            help="Inspect the Mayo execution engine (status/watchdog/ledger/gates)",
            setup_fn=_setup_argparse,
            handler_fn=_handle,
        )
    except Exception as exc:
        logger.warning("mayo-executor: CLI registration failed: %s", exc)

    # -- slash command (manual fallback; automatic trigger is default) --
    def _handle_mayo_status(raw_args):
        try:
            task_id = (raw_args or "").strip()
            status = executor.status(task_id=task_id)
            task = status.get("task")
            if not task:
                open_tasks = status.get("open_tasks") or []
                if not open_tasks:
                    return "mayo-executor: no open tasks."
                lines = [
                    f"- {t['id']}: {t['objective']} ({t['status']})" for t in open_tasks
                ]
                return "Open tasks:\n" + "\n".join(lines)
            phases = "\n".join(
                f"- {p['name']}: {p['status']}" for p in status["phases"]
            )
            return (
                f"Task {task['id']}: {task['objective']}\n"
                f"status={task['status']} terminal={task['terminal_state']} "
                f"stale={task['stale_count']} escalation={task['escalation']}\n"
                f"gates: {task['gates_path']}\n"
                f"phases:\n{phases or '(none)'}"
            )
        except Exception as exc:
            return f"mayo-executor status failed: {exc}"

    try:
        ctx.register_command(
            "mayo-status",
            _handle_mayo_status,
            description="Show the active Mayo executor task",
        )
    except Exception as exc:
        logger.warning("mayo-executor: slash registration failed: %s", exc)
