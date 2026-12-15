"""Daily question limit and usage log."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from scrollback import config
from scrollback.bot import user
from scrollback.db import get_conn
from scrollback.query import usage

G = 111


def test_unlimited_by_default(pool_db, monkeypatch):
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 0)
    rows = [usage.reserve(G, 1) for _ in range(5)]
    assert all(r[0] for r in rows) and rows[-1][1:] == (5, 0)
    assert usage.limit_for(G) == (0, "default from QA_DAILY_LIMIT in .env")
    assert usage.limit_text(0) == "unlimited" and usage.limit_text(50) == "50/day"


def test_limit_counts_today_only_and_failed_questions_give_their_slot_back(pool_db, monkeypatch):
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 2)
    with get_conn() as conn:                       # yesterday's questions don't count
        conn.cursor().execute("INSERT INTO qa_usage (guild_id, asked_at, status) "
                              "VALUES (%s, now() - interval '1 day', 'answered')", (G,))
    first, _, _ = usage.reserve(G, 1)
    second, used, limit = usage.reserve(G, 2)
    assert first and second and (used, limit) == (2, 2)
    assert usage.reserve(G, 3) == (None, 2, 2)
    assert usage.reserve(G + 1, 3)[0]               # other servers have their own count
    usage.finish(second, False)                    # failed: slot freed
    assert usage.reserve(G, 3)[0]
    usage.finish(first, True, {"input": 10, "cache_write": 1000, "cache_read": 2000, "output": 500, "calls": 2}, 12.5)
    today = [r for r in usage.summary(1) if r["guild_id"] == G][0]
    assert (today["answered"], today["errors"], today["avg_seconds"]) == (1, 1, 12.5)
    assert abs(today["cost"] - (10 * 4 + 1000 * 5 + 2000 * 0.4 + 500 * 20) / 1e6) < 1e-9


def test_until_reset_is_next_utc_midnight():
    assert str(usage.until_reset(datetime(2026, 10, 7, 22, 30, tzinfo=timezone.utc))) == "1:30:00"


def test_bot_replies_when_the_server_is_out_of_questions(pool_db, monkeypatch):
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 1)
    usage.reserve(G, 1)
    asked, replies = [], []
    monkeypatch.setattr(user, "answer", lambda *a: asked.append(a))

    async def reply(text=None, **kw):
        replies.append(text)

    msg = SimpleNamespace(guild=SimpleNamespace(id=G), author=SimpleNamespace(id=2, display_name="x"), reply=reply)
    asyncio.run(user.handle_question(msg, "who is sam?"))
    assert asked == [] and replies == ["⏳ Daily questions reached. Try again tomorrow."]


def test_answered_question_is_logged(pool_db, monkeypatch):
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 0)
    monkeypatch.setattr(user, "get_allow_sensitive", lambda g: False)
    monkeypatch.setattr(user, "get_voice", lambda g: None)
    monkeypatch.setattr(user, "answer", lambda *a: SimpleNamespace(
        text="sam is sam", queries=["who is sam?"], reads=[], timelines=[], counts=[], episode_ids=[],
        usage={"input": 1, "output": 2, "calls": 1}))
    sent = []

    class Typing:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    async def reply(content=None, *, embed=None, **kw):
        sent.append(embed.description if embed else content)

    msg = SimpleNamespace(guild=SimpleNamespace(id=G, me=None), author=SimpleNamespace(id=2, display_name="x"),
                          reply=reply, channel=SimpleNamespace(typing=Typing, send=reply,
                                                               permissions_for=lambda m: SimpleNamespace(embed_links=True)))
    asyncio.run(user.handle_question(msg, "who is sam?"))
    assert sent == ["sam is sam"]
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, output_tokens, calls, seconds IS NOT NULL FROM qa_usage WHERE guild_id = %s", (G,))
        assert cur.fetchall() == [("answered", 2, 1, True)]


def test_per_server_override_beats_the_env_default(pool_db, monkeypatch):
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 0)
    usage.set_limit(G, 1)                          # this server: 1/day
    assert usage.limit_for(G) == (1, "set for this server")
    assert usage.reserve(G, 1)[0] and usage.reserve(G, 1)[0] is None
    assert usage.reserve(G + 1, 1)[0] and usage.reserve(G + 1, 1)[0]   # others follow the default
    usage.set_limit(G, 0)                          # explicitly unlimited, even if the default changes
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 1)
    assert usage.reserve(G, 1)[0]
    usage.set_limit(G, None)                       # back to the default (now 1/day, already used)
    assert usage.limit_for(G) == (1, "default from QA_DAILY_LIMIT in .env")
    assert usage.reserve(G, 1)[0] is None
    today = {r["guild_id"]: r for r in usage.servers_today()}
    assert (today[G]["used"], today[G]["limit"], today[G]["source"]) == (2, 1, "default")


def test_console_limit_command(pool_db, monkeypatch, capsys):
    from scrollback import cli
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 0)
    cli._limit_cmd(G, "25")
    assert usage.limit_for(G) == (25, "set for this server")
    cli._limit_cmd(G, "unlimited")
    assert usage.limit_for(G) == (0, "set for this server")
    cli._limit_cmd(G, "default")
    assert usage.limit_for(G)[1] == "default from QA_DAILY_LIMIT in .env"
    cli._limit_cmd(G, "lots")
    out = capsys.readouterr().out
    assert "25/day (set for this server)" in out and "usage: /limit [N | unlimited | default]" in out


def test_extra_questions_top_up_today_only(pool_db, monkeypatch, capsys):
    from scrollback import cli
    monkeypatch.setattr(config, "QA_DAILY_LIMIT", 0)
    usage.set_limit(G, 2)
    assert usage.reserve(G, 1)[0] and usage.reserve(G, 1)[0] and usage.reserve(G, 1)[0] is None
    assert usage.add_extra(G, 1) == 1 and usage.add_extra(G, 2) == 3          # adds up within the day
    assert usage.limit_text(2, usage.extra_today(G)) == "2/day + 3 extra today"
    assert [usage.reserve(G, 1)[0] is not None for _ in range(4)] == [True, True, True, False]
    assert usage.reserve(G, 1)[2] == 5                                         # the limit reported includes extra
    with get_conn() as conn:                                                   # granted yesterday: no longer counts
        conn.cursor().execute("UPDATE guild_config SET qa_extra_day = qa_extra_day - 1 WHERE guild_id = %s", (G,))
    assert usage.extra_today(G) == 0 and usage.reserve(G, 1)[0] is None
    assert usage.add_extra(G, 4) == 4                                          # a new day starts from scratch
    usage.add_extra(G, None)
    assert usage.extra_today(G) == 0
    assert usage.add_extra(G + 1, 3) == 3 and usage.extra_today(G) == 0        # per server; creates the config row

    cli._credit_cmd(G, "5")
    out = capsys.readouterr().out
    assert "2/day + 5 extra today; 5 asked today, 2 left. Extra questions lapse at 00:00 UTC" in out
    usage.set_limit(G, 0)
    cli._credit_cmd(G, "")
    assert "unlimited, so extra questions make no difference" in capsys.readouterr().out
