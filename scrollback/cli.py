"""Interactive console for the history bot — ask questions without Discord.

    python -m scrollback.cli [--guild ID | --global] [--db NAME]

Pick a server with the arrow keys (or global mode: commands across all
servers) — the list covers every database named after DB_NAME unless --db
limits it — then type a question.
Commands start with "/" so a question like "who is alex?" is never taken as
one.  Type / to see them (the list narrows as you type; Tab or arrows pick),
or /help.  Up/down recall this session's lines (not saved to disk).
Ctrl+C clears the line; Ctrl+D or quit exits.
The answer is followed by the searches, reads and digests it used, token
usage and approximate cost.
"""
from __future__ import annotations

import argparse
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable

import psycopg2

from . import config
from .config import DB_NAME, db_dsn
from .db import get_conn, init_pool
from .query import usage
from .query.synthesis import answer


_names: dict[int, str] = {}
_dbs: dict[int, str] = {}


def _databases(only: str | None) -> list[str]:
    if only:
        return [only]
    with psycopg2.connect(db_dsn(DB_NAME)) as conn, conn.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database WHERE datname LIKE %s AND datname <> %s "
                    "ORDER BY datname = %s DESC, datname", (DB_NAME + "%", DB_NAME + "_test", DB_NAME))
        return [r[0] for r in cur.fetchall()]


def _guilds(dbname: str) -> list[tuple]:
    try:
        with psycopg2.connect(db_dsn(dbname)) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT m.guild_id, (SELECT name FROM guilds WHERE guild_id = m.guild_id), "
                "count(*), min(m.created_at)::date, max(m.created_at)::date, "
                "g.qa_channel_id IS NOT NULL, EXISTS (SELECT 1 FROM episode_embeddings ee "
                "  JOIN episodes e ON e.id = ee.episode_id WHERE e.guild_id = m.guild_id) "
                "FROM messages m LEFT JOIN guild_config g ON g.guild_id = m.guild_id "
                "GROUP BY 1, 6 ORDER BY 3 DESC"
            )
            return cur.fetchall()
    except psycopg2.Error:
        return []   # not a scrollback database (or not migrated)


GLOBAL = "global"


def _pick_guild(only_db: str | None) -> int | str | None:
    """Choose a server (or GLOBAL: all servers) and switch the pool to its
    database.  Arrow keys when the terminal allows, else a numbered list.
    Returns the server id, GLOBAL, or None to quit."""
    choices = sorted(((db, *g) for db in _databases(only_db) for g in _guilds(db)),
                     key=lambda c: -c[3])                    # most messages first, across databases
    if not choices:
        print("No messages stored yet.")
        return None
    width = max(len(c[2] or "") for c in choices)
    several_dbs = len({c[0] for c in choices}) > 1
    global_db = only_db or DB_NAME

    def label(c) -> str:
        db, g, name, n, first, last, enabled, searchable = c
        notes = ", ".join(x for x in ("enabled in Discord" if enabled else "",
                                      "" if searchable else "NOT indexed for Q&A") if x)
        return (f"{(name or '(name unknown)'):<{width}}  {n:>9,} messages  {first} → {last}  id={g}"
                + (f"  db={db}" if several_dbs else "") + (f"  ({notes})" if notes else ""))
    global_label = "🌐 All servers (global: overview, usage, cache, schedules, backups)" + (
        f"  db={global_db}" if several_dbs else "")

    picked = _choose(global_label, [label(c) for c in choices])
    if picked is None:
        return None
    if picked == GLOBAL:
        init_pool(dbname=global_db)
        print(f"global mode ({global_db}): commands across all servers; /guild picks one")
        return GLOBAL
    db, guild, name = choices[picked][:3]
    init_pool(dbname=db)
    _dbs[guild] = db
    _names[guild] = name or str(guild)
    print(f"using {name or guild} ({db})")
    return guild


def _choose(global_label: str, labels: list[str]) -> int | str | None:
    """The index of the chosen server, GLOBAL, or None to quit."""
    import sys
    try:
        from prompt_toolkit.shortcuts import choice
    except ImportError:
        choice = None
    if choice is not None and sys.stdin.isatty():
        try:
            return choice("Pick a server (↑/↓, Enter; Ctrl+C quits):",
                          options=[(GLOBAL, global_label), *enumerate(labels)], default=GLOBAL)
        except (KeyboardInterrupt, EOFError):
            return None
    print("Servers:")
    print(f" g) {global_label}")
    for i, text in enumerate(labels, 1):
        print(f" {i}) {text}")
    while True:
        try:
            raw = _input("Pick a server (number, part of its name, g for global, q to quit): ").strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if raw.lower() in ("q", "quit", "exit"):
            return None
        if raw.lower() in ("g", "global"):
            return GLOBAL
        if raw.isdigit() and 1 <= int(raw) <= len(labels):
            return int(raw) - 1
        matches = [i for i, t in enumerate(labels) if raw and raw.lower() in t.split("  ")[0].lower()]
        if len(matches) == 1:
            return matches[0]
        print(f"'{raw}' matches {len(matches)} servers — use the number." if matches
              else f"Type 1–{len(labels)}, part of a name, or g.")


def _stats(guild_id: int) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*), min(created_at)::date, max(created_at)::date FROM messages WHERE guild_id = %s",
                    (guild_id,))
        n, first, last = cur.fetchone()
        cur.execute("SELECT count(*) FILTER (WHERE burst_type IS NULL), count(burst_type), count(summary) "
                    "FROM episodes WHERE guild_id = %s", (guild_id,))
        convo, bursts, summarized = cur.fetchone()
        cur.execute("SELECT count(*) FROM episode_embeddings ee JOIN episodes e ON e.id = ee.episode_id "
                    "WHERE e.guild_id = %s", (guild_id,))
        embedded = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM digests WHERE guild_id = %s", (guild_id,))
        digests = cur.fetchone()[0]
        cur.execute("SELECT source, count(*) FROM identity_names WHERE guild_id = %s GROUP BY 1", (guild_id,))
        names = dict(cur.fetchall())
        cur.execute("SELECT allow_sensitive, locked, qa_channel_id FROM guild_config WHERE guild_id = %s",
                    (guild_id,))
        row = cur.fetchone()
    print(f"messages {n:,} ({first} → {last}); episodes {convo:,} + {bursts:,} bursts; "
          f"summarized {summarized:,}; embedded {embedded:,}; digests {digests:,}")
    print(f"name observations {names or 'none'}; sensitive topics {'on' if row and row[0] else 'off'}")
    print(f"questions today in Discord: {usage.used_today(guild_id)} "
          f"(limit {usage.limit_text(usage.limit_for(guild_id)[0], usage.extra_today(guild_id))})")
    print(f"Discord: {f'enabled, Q&A channel {row[2]}' if row and row[2] else 'not enabled'}; "
          f"{'LOCKED (admins cannot sync/rebuild/wipe)' if row and row[1] else 'unlocked'}")


