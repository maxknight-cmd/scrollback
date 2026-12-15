"""activity (exact message counts) and count_messages group_by=target."""
from datetime import datetime, timedelta, timezone

from scrollback.db import get_conn
from scrollback.query import synthesis
from scrollback.query.counts import activity, count_mentions

G, GEN, OTHER = 3, 31, 32
ALEX, SAM, ROBIN, ECHO, BOT = 1, 2, 3, 4, 9
T = datetime(2025, 5, 2, 18, 0, tzinfo=timezone.utc)


def _seed():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, is_bot, tag) VALUES "
                    "(1, %(g)s, 'alexplays', 'alex', FALSE, 'u1'), (2, %(g)s, 'sam_uk', 'sam_uk', FALSE, 'u2'), "
                    "(3, %(g)s, 'robin13', '13', FALSE, 'u3'), (4, %(g)s, 'zed', 'Echo_', FALSE, 'u4'), "
                    "(9, %(g)s, 'nightbot', 'Nightbot', TRUE, 'u9')", {"g": G})
        cur.execute("INSERT INTO channels VALUES (%s, %s, 'general', now()), (%s, %s, 'memes', now())", (GEN, G, OTHER, G))
        mid = [100]

        def say(author, text, at, channel=GEN, reply=None, mentions=()):
            mid[0] += 1
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at, reply_to_id, "
                        "mention_ids) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (mid[0], G, channel, author, text, at, reply, list(mentions)))
            return mid[0]

        for k in range(5):
            say(SAM, f"chat {k}", T - timedelta(days=30 + k))
        say(SAM, "memes", T - timedelta(days=40), channel=OTHER)
        say(ECHO, "yo", T - timedelta(days=50))
        for k in range(3):
            say(BOT, "!fish", T - timedelta(days=10))
        # alex's birthday, two years: an @mention, a name, a reply, and a pile-on
        for year in (0, 1):
            t = T + timedelta(days=365 * year)
            say(SAM, "happy birthday <@1>", t, mentions=[ALEX])
            say(ROBIN, "happy bday alex!!", t + timedelta(minutes=5))
            first = say(ALEX, "thanks guys", t + timedelta(minutes=6))
            say(ECHO, "hbd", t + timedelta(minutes=10), reply=first)
            say(ROBIN, "happy birthday!!!", t + timedelta(hours=2))          # aimed at nobody: pile-on
        say(ALEX, "happy bday sam", T + timedelta(days=150))               # 'sam' from sam_uk
        say(ECHO, "happy birthday robin", T + timedelta(days=166))          # 'robin' from robin13


PHRASES = ["happy birthday", "happy bday", "hbd"]


def test_activity_top_people_channels_months_and_one_person(pool_db):
    _seed()
    a = activity(G, by="person")
    assert a["rows"][0] == ("sam_uk[u2]", 8) and "Nightbot[u9]" not in dict(a["rows"])
    assert activity(G, by="channel")["rows"] == [("general", a["total"] - 1), ("memes", 1)]
    one = activity(G, by="month", person="sam")
    assert one["person"] == "sam_uk[u2]" and sum(n for _, n in one["rows"]) == 8
    assert activity(G, person="o")["error"].startswith("'o' matches several members")
    assert activity(G, person="zzz")["error"] == "no member matches 'zzz'"
    assert activity(G, after="2026-01-01")["total"] == 5


def test_targets_from_mentions_replies_names_and_pile_ons(pool_db):
    _seed()
    c = count_mentions(G, PHRASES, group_by="target")
    by = {t["who"]: t for t in c["targets"]}
    alex = by["alex[u1]"]
    assert alex["messages"] == 8 and alex["senders"] == 3                # 4 a year, incl. the pile-on
    assert alex["days"][0] == ("05-02", 3, [2025, 2026])
    assert by["sam_uk[u2]"]["messages"] == 1 and by["13[u3]"]["messages"] == 1
    only = count_mentions(G, PHRASES, group_by="target", people=["Echo_", "u1", "nobody"])["targets"]
    assert [t["who"] for t in only] == ["(no single member matches 'nobody')", "alex[u1]", "Echo_[u4]"]
    text = synthesis._format_counts(c)
    assert "alex[u1]: 8 messages from 3 people; 05-02 (3 people: 2025, 2026)" in text


def test_activity_tool_is_wired_into_answers(monkeypatch, pool_db):
    _seed()
    out = synthesis._format_activity(activity(G, by="person", top=2))
    assert out.startswith("19 messages by 4 people") and "(bots left out)" in out
    assert out.endswith("Most active: sam_uk[u2] 8, Echo_[u4] 4") or out.endswith("Most active: sam_uk[u2] 8, 13[u3] 4")
