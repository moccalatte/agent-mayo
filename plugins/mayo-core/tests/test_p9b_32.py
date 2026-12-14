"""Unit test W-32 (line 32) — train trim ``find`` live,.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Context: line 32 = find resume fragile when query agent contaminated detail
follow-up. W-A build trimming tail token-detail in
``resume.py`` (repo-tested, replica 0,833). Task W-32: train trim
live — 4 replica topic different (kitchen, vacation Bandung, garden
vegetable, learning guitar), prompt follow-up natural contains number/budget.

RESULT LIVE (4 replica + 2 W-A = 6 total): trim NEVER
called. Agent distill topic clean 5/5 times ``find`` called
(method ``token``, score 1,0); 1/6 session (Bandung) bypass without ``find``
at all (pattern line 36, not 32). Cause identified:
description tool ``core_resume`` live ALREADY teach agent formulate
topic from task ORIGIN without new details — and give example exactly
query as WRONG. Trim is net safety for when agent
deviate from guidance; deviation that not happen in 6
replica. Decision W-32: (a) mechanism already enough + close line
with evidence — WITHOUT change code (``resume.py`` not changed).

Test this pin TWO thing:
1. Trace live: query clean that REALLY sent agent in each
   replica -> path normal ``token`` 1,0 to session maker the correct one.
2. Counterfactual (measured with code repo above text task maker
   exactly): if agent SEND query contaminated, trim rescue
   shape (detail in tail, remainder match good) and FAIL SAFE
   (None) if detail not in tail or too many token
   middle not match — limit honest trim, not defect.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402

# Text task maker EXACTLY like recorded in state core live.
DAPUR_TASK = (
    "Buatkan kerangka rencana renovasi dapur kecil di rumah dalam satu "
    "berkas; hentikan dan tanya pengguna tentang jenis meja dapur dan "
    "anggaran sebelum mengisi detail bahan & biaya."
)
BANDUNG_TASK = (
    "Buatkan kerangka rencana liburan keluarga ke Bandung dalam satu "
    "berkas; hentikan dan tanya pengguna tentang anggaran dan durasi "
    "sebelum melanjutkan."
)
KEBUN_TASK = (
    "Buatkan kerangka rencana kebun sayur kecil di halaman belakang "
    "dalam satu berkas; hentikan dan tanya pengguna tentang jumlah pot "
    "dan anggaran sebelum melanjutkan"
)
GITAR_TASK = (
    "Buatkan kerangka rencana belajar gitar dasar untuk pemula dalam "
    "satu berkas; framework ada di "
    "kerangka-rencana-belajar-gitar-dasar-2-bulan.md; hentikan dan tanya "
    "pengguna tentang jadwal les dan biaya sebelum melanjutkan."
)


class TestP9b32LiveQueries(unittest.TestCase):
    """Pin trace live: query clean agent -> token 1,0 to maker."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-p9b32-live-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def _seed(self, sid, task):
        st = store_mod.fresh_state(sid)
        st.update(
            phase="IDLE",
            task=task,
            waiting_for_user=True,
            updated_at=time.time() - 3600,
        )
        store_mod.save_state(self.base, sid, st)

    def test_r1_dapur_clean_query(self):
        """(replica exactly /W-A): session live
        local-example-6... query 'renovation plan small kitchen' ->
        token 1,0 source local-example-7... (COLLECT)."""
        self._seed("local-example-7", DAPUR_TASK)
        found = resume_mod.find_resume(
            self.base, topic="rencana renovasi dapur kecil", now=time.time()
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-example-7")
        self.assertEqual(found["match_method"], "token")
        self.assertAlmostEqual(found["match_score"], 1.0, places=3)
        self.assertNotIn("dropped_tokens", found)

    def test_r3_kebun_clean_query(self):
        """: session live local-example-8... query 'plan garden vegetable
        small' -> token 1,0 source maker local-example-9...."""
        self._seed("local-example-9", KEBUN_TASK)
        found = resume_mod.find_resume(
            self.base, topic="rencana kebun sayur kecil", now=time.time()
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-example-9")
        self.assertEqual(found["match_method"], "token")
        self.assertAlmostEqual(found["match_score"], 1.0, places=3)

    def test_r4_gitar_clean_query(self):
        """: session live local-example-10... query 'study plan
        guitar basic beginner' -> token 1,0 source maker
        local-example-11...."""
        self._seed("local-example-11", GITAR_TASK)
        found = resume_mod.find_resume(
            self.base,
            topic="rencana belajar gitar dasar pemula",
            now=time.time(),
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["session_id"], "local-example-11")
        self.assertEqual(found["match_method"], "token")
        self.assertAlmostEqual(found["match_score"], 1.0, places=3)


class TestP9b32CounterfactualTrim(unittest.TestCase):
    """Counterfactual: if agent SEND query contaminated (measured with
    code repo above text task maker exactly)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mayo-p9b32-counter-"))
        self.base = self.tmp / "data"
        self.base.mkdir()

    def _seed(self, sid, task):
        st = store_mod.fresh_state(sid)
        st.update(
            phase="IDLE",
            task=task,
            waiting_for_user=True,
            updated_at=time.time() - 3600,
        )
        store_mod.save_state(self.base, sid, st)

    def test_kebun_contaminated_trimmed(self):
        """'plan garden vegetable small 20 pot budget 500 thousand' (8
        token, 5 match -> 0,625) -> token-trimmed 0,833, dropped
        ['500', 'thousand']. Shape on topic new."""
        self._seed("local-kebun", KEBUN_TASK)
        found = resume_mod.find_resume(
            self.base,
            topic="rencana kebun sayur kecil 20 pot anggaran 500 ribu",
            now=time.time(),
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["match_method"], "token-trimmed")
        self.assertEqual(found["dropped_tokens"], ["500", "ribu"])
        self.assertAlmostEqual(found["match_score"], 0.833, places=3)

    def test_bandung_contaminated_tail_detail_trimmed(self):
        """'plan family vacation bandung budget 15 million' (5
        token, 4 match -> 0,8 after discard 'million' only) ->
        token-trimmed 0,8, dropped ['million'] — discard-1 previously."""
        self._seed("local-bandung", BANDUNG_TASK)
        found = resume_mod.find_resume(
            self.base,
            topic="rencana liburan keluarga bandung anggaran 15 juta",
            now=time.time(),
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["match_method"], "token-trimmed")
        self.assertEqual(found["dropped_tokens"], ["juta"])
        self.assertAlmostEqual(found["match_score"], 0.8, places=3)

    def test_bandung_contaminated_non_tail_detail_fails_safe(self):
        """'family vacation bandung budget 15 million 4 days' -> None.
        Tail 'day' not token detail -> trimming stop before
        discard what also. FAIL SAFE (not wrong resume) — limit
        honest trim: detail that does not in tail not rescued."""
        self._seed("local-bandung", BANDUNG_TASK)
        self.assertIsNone(
            resume_mod.find_resume(
                self.base,
                topic="liburan keluarga bandung anggaran 15 juta 4 hari",
                now=time.time(),
            )
        )

    def test_gitar_contaminated_too_noisy_fails_safe(self):
        """'study plan guitar basic lesson 8 times a month cost 2
        million' (10 token, 6 match -> 0,6; after discard '2','million'
        5/8 = 0,625) -> None. Too many token middle not match
        ('8','times','a month') — trim <=2 tail not enough. FAIL
        SAFE."""
        self._seed("local-gitar", GITAR_TASK)
        self.assertIsNone(
            resume_mod.find_resume(
                self.base,
                topic="rencana belajar gitar dasar les 8 kali sebulan biaya 2 juta",
                now=time.time(),
            )
        )

    def test_gitar_short_contaminated_normal_path(self):
        """'learning guitar basic cost 2 million' -> token 0,833 WITHOUT
        trim: '2' match via '2-month' in text task maker
        (name file). Limit honest W-A: trim cannot distinguish
        number new details from number distinguisher — here number '2'
        indeed part from task origin, become path normal correct."""
        self._seed("local-gitar", GITAR_TASK)
        found = resume_mod.find_resume(
            self.base,
            topic="belajar gitar dasar biaya 2 juta",
            now=time.time(),
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["match_method"], "token")
        self.assertAlmostEqual(found["match_score"], 0.833, places=3)
        self.assertNotIn("dropped_tokens", found)

    def test_trim_via_tool_handler_kebun(self):
        """Result find via tool carry dropped_tokens for query
        contaminated garden (net safety visible agent if deviate)."""
        self._seed("local-kebun", KEBUN_TASK)
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {
                    "action": "find",
                    "topic": "rencana kebun sayur kecil 20 pot anggaran 500 ribu",
                },
                session_id="local-baru",
            )
        )
        self.assertTrue(out.get("found"), out)
        self.assertEqual(out.get("match_method"), "token-trimmed")
        self.assertEqual(out.get("dropped_tokens"), ["500", "ribu"])


if __name__ == "__main__":
    unittest.main()
