#!/usr/bin/env python3
"""-12-13: postcheck resolves a mechanism receipt
from the bare filename the agent cited; an invalid/stale receipt
does not become a verified artifact."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import gates  # noqa: E402
import store as _store  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="a2-receipt-"))
    rcpt = tmp / "receipts"
    rcpt.mkdir()
    ws = tmp / "ws"
    ws.mkdir()
    os.environ["MAYO_RECEIPTS_DIR"] = str(rcpt)
    now = time.time()
    task = {"created_at": now - 60, "contract_json": "{}"}

    good = rcpt / "form-verified-20261213T020000Z-aaaa1111.json"
    good.write_text(
        json.dumps(
            {
                "kind": "form-verified",
                "nonce": "aaaa1111",
                "submitted": True,
                "url": "http://127.0.0.1:8791/form",
                "readback": [
                    {"selector": "#nama", "match": True},
                    {"selector": "#kota", "match": True},
                ],
                "value_sha256": ["x" * 64, "y" * 64],
            }
        ),
        encoding="utf-8",
    )

    r = gates.postcheck_completion(
        task,
        [],
        checkpoint_evidence_texts=[f"selesai, receipt {good.name}"],
        cwd=str(ws),
    )
    check("nama receipt polos dikutip -> verified", r["verified"] is True, str(r))
    check("artefak = path receipt", any(good.name in a for a in r["artifacts"]))

    bad = rcpt / "form-verified-20261213T020100Z-bbbb2222.json"
    bad.write_text(
        json.dumps(
            {
                "kind": "form-verified",
                "nonce": "bbbb2222",
                "submitted": False,
                "readback": [{"selector": "#nama", "match": False}],
                "value_sha256": ["x" * 64],
            }
        ),
        encoding="utf-8",
    )
    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"receipt {bad.name}"], cwd=str(ws)
    )
    check("receipt submitted=false -> not verified", r["verified"] is False, str(r))

    mismatch = rcpt / "form-verified-20261213T020200Z-cccc3333.json"
    mismatch.write_text(
        json.dumps(
            {
                "kind": "form-verified",
                "submitted": True,
                "readback": [{"selector": "#nama", "match": False}],
                "value_sha256": ["x" * 64],
            }
        ),
        encoding="utf-8",
    )
    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"receipt {mismatch.name}"], cwd=str(ws)
    )
    check("readback mismatch -> not verified", r["verified"] is False, str(r))

    click = rcpt / "click-verified-20261213T020300Z-dddd4444.json"
    click.write_text(
        json.dumps(
            {
                "kind": "click-verified",
                "nonce": "dddd4444",
                "checks": {"verify_text_present": True},
                "target": {"id": "pilih-5", "matched": "Pilih 5"},
            }
        ),
        encoding="utf-8",
    )
    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"klik terbukti {click.name}"], cwd=str(ws)
    )
    check("click receipt sah -> verified", r["verified"] is True, str(r))

    click_bad = rcpt / "click-verified-20261213T020400Z-eeee5555.json"
    click_bad.write_text(
        json.dumps(
            {
                "kind": "click-verified",
                "checks": {"verify_text_present": False},
                "target": {"id": "pilih-5"},
            }
        ),
        encoding="utf-8",
    )
    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"{click_bad.name}"], cwd=str(ws)
    )
    check(
        "click receipt without a passing check -> not verified",
        r["verified"] is False,
        str(r),
    )

    stale = rcpt / "form-verified-20261201T020000Z-ffff6666.json"
    stale.write_text(good.read_text(encoding="utf-8"), encoding="utf-8")
    old = now - 86400
    os.utime(stale, (old, old))
    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"receipt lama {stale.name}"], cwd=str(ws)
    )
    check("pre-task receipt (stale) -> not verified", r["verified"] is False, str(r))

    r = gates.postcheck_completion(
        task,
        [],
        checkpoint_evidence_texts=["sudah selesai semua, percaya saja"],
        cwd=str(ws),
    )
    check("prose only -> still not verified", r["verified"] is False, str(r))

    r = gates.postcheck_completion(
        task, [], checkpoint_evidence_texts=[f"path penuh {good}"], cwd=str(ws)
    )
    check("path receipt penuh dikutip -> verified", r["verified"] is True, str(r))

    wrapped = str(good).replace("form-verified", "form-\nverified")
    r = gates.postcheck_completion(
        task, [], complete_evidence=f"receipt di {wrapped}", cwd=str(ws)
    )
    check(
        "path receipt terpotong wrap baris -> verified",
        r["verified"] is True and not r["missing_cited"],
        str(r),
    )

    r = gates.postcheck_completion(
        task,
        [],
        complete_evidence=(
            "receipt di /home/user/.local/share/browser-\n"
            "tools/receipts/tidak-ada-xyz.json"
        ),
        cwd=str(ws),
    )
    check(
        "a wrapped path that really does not exist -> still missing",
        r["verified"] is False and bool(r["missing_cited"]),
        str(r),
    )

    check(
        "unwrap does not join ordinary prose",
        gates.unwrap_wrapped_paths("kata-\nkata lain") == "kata-kata lain"
        and gates.unwrap_wrapped_paths("selesai -\nbesok") == "selesai -\nbesok",
    )

    # exact dedup normalisation — punctuation may differ, order may not.
    n = _store.normalize_objective
    check(
        "different final period = same key",
        n("Buka x.com dan cari kopi tubruk.") == n("buka x.com dan cari kopi tubruk"),
    )
    check(
        "opposite-meaning order = different key",
        n("liburan naik kereta, bukan pesawat")
        != n("liburan naik pesawat, bukan kereta"),
    )
    check(
        "different parameter = different key",
        n("belajar bahasa Jepang 3 bulan") != n("belajar bahasa Spanyol 3 bulan")
        and n("buat notes-on.md") != n("buat notes-off.md"),
    )

    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
