"""Servers stay apart: a message reference (forward, crosspost) to another
channel or server is never followed into that server's data."""
from datetime import datetime, timedelta, timezone

from scrollback.db import get_conn
from scrollback.ingest import segmenter
from scrollback.query.counts import count_mentions

A, B, CH_A, CH_B = 1, 2, 10, 20
T = datetime(2024, 3, 1, 12, 0, tzinfo=timezone.utc)


def _seed():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, tag) VALUES "
                    "(7, %s, 'alex', 'alex', 'u1'), (8, %s, 'secretbob', 'secretbob', 'u1')", (A, B))
        # server B: a private conversation, already indexed
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                    "VALUES (900, %s, %s, 8, 'happy birthday from server B secret plans', %s)", (B, CH_B, T))
        cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, started_at, "
                    "ended_at, message_count, participant_ids, transcript, summary, search_tsv) VALUES "
                    "(90, %s, %s, 900, 900, %s, %s, 1, '{8}', 'b', 'SERVER B SUMMARY', to_tsvector('b'))",
                    (B, CH_B, T, T))
        cur.execute("UPDATE messages SET episode_id = 90 WHERE id = 900")
        # server A: an old conversation, then a message that references B's message (as stored before the
        # fetcher fix, or by any other route) and a forward of something, a day later
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) VALUES "
                    "(100, %s, %s, 7, 'earlier chat in A', %s)", (A, CH_A, T - timedelta(days=2)))
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, reply_to_id, content, created_at) "
                    "VALUES (101, %s, %s, 7, 900, 'happy birthday indeed', %s)", (A, CH_A, T + timedelta(days=1)))
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at, forwarded) "
                    "VALUES (102, %s, %s, 7, 'happy birthday forwarded text', %s, TRUE)", (A, CH_A, T + timedelta(days=1)))


def test_a_reference_into_another_server_is_never_followed(pool_db, monkeypatch):
    _seed()
    monkeypatch.setattr(segmenter, "SEG_METHOD", "heuristic", raising=False)
    with get_conn() as conn:
        cur = conn.cursor()
        assert segmenter._load_reply_targets(cur, [900], CH_A) == {}       # not loaded from B
        segmenter.segment_channel(cur, A, CH_A)
        segmenter.link_reopened(cur, A, CH_A)
        cur.execute("SELECT transcript, parent_episode_id FROM episodes WHERE guild_id = %s", (A,))
        rows = cur.fetchall()
    text = "\n".join(t for t, _ in rows)
    assert rows and "secret plans" not in text and "secretbob" not in text
    assert all(parent is None or parent != 90 for _, parent in rows)       # no link to B's conversation
    assert "[forwarded] happy birthday forwarded text" in text             # the copy A's members saw is kept

    targets = count_mentions(A, ["happy birthday"], group_by="target")
    assert "secretbob" not in str(targets)                                 # B's member isn't a target in A
    assert count_mentions(A, ["happy birthday"])["messages"] == 1          # a forward isn't alex saying it
