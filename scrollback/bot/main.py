"""Discord bot entrypoint.

Run with:
    python -m scrollback.bot.main

This module only handles Discord event routing.  Business logic lives in:
  scrollback/bot/slash.py   — /sb admin commands (replies only the admin sees)
  scrollback/bot/admin.py   — server settings shared by slash commands and the console
  scrollback/bot/user.py    — ?sb <question> in the Q&A channel
  scrollback/ingest/        — message fetching pipeline
  scrollback/query/         — retrieval and synthesis

Required Discord privileged intents (enable in Developer Portal):
  - Message Content Intent
  - Server Members Intent (for display name resolution)

  /sb …             admin commands (Manage Server), see slash.py
  ?sb <question>    ask, in the Q&A channel
  ?sb help          how to ask; points admins to /sb

Problems and news for the bot's owner go to the owner log (ownerlog.py):
the bot being added to or removed from a server, background jobs crashing,
and every few hours a check of what it needs on each server (bot/health.py).
"""
import asyncio

import discord

from .. import ownerlog
from ..config import BOT_COMMAND_PREFIX, CACHE_EXPIRE_DAYS, CHANNEL_REMOVED_WIPE_DAYS, DISCORD_BOT_TOKEN
from ..db import get_conn, init_pool
from ..identity import record_name
from ..ingest.fetcher import save_names
from discord import app_commands

from ..guild_data import channel_states, expire_removed_channels
from ..ingest import cache
from . import slash
from . import autosync, health
from .admin import _active_jobs as admin_jobs, _ensure_guild, _get_config, prefix_reply
from .user import handle_question


if not DISCORD_BOT_TOKEN:
    raise RuntimeError("DISCORD_BOT_TOKEN is not set.  Check your .env file.")

intents = discord.Intents.none()
intents.guilds          = True
intents.messages        = True
intents.message_content = True   # privileged intent
intents.members         = True   # privileged intent — needed for display name resolution

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
tree.add_command(slash.sb)
_synced = False




@client.event
async def on_ready():
    global _synced
    print(f"[BOT] Logged in as {client.user}  (prefix: {BOT_COMMAND_PREFIX})")
    if not _synced:
        _synced = True
        ownerlog.attach(client)
        ownerlog.report(ownerlog.INFO, f"Bot started: in {len(client.guilds)} server(s).")
        try:
            cmds = await tree.sync()
            print(f"[BOT] Slash commands registered: {', '.join(c.name for c in cmds)}")
        except discord.HTTPException as e:
            ownerlog.report(ownerlog.ERROR, f"Couldn't register the slash commands: {e}")
        client.loop.create_task(_housekeeping_loop())
        client.loop.create_task(_autosync_loop())
    for guild in client.guilds:
        await _save_guild_names(guild)


async def _housekeeping_loop() -> None:
    """Every 6 hours: wipe channels removed more than CHANNEL_REMOVED_WIPE_DAYS
    ago, delete cache rows unused for CACHE_EXPIRE_DAYS (if set), and check
    each server still gives the bot what it needs."""
    while True:
        def run():
            with get_conn() as conn:
                cur = conn.cursor()
                return expire_removed_channels(cur), cache.expire(cur)
        try:
            gone, expired = await asyncio.to_thread(run)
            for gid, cid in gone:
                ownerlog.report(ownerlog.INFO, f"Wiped removed channel {cid} (removed over "
                                               f"{CHANNEL_REMOVED_WIPE_DAYS} days ago).", gid)
            if expired:
                ownerlog.report(ownerlog.INFO, f"Cache: deleted {expired:,} rows unused for {CACHE_EXPIRE_DAYS} days.")
            await _check_servers()
        except Exception as e:
            ownerlog.report(ownerlog.ERROR, f"Housekeeping crashed: {type(e).__name__}: {str(e)[:300]}",
                            key="housekeeping")
        await asyncio.sleep(6 * 3600)


def _server_state(guild_id: int) -> tuple[int | None, dict, dict]:
    with get_conn() as conn:
        cur = conn.cursor()
        states = channel_states(cur, guild_id)
        cur.execute("SELECT channel_id, name FROM channels WHERE guild_id = %s", (guild_id,))
        names = dict(cur.fetchall())
    return _get_config(guild_id)[0], states, names


async def _check_servers() -> None:
    """The owner log hears about anything a set-up server no longer lets the bot do."""
    for guild in client.guilds:
        qa, states, names = await asyncio.to_thread(_server_state, guild.id)
        for level, text, key in health.check(guild, qa, states, names):
            ownerlog.report(level, text, guild, key)


