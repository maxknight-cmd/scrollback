"""Daily sync: fetch and index each opted-in server once a day, at its quiet hour.

The bot owner turns it on per server (console /autosync on): it's a
recurring cost.  The hour (UTC) is the owner's or a server admin's choice
(/autosync hour N, /sb autosync), or by default the server's quietest
hour: the middle of the 3-hour stretch with the fewest messages over the last
QUIET_DAYS days, worked out again each time so it follows the server's
habits.  A sync picks up the conversation that was still going at the last
one, so syncing when the server is quiet means few conversations are cut
mid-way, and those that are get re-joined the next day anyway.

The bot checks every few minutes; a server is due when its hour comes round
and it hasn't synced in the last 20 hours.  Due servers run one after another
through the same pipeline as /sb sync, never alongside a sync an admin
started.  A failed run is retried within the hour, then the next day; every
step resumes where it stopped.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..db import get_conn
from ..guild_data import answerable_channel_sql

QUIET_DAYS = 90
MIN_MESSAGES = 500            # fewer than this in QUIET_DAYS: not enough to tell, use FALLBACK_HOUR
FALLBACK_HOUR = 10            # UTC
_MIN_GAP = timedelta(hours=20)


def quiet_hour(guild_id: int, days: int = QUIET_DAYS) -> dict:
    """{'hour', 'share', 'messages'}: the middle of the server's quietest 3-hour
    stretch (UTC) and the share of its messages in that stretch, or the
    fallback hour ('share' None) when there's too little history."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"""
            SELECT extract(hour FROM m.created_at AT TIME ZONE 'UTC')::int, count(*) FROM messages m
            WHERE m.guild_id = %s AND m.created_at >= now() - %s AND {answerable_channel_sql('m')}
            GROUP BY 1""", (guild_id, timedelta(days=days)))
        counts = dict(cur.fetchall())
    total = sum(counts.values())
    if total < MIN_MESSAGES:
        return {"hour": FALLBACK_HOUR, "share": None, "messages": total}
    c = [counts.get(h, 0) for h in range(24)]
    window = lambda h: c[(h - 1) % 24] + c[h] + c[(h + 1) % 24]
    hour = min(range(24), key=lambda h: (window(h), c[h], h))
    return {"hour": hour, "share": window(hour) / total, "messages": total}


def settings(guild_id: int) -> dict:
    """{'on', 'hour' (set, or None = auto), 'last_at', 'last'}."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT autosync, autosync_hour, autosync_last_at, autosync_last FROM guild_config "
                    "WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    on, hour, last_at, last = row or (False, None, None, None)
    return {"on": bool(on), "hour": hour, "last_at": last_at, "last": last}


def set_on(guild_id: int, on: bool) -> None:
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO guild_config (guild_id, autosync) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET autosync = EXCLUDED.autosync", (guild_id, on))


def set_hour(guild_id: int, hour: int | None) -> None:
    """0–23 UTC, or None for the automatic quiet hour."""
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO guild_config (guild_id, autosync_hour) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET autosync_hour = EXCLUDED.autosync_hour", (guild_id, hour))


def record(guild_id: int, result: str, ran: bool = True, at: datetime | None = None) -> None:
    """Save the last result.  ran=False (it failed): keep the last run time,
    so the server stays due and is retried."""
    with get_conn() as conn:
        conn.cursor().execute(
            "UPDATE guild_config SET autosync_last = %s, "
            "autosync_last_at = CASE WHEN %s THEN %s ELSE autosync_last_at END WHERE guild_id = %s",
            (result[:2000], ran, at or datetime.now(timezone.utc), guild_id))


def effective_hour(guild_id: int, st: dict | None = None) -> tuple[int, dict | None]:
    """(hour UTC, quiet_hour() details if it was worked out automatically)."""
    st = st or settings(guild_id)
    if st["hour"] is not None:
        return st["hour"], None
    q = quiet_hour(guild_id)
    return q["hour"], q


def next_run(guild_id: int, now: datetime | None = None, st: dict | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    st = st or settings(guild_id)
    hour, _ = effective_hour(guild_id, st)
    t = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if t <= now or (st["last_at"] and t - st["last_at"] < _MIN_GAP):
        t += timedelta(days=1)
    return t


def due(now: datetime | None = None) -> list[int]:
    """Servers with daily sync on whose hour is now and that haven't synced in 20 hours."""
    now = now or datetime.now(timezone.utc)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT guild_id, autosync_hour, autosync_last_at FROM guild_config "
                    "WHERE autosync AND qa_channel_id IS NOT NULL ORDER BY guild_id")
        rows = cur.fetchall()
    out = []
    for gid, hour, last_at in rows:
        if last_at and now - last_at < _MIN_GAP:
            continue
        if (hour if hour is not None else quiet_hour(gid)["hour"]) == now.hour:
            out.append(gid)
    return out


def describe(guild_id: int, discord_times: bool = False) -> str:
    """The schedule in a sentence or two.  discord_times: times as Discord
    timestamps (shown in each reader's own time zone)."""
    st = settings(guild_id)
    hour, q = effective_hour(guild_id, st)
    when = (lambda t: f"<t:{int(t.timestamp())}:t>") if discord_times else (lambda t: f"{t:%H:%M} UTC")
    at = datetime.now(timezone.utc).replace(hour=hour, minute=0, second=0, microsecond=0)
    if q is None:
        how = f"at {when(at)} (set by hand)"
    elif q["share"] is None:
        how = (f"at {when(at)} (default: only {q['messages']:,} message{'s' if q['messages'] != 1 else ''} "
               f"in the last {QUIET_DAYS} days to judge by)")
    else:
        how = (f"at {when(at)}, this server's quietest time ({q['share']:.0%} of messages "
               f"in the 3 hours around it, last {QUIET_DAYS} days)")
    lines = [f"Daily sync is **{'on' if st['on'] else 'off'}**, {how}."]
    if st["on"]:
        nxt = next_run(guild_id, st=st)
        lines.append(f"Next: <t:{int(nxt.timestamp())}:R>." if discord_times else f"Next: {nxt:%Y-%m-%d %H:%M} UTC.")
    if st["last_at"]:
        lines.append(f"Last: {f'<t:{int(st['last_at'].timestamp())}:R>' if discord_times else f'{st['last_at']:%Y-%m-%d %H:%M} UTC'}"
                     f" — {st['last']}")
    return "\n".join(lines)