def _ago(t) -> str:
    """'3 days ago' / '5 hours ago' / 'just now'."""
    from datetime import datetime, timezone
    s = (datetime.now(timezone.utc) - t).total_seconds()
    for unit, n in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if s >= n:
            k = int(s // n)
            return f"{k} {unit}{'s' if k != 1 else ''} ago"
    return "just now"


def _info(guild_id: int, detailed: bool = False) -> None:
    """/info [detailed]: everything about the current server in one place."""
    from datetime import date, timedelta as td
    from .backup import _details, _snowflake_time
    from .bot import autosync
    from .db import pool_dbname
    from .guild_data import channel_states
    from .ingest import cache
    from .ingest.joblock import is_busy
    from .query.counts import activity

    g = guild_id
    with get_conn() as conn:
        cur = conn.cursor()
        d = _details(cur, g)
        states = channel_states(cur, g)
        cur.execute("SELECT channel_id, name FROM channels WHERE guild_id = %s", (g,))
        names = dict(cur.fetchall())
        cur.execute("SELECT channel_id, last_message_id, last_fetched_at FROM ingest_cursors WHERE guild_id = %s", (g,))
        cursors = {c: (m, t) for c, m, t in cur.fetchall()}
        cur.execute("SELECT voice FROM guild_config WHERE guild_id = %s", (g,))
        row = cur.fetchone()
        voice = row[0] if row else None
        cache_rows = [r for r in cache.stats(cur)["rows"] if r["guild_id"] == g]
        cur.execute("SELECT channel_id, count(*) FILTER (WHERE burst_type IS NULL), min(started_at)::date, "
                    "max(ended_at)::date FROM episodes WHERE guild_id = %s GROUP BY 1", (g,))
        convs = {c: (n, a, z) for c, n, a, z in cur.fetchall()}

    label = lambda c: f"#{names.get(c, c)}"
    st = d.get("settings") or {}
    print(f"{_names.get(g, g)}  id={g}  database {pool_dbname() or DB_NAME}")

    if d["first_message"]:
        fetched = [t for _, t in cursors.values() if t]
        last_fetch = max(fetched) if fetched else None
        print(f"  Data       {sum(n for _, n in d['channels']):,} messages, {d['first_message']} → {d['last_message']}"
              + (f" (last fetched {last_fetch:%Y-%m-%d %H:%M} UTC, {_ago(last_fetch)})" if last_fetch else ""))
        print(f"             {d['conversations']:,} conversations + {d['bursts']:,} bursts; "
              f"{d['summarized']:,} summarized, {d['embedded']:,} embedded; "
              f"digests {d['weekly_digests']:,} weekly / {d['monthly_digests']:,} monthly")
        print(f"             {d['members']:,} members ({d['name_observations']:,} name observations)")
    else:
        print("  Data       nothing stored yet")

    by_state: dict[str, list[int]] = {}
    for cid, s in states.items():
        by_state.setdefault(s["state"], []).append(cid)
    line = lambda k: ", ".join(label(c) for c in sorted(by_state.get(k, []), key=lambda c: names.get(c, "")))
    print(f"  Channels   included: {line('included') or 'none'}")
    print(f"             never: {line('never') or 'none'}")
    for cid in by_state.get("removed", []):
        wipe = states[cid]["removed_at"] + td(days=config.CHANNEL_REMOVED_WIPE_DAYS)
        print(f"             removed: {label(cid)} (auto-wipe {wipe:%Y-%m-%d})")
    if by_state.get("not included"):
        print(f"             stored but not included: {line('not included')}")

    if st:
        limit, source = usage.limit_for(g)
        print("  Discord    Q&A " + (f"#{st['qa_channel']}" if st.get("qa_channel") else "not set")
              + f" · {'LOCKED' if st.get('locked') else 'unlocked'}"
              + f" · sensitive {'on' if st.get('allow_sensitive') else 'off'}"
              + f" · voice {f'custom ({len(voice):,} chars)' if voice else 'default'}")
        print(f"  Questions  {usage.used_today(g)} today, limit {usage.limit_text(limit, usage.extra_today(g))} "
              f"({source}); {d['questions_logged']:,} logged in all")
    else:
        print("  Discord    not set up (/sb enable)")
    week = [r for r in usage.summary(7) if r["guild_id"] == g]
    if week:
        print(f"             last 7 days: {sum(r['answered'] for r in week):,} answered, "
              f"{sum(r['errors'] for r in week):,} errors, ~${sum(r['cost'] for r in week):.2f}")

    sched = autosync.describe(g).replace("**", "").replace("\n", "\n             ")
    print(f"  Sync       {sched}")
    print("             " + (f"last /sb or console sync {st['last_sync']}" if st.get("last_sync")
                                  else "no /sb or console sync yet (indexed by the ingest scripts)")
          + f"; {'a sync, rebuild or wipe is running now' if is_busy(g) else 'nothing running'}")

    if cache_rows:
        one = {"summaries": "summary", "topic windows": "topic window"}
        print("  Cache      " + "; ".join(f"{r['rows']:,} {one[r['kind']] if r['rows'] == 1 else r['kind']} "
                                           f"({r['bytes'] / 1e6:,.1f} MB, last used "
                                           f"{r['last_used']:%Y-%m-%d})" for r in cache_rows))
    else:
        print("  Cache      empty")

    if not detailed:
        print("  (/info detailed: per channel, voice note, 30 days of questions, hours, most active)")
        return

    print("\nChannels")
    for cid in sorted(states, key=lambda c: (states[c]["state"] != "included", names.get(c, ""))):
        s = states[cid]
        n, a, z = convs.get(cid, (0, None, None))
        cur_ = cursors.get(cid)
        print(f"  {label(cid)[:28]:28s} {s['state']:12s} {s['messages']:>9,} msgs  {n:>7,} conversations"
              + (f" ({a} → {z})" if a else "")
              + (f"  fetched up to {_snowflake_time(cur_[0])}" if cur_ else ""))

    print("\nVoice note")
    print("  " + (voice.replace("\n", "\n  ") if voice else "(none: the shared default voice)"))

    print("\nQuestions, last 30 days")
    month = [r for r in usage.summary(30) if r["guild_id"] == g]
    for r in month:
        secs = f"{r['avg_seconds']:.0f}s avg" if r["avg_seconds"] else "-"
        print(f"  {r['day']}  {r['answered']:4d} answered  {r['errors']:3d} errors  {secs:>8s}  ~${r['cost']:.2f}")
    if not month:
        print("  none")

    since = (date.today() - td(days=90)).isoformat()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT extract(hour FROM created_at AT TIME ZONE 'UTC')::int, count(*) FROM messages "
                    "WHERE guild_id = %s AND created_at >= %s GROUP BY 1", (g, since))
        hours = dict(cur.fetchall())
    if not hours:
        print("\nNo messages in the last 90 days.")
        return
    top, bars = max(hours.values()), "▁▂▃▄▅▆▇█"
    print(f"\nMessages by hour, UTC, last 90 days (quietest: {autosync.quiet_hour(g)['hour']:02d}:00)")
    print("  " + "".join(bars[min(7, int(8 * hours.get(h, 0) / (top + 1)))] for h in range(24)))
    print("  0    5    10   15   20  ")
    act = activity(g, after=since, by="person", top=10)
    print(f"\nMost active, last 90 days ({act['total']:,} messages from {act['people']:,} people)")
    for who, n in act["rows"]:
        print(f"  {who:30s} {n:>7,}")


