"""Shim: the canonical ``mayo_text`` lives in ``plugins/mayo-memory/``.

This file used to be a byte-identical copy of
``plugins/mayo-memory/mayo_text.py``; a fix in one copy never reached
the other. It now only reloads the canonical module via ``importlib``
from its file path (the same pattern ``audit_cli.py`` in this plugin
uses to load sibling modules) and re-exports all its names, so
``from.mayo_text import normalize_token`` in ``session_inject.py``
keeps working unchanged and function object identity is preserved
(``inj_mod.normalize_token is text_mod.normalize_token``).

Why not ``plugins/_shared/``: plugin directory names contain hyphens
and cannot be imported as packages (``plugins.mayo-memory`` is not
valid), and there is no existing cross-plugin import pattern besides
core Hermes modules. Loading by file path relative to ``__file__``
works in all three contexts: repo unit tests, the live deploy (both
plugins side by side in ``profiles/mayo/plugins/``), and standalone.

If the canonical file is not found, importing this module FAILS LOUD
(``FileNotFoundError`` naming the path searched) — it never silently
falls back to an old copy, because there is no old copy anymore.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_CANONICAL = Path(__file__).resolve().parent.parent / "mayo-memory" / "mayo_text.py"

if not _CANONICAL.is_file():
    raise FileNotFoundError(
        "canonical mayo_text not found: "
        f"{_CANONICAL} — mayo-observe and mayo-memory must sit "
        "side by side in plugins/."
    )

_spec = importlib.util.spec_from_file_location("mayo_memory_mayo_text", _CANONICAL)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"cannot load {_CANONICAL}")
_canonical = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _canonical
_spec.loader.exec_module(_canonical)

# Re-export ALL canonical names (public + private) so object
# identity holds: from .mayo_text import X is the canonical X.
globals().update({k: v for k, v in vars(_canonical).items() if not k.startswith("__")})

__all__ = [k for k in globals() if not k.startswith("_") and k != "annotations"]
