"""Opt-in channels: include, remove (hidden at once, auto-wiped later), wipe,
never list; fetching and answering only use included channels."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from scrollback import config
from scrollback.db import get_conn
from scrollback.guild_data import (channel_states, expire_removed_channels, include_channel, never_channel,
                                      remove_channel, unnever_channel, wipe_channel)

G, KEEP, GONE = 5, 51, 52


def _seed():
    with get_conn() as conn:
        cur = conn.cursor()
        for ch in (KEEP, GONE):
            include_channel(cur, G, ch)
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                        "VALUES (%s, %s, %s, 1, 'coffee everyday', '2024-01-02')", (ch * 10, G, ch))
            cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, started_at, "
                        "ended_at, message_count, participant_ids, transcript, summary, search_tsv) VALUES "
                        "(%s, %s, %s, %s, %s, '2024-01-02', '2024-01-02', 1, '{1}', 'coffee everyday', 's', "
                        "to_tsvector('english', 'coffee everyday'))", (ch, G, ch, ch * 10, ch * 10))
            cur.execute("UPDATE messages SET episode_id = %s WHERE id = %s", (ch, ch * 10))
            cur.execute("INSERT INTO digests (guild_id, channel_id, period, period_start, period_end, episode_count, "
                        "digest, input_hash, model_id) VALUES (%s, %s, 'week', '2024-01-01', '2024-01-08', 1, "
                        "'- coffee (ep %s)', 'h', 'm')", (G, ch, ch))
            cur.execute("INSERT INTO ingest_cursors VALUES (%s, %s, %s, now())", (G, ch, ch * 10))


def _state(ch):
    with get_conn() as conn:
        return channel_states(conn.cursor(), G).get(ch, {}).get("state")


def test_include_remove_restore_wipe(pool_db):
    _seed()
    with get_conn() as conn:
        cur = conn.cursor()
        assert include_channel(cur, G, KEEP) == "already included"
        when = remove_channel(cur, G, GONE)
    from datetime import datetime, timezone
    days_left = (when - datetime.now(timezone.utc)) / timedelta(days=1)
    assert config.CHANNEL_REMOVED_WIPE_DAYS - 0.01 < days_left <= config.CHANNEL_REMOVED_WIPE_DAYS
    assert _state(GONE) == "removed"
    with get_conn() as conn:
        assert include_channel(conn.cursor(), G, GONE) == "restored"    # undo keeps everything
    assert _state(GONE) == "included"
    with get_conn() as conn:
        cur = conn.cursor()
        remove_channel(cur, G, GONE)
        n = wipe_channel(cur, G, GONE)
    assert (n["messages"], n["episodes"], n["digests"], n["ingest_cursors"], n["included_channels"]) == (1, 1, 1, 1, 1)
    assert _state(GONE) is None and _state(KEEP) == "included"


def test_removed_channels_auto_wipe_after_the_grace_period(pool_db):
    _seed()
    with get_conn() as conn:
        cur = conn.cursor()
        remove_channel(cur, G, GONE)
        assert expire_removed_channels(cur) == []                     # still within the grace period
        cur.execute("UPDATE included_channels SET removed_at = now() - %s WHERE channel_id = %s",
                    (timedelta(days=config.CHANNEL_REMOVED_WIPE_DAYS, hours=1), GONE))
        assert expire_removed_channels(cur) == [(G, GONE)]
    assert _state(GONE) is None and _state(KEEP) == "included"


def test_never_list_wins_and_removes_included_channels(pool_db):
    _seed()
    with get_conn() as conn:
        cur = conn.cursor()
        assert never_channel(cur, G, GONE) is not None                # was included: now removed too
        with pytest.raises(ValueError):
            include_channel(cur, G, GONE)
        assert unnever_channel(cur, G, GONE)
    assert _state(GONE) == "removed"


def test_answers_ignore_removed_and_never_channels(pool_db, monkeypatch):
    from scrollback import bedrock
    from scrollback.ingest.digests import get_digests
    from scrollback.query import retrieval
    from scrollback.query.counts import count_mentions
    monkeypatch.setattr(bedrock, "embed", lambda t: [0.0] * 1024)
    monkeypatch.setattr(bedrock, "rerank", lambda q, docs, top_n: [])
    _seed()
    both = {r["id"] for r in retrieval.retrieve(G, "coffee", order="oldest")}
    assert both == {KEEP, GONE} and count_mentions(G, ["coffee everyday"])["messages"] == 2
    with get_conn() as conn:
        remove_channel(conn.cursor(), G, GONE)
    assert {r["id"] for r in retrieval.retrieve(G, "coffee", order="oldest")} == {KEEP}
    assert retrieval.read_episode(G, GONE) is None and retrieval.read_episode(G, KEEP)
    assert [d["channel_id"] for d in get_digests(G, "week", None, None)] == [KEEP]
    assert count_mentions(G, ["coffee everyday"])["messages"] == 1
    with get_conn() as conn:
        cur = conn.cursor()
        include_channel(cur, G, GONE)
        never_channel(cur, G, KEEP)                                   # never list hides at once too
    assert {r["id"] for r in retrieval.retrieve(G, "coffee", order="oldest")} == {GONE}


def test_sync_fetches_only_included_channels(pool_db, monkeypatch):
    from scrollback.ingest import fetcher
    _seed()
    with get_conn() as conn:
        cur = conn.cursor()
        remove_channel(cur, G, GONE)
        cur.execute("INSERT INTO blocked_channels (guild_id, channel_id) VALUES (%s, 53)", (G,))
    fetched = []

    async def fake_fetch(channel, guild_id):
        fetched.append(channel.id)
        return 0, None

    monkeypatch.setattr(fetcher, "fetch_channel", fake_fetch)
    monkeypatch.setattr(fetcher, "save_names", lambda cur, guild: None)
    chans = [SimpleNamespace(id=i, name=f"c{i}") for i in (KEEP, GONE, 53, 54)]   # 54: never added
    asyncio.run(fetcher.fetch_guild(SimpleNamespace(id=G, text_channels=chans)))
    assert fetched == [KEEP]