def _info_all(detailed: bool = False) -> None:
    """/info in global mode: one block per server in this database."""
    from .backup import _all_guilds
    from .bot import autosync
    from .db import pool_dbname
    from .guild_data import channel_states
    from .ingest.joblock import is_busy
    with get_conn() as conn:
        cur = conn.cursor()
        guilds = _all_guilds(cur)
        cur.execute("SELECT guild_id, name FROM guilds")
        names = dict(cur.fetchall())
        cur.execute("SELECT guild_id, count(*), min(created_at)::date, max(created_at)::date FROM messages GROUP BY 1")
        msgs = {g: (n, a, z) for g, n, a, z in cur.fetchall()}
        cur.execute("SELECT guild_id, max(last_fetched_at) FROM ingest_cursors GROUP BY 1")
        fetched = dict(cur.fetchall())
        cur.execute("SELECT guild_id, qa_channel_id IS NOT NULL, locked, allow_sensitive, voice IS NOT NULL "
                    "FROM guild_config")
        cfg = {g: rest for g, *rest in cur.fetchall()}
        states = {g: channel_states(cur, g) for g in guilds}
    print(f"{len(guilds)} server(s) in {pool_dbname() or DB_NAME}")
    for g in guilds:
        n, first, last = msgs.get(g, (0, None, None))
        enabled, locked, sensitive, voice = cfg.get(g, (False, False, False, False))
        included = sum(1 for st in states[g].values() if st["state"] == "included")
        limit = usage.limit_for(g)[0]
        sync = autosync.settings(g)
        print(f"\n{names.get(g, g)}  id={g}")
        print(f"  {n:,} messages" + (f", {first} → {last}" if first else "")
              + (f"; last fetched {fetched[g]:%Y-%m-%d %H:%M} UTC ({_ago(fetched[g])})" if fetched.get(g) else "")
              + f"; {included} channel(s) included")
        print(f"  {'enabled' if enabled else 'not set up'} · {'LOCKED' if locked else 'unlocked'} · "
              f"sensitive {'on' if sensitive else 'off'} · voice {'custom' if voice else 'default'} · "
              f"{usage.used_today(g)} questions today (limit {usage.limit_text(limit, usage.extra_today(g))})")
        print(f"  daily sync {'on' if sync['on'] else 'off'}"
              + (f", last {sync['last_at']:%Y-%m-%d %H:%M} UTC" if sync["last_at"] else "")
              + f" · {'a job is running' if is_busy(g) else 'nothing running'}")
    if detailed:
        print()
        _usage(30)
    else:
        print("\n(/info detailed adds 30 days of questions per server; /guild picks a server for its full /info)")


def _autosync_all() -> None:
    """/autosync in global mode: every server's daily sync schedule."""
    from .backup import _all_guilds
    from .bot import autosync
    with get_conn() as conn:
        cur = conn.cursor()
        guilds = _all_guilds(cur)
        cur.execute("SELECT guild_id, name FROM guilds")
        names = dict(cur.fetchall())
    for g in guilds:
        print(f"{names.get(g, g)}: " + autosync.describe(g).replace("**", "").replace("\n", "\n    "))
    print("Turn it on or off per server: /guild, then /autosync on|off.")


def _usage(days: int) -> None:
    """Questions asked in Discord: today against each server's limit, then per day."""
    print(f"Default daily limit: {usage.limit_text(config.QA_DAILY_LIMIT)} (QA_DAILY_LIMIT in .env); "
          "change one server with /limit")
    servers = usage.servers_today()
    if servers:
        print("Today (UTC):")
        for r in servers:
            src = "default" if r["source"] == "default" else "set for this server"
            print(f"  {r['name'][:28]:28s} {r['used']:4d} asked   limit {usage.limit_text(r['limit'], r['extra'])} ({src})")
    rows = usage.summary(days)
    if not rows:
        print(f"No questions asked in Discord in the last {days} days.")
        return
    print(f"Last {days} days:")
    for r in rows:
        secs = f"{r['avg_seconds']:.0f}s avg" if r["avg_seconds"] else "-"
        print(f"  {r['day']}  {r['name'][:24]:24s} {r['answered']:4d} answered  {r['errors']:3d} errors  "
              f"{secs:>8s}  ~${r['cost']:.2f}")
    print(f"  total ~${sum(r['cost'] for r in rows):.2f} over {days} days (Opus list prices)")


def _channel_names(guild_id: int) -> dict[int, str]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT channel_id, name FROM channels WHERE guild_id = %s", (guild_id,))
        return dict(cur.fetchall())


def _resolve(guild_id: int, words: str) -> list[int]:
    """Channel ids from ids or names (as saved from Discord); prints misses."""
    from .bot.admin import _channel_key
    names = _channel_names(guild_id)
    by_key = {_channel_key(n): cid for cid, n in names.items()}
    out = []
    for word in words.replace(",", " ").split():
        cid = int(word) if word.isdigit() else by_key.get(_channel_key(word))
        if cid is None:
            print(f"no channel called {word!r} (known: {', '.join(sorted(names.values())) or 'none saved yet'})")
        else:
            out.append(cid)
    return out


def _channels_view(guild_id: int) -> None:
    """Every channel the server has data for or has configured, by state."""
    from .guild_data import channel_states
    names = _channel_names(guild_id)
    with get_conn() as conn:
        states = channel_states(conn.cursor(), guild_id)
    order = {"included": 0, "removed": 1, "never": 2, "not included": 3}
    for cid, st in sorted(states.items(), key=lambda kv: (order[kv[1]["state"]], names.get(kv[0], ""))):
        extra = ""
        if st["state"] == "removed":
            wipe = st["removed_at"] + timedelta(days=config.CHANNEL_REMOVED_WIPE_DAYS)
            extra = f"  (removed; auto-wipe {wipe:%Y-%m-%d})"
        print(f"  {st['state']:13s} #{names.get(cid, cid)}  {st['messages']:,} messages{extra}")
    if not states:
        print("  no channels included yet")
    others = sorted(set(names) - set(states))
    if others:
        print(f"  not included: {', '.join('#' + names[c] for c in others)}")


def _channel_cmd(guild_id: int, cmd: str, rest: str) -> None:
    """Console channel controls (same rules as /sb in Discord)."""
    from .guild_data import include_channel, never_channel, remove_channel, unnever_channel, wipe_channel
    names = _channel_names(guild_id)
    for cid in _resolve(guild_id, rest):
        label = f"#{names.get(cid, cid)}"
        with get_conn() as conn:
            cur = conn.cursor()
            if cmd == "/include":
                try:
                    print(f"{label}: {include_channel(cur, guild_id, cid)} (fetch it with: python -m "
                          f"scrollback.ingest.fetcher --channel {cid}, or /sb sync in Discord)")
                except ValueError:
                    print(f"{label} is on the never list; /unblock it first")
            elif cmd == "/remove-channel":
                when = remove_channel(cur, guild_id, cid)
                print(f"{label}: removed, no longer used in answers; data auto-wipes {when:%Y-%m-%d}"
                      if when else f"{label} wasn't included")
            elif cmd == "/wipe-channel":
                n = wipe_channel(cur, guild_id, cid)
                print(f"{label}: wiped ({n['messages']:,} messages, {n['episodes']:,} episodes)")
            elif cmd == "/block":
                when = never_channel(cur, guild_id, cid)
                print(f"{label}: on the never list" + (f"; was included, now removed (auto-wipe {when:%Y-%m-%d})"
                                                       if when else ""))
            elif cmd == "/unblock":
                print(f"{label}: " + ("off the never list (not included; /include it to index)"
                                      if unnever_channel(cur, guild_id, cid) else "wasn't on the never list"))
    _channels_view(guild_id)


