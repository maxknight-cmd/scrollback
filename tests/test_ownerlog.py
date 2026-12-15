"""The owner log: .env settings the console writes, levels, pings, once a day
per problem, the bot's health checks and what reports what."""
import asyncio
import os
import stat
from types import SimpleNamespace

import discord
import pytest

from scrollback import cli, config, envfile, ownerlog
from scrollback.bot import autosync, health, slash, user
from scrollback.db import get_conn
from scrollback.guild_data import include_channel
from tests.test_slash import GEN, HIDDEN, QA, Perms, _guild

G = 7


# ─── .env ────────────────────────────────────────────────────────────────────

def test_env_updates_touch_only_the_named_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# secrets\nDISCORD_BOT_TOKEN=abc\nLOG_LEVEL=all\n\n# old\nLOG_LEVEL=errors\nQA_EFFORT=medium")
    os.chmod(env, 0o600)
    envfile.update(str(env), {"LOG_LEVEL": "warnings", "LOG_CHANNEL_ID": "123"})
    assert env.read_text() == ("# secrets\nDISCORD_BOT_TOKEN=abc\nLOG_LEVEL=warnings\n\n# old\n"
                               "QA_EFFORT=medium\nLOG_CHANNEL_ID=123\n")
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    envfile.update(str(env), {"LOG_CHANNEL_ID": None})
    assert "LOG_CHANNEL_ID" not in env.read_text() and envfile.read(str(env))["DISCORD_BOT_TOKEN"] == "abc"
    with pytest.raises(ValueError):
        envfile.update(str(env), {"LOG_LEVEL": "all\nDISCORD_BOT_TOKEN=stolen"})
    assert [p.name for p in tmp_path.iterdir()] == [".env"]                   # no temp file left


def test_settings_follow_the_file_when_it_changes(owner_log_off):
    assert ownerlog.settings() == {"channel": None, "owner": None, "level": "warnings"}
    envfile.update(str(owner_log_off), {"LOG_CHANNEL_ID": "55", "OWNER_USER_ID": "9", "LOG_LEVEL": "loud"})
    os.utime(owner_log_off, (1, 1))                                           # a new mtime, as a later write would
    assert ownerlog.settings() == {"channel": 55, "owner": 9, "level": "warnings"}   # unknown level: default


# ─── posting ─────────────────────────────────────────────────────────────────

class FakeClient:
    def __init__(self, loop):
        self.loop, self.posts = loop, []
        client = self

        class Channel:
            async def send(self, content, allowed_mentions=None):
                client.posts.append((content, allowed_mentions))
        self.channel = Channel()

    def get_channel(self, cid):
        return self.channel if cid == 55 else None

    def get_guild(self, gid):
        return SimpleNamespace(id=gid, name="Server A") if gid == 1 else None


def _posting(owner_log_off, level="warnings", owner="9"):
    envfile.update(str(owner_log_off), {"LOG_CHANNEL_ID": "55", "OWNER_USER_ID": owner, "LOG_LEVEL": level})
    ownerlog.clear()


def _run(fn):
    """Call fn(client) inside a running loop and let the posts go out."""
    async def go():
        client = FakeClient(asyncio.get_running_loop())
        ownerlog.attach(client)
        fn(client)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return client.posts
    return asyncio.run(go())


def test_errors_ping_the_owner_and_each_problem_posts_once_a_day(owner_log_off, capsys):
    _posting(owner_log_off)

    def go(client):
        ownerlog.report(ownerlog.ERROR, "Lost access to #general.", 1, key=("no-access", 71))
        ownerlog.report(ownerlog.ERROR, "Lost access to #general.", 1, key=("no-access", 71))   # again: not posted
        ownerlog.report(ownerlog.WARNING, "Daily question limit reached (25/25).", 1, key="limit")
        ownerlog.report(ownerlog.INFO, "Daily sync: ✅ Done", 1)                                # below the level
    posts = _run(go)
    assert [p[0] for p in posts] == ["🚨 **Server A** · Lost access to #general. <@9>",
                                     "⚠️ **Server A** · Daily question limit reached (25/25)."]
    assert [u.id for u in posts[0][1].users] == [9] and posts[0][1].everyone is False
    assert posts[1][1].users is False                                          # warnings never ping
    out = capsys.readouterr().out
    assert out.count("[ERROR] Server A: Lost access") == 2 and "[INFO] Server A: Daily sync" in out   # terminal gets all


def test_level_all_posts_news_and_no_owner_means_no_ping(owner_log_off):
    _posting(owner_log_off, level="all", owner=None)
    posts = _run(lambda c: (ownerlog.report(ownerlog.INFO, "Daily sync: ✅ Done", 1),
                            ownerlog.report(ownerlog.INFO, "Daily sync: ✅ Done", 1),
                            ownerlog.report(ownerlog.ERROR, "Housekeeping crashed: boom")))
    assert [p[0] for p in posts] == ["ℹ️ **Server A** · Daily sync: ✅ Done"] * 2 + ["🚨 Housekeeping crashed: boom"]


