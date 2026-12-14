#!/usr/bin/env python3
"""Guidance text pins: distinguish "defer while waiting for the
user" from ``mayo_task_abandon`` (guidance only — no tool behaviour
change).

Background (operator evidence): the agent called
``mayo_task_abandon`` as its LAST tool to "pause" (goal paused
without a verdict, ``turns_used: 0``; the executor task abandoned;
core still IDLE-waiting). That is the agent misusing abandon as a
pause — not a mechanism failure. Before this, no surface explicitly
distinguished the two: the tool description only said "genuinely
stuck with no progress" (the word "stuck" can be read as
"waiting"), and the skill's waiting section never mentioned abandon.

First pass (guidance only):
- The ``mayo_task_abandon`` tool description
  (``plugins/mayo-executor/tools.py``): abandon is ONLY for true
  cancellation; NEVER for pausing/waiting — waiting = checkpoint +
  IDLE, the task stays active.
- The mayo-executor skill, section "Waiting for the user's answer
  mid-task": one bullet "Deferring = checkpoint + IDLE, task stays
  active; abandon is NOT a pause" + a one-sentence negative example
  (no personal detail).

Second pass (the remaining "genuinely stuck" workstream): the
trigger word "stuck" was REMOVED from both abandon surfaces — the
tool description (``tools.py``) AND the per-task instruction
(``executor.py``) — and rewritten with the wait-vs-abandon contrast
in both places. Reason: 7/7 series-A sessions without
``mayo_task_abandon`` (the guidance works), but the phrase
"genuinely stuck" is a latent risk — the agent once misused abandon
as a pause. Executor stayed 0.1.18 (text only, precedent). What was
DELIBERATELY not changed then: ``hooks.py`` (3 occurrences of
"genuinely stuck": PROTOCOL_BLOCK + 2 hook messages) and the
``skills/mayo-executor/SKILL.md`` "When stuck" section — other
surfaces still carrying the trigger word; recorded as an open
finding in the REPORT, not changed silently.

Third pass (follow-up): the SAME rewrite pattern applied to those
four remaining surfaces — PROTOCOL_BLOCK (``hooks.py``), the
RETRACTED message (``hooks.py``), the receipt-gate message
(``hooks.py``), and the "When stuck" section (``SKILL.md``). The
"When stuck" section title MAY stay (a title about general
dead ends, not an abandon trigger) — only the abandon trigger
sentence inside it changed. The receipt-gate message needs special
care: the old phrase was split across two joined string literals
("If genuinely " + "stuck, abandon honestly…") — a one-line grep
does not find it, so the test asserts on the JOINED text, not per
line. ``dates.py`` ("If a fact genuinely…") is NOT about abandon
and was not touched. Executor stayed 0.1.18; the mayo-executor
skill has NO version field in its frontmatter (only name +
description) and none was added.

What was DELIBERATELY not done: change tool behaviour (handler,
gates, thresholds untouched); change ``CORE_ANCHOR`` / other
anchors (anchor total stays net-zero — the tool description +
per-task instruction do not count toward the anchor); change the
``hooks.py`` / ``autostart.py`` hooks that also mention abandon —
other surfaces that could still mislead, recorded as an open
question in the REPORT, not changed silently in that pass.

This test only pins TEXT, not agent behaviour — the deciding live
evidence sits with the operator. Stdlib unittest only:
    python3 plugins/mayo-executor/tests/test_r18_abandon.py
"""

import ast
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_TOOLS = _ROOT / "plugins" / "mayo-executor" / "tools.py"
_EXECUTOR = _ROOT / "plugins" / "mayo-executor" / "executor.py"
_HOOKS = _ROOT / "plugins" / "mayo-executor" / "hooks.py"
_SKILL = _ROOT / "skills" / "mayo-executor" / "SKILL.md"