def _limit_cmd(guild_id: int, rest: str) -> None:
    """/limit [N | unlimited | default] for the current server."""
    arg = rest.strip().lower()
    if arg:
        if arg.isdigit():
            usage.set_limit(guild_id, int(arg))
        elif arg in ("unlimited", "none", "off"):
            usage.set_limit(guild_id, 0)
        elif arg == "default":
            usage.set_limit(guild_id, None)
        else:
            print("usage: /limit [N | unlimited | default]")
            return
    limit, source = usage.limit_for(guild_id)
    print(f"{_names.get(guild_id, guild_id)}: {usage.limit_text(limit, usage.extra_today(guild_id))} ({source}); "
          f"{usage.used_today(guild_id)} asked today. Takes effect immediately.")


def _mb(n: int | None) -> str:
    return f"{(n or 0) / 1e6:,.1f} MB"


def _cache_cmd(rest: str) -> None:
    """/cache: what the derivation cache holds, per server.  /cache expire [DAYS]:
    delete rows unused for DAYS (default CACHE_EXPIRE_DAYS) now."""
    from .ingest import cache
    words = rest.split()
    if words and words[0] == "expire":
        if len(words) > 1 and not words[1].isdigit():
            print("usage: /cache expire [DAYS]")
            return
        days = int(words[1]) if len(words) > 1 else config.CACHE_EXPIRE_DAYS
        if not days:
            print("Nothing to do: CACHE_EXPIRE_DAYS is 0 (never). Give a number: /cache expire 90")
            return
        with get_conn() as conn:
            n = cache.expire(conn.cursor(), days)
        print(f"Deleted {n:,} rows unused for {days} days.")
    elif words:
        print("usage: /cache [expire [DAYS]]")
        return
    with get_conn() as conn:
        st = cache.stats(conn.cursor())
    expiry = (f"rows unused for {st['expire_days']} days are deleted every 6 h" if st["expire_days"]
              else "never expires (CACHE_EXPIRE_DAYS=0)")
    total = sum(r["rows"] for r in st["rows"])
    print(f"Derivation cache: {total:,} rows, {_mb(st['disk_bytes'])} on disk; {expiry}")
    for r in st["rows"]:
        print(f"  {r['name'][:24]:24s} {r['kind']:14s} {r['rows']:>8,} rows  {_mb(r['bytes']):>9s}  "
              f"since {r['oldest']:%Y-%m-%d}  last used {r['last_used']:%Y-%m-%d}  "
              f"unused 30d/90d/1y: {r['unused_30']:,}/{r['unused_90']:,}/{r['unused_365']:,}")
    print("Haiku results only (topic windows, summaries). Deleting rows loses nothing the bot answers from;\n"
          "a later rebuild just pays for that text again.")


async def _fetch_included(guild_id: int, channel_ids: list[int]) -> tuple[int, list[str]]:
    """Fetch new messages from these channels over Discord's REST API (safe
    while the bot runs).  Returns (messages stored, problems)."""
    import discord
    from .ingest.fetcher import fetch_channel
    client = discord.Client(intents=discord.Intents.none())
    await client.login(config.DISCORD_BOT_TOKEN)
    total, problems = 0, []
    try:
        for cid in channel_ids:
            try:
                ch = await client.fetch_channel(cid)
            except (discord.NotFound, discord.Forbidden):
                problems.append(f"channel {cid}: the bot can't see it")
                continue
            shown = [0]

            def progress(n, ch=ch):
                if n - shown[0] >= 2000:
                    shown[0] = n
                    print(f"  #{ch.name}: {n:,} new messages so far…", flush=True)
            n, problem = await fetch_channel(ch, guild_id, progress_cb=progress)
            print(f"  #{ch.name}: {n:,} new messages")
            total += n
            if problem:
                problems.append(problem)
    finally:
        await client.close()
    return total, problems


def _sync_cmd(guild_id: int) -> None:
    """/sync: what /sb sync does, from the console: fetch the included
    channels, then segment and index.  Holds the server's job lock."""
    import asyncio
    from .bot.admin import _touch_last_ingest
    from .guild_data import channel_states
    from .ingest.embedder import enrich_guild
    from .ingest.joblock import JobLock, ServerBusy
    from .ingest.segmenter import segment_guild
    if not config.DISCORD_BOT_TOKEN:
        print("/sync needs DISCORD_BOT_TOKEN to read Discord. /rebuild re-indexes what's stored without it.")
        return
    with get_conn() as conn:
        states = channel_states(conn.cursor(), guild_id)
    included = [cid for cid, st in states.items() if st["state"] == "included"]
    if not included:
        print("No channels are included for this server: /include CHANNEL first.")
        return
    start = time.monotonic()
    try:
        with JobLock(guild_id):
            print(f"Fetching {len(included)} channel(s)…")
            fetched, problems = asyncio.run(_fetch_included(guild_id, included))
            seg = segment_guild(guild_id)
            enriched = enrich_guild(guild_id)
            _touch_last_ingest(guild_id)
    except ServerBusy as e:
        print(e)
        return
    convs = sum(r["episodes"] for r in seg.values())
    print(f"Done in {time.monotonic() - start:.0f}s: {fetched:,} new messages, {convs:,} conversations (re)built, "
          f"{enriched['summaries']:,} summaries, {enriched['embeddings']:,} embeddings, "
          f"{enriched['digests']:,} digests updated.")
    for p in problems:
        print(f"  ⚠ {p}")
    if enriched["unfinished"]:
        print(f"  ⚠ {enriched['unfinished']:,} conversations/digests failed; /sync again picks them up")


def _autosync_cmd(guild_id: int, rest: str) -> None:
    """/autosync [on | off | hour N | hour auto] for the current server."""
    from .bot import autosync
    words = rest.lower().split()
    if words == ["on"] or words == ["off"]:
        autosync.set_on(guild_id, words[0] == "on")
    elif len(words) == 2 and words[0] == "hour" and (words[1] == "auto" or
                                                     (words[1].isdigit() and 0 <= int(words[1]) <= 23)):
        autosync.set_hour(guild_id, None if words[1] == "auto" else int(words[1]))
    elif words:
        print("usage: /autosync [on | off | hour N (0-23, UTC) | hour auto]")
        return
    print(f"{_names.get(guild_id, guild_id)}: " + autosync.describe(guild_id).replace("**", ""))
    print("Runs from the bot (every 5 minutes it checks which servers are due); the bot must be running.")


def _credit_cmd(guild_id: int, rest: str) -> None:
    """/credit [N | clear]: extra questions for the current server, today (UTC) only."""
    arg = rest.strip().lower()
    if arg.isdigit() and int(arg) > 0:
        usage.add_extra(guild_id, int(arg))
    elif arg == "clear":
        usage.add_extra(guild_id, None)
    elif arg:
        print("usage: /credit [N | clear]   (N extra questions for today, added to any already given)")
        return
    limit, _ = usage.limit_for(guild_id)
    extra, used = usage.extra_today(guild_id), usage.used_today(guild_id)
    if not limit:
        print(f"{_names.get(guild_id, guild_id)} is unlimited, so extra questions make no difference.")
        return
    left = max(limit + extra - used, 0)
    print(f"{_names.get(guild_id, guild_id)}: {usage.limit_text(limit, extra)}; {used} asked today, "
          f"{left} left. Extra questions lapse at 00:00 UTC (in {str(usage.until_reset()).split('.')[0]}).")


