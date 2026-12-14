"""Auto-start / engagement trigger for vague instructions.

Root cause: on vague prompts the agent started
a task in only 1/8-2/8 runs — it did the work by hand (``write_file``)
and never called ``mayo_task_start``, so the task machinery
(watchdog, breaker, receipt gate, lessons) never engaged. The intake
injection (``PROTOCOL_BLOCK``) fires only for long/complex messages
(>= 500 chars or >= 3 markers) and is advisory — the model may ignore
it.

This module adds a DETERMINISTIC trigger: when a turn with no active
task carries a message that looks like a vague instruction to DO
something, the hook auto-creates the task (``Executor.start_task``)
and tells the model the task already exists. The model no longer has
to decide to start — it only has to work the task.

Detector (conservative by design — a false start pollutes the ledger
with a junk task, so the bar is an action verb PLUS a second signal):
- the message carries >= 1 action marker (ID/EN imperative verb), AND
- (length >= 60 chars OR >= 2 markers OR a multi-part marker), AND
- NOT a memory write (``Ingat:...``), NOT a correction (``Ralat:``),
  NOT a slash command, NOT pure small talk, NOT a pure recall
  question (no action marker — e.g. "Les pianoku kapan?" never fires).

What it deliberately does NOT do: it never fires on "Ingat:" /
"Ralat:" setup turns (those are single memory operations, not tasks),
and it never re-fires while a task is active (the active-task branch
owns those turns). Auto-start is also idempotent at the store level: ``start_task``
dedups on identical objective, so a repeated instruction resumes the
task instead of duplicating it. A repeated instruction in a NEW session ADOPTS the
predecessor's open task (ownership transfers to the caller first,
ledger ownership_transferred) — the id presented is then the caller's
own, never a foreign id without transfer.
"""

from __future__ import annotations

import re

# Imperative / request verbs — an instruction to DO something.
# Word-boundary matched, so "kubuat" does not match "buat" and
# "membahas" does not match "bahas"-style false friends.
ACTION_MARKERS = (
    # Indonesian
    "tolong",
    "siapin",
    "siapkan",
    "beresin",
    "bereskan",
    "buatin",
    "buatkan",
    "buat",
    "bikin",
    "cari",
    "carikan",
    "kumpulkan",
    "susun",
    "rangkum",
    "ringkas",
    "catat",
    "cek",
    "telusuri",
    "atur",
    "rencanakan",
    "lanjutkan",
    "tentukan",
    "rapikan",
    "bandingkan",
    "tulis",
    "simpan",
    "kerjakan",
    "selesaikan",
    "periksa",
    "hitung",
    "jadwalkan",
    "urus",
    "urusin",
    "bantu",
    "riset",
    "revisi",
    # English
    "prepare",
    "make",
    "create",
    "write",
    "find",
    "search",
    "collect",
    "compare",
    "summarise",
    "summarize",
    "plan",
    "organise",
    "organize",
    "check",
    "list",
    "fix",
    "draft",
    "set up",
    "work out",
    "figure out",
    "sort out",
)

# Signals that the instruction has several parts (a task, not a chat).
MULTI_MARKERS = (
    "semua",
    "tiga",
    "dua",
    "beberapa",
    "sampai",
    "lalu",
    "kemudian",
    "setelah itu",
    "langkah",
    "tahap",
    "all",
    "several",
    "steps",
    "then",
)

_NUMBERED_LIST_RE = re.compile(r"(?m)^\s*\d+[.)]\s+\S")

_SMALL_TALK = frozenset(
    {
        "halo",
        "hai",
        "hi",
        "hello",
        "makasih",
        "terima kasih",
        "oke",
        "ok",
        "siap",
        "baik",
        "selamat pagi",
        "selamat siang",
        "selamat malam",
        "selamat sore",
        "good morning",
        "good afternoon",
        "good evening",
        "thanks",
        "thank you",
        "yes",
        "no",
        "ya",
        "tidak",
    }
)

# A memory write / correction is a single memory operation, not a task.
_MEMORY_PREFIX_RE = re.compile(r"^\s*(ingat|ralat|koreksi)\s*:", re.IGNORECASE)


def _find_markers(text, markers):
    low = text.lower()
    found = []
    for m in markers:
        if re.search(r"\b" + re.escape(m) + r"\b", low):
            found.append(m)
    return found


def looks_like_vague_task(message, min_length=60):
    """-> {"fires": bool, "markers": [...], "multi": [...], "reason": str}.

    ``min_length`` is the single-marker length bar (default 60 chars).
    A message fires when it has an action marker AND (long enough OR a
    second marker OR a multi-part marker OR a numbered list).
    """
    text = message or ""
    if not text.strip():
        return {"fires": False, "markers": [], "multi": [], "reason": "empty message"}
    stripped = text.strip()
    if stripped.startswith("/"):
        return {
            "fires": False,
            "markers": [],
            "multi": [],
            "reason": "slash command, not a task",
        }
    if _MEMORY_PREFIX_RE.match(stripped):
        return {
            "fires": False,
            "markers": [],
            "multi": [],
            "reason": "memory write / correction (Ingat:/Ralat:), not a task",
        }
    if stripped.lower() in _SMALL_TALK:
        return {"fires": False, "markers": [], "multi": [], "reason": "small talk"}
    markers = _find_markers(text, ACTION_MARKERS)
    if not markers:
        return {
            "fires": False,
            "markers": [],
            "multi": [],
            "reason": "no action marker — a question or chat, not a task",
        }
    multi = _find_markers(text, MULTI_MARKERS)
    numbered = bool(_NUMBERED_LIST_RE.search(text))
    if numbered:
        return {
            "fires": True,
            "markers": markers,
            "multi": multi,
            "reason": f"numbered list + markers {markers}",
        }
    if len(markers) >= 2:
        return {
            "fires": True,
            "markers": markers,
            "multi": multi,
            "reason": f"{len(markers)} action markers {markers}",
        }
    if multi:
        return {
            "fires": True,
            "markers": markers,
            "multi": multi,
            "reason": f"marker {markers} + multi-part {multi}",
        }
    if len(text) >= min_length:
        return {
            "fires": True,
            "markers": markers,
            "multi": multi,
            "reason": f"marker {markers} + long message ({len(text)} chars)",
        }
    return {
        "fires": False,
        "markers": markers,
        "multi": multi,
        "reason": "single short action marker — likely a simple request",
    }


AUTOSTART_BLOCK = (
    "[mayo-executor] AUTO-START: this instruction looks like a task, so "
    "a task has ALREADY been started for you via mayo_task_start "
    "(task {task_id}; objective: {objective}). You do NOT need to call "
    "mayo_task_start — work the task instead: break it into phases, "
    "checkpoint each phase with mayo_task_checkpoint (with evidence), "
    "and before claiming done run mayo_gates_check and cite its output. "
    "Verified completion needs an artifact the mechanism can re-read "
    "(cite its path in checkpoint evidence; for browser actions cite "
    "the receipt file path returned by the verified tool) or a strong "
    "gate; prose alone closes as reconciled, not verified. "
    "If the instruction turns out to be trivially answerable without "
    "work, say so and abandon the task honestly with mayo_task_abandon "
    "instead of leaving it open. {date_line}"
)


def autostart_context(task_id, objective, date_line=""):
    return AUTOSTART_BLOCK.format(
        task_id=task_id, objective=(objective or "")[:160], date_line=date_line or ""
    )
