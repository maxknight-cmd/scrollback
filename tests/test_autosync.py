"""Daily sync: the quiet hour, which servers are due, the run, and the commands."""
import asyncio
from datetime import datetime, timedelta, timezone

from scrollback.bot import admin, autosync, slash
from scrollback.db import get_conn
from scrollback.guild_data import include_channel
from tests.test_slash import GEN, Inter, _guild

G = 7
NOW = datetime.now(timezone.utc).replace(minute=30, second=0, microsecond=0)


def _messages(per_hour: dict[int, int], guild=G, channel=GEN):
    """Messages spread over the last 30 days at the given UTC hours."""
    with get_conn() as conn:
        cur = conn.cursor()
        mid = 1000
        for hour, n in per_hour.items():
            for k in range(n):
                day = (NOW - timedelta(days=1 + k % 30)).replace(hour=hour)
                mid += 1
                cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                            "VALUES (%s, %s, %s, 1, 'x', %s)", (mid, guild, channel, day))


def _enable(on=True, hour=None):
    with get_conn() as conn:
        conn.cursor().execute("INSERT INTO guild_config (guild_id, qa_channel_id) VALUES (%s, 70)", (G,))
    autosync.set_on(G, on)
    autosync.set_hour(G, hour)


def test_quiet_hour_is_the_middle_of_the_quietest_three_hours(pool_db):
    busy = {h: 60 for h in range(24)}
    busy.update({4: 5, 5: 2, 6: 6, 15: 1})            # 15 is quiet alone, but its neighbours are busy
    _messages(busy)
    q = autosync.quiet_hour(G)
    assert q["hour"] == 5 and q["messages"] == sum(busy.values())
    assert abs(q["share"] - 13 / sum(busy.values())) < 1e-9
    assert autosync.quiet_hour(G + 1) == {"hour": autosync.FALLBACK_HOUR, "share": None, "messages": 0}


def test_due_servers_and_retry_after_failure(pool_db):
    _enable(hour=NOW.hour)
    assert autosync.due(NOW) == [G]
    assert autosync.due(NOW + timedelta(hours=1)) == []                       # not its hour
    autosync.record(G, "❌ failed: Discord was down", ran=False, at=NOW)
    assert autosync.due(NOW) == [G]                                             # a failure is retried
    autosync.record(G, "✅ Done: 12 new messages", at=NOW)
    assert autosync.due(NOW + timedelta(minutes=10)) == []                    # done for today
    assert autosync.due(NOW + timedelta(days=1)) == [G]
    assert autosync.next_run(G, NOW) == (NOW + timedelta(days=1)).replace(minute=0)
    autosync.set_on(G, False)
    assert autosync.due(NOW + timedelta(days=1)) == []


def test_auto_hour_follows_the_quiet_hour(pool_db):
    _enable(hour=None)
    _messages({h: (1 if h == NOW.hour else 40) for h in range(24)})
    assert autosync.due(NOW) == [G]
    text = autosync.describe(G)
    assert f"at {NOW.hour:02d}:00 UTC, this server's quietest time" in text and "Daily sync is **on**" in text


def test_scheduled_run_records_the_result(pool_db, monkeypatch):
    _enable(hour=NOW.hour)
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    ran = []

    async def fake_job(rep, guild, chans, rebuild=False):
        ran.append([c.id for c in chans])
        assert admin._active_jobs[G] == "autosync"                              # blocks an admin's /sb sync
        await rep.finish("✅ Done in 5s: 12 new messages")

    monkeypatch.setattr(slash, "_index_job", fake_job)
    assert asyncio.run(slash.run_autosync(_guild())) == "✅ Done in 5s: 12 new messages"
    st = autosync.settings(G)
    assert ran == [[GEN]] and st["last"].startswith("✅ Done") and st["last_at"] is not None
    assert G not in admin._active_jobs and slash._last[G][1].startswith("✅ Done")


def test_admins_can_set_the_hour_but_not_turn_it_on(pool_db):
    _enable(on=False, hour=None)
    i = Inter(_guild())
    asyncio.run(slash.cmd_autosync(i, "4"))
    out = i.text()
    assert "✅ Saved." in out and "Daily sync is **off**" in out and "(set by hand)" in out
    assert "The bot owner turns daily sync on" in out and autosync.settings(G)["hour"] == 4
    asyncio.run(slash.cmd_autosync(Inter(_guild()), "auto"))
    assert autosync.settings(G)["hour"] is None and not autosync.settings(G)["on"]


def test_console_turns_it_on_and_sets_the_hour(pool_db, capsys):
    from scrollback import cli
    _enable(on=False)
    cli._autosync_cmd(G, "on")
    cli._autosync_cmd(G, "hour 9")
    out = capsys.readouterr().out
    assert "Daily sync is on, at 09:00 UTC (set by hand)." in out and "Next: " in out
    cli._autosync_cmd(G, "hour 25")
    assert "usage: /autosync" in capsys.readouterr().out