def _settings(guild_id: int) -> tuple[bool, str | None]:
    """(allow_sensitive, voice) for the server."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT allow_sensitive, voice FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return (bool(row[0]), row[1]) if row else (False, None)


def _voice(guild_id: int, rest: str) -> None:
    sub, _, path = rest.partition(" ")
    if sub == "generate":
        from .bot.admin import set_voice
        from .query.voice import _emoji_via_rest, generate
        print("writing a voice note from this server's chat (one Opus call, ~$0.10)…")
        if not config.DISCORD_BOT_TOKEN:
            print("(no DISCORD_BOT_TOKEN: the server's custom emoji can't be listed, so the note won't suggest any)")
        r = generate(guild_id, _emoji_via_rest(guild_id) if config.DISCORD_BOT_TOKEN else {})
        if "error" in r:
            print(r["error"])
            return
        print(f"\n{r['note']}\n\n--- {r['samples']} conversations sampled, tokens {r['usage']}")
        if _input("Save this as the server's voice note? [y/N] ").strip().lower() == "y":
            set_voice(guild_id, r["note"])
            print("saved")
        else:
            print("not saved")
        return
    if sub in ("load", "clear"):
        text = open(path.strip(), encoding="utf-8").read().strip() if sub == "load" else None
        with get_conn() as conn:
            conn.cursor().execute(
                "INSERT INTO guild_config (guild_id, voice) VALUES (%s, %s) "
                "ON CONFLICT (guild_id) DO UPDATE SET voice = EXCLUDED.voice", (guild_id, text))
    voice = _settings(guild_id)[1]
    print(voice or "(no voice note: answers use the shared default voice)")


# ─── Owner log (/log) ────────────────────────────────────────────────────────
# Settings live in .env (ownerlog.py): they describe this install, not a
# server, so backups never carry them.  The running bot notices the change.

_LEVEL_TEXT = {"errors": "errors only (you're pinged)",
               "warnings": "errors (you're pinged) and warnings",
               "all": "errors (you're pinged), warnings and routine news (daily sync results, wipes)"}


def _pick(title: str, labels: list[str], default: int = 0) -> int | None:
    """The index of the chosen line, or None if cancelled.  Arrow keys when
    the terminal allows, else a numbered list."""
    import sys
    try:
        from prompt_toolkit.shortcuts import choice
    except ImportError:
        choice = None
    if choice is not None and sys.stdin.isatty():
        try:
            return choice(f"{title} (↑/↓, Enter; Ctrl+C cancels):", options=list(enumerate(labels)),
                          default=default)
        except (KeyboardInterrupt, EOFError):
            return None
    print(f"{title}:")
    for i, text in enumerate(labels, 1):
        print(f" {i}) {text}")
    while True:
        try:
            raw = _input(f"Number (Enter: {default + 1}, q cancels): ").strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if raw.lower() in ("q", "quit"):
            return None
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(labels):
            return int(raw) - 1
        print(f"Type 1–{len(labels)}.")


def _discord(fn, members: bool = False):
    """await fn(client) with a REST-only login (safe while the bot runs)."""
    import asyncio
    import discord

    async def go():
        intents = discord.Intents.none()
        intents.members = members
        client = discord.Client(intents=intents)
        await client.login(config.DISCORD_BOT_TOKEN)
        try:
            return await fn(client)
        finally:
            await client.close()
    return asyncio.run(go())


async def _guild_with(client, guild_id: int):
    """(guild, its channels, the bot's member there): enough to work out permissions."""
    guild = await client.fetch_guild(guild_id)
    return guild, await guild.fetch_channels(), await guild.fetch_member(client.user.id)


def _channel_rows(guild, chans, me) -> list[dict]:
    """Text channels in Discord's order, with whether the bot can post and
    whether everyone can see them."""
    import discord
    cats = {c.id: c for c in chans if isinstance(c, discord.CategoryChannel)}
    rows = []
    for c in chans:
        if not isinstance(c, discord.TextChannel):
            continue
        p = c.permissions_for(me)
        cat = cats.get(c.category_id)
        rows.append({"id": c.id, "name": c.name, "category": cat.name if cat else None,
                     "order": (cat.position if cat else -1, c.position),
                     "can_post": bool(p.view_channel and p.send_messages),
                     "public": bool(c.permissions_for(guild.default_role).view_channel)})
    return sorted(rows, key=lambda r: r["order"])


async def _log_place(client, channel_id: int) -> tuple[str, dict | None]:
    """(server name, the channel's row) for the configured log channel."""
    raw = await client.fetch_channel(channel_id)
    guild, chans, me = await _guild_with(client, raw.guild.id)
    return guild.name, next((r for r in _channel_rows(guild, chans, me) if r["id"] == channel_id), None)


def _member_label(m: dict, owners: set[int], alike: set[int]) -> str:
    return (f"{m['display']} · @{m['name']} · {m['id']}" + ("  ← owns this bot" if m["id"] in owners else "")
            + ("  ⚠ name looks like another member's" if m["id"] in alike else ""))


_CONFUSABLE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "3": "e", "4": "a", "@": "a",
                             "5": "s", "$": "s", "7": "t", "8": "b",
                             "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "l",
                             "ј": "j", "ѕ": "s", "ԁ": "d", "ο": "o", "α": "a", "ν": "v", "κ": "k", "ɡ": "g"})


def _skeleton(name: str) -> str:
    """A name reduced to how it looks: case, accents, look-alike letters and
    punctuation ignored, so 'Mia', 'MІA' (Cyrillic І) and 'm.i.a' match."""
    import unicodedata
    s = "".join(ch for ch in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(ch))
    s = s.casefold().translate(_CONFUSABLE).replace("rn", "m").replace("vv", "w")
    return "".join(ch for ch in s if ch.isalnum())


def lookalikes(members: list[dict]) -> set[int]:
    """Members whose display name, global name or username looks like another member's."""
    by: dict[str, set[int]] = {}
    for m in members:
        for name in {m["display"], m.get("global") or "", m["name"]}:
            if _skeleton(name):
                by.setdefault(_skeleton(name), set()).add(m["id"])
    return {i for ids in by.values() if len(ids) > 1 for i in ids}


def _match_members(members: list[dict], owners: set[int], query: str) -> list[dict]:
    q = query.strip().casefold().lstrip("@")
    hit = lambda m: q and (q in m["display"].casefold() or q in (m.get("global") or "").casefold()
                           or q in m["name"].casefold() or str(m["id"]).startswith(q))
    return [m for m in members if m["id"] in owners or hit(m)]


