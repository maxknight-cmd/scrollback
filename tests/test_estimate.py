"""Channel size estimates from sampled pages."""
import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from scrollback.ingest.estimate import describe, estimate_channel

T0 = datetime(2023, 1, 1, tzinfo=timezone.utc)


class FakeChannel:
    """history() over synthetic messages, with discord.py's ordering rules."""

    def __init__(self, times):
        self.msgs = [SimpleNamespace(id=discord.utils.time_snowflake(t) + k, created_at=t)
                     for k, t in enumerate(sorted(times))]
        self.calls = 0

    def history(self, limit, before=None, after=None, oldest_first=None):
        self.calls += 1
        ms = [m for m in self.msgs if (before is None or m.id < before.id) and (after is None or m.id > after.id)]
        first = oldest_first if oldest_first is not None else after is not None
        page = ms[:limit] if first else ms[::-1][:limit]

        async def gen():
            for m in page:
                yield m
        return gen()


def _run(ch, **kw):
    return asyncio.run(estimate_channel(ch, **kw))


def test_small_channel_is_counted_exactly():
    ch = FakeChannel([T0 + timedelta(hours=h) for h in range(60)])
    est = _run(ch)
    assert (est["messages"], est["exact"]) == (60, True) and ch.calls == 1
    assert "60 messages since Jan 2023 (counted exactly)" in describe(est, "#x")


def test_steady_and_bursty_channels_are_roughly_right():
    rnd = random.Random(1)
    steady = [T0 + timedelta(seconds=rnd.uniform(0, 365 * 86400)) for _ in range(40_000)]
    est = _run(FakeChannel(steady))
    assert not est["exact"] and 0.85 < est["messages"] / 40_000 < 1.15

    quiet = [T0 + timedelta(seconds=rnd.uniform(0, 180 * 86400)) for _ in range(5_000)]
    busy = [T0 + timedelta(days=180, seconds=rnd.uniform(0, 185 * 86400)) for _ in range(45_000)]
    ch = FakeChannel(quiet + busy)
    est = _run(ch)
    assert 0.75 < est["messages"] / 50_000 < 1.25 and ch.calls == 14      # 2 ends + 12 samples


def test_after_a_cursor_only_counts_newer_messages():
    rnd = random.Random(2)
    times = sorted(T0 + timedelta(seconds=rnd.uniform(0, 365 * 86400)) for _ in range(20_000))
    ch = FakeChannel(times)
    cursor = ch.msgs[15_000].id
    est = _run(ch, after_id=cursor)
    assert 0.75 < est["messages"] / 4_999 < 1.25
    assert "Fetching about" in describe(est) and "rough guide" in describe(est)
