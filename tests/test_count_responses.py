"""count_messages whole=True (the message is just the phrase) and responder
(how a member or bot answered each match)."""
from datetime import datetime, timedelta, timezone

from scrollback.db import get_conn
from scrollback.query import synthesis
from scrollback.query.counts import count_mentions, whole_pattern

G, GEN, OTHER = 4, 41, 42
PAT, LEE, GAMEBOT = 1, 2, 9
T = datetime(2024, 3, 1, 12, 0, tzinfo=timezone.utc)


def _seed():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, is_bot, tag) VALUES "
                    "(1, %(g)s, 'pat', 'pat', FALSE, 'u1'), (2, %(g)s, 'lee', 'lee', FALSE, 'u2'), "
                    "(9, %(g)s, 'gamebot', 'Game Bot', TRUE, 'u9')", {"g": G})
        cur.execute("INSERT INTO channels VALUES (%s, %s, 'general', now()), (%s, %s, 'memes', now())",
                    (GEN, G, OTHER, G))
        mid = [1000]

        def say(author, text, at, channel=GEN):
            mid[0] += 1
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", (mid[0], G, channel, author, text, at))
            return mid[0]

        say(PAT, "hi", T - timedelta(days=60))                              # before the bot was here
        say(GAMEBOT, "welcome", T - timedelta(days=30))                         # the bot's first message
        say(PAT, "Hi", T)
        say(GAMEBOT, "hi", T + timedelta(seconds=5))                            # answered "hi"
        say(LEE, "  hi!! ", T + timedelta(hours=1))
        say(GAMEBOT, "hi", T + timedelta(hours=1, seconds=3))                   # answered "hi"
        say(PAT, "hi", T + timedelta(hours=2))
        say(GAMEBOT, "you caught a fish", T + timedelta(hours=2, seconds=4))    # answered, something else
        say(LEE, "hi", T + timedelta(hours=3))
        say(GAMEBOT, "hi", T + timedelta(hours=3, minutes=10))                  # too late: no reply
        say(LEE, "hi", T + timedelta(hours=4), channel=OTHER)
        say(GAMEBOT, "hi", T + timedelta(hours=4, seconds=2))                   # other channel: no reply
        say(PAT, "hi", T + timedelta(hours=5))
        say(LEE, "hi", T + timedelta(hours=5, seconds=1))
        say(GAMEBOT, "hi", T + timedelta(hours=5, seconds=6))                   # one reply: the later hi gets it
        say(PAT, "hi lee", T + timedelta(hours=6))                       # not on its own
        say(LEE, "oh hi", T + timedelta(hours=6, minutes=1))
        say(PAT, "hiking later?", T + timedelta(hours=7))                   # not the word


def test_whole_counts_only_messages_that_are_just_the_phrase(pool_db):
    _seed()
    loose = count_mentions(G, ["hi"])
    exact = count_mentions(G, ["hi"], whole=True)
    assert loose["messages"] == 10 and exact["messages"] == 8
    assert "8 messages are just the phrase." in synthesis._format_counts(exact)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT s, s ~* %s FROM unnest(%s::text[]) s",
                    (whole_pattern("hi"), ["hi", "Hi!", " hi... ", "hi alex", "hii", "chi"]))
        assert [m for _, m in cur.fetchall()] == [True, True, True, False, False, False]


