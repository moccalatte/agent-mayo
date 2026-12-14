#!/usr/bin/env python3
"""Tests for mayo-memory: triage + dream via session_search.

Stdlib only. Run: python3 test_b7_dispatch.py
(from plugins/mayo-memory/tests/; imports the LIVE plugin dir.)

What is tested (no live state.db, no gateway):
1. fetch_transcript_via_dispatch: short read shape (no paging),
   long session (head 20 + tail 10 -> scroll forward from the head
   end to the tail), error -> raise.
2. fetch_last_user_ts_via_dispatch: last user timestamp, ignores
   '[Continuing', failure -> None.
3. score_session/score_sessions: IDENTICAL scores between the
   legacy SQL path and the provider (dispatch) path on the same
   corpus — teach keep, Q&A junk, memory-write junk.
4. Legacy fail-LOUD: unrecognised schema -> SchemaMismatchError
   (not a silent neutral score); score_sessions re-raises it.
5. triage_proposals + Store.dream use the provider (no SQL):
   topic from the first user message, junk marked triage:junk.
6. _vault() uses the config override (register) before the env.
"""

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from triage import (
    fetch_last_user_ts_via_dispatch,
    fetch_transcript_via_dispatch,
    score_session,
    score_sessions,
    SchemaMismatchError,
)
from store import Store

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


TMP = Path(tempfile.mkdtemp(prefix="mayo-memory-b7-"))
NOW = 1796192000.0


def make_state_db(path: Path, *, drop_sessions_col: str | None = None) -> None:
    """Fixture state.db: 3 sessions (teach / Q&A / memory-write)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    sess_cols = (
        "id TEXT PRIMARY KEY, title TEXT, source TEXT, started_at REAL, model TEXT"
    )
    if drop_sessions_col:
        sess_cols = sess_cols.replace(f", {drop_sessions_col} TEXT", "")
    con.execute(f"CREATE TABLE sessions ({sess_cols})")
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT,"
        " role TEXT, content TEXT, timestamp REAL, tool_name TEXT)"
    )
    sessions = [
        ("s-teach", "Teach", "cli", NOW - 7200, "m"),
        ("s-qa", "Tanya jawab", "cli", NOW - 3600, "m"),
        ("s-write", "Sudah ditulis", "cli", NOW - 1800, "m"),
        ("s-long", "Sesi panjang", "cli", NOW - 900, "m"),
    ]
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?)", sessions)
    msgs = [
        ("s-teach", "user", "Catat ya: warna kucingku adalah ungu.", NOW - 7200, None),
        ("s-teach", "assistant", "Siap, warna kucingmu ungu.", NOW - 7100, None),
        ("s-qa", "user", "Apa warna kucingku?", NOW - 3600, None),
        ("s-qa", "assistant", "Warna kucingmu ungu.", NOW - 3500, None),
        ("s-write", "user", "Catat ya: warna kucingku adalah ungu.", NOW - 1800, None),
        ("s-write", "assistant", "Sudah dicatat.", NOW - 1700, "memory_remember"),
        ("s-long", "user", "[Continuing from previous session]", NOW - 900, None),
    ]
    mid = 1
    for sid, role, content, ts, tool in msgs:
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (mid, sid, role, content, ts, tool),
        )
        mid += 1
    # Long session: 40 numbered user messages (ids 8..47).
    for i in range(40):
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (
                mid,
                "s-long",
                "user",
                f"pesan panjang nomor {i} soal jadwal les",
                NOW - 900 + i,
                None,
            ),
        )
        mid += 1
    con.commit()
    con.close()


def dispatch_from_db(db_path: Path):
    """Fake dispatcher MIMICKING the built-in session_search tool
    over the SQLite fixture: read shape (head 20 + tail 10,
    truncated) + scroll shape (+-window) + discovery unused here."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT id, session_id, role, content, timestamp, tool_name "
        "FROM messages ORDER BY id ASC"
    ).fetchall()
    con.close()
    by_session: dict[str, list[dict]] = {}
    for mid, sid, role, content, ts, tool in rows:
        by_session.setdefault(sid, []).append(
            {
                "id": mid,
                "role": role,
                "content": content,
                "timestamp": ts,
                "tool_name": tool,
            }
        )

    def dispatch(name, args):
        assert name == "session_search", name
        sid = args["session_id"]
        msgs = by_session.get(sid, [])
        if not msgs:
            return json.dumps(
                {"success": False, "error": f"session_id not found: {sid}"}
            )
        window = int(args.get("window", 5))
        if "around_message_id" in args and args["around_message_id"] is not None:
            anchor = int(args["around_message_id"])
            idx = next((i for i, m in enumerate(msgs) if m["id"] == anchor), None)
            if idx is None:
                return json.dumps({"success": False, "error": "anchor not in session"})
            lo, hi = max(0, idx - window), min(len(msgs), idx + window + 1)
            win = msgs[lo:hi]
            return json.dumps(
                {
                    "success": True,
                    "mode": "scroll",
                    "session_id": sid,
                    "around_message_id": anchor,
                    "window": window,
                    "messages": [dict(m, anchor=(m["id"] == anchor)) for m in win],
                    "messages_before": lo,
                    "messages_after": len(msgs) - hi,
                }
            )
        head, tail = 20, 10
        truncated = len(msgs) > head + tail
        shown = msgs if not truncated else msgs[:head] + msgs[-tail:]
        return json.dumps(
            {
                "success": True,
                "mode": "read",
                "session_id": sid,
                "session_meta": {"title": sid, "source": "cli", "model": "m"},
                "message_count": len(msgs),
                "truncated": truncated,
                "messages": shown,
            }
        )

    return dispatch


