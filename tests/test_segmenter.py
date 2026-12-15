"""Tests for the conversation segmenter.

Pure segmentation tests use synthetic message dicts; the DB tests run
segment_channel against the test database.
"""
from datetime import datetime, timedelta, timezone

import pytest

from scrollback.ingest import segmenter, topic_boundaries
from scrollback.ingest.burst_detector import detect_bursts
from scrollback.ingest.segmenter import segment_channel, segment_messages


@pytest.fixture(autouse=True)
def heuristic_by_default(monkeypatch):
    """The original spec tests exercise the heuristic method; LLM tests opt in."""
    monkeypatch.setattr(segmenter, "SEG_METHOD", "heuristic")

T0 = datetime(2024, 6, 1, 20, 0, tzinfo=timezone.utc)
BOT = 900


def _msgs(spec: list[tuple], start_id: int = 1000) -> list[dict]:
    """spec: (minutes_from_T0, author_id, content[, reply_to_id])"""
    out = []
    for n, (mins, author, content, *reply) in enumerate(spec):
        out.append({
            "id": start_id + n,
            "channel_id": 1,
            "author_id": author,
            "author_is_bot": author == BOT,
            "content": content,
            "created_at": T0 + timedelta(minutes=mins),
            "reply_to_id": reply[0] if reply else None,
        })
    return out


def _segment(msgs, prior=None):
    return segment_messages(msgs, detect_bursts(msgs), prior)


def _ids(draft):
    return [m["id"] for m in draft.messages]


def test_single_channel_continuous_conversation():
    """A run of messages with no gaps and no replies stays in one episode."""
    msgs = _msgs([(i, 1 + i % 3, f"talking about topic number {i} at length") for i in range(10)])
    [d] = _segment(msgs)
    assert len(d.messages) == 10 and d.parent_draft is None


def test_reply_to_old_message_reopens_episode():
    """An explicit reply to a message from a much older episode creates a child episode
    linked via parent_episode_id, not a brand-new unrelated episode."""
    msgs = _msgs([
        (0, 1, "who's bringing the speaker to the beach trip"),
        (1, 2, "i can bring mine"),
        (60 * 30, 3, "completely different thing, anyone seen the new trailer"),  # 30h later
        (60 * 30 + 1, 4, "yeah it looks great"),
        (60 * 30 + 2, 1, "wait did we sort the speaker", 1001),
    ])
    drafts = _segment(msgs)
    assert [_ids(d) for d in drafts] == [[1000, 1001], [1002, 1003], [1004]]
    assert drafts[2].parent_draft == 0


def test_reply_to_message_in_current_episode_continues_it():
    msgs = _msgs([
        (0, 1, "anyone know a good plumber around here"),
        (5, 2, "try the guy on main street", 1000),
    ])
    assert len(_segment(msgs)) == 1


def test_reply_to_previously_segmented_episode_links_by_db_id():
    msgs = _msgs([(0, 1, "replying to something from last month", 555)])
    [d] = _segment(msgs, prior={555: 42})
    assert d.parent_episode_id == 42


def test_sleep_schedule_gap_does_not_split_if_same_participants():
    """An 8-hour gap with the same participant continuing the same topic
    should NOT produce a new episode (this is the key fix over v1)."""
    msgs = _msgs([
        (0, 1, "thinking of switching jobs, thoughts?"),
        (2, 2, "depends what the new place pays"),
        (8 * 60, 1, "ok slept on it, they offered 20% more"),
    ])
    assert len(_segment(msgs)) == 1


def test_heuristic_topic_shift_splits_episode():
    """New participant set + time gap + no reply target = new episode."""
    msgs = _msgs([
        (0, 1, "thinking of switching jobs, thoughts?"),
        (2, 2, "depends what the new place pays"),
        (3 * 60, 3, "has anyone played the new zelda yet"),
    ])
    assert [_ids(d) for d in _segment(msgs)] == [[1000, 1001], [1002]]


def test_new_participant_without_gap_joins_conversation():
    msgs = _msgs([
        (0, 1, "thinking of switching jobs, thoughts?"),
        (2, 2, "depends what the new place pays"),
        (4, 3, "jumping in, always negotiate first"),
    ])
    assert len(_segment(msgs)) == 1


def test_hard_gap_splits_even_with_same_participants():
    msgs = _msgs([(0, 1, "morning all, big day today"), (25 * 60, 1, "morning all, another day")])
    assert len(_segment(msgs)) == 2


