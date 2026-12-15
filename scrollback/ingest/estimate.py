"""Quick estimate of how many messages a channel has, without fetching them.

Discord message ids encode their timestamp, so one page of 100 messages at a
point in time shows how busy the channel was then (100 messages per however
long the page spans).  We read a page at each end of the channel and at
`samples` points in between, and add up rate x time.  About 14 API calls per
channel, a few seconds; no message content is kept.  A channel with fewer
than 100 messages is counted exactly.

It's rough: a busy day next to a sample point skews it.  The admin is told
how it was made.
"""
from __future__ import annotations

import discord

# Measured on large backfills: Discord's rate limits allow
# ~3-4k messages a minute fetched; topic boundaries + summaries + embeddings
# + digests index ~2-3k a minute.
FETCH_PER_MIN = (3000, 4000)
INDEX_PER_MIN = (2000, 3000)


async def _page(channel, **kw) -> list:
    return [m async for m in channel.history(limit=100, **kw)]


def _rate(page: list) -> float | None:
    """Messages per second over a page (any order)."""
    if len(page) < 2:
        return None
    times = sorted(m.created_at for m in page)
    span = (times[-1] - times[0]).total_seconds()
    return (len(page) - 1) / max(span, 1.0)


async def estimate_channel(channel, after_id: int | None = None, samples: int = 12) -> dict:
    """{'messages', 'exact', 'first', 'last', 'samples'}: messages in the
    channel (after `after_id`, if given: e.g. a re-added channel's cursor)."""
    after = discord.Object(id=after_id) if after_id else None
    oldest = await _page(channel, after=after, oldest_first=True)
    if len(oldest) < 100:
        times = [m.created_at for m in oldest]
        return {"messages": len(oldest), "exact": True, "first": min(times, default=None),
                "last": max(times, default=None), "samples": 0}
    newest = await _page(channel)                                # newest first
    ids = {m.id for m in oldest} | {m.id for m in newest}
    if len(ids) < 200:                                           # the two pages overlap: under 200 messages
        times = [m.created_at for m in oldest + newest]
        return {"messages": len(ids), "exact": True, "first": min(times), "last": max(times), "samples": 0}

    t0, t1 = oldest[0].created_at, newest[0].created_at
    points = [(t0, _rate(oldest))]
    for i in range(1, samples + 1):
        t = t0 + (t1 - t0) * i / (samples + 1)
        page = [m for m in await _page(channel, before=discord.Object(id=discord.utils.time_snowflake(t)))
                if not after_id or m.id > after_id]
        points.append((t, _rate(page)))
    points.append((t1, _rate(newest)))
    known = [(t, r) for t, r in points if r is not None]
    total = 0.0
    for (ta, ra), (tb, rb) in zip(known, known[1:]):            # trapezoids: rate x time
        total += (ra + rb) / 2 * (tb - ta).total_seconds()
    return {"messages": max(int(total), len(ids)), "exact": False, "first": t0, "last": t1, "samples": samples}


def _minutes(n: int, per_min: tuple[int, int]) -> str:
    lo, hi = n / per_min[1], n / per_min[0]
    if hi < 1:
        return "under a minute"
    if hi < 90:
        return f"about {max(1, round(lo))}–{max(1, round(hi))} minutes"
    return f"about {lo / 60:.1f}–{hi / 60:.1f} hours"


def describe(est: dict, label: str = "") -> str:
    """'#general: about 12,000 messages since Jan 2023 …' for an admin."""
    n = est["messages"]
    head = f"{label}: " if label else ""
    if n == 0:
        return f"{head}no messages to fetch"
    since = f" since {est['first']:%b %Y}" if est.get("first") else ""
    how = ("counted exactly" if est["exact"] else
           f"estimated from {est['samples']} sample points across the channel's history; "
           "a rough guide that can be off by a third or more")
    return (f"{head}{'' if est['exact'] else 'about '}{n:,} messages{since} ({how}). "
            f"Fetching {_minutes(n, FETCH_PER_MIN)}, then indexing {_minutes(n, INDEX_PER_MIN)}.")


def total(estimates: list[dict]) -> dict:
    """Combine channel estimates into one (for 'add all')."""
    firsts = [e["first"] for e in estimates if e.get("first")]
    return {"messages": sum(e["messages"] for e in estimates), "exact": all(e["exact"] for e in estimates),
            "first": min(firsts, default=None), "last": None,
            "samples": max((e["samples"] for e in estimates), default=0)}