DB = TMP / "state.db"
make_state_db(DB)
DISPATCH = dispatch_from_db(DB)

print("== B7 fetch_transcript_via_dispatch ==")
rows = fetch_transcript_via_dispatch(DISPATCH, "s-teach")
check(
    "short session: 2 rows, (role, content, tool) shape",
    rows
    == [
        ("user", "Catat ya: warna kucingku adalah ungu.", ""),
        ("assistant", "Siap, warna kucingmu ungu.", ""),
    ],
    str(rows),
)
rows_long = fetch_transcript_via_dispatch(DISPATCH, "s-long")
check(
    "long session, 41 messages: ALL rows fetched via paging",
    len(rows_long) == 41,
    f"n={len(rows_long)}",
)
check(
    "long session: middle not lost (number 19 present)",
    any("nomor 19" in c for _, c, _ in rows_long),
)
check(
    "long session: ascending id order",
    [c for _, c, _ in rows_long][0].startswith("[Continuing"),
)
try:
    fetch_transcript_via_dispatch(DISPATCH, "tidak-ada")
    check("unknown session -> raise", False)
except Exception:
    check("unknown session -> raise", True)

print("== B7 fetch_last_user_ts_via_dispatch ==")
ts = fetch_last_user_ts_via_dispatch(DISPATCH, "s-teach")
check("last user timestamp s-teach", ts == NOW - 7200, str(ts))
ts_long = fetch_last_user_ts_via_dispatch(DISPATCH, "s-long")
check(
    "ignore '[Continuing' (take the last numbered message)",
    ts_long == NOW - 900 + 39,
    str(ts_long),
)
check(
    "unknown session -> None",
    fetch_last_user_ts_via_dispatch(DISPATCH, "tidak-ada") is None,
)

print("== B7 legacy SQL vs provider dispatch scores: PARITY ==")
for sid in ("s-teach", "s-qa", "s-write"):
    legacy = score_session(str(DB), sid)
    via = score_session(
        None,
        sid,
        transcript_provider=lambda s, d=DISPATCH: fetch_transcript_via_dispatch(d, s),
    )
    check(
        f"{sid}: same score ({legacy['score']}=={via['score']})",
        legacy["score"] == via["score"]
        and legacy["keep"] == via["keep"]
        and legacy["reasons"] == via["reasons"],
        f"legacy={legacy} via={via}",
    )
    check(
        f"{sid}: same topic",
        legacy["topic"] == via["topic"],
        f"{legacy['topic']!r} vs {via['topic']!r}",
    )