def test_oversized_episode_continues_as_linked_child(monkeypatch):
    monkeypatch.setattr("scrollback.ingest.segmenter.SEG_MAX_EPISODE_MESSAGES", 4)
    msgs = _msgs([(i, 1 + i % 2, f"long running discussion point {i}") for i in range(6)])
    drafts = _segment(msgs)
    assert [len(d.messages) for d in drafts] == [4, 2]
    assert drafts[1].parent_draft == 0


def test_burst_messages_collapsed():
    """A bot-game burst detected by burst_detector is stored as one record,
    not segmented into many tiny episodes."""
    msgs = _msgs([
        (0, 1, "so what's everyone doing this weekend"),
        (1, 1, ">fishy"), (1.1, BOT, "Caught 5 fishies!"),
        (2, 2, ">fishy"), (2.1, BOT, "Caught 1 fishy!"),
        (3, 2, "probably just relaxing honestly, you?"),
    ])
    drafts = _segment(msgs)
    convo = [d for d in drafts if d.burst is None]
    bursts = [d for d in drafts if d.burst]
    assert [_ids(d) for d in convo] == [[1000, 1005]]
    assert [_ids(d) for d in bursts] == [[1001, 1002, 1003, 1004]]


# ─── DB-backed ───────────────────────────────────────────────────────────────

GUILD, CHANNEL = 7, 1


def _insert(cur, msgs):
    for m in msgs:
        cur.execute(
            "INSERT INTO messages (id, guild_id, channel_id, author_id, reply_to_id, content, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (m["id"], GUILD, CHANNEL, m["author_id"], m["reply_to_id"], m["content"], m["created_at"]),
        )
    cur.execute(
        "INSERT INTO identities (user_id, guild_id, display_name, is_bot) VALUES "
        "(1, 7, 'Alice', false), (2, 7, 'Bob', false), (3, 7, 'Cara', false), (900, 7, 'GameBot', true) "
        "ON CONFLICT DO NOTHING"
    )


def _partition(cur):
    cur.execute(
        "SELECT array_agg(m.id ORDER BY m.id), e.burst_type FROM messages m "
        "JOIN episodes e ON e.id = m.episode_id WHERE m.channel_id = %s "
        "GROUP BY e.id, e.burst_type ORDER BY min(m.id)",
        (CHANNEL,),
    )
    return cur.fetchall()


SPEC_A = [
    (0, 1, "who's bringing the speaker to the beach trip"),
    (1, 2, "i can bring mine"),
    (2, 1, ">fishy"), (2.1, BOT, "Caught 5 fishies!"),
    (60 * 30, 3, "completely different thing, anyone seen the new trailer"),
]
SPEC_B = [
    (60 * 30 + 1, 2, "yeah it <@1> looks great"),
    (60 * 30 + 2, 1, "wait did we sort the speaker", 1001),
    (60 * 30 + 3, 2, "yes i'm bringing it", 1006),
]


def test_segment_channel_writes_episodes_and_assignments(db_conn):
    cur = db_conn.cursor()
    _insert(cur, _msgs(SPEC_A + SPEC_B))
    result = segment_channel(cur, GUILD, CHANNEL)
    assert result == {"episodes": 3, "bursts": 1}
    assert _partition(cur) == [
        ([1000, 1001], None), ([1002, 1003], "bot_game"), ([1004, 1005], None), ([1006, 1007], None),
    ]
    cur.execute(
        "SELECT c.transcript, p.first_message_id FROM episodes c JOIN episodes p "
        "ON p.id = c.parent_episode_id WHERE c.first_message_id = 1006"
    )
    transcript, parent_first = cur.fetchone()
    assert parent_first == 1000
    assert "Alice[u1] (↪ Bob[u2]: i can bring mine): wait did we sort the speaker" in transcript
    cur.execute("SELECT transcript FROM episodes WHERE first_message_id = 1004")
    assert "Bob[u2]: yeah it @Alice[u1] looks great" in cur.fetchone()[0]


def test_incremental_matches_full_rebuild(db_conn):
    cur = db_conn.cursor()
    msgs = _msgs(SPEC_A + SPEC_B)
    _insert(cur, msgs[:len(SPEC_A)])
    segment_channel(cur, GUILD, CHANNEL)
    _insert(cur, msgs[len(SPEC_A):])
    segment_channel(cur, GUILD, CHANNEL)
    incremental = _partition(cur)

    segment_channel(cur, GUILD, CHANNEL, rebuild=True)
    assert _partition(cur) == incremental

    cur.execute("SELECT count(*) FROM episodes WHERE channel_id = %s", (CHANNEL,))
    assert cur.fetchone()[0] == 4   # no orphaned episodes left behind


