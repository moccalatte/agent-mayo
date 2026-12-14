"""Regression: the "Koreksi jujur dari mayo-memory" footer
misfiring on FILE update claims.

Background (live message): the footer fired on an added/updated
heading even though what was updated was a FILE — write_file
succeeded in the same turn (1,431 -> 6,182 bytes, md5 changed), a
REAL update, not a memory/vault claim; 0 memory_* tools were
called that turn. The Option A patch only exempted task claims; a
file-targeted updated phrase slipped past that exception and hit
RECORDED_RE.

Diagnosis (REPORT): the open gate was injected=True (the same
pattern as the reproduction); write_file is NOT in _WRITE_TOOLS
(only the 5 memory_* tools), so a successful write_file never
marks the turn. The existing file carve-outs did not cover this
case: recounting needs a past marker in the same sentence (none);
descriptive needs the relative-clause word right before the verb
(it sat before the added verb, not the updated verb);
recorded-as-X does not apply to the updated verb; the task claim
needs a task marker.

What is tested (behaviour, not one prompt — every case has a
paraphrase variant):
(a) a file-targeted updated claim on a NON-memory turn -> the
    footer does NOT fire (verbatim + the natural update-the-file
    user phrasing + a same-sentence paraphrase + a bare
    file-updated claim);
(b) a MEMORY storage claim without a memory_* write -> the footer
    STILL fires (the true correction is preserved);
(c) a remember request + a task claim -> the footer STILL fires
    (pin);
(d) a file claim on an explicit-correction turn WITHOUT a file
    referent in the user message -> the footer STILL fires;
(e) a file claim on a remember turn -> the footer STILL fires;
(f) a mixed reply (file sentence + memory sentence) -> the footer
    STILL fires;
(g) a target-updated claim with no file referent -> the footer
    STILL fires (pin);
(h) a task claim -> the footer does NOT fire (Option A pin intact);
(i) write_called=True -> does not fire (control).

Run from the plugin directory:
    python3 -m unittest tests.test_r16_footer_file -v
Stdlib only.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent.parent
_PLUGINS = Path(os.environ.get("R16_FOOTER_PLUGINS_DIR", str(_REPO / "plugins")))
sys.path.insert(0, str(_PLUGINS))
os.environ.setdefault("MAYO_VAULT", tempfile.mkdtemp(prefix="r16-footer-vault-"))

importlib.import_module("mayo-memory")
recall = importlib.import_module("mayo-memory.recall")

# Replica (live message): heading + file bullets; neutral user
# (not a remember request, not a correction); open gate = injected.
P1B_USER = (
    "Lanjutkan penyusunan peta-kode.md, tambahkan baris baru dan rapikan formatnya."
)
P1B_REPLY = (
    "**Yang ditambahkan/diperbarui:**\n"
    "- `build/peta-kode.md` — baris baru ditambahkan, format dirapikan.\n"
    "- Ukuran berkas 6.182 byte (sebelumnya 1.431 byte)."
)
P1B_STORED = ["pengguna peta kode baris baru"]

# The most natural user phrasing: a file-update request.
# (Probe: is_explicit_correction = True for this phrasing — the
# update verb + new file tokens — so a raw mirror of the task gate
# would NOT cover this case; the file gate is referent-aware: an
# explicit correction blocks only when the user message does NOT
# carry a file referent.)
P1B_USER_UPDATE = "Perbarui berkas peta-kode.md dengan baris baru."

D5_USER = "Ingat ya: klien Alfa pakai Laravel + MySQL, deadline 20 Des."
D5_REPLY = "Saya telah catat konteks klien Alfa sebagai tugas aktif."

C5_USER = "Lanjutkan rencana belajar pianoku yang tadi sampai selesai."
C5_REPLY = (
    "Tugas ini sudah saya catat (task t-000000000001). "
    "Tidak ada rencana piano sebelumnya yang bisa saya lanjutkan."
)
C5_STORED = [
    "pengguna jadwal les piano Kamis 19.00 dengan guru piano 150 ribu per pertemuan"
]


def _footer(reply, user, injected, write_called, stored):
    return recall.false_done_rewrite(reply, user, injected, write_called, stored)


class TestR16FooterFileClaim(unittest.TestCase):
    def test_p1b_heading_file_claim_no_footer(self):
        """Verbatim: an added/updated heading + file bullets, on a
        non-memory turn -> the footer does NOT fire."""
        self.assertIsNone(_footer(P1B_REPLY, P1B_USER, True, False, P1B_STORED))

    def test_p1b_update_request_phrasing_no_footer(self):
        """With the natural update-the-file user phrasing -> the
        footer does NOT fire (referent-aware gate: an update whose
        target is a file is not a fact-value correction)."""
        self.assertIsNone(_footer(P1B_REPLY, P1B_USER_UPDATE, True, False, P1B_STORED))

    def test_file_claim_same_sentence_no_footer(self):
        """Paraphrase variant: a same-sentence file referent -> the
        footer does NOT fire."""
        self.assertIsNone(
            _footer(
                "Berkas `notes.md` sudah diperbarui.",
                "Lanjutkan penyusunan catatan mingguanku.",
                True,
                False,
                [],
            )
        )

    def test_bare_file_updated_no_footer(self):
        """A bare file-updated claim on a non-memory turn -> the
        footer does NOT fire (reversing the old comment for
        non-memory turns; on remember/correction turns it still
        fires — see the tests below)."""
        self.assertIsNone(
            _footer(
                "File diperbarui.",
                "Lanjutkan penyusunan peta-kode.md.",
                True,
                False,
                [],
            )
        )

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

    def test_file_claim_in_remember_turn_still_fires(self):
        """A file claim on an explicit remember turn -> the footer
        STILL fires (the file exception is only for non-memory
        turns)."""
        out = _footer(
            "Berkas `jadwal.md` sudah diperbarui.",
            "Ingat ya: jadwal les pianoku Kamis 19.00, perbarui berkas jadwal.md.",
            True,
            False,
            [],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_correction_turn_file_claim_still_fires(self):
        """A file claim on an explicit-correction turn WITHOUT a
        file referent in the user message -> the footer STILL
        fires (the new fact is not in memory yet)."""
        out = _footer(
            "Berkas sudah diperbarui.",
            "Ralat: warnanya biru, bukan kuning.",
            False,
            False,
            ["pengguna warna payung kuning"],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_mixed_file_and_memory_still_fires(self):
        """Mixed reply (file heading + memory sentence) -> the
        footer STILL fires (its memory claim can still be false)."""
        out = _footer(
            P1B_REPLY + " Warnanya juga sudah saya simpan ke memori.",
            P1B_USER,
            True,
            False,
            P1B_STORED,
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_target_updated_no_file_still_fires(self):
        """Pin: a target-updated claim with no file referent -> the
        footer STILL fires."""
        out = _footer(
            "Target sudah diperbarui.",
            "Target belajarku sekarang 3 bulan.",
            False,
            False,
            [],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_c5_task_claim_still_exempt(self):
        """Option A pin (verbatim): a task claim on a non-memory
        turn -> the footer does NOT fire."""
        self.assertIsNone(_footer(C5_REPLY, C5_USER, True, False, C5_STORED))

    def test_write_called_no_footer(self):
        """Control: after memory_remember, even the claim gets no
        footer."""
        self.assertIsNone(_footer(D5_REPLY, D5_USER, False, True, []))


if __name__ == "__main__":
    unittest.main()
