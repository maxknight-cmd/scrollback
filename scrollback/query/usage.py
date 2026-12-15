"""Questions asked per server: the operator's daily limit and a usage log.

The limit counts questions per server per UTC day.  QA_DAILY_LIMIT in .env
is the default (0 = unlimited); the operator can override it per server from
the console (guild_config.qa_daily_limit: NULL = default, 0 = unlimited).
The operator can also grant extra questions for the current UTC day
(console /credit); they lapse at midnight UTC.  A question takes its slot
before it's answered, so a burst of questions can't slip past the limit; one
that fails gives its slot back.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import config
from ..db import get_conn

# Opus 5.5 list prices per MTok (cache write 1.25x, read 0.1x); Bedrock may differ
PRICE = {"input": 4.0, "cache_write": 5.0, "cache_read": 0.4, "output": 20.0}

_TODAY = "asked_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
_UTC_DATE = "(now() AT TIME ZONE 'UTC')::date"


def cost(usage: dict) -> float:
    return sum(usage.get(k, 0) * p for k, p in PRICE.items()) / 1e6


def _limit(cur, guild_id: int) -> tuple[int, str]:
    cur.execute("SELECT qa_daily_limit FROM guild_config WHERE guild_id = %s", (guild_id,))
    row = cur.fetchone()
    if row and row[0] is not None:
        return row[0], "set for this server"
    return config.QA_DAILY_LIMIT, "default from QA_DAILY_LIMIT in .env"


def _extra(cur, guild_id: int) -> int:
    cur.execute(f"SELECT qa_extra FROM guild_config WHERE guild_id = %s AND qa_extra_day = {_UTC_DATE}",
                (guild_id,))
    row = cur.fetchone()
    return (row[0] or 0) if row else 0


def extra_today(guild_id: int) -> int:
    """Extra questions granted for today (0 if none)."""
    with get_conn() as conn:
        return _extra(conn.cursor(), guild_id)


def add_extra(guild_id: int, n: int | None) -> int:
    """Grant n more questions for today (adding to any granted today); None
    clears today's.  Returns today's total extra."""
    with get_conn() as conn:
        cur = conn.cursor()
        if n is None:
            cur.execute("UPDATE guild_config SET qa_extra = NULL, qa_extra_day = NULL WHERE guild_id = %s",
                        (guild_id,))
            return 0
        cur.execute(
            f"""INSERT INTO guild_config (guild_id, qa_extra, qa_extra_day) VALUES (%s, %s, {_UTC_DATE})
                ON CONFLICT (guild_id) DO UPDATE SET
                  qa_extra = CASE WHEN guild_config.qa_extra_day = {_UTC_DATE}
                                  THEN COALESCE(guild_config.qa_extra, 0) + EXCLUDED.qa_extra
                                  ELSE EXCLUDED.qa_extra END,
                  qa_extra_day = {_UTC_DATE}
                RETURNING qa_extra""", (guild_id, n))
        return cur.fetchone()[0]


def limit_for(guild_id: int) -> tuple[int, str]:
    """(questions per day, 0 = unlimited; where the limit comes from)."""
    with get_conn() as conn:
        return _limit(conn.cursor(), guild_id)


def set_limit(guild_id: int, limit: int | None) -> None:
    """Per-server override: N per day, 0 = unlimited, None = back to the default."""
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO guild_config (guild_id, qa_daily_limit) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET qa_daily_limit = EXCLUDED.qa_daily_limit", (guild_id, limit))


def reserve(guild_id: int, user_id: int | None) -> tuple[int | None, int, int]:
    """Take a slot for a question.  Returns (usage row id, or None if the
    server is at its daily limit; questions used today; today's limit
    including any extra granted, 0 = none)."""
    with get_conn() as conn:
        cur = conn.cursor()
        limit, _ = _limit(cur, guild_id)
        if limit:
            limit += _extra(cur, guild_id)
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (guild_id,))   # one reservation at a time per server
        cur.execute(f"SELECT count(*) FROM qa_usage WHERE guild_id = %s AND status <> 'error' AND {_TODAY}",
                    (guild_id,))
        used = cur.fetchone()[0]
        if limit and used >= limit:
            return None, used, limit
        cur.execute("INSERT INTO qa_usage (guild_id, user_id) VALUES (%s, %s) RETURNING id", (guild_id, user_id))
        return cur.fetchone()[0], used + 1, limit


def finish(row_id: int, ok: bool, usage: dict | None = None, seconds: float | None = None) -> None:
    u = usage or {}
    with get_conn() as conn:
        conn.cursor().execute(
            "UPDATE qa_usage SET status = %s, seconds = %s, input_tokens = %s, cache_write_tokens = %s, "
            "cache_read_tokens = %s, output_tokens = %s, calls = %s WHERE id = %s",
            ("answered" if ok else "error", seconds, u.get("input"), u.get("cache_write"),
             u.get("cache_read"), u.get("output"), u.get("calls"), row_id))


def used_today(guild_id: int) -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT count(*) FROM qa_usage WHERE guild_id = %s AND status <> 'error' AND {_TODAY}",
                    (guild_id,))
        return cur.fetchone()[0]


def until_reset(now: datetime | None = None) -> timedelta:
    now = now or datetime.now(timezone.utc)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) - now


def limit_text(limit: int, extra: int = 0) -> str:
    if not limit:
        return "unlimited"
    return f"{limit}/day" + (f" + {extra} extra today" if extra else "")


def servers_today() -> list[dict]:
    """Every server that has the bot set up or has asked questions: today's
    count, its limit, and where the limit comes from."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT s.guild_id, COALESCE(g.name, s.guild_id::text), c.qa_daily_limit,
                   CASE WHEN c.qa_extra_day = {_UTC_DATE} THEN COALESCE(c.qa_extra, 0) ELSE 0 END,
                   (SELECT count(*) FROM qa_usage u WHERE u.guild_id = s.guild_id AND u.status <> 'error'
                      AND u.{_TODAY})
            FROM (SELECT guild_id FROM guild_config UNION SELECT DISTINCT guild_id FROM qa_usage) s
            LEFT JOIN guilds g ON g.guild_id = s.guild_id
            LEFT JOIN guild_config c ON c.guild_id = s.guild_id
            ORDER BY 5 DESC, 2
            """)
        out = []
        for gid, name, override, extra, used in cur.fetchall():
            limit = config.QA_DAILY_LIMIT if override is None else override
            out.append({"guild_id": gid, "name": name, "used": used, "limit": limit, "extra": extra,
                        "source": "default" if override is None else "set"})
        return out


def summary(days: int = 7) -> list[dict]:
    """Per server and UTC day, the last `days` days: questions, errors, avg seconds, cost."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT u.guild_id, COALESCE(g.name, u.guild_id::text), (u.asked_at AT TIME ZONE 'UTC')::date AS day,
                   count(*) FILTER (WHERE status = 'answered'), count(*) FILTER (WHERE status = 'error'),
                   avg(seconds) FILTER (WHERE status = 'answered'),
                   COALESCE(sum(input_tokens), 0), COALESCE(sum(cache_write_tokens), 0),
                   COALESCE(sum(cache_read_tokens), 0), COALESCE(sum(output_tokens), 0)
            FROM qa_usage u LEFT JOIN guilds g ON g.guild_id = u.guild_id
            WHERE u.asked_at >= now() - %s * interval '1 day'
            GROUP BY 1, 2, 3 ORDER BY 3 DESC, 4 DESC
            """, (days,))
        out = []
        for gid, name, day, answered, errors, secs, i, cw, cr, o in cur.fetchall():
            out.append({"guild_id": gid, "name": name, "day": day, "answered": answered,
                        "errors": errors, "avg_seconds": float(secs) if secs else None,
                        "cost": cost({"input": i, "cache_write": cw, "cache_read": cr, "output": o})})
        return out
