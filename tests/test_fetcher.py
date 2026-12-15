"""Tests for the message normalisation helpers in fetcher.py.

These tests do not require a running Discord connection — they test the
_normalize_message / _normalize_author functions with synthetic objects,
and the DB write helpers against the test database.
"""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import discord
import pytest

from scrollback.ingest.fetcher import (
    _normalize_message,
    _normalize_author,
    _insert_message_batch,
    _upsert_identity,
)


def _make_msg(
    id=123456789,
    guild_id=999,
    channel_id=111,
    author_id=222,
    content="hello world",
    reply_to_id=None,
    reactions=None,
    attachments=None,
    pinned=False,
):
    """Build a minimal discord.Message-like mock."""
    msg = MagicMock()
    msg.id           = id
    msg.channel.id   = channel_id
    msg.author.id    = author_id
    msg.author.bot   = False
    msg.author.__str__ = lambda self: "testuser"
    msg.author.display_name = "TestUser"
    msg.content      = content
    msg.created_at   = datetime(2024, 1, 15, 10, 30, tzinfo=timezone.utc)
    msg.edited_at    = None
    msg.pinned       = pinned
    msg.type         = MagicMock()
    msg.type.name    = "default"
    msg.thread       = None
    msg.mentions     = []
    msg.attachments  = attachments or []
    msg.embeds       = []
    msg.stickers     = []
    msg.reactions    = reactions or []

    msg.message_snapshots = []
    if reply_to_id:
        msg.reference             = MagicMock()
        msg.reference.message_id  = reply_to_id
        msg.reference.channel_id  = channel_id
        msg.reference.type        = discord.MessageReferenceType.reply
    else:
        msg.reference = None

    return msg


class TestNormalizeMessage:
    def test_basic_fields(self):
        msg = _make_msg(id=100, channel_id=200, author_id=300, content="hi")
        row = _normalize_message(msg, guild_id=999)

        assert row["id"]         == 100
        assert row["channel_id"] == 200
        assert row["author_id"]  == 300
        assert row["content"]    == "hi"
        assert row["guild_id"]   == 999

    def test_reply_to_captured(self):
        msg = _make_msg(reply_to_id=555)
        row = _normalize_message(msg, guild_id=999)
        assert row["reply_to_id"] == 555

    def test_a_reference_to_another_channel_is_not_kept(self):
        msg = _make_msg(reply_to_id=555)
        msg.reference.channel_id = 4242                 # e.g. a crosspost from another server
        assert _normalize_message(msg, guild_id=999)["reply_to_id"] is None

    def test_a_forward_is_stored_as_the_copy_members_saw(self):
        msg = _make_msg(content="", reply_to_id=555)
        msg.reference.type = discord.MessageReferenceType.forward
        msg.reference.channel_id = 4242                 # the original is elsewhere, maybe another server
        att = MagicMock(id=1, filename="clip.mp4", url="u", content_type="video/mp4", size=9)
        msg.message_snapshots = [MagicMock(content="look at this", attachments=[att], embeds=[], stickers=[])]
        row = _normalize_message(msg, guild_id=999)
        assert row["reply_to_id"] is None and row["forwarded"] is True
        assert row["content"] == "look at this" and row["attachments"][0]["filename"] == "clip.mp4"

    def test_no_reply(self):
        msg = _make_msg()
        row = _normalize_message(msg, guild_id=999)
        assert row["reply_to_id"] is None

    def test_reactions_captured(self):
        reaction = MagicMock()
        reaction.emoji.__str__ = lambda self: "👍"
        reaction.count = 3
        msg = _make_msg(reactions=[reaction])
        row = _normalize_message(msg, guild_id=999)
        assert row["reactions"] == [{"emoji": "👍", "count": 3}]

    def test_empty_reactions(self):
        msg = _make_msg(reactions=[])
        row = _normalize_message(msg, guild_id=999)
        assert row["reactions"] == []


class TestNormalizeAuthor:
    def test_basic(self):
        msg = _make_msg(author_id=777)
        result = _normalize_author(msg, guild_id=999)
        assert result["user_id"]  == 777
        assert result["guild_id"] == 999
        assert result["is_bot"]   is False


class TestDBWrites:
    def test_insert_message_batch(self, db_conn):
        msg = _make_msg(id=1001)
        row = _normalize_message(msg, guild_id=999)
        cur = db_conn.cursor()
        _insert_message_batch(cur, [row])
        cur.execute("SELECT id FROM messages WHERE id = 1001")
        assert cur.fetchone() is not None

    def test_upsert_identity_new(self, db_conn):
        msg = _make_msg(author_id=5001)
        author = _normalize_author(msg, guild_id=999)
        cur = db_conn.cursor()
        _upsert_identity(cur, author)
        cur.execute("SELECT user_id FROM identities WHERE user_id = 5001 AND guild_id = 999")
        assert cur.fetchone() is not None

    def test_upsert_identity_name_change_recorded(self, db_conn):
        msg1 = _make_msg(author_id=5002)
        author1 = _normalize_author(msg1, guild_id=999)
        author1["display_name"] = "OldName"

        msg2 = _make_msg(author_id=5002)
        author2 = _normalize_author(msg2, guild_id=999)
        author2["display_name"] = "NewName"

        cur = db_conn.cursor()
        _upsert_identity(cur, author1)
        _upsert_identity(cur, author2)

        cur.execute(
            "SELECT display_name, name_history FROM identities "
            "WHERE user_id = 5002 AND guild_id = 999"
        )
        row = cur.fetchone()
        assert row[0] == "NewName"
        history = row[1]
        names = [entry["name"] for entry in history]
        assert "OldName" in names
        assert "NewName" in names


