"""Discord message fetcher.

Responsibility: pull raw messages from Discord and write them to the `messages`
and `identities` tables.  After each batch is stored, the online profiler
updates `channel_profiles` with lightweight statistics and pattern detection.

Channel access — two independent layers
----------------------------------------
Layer 1 (Discord permissions): If the bot has no read access to a channel,
  channel.history() raises discord.Forbidden.  The fetcher catches this,
  skips the channel and returns it as a problem (the sync result and the
  owner log say so).  Discord's permission system decides; nothing to set.

Layer 2 (opt-in + never list): only channels an admin added
  (`/sb add`, included_channels) are fetched; the never list
  (`/sb never add`, blocked_channels) always wins.  Checked before the
  API call.

Key design decisions
--------------------
- Cursor is a Discord snowflake ID (not a timestamp).  channel.history(after=)
  takes a snowflake directly, avoiding timezone / precision edge cases.
- ON CONFLICT DO UPDATE: safe to re-ingest; fills any gaps without duplicates.
- author_is_bot is included in normalised message dicts for the profiler but
  is NOT stored in the messages table (it lives in identities.is_bot).
- Identities are upserted per message; name_history tracks changes observed
  across multiple ingest runs.  Names are also recorded in identity_names as
  'fetch' observations dated at fetch time — Discord's history API returns
  each author's *current* name, so a fetched name says nothing about what the
  author was called when an old message was sent.  The live bot records
  exact names from gateway events (bot/main.py).
"""
import asyncio
import json
from datetime import datetime, timezone

import discord
import psycopg2.extras

from ..config import INGEST_BATCH_SIZE, INGEST_SLEEP_SEC
from ..db import get_conn
from ..identity import record_name
from .joblock import BUSY_TEXT, JobLock
from .profiler import profile_batch


# ─── Normalization ───────────────────────────────────────────────────────────

def _normalize_message(msg: discord.Message, guild_id: int) -> dict:
    """Convert a discord.py Message into a flat dict.

    Includes `author_is_bot` for the online profiler; this field is NOT written
    to the messages table (it lives in identities.is_bot instead).

    A forward is stored as the copy members here saw (the snapshot's text,
    attachments and embeds), never as a reference: the original may be in
    another server.  reply_to_id is kept only for references within the same
    channel (replies, pin notices, poll results).
    """
    ref = msg.reference
    forward = bool(ref and getattr(ref, "type", None) == discord.MessageReferenceType.forward)
    snapshots = (getattr(msg, "message_snapshots", None) or []) if forward else []
    same_channel = ref is not None and getattr(ref, "channel_id", None) in (None, msg.channel.id)
    content = "\n".join(t for t in [msg.content or "", *(s.content or "" for s in snapshots)] if t)
    attachments = [*msg.attachments, *(a for s in snapshots for a in s.attachments)]
    embeds = [*msg.embeds, *(e for s in snapshots for e in s.embeds)]
    stickers = [*msg.stickers, *(st for s in snapshots for st in s.stickers)]
    return {
        "id":            msg.id,
        "guild_id":      guild_id,
        "channel_id":    msg.channel.id,
        "author_id":     msg.author.id,
        "author_is_bot": msg.author.bot,   # for profiler only
        "reply_to_id":   ref.message_id if ref and not forward and same_channel else None,
        "forwarded":     forward,
        "thread_id":     msg.thread.id if msg.thread else None,
        "msg_type":      msg.type.name if msg.type else "default",
        "content":       content,
        "created_at":    msg.created_at,
        "edited_at":     msg.edited_at,
        "is_pinned":     msg.pinned,
        "mention_ids":   [u.id for u in msg.mentions],
        "attachments": [
            {
                "id":           a.id,
                "filename":     a.filename,
                "url":          a.url,
                "content_type": a.content_type,
                "size":         a.size,
            }
            for a in attachments
        ],
        "embeds": [
            {
                "type":        str(e.type),
                "title":       e.title,
                "description": e.description,
                "url":         e.url,
            }
            for e in embeds
        ],
        "reactions": [
            {"emoji": str(r.emoji), "count": r.count}
            for r in msg.reactions
        ],
        "stickers": [
            {"id": s.id, "name": s.name}
            for s in stickers
        ],
    }


def _normalize_author(msg: discord.Message, guild_id: int) -> dict:
    """Extract identity fields from a message author."""
    u = msg.author
    # discord.py returns display_name from member cache if available;
    # falls back to global display name or username.
    display = getattr(u, "display_name", None) or str(u)
    return {
        "user_id":      u.id,
        "guild_id":     guild_id,
        "username":     str(u),           # global username at message-send time
        "display_name": display,
        "is_bot":       u.bot,
        "seen_at":      msg.created_at,
    }