def _log_show() -> None:
    from . import ownerlog
    st = ownerlog.settings()
    print(f"Owner log (in {config.ENV_PATH}; for you only, never shown to server admins)")
    where, who = (f"channel {st['channel']}" if st["channel"] else None), (str(st["owner"]) if st["owner"] else None)
    if config.DISCORD_BOT_TOKEN and (st["channel"] or st["owner"]):
        async def look(client):
            nonlocal where, who
            if st["channel"]:
                try:
                    server, row = await _log_place(client, st["channel"])
                    where = (f"#{row['name']} in {server}  " + ("✓ the bot can post there" if row["can_post"]
                                                               else "✗ the bot can't post there")
                             + ("  ⚠ everyone in the server can see it" if row["public"] else "")) if row else where
                except Exception as e:
                    where = f"channel {st['channel']}  ✗ the bot can't see it ({type(e).__name__})"
            if st["owner"]:
                try:
                    u = await client.fetch_user(st["owner"])
                    app = await client.application_info()
                    owners = {m.id for m in app.team.members} if app.team else {app.owner.id}
                    who = f"{u.global_name or u.name} · @{u.name} · {u.id}" + (
                        "  (owns this bot)" if u.id in owners else "  ⚠ not the account that owns this bot")
                except Exception as e:
                    who = f"{st['owner']} ({type(e).__name__})"
        _discord(look)
    print(f"  channel  {where or 'off: /log channel picks one'}")
    print(f"  owner    {who or 'not set: /log owner (until then nobody is pinged)'}")
    print(f"  level    {st['level']}: {_LEVEL_TEXT[st['level']]}")
    print("The running bot picks up changes on its next post; no restart needed.")


def _log_set(values: dict[str, str | None], said: str) -> None:
    from . import envfile
    envfile.update(config.ENV_PATH, values)
    print(said)


def _log_channel() -> None:
    async def servers(client):
        return sorted([(g.id, g.name) async for g in client.fetch_guilds(limit=None)], key=lambda g: g[1].casefold())
    guilds = _discord(servers)
    if not guilds:
        print("The bot isn't in any server.")
        return
    i = _pick("Server for the log channel", [f"{name}  id={gid}" for gid, name in guilds])
    if i is None:
        return
    gid, server = guilds[i]
    rows = _discord(lambda client: _with_rows(client, gid))
    if not rows:
        print(f"{server} has no text channels.")
        return
    labels = [f"#{r['name']}" + (f"  ({r['category']})" if r["category"] else "")
              + ("" if r["can_post"] else "  ✗ the bot can't post here")
              + ("  ⚠ everyone can see it" if r["public"] else "") for r in rows]
    default = next((k for k, r in enumerate(rows) if "log" in r["name"].lower() and r["can_post"]), 0)
    j = _pick(f"Log channel in {server}", labels, default)
    if j is None:
        return
    r = rows[j]
    _log_set({"LOG_CHANNEL_ID": str(r["id"])}, f"Saved: the owner log posts to #{r['name']} in {server}.")
    if not r["can_post"]:
        print("  ⚠ The bot can't post there yet: give it View Channel and Send Messages.")
    if r["public"]:
        print("  ⚠ Everyone in that server can see the channel. The log names servers and channels; "
              "a private channel is better.")
    print("/log test posts a test message" + (" and pings you." if _owner_set() else "; /log owner sets who's pinged."))


async def _with_rows(client, guild_id: int) -> list[dict]:
    return _channel_rows(*await _guild_with(client, guild_id))


def _owner_set() -> bool:
    from . import ownerlog
    return bool(ownerlog.settings()["owner"])


def _log_owner(rest: str) -> None:
    import discord
    from . import ownerlog
    if rest == "clear":
        _log_set({"OWNER_USER_ID": None}, "Owner cleared: nobody is pinged.")
        return
    st = ownerlog.settings()
    if not st["channel"]:
        print("Pick the log channel first (/log channel): the owner is chosen from that server's members.")
        return

    async def people(client):
        app = await client.application_info()
        owners = {m.id for m in app.team.members} if app.team else {app.owner.id}
        raw = await client.fetch_channel(st["channel"])
        guild = await client.fetch_guild(raw.guild.id)
        members = [{"id": m.id, "display": m.display_name, "global": m.global_name, "name": m.name}
                   async for m in guild.fetch_members(limit=None) if not m.bot]
        return guild.name, owners, members
    try:
        server, owners, members = _discord(people, members=True)
    except discord.HTTPException as e:
        print(f"Couldn't list the members ({e}). The bot needs the Server Members intent "
              "(Developer Portal > Bot).")
        return
    alike = lookalikes(members)
    members.sort(key=lambda m: (m["id"] not in owners, m["display"].casefold()))
    shown = members
    while len(shown) > 20:
        try:
            q = _input(f"{len(members):,} members in {server}. Type part of a name, @username or ID "
                       "(Enter: just the bot's owner): ")
        except (KeyboardInterrupt, EOFError):
            return
        shown = _match_members(members, owners, q)
        if len(shown) > 20:
            print(f"{len(shown)} match; type more.")
    if not shown:
        print(f"Nobody matches, and the account that owns the bot isn't in {server}.")
        return
    i = _pick("Bot owner (check the @username and ID, not just the name)",
              [_member_label(m, owners, alike) for m in shown])
    if i is None:
        return
    m = shown[i]
    print(f"Owner: {_member_label(m, owners, alike)}")
    if m["id"] not in owners:
        print("  ⚠ This isn't the account that owns the bot application.")
    if m["id"] in alike:
        print("  ⚠ Another member has a similar name: check the @username and ID.")
    try:
        ok = _input("Ping this account when something needs you? [y/N] ").strip().lower() == "y"
    except (KeyboardInterrupt, EOFError):
        ok = False
    if ok:
        _log_set({"OWNER_USER_ID": str(m["id"])}, f"Saved: @{m['name']} ({m['id']}) is pinged on errors.")
    else:
        print("not saved")


def _log_test() -> None:
    import discord
    from . import ownerlog
    st = ownerlog.settings()
    if not st["channel"]:
        print("No log channel: /log channel picks one.")
        return

    async def send(client):
        ch = await client.fetch_channel(st["channel"])
        ping = f" <@{st['owner']}>" if st["owner"] else ""
        await ch.send("🧪 Test from the console: the owner log works." + ping,
                      allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                               users=[discord.Object(st["owner"])])
                      if st["owner"] else discord.AllowedMentions.none())
    try:
        _discord(send)
    except discord.HTTPException as e:
        print(f"Couldn't post: {e}")
        return
    print("Posted" + (" with a ping." if st["owner"] else " (no owner set, so no ping)."))


def _log_cmd(s, rest: str) -> None:
    """/log [channel | owner [clear] | level errors|warnings|all | test | off]"""
    from . import ownerlog
    words = rest.lower().split()
    if not words:
        _log_show()
    elif words == ["off"]:
        _log_set({"LOG_CHANNEL_ID": None}, "Owner log off: problems only go to the bot's terminal output.")
    elif len(words) == 2 and words[0] == "level" and words[1] in ownerlog.LEVELS:
        _log_set({"LOG_LEVEL": words[1]}, f"Level {words[1]}: {_LEVEL_TEXT[words[1]]}.")
    elif words in (["channel"], ["owner"], ["owner", "clear"], ["test"]):
        if not config.DISCORD_BOT_TOKEN and words != ["owner", "clear"]:
            print(f"/log {words[0]} needs DISCORD_BOT_TOKEN to reach Discord.")
        elif words[0] == "channel":
            _log_channel()
        elif words[0] == "owner":
            _log_owner(" ".join(words[1:]))
        else:
            _log_test()
    else:
        print("usage: /log [channel | owner [clear] | level errors|warnings|all | test | off]")