async def _autosync_loop() -> None:
    """Every 5 minutes: run the daily sync for servers whose hour has come
    (bot/autosync.py), one after another.  A server with a sync already
    running is retried at the next check."""
    while True:
        try:
            for gid in await asyncio.to_thread(autosync.due):
                guild = client.get_guild(gid)
                if guild is None:
                    print(f"[AUTOSYNC] {gid}: bot isn't in this server; skipped")
                    continue
                if gid in admin_jobs:
                    continue
                print(f"[AUTOSYNC] {guild.name}: starting daily sync")
                await slash.run_autosync(guild)
        except Exception as e:
            ownerlog.report(ownerlog.ERROR, f"The daily sync loop crashed: {type(e).__name__}: {str(e)[:300]}",
                            key="autosync-loop")
        await asyncio.sleep(300)


async def _save_guild_names(guild: discord.Guild) -> None:
    def save():
        with get_conn() as conn:
            save_names(conn.cursor(), guild)
    try:
        await asyncio.to_thread(save)
    except Exception as e:
        print(f"[NAMES] could not save names for {guild.id}: {e}")


@client.event
async def on_guild_join(guild: discord.Guild):
    ownerlog.report(ownerlog.WARNING, f"The bot was added to this server ({guild.id}, "
                                      f"{guild.member_count or '?'} members).", guild, key="joined")
    await _save_guild_names(guild)


@client.event
async def on_guild_remove(guild: discord.Guild):
    ownerlog.report(ownerlog.ERROR, f"The bot was removed from this server ({guild.id}). Its stored data is "
                                    "kept; nothing is wiped automatically.", guild, key="removed")


@client.event
async def on_guild_update(before: discord.Guild, after: discord.Guild):
    if before.name != after.name:
        await _save_guild_names(after)


@client.event
async def on_guild_channel_update(before, after):
    if getattr(before, "name", None) != getattr(after, "name", None) and after.guild:
        await _save_guild_names(after.guild)


# ─── Name tracking ────────────────────────────────────────────────────────────
# Exact name history from now on: the name on each live message as it was
# sent, plus nickname/username change events.  Only for servers that have set
# the bot up (a guild_config row exists).  The cache skips the DB when nothing
# changed.

_last_names: dict[tuple, str] = {}


def _record_if_enabled(guild_id, user_id, kind, name, at, source, msg_id=None) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM guild_config WHERE guild_id = %s", (guild_id,))
        if cur.fetchone():
            record_name(cur, guild_id, user_id, kind, name, at, source, msg_id)


async def _observe(guild_id, user_id, kind, name, at, source, msg_id=None) -> None:
    key = (guild_id, user_id, kind)
    if not name or _last_names.get(key) == name:
        return
    _last_names[key] = name
    try:
        await asyncio.to_thread(_record_if_enabled, guild_id, user_id, kind, name, at, source, msg_id)
    except Exception as e:
        print(f"[NAMES] failed to record {kind} for {user_id}: {e}")


@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.display_name != after.display_name:
        await _observe(after.guild.id, after.id, "display", after.display_name,
                       discord.utils.utcnow(), "event")


@client.event
async def on_user_update(before: discord.User, after: discord.User):
    now = discord.utils.utcnow()
    for guild in after.mutual_guilds:
        if before.name != after.name:
            await _observe(guild.id, after.id, "username", after.name, now, "event")
        member = guild.get_member(after.id)
        if member and before.display_name != after.display_name:
            await _observe(guild.id, after.id, "display", member.display_name, now, "event")


@client.event
async def on_message(msg: discord.Message):
    if msg.author.bot or not msg.guild:
        return

    await _observe(msg.guild.id, msg.author.id, "display", msg.author.display_name,
                   msg.created_at, "message", msg.id)
    await _observe(msg.guild.id, msg.author.id, "username", msg.author.name,
                   msg.created_at, "message", msg.id)

    content = msg.content.strip()
    prefix  = BOT_COMMAND_PREFIX + " "

    if not content.startswith(prefix) and content != BOT_COMMAND_PREFIX:
        return

    guild_id = msg.guild.id
    _ensure_guild(guild_id)
    qa_channel_id, _ = _get_config(guild_id)

    tail    = content[len(BOT_COMMAND_PREFIX):].strip()
    command = tail.split()[0].lower() if tail else "help"

    hint = prefix_reply(command, qa_channel_id)
    if hint:
        await msg.reply(hint, allowed_mentions=discord.AllowedMentions.none())
        return

    # ── Questions (Q&A channel only) ──────────────────────────────────────────
    if msg.channel.id == qa_channel_id:
        try:
            await handle_question(msg, tail)
        except discord.Forbidden:
            level, text, key = health.cant_answer(msg.channel)
            ownerlog.report(level, text, msg.guild, key)


def main():
    init_pool()
    client.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    main()