def test_without_a_channel_or_a_bot_nothing_is_posted(owner_log_off):
    assert not ownerlog.report(ownerlog.ERROR, "x")                            # no client (the console, tests)
    assert _run(lambda c: ownerlog.report(ownerlog.ERROR, "y")) == []          # no channel set


def test_server_names_are_escaped():
    assert ownerlog.format_post(ownerlog.WARNING, "x", "**bold** _srv_", None) == "⚠️ **\\*\\*bold\\*\\* \\_srv\\_** · x"


# ─── health checks ───────────────────────────────────────────────────────────

def _health_guild(qa_perms):
    g = _guild()
    g.get_channel = lambda cid: next((c for c in g.text_channels if c.id == cid), None)
    qa = g.get_channel(QA)
    qa.permissions_for = lambda who: Perms(**qa_perms)
    return g


def test_health_finds_lost_access_a_deleted_channel_and_qa_permissions():
    ok = dict(view_channel=True, send_messages=True, read_message_history=True, embed_links=True)
    states = {GEN: {"state": "included", "messages": 5}, HIDDEN: {"state": "included", "messages": 3},
              99: {"state": "included", "messages": 1200}, 72: {"state": "removed", "messages": 4}}
    found = health.check(_health_guild(ok), QA, states, {99: "old-memes"})
    assert [(lvl, key) for lvl, _, key in found] == [("error", ("no-access", HIDDEN)), ("warning", ("gone", 99))]
    assert "Lost access to #secret" in found[0][1] and "#old-memes was deleted on Discord; its 1,200" in found[1][1]

    found = health.check(_health_guild({**ok, "send_messages": False, "read_message_history": False}), QA, {}, {})
    assert found == [("error", "Can't post answers in #ask-history: missing Send Messages, Read Message History.",
                      ("qa-perms",))]
    found = health.check(_health_guild({**ok, "embed_links": False}), QA, {}, {})
    assert found[0][0] == "warning" and "plain text" in found[0][1]
    assert health.check(_health_guild(ok), 12345, {}, {})[0][2] == ("qa-gone",)


# ─── what reports what ───────────────────────────────────────────────────────

def test_a_sync_reports_unreadable_channels_and_daily_results(pool_db, monkeypatch, capsys):
    with get_conn() as conn:
        conn.cursor().execute("INSERT INTO guild_config (guild_id, qa_channel_id, autosync) VALUES (%s, 70, TRUE)", (G,))
        include_channel(conn.cursor(), G, GEN)
        include_channel(conn.cursor(), G, HIDDEN)
    results = iter(["✅ Done in 5s: 3 new messages", "❌ `/sb autosync` failed: `boom`",
                    "❌ `/sb autosync` failed: `boom`"])

    async def fake_job(rep, guild, chans, rebuild=False):
        assert [c.id for c in chans] == [GEN]                                  # the unreadable one is left out
        await rep.finish(next(results))
    monkeypatch.setattr(slash, "_index_job", fake_job)
    reports = []
    monkeypatch.setattr(ownerlog, "report", lambda lvl, text, guild=None, key=None: reports.append((lvl, text, key)))
    for _ in range(3):
        asyncio.run(slash.run_autosync(_guild()))
    assert reports[0] == ("error", "Lost access to #secret: it isn't being updated (the bot needs View Channel "
                                   "and Read Message History there).", ("no-access", HIDDEN))
    assert ("info", "Daily sync: ✅ Done in 5s: 3 new messages", None) in reports
    failed = [r for r in reports if r[2] == "autosync-failed"]
    assert len(failed) == 1 and failed[0][0] == "error"                        # only the second failure in a row
    assert autosync.settings(G)["last"].startswith("❌")


def _asker(monkeypatch, reserve=(1, 1, 0)):
    monkeypatch.setattr(user.usage, "reserve", lambda g, u: reserve)
    finished = []
    monkeypatch.setattr(user.usage, "finish", lambda row, ok, *a: finished.append(ok))
    monkeypatch.setattr(user, "get_allow_sensitive", lambda g: False)
    monkeypatch.setattr(user, "get_voice", lambda g: None)
    reports = []
    monkeypatch.setattr(ownerlog, "report", lambda lvl, text, guild=None, key=None: reports.append((lvl, text, key)))

    class Typing:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    async def refuse(*a, **kw):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = SimpleNamespace(typing=Typing, send=refuse, permissions_for=lambda m: SimpleNamespace(embed_links=True))
    guild = SimpleNamespace(id=G, name="Test", me=SimpleNamespace(id=5))
    msg = SimpleNamespace(guild=guild, channel=channel, reply=refuse, reference=None,
                          author=SimpleNamespace(id=1, display_name="alex"))
    return msg, finished, reports


