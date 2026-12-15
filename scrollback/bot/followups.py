"""Follow-up questions: recent answers kept in memory so a question can build
on one.

A `?sb` question that replies to one of the bot's answers follows it up,
and so does a reply to that follow-up (up to MAX_CHAIN exchanges are passed
on).  A question that isn't a reply gets the member's own last exchange, if
it was within SOFT_WINDOW, marked as possibly unrelated.

Exchanges live only in this process for TTL and are never written to the
database, so they aren't in backups and nothing needs wiping; a restart
forgets them (replies to an answer the bot no longer remembers are rebuilt
from the Discord messages, see user.py).
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..query.synthesis import Exchange

TTL = 3600                  # seconds an answer can be followed up by replying to it
SOFT_WINDOW = 600           # seconds a member's last exchange is offered to their next question
MAX_CHAIN = 3               # earlier exchanges passed to a follow-up, at most


@dataclass
class _Entry:
    guild_id: int
    exchange: Exchange
    chain: list[Exchange]   # the earlier exchanges this one followed up, oldest first
    at: float


_by_message: dict[int, _Entry] = {}          # each message of an answer -> its exchange
_last: dict[tuple[int, int], _Entry] = {}    # (guild, member) -> their latest exchange


def _prune(now: float) -> None:
    for store in (_by_message, _last):
        for key in [k for k, e in store.items() if now - e.at > TTL]:
            del store[key]


def remember(guild_id: int, user_id: int, message_ids: list[int], exchange: Exchange,
             chain: list[Exchange] | None = None, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    _prune(now)
    entry = _Entry(guild_id, exchange, list(chain or []), now)
    for mid in message_ids:
        _by_message[mid] = entry
    _last[(guild_id, user_id)] = entry


def for_reply(guild_id: int, message_id: int, now: float | None = None) -> list[Exchange] | None:
    """The exchanges a reply to this message follows up, oldest first, or
    None if it isn't a remembered answer."""
    now = time.monotonic() if now is None else now
    e = _by_message.get(message_id)
    if not e or e.guild_id != guild_id or now - e.at > TTL:
        return None
    return (e.chain + [e.exchange])[-MAX_CHAIN:]


def recent(guild_id: int, user_id: int, now: float | None = None) -> list[Exchange] | None:
    """The member's last exchange if it was within SOFT_WINDOW."""
    now = time.monotonic() if now is None else now
    e = _last.get((guild_id, user_id))
    if not e or now - e.at > SOFT_WINDOW:
        return None
    return [e.exchange]


def clear() -> None:
    _by_message.clear()
    _last.clear()