def _eval_str_node(node) -> str:
    """String value of an AST node: a plain literal, or a JoinedStr
    (f-string) with placeholders filled as ``{...}`` — enough for a
    text pin; placeholder values are irrelevant here. BinOp ``+``
    (joined literals, e.g. the receipt-gate message) is evaluated
    recursively; a Call (e.g. ``"; ".join(failed)``) becomes the
    ``{...}`` placeholder."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_eval_str_node(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return "{...}"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_str_node(node.left) + _eval_str_node(node.right)
    if isinstance(node, ast.Call):
        return "{...}"
    raise AssertionError(f"unexpected string node: {ast.dump(node)}")


def _per_task_instruction() -> str:
    """Per-task instruction from ``executor.py`` (the only Assign to
    ``instruction``), evaluated from the AST without importing."""
    tree = ast.parse(_EXECUTOR.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "instruction":
                    found.append(_eval_str_node(node.value))
    assert len(found) == 1, f"Assign 'instruction' found {len(found)}x"
    instruction = found[0]
    assert "mayo_task_abandon" in instruction
    return instruction


def _executor_version() -> str:
    """PLUGIN_VERSION from executor.py via AST (no import)."""
    tree = ast.parse(_EXECUTOR.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PLUGIN_VERSION":
                    return ast.literal_eval(node.value)
    raise AssertionError("PLUGIN_VERSION not found")


def _abandon_description() -> str:
    """mayo_task_abandon description from SCHEMAS, without importing
    the module (tools.py uses relative imports; ast + literal_eval
    is enough — the same pattern the anchor check uses)."""
    tree = ast.parse(_TOOLS.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "SCHEMAS":
                    schemas = ast.literal_eval(node.value)
                    return schemas["mayo_task_abandon"]["description"]
    raise AssertionError("SCHEMAS / mayo_task_abandon not found")


def _protocol_block() -> str:
    """PROTOCOL_BLOCK from ``hooks.py`` (module Assign, implicit
    concatenation folded by the parser into one Constant)."""
    tree = ast.parse(_HOOKS.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PROTOCOL_BLOCK":
                    return ast.literal_eval(node.value)
    raise AssertionError("PROTOCOL_BLOCK not found")


def _retracted_message() -> str:
    """RETRACTED message (the ``ctx`` Assign containing "RETRACTED"),
    evaluated from the AST without importing the module."""
    tree = ast.parse(_HOOKS.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "ctx":
                    try:
                        text = _eval_str_node(node.value)
                    except AssertionError:
                        continue
                    if "RETRACTED" in text:
                        found.append(text)
    assert len(found) == 1, f"RETRACTED message found {len(found)}x"
    return found[0]


def _receipt_gate_message() -> str:
    """Receipt-gate message from ``hooks.py`` — evaluated from the
    AST as JOINED text (not per line): the old phrase was split
    across two literals ("If genuinely " + "stuck, abandon
    honestly…"), so a per-line assert would not catch it. Take the
    longest joined string containing "Receipt gate"."""
    tree = ast.parse(_HOOKS.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        try:
            text = _eval_str_node(node)
        except AssertionError:
            continue
        if "Receipt gate" in text:
            found.append(text)
    assert found, "Receipt gate message not found"
    return max(found, key=len)


def _skill_when_stuck_section() -> str:
    """The "When stuck" section of SKILL.md (up to the next ## heading)."""
    text = _SKILL.read_text(encoding="utf-8")
    section = text.split("## When stuck", 1)[1]
    return section.split("\n## ", 1)[0]


def _skill_when_stuck_abandon_bullet() -> str:
    """The abandon bullet in the "When stuck" section — the bullet
    starting with "If " and naming ``mayo_task_abandon`` (other
    bullets in the same section also mention abandon, but are not
    this trigger bullet)."""
    flat = " ".join(_skill_when_stuck_section().split())
    for part in flat.split(" - "):
        if part.startswith("If ") and "mayo_task_abandon" in part:
            return part
    raise AssertionError("abandon bullet in the 'When stuck' section not found")


class AbandonToolDescriptionTest(unittest.TestCase):
    """The tool description distinguishes true cancellation vs pause."""

    @classmethod
    def setUpClass(cls):
        cls.desc = _abandon_description()

    def test_abandon_is_only_for_true_cancellation(self):
        self.assertIn("Abandon ONLY cancels a task that is truly", self.desc)
        self.assertIn("the user asked to cancel it", self.desc)
        self.assertIn("it is no longer wanted", self.desc)
        self.assertIn("or it is replaced", self.desc)

    def test_abandon_never_for_pause_or_wait(self):
        self.assertIn("NEVER use abandon to pause or wait", self.desc)
        self.assertIn("to wait, checkpoint with mayo_task_checkpoint", self.desc)
        self.assertIn("return to IDLE via core_phase", self.desc)
        self.assertIn("the task stays active", self.desc)

    def test_old_load_bearing_phrases_still_present(self):
        # The addition must not delete the old teaching: honest, not
        # a fake done, only your own session's tasks. (The phrase
        # "genuinely stuck with no progress" is ALREADY removed — see
        # TriggerPhraseRemovedTest below; do not bring it back.)
        self.assertIn("End a task HONESTLY", self.desc)
        self.assertIn("never as a fake done", self.desc)
        self.assertIn("Only abandon tasks from YOUR OWN session", self.desc)
        self.assertIn("confirm_other_session", self.desc)

    def test_no_anchor_constant_in_tools(self):
        # Net-zero guard: tools.py carries no *ANCHOR* constant —
        # tool descriptions do not count toward the anchor total.
        src = _TOOLS.read_text(encoding="utf-8")
        self.assertNotIn("ANCHOR", src)


class TriggerPhraseRemovedTest(unittest.TestCase):
    """The trigger word "stuck" is gone from BOTH abandon surfaces
    (tool description + per-task instruction); the
    abandon-for-a-dead-end meaning + wait-vs-abandon contrast are
    stated in both places."""

    @classmethod
    def setUpClass(cls):
        cls.desc = _abandon_description()
        cls.instruction = _per_task_instruction()

    def test_tool_description_has_no_stuck_trigger(self):
        # "genuinely stuck" (and any "stuck") must not appear — this
        # is the word the agent read as "waiting".
        self.assertNotIn("genuinely stuck", self.desc)
        self.assertNotIn("stuck", self.desc)

    def test_tool_description_new_dead_end_wording(self):
        self.assertIn("truly over", self.desc)
        self.assertIn("the user cancelled it", self.desc)
        self.assertIn("it is no longer wanted", self.desc)
        self.assertIn("dead end with no possible way forward", self.desc)

    def test_tool_description_wait_contrast_kept(self):
        self.assertIn("NEVER use abandon to pause or wait", self.desc)
        self.assertIn("to wait, checkpoint with mayo_task_checkpoint", self.desc)
        self.assertIn("the task stays active", self.desc)

    def test_per_task_instruction_has_no_stuck_trigger(self):
        self.assertNotIn("genuinely stuck", self.instruction)
        self.assertNotIn("stuck", self.instruction)

    def test_per_task_instruction_new_dead_end_wording(self):
        self.assertIn(
            "cancelled or has reached a dead end with no possible way forward",
            self.instruction,
        )
        self.assertIn(
            "call mayo_task_abandon with the reason instead of guessing",
            self.instruction,
        )

    def test_per_task_instruction_wait_contrast(self):
        self.assertIn("Never abandon to pause or wait for the user", self.instruction)
        self.assertIn("checkpoint and return to IDLE instead", self.instruction)

    def test_executor_version_unchanged(self):
        # Text only (precedent): executor stayed 0.1.18 in that pass.
        # 0.1.18 -> 0.1.19 (checkpoint tool contract change).
        # 0.1.19 -> 0.1.20 (objective dedup contract + warning path).
        self.assertEqual(_executor_version(), "0.1.29")


class TriggerPhraseRemovedSurfacesTest(unittest.TestCase):
    """The trigger word "stuck" is gone from the 4 OTHER abandon
    surfaces (PROTOCOL_BLOCK + RETRACTED message + receipt-gate
    message + the skill's "When stuck" section); the
    abandon-for-a-dead-end meaning + wait-vs-abandon contrast are
    stated in all four places. The "When stuck" section title MAY
    stay — only the abandon trigger sentence inside it is pinned."""

    @classmethod
    def setUpClass(cls):
        cls.hooks_src = _HOOKS.read_text(encoding="utf-8")
        cls.protocol = _protocol_block()
        cls.retracted = _retracted_message()
        cls.receipt = _receipt_gate_message()
        cls.skill_section = _skill_when_stuck_section()
        cls.skill_bullet = _skill_when_stuck_abandon_bullet()

    def test_hooks_source_has_no_genuinely_anywhere(self):
        # Blanket guard: "genuinely" does not appear AT ALL in
        # hooks.py — its only uses were the 3 trigger phrases.
        self.assertNotIn("genuinely stuck", self.hooks_src)
        self.assertNotIn("genuinely", self.hooks_src)

    def test_protocol_block_no_trigger(self):
        self.assertNotIn("genuinely stuck", self.protocol)
        self.assertNotIn("stuck", self.protocol)

    def test_protocol_block_new_dead_end_wording(self):
        self.assertIn(
            "cancelled or has reached a dead end with no possible way forward",
            self.protocol,
        )
        self.assertIn(
            "call mayo_task_abandon with the reason instead of guessing",
            self.protocol,
        )

    def test_protocol_block_wait_contrast(self):
        self.assertIn("Never abandon to pause or wait", self.protocol)
        self.assertIn("checkpoint and return to IDLE instead", self.protocol)

    def test_retracted_message_no_trigger(self):
        self.assertNotIn("genuinely stuck", self.retracted)
        self.assertNotIn("stuck", self.retracted)

    def test_retracted_message_new_dead_end_wording(self):
        self.assertIn("abandon honestly with mayo_task_abandon", self.retracted)
        self.assertIn(
            "cancelled or has reached a dead end with no possible way forward",
            self.retracted,
        )

    def test_retracted_message_wait_contrast(self):
        self.assertIn("Never abandon to pause or wait", self.retracted)
        self.assertIn("checkpoint and return to IDLE instead", self.retracted)

    def test_receipt_gate_message_no_trigger_joined(self):
        # KEY: assert on the JOINED text — the old phrase was split
        # across two literals ("If genuinely " + "stuck, abandon
        # honestly…") so a per-line grep/assert would not catch it.
        self.assertNotIn("genuinely stuck", self.receipt)
        self.assertNotIn("stuck", self.receipt)

    def test_receipt_gate_split_fragments_gone(self):
        # The old literal fragments must not remain in the source.
        self.assertNotIn('"If genuinely "', self.hooks_src)
        self.assertNotIn('"stuck, abandon honestly', self.hooks_src)

    def test_receipt_gate_new_dead_end_wording(self):
        self.assertIn(
            "cancelled or has reached a dead end with no possible way forward",
            self.receipt,
        )
        self.assertIn("abandon honestly with mayo_task_abandon instead", self.receipt)

    def test_receipt_gate_wait_contrast(self):
        self.assertIn("Never abandon to pause or wait", self.receipt)
        self.assertIn("checkpoint and return to IDLE instead", self.receipt)

    def test_skill_when_stuck_no_trigger(self):
        self.assertNotIn("genuinely stuck", self.skill_section)
        # "stuck" may only remain in the section TITLE ("When stuck"),
        # not in the abandon trigger bullet.
        self.assertNotIn("stuck", self.skill_bullet)

    def test_skill_when_stuck_heading_kept(self):
        self.assertIn("## When stuck", _SKILL.read_text(encoding="utf-8"))

    def test_skill_when_stuck_new_dead_end_wording(self):
        self.assertIn(
            "cancelled or has reached a dead end with no possible way forward",
            self.skill_bullet,
        )
        self.assertIn("call `mayo_task_abandon`", self.skill_bullet)

    def test_skill_when_stuck_wait_contrast(self):
        self.assertIn("Never abandon to pause or wait", self.skill_bullet)
        self.assertIn("checkpoint and return to IDLE instead", self.skill_bullet)

    def test_skill_frontmatter_has_no_version_field(self):
        # The mayo-executor skill has NO version field (only name +
        # description) — do not add one.
        frontmatter = _SKILL.read_text(encoding="utf-8").split("---", 2)[1]
        self.assertIn("name: mayo-executor", frontmatter)
        self.assertNotIn("version", frontmatter)


class WaitingSectionAbandonBulletTest(unittest.TestCase):
    """Skill waiting section: deferring = checkpoint + IDLE; abandon
    is NOT a pause + the negative example."""

    @classmethod
    def setUpClass(cls):
        cls.text = _SKILL.read_text(encoding="utf-8")
        section = cls.text.split("## Waiting for the user's answer mid-task", 1)[1]
        cls.section = section.split("## ", 1)[0]
        cls.flat = " ".join(cls.section.split())

    def test_waiting_section_has_abandon_is_not_a_pause_bullet(self):
        self.assertIn("Deferring = checkpoint + IDLE", self.section)
        self.assertIn("task stays active", self.section)
        self.assertIn("abandon is NOT", self.flat)

    def test_bullet_states_true_cancellation_only(self):
        self.assertIn("only cancels a task that is truly cancelled", self.flat)
        self.assertIn("the user asked to cancel", self.flat)
        self.assertIn("no longer wanted", self.flat)
        self.assertIn("or it was replaced", self.flat)
        self.assertIn("NOT a way to pause/wait for the user's answer", self.flat)

    def test_negative_example_a8_one_sentence_no_personal_detail(self):
        # Negative example: 1 sentence, no personal detail (no task
        # id, no task name/content — only the wrong pattern).
        self.assertIn("Wrong example", self.section)
        self.assertIn("as the last tool to", self.flat)
        self.assertIn(
            "the task becomes abandoned even though it was only waiting",
            self.flat,
        )
        self.assertIn("cannot be continued", self.flat)
        self.assertNotIn("t-0b6d5db99e67", self.section)

    def test_waiting_section_old_ordering_still_pinned(self):
        # Old pin kept: the order (1) core_task, (2) evidenced
        # checkpoint BEFORE IDLE, (3) core_phase IDLE.
        self.assertIn("mayo_task_checkpoint", self.flat)
        self.assertIn("BEFORE returning to IDLE", self.flat)
        self.assertIn("IDLE-waiting is a legitimate waiting place", self.flat)


if __name__ == "__main__":
    unittest.main()