def test_an_answer_discord_refuses_is_given_back(monkeypatch):
    from scrollback.query import synthesis
    msg, finished, _ = _asker(monkeypatch)
    monkeypatch.setattr(user, "answer", lambda *a: synthesis.Answer(text="Alex won.", queries=["q"]))
    with pytest.raises(discord.Forbidden):
        asyncio.run(user.handle_question(msg, "who won?"))
    assert finished == [True, False]                                           # answered, then given back


def test_limit_failures_and_the_backup_model_reach_the_log(monkeypatch):
    from scrollback.query import synthesis
    msg, _, reports = _asker(monkeypatch, reserve=(None, 25, 25))

    async def ok(*a, **kw):
        return SimpleNamespace(id=1)
    msg.reply = msg.channel.send = ok
    asyncio.run(user.handle_question(msg, "who won?"))
    assert reports[-1] == ("warning", "Daily question limit reached (25/25). Console /credit gives extra "
                                      "questions for today.", "limit")

    _, _, reports2 = _asker(monkeypatch)
    monkeypatch.setattr(user, "answer", lambda *a: 1 / 0)
    asyncio.run(user.handle_question(msg, "who won?"))
    assert reports2[-1] == ("warning", "A question failed: ZeroDivisionError: division by zero",
                            ("qa-failed", "ZeroDivisionError"))

    monkeypatch.setattr(user, "answer", lambda *a: synthesis.Answer(text="x", queries=["q"], model="backup-m"))
    asyncio.run(user.handle_question(msg, "who won?"))
    assert reports2[-1][2] == "failover" and "backup model (backup-m)" in reports2[-1][1]


# ─── console /log ────────────────────────────────────────────────────────────

def test_console_sets_level_and_turns_the_log_off(owner_log_off, capsys, monkeypatch):
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "")
    owner_log_off.write_text("DISCORD_BOT_TOKEN=keep\nLOG_CHANNEL_ID=55\n")
    cli.run_line(cli.Session(None, None), "/log level errors")
    cli.run_line(cli.Session(None, None), "/log off")
    assert owner_log_off.read_text() == "DISCORD_BOT_TOKEN=keep\nLOG_LEVEL=errors\n"
    cli.run_line(cli.Session(None, None), "/log level chatty")
    cli.run_line(cli.Session(None, None), "/log channel")
    cli.run_line(cli.Session(None, None), "/log")
    out = capsys.readouterr().out
    assert "Level errors: errors only" in out and "Owner log off" in out and "usage: /log" in out
    assert "/log channel needs DISCORD_BOT_TOKEN" in out
    assert "channel  off: /log channel picks one" in out and "level    errors" in out
    assert "keep" not in out                                                   # never prints other .env values


def test_lookalike_names_are_flagged_and_the_bot_owner_comes_first():
    members = [{"id": 1, "display": "Mia", "global": "Mia", "name": "mia_r"},
               {"id": 2, "display": "MІA", "global": None, "name": "totally_real"},     # Cyrillic І
               {"id": 3, "display": "m.i.a", "global": None, "name": "dots"},
               {"id": 4, "display": "Alex", "global": None, "name": "alex"},
               {"id": 5, "display": "Sam", "global": None, "name": "m1a_r"}]           # a 1 for the i
    assert cli.lookalikes(members) == {1, 2, 3, 5}
    assert cli._member_label(members[0], {1}, {1}) == ("Mia · @mia_r · 1  ← owns this bot"
                                                       "  ⚠ name looks like another member's")
    assert [m["id"] for m in cli._match_members(members, {1}, "")] == [1]     # Enter: just the owner
    assert [m["id"] for m in cli._match_members(members, {1}, "@ale")] == [1, 4]
    assert [m["id"] for m in cli._match_members(members, set(), "5")] == [5]   # by ID


def test_owner_is_saved_only_after_confirming(owner_log_off, monkeypatch, capsys):
    owner_log_off.write_text("LOG_CHANNEL_ID=55\n")
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "x")
    people = ("Server A", {1}, [{"id": 4, "display": "Alex", "global": None, "name": "alex"},
                                {"id": 1, "display": "Mia", "global": None, "name": "mia_r"}])
    monkeypatch.setattr(cli, "_discord", lambda fn, members=False: people)
    picked = []
    monkeypatch.setattr(cli, "_pick", lambda title, labels, default=0: picked.append(labels) or 1)
    answers = iter(["n", "y"])
    monkeypatch.setattr(cli, "_input", lambda prompt: next(answers))
    cli.run_line(cli.Session(None, None), "/log owner")
    assert picked[0][0].startswith("Mia · @mia_r · 1  ← owns this bot")   # the bot's owner listed first
    assert "OWNER_USER_ID" not in owner_log_off.read_text()                   # said no
    cli.run_line(cli.Session(None, None), "/log owner")
    out = capsys.readouterr().out
    assert "This isn't the account that owns the bot application" in out      # index 1 is Alex
    assert owner_log_off.read_text() == "LOG_CHANNEL_ID=55\nOWNER_USER_ID=4\n"