check("s-teach keep (new teach)", score_session(str(DB), "s-teach")["keep"] is True)
check("s-qa junk (Q&A only)", score_session(str(DB), "s-qa")["keep"] is False)
check(
    "s-write junk (memory_remember already in session)",
    score_session(str(DB), "s-write")["keep"] is False,
)


def prov(s):
    return fetch_transcript_via_dispatch(DISPATCH, s)


multi_legacy = score_sessions(str(DB), ["s-teach", "s-qa", "s-write"])
multi_via = score_sessions(
    None, ["s-teach", "s-qa", "s-write"], transcript_provider=prov
)
check(
    "score_sessions: parity on all sessions",
    all(
        multi_legacy[s]["score"] == multi_via[s]["score"]
        and multi_legacy[s]["keep"] == multi_via[s]["keep"]
        for s in multi_legacy
    ),
)

print("== B7 legacy fail-LOUD ==")
BAD = TMP / "bad.db"
make_state_db(BAD)
con = sqlite3.connect(str(BAD))
con.execute("ALTER TABLE messages DROP COLUMN tool_name")
con.commit()
con.close()
try:
    score_session(str(BAD), "s-teach")
    check("broken schema -> SchemaMismatchError", False)
except SchemaMismatchError as exc:
    check("broken schema -> SchemaMismatchError", "UNRECOGNISED" in str(exc), str(exc))
except Exception as exc:
    check(
        "broken schema -> SchemaMismatchError",
        False,
        f"wrong type: {type(exc).__name__}",
    )
try:
    score_sessions(str(BAD), ["s-teach"])
    check("score_sessions broken schema -> raise", False)
except SchemaMismatchError:
    check("score_sessions broken schema -> raise", True)

print("== B7 Store.dream + triage_proposals via provider ==")
VAULT = TMP / "vault"
VAULT.mkdir()
(VAULT / "proposals").mkdir()
(VAULT / "_staging").mkdir()
DATA = TMP / "data"
DATA.mkdir()
st = Store(VAULT, DATA / "mayo-memory.db")
for sid in ("s-teach", "s-qa", "s-write"):
    st.queue_session(sid)
out = st.dream(
    "light",
    session_db=None,
    transcript_provider=prov,
    last_user_ts_provider=lambda s: fetch_last_user_ts_via_dispatch(DISPATCH, s),
)
proposed = {p["target"] for p in out.get("proposed", [])}
junk = {j["session_id"] for j in out.get("triaged_junk", [])}
check(
    "dream via provider: s-teach proposed",
    "s-teach" in proposed,
    str(out.get("proposed")),
)
check(
    "dream via provider: s-qa + s-write junk (no proposal)",
    junk == {"s-qa", "s-write"},
    str(out.get("triaged_junk")),
)
topics = {p["target"]: p.get("topic", "") for p in out.get("proposed", [])}
check(
    "dream via provider: topic = first user message",
    topics.get("s-teach", "").startswith("Catat ya: warna kucingku"),
    str(topics),
)
# Legacy SQL in the same dream must give the same result — in a
# SEPARATE vault (the first vault already holds the s-teach draft,
# so a second run there would skip as a duplicate).
VAULT2 = TMP / "vault2"
VAULT2.mkdir()
(VAULT2 / "proposals").mkdir()
(VAULT2 / "_staging").mkdir()
DATA2 = TMP / "data2"
DATA2.mkdir()
st2 = Store(VAULT2, DATA2 / "mayo-memory2.db")
for sid in ("s-teach", "s-qa", "s-write"):
    st2.queue_session(sid)