class _FakeChannel:
    """history() over a fixed list of message ids; can fail with a 503 once."""

    def __init__(self, ids, fail_after=None, always_fail=False):
        self.id, self.name, self.ids, self.fail_after, self.calls = 111, "general", ids, fail_after, []
        self.always_fail = always_fail

    def history(self, limit, after, oldest_first, before=None):
        after_id = after.id if after else 0
        self.calls.append(after_id)
        ids = [i for i in self.ids if i > after_id and (before is None or i < before.id)]
        fail = self.fail_after
        self.fail_after = 0 if self.always_fail else None    # always_fail: down from now on

        async def gen():
            import discord
            for n, i in enumerate(ids):
                if fail is not None and n == fail:
                    raise discord.DiscordServerError(MagicMock(status=503, reason="Service Unavailable"), "down")
                yield _make_msg(id=i, channel_id=111, guild_id=999)
        return gen()


def test_backfill_resumes_after_crash_and_retries_5xx(pool_db, monkeypatch):
    import asyncio
    import discord
    from scrollback.db import get_conn
    from scrollback.ingest import fetcher

    monkeypatch.setattr(fetcher, "INGEST_BATCH_SIZE", 3)
    monkeypatch.setattr(fetcher, "INGEST_SLEEP_SEC", 0)
    monkeypatch.setattr(fetcher, "profile_batch", lambda *a: None)
    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    base = discord.utils.time_snowflake(datetime(2024, 1, 15, tzinfo=timezone.utc))
    old = [base + k for k in range(10)]          # history to backfill
    segmented_start = base + 100                  # the indexed history begins here
    with get_conn() as conn:
        cur = conn.cursor()
        fetcher._insert_message_batch(cur, [fetcher._normalize_message(_make_msg(id=segmented_start), 999)])
        cur.execute("INSERT INTO episodes (guild_id, channel_id, first_message_id, last_message_id, started_at, "
                    "ended_at, message_count, participant_ids, transcript) "
                    "VALUES (999, 111, %s, %s, now(), now(), 1, '{}', 'x')", (segmented_start, segmented_start))
        # an earlier, interrupted backfill stored the first 4 old messages
        fetcher._insert_message_batch(cur, [fetcher._normalize_message(_make_msg(id=i), 999) for i in old[:4]])

    ch = _FakeChannel(old + [segmented_start], fail_after=4)
    n = asyncio.run(fetcher.backfill_channel(ch, 999, since, retry_wait_sec=0))

    assert ch.calls[0] == old[3]                  # resumed after the newest stored old message
    assert ch.calls[1] == old[6]                  # after the 503, resumed after the last flushed batch
    assert n == 6
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT array_agg(id ORDER BY id) FROM messages WHERE guild_id = 999")
        assert cur.fetchone()[0] == old + [segmented_start]


def test_sync_retries_discord_outage_and_reports_a_channel_it_cannot_finish(pool_db, monkeypatch):
    import asyncio
    from scrollback.db import get_conn
    from scrollback.ingest import fetcher

    monkeypatch.setattr(fetcher, "INGEST_BATCH_SIZE", 3)
    monkeypatch.setattr(fetcher, "INGEST_SLEEP_SEC", 0)
    monkeypatch.setattr(fetcher, "profile_batch", lambda *a: None)
    ids = list(range(1000, 1010))

    ch = _FakeChannel(ids, fail_after=4)                     # one 503 mid-way: retried
    assert asyncio.run(fetcher.fetch_channel(ch, 999, retry_wait_sec=0)) == (10, None)
    assert ch.calls == [0, 1002]                             # resumed after the last stored batch

    with get_conn() as conn:
        conn.cursor().execute("TRUNCATE messages, ingest_cursors CASCADE")
    ch = _FakeChannel(ids, fail_after=4, always_fail=True)   # Discord stays down
    n, problem = asyncio.run(fetcher.fetch_channel(ch, 999, retries=2, retry_wait_sec=0))
    assert problem == "#general: Discord kept failing (503)"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT last_message_id FROM ingest_cursors WHERE channel_id = 111")
        assert cur.fetchone()[0] == 1002                     # the next sync resumes from here
        cur.execute("SELECT count(*) FROM messages")
        assert cur.fetchone()[0] == n == 3
