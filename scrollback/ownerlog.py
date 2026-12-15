"""The owner log: problems and news from every server, posted to one Discord
channel for the person who runs the bot (not for server admins).

Set in .env (the console's /log writes these; nothing here goes into backups):
  LOG_CHANNEL_ID   where to post; empty = off (everything still goes to the terminal)
  OWNER_USER_ID    pinged when something needs the owner; empty = no pings
  LOG_LEVEL        errors | warnings | all  (default warnings)

Levels:
  error    needs the owner: lost access to a channel, can't post answers,
           removed from a server, a background job crashed, daily sync
           failed twice in a row.  The owner is pinged.
  warning  worth knowing: a sync that didn't finish, a server reaching its
           daily limit, the backup model in use, a question that failed.
  info     routine news (daily sync results, wipes), only at LOG_LEVEL=all.

An error or warning is posted at most once a UTC day per problem (the `key`),
so a broken channel doesn't post every few minutes; the terminal gets every
occurrence.  The bot re-reads the three settings when .env changes, so /log
applies without a restart.  Posts name servers and channels and give counts,
never message text or member IDs.

Posting needs the running bot (attach()); elsewhere report() only prints.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from . import config, envfile

ERROR, WARNING, INFO = "error", "warning", "info"
LEVELS = {"errors": (ERROR,), "warnings": (ERROR, WARNING), "all": (ERROR, WARNING, INFO)}
DEFAULT_LEVEL = "warnings"
KEYS = ("LOG_CHANNEL_ID", "OWNER_USER_ID", "LOG_LEVEL")
_ICONS = {ERROR: "🚨", WARNING: "⚠️", INFO: "ℹ️"}

_client = None
_seen: dict[tuple, str] = {}          # problem -> UTC day last posted
_cached: tuple[float | None, dict] | None = None


def attach(client) -> None:
    """Post through this bot client from now on."""
    global _client
    _client = client


def _int(v) -> int | None:
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


def settings() -> dict:
    """{'channel', 'owner', 'level'}: from the .env file (re-read when it
    changes), or the environment when there's no file."""
    global _cached
    path = config.ENV_PATH
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = None
    if _cached is None or _cached[0] != mtime:
        raw = envfile.read(path) if mtime is not None else {k: os.environ.get(k) for k in KEYS}
        level = (raw.get("LOG_LEVEL") or DEFAULT_LEVEL).strip().lower()
        _cached = (mtime, {"channel": _int(raw.get("LOG_CHANNEL_ID")), "owner": _int(raw.get("OWNER_USER_ID")),
                           "level": level if level in LEVELS else DEFAULT_LEVEL})
    return dict(_cached[1])


def _guild_name(guild) -> tuple[int | None, str | None]:
    if guild is None:
        return None, None
    if isinstance(guild, int):
        g = _client.get_guild(guild) if _client is not None else None
        return guild, (g.name if g else f"server {guild}")
    return guild.id, getattr(guild, "name", None) or f"server {guild.id}"


def format_post(level: str, text: str, server: str | None, owner: int | None) -> str:
    from discord.utils import escape_markdown
    head = f"{_ICONS[level]} " + (f"**{escape_markdown(server)}** · " if server else "")
    ping = f" <@{owner}>" if level == ERROR and owner else ""
    return (head + text)[:2000 - len(ping)] + ping


def report(level: str, text: str, guild=None, key=None) -> bool:
    """Log a problem or news item.  guild: a Guild, a server id, or None for
    the whole bot.  key: what makes two reports the same problem (default:
    the text).  Returns True if it was sent to the log channel."""
    gid, name = _guild_name(guild)
    print(f"[{level.upper()}] {name + ': ' if name else ''}{text}", flush=True)
    if level != INFO:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        problem = (level, gid, key if key is not None else text)
        if _seen.get(problem) == day:
            return False
        _seen[problem] = day
    st = settings()
    if _client is None or not st["channel"] or level not in LEVELS[st["level"]]:
        return False
    content = format_post(level, text, name, st["owner"])
    coro = _post(st["channel"], content, st["owner"] if level == ERROR else None)
    loop = _client.loop
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        loop.create_task(coro)
    else:                                     # from a worker thread
        asyncio.run_coroutine_threadsafe(coro, loop)
    return True


_post_failed: str | None = None


async def _post(channel_id: int, content: str, ping: int | None) -> None:
    import discord
    global _post_failed
    mentions = (discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(ping)])
                if ping else discord.AllowedMentions.none())
    try:
        ch = _client.get_channel(channel_id) or await _client.fetch_channel(channel_id)
        await ch.send(content, allowed_mentions=mentions)
    except Exception as e:                    # the log channel itself is broken: say so once a day
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if _post_failed != day:
            _post_failed = day
            print(f"[LOG] couldn't post to the log channel {channel_id}: {type(e).__name__}: {e}", flush=True)


def clear() -> None:
    """Forget what was posted today (tests)."""
    global _cached, _post_failed
    _seen.clear()
    _cached, _post_failed = None, None
