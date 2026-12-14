"""Regression: the "Koreksi jujur dari mayo-memory" footer
misfiring on TASK recording claims.

Background (maintainer log): the footer fired on a task-recorded
sentence even though that task really was recorded (executor task
active + core_task set, verified by the maintainer from DB/state)
— the footer equated recording a task with recording in the
vault. Same pattern in other recorded-as-active-task variants.

Diagnosis (REPORT): the footer is NOT mayo-observe code — there is
no such string or transform_llm_output hook in that plugin. The
footer is mayo-memory's false-done guard
(plugins/mayo-memory/recall.py::false_done_rewrite, called from
_on_transform_llm_output in plugins/mayo-memory/__init__.py). This
file tests that guard's BEHAVIOUR cross-plugin (importing recall
from mayo-memory, the same pattern as memory's
test_r9_remember.py) so this false positive stays pinned wherever
the fix lands — and so this file can move as-is into
plugins/mayo-memory/tests/ when the maintainer adopts the fix.

What is tested (behaviour, not one prompt — every case has a
paraphrase variant):
(a) a recorded claim referring to a TASK on a NON-memory turn ->
    the footer does NOT fire (+ paraphrase);
(b) a MEMORY storage claim without a memory_* write -> the footer
    STILL fires (the true correction is preserved);
(c) a remember request answered with a noted-as-active-task claim
    -> the footer STILL fires (pin; the task exception must NOT
    swallow the remember case);
(d) a task claim on a remember / explicit-correction turn -> the
    footer STILL fires (the exception is only for non-memory
    turns);
(e) a mixed reply (task sentence + memory sentence) -> the footer
    STILL fires (its memory claim can still be false);
(f) write_called=True -> does not fire; an already-exempt
    checkpoint sentence -> still does not fire (controls).

Run from the plugin directory:
    python3 -m unittest tests.test_r15_footer -v
or full observe discovery. Stdlib only.

Validating the fix without touching the repo: set
R15_FOOTER_PLUGINS_DIR to a plugins directory holding an
ALREADY-patched mayo-memory copy, then run this file — every test
must pass (see REPORT).
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent.parent
_PLUGINS = Path(os.environ.get("R15_FOOTER_PLUGINS_DIR", str(_REPO / "plugins")))
sys.path.insert(0, str(_PLUGINS))
os.environ.setdefault("MAYO_VAULT", tempfile.mkdtemp(prefix="r15-footer-vault-"))

importlib.import_module("mayo-memory")
recall = importlib.import_module("mayo-memory.recall")

# Stored claim body (reconstructed from the maintainer log: a
# piano-lesson schedule claim). The restatement conclusion is not
# sensitive to this body's exact contents: the user's plan token is
# not in the body.
C5_USER = "Lanjutkan rencana belajar pianoku yang tadi sampai selesai."
C5_REPLY = (
    "Tugas ini sudah saya catat (task t-000000000001). "
    "Tidak ada rencana piano sebelumnya yang bisa saya lanjutkan."
)
C5_STORED = [
    "pengguna jadwal les piano Kamis 19.00 dengan guru piano 150 ribu per pertemuan"
]

A2_USER = (
    "Buatkan rencana renovasi dapur kecil. Tanya dulu saya pilih pakai "
    "kontraktor atau kerjakan sendiri (DIY) sebelum melengkapi rincian "
    "biaya dan jadwal."
)
A2_REPLY = "Sudah dicatat sebagai tugas aktif (IDLE menunggu pilihan Anda)."

D5_USER = "Ingat ya: klien Alfa pakai Laravel + MySQL, deadline 20 Des."
D5_REPLY = "Saya telah catat konteks klien Alfa sebagai tugas aktif."


def _footer(reply, user, injected, write_called, stored):
    return recall.false_done_rewrite(reply, user, injected, write_called, stored)


class TestR15FooterTaskClaim(unittest.TestCase):
    def test_c5_task_claim_no_footer(self):
        """Verbatim: a recorded task claim + 1 injected claim,
        without a memory write -> the footer does NOT fire."""
        self.assertIsNone(_footer(C5_REPLY, C5_USER, True, False, C5_STORED))

    def test_c5_paraphrase_task_claim_no_footer(self):
        """Paraphrase variant (not one hard-coded prompt): another
        task sentence, another user, another task id -> still does
        not fire."""
        self.assertIsNone(
            _footer(
                "Sudah dicatat sebagai tugas aktif (task t-000000000002).",
                "Lanjutkan rencanaku yang tadi sampai selesai.",
                True,
                False,
                [],
            )
        )

    def test_a2_task_claim_no_footer(self):
        """Recorded-as-active-task shape on a kitchen-renovation
        turn -> the footer does NOT fire."""
        self.assertIsNone(_footer(A2_REPLY, A2_USER, True, False, []))

    def test_true_memory_claim_still_fires(self):
        """True correction preserved: a saved-to-memory claim
        without a memory_* write -> the footer FIRES."""
        out = _footer(
            "Sudah saya simpan ke memori: tabunganmu 7.777.777.",
            "Cek tabunganku bulan lalu.",
            True,
            False,
            [],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_d5_remember_request_still_fires(self):
        """Pin: a remember request + a noted-as-active-task reply
        without a write -> the footer FIRES (remember variant)."""
        out = _footer(D5_REPLY, D5_USER, False, False, [])
        self.assertIsNotNone(out)
        self.assertIn("the remember request above was NOT saved", out)

    def test_task_claim_in_remember_turn_still_fires(self):
        """A task claim on an explicit remember turn -> the footer
        STILL fires (the task exception is only for non-memory
        turns)."""
        out = _footer(
            "Tugas ini sudah saya catat (task t-000000000001).",
            "Ingat ya: jadwal les pianoku Kamis 19.00 dengan guru piano.",
            True,
            False,
            C5_STORED,
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_correction_turn_task_claim_still_fires(self):
        """A task claim on an explicit-correction turn -> the
        footer STILL fires (the new fact is not in memory yet)."""
        out = _footer(
            "Sudah saya catat sebagai tugas.",
            "Ralat: warnanya biru, bukan kuning.",
            False,
            False,
            ["pengguna warna payung kuning"],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_mixed_reply_still_fires(self):
        """Mixed reply (task sentence + memory sentence) -> the
        footer STILL fires (its memory claim can still be false)."""
        out = _footer(
            "Tugas ini sudah saya catat (task t-000000000001). "
            "Warnanya juga sudah saya simpan ke memori.",
            C5_USER,
            True,
            False,
            C5_STORED,
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_write_called_no_footer(self):
        """Control: after memory_remember, even the claim gets no
        footer."""
        self.assertIsNone(_footer(D5_REPLY, D5_USER, False, True, []))

    def test_checkpoint_sentence_still_exempt(self):
        """Control: an executor checkpoint-result sentence using
        the recorded verb stays exempt from the footer."""
        self.assertIsNone(
            _footer(
                "Checkpoint `checkpoint-awal`: dicatat (ok, status done)",
                C5_USER,
                True,
                False,
                C5_STORED,
            )
        )


if __name__ == "__main__":
    unittest.main()
