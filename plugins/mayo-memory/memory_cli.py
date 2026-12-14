"""Plugin CLI adapter: ``hermes -p <profile> mayo-memory <subcommand>``.

Same operator path as ``python3 cli.py``, minus the ``--vault`` /
``--db`` flags: both are injected from plugin config (vault from the
plugin settings, database from the profile plugin-data rule), so the
CLI and the tools always write to the same store.
"""

from __future__ import annotations

import argparse

from . import cli as _cli


def _setup_argparse(subparser: argparse.ArgumentParser) -> None:
    """Attach the 21 memory subcommands to the Hermes subparser
    (without --vault/--db)."""
    subs = subparser.add_subparsers(dest="cmd", required=True)
    _cli.add_subcommands(subs)


def _handle(args: argparse.Namespace, vault: str) -> None:
    """Run one subcommand with the vault/DB from plugin config.

    ``vault`` = ``str(_vault())`` from ``register()`` (plugin config,
    deprecated env fallback, default ``~/vault/mayo``). ``db`` is
    always ``None`` so ``resolve_live_db_path()`` picks the live DB —
    the same rule as the tools. Returns None like the
    ``mayo-executor`` CLI: the result (including ``{"ok": false}``)
    has already been printed as JSON by ``cli.run``.
    """
    args.vault = vault
    args.db = None
    _cli.run(args)