def test_responder_answers_rates_and_examples(pool_db):
    _seed()
    c = count_mentions(G, ["hi"], whole=True, responder="gamebot", reply_phrases=["hi"])
    r = c["responses"]
    assert r["responder"] == "Game Bot[u9]" and r["left_out"] == 1          # pat's hi from before the bot
    assert r["prompts"] == 7 and r["answered"] == 4 and r["matched"] == 3 and r["superseded"] == 1
    assert r["median_seconds"] == 5 and r["linked_replies"] == 0
    assert [e["who"] for e in r["examples"]["no reply"]] == ["lee[u2]", "lee[u2]"]
    assert r["examples"]["other reply"][0]["reply"] == "you caught a fish"
    assert [(p["who"], p["prompts"], p["answered"], p["matched"], p["rank"]) for p in r["by_person"]] == [
        ("lee[u2]", 4, 2, 2, 1), ("pat[u1]", 3, 2, 1, 2)]
    text = synthesis._format_counts(c)
    assert "4 of 7 matches answered (57.1%); median 5s after" in text
    assert "1 more were followed by an answer that went to a later match" in text
    assert '3 of the 7 answered with "hi" (42.9%)' in text
    assert "1 earlier matches left out" in text and "2024 7/4/3" in text
    assert "By who posted the match (matches, answered, matched; rank of 2): lee[u2] 4/2/2 #1, pat[u1] 3/2/1 #2" in text


def test_responder_window_and_unknown_member(pool_db):
    _seed()
    wide = count_mentions(G, ["hi"], whole=True, responder="u9", reply_phrases=["hi"], within_seconds=900)
    assert wide["responses"]["answered"] == 5                                # the 10-minute reply now counts
    tight = count_mentions(G, ["hi"], whole=True, responder="u9", reply_phrases=["hi"], within_seconds=4)
    assert tight["responses"]["answered"] == 2                               # 3s and 4s; not the 5s ones
    assert count_mentions(G, ["hi"], responder="nobody")["responses"]["error"] == "no member matches 'nobody'"
    assert "Responses: no member matches 'nobody'." in synthesis._format_counts(
        count_mentions(G, ["hi"], responder="nobody"))


def test_tool_passes_the_new_options(monkeypatch):
    seen = []
    monkeypatch.setattr(synthesis, "count_mentions", lambda *a: seen.append(a) or {"error": "x"})

    class Block:
        name = "count_messages"
        input = {"phrases": ["hi"], "whole": True, "responder": "gamebot", "reply_phrases": ["hi"],
                 "within_seconds": 5}

    synthesis._run_tool(Block(), G, None, synthesis.Answer(text=""))
    assert seen[0][1] == ["hi"] and seen[0][-4:] == (True, "gamebot", ["hi"], 5)


def test_discord_reply_beats_the_next_message(pool_db):
    """A member answering with Discord's reply is credited to the message they
    replied to; their reply to something else answers nothing here."""
    _seed()
    ALEX = 3
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, is_bot, tag) VALUES "
                    "(3, %s, 'alex', 'alex', FALSE, 'u3')", (G,))
        mid = [2000]

        def say(author, text, at, reply_to=None):
            mid[0] += 1
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at, "
                        "reply_to_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (mid[0], G, OTHER, author, text, at, reply_to))
            return mid[0]

        night = T + timedelta(days=1)
        pat_gn = say(PAT, "gn", night)
        say(ALEX, "gn", night + timedelta(seconds=10))                      # later, but lee replied to pat
        say(LEE, "gn", night + timedelta(seconds=20), reply_to=pat_gn)
        brb = say(PAT, "brb", night + timedelta(hours=1))
        say(ALEX, "gn!", night + timedelta(hours=1, seconds=5))
        say(LEE, "ok", night + timedelta(hours=1, seconds=10), reply_to=brb)   # answers brb, not alex
        say(LEE, "gn", night + timedelta(hours=1, seconds=30))
    r = count_mentions(G, ["gn"], whole=True, responder="lee", reply_phrases=["gn"])["responses"]
    assert r["prompts"] == 3 and r["answered"] == 2 and r["matched"] == 2
    assert r["linked_replies"] == 1 and r["superseded"] == 0
    assert [e["reply"] for e in r["examples"]["matched"]] == ["gn", "gn"]
    assert [e["who"] for e in r["examples"]["no reply"]] == ["alex[u3]"]
    only = count_mentions(G, ["gn"], whole=True, responder="lee", reply_phrases=["gn"],
                          people=["alex", "nobody"])["responses"]["by_person"]
    assert only == [{"who": "alex[u3]", "prompts": 2, "answered": 1, "matched": 1, "rank": 1},
                    {"who": "(no single member matches 'nobody')"}]
