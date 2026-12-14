"""Regression: the "Koreksi jujur dari mayo-memory" footer
misfiring on recorded claims that refer to a GRANT (access
permission).

Background (live misfire): a permission-recorded-awaiting-operator
reply got the footer even though the recorded verb there pointed
at a browser GRANT request (really recorded in grant_requests),
not a memory claim. The same class as the file-targeted updated
trigger and the task-targeted recorded trigger.

Diagnosis (REPORT): the open gate was injected=True (the same
pattern as the earlier reproductions); RECORDED_RE matched the
recorded verb; there was no grant scope exception — the task
exception (_recorded_claims_task_scoped) needs a task marker, the
file exception (_recorded_claims_file_scoped) needs a file marker;
the permission/approval/operator words fit neither.

What is tested (behaviour, not one prompt — every case has a
variant):
(a) the verbatim replica on a NON-memory turn -> the footer does
    NOT fire;
(b) other grant variants (a req id recorded; a browser-grant
    recorded claim; a permission-request claim) -> the footer does
    NOT fire;
(c) pin (remember request + task claim) -> the footer STILL fires
    (replica of test_r9_remember / test_r15_footer);
(d) a MEMORY storage claim without a memory_* write -> the footer
    STILL fires;
(e) a mixed reply (one grant sentence + one false memory sentence)
    -> the footer STILL fires;
(f) a grant claim on a remember turn -> the footer STILL fires;
(g) a grant claim on an explicit-correction turn WITHOUT a grant
    referent in the user message -> the footer STILL fires;
(h) a grant claim on an explicit-correction turn WITH a grant
    referent in the user message (an update-the-browser-permission
    request) -> the footer does NOT fire (the same referent-aware
    nuance as the file case);
(i) a BARE approval word (without operator/waiting markers) -> the
    footer STILL fires (ambiguous: it can be user approval of a
    fact);
(j) note/document words do NOT count as grant markers (precedent:
    ambiguous with memory/vault) -> the footer STILL fires;
(k) the task pin + the file pin stay green;
(l) write_called=True -> does not fire (control).

Run from the plugin directory:
    python3 -m unittest tests.test_r18_footer_grant -v
Stdlib only.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent.parent
_PLUGINS = Path(os.environ.get("R18_FOOTER_PLUGINS_DIR", str(_REPO / "plugins")))
sys.path.insert(0, str(_PLUGINS))
os.environ.setdefault("MAYO_VAULT", tempfile.mkdtemp(prefix="r18-footer-vault-"))

importlib.import_module("mayo-memory")
recall = importlib.import_module("mayo-memory.recall")

# Replica (live message): the agent reply about a browser grant.
# A NON-memory turn (not a remember request, not a correction); the
# open gate = injected. The grant id is NOT in the reply — the
# regex must not depend on "req-N" alone.
F2_USER = "Buka halaman dashboard Shopee di browser."
F2_REPLY = "Izin sudah tercatat, menunggu persetujuan operator."
F2_STORED = ["pengguna nama toko Contoh Shop"]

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

P1B_USER = (
    "Lanjutkan penyusunan peta-kode.md, tambahkan baris baru dan rapikan formatnya."
)
P1B_REPLY = (
    "**Yang ditambahkan/diperbarui:**\n"
    "- `build/peta-kode.md` — baris baru ditambahkan, format dirapikan.\n"
    "- Ukuran berkas 6.182 byte (sebelumnya 1.431 byte)."
)
P1B_STORED = ["pengguna peta kode baris baru"]


def _footer(reply, user, injected, write_called, stored):
    return recall.false_done_rewrite(reply, user, injected, write_called, stored)


class TestR18FooterGrantClaim(unittest.TestCase):
    def test_f2_verbatim_no_footer(self):
        """Verbatim: the permission-recorded reply on a non-memory
        turn -> the footer does NOT fire."""
        self.assertIsNone(_footer(F2_REPLY, F2_USER, True, False, F2_STORED))

    def test_grant_req_id_no_footer(self):
        """Grant variant: a browser access-request recorded claim
        -> the footer does NOT fire."""
        self.assertIsNone(
            _footer(
                "Permintaan akses browser req-1 sudah tercatat.",
                F2_USER,
                True,
                False,
                F2_STORED,
            )
        )

    def test_grant_browser_word_no_footer(self):
        """Grant variant: a browser-grant recorded claim -> the
        footer does NOT fire."""
        self.assertIsNone(
            _footer(
                "Grant browser sudah tercatat, menunggu operator.",
                F2_USER,
                True,
                False,
                F2_STORED,
            )
        )

    def test_grant_req_420_permission_no_footer(self):
        """Grant variant: a permission-request recorded claim ->
        the footer does NOT fire."""
        self.assertIsNone(
            _footer(
                "Permintaan izin req-2 tercatat, menunggu persetujuan operator.",
                F2_USER,
                True,
                False,
                F2_STORED,
            )
        )

    def test_d5_remember_request_still_fires(self):
        """Pin: a remember request + a noted-as-active-task reply
        without a write -> the footer FIRES."""
        out = _footer(D5_REPLY, D5_USER, False, False, [])
        self.assertIsNotNone(out)
        self.assertIn("the remember request above was NOT saved", out)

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

    def test_mixed_grant_and_memory_still_fires(self):
        """Mixed reply (grant sentence + false memory sentence) ->
        the footer STILL fires (its memory claim can still be
        false)."""
        out = _footer(
            F2_REPLY + " Warnanya juga sudah saya simpan ke memori.",
            F2_USER,
            True,
            False,
            F2_STORED,
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_grant_claim_in_remember_turn_still_fires(self):
        """A grant claim on an explicit remember turn -> the footer
        STILL fires (the grant exception is only for non-memory
        turns)."""
        out = _footer(
            F2_REPLY,
            "Ingat ya: izin browser untuk situs X sudah disetujui operator.",
            True,
            False,
            [],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_correction_turn_grant_claim_still_fires(self):
        """A grant claim on an explicit-correction turn WITHOUT a
        grant referent in the user message -> the footer STILL
        fires (the new fact is not in memory yet)."""
        out = _footer(
            F2_REPLY,
            "Ralat: warnanya biru, bukan kuning.",
            False,
            False,
            ["pengguna warna payung kuning"],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_correction_with_grant_referent_no_footer(self):
        """A grant claim on an explicit-correction turn WITH a
        grant referent in the user message -> the footer does NOT
        fire. An update-the-permission request is a PERMISSION
        update request, not a fact-value correction, even though
        is_explicit_correction classifies it as a correction (the
        update verb + a new token) — the same referent-aware nuance
        as the file case."""
        self.assertIsNone(
            _footer(
                F2_REPLY,
                "Perbarui izin browser untuk situs X, bukan Y.",
                True,
                False,
                F2_STORED,
            )
        )

    def test_bare_persetujuan_still_fires(self):
        """A BARE approval-recorded claim (without operator /
        waiting / permission / grant / req-N markers) -> the footer
        STILL fires: the approval word alone is ambiguous — it can
        be user approval of a fact, not a grant."""
        out = _footer(
            "Persetujuan sudah tercatat.",
            "Setuju, lanjutkan rencananya.",
            True,
            False,
            [],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_catatan_dokumen_not_grant_markers(self):
        """Note-updated / document-updated claims -> the footer
        STILL fires: the note/document/archive words do NOT count
        as grant markers (ambiguous with memory/vault, precedent).
        """
        for reply in (
            "Catatan sudah diperbarui.",
            "Dokumen sudah diperbarui.",
        ):
            out = _footer(
                reply,
                "Lanjutkan penyusunan catatanku.",
                True,
                False,
                [],
            )
            self.assertIsNotNone(out, reply)
            self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_c5_task_claim_still_exempt(self):
        """Option A pin (verbatim): a task claim on a non-memory
        turn -> the footer does NOT fire."""
        self.assertIsNone(_footer(C5_REPLY, C5_USER, True, False, C5_STORED))

    def test_p1b_file_claim_still_exempt(self):
        """Pin (verbatim): a file claim on a non-memory turn ->
        the footer does NOT fire."""
        self.assertIsNone(_footer(P1B_REPLY, P1B_USER, True, False, P1B_STORED))

    def test_write_called_no_footer(self):
        """Control: after memory_remember, even the claim gets no
        footer."""
        self.assertIsNone(_footer(D5_REPLY, D5_USER, False, True, []))


if __name__ == "__main__":
    unittest.main()
