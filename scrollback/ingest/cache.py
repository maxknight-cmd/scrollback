"""The derivation cache: Haiku results kept per server so re-processing
unchanged text is free.

Topic-boundary windows and conversation summaries are stored by a hash of
their exact input (prompt + text) and the model, tagged with the server the
text came from.  A server's rows go with it: `/sb wipe` deletes them and
a single-server backup includes them.  Every result is also stored where
it's used, so deleting rows only means a future rebuild pays again.

Rows not used for CACHE_EXPIRE_DAYS are deleted by the bot's housekeeping
loop (0 = keep forever, the default).  The console's /cache shows what's
stored.
"""
from __future__ import annotations

from datetime import timedelta

import psycopg2.extras

from .. import config


def get(cur, guild_id: int, model_id: str, keys: list[str]) -> dict[str, str]:
    """Cached results for these input hashes (hash -> result), marking them used."""
    if not keys:
        return {}
    cur.execute("UPDATE derivation_cache SET last_used_at = now() "
                "WHERE guild_id = %s AND model_id = %s AND input_hash = ANY(%s) RETURNING input_hash, summary",
                (guild_id, model_id, list(keys)))
    return dict(cur.fetchall())


def put(cur, guild_id: int, model_id: str, rows: list[tuple[str, str]]) -> None:
    """Store (input hash, result) pairs."""
    if rows:
        psycopg2.extras.execute_values(
            cur, "INSERT INTO derivation_cache (guild_id, input_hash, model_id, summary) VALUES %s "
                 "ON CONFLICT DO NOTHING",
            [(guild_id, k, model_id, v) for k, v in rows])


def expire(cur, days: int | None = None) -> int:
    """Delete rows unused for `days` (default CACHE_EXPIRE_DAYS; 0 = never).
    Returns rows deleted."""
    days = config.CACHE_EXPIRE_DAYS if days is None else days
    if not days:
        return 0
    cur.execute("DELETE FROM derivation_cache WHERE last_used_at < now() - %s", (timedelta(days=days),))
    return cur.rowcount


def stats(cur) -> dict:
    """Per server and kind: rows, bytes of results, oldest row, last use, and
    rows unused for 30 / 90 / 365 days; plus the table's size on disk."""
    cur.execute("""
        SELECT c.guild_id, COALESCE(g.name, c.guild_id::text),
               CASE WHEN c.model_id LIKE '%%:topics' THEN 'topic windows' ELSE 'summaries' END,
               count(*), sum(pg_column_size(c.summary)), min(c.created_at), max(c.last_used_at),
               count(*) FILTER (WHERE c.last_used_at < now() - interval '30 days'),
               count(*) FILTER (WHERE c.last_used_at < now() - interval '90 days'),
               count(*) FILTER (WHERE c.last_used_at < now() - interval '365 days')
        FROM derivation_cache c LEFT JOIN guilds g ON g.guild_id = c.guild_id
        GROUP BY 1, 2, 3 ORDER BY 2, 3""")
    rows = [dict(zip(["guild_id", "name", "kind", "rows", "bytes", "oldest", "last_used",
                      "unused_30", "unused_90", "unused_365"], r)) for r in cur.fetchall()]
    cur.execute("SELECT pg_total_relation_size('derivation_cache')")
    return {"rows": rows, "disk_bytes": cur.fetchone()[0], "expire_days": config.CACHE_EXPIRE_DAYS}