def _ask(guild_id: int, question: str) -> None:
    t = time.time()
    a = answer(guild_id, question, "the console user", *_settings(guild_id))
    u = a.usage
    cost = usage.cost(u)
    print(f"\n{a.text}\n")
    used = [f"searches {a.queries[1:]}" if a.queries[1:] else "", f"reads {a.reads}" if a.reads else "",
            f"timeline {a.timelines}" if a.timelines else "", f"counts {a.counts}" if a.counts else ""]
    print(f"--- {time.time() - t:.0f}s · ~${cost:.3f} · {u.get('calls')} calls · "
          f"{' · '.join(x for x in used if x) or 'answered from the first search'}")


# ─── Commands ────────────────────────────────────────────────────────────────

@dataclass
class Session:
    guild_id: int | None               # None: global mode (all servers)
    db: str | None                     # --db: only this database
    done: bool = False

    @property
    def is_global(self) -> bool:
        return self.guild_id is None


@dataclass(frozen=True)
class Command:
    """One console command: shown by /help and the / menu, run by the loop."""
    usage: str                         # arguments, as shown in help
    help: str
    run: Callable[[Session, str], None]
    args: tuple[str, ...] = ()         # suggestions for the whole argument
    words: Callable[[Session], list[str]] | None = None   # suggestions for each word (channel names)
    scope: str = "server"              # server: needs a server · both: also in global mode · global: only there


def _on_off(name: str, column: str, note: str = ""):
    def run(s: Session, rest: str) -> None:
        if rest not in ("on", "off"):
            print(f"usage: {name} on|off")
            return
        with get_conn() as conn:
            conn.cursor().execute(
                f"INSERT INTO guild_config (guild_id, {column}) VALUES (%s, %s) "
                f"ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}", (s.guild_id, rest == "on"))
        print(f"{name[1:]} {rest}" + (note if rest == "on" else ""))
    return run


def _backup_cmd(s: Session, rest: str) -> None:
    from .backup import backup, default_path
    if s.is_global:
        from .db import pool_dbname
        db = pool_dbname() or DB_NAME
        out = rest or default_path(None, db)
        m = backup(out, None, db)
        print(f"backed up all {len(m['servers'])} server(s) in {db} to {out} "
              f"({sum(t['rows'] for t in m['tables'].values()):,} rows)")
        return
    db = _dbs.get(s.guild_id, s.db or DB_NAME)
    out = rest or default_path([s.guild_id], db)
    m = backup(out, [s.guild_id], db)
    rows = sum(t["rows"] for t in m["tables"].values())
    print(f"backed up {_names.get(s.guild_id, s.guild_id)} to {out} ({rows:,} rows); "
          "restore with: python -m scrollback.backup restore FILE")


def _rebuild_cmd(s: Session, rest: str) -> None:
    from .ingest.embedder import enrich_guild
    from .ingest.joblock import JobLock, ServerBusy
    from .ingest.segmenter import segment_guild
    try:
        with JobLock(s.guild_id):
            print(segment_guild(s.guild_id, rebuild=True))
            print(enrich_guild(s.guild_id))
    except ServerBusy as e:
        print(e)


def _voice_cmd(s: Session, rest: str) -> None:
    if rest and rest not in ("clear", "generate") and not rest.startswith("load "):
        print("usage: /voice [load FILE | clear | generate]")
        return
    _voice(s.guild_id, rest)


def _channels_arg(name: str):
    def run(s: Session, rest: str) -> None:
        if not rest:
            print(f"usage: {name} CHANNEL …  (id or name)")
            return
        _channel_cmd(s.guild_id, name, rest)
    return run


def _guild_cmd(s: Session, rest: str) -> None:
    picked = _pick_guild(s.db)
    if picked is None:
        s.done = True
    else:
        s.guild_id = None if picked == GLOBAL else picked


def _global_cmd(s: Session, rest: str) -> None:
    init_pool(dbname=s.db or DB_NAME)
    s.guild_id = None
    print("global mode: commands across all servers; /guild picks one")


def _help_cmd(s: Session, rest: str) -> None:
    print(help_text(s))


def _channel_words(s: Session) -> list[str]:
    return sorted(_channel_names(s.guild_id).values())


COMMANDS: dict[str, Command] = {
    "/info":     Command("[detailed]", "a rundown of this server (global: of every server)",
                         lambda s, r: (_info_all if s.is_global else lambda d: _info(s.guild_id, d))(
                             r.lower() in ("detailed", "d")), ("detailed",), scope="both"),
    "/stats":    Command("", "what's indexed, in a few lines", lambda s, r: _stats(s.guild_id)),
    "/sync":     Command("", "fetch new messages from the included channels, then segment and index "
                             "(like /sb sync)", lambda s, r: _sync_cmd(s.guild_id)),
    "/rebuild":  Command("", "re-cut and re-index stored messages, no Discord fetch (costs Bedrock calls)",
                         _rebuild_cmd),
    "/channels": Command("", "which channels are included, removed, never, not included",
                         lambda s, r: _channels_view(s.guild_id)),
    "/include":  Command("CHANNEL …", "opt channels in to indexing (id or name)",
                         _channels_arg("/include"), words=_channel_words),
    "/remove-channel": Command("CHANNEL …", "stop indexing; hidden from answers; auto-wiped after 30 days",
                               _channels_arg("/remove-channel"), words=_channel_words),
    "/wipe-channel": Command("CHANNEL …", "delete a channel's data now",
                             _channels_arg("/wipe-channel"), words=_channel_words),
    "/block":    Command("CHANNEL …", "never index (also removes it if included)",
                         _channels_arg("/block"), words=_channel_words),
    "/unblock":  Command("CHANNEL …", "take off the never list", _channels_arg("/unblock"), words=_channel_words),
    "/autosync": Command("[on|off|hour N|hour auto]", "daily sync for this server (off by default; hour in UTC)",
                         lambda s, r: _autosync_all() if s.is_global else _autosync_cmd(s.guild_id, r),
                         ("on", "off", "hour auto", *(f"hour {h}" for h in range(24))), scope="both"),
    "/usage":    Command("[DAYS]", "questions asked in Discord per server: today vs limit, then per day with cost",
                         lambda s, r: _usage(int(r) if r.isdigit() else 7), ("7", "30", "90"), scope="both"),
    "/limit":    Command("[N|unlimited|default]", "show or set this server's daily question limit",
                         lambda s, r: _limit_cmd(s.guild_id, r), ("unlimited", "default")),
    "/credit":   Command("[N|clear]", "extra questions for this server, today only (UTC)",
                         lambda s, r: _credit_cmd(s.guild_id, r), ("clear",)),
    "/sensitive": Command("on|off", "let answers cover members' private matters on this server",
                          _on_off("/sensitive", "allow_sensitive"), ("on", "off")),
    "/lock":     Command("on|off", "stop Discord admins syncing, rebuilding, wiping or changing channels",
                         _on_off("/lock", "locked", " — Discord admins can't sync/rebuild/wipe/change channels"),
                         ("on", "off")),
    "/voice":    Command("[load FILE|clear|generate]", "show or set how answers talk here (generate: from its chat)",
                         _voice_cmd, ("generate", "clear", "load ")),
    "/cache":    Command("[expire [DAYS]]", "derivation cache per server; expire rows unused for DAYS",
                         lambda s, r: _cache_cmd(r), ("expire", "expire 90", "expire 365"), scope="both"),
    "/backup":   Command("[PATH]", "save this server's data to a bundle (global: every server)", _backup_cmd,
                         scope="both"),
    "/log":      Command("[channel|owner|level L|test|off]", "where problems are posted for you, who's pinged, "
                         "how much", _log_cmd, ("channel", "owner", "owner clear", "level errors",
                                                             "level warnings", "level all", "test", "off"),
                         scope="both"),
    "/guild":    Command("", "pick a server (or global)", _guild_cmd, scope="both"),
    "/global":   Command("", "global mode: commands across all servers", _global_cmd),
    "/help":     Command("", "this list", _help_cmd, scope="both"),
}


