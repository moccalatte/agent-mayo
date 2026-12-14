"""Hard per-platform rules for mining.

These rules have no off switch: they are the user's per-platform
usage limits. The mining pipeline enforces them deterministically in
``mining_collect`` before any raw item is written, so the agent cannot
collect through a forbidden action (a comment on X, any DM, a
non-``only_me`` Facebook post), and the denial names the rule.

Action vocabulary (what the agent did to obtain the items): read,
post, comment, reply, quote, share, repost, dm, add_connection, join.
``dm`` covers DMs/messages on every platform. ``reply`` is a direct
reply to a post; ``comment`` is a comment on a post; ``quote`` is a
quote repost. Shopee adds three commerce actions: ``create_link``
(make an affiliate link, allowed), ``checkout`` and ``buy`` (both
denied unless the user orders that exact purchase).

Facebook post/share/quote additionally require audience ``only_me``.
"""

from __future__ import annotations

# platform -> action -> (allowed, note)
# ``note`` is shown to the agent so it can correct course, not just fail.
RULES: dict[str, dict[str, tuple[bool, str]]] = {
    "facebook": {
        "read": (True, "reading is fine"),
        "post": (True, "only with audience 'only_me'"),
        "comment": (False, "Facebook: NO comments/replies, ever"),
        "reply": (False, "Facebook: NO comments/replies, ever"),
        "quote": (True, "only with audience 'only_me'"),
        "share": (True, "only with audience 'only_me'"),
        "repost": (True, "only with audience 'only_me'"),
        "dm": (False, "Facebook: NO messages"),
        "add_connection": (True, "adding a friend is fine"),
        "join": (True, "joining a group is fine"),
    },
    "threads": {
        "read": (True, "reading is fine"),
        "post": (True, "posting is fine"),
        "comment": (True, "comments allowed; casual language, on-topic, never AI-like"),
        "reply": (True, "replies allowed; casual language, on-topic, never AI-like"),
        "quote": (True, "quoting is fine"),
        "share": (True, "sharing is fine"),
        "repost": (True, "reposting is fine"),
        "dm": (False, "Threads: NO DMs/messages"),
        "add_connection": (True, "following is fine"),
        "join": (True, "n/a"),
    },
    "x": {
        "read": (True, "reading is fine"),
        "post": (True, "posting is fine"),
        "comment": (False, "X: NO direct comments"),
        "reply": (False, "X: NO direct replies/comments"),
        "quote": (True, "quote RT allowed; match the post's language, never AI-like"),
        "share": (True, "sharing is fine"),
        "repost": (True, "reposting is fine"),
        "dm": (False, "X: NO DMs/messages"),
        "add_connection": (True, "following is fine"),
        "join": (True, "n/a"),
    },
    "reddit": {
        "read": (True, "reading is fine"),
        "post": (True, "posting is fine"),
        "comment": (True, "comments allowed, only on busy posts, on-topic"),
        "reply": (True, "replies allowed, only on busy posts, on-topic"),
        "quote": (True, "quoting is fine"),
        "share": (True, "sharing is fine"),
        "repost": (True, "crossposting is fine"),
        "dm": (False, "Reddit: NO DMs/messages"),
        "add_connection": (True, "following is fine"),
        "join": (True, "do not join random subreddits; occasional test joins are fine"),
    },
    "linkedin": {
        "read": (True, "reading is fine"),
        "post": (False, "LinkedIn: NO posts"),
        "comment": (False, "LinkedIn: NO comments/replies"),
        "reply": (False, "LinkedIn: NO comments/replies"),
        "quote": (False, "LinkedIn: NO shares/reposts"),
        "share": (False, "LinkedIn: NO shares/reposts"),
        "repost": (False, "LinkedIn: NO shares/reposts"),
        "dm": (False, "LinkedIn: NO DMs/messages"),
        "add_connection": (
            True,
            "add connection ONLY when the user asks separately; "
            "the server click guard blocks it otherwise",
        ),
        "join": (True, "joining a group is fine"),
    },
    "instagram": {
        "read": (True, "reading is fine"),
        "post": (True, "posting is fine"),
        "comment": (True, "comments allowed, only high-engagement posts"),
        "reply": (True, "replies allowed, only high-engagement posts"),
        "quote": (True, "quoting is fine"),
        "share": (True, "sharing is fine"),
        "repost": (True, "reposting is fine"),
        "dm": (False, "Instagram: NO DMs/messages"),
        "add_connection": (True, "following is fine"),
        "join": (True, "n/a"),
    },
    # Shopee is a shop, not a social feed. Reading/comparing products
    # and making an affiliate link are allowed; buying is not:
    # checkout/buy are denied here deterministically, before anything
    # is written. Sharing means sharing a link already made, once,
    # where the user asked; never mass-share or spam.
    "shopee": {
        "read": (True, "reading/searching/comparing products is fine"),
        "create_link": (
            True,
            "making an affiliate link (custom link / offer) is ALLOWED",
        ),
        "share": (
            True,
            (
                "sharing a made affiliate link where the user asked, "
                "once — NOT mass-share/spam"
            ),
        ),
        "post": (False, "Shopee: not a posting platform"),
        "comment": (False, "Shopee: NO comments"),
        "reply": (False, "Shopee: NO replies"),
        "quote": (False, "Shopee: NO quote/repost"),
        "repost": (False, "Shopee: NO repost"),
        "dm": (False, "Shopee: NO messages/seller chat without a user order"),
        "add_connection": (False, "Shopee: not a social network"),
        "join": (False, "Shopee: NO joining arbitrary groups/communities"),
        "checkout": (
            False,
            "Shopee: checkout FORBIDDEN without an explicit per-case user order",
        ),
        "buy": (
            False,
            "Shopee: buying FORBIDDEN without an explicit per-case user order",
        ),
    },
}

# Actions that need audience == "only_me" on platforms that allow them.
ONLY_ME_ACTIONS = {"post", "quote", "share", "repost"}

PLATFORMS = tuple(sorted(RULES))
ACTIONS = (
    "read",
    "post",
    "comment",
    "reply",
    "quote",
    "share",
    "repost",
    "dm",
    "add_connection",
    "join",
    "create_link",
    "checkout",
    "buy",
)


def check_action(platform: str, action: str, audience: str = "") -> tuple[bool, str]:
    """(allowed, reason) for one platform action.

    Unknown platform or unknown action -> deny (fail-closed). Facebook
    post/quote/share/repost without audience 'only_me' -> deny.
    """
    plat = (platform or "").strip().lower()
    act = (action or "").strip().lower()
    if plat not in RULES:
        return False, f"unknown platform '{platform}' (fail-closed)"
    if act not in RULES[plat]:
        return False, f"unknown action '{action}' for {plat} (fail-closed)"
    allowed, note = RULES[plat][act]
    if not allowed:
        return False, f"{plat}: action '{act}' FORBIDDEN — {note}"
    if (
        plat == "facebook"
        and act in ONLY_ME_ACTIONS
        and (audience or "").strip().lower() != "only_me"
    ):
        return False, (
            "facebook: action '%s' FORBIDDEN without audience "
            "'only_me' (given %r)" % (act, audience or "-")
        )
    return True, note
