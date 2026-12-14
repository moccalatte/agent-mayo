"""Curator tools: read/write the review queue, plus curator status.

Every reply is a JSON string. These tools never write memory and
never edit a skill directly: the only skill write is
``curator_apply`` (guarded apply, requiring an approved candidate),
and even that touches only the managed block of a managed skill. No
``tool_describe`` tool is registered.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import curator as core
from . import evidence as ev
from .curator import ApplyError, CuratorDB


def _plugin_version() -> str:
    """Version from plugin.yaml, the single source of truth.

    A hardcoded status version drifts from the released manifest, so
    it is always read from the file."""
    try:
        text = (Path(__file__).resolve().parent / "plugin.yaml").read_text(
            encoding="utf-8"
        )
    except OSError:
        return "unknown"
    m = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", text, re.MULTILINE)
    return m.group(1) if m else "unknown"


def _ok(payload: dict[str, Any]) -> str:
    return json.dumps({"success": True, **payload}, ensure_ascii=False)


def _err(message: str) -> str:
    return json.dumps({"success": False, "error": message}, ensure_ascii=False)


def _int_arg(params: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(params.get(key, default))))
    except (TypeError, ValueError):
        return default


def _db(paths: dict[str, Path]) -> CuratorDB:
    return CuratorDB(paths["data_dir"] / "curator.db")


def curator_status_handler(paths: dict[str, Path]):
    """Curator status handler, not a tool of its own.

    It backs the curator branch of
    ``routing_status(subsystem=curator)`` from ``__init__.py``, with
    its payload unchanged (``success: True`` and
    ``plugin: "mayo-routing <plugin.yaml version>"``).
    """

    def status(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            db = _db(paths)
            try:
                summary = db.evidence_summary()
                skills = ev.inventory_skills(paths["skills_dir"])
                managed = [s for s in skills if s["provenance"] == "managed"]
                return _ok(
                    {
                        "plugin": f"mayo-routing {_plugin_version()}",
                        "evidence": summary,
                        "skills_total": len(skills),
                        "skills_managed": [s["name"] for s in managed],
                        "skills_external_skipped": len(skills) - len(managed),
                        "note": "Skill-load evidence is not recorded by "
                        "Hermes (checked on 0.23.5; not re-verified on "
                        "v1.0.1); skill use is inferred from tool families.",
                    }
                )
            finally:
                db.close()
        except Exception as exc:  # tool fail-soft
            return _err(str(exc))

    return status


def make_handlers(paths: dict[str, Path]) -> dict[str, Any]:
    def mine(params: dict[str, Any], **kwargs: Any) -> str:
        """Collect session evidence -> new candidates (dry-run
        friendly: writes only the evidence store + queue, changes no
        skill)."""
        try:
            from .cli import run_mine

            created, deduped, summary = run_mine(paths)
            return _ok({"created": created, "deduped": deduped, "evidence": summary})
        except Exception as exc:
            return _err(str(exc))

    def list_candidates(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            db = _db(paths)
            try:
                rows = db.list_candidates(
                    status=params.get("status") or None, kind=params.get("kind") or None
                )
                limit = _int_arg(params, "limit", 20, 1, 100)
                return _ok({"candidates": rows[:limit], "total": len(rows)})
            finally:
                db.close()
        except Exception as exc:
            return _err(str(exc))

    def variants(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            cid = int(params.get("candidate_id", 0))
            db = _db(paths)
            try:
                cand = db.get_candidate(cid)
                if cand is None:
                    return _err(f"candidate {cid} not found")
                if cand["kind"] != "skill_update":
                    return _err(
                        f"candidate kind={cand['kind']!r} has no skill variants"
                    )
                text = ev.read_skill_text(paths["skills_dir"], cand["target"])
                if text is None:
                    return _err(f"SKILL.md {cand['target']} not found")
                vs = core.generate_variants(text, cand)
                return _ok(
                    {
                        "candidate_id": cid,
                        "target": cand["target"],
                        "variants": [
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
                    }
                )
            finally:
                db.close()
        except (TypeError, ValueError):
            return _err("candidate_id must be an integer")
        except Exception as exc:
            return _err(str(exc))

    def apply(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            cid = int(params.get("candidate_id", 0))
            db = _db(paths)
            try:
                out = core.guarded_apply(
                    db,
                    cid,
                    paths["skills_dir"],
                    paths["data_dir"] / "backups",
                    variant_id=params.get("variant_id") or None,
                )
                return _ok(out)
            finally:
                db.close()
        except (TypeError, ValueError):
            return _err("candidate_id must be an integer")
        except ApplyError as exc:
            return _err(str(exc))
        except Exception as exc:
            return _err(str(exc))

    def rollback(params: dict[str, Any], **kwargs: Any) -> str:
        try:
            cid = int(params.get("candidate_id", 0))
            db = _db(paths)
            try:
                return _ok(core.rollback_apply(db, cid))
            finally:
                db.close()
        except (TypeError, ValueError):
            return _err("candidate_id must be an integer")
        except ApplyError as exc:
            return _err(str(exc))
        except Exception as exc:
            return _err(str(exc))

    return {
        "curator_mine": mine,
        "curator_list": list_candidates,
        "curator_variants": variants,
        "curator_apply": apply,
        "curator_rollback": rollback,
    }


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "curator_mine": {
        "name": "curator_mine",
        "description": (
            "Collect the latest session evidence (mayo-observe ledger "
            "+ read-only state.db) and produce new curation candidates "
            "in the review queue. Changes no skill, writes no memory, "
            "no auto-apply."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "curator_list": {
        "name": "curator_list",
        "description": (
            "Show the curator review queue (candidates of kind memory "
            "/ skill_update / skill_new / replay_benchmark / ignore). "
            "Optional status/kind filters. Read-only."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "pending/approved/rejected/applied/rolled_back",
                },
                "kind": {
                    "type": "string",
                    "description": (
                        "memory/skill_update/skill_new/replay_benchmark/ignore"
                    ),
                },
                "limit": {"type": "integer"},
            },
            "required": [],
        },
    },
    "curator_variants": {
        "name": "curator_variants",
        "description": (
            "Generate up to 4 deterministic update variants (no model) "
            "for one skill_update candidate + local safety/quality "
            "scores. Dry-run: changes no file at all."
        ),
        "parameters": {
            "type": "object",
            "properties": {"candidate_id": {"type": "integer"}},
            "required": ["candidate_id"],
        },
    },
    "curator_apply": {
        "name": "curator_apply",
        "description": (
            "GUARDED apply for one approved skill_update candidate: "
            "exact target-hash check, backup + rollback manifest, "
            "SKILL.md validation after apply. REFUSES skill_new "
            "(generated-skill gate), memory, replay_benchmark, and "
            "targets that are not managed skills."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "candidate_id": {"type": "integer"},
                "variant_id": {
                    "type": "string",
                    "description": (
                        "optional: "
                        "v1-note/v2-note-example/v3-note-antipattern/"
                        "v4-note-pointer; empty = the winner"
                    ),
                },
            },
            "required": ["candidate_id"],
        },
    },
    "curator_rollback": {
        "name": "curator_rollback",
        "description": (
            "Restore the target SKILL.md to one candidate's last apply "
            "manifest backup content (post-apply hash check first)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"candidate_id": {"type": "integer"}},
            "required": ["candidate_id"],
        },
    },
}

# Tools this plugin exposes, for policy registration. No
# tool_describe tool is registered.
EXPOSED_TOOLS = list(TOOL_SCHEMAS)