def _available(s: Session | None) -> dict[str, Command]:
    if s is None:
        return COMMANDS
    if s.is_global:
        return {n: c for n, c in COMMANDS.items() if c.scope in ("both", "global")}
    return {n: c for n, c in COMMANDS.items() if c.scope in ("both", "server")}


# How /help groups the commands (every command in exactly one group; a test checks)
HELP_GROUPS: list[tuple[str, list[str]]] = [
    ("Overview", ["/info", "/stats", "/usage"]),
    ("Indexing", ["/sync", "/rebuild", "/autosync", "/cache", "/backup"]),
    ("Channels", ["/channels", "/include", "/remove-channel", "/wipe-channel", "/block", "/unblock"]),
    ("Questions", ["/limit", "/credit"]),
    ("Server settings", ["/sensitive", "/voice", "/lock"]),
    ("Bot owner", ["/log"]),
    ("Moving around", ["/guild", "/global", "/help"]),
]


def help_text(s: Session | None = None) -> str:
    cmds = _available(s)
    width = max(len(f"{n} {c.usage}".strip()) for n, c in cmds.items()) + 4
    head = ("Global mode: commands across all servers (/guild picks a server for questions and the rest)."
            if s is not None and s.is_global else "Type a question, or a command (type / for the menu).")
    out = [head]
    for title, names in HELP_GROUPS:
        shown = [n for n in names if n in cmds]
        if shown:
            out.append(f"\n{title}")
            out += [f"  {f'{n} {cmds[n].usage}'.strip():<{width}}{cmds[n].help}" for n in shown]
    return "\n".join(out) + "\n\n  quit (or Ctrl+D)"


def run_line(s: Session, line: str) -> None:
    """Run one line: a /command, or a question."""
    cmd, _, rest = line.strip().partition(" ")
    cmd, rest = cmd.lower(), rest.strip()
    if cmd in ("quit", "exit", "q", "/quit", "/exit", "/q"):
        s.done = True
    elif not cmd.startswith("/"):
        if s.is_global:
            print("Questions are about one server: /guild picks one.")
        else:
            _ask(s.guild_id, line.strip())
    elif cmd in _available(s):
        COMMANDS[cmd].run(s, rest)
    elif cmd in COMMANDS:
        print(f"{cmd} needs a server: /guild picks one." if s.is_global
              else f"{cmd} is for global mode: /global first.")
    else:
        near = [n for n in COMMANDS if cmd[1:] in n]
        print(f"unknown command {cmd}" + (f" — did you mean {', '.join(near)}?" if near else " — /help lists them"))


# ─── Prompt ──────────────────────────────────────────────────────────────────
# prompt_toolkit gives line editing, this session's history (kept in memory
# only, never written to disk: lines can be questions about members) and the
# / menu.  Without it, readline gives line editing and Tab completion.

def completions(s: Session, text: str) -> list[tuple[str, int, str]]:
    """(replacement, start position relative to the cursor, description) for
    the text before the cursor.  Only /commands are completed, never questions."""
    if not text.startswith("/"):
        return []
    cmds = _available(s)
    if " " not in text:
        typed = text.lower()
        names = sorted(cmds, key=lambda n: (not n.startswith(typed), n))
        return [(n, -len(text), cmds[n].help) for n in names if typed[1:] in n[1:]]
    name, _, arg = text.partition(" ")
    c = cmds.get(name.lower())
    if c is None:
        return []
    if c.words:
        word = arg.rsplit(" ", 1)[-1]
        return [(w, -len(word), "") for w in c.words(s) if word.lower() in w.lower()]
    return [(a, -len(arg), "") for a in c.args if a.startswith(arg.lower())]


_prompt_session = None


def _make_prompt(s: Session):
    """A prompt function: prompt_toolkit if installed, else input() with readline."""
    global _prompt_session
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.history import InMemoryHistory
    except ImportError:
        try:
            import readline
            matches: list[str] = []

            def complete(text, state):
                if state == 0:
                    line = readline.get_line_buffer()
                    matches[:] = [r for r, _, _ in completions(s, line[:readline.get_endidx()])]
                return matches[state] if state < len(matches) else None
            readline.set_completer(complete)
            readline.set_completer_delims(" ")
            readline.parse_and_bind("tab: complete")
        except ImportError:
            pass
        return input

    class _Completer(Completer):
        def get_completions(self, document, complete_event):
            for text, start, meta in completions(s, document.text_before_cursor):
                yield Completion(text, start_position=start, display_meta=meta)

    # The menu only opens for /commands, and room for it is only made then:
    # prompt_toolkit keeps reserve_space_for_menu blank lines under the prompt
    # whenever completion-while-typing is on, which would hold an empty prompt
    # well above the bottom of the terminal.
    slash = Condition(lambda: _prompt_session.default_buffer.text.startswith("/"))
    _prompt_session = PromptSession(history=InMemoryHistory(), completer=_Completer(),
                                    complete_while_typing=slash, reserve_space_for_menu=8)
    return _prompt_session.prompt


def _input(prompt: str) -> str:
    """Line editing for the other prompts (server picker, y/N); no menu or history."""
    try:
        from prompt_toolkit import prompt as pt_prompt
    except ImportError:
        return input(prompt)
    return pt_prompt(prompt)


def main() -> None:
    ap = argparse.ArgumentParser(description="Ask the history bot questions from the console.")
    ap.add_argument("--db", help="database name (default: DB_NAME from .env)")
    ap.add_argument("--guild", type=int, help="server id (skip the picker)")
    ap.add_argument("--global", dest="global_mode", action="store_true",
                    help="start in global mode: commands across all servers")
    args = ap.parse_args()
    if args.guild or args.global_mode:
        init_pool(dbname=args.db)
        s = Session(None if args.global_mode else args.guild, args.db)
    else:
        picked = _pick_guild(args.db)
        if picked is None:
            return
        s = Session(None if picked == GLOBAL else picked, args.db)
    print("Type / for commands." if s.is_global else "Ask a question, or type / for commands.")
    prompt = _make_prompt(s)
    while not s.done:
        try:
            line = prompt(f"\n[{'global' if s.is_global else _names.get(s.guild_id, s.guild_id)}] ? ")
        except KeyboardInterrupt:          # Ctrl+C: drop the line, keep going
            continue
        except EOFError:                   # Ctrl+D
            print()
            break
        if not line.strip():
            continue
        try:
            run_line(s, line)
        except KeyboardInterrupt:
            print("\n(interrupted)")
        except Exception as e:
            print(f"error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