def test_no_new_messages_is_a_noop(db_conn):
    cur = db_conn.cursor()
    _insert(cur, _msgs(SPEC_A))
    segment_channel(cur, GUILD, CHANNEL)
    cur.execute("SELECT array_agg(id ORDER BY id) FROM episodes")
    before = cur.fetchone()[0]
    assert segment_channel(cur, GUILD, CHANNEL) == {"episodes": 0, "bursts": 0}
    cur.execute("SELECT array_agg(id ORDER BY id) FROM episodes")
    assert cur.fetchone()[0] == before



# ─── LLM topic method ────────────────────────────────────────────────────────

def test_topics_split_at_starts_and_merge_tiny_fragments():
    msgs = _msgs([
        (0, 1, "who's watching the game tonight"), (1, 2, "me, at the bar"),
        (2, 3, "lol"),                                    # marked as a start, but a 1-line tangent
        (3, 1, "which bar?"),
        (60, 2, "totally different: my cat learned to open doors"), (61, 3, "no way"), (62, 1, "video?"),
    ])
    drafts = segment_messages(msgs, [], topic_starts={1002, 1004})
    # "lol" (1002) starts a fragment <3 msgs within 10 min of the previous topic -> merged
    assert [_ids(d) for d in drafts] == [[1000, 1001, 1002, 1003], [1004, 1005, 1006]]


def test_recent_reply_is_context_but_old_reply_links_episodes():
    msgs = _msgs([
        (0, 1, "who has the speaker for the beach trip"), (1, 2, "i do"), (2, 3, "nice"),
        (600, 4, "totally new topic about phones"), (601, 1, "iphone or android"), (602, 2, "android"),
        (603, 3, "yes i'm still bringing it", 1001),            # reply 10h later -> link
        (604, 1, "android gang", 1005),                         # reply 2 min later -> just context
    ])
    drafts = segment_messages(msgs, [], topic_starts={1003})
    assert [_ids(d) for d in drafts] == [[1000, 1001, 1002], [1003, 1004, 1005, 1006, 1007]]
    assert drafts[1].parent_draft == 0


def test_trigger_only_messages_rolled_up_per_day():
    msgs = _msgs([
        (0, 1, "hi"), (1, 2, "anyone up for food later"), (2, 3, "Hello there"),
        (3, 2, "thinking tacos honestly"), (24 * 60 + 5, 1, "stfu"),
    ])
    drafts = segment_messages(msgs, [], topic_starts=set(), triggers=frozenset({"hi", "hello there", "stfu"}))
    convo = [d for d in drafts if d.burst is None]
    rolls = [d for d in drafts if d.burst]
    assert [_ids(d) for d in convo] == [[1001, 1003]]
    assert [_ids(d) for d in rolls] == [[1000, 1002], [1004]]
    assert {d.burst.burst_type for d in rolls} == {"greetings_games"}


def test_segment_channel_llm_method_caches_windows(db_conn, monkeypatch):
    monkeypatch.setattr(segmenter, "SEG_METHOD", "llm")
    asked = []
    def fake_ask(text, a, b):
        asked.append(text)
        nums = [int(line.split("|")[0]) for line in text.splitlines() if "completely different" in line]
        return [n for n in nums if a <= n < b]
    monkeypatch.setattr(topic_boundaries, "_ask", fake_ask)

    cur = db_conn.cursor()
    _insert(cur, _msgs(SPEC_A + SPEC_B))
    segment_channel(cur, GUILD, CHANNEL)
    assert len(asked) == 1
    partition = _partition(cur)
    assert ([1004, 1005, 1006, 1007], None) in partition    # topic start at 1004; 1006's old reply links back

    segment_channel(cur, GUILD, CHANNEL, rebuild=True)
    assert len(asked) == 1                      # unchanged window: served from cache
    assert _partition(cur) == partition


def test_failed_window_falls_back_to_gap_heuristic(db_conn, monkeypatch):
    monkeypatch.setattr(segmenter, "SEG_METHOD", "llm")
    def broken(text, a, b):
        raise RuntimeError("bedrock down")
    monkeypatch.setattr(topic_boundaries, "_ask", broken)
    cur = db_conn.cursor()
    _insert(cur, _msgs(SPEC_A + SPEC_B))
    assert segment_channel(cur, GUILD, CHANNEL)["episodes"] >= 2   # 30h gap still splits



# ─── Identity in transcripts ─────────────────────────────────────────────────

