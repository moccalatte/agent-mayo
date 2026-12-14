"""Settings for mayo-executor.

Read once at register time from ``plugins.entries.mayo-executor.settings``
(via ``ctx.get_config``); module toggles decide which tools/hooks register.
Changing a toggle needs a restart/reload — that is the Hermes standard.
Defaults are frugal: the watchdog only speaks when there is something to
say, and persistence is gated on the mayo-observe approval plugin
unless the explicit test override is set.
"""

from __future__ import annotations

DEFAULTS = {
    "modules.goal": True,
    "modules.watchdog": True,
    "modules.state": True,
    "goal.max_turns": 20,
    "goal.min_task_chars": 500,
    "watchdog.soft_after_stale": 2,
    "watchdog.hard_after_stale": 4,
    "watchdog.deadman_seconds": 1800,
    "watchdog.breaker_after_identical_failures": 3,
    "handoff.ttl_seconds": 1800,
    "gates.require_f3": True,
    "gates.f3_test_override": False,
    "lessons.enabled": True,
    "evidence.min_content_chars": 20,
    "confirm_token.ttl_seconds": 600,
    # the profile's explicit workspace. "" = derive it
    # from plugin-data (old behaviour); env MAYO_WORKSPACE is only
    # a deprecated fallback (see gates.resolve_workspace).
    "workspace.path": "",
    # each mechanism can be switched on/off per module.
    "loopbreak.enabled": True,
    "loopbreak.after_identical_blocks": 3,
    "loopbreak.after_tool_blocks": 10,
    "loopbreak.session_budget": 50,
    "autostart.enabled": True,
    "autostart.min_length": 60,
    "grantstall.enabled": True,
    # Pending grant requests expire after this many seconds
    # (bookkeeping only, never a grant). 0 disables expiry.
    "grant_request.ttl_seconds": 604800,
    "d32.enabled": True,
}


class Settings:
    """Thin wrapper over ctx.get_config with typed defaults."""

    def __init__(self, ctx=None, overrides=None):
        self._ctx = ctx
        self._overrides = dict(overrides or {})

    def get(self, key, default=None):
        if key in self._overrides:
            return self._overrides[key]
        if self._ctx is not None:
            try:
                return self._ctx.get_config(key, DEFAULTS.get(key, default))
            except Exception:
                pass
        return DEFAULTS.get(key, default)

    def __getattr__(self, name):
        # settings.modules_goal style access is not used; keep it simple.
        raise AttributeError(name)

    # -- typed accessors -------------------------------------------------
    @property
    def goal_on(self):
        return bool(self.get("modules.goal", True))

    @property
    def watchdog_on(self):
        return bool(self.get("modules.watchdog", True))

    @property
    def state_on(self):
        return bool(self.get("modules.state", True))

    @property
    def max_turns(self):
        return int(self.get("goal.max_turns", 20))

    @property
    def min_task_chars(self):
        return int(self.get("goal.min_task_chars", 500))

    @property
    def soft_after_stale(self):
        return int(self.get("watchdog.soft_after_stale", 2))

    @property
    def hard_after_stale(self):
        return int(self.get("watchdog.hard_after_stale", 4))

    @property
    def deadman_seconds(self):
        return int(self.get("watchdog.deadman_seconds", 1800))

    @property
    def breaker_after(self):
        return int(self.get("watchdog.breaker_after_identical_failures", 3))

    @property
    def handoff_ttl_seconds(self):
        return int(self.get("handoff.ttl_seconds", 1800))

    @property
    def require_f3(self):
        return bool(self.get("gates.require_f3", True))

    @property
    def f3_test_override(self):
        return bool(self.get("gates.f3_test_override", False))

    @property
    def lessons_on(self):
        """the lesson bridge: pre-task lookup + post-task recording via mayo-observe."""
        return bool(self.get("lessons.enabled", True))

    @property
    def min_content_chars(self):
        # minimum non-space characters in an evidence file.
        return int(self.get("evidence.min_content_chars", 20))

    @property
    def confirm_token_ttl_seconds(self):
        # lifetime of a cross-session abandon confirmation token.
        return int(self.get("confirm_token.ttl_seconds", 600))

    @property
    def workspace_path(self):
        """0.1.9: explicit workspace from plugin config.

        "" (default) = unset — resolve_workspace derives it
        from plugin-data or uses env MAYO_WORKSPACE (deprecated).
        A non-empty value always wins over the env."""
        return str(self.get("workspace.path", "") or "").strip()

    # -- 0.1.8 each mechanism can be switched on/off ------
    @property
    def loopbreak_on(self):
        """: stop deterministic repeats of blocked
        calls (even without a task)."""
        return bool(self.get("loopbreak.enabled", True))

    @property
    def autostart_on(self):
        """: auto-start a task on a vague instruction."""
        return bool(self.get("autostart.enabled", True))

    @property
    def autostart_min_length(self):
        return int(self.get("autostart.min_length", 60))

    @property
    def grantstall_on(self):
        """: do not stall waiting for a grant (record + inject
        'work on something else / report clearly')."""
        return bool(self.get("grantstall.enabled", True))

    @property
    def grant_request_ttl_seconds(self):
        return int(self.get("grant_request.ttl_seconds", 604800))

    @property
    def d32_on(self):
        """: answers about dates must state the date."""
        return bool(self.get("d32.enabled", True))
