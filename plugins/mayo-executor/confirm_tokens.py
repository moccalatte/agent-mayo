"""One-time cross-session abandon confirmation tokens.

The hole (hardening): ``mayo_task_abandon`` accepted
``confirm_other_session=true`` from the agent alone — the agent could
self-confirm abandoning another session's task with no user input at
all, because the tool call for a real user confirmation and a
self-confirmation looked identical.

Fix at tool level: a cross-session abandon now needs a ONE-TIME TOKEN
that only the OPERATOR (CLI) can mint. The token is:

- minted by ``hermes mayo-executor confirm-token --task <id>`` and
  printed to the operator, who hands it to the user; the user pastes
  it into the chat (or the operator runs the abandon directly);
- bound to one task_id, single-use, TTL 600 s (default);
- stored only as SHA-256 in the executor DB (never the plaintext);
- consumed on first successful verification — replay fails.

An agent CANNOT mint a token (no tool exposes minting) and cannot
guess one (128-bit entropy). A self-confirming agent that invents a
token string fails verification and the attempt is ledgered
(``abandon_refused`` + ``confirm_token_invalid``). The residual risk
is an agent replaying a token the user already pasted for the same
task inside its TTL — bounded by single-use + task binding + TTL,
and still traceable: mint and use are both ledgered.

Same-session abandon needs no token (unchanged). Local operator
abandon via CLI (caller_session_id="") needs no token either — the
operator IS the confirmation channel.
"""

from __future__ import annotations

import hashlib
import secrets
import time

TOKEN_TTL_S = 600


def mint_token():
    """A fresh token (printable, ~128-bit entropy)."""
    return "mayo-cf-" + secrets.token_urlsafe(18)


def token_hash(token):
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def mint_for_task(store, task_id, ttl_s=TOKEN_TTL_S):
    """Mint + store a token for one task. Returns (token, expires_at)."""
    token = mint_token()
    expires_at = time.time() + max(60, int(ttl_s))
    store.create_confirm_token(task_id, token_hash(token), expires_at)
    return token, expires_at


def verify_token(store, task_id, token):
    """True iff the token is valid for this task right now — WITHOUT
    consuming it (peek).,: the ownership gate for
    checkpoint/complete/pause/resume peeks first and consumes only
    when the call will actually succeed, so a token is never burned
    by a later gate failure. See verify_and_consume for the consuming
    variant (still used by abandon, whose check is its last gate)."""
    if not token:
        return False
    return bool(store.verify_confirm_token(task_id, token_hash(token)))


def verify_and_consume(store, task_id, token):
    """True iff the token is valid for this task right now; consumes it.

    Invalid / expired / already-used / other-task tokens return False
    and are NOT consumed (an invalid guess must not burn a real token).
    """
    if not token:
        return False
    return bool(store.consume_confirm_token(task_id, token_hash(token)))