def test_names_follow_the_person_and_borrowed_names_keep_the_borrowers_tag(db_conn):
    from datetime import datetime, timezone
    from scrollback.identity import record_name

    cur = db_conn.cursor()
    _insert(cur, _msgs([
        (0, 1, "morning all"),                                  # Alice, before any rename
        (60 * 30, 2, "im the real alice now lol"),              # Bob after borrowing Alice's name
        (60 * 30 + 1, 1, "stop stealing my name bob"),
        (60 * 60, 1, "ok renamed to Queen Alice"),
    ]))
    d = lambda h: T0 + timedelta(minutes=h)
    record_name(cur, GUILD, 1, "display", "Alice", d(-10), "event")
    record_name(cur, GUILD, 2, "display", "Bob", d(-10), "event")
    record_name(cur, GUILD, 2, "display", "Alice", d(60 * 29), "event")       # Bob borrows "Alice"
    record_name(cur, GUILD, 1, "display", "Queen Alice", d(60 * 59), "event")  # Alice renames
    segment_channel(cur, GUILD, CHANNEL)

    cur.execute("SELECT string_agg(transcript, E'\\n' ORDER BY started_at) FROM episodes")
    text = cur.fetchone()[0]
    assert "Alice[u1]: morning all" in text
    assert "Alice[u2]: im the real alice now lol" in text        # same name, different person
    assert "Alice[u1]: stop stealing my name bob" in text
    assert "Queen Alice[u1]: ok renamed to Queen Alice" in text  # renamed, same tag


def test_rerender_applies_new_name_knowledge(db_conn):
    from scrollback.identity import record_name
    cur = db_conn.cursor()
    _insert(cur, _msgs([(0, 1, "hello"), (1, 2, "hi there friend")]))
    segment_channel(cur, GUILD, CHANNEL)
    cur.execute("UPDATE episodes SET summary = 'old summary'")

    record_name(cur, GUILD, 1, "display", "Old Alice", T0 - timedelta(days=1), "event")
    assert segmenter.rerender_channel(cur, GUILD, CHANNEL) == 1
    cur.execute("SELECT transcript, summary FROM episodes")
    transcript, summary = cur.fetchone()
    assert "Old Alice[u1]: hello" in transcript and summary is None   # summary will be redone
    assert segmenter.rerender_channel(cur, GUILD, CHANNEL) == 0



def test_backfill_segments_only_older_history_and_keeps_existing_episodes(db_conn):
    cur = db_conn.cursor()
    newer = _msgs([(60 * 48 + i, 1 + i % 2, f"newer chat line {i}") for i in range(4)], start_id=2000)
    _insert(cur, newer)
    segment_channel(cur, GUILD, CHANNEL)
    cur.execute("SELECT id, transcript FROM episodes ORDER BY id")
    before = cur.fetchall()

    older = _msgs([(i, 1 + i % 2, f"older chat line {i}") for i in range(3)], start_id=1000)
    _insert(cur, older)
    assert segment_channel(cur, GUILD, CHANNEL, backfill=True) == {"episodes": 1, "bursts": 0}

    cur.execute("SELECT id, transcript FROM episodes WHERE first_message_id >= 2000 ORDER BY id")
    assert cur.fetchall() == before                               # existing episodes untouched
    assert _partition(cur)[0] == ([1000, 1001, 1002], None)
    assert segment_channel(cur, GUILD, CHANNEL, backfill=True) == {"episodes": 0, "bursts": 0}



def test_link_reopened_links_replies_into_backfilled_history(db_conn):
    cur = db_conn.cursor()
    newer = _msgs([(60 * 48, 1, "hey remember the speaker thing", 1001), (60 * 48 + 1, 2, "yes")], start_id=2000)
    _insert(cur, newer)
    segment_channel(cur, GUILD, CHANNEL)                     # reply target not stored yet
    _insert(cur, _msgs([(0, 2, "who has the speaker"), (1, 1, "i do")], start_id=1000))
    segment_channel(cur, GUILD, CHANNEL, backfill=True)

    assert segmenter.link_reopened(cur, GUILD, CHANNEL) == 1
    cur.execute("SELECT c.first_message_id, p.first_message_id FROM episodes c "
                "JOIN episodes p ON p.id = c.parent_episode_id")
    assert cur.fetchall() == [(2000, 1000)]
    assert segmenter.link_reopened(cur, GUILD, CHANNEL) == 0   # idempotent


def test_topic_starts_parse_loose_tool_output():
    from scrollback.ingest.topic_boundaries import _parse_starts
    assert _parse_starts([{"line": 3, "topic": "x"}, {"line": 7}]) == [3, 7]
    assert _parse_starts('[{"line": 3, "topic": "x"}]') == [3]          # array sent as a JSON string
    assert _parse_starts(["3", 7, "nope", {"topic": "no line"}]) == [3, 7]
    assert _parse_starts("not json") is None and _parse_starts(None) is None
