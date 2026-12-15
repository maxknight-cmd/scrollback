"""Tests for the bot-game burst detector.

All synthetic data; thresholds are the provisional config defaults.
"""
from datetime import datetime, timedelta, timezone

from scrollback.ingest.burst_detector import detect_bursts

T0 = datetime(2024, 6, 1, 20, 0, tzinfo=timezone.utc)
BOT = 900
TRIGGERS = frozenset({"hi", "hello there", "stfu"})


def _msgs(spec: list[tuple]) -> list[dict]:
    """spec: (seconds_from_T0, author_id, content[, is_bot])"""
    out = []
    for n, (sec, author, content, *bot) in enumerate(spec):
        out.append({
            "id": 1000 + n,
            "channel_id": 1,
            "author_id": author,
            "author_is_bot": bool(bot and bot[0]) or author == BOT,
            "content": content,
            "created_at": T0 + timedelta(seconds=sec),
        })
    return out


def test_bot_game_detected():
    """High-rate, low-diversity, multi-author burst with bot interleaved = bot_game."""
    msgs = _msgs([
        (0, 1, "hi"), (5, 2, "hi"), (8, BOT, "hello!"), (20, 3, "hello there"),
        (25, 1, "hi"), (30, BOT, "go away"), (45, 2, "stfu"),
    ])
    bursts = detect_bursts(msgs, TRIGGERS)
    assert len(bursts) == 1
    assert bursts[0].burst_type == "bot_game"
    assert bursts[0].message_ids == [m["id"] for m in msgs]


def test_normal_conversation_not_flagged():
    """A normal conversation with varied content is not flagged as a burst."""
    msgs = _msgs([
        (0, 1, "did anyone watch the match last night?"),
        (30, 2, "yeah"), (40, 2, "absolute robbery in the second half"),
        (90, 3, "lol"), (100, 1, "the ref was asleep the whole game honestly"),
    ])
    assert detect_bursts(msgs, TRIGGERS) == []


def test_reaction_spike_not_flagged_as_burst():
    """A real notable moment (varied text, many people, fast) is not collapsed."""
    msgs = _msgs([
        (0, 1, "WHAT"), (2, 2, "no way"), (3, 3, "he actually did it"),
        (4, 4, "LMAOOO"), (6, 5, "screenshot this"), (7, 2, "legend"),
        (9, 6, "i'm crying"), (11, 3, "framing this"),
    ])
    assert detect_bursts(msgs, TRIGGERS) == []


def test_burst_record_contains_provenance():
    """A collapsed burst record has participant IDs, trigger phrases, and sample message IDs."""
    spec = [(i * 10, 1 + i % 3, "hi") if i % 2 == 0 else (i * 10, BOT, "hey") for i in range(20)]
    msgs = _msgs(spec)
    [b] = detect_bursts(msgs, TRIGGERS)
    assert b.participant_ids == [1, 2, 3, BOT]
    assert b.bot_ids == [BOT]
    assert b.trigger_phrases[0] == "hi"
    assert b.message_count == 20
    assert set(b.sample_msg_ids) <= set(b.message_ids)
    assert b.sample_msg_ids[0] == b.start_msg_id and b.sample_msg_ids[-1] == b.end_msg_id
    assert len(b.sample_msg_ids) <= 5


def test_command_pairs_hours_apart_merge_into_one_burst():
    """Bot-command sessions with nothing between them collapse into one record."""
    msgs = _msgs([
        (0, 1, ">fishy"), (2, BOT, "Caught 5 fishies!"),
        (7200, 1, ">fishy"), (7202, BOT, "Caught 2 fishies!"),
        (14400, 1, ">fishy"), (14402, BOT, "Caught 9 fishies!"),
    ])
    [b] = detect_bursts(msgs)
    assert b.burst_type == "bot_game" and b.message_count == 6


def test_real_conversation_between_bursts_splits_them():
    msgs = _msgs([
        (0, 1, ">fishy"), (2, BOT, "Caught 5 fishies!"),
        (600, 1, "anyway, are we still on for dinner on saturday night?"),
        (1200, 1, ">fishy"), (1202, BOT, "Caught 2 fishies!"),
    ])
    bursts = detect_bursts(msgs)
    assert [b.message_count for b in bursts] == [2, 2]


def test_bot_only_reminder_absorbed_into_adjacent_game():
    msgs = _msgs([
        (0, 1, ">fishy"), (2, BOT, "Caught 5 fishies!"),
        (3600, BOT, "Good news! You can fish right now!"),
        (3700, 1, ">fishy"), (3702, BOT, "Caught 2 fishies!"),
    ])
    [b] = detect_bursts(msgs)
    assert b.message_count == 5


def test_bot_only_posts_alone_not_flagged():
    """Feed / announcement bot output stays as content."""
    msgs = _msgs([(0, BOT, "New video uploaded"), (60, BOT, "Stream starting soon")])
    assert detect_bursts(msgs) == []


def test_casual_reply_next_to_bot_not_flagged():
    """A short varied human message beside a level-up bot isn't a game."""
    msgs = _msgs([(0, 1, "lol"), (1, BOT, "GG @user, you reached level 5!"), (30, 2, "nice")])
    assert detect_bursts(msgs) == []


def test_human_only_spam_detected():
    msgs = _msgs([(i * 3, 1 + i % 4, "F") for i in range(8)])
    [b] = detect_bursts(msgs)
    assert b.burst_type == "spam"


def test_short_chat_between_commands_stays_conversation():
    """'lol' in the middle of a fishing run isn't swallowed by the burst."""
    msgs = _msgs([
        (0, 1, ">fishy"), (2, BOT, "Caught 5 fishies!"),
        (20, 2, "lol nice"), (40, 1, ">fishy"), (42, BOT, "Caught 1 fishy!"),
    ])
    [b] = detect_bursts(msgs)
    assert b.message_ids == [1000, 1001, 1003, 1004]
