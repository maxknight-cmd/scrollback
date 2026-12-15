"""Where each server's data lives: one list used by backup, restore and wipe.

Every table with a guild_id column belongs here (tests check that).
episode_embeddings has no guild_id; it's reached through episodes.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import config

# Restore order: parents before children.  messages and episodes reference
# each other, so restore loads messages without episode ids and fills them in
# after the episodes (see backup.py).
GUILD_TABLES = [
    "guilds", "channels", "guild_config", "blocked_channels", "included_channels", "ingest_cursors",
    "channel_profiles", "identities", "identity_names", "messages", "episodes",
    "episode_embeddings", "digests", "claims", "notable_moments", "qa_usage", "derivation_cache",
]
# Serial ids that are regenerated on restore (nothing references them).
REGENERATED_IDS = {"identity_names", "digests", "claims", "notable_moments", "qa_usage"}


def guild_filter(table: str) -> str:
    """SQL condition selecting a table's rows for guild_id = ANY(%(guilds)s)."""
    if table == "episode_embeddings":
        return ("episode_id IN (SELECT id FROM episodes WHERE guild_id = ANY(%(guilds)s))")
    return "guild_id = ANY(%(guilds)s)"


def delete_guild_data(cur, guild_id: int) -> dict[str, int]:
    """Delete everything stored for a server.  Returns rows deleted per table."""
    deleted = {}
    params = {"guilds": [guild_id]}
    # children first: embeddings, notes and claims reference episodes, and
    # episodes reference messages
    for table in ["episode_embeddings", "notable_moments", "claims", "digests", "episodes",
                  "messages", "identity_names", "identities", "channel_profiles", "qa_usage", "derivation_cache",
                  "ingest_cursors", "included_channels", "blocked_channels", "guild_config", "channels",
                  "guilds"]:
        cur.execute(f"DELETE FROM {table} WHERE {guild_filter(table)}", params)
        deleted[table] = cur.rowcount
    return deleted


# ─── Channel selection ───────────────────────────────────────────────────────

def answerable_channel_sql(alias: str) -> str:
    """SQL condition: the row's channel may be used in answers (not removed,
    not on the never list).  `alias` is a table alias with guild_id and
    channel_id columns."""
    return (f"NOT EXISTS (SELECT 1 FROM included_channels ic_ WHERE ic_.guild_id = {alias}.guild_id "
            f"AND ic_.channel_id = {alias}.channel_id AND ic_.removed_at IS NOT NULL) "
            f"AND NOT EXISTS (SELECT 1 FROM blocked_channels bc_ WHERE bc_.guild_id = {alias}.guild_id "
            f"AND bc_.channel_id = {alias}.channel_id)")


def channel_states(cur, guild_id: int) -> dict[int, dict]:
    """channel_id -> {'state': included|removed|never, 'removed_at', 'messages'}
    for every channel the server has configured or has data for."""
    out: dict[int, dict] = {}
    cur.execute("SELECT channel_id, removed_at FROM included_channels WHERE guild_id = %s", (guild_id,))
    for cid, removed_at in cur.fetchall():
        out[cid] = {"state": "removed" if removed_at else "included", "removed_at": removed_at, "messages": 0}
    cur.execute("SELECT channel_id FROM blocked_channels WHERE guild_id = %s", (guild_id,))
    for (cid,) in cur.fetchall():
        prev = out.get(cid, {"removed_at": None, "messages": 0})
        out[cid] = {**prev, "state": "never"}
    cur.execute("SELECT channel_id, count(*) FROM messages WHERE guild_id = %s GROUP BY 1", (guild_id,))
    for cid, n in cur.fetchall():
        out.setdefault(cid, {"state": "not included", "removed_at": None, "messages": 0})["messages"] = n
    return out


def include_channel(cur, guild_id: int, channel_id: int) -> str:
    """Opt a channel in, or bring a removed one back.  Returns 'added',
    'restored' or 'already included'.  Refuses never-listed channels."""
    cur.execute("SELECT 1 FROM blocked_channels WHERE guild_id = %s AND channel_id = %s", (guild_id, channel_id))
    if cur.fetchone():
        raise ValueError("on the never list")
    cur.execute("SELECT removed_at FROM included_channels WHERE guild_id = %s AND channel_id = %s",
                (guild_id, channel_id))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO included_channels (guild_id, channel_id) VALUES (%s, %s)", (guild_id, channel_id))
        return "added"
    if row[0] is None:
        return "already included"
    cur.execute("UPDATE included_channels SET removed_at = NULL WHERE guild_id = %s AND channel_id = %s",
                (guild_id, channel_id))
    return "restored"


def remove_channel(cur, guild_id: int, channel_id: int) -> datetime | None:
    """Stop fetching a channel and hide it from answers; its data is kept for
    CHANNEL_REMOVED_WIPE_DAYS.  Returns when it will be wiped (None if it
    wasn't included)."""
    cur.execute("UPDATE included_channels SET removed_at = COALESCE(removed_at, now()) "
                "WHERE guild_id = %s AND channel_id = %s RETURNING removed_at", (guild_id, channel_id))
    row = cur.fetchone()
    return row[0] + timedelta(days=config.CHANNEL_REMOVED_WIPE_DAYS) if row else None


def wipe_channel(cur, guild_id: int, channel_id: int) -> dict[str, int]:
    """Delete everything stored for one channel, and forget it was included."""
    p = {"g": guild_id, "c": channel_id}
    eps = "(SELECT id FROM episodes WHERE guild_id = %(g)s AND channel_id = %(c)s)"
    deleted = {}
    for table, where in [("episode_embeddings", f"episode_id IN {eps}"), ("notable_moments", f"episode_id IN {eps}"),
                         ("claims", f"episode_id IN {eps}"),
                         ("digests", "guild_id = %(g)s AND channel_id = %(c)s"),
                         ("episodes", "guild_id = %(g)s AND channel_id = %(c)s"),
                         ("messages", "guild_id = %(g)s AND channel_id = %(c)s"),
                         ("ingest_cursors", "guild_id = %(g)s AND channel_id = %(c)s"),
                         ("channel_profiles", "guild_id = %(g)s AND channel_id = %(c)s"),
                         ("included_channels", "guild_id = %(g)s AND channel_id = %(c)s")]:
        cur.execute(f"DELETE FROM {table} WHERE {where}", p)
        deleted[table] = cur.rowcount
    return deleted


def never_channel(cur, guild_id: int, channel_id: int) -> datetime | None:
    """Put a channel on the never list.  If it was included it's removed too
    (hidden from answers now, wiped after the grace period).  Returns the
    wipe date in that case."""
    cur.execute("INSERT INTO blocked_channels (guild_id, channel_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (guild_id, channel_id))
    return remove_channel(cur, guild_id, channel_id)


def unnever_channel(cur, guild_id: int, channel_id: int) -> bool:
    cur.execute("DELETE FROM blocked_channels WHERE guild_id = %s AND channel_id = %s", (guild_id, channel_id))
    return cur.rowcount > 0


def expire_removed_channels(cur) -> list[tuple[int, int]]:
    """Wipe channels removed more than CHANNEL_REMOVED_WIPE_DAYS ago.
    Returns the (guild_id, channel_id) pairs wiped."""
    cur.execute("SELECT guild_id, channel_id FROM included_channels WHERE removed_at < now() - %s",
                (timedelta(days=config.CHANNEL_REMOVED_WIPE_DAYS),))
    gone = cur.fetchall()
    for g, c in gone:
        wipe_channel(cur, g, c)
    return gone