# ─── DB writes ───────────────────────────────────────────────────────────────

_INSERT_MESSAGES = """
    INSERT INTO messages
        (id, guild_id, channel_id, author_id, reply_to_id, thread_id,
         msg_type, content, created_at, edited_at, is_pinned,
         mention_ids, attachments, embeds, reactions, stickers, forwarded)
    VALUES %s
    ON CONFLICT (id) DO UPDATE SET
        edited_at   = EXCLUDED.edited_at,
        is_pinned   = EXCLUDED.is_pinned,
        reactions   = EXCLUDED.reactions,
        fetched_at  = NOW()
"""


def _insert_message_batch(cur, rows: list[dict]) -> None:
    values = [
        (
            r["id"], r["guild_id"], r["channel_id"], r["author_id"],
            r["reply_to_id"], r["thread_id"], r["msg_type"], r["content"],
            r["created_at"], r["edited_at"], r["is_pinned"],
            r["mention_ids"],
            json.dumps(r["attachments"]),
            json.dumps(r["embeds"]),
            json.dumps(r["reactions"]),
            json.dumps(r["stickers"]),
            r.get("forwarded", False),
        )
        for r in rows
    ]
    psycopg2.extras.execute_values(cur, _INSERT_MESSAGES, values)


def _upsert_identity(cur, author: dict) -> None:
    cur.execute(
        "SELECT display_name, name_history FROM identities WHERE user_id = %s AND guild_id = %s",
        (author["user_id"], author["guild_id"]),
    )
    row = cur.fetchone()
    new_name = author["display_name"]
    seen_at  = author["seen_at"]

    if row is None:
        history = json.dumps([{"name": new_name, "recorded_at": seen_at.isoformat()}])
        cur.execute(
            """
            INSERT INTO identities
                (user_id, guild_id, username, display_name, is_bot,
                 name_history, first_seen_at, last_seen_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (author["user_id"], author["guild_id"], author["username"],
             new_name, author["is_bot"], history, seen_at, seen_at),
        )
    else:
        prev_name, history = row
        history = history or []
        if prev_name != new_name:
            history.append({"name": new_name, "recorded_at": seen_at.isoformat()})
        cur.execute(
            """
            UPDATE identities
            SET display_name = %s,
                name_history = %s,
                first_seen_at = LEAST(first_seen_at, %s),
                last_seen_at = GREATEST(last_seen_at, %s)
            WHERE user_id = %s AND guild_id = %s
            """,
            (new_name, json.dumps(history), seen_at, seen_at,
             author["user_id"], author["guild_id"]),
        )


def _get_cursor(cur, guild_id: int, channel_id: int) -> int | None:
    cur.execute(
        "SELECT last_message_id FROM ingest_cursors WHERE guild_id=%s AND channel_id=%s",
        (guild_id, channel_id),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _set_cursor(cur, guild_id: int, channel_id: int, last_msg_id: int) -> None:
    cur.execute(
        """
        INSERT INTO ingest_cursors (guild_id, channel_id, last_message_id, last_fetched_at)
        VALUES (%s, %s, %s, NOW())
        ON CONFLICT (guild_id, channel_id) DO UPDATE
            SET last_message_id = EXCLUDED.last_message_id,
                last_fetched_at = EXCLUDED.last_fetched_at
        """,
        (guild_id, channel_id, last_msg_id),
    )


def save_names(cur, guild: discord.Guild) -> None:
    """Record the server's and its text channels' current names."""
    cur.execute(
        "INSERT INTO guilds (guild_id, name) VALUES (%s, %s) "
        "ON CONFLICT (guild_id) DO UPDATE SET name = EXCLUDED.name, updated_at = NOW()",
        (guild.id, guild.name),
    )
    psycopg2.extras.execute_values(
        cur,
        "INSERT INTO channels (channel_id, guild_id, name) VALUES %s "
        "ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name, updated_at = NOW()",
        [(c.id, guild.id, c.name) for c in guild.text_channels],
    )


def _get_blocked_channels(cur, guild_id: int) -> set[int]:
    cur.execute(
        "SELECT channel_id FROM blocked_channels WHERE guild_id = %s", (guild_id,)
    )
    return {r[0] for r in cur.fetchall()}


# ─── Public API ──────────────────────────────────────────────────────────────

async def fetch_channel(
    channel: discord.TextChannel,
    guild_id: int,
    progress_cb=None,
    retries: int = 5,
    retry_wait_sec: float = 30,
) -> tuple[int, str | None]:
    """Fetch all new messages for one channel and write them to the DB.

    Returns (count of new messages stored, problem or None).  Discord 5xx
    outages are retried after a pause; if the channel still couldn't be
    finished, the problem says so.  The fetch cursor moves with every stored
    batch, so the next sync carries on where this one stopped.
    `progress_cb`, if provided, is called with (count_so_far: int) after each batch.
    """
    with get_conn() as conn:
        cur = conn.cursor()
        flushed_id = _get_cursor(cur, guild_id, channel.id)

    msg_batch: list[dict]    = []
    author_batch: list[dict] = []
    total = 0
    failures = 0
    problem = None

    while True:
        try:
            async for msg in channel.history(
                limit=None,
                after=discord.Object(id=flushed_id) if flushed_id else None,
                oldest_first=True,
            ):
                msg_batch.append(_normalize_message(msg, guild_id))
                author_batch.append(_normalize_author(msg, guild_id))
                total += 1

                if len(msg_batch) >= INGEST_BATCH_SIZE:
                    flushed_id = msg_batch[-1]["id"]
                    _flush_batch(guild_id, channel.id, msg_batch, author_batch, flushed_id)
                    msg_batch.clear()
                    author_batch.clear()
                    failures = 0
                    if progress_cb:
                        progress_cb(total)
                    await asyncio.sleep(INGEST_SLEEP_SEC)
            break
        except discord.Forbidden:
            print(f"[FETCH] No access to #{channel.name} ({channel.id}) — skipping")
            return total - len(msg_batch), f"#{channel.name}: the bot has no access"
        except discord.DiscordServerError as e:
            failures += 1
            # Unflushed messages are fetched again on resume.
            total -= len(msg_batch)
            msg_batch.clear()
            author_batch.clear()
            if failures > retries:
                problem = f"#{channel.name}: Discord kept failing ({e.status})"
                break
            print(f"[FETCH] #{channel.name}: Discord {e.status}, retry {failures}/{retries} "
                  f"in {retry_wait_sec:.0f}s", flush=True)
            await asyncio.sleep(retry_wait_sec)
        except discord.HTTPException as e:
            print(f"[FETCH] HTTP error on #{channel.name} ({channel.id}): {e}")
            problem = f"#{channel.name}: {e.status} {e.text or ''}".strip()
            break

    if msg_batch:
        _flush_batch(guild_id, channel.id, msg_batch, author_batch, msg_batch[-1]["id"])

    return total, problem


def _flush_batch(
    guild_id: int,
    channel_id: int,
    msg_batch: list[dict],
    author_batch: list[dict],
    last_id: int | None,
) -> None:
    """Store a batch.  last_id moves the channel's fetch cursor; None (backfill
    of older history) leaves it alone."""
    with get_conn() as conn:
        cur = conn.cursor()
        _insert_message_batch(cur, msg_batch)
        for author in author_batch:
            _upsert_identity(cur, author)
        now = datetime.now(timezone.utc)
        for a in {a["user_id"]: a for a in author_batch}.values():
            record_name(cur, guild_id, a["user_id"], "display", a["display_name"], now, "fetch")
            record_name(cur, guild_id, a["user_id"], "username", a["username"], now, "fetch")
        if last_id is not None:
            _set_cursor(cur, guild_id, channel_id, last_id)
    # Profile after the batch is committed so the profiler always sees
    # consistent data (not mid-transaction).
    profile_batch(guild_id, channel_id, msg_batch)


async def backfill_channel(
    channel: discord.TextChannel,
    guild_id: int,
    since: datetime,
    before_id: int | None = None,
    retries: int = 5,
    retry_wait_sec: float = 30,
) -> int:
    """Fetch older history: messages from `since` up to (not including)
    `before_id` — by default the start of the channel's segmented history
    (or its oldest stored message if nothing is segmented yet).

    Resumable: it starts after the newest message already stored in that
    range, so rerunning the same command after a crash carries on where it
    stopped.  Discord 5xx outages are retried after a pause.  The fetch
    cursor is not moved, so normal syncs carry on from where they were.
    Returns the number of messages fetched."""
    with get_conn() as conn:
        cur = conn.cursor()
        if before_id is None:
            cur.execute(
                "SELECT COALESCE((SELECT MIN(first_message_id) FROM episodes "
                "                 WHERE guild_id = %s AND channel_id = %s), "
                "                (SELECT MIN(id) FROM messages WHERE guild_id = %s AND channel_id = %s))",
                (guild_id, channel.id, guild_id, channel.id))
            before_id = cur.fetchone()[0]
        after_id = discord.utils.time_snowflake(since)
        cur.execute("SELECT MAX(id) FROM messages WHERE guild_id = %s AND channel_id = %s "
                    "AND id > %s AND id < %s",
                    (guild_id, channel.id, after_id, before_id or 2**63 - 1))
        resume_from = cur.fetchone()[0]
    if resume_from:
        print(f"[BACKFILL] #{channel.name}: resuming after message {resume_from}", flush=True)
        after_id = resume_from

    msg_batch: list[dict] = []
    author_batch: list[dict] = []
    total = 0
    failures = 0
    while True:
        try:
            async for msg in channel.history(
                limit=None,
                after=discord.Object(id=after_id),
                before=discord.Object(id=before_id) if before_id else None,
                oldest_first=True,
            ):
                msg_batch.append(_normalize_message(msg, guild_id))
                author_batch.append(_normalize_author(msg, guild_id))
                total += 1
                if len(msg_batch) >= INGEST_BATCH_SIZE:
                    _flush_batch(guild_id, channel.id, msg_batch, author_batch, None)
                    after_id = msg_batch[-1]["id"]
                    msg_batch.clear()
                    author_batch.clear()
                    failures = 0
                    print(f"[BACKFILL] #{channel.name}: {total} messages…", flush=True)
                    await asyncio.sleep(INGEST_SLEEP_SEC)
            break
        except discord.DiscordServerError as e:
            failures += 1
            if failures > retries:
                raise
            # Unflushed messages are fetched again on resume.
            total -= len(msg_batch)
            msg_batch.clear()
            author_batch.clear()
            print(f"[BACKFILL] #{channel.name}: Discord {e.status}, retry {failures}/{retries} "
                  f"in {retry_wait_sec:.0f}s", flush=True)
            await asyncio.sleep(retry_wait_sec)
    if msg_batch:
        _flush_batch(guild_id, channel.id, msg_batch, author_batch, None)
    return total


async def fetch_guild(
    guild: discord.Guild,
    status_cb=None,
) -> tuple[dict[int, int], list[str]]:
    """Fetch new messages for the server's included channels (never-listed
    and removed ones are skipped).

    Returns ({channel_id: new_message_count}, problems) — problems lists
    channels that couldn't be finished (the next sync resumes them).
    `status_cb(channel_name, count)` is called when each channel finishes.
    """
    with get_conn() as conn:
        cur = conn.cursor()
        save_names(cur, guild)
        blocked = _get_blocked_channels(cur, guild.id)
        cur.execute("SELECT channel_id FROM included_channels WHERE guild_id = %s AND removed_at IS NULL",
                    (guild.id,))
        included = {r[0] for r in cur.fetchall()} - blocked

    results: dict[int, int] = {}
    problems: list[str] = []

    for channel in guild.text_channels:
        if channel.id not in included:
            continue

        print(f"[FETCH] Starting #{channel.name} ({channel.id})")
        count, problem = await fetch_channel(channel, guild.id)
        results[channel.id] = count
        if problem:
            problems.append(problem)

        if status_cb:
            status_cb(channel.name, count)

        print(f"[FETCH] #{channel.name}: {count} new messages")

    return results, problems


# ─── Standalone fetch (no running bot needed) ────────────────────────────────

async def _cli(args) -> None:
    from ..config import DISCORD_BOT_TOKEN
    from ..db import init_pool

    init_pool(dbname=args.db)
    client = discord.Client(intents=discord.Intents.none())
    await client.login(DISCORD_BOT_TOKEN)        # REST only: safe alongside the live bot
    try:
        channel = await client.fetch_channel(args.channel)
        guild_id = channel.guild.id
        lock = JobLock(guild_id)
        if not lock.acquire():
            print(BUSY_TEXT)
            return
        try:
            await _fetch_one(args, channel, guild_id)
        finally:
            lock.release()
    finally:
        await client.close()


async def _fetch_one(args, channel, guild_id: int) -> None:
    if args.since:
        since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
        n = await backfill_channel(channel, guild_id, since)
        print(f"[BACKFILL] #{channel.name}: {n} older messages since {since:%Y-%m-%d}")
    else:
        n, problem = await fetch_channel(channel, guild_id)
        print(f"[FETCH] #{channel.name}: {n} new messages" + (f" — INCOMPLETE: {problem}" if problem else ""))


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Fetch one channel without the bot.")
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--since", help="YYYY-MM-DD: backfill older history from this date (UTC) "
                                    "up to the oldest stored message; omit to fetch new messages")
    ap.add_argument("--db", help="database name (default: DB_NAME from .env)")
    asyncio.run(_cli(ap.parse_args()))
