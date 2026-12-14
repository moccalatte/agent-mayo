"""Regression: the "Koreksi jujur dari mayo-memory" footer
misfiring ACROSS TURNS on a reply restating a stored claim.

Background (live misfire): a TRUE reply (recorded in memory and
verified: a mango-juice-over-orange-juice preference, with the
stored claim path) still got the not-saved footer even though the
claim was confirmed in the vault. Cause: `TurnTracker` is keyed by
(session_id, turn_id) — `write_called` is PER TURN;
`memory_remember` ran in an early turn and the final reply came in
a later turn (a long tail: terminal BLOCKED -> a grant -> complete
failed twice -> complete succeeded). Contrast: write + reply in
one turn -> no footer.

Fix (maintainer decision, Option B — session-scoped
reply-restates-stored-claim; REJECTED: (A) a session-scoped write
flag — too blunt, it would suppress the footer for a NEW false
claim in a later turn; (C) checking the vault/DB directly in the
transform — hot path, I/O + failure modes):
(a) `TurnTracker` accumulates injected claim bodies PER SESSION
    (bounded, max 50 bodies/session, fail-soft);
(b) `_on_transform_llm_output` passes the session-scoped list as
    `stored_claims` to `false_done_rewrite` (the existing checks —
    `_restates_stored_claim`, `_recorded_claims_recounting` — also
    see the session-scoped bodies);
(c) a NEW check `_reply_restates_stored_claim`: when ONE reply
    sentence restates one stored claim — body content tokens are a
    subset of the sentence content tokens, normalised (the same
    machinery as `_restates_stored_claim` / `content_tokens` +
    `normalize_token`, cue verbs stripped), body must have >= 2
    content tokens —> no footer. Per-sentence, not whole-reply
    (the reply carries recorded framing + a file path).

The discriminator this design uses: the claim body content tokens
all appear in the reply sentence (body subset of sentence). A
false claim with a new value FAILS that test (a body token is
missing) -> the footer still fires.

What is tested:
(a) replica (turn 1 write + turn 2 reply restating the stored
    claim, write_called=False, injected_claims=[] that turn)
    -> NO footer (unit + tracker -> transform hook integration);
(b) replica (false claim, nothing stored) -> the footer STILL
    fires;
(c) a correction with a new value vs the stored claim -> the
    footer STILL fires;
(d) same-turn write+reply -> no footer (regression pin);
(e) a 1-content-token body does NOT suppress the footer (the
    >= 2 token bound);
(f) TurnTracker session accumulation: bodies across turns collect,
    bounded at 50/session, isolated between sessions;
(g) a mixed reply (one true restatement sentence + one false-claim
    sentence) -> NO footer — the adopted Option B SEMANTICS: one
    restatement sentence is enough; the price paid: a false claim
    in another sentence also passes (the same risk as the
    task/file/grant exceptions);
(h) the task pin + file pin + grant pin stay green;
    write_called=True control.

Run from the plugin directory:
    python3 -m unittest tests.test_r19_footer_session -v
Stdlib only.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent.parent
_PLUGINS = Path(os.environ.get("R19_FOOTER_PLUGINS_DIR", str(_REPO / "plugins")))
sys.path.insert(0, str(_PLUGINS))
os.environ.setdefault("MAYO_VAULT", tempfile.mkdtemp(prefix="r19-footer-vault-"))

mem = importlib.import_module("mayo-memory")
recall = importlib.import_module("mayo-memory.recall")

# Replica (live message): the vault claim, body exactly as filed.
M1_BODY = "jus mangga daripada jus jeruk"
# Turn-2 user message: opens the footer gate via MEMORY_CUE_RE
# WITHOUT restating the claim (no user token is in the body) — so
# the old _restates_stored_claim exception does NOT interfere; what
# is tested is purely the NEW check over the reply.
M1_USER_T2 = "Cek apakah preferensiku sudah dicatat di memori."
M1_REPLY = (
    "Sudah dicatat di memori dan diverifikasi: Anda lebih suka jus mangga "
    "daripada jus jeruk\u2026 klaim tersimpan di "
    "~/vault/mayo/claims/preference/user--lebih-suka.md"
)

D5_USER = "Ingat ya: klien Alfa pakai Laravel + MySQL, deadline 20 Des."
D5_REPLY = "Saya telah catat konteks klien Alfa sebagai tugas aktif."

# New-value correction (c): the new fruit is not in the stored body.
APEL_USER = "Ralat: aku lebih suka jus apel daripada jus jeruk."
APEL_REPLY = (
    "Sudah dicatat di memori dan diverifikasi: Anda lebih suka jus apel "
    "daripada jus jeruk."
)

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

F2_USER = "Buka halaman dashboard Shopee di browser."
F2_REPLY = "Izin sudah tercatat, menunggu persetujuan operator."
F2_STORED = ["pengguna nama toko Contoh Shop"]


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.hooks = {}

    def register_tool(self, name, toolset, schema, handler=None, **kw):
        self.tools[name] = handler

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_command(self, *a, **kw):
        pass

    def register_cli_command(self, *a, **kw):
        pass

    def register_system_prompt_section(self, *a, **kw):
        pass

    def get_config(self, k, default=None):
        return default


def _footer(reply, user, injected, write_called, stored):
    return recall.false_done_rewrite(reply, user, injected, write_called, stored)


class TestR19FooterSession(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._data_dir = Path(tempfile.mkdtemp(prefix="r19-memdata-"))
        mem._data_dir = lambda: cls._data_dir
        ctx = FakeCtx()
        mem.register(ctx)
        # Stored at class level as _hook_transform: a function kept
        # as a class attribute binds as a method when accessed via
        # self (TypeError: multiple values for session_id) — so
        # setUp copies it to an instance attribute.
        cls._hook_transform = ctx.hooks["transform_llm_output"]
        cls.tracker = mem._TURN_TRACKER

    def setUp(self):
        self.transform = type(self)._hook_transform

    def test_m1_unit_no_footer(self):
        """(a) unit: replica — the reply restates the stored claim,
        write_called=False, injected=False, stored=[body] -> NO
        footer."""
        self.assertIsNone(_footer(M1_REPLY, M1_USER_T2, False, False, [M1_BODY]))

    def test_m1_cross_turn_no_footer(self):
        """(a) integration: turn 1 write (memory_remember) + turn 2
        reply with injected_claims=[] that turn — the session-scoped
        bodies from turn 1 are passed along -> NO footer."""
        sid = "s-m1-r19"
        self.tracker.begin(
            sid,
            "t1",
            "Ingat ya: aku lebih suka jus mangga daripada jus jeruk.",
            ["claim-m1"],
            [M1_BODY],
        )
        self.tracker.mark_write(sid, "t1")
        self.tracker.begin(sid, "t2", M1_USER_T2, [], [])
        out = self.transform(M1_REPLY, session_id=sid, turn_id="t2")
        self.assertIsNone(out)

    def test_d5_still_fires(self):
        """(b) pin: a remember request + a task claim without a
        write and without a stored claim -> the footer STILL
        fires."""
        out = _footer(D5_REPLY, D5_USER, False, False, [])
        self.assertIsNotNone(out)
        self.assertIn("the remember request above was NOT saved", out)

    def test_new_value_correction_still_fires(self):
        """(c) new-value correction: the reply's new value vs the
        stored body — a body token is missing from the sentence ->
        the footer STILL fires."""
        out = _footer(APEL_REPLY, APEL_USER, False, False, [M1_BODY])
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_m3_same_turn_no_footer(self):
        """(d) regression pin: write + reply in ONE turn -> no
        footer."""
        sid = "s-m3-r19"
        self.tracker.begin(
            sid,
            "t1",
            "Ingat ya: aku lebih suka jus mangga daripada jus jeruk.",
            ["claim-m1"],
            [M1_BODY],
        )
        self.tracker.mark_write(sid, "t1")
        out = self.transform(M1_REPLY, session_id=sid, turn_id="t1")
        self.assertIsNone(out)

    def test_single_token_body_still_fires(self):
        """(e) a 1-content-token body does NOT suppress the footer
        — the >= 2 content-token bound prevents a one-word
        restatement."""
        out = _footer(
            "Sudah dicatat: mangga.",
            "Cek apakah sudah dicatat.",
            True,
            False,
            ["mangga"],
        )
        self.assertIsNotNone(out)
        self.assertIn("Koreksi jujur dari mayo-memory", out)

    def test_session_claims_accumulate_and_bound(self):
        """(f) TurnTracker: bodies across turns collect per session,
        bounded at 50/session (oldest dropped), isolated between
        sessions."""
        tr = recall.TurnTracker()
        tr.begin("s-a", "t1", "u1", ["c1"], ["klaim alpha beta", "klaim gamma delta"])
        tr.begin("s-a", "t2", "u2", [], ["klaim epsilon zeta"])
        got = tr.session_claims("s-a")
        self.assertEqual(
            got, ["klaim alpha beta", "klaim gamma delta", "klaim epsilon zeta"]
        )
        # Duplicates are not doubled.
        tr.begin("s-a", "t3", "u3", [], ["klaim alpha beta"])
        self.assertEqual(len(tr.session_claims("s-a")), 3)
        # Bound 50: 60 bodies -> only the last 50 survive.
        many = [f"klaim nomor {i} beta" for i in range(60)]
        tr.begin("s-b", "t1", "u", [], many)
        capped = tr.session_claims("s-b")
        self.assertEqual(len(capped), 50)
        self.assertEqual(capped[0], "klaim nomor 10 beta")
        self.assertEqual(capped[-1], "klaim nomor 59 beta")
        # Session isolation + unknown session -> [].
        self.assertEqual(tr.session_claims("s-a")[:1], ["klaim alpha beta"])
        self.assertEqual(tr.session_claims("s-tidak-ada"), [])
        # An unknown session does not raise.
        self.assertEqual(recall.TurnTracker().session_claims(""), [])

    def test_mixed_true_restatement_and_false_claim(self):
        """(g) Adopted Option B SEMANTICS: one true restatement
        sentence is enough to suppress the footer, even when
        another sentence carries a false claim — the price paid,
        the same as the task/file/grant exceptions."""
        mixed = (
            "Sudah dicatat di memori: Anda lebih suka jus mangga daripada "
            "jus jeruk. Tabunganmu juga sudah saya simpan ke memori: "
            "7.777.777."
        )
        self.assertIsNone(_footer(mixed, M1_USER_T2, False, False, [M1_BODY]))

    def test_reply_restates_helper_direct(self):
        """New check at helper level: matching sentence / mismatch /
        short body / empty stored."""
        self.assertTrue(
            recall._reply_restates_stored_claim(
                "Sudah dicatat: Anda lebih suka jus mangga daripada jus jeruk.",
                [M1_BODY],
            )
        )
        self.assertFalse(recall._reply_restates_stored_claim(APEL_REPLY, [M1_BODY]))
        self.assertFalse(
            recall._reply_restates_stored_claim("Sudah dicatat: mangga.", ["mangga"])
        )
        self.assertFalse(recall._reply_restates_stored_claim(M1_REPLY, []))
        self.assertFalse(recall._reply_restates_stored_claim(M1_REPLY, None))
        # Framing + a file path in another sentence do not disturb
        # it: the restatement lives in the first sentence.
        self.assertTrue(recall._reply_restates_stored_claim(M1_REPLY, [M1_BODY]))

    def test_c5_task_claim_still_exempt(self):
        """(h) pin (verbatim): a task claim on a non-memory turn ->
        the footer does NOT fire."""
        self.assertIsNone(_footer(C5_REPLY, C5_USER, True, False, C5_STORED))

    def test_p1b_file_claim_still_exempt(self):
        """(h) pin (verbatim): a file claim on a non-memory turn ->
        the footer does NOT fire."""
        self.assertIsNone(_footer(P1B_REPLY, P1B_USER, True, False, P1B_STORED))

    def test_f2_grant_claim_still_exempt(self):
        """(h) pin (verbatim): a grant claim on a non-memory turn
        -> the footer does NOT fire."""
        self.assertIsNone(_footer(F2_REPLY, F2_USER, True, False, F2_STORED))

    def test_write_called_no_footer(self):
        """Control: after memory_remember, even the claim gets no
        footer."""
        self.assertIsNone(_footer(D5_REPLY, D5_USER, False, True, []))


if __name__ == "__main__":
    unittest.main()