out2 = st2.dream("light", session_db=str(DB))
check(
    "dream legacy SQL: same result as provider",
    {p["target"] for p in out2.get("proposed", [])} == proposed
    and {j["session_id"] for j in out2.get("triaged_junk", [])} == junk,
    f"legacy proposed={out2.get('proposed')} junk={out2.get('triaged_junk')}",
)
st.close()
st2.close()

print("== B7 V3 vault from config ==")
_PKG2 = TMP / "pkg"
_PKG2.mkdir(exist_ok=True)
_PLUGIN_DIR = Path(__file__).resolve().parent.parent
if not (_PKG2 / "mayo_memory").exists():
    os.symlink(_PLUGIN_DIR, _PKG2 / "mayo_memory")
sys.path.insert(0, str(_PKG2))
import mayo_memory as mm  # noqa: E402 -- sys.path setup above

mm._VAULT_OVERRIDE = "/tmp/b7-vault-config"
check("config vault wins over env+default", mm._vault() == Path("/tmp/b7-vault-config"))
mm._VAULT_OVERRIDE = None
os.environ["MAYO_VAULT"] = "/tmp/b7-vault-env"
mm._VAULT_ENV_WARNED = False
check(
    "env MAYO_VAULT fallback (deprecated) without config",
    mm._vault() == Path("/tmp/b7-vault-env"),
)
del os.environ["MAYO_VAULT"]
check(
    "default ~/vault/mayo without config+env",
    mm._vault() == Path("~/vault/mayo").expanduser(),
)


# register() captures ctx.dispatch_tool + the config vault.
class _FakeCtx:
    def __init__(self):
        self.tools = {}
        self.hooks = {}

    def register_tool(self, name, toolset, schema, handler):
        self.tools[name] = handler

    def register_hook(self, *a, **k):
        pass

    def register_system_prompt_section(self, *a, **k):
        pass

    def register_command(self, *a, **k):
        pass

    def dispatch_tool(self, name, args):
        return DISPATCH(name, args)

    def get_config(self, key, default=None):
        return "/tmp/b7-vault-config" if key == "vault" else default


mm.register(_FakeCtx())
check("register: _DISPATCH_TOOL captured", mm._DISPATCH_TOOL is not None)
check("register: config vault captured", mm._vault() == Path("/tmp/b7-vault-config"))
# memory_dream end-to-end via ctx.dispatch_tool: temporary vault +
# data dir (no plugin_storage on the VM), a queue of 3 sessions,
# then call the handler with a NONEXISTENT legacy session_db — if
# the dispatch path is used, that param is ignored and dream runs.
V3 = TMP / "v3vault"
V3.mkdir()
(V3 / "proposals").mkdir()
(V3 / "_staging").mkdir()
DATA3 = TMP / "v3data"
DATA3.mkdir()
st3 = Store(V3, DATA3 / "seed.db")
for sid in ("s-teach", "s-qa", "s-write"):
    st3.queue_session(sid)
st3.close()
fake = _FakeCtx()
mm.register(fake)
# register() fills _VAULT_OVERRIDE from ctx.get_config — override
# again to the temporary vault AFTER register.
mm._VAULT_OVERRIDE = str(V3)
mm._data_dir = lambda: DATA3
dream_out = json.loads(
    fake.tools["memory_dream"]({"mode": "light", "session_db": "/tidak-ada/state.db"})
)
check(
    "memory_dream via ctx.dispatch_tool: ok despite missing session_db",
    dream_out.get("ok") is True,
    str(dream_out)[:300],
)
check(
    "memory_dream via dispatch: s-teach proposed",
    "s-teach" in {p["target"] for p in dream_out.get("proposed", [])},
    str(dream_out.get("proposed")),
)
check(
    "memory_dream via dispatch: s-qa + s-write junk",
    {"s-qa", "s-write"} == {j["session_id"] for j in dream_out.get("triaged_junk", [])},
    str(dream_out.get("triaged_junk")),
)

print(f"\n== B7 mayo-memory: {PASS} passed, {FAIL} failed ==")
sys.exit(1 if FAIL else 0)
