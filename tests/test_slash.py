"""/sb slash commands, through a fake Discord interaction."""
import asyncio
from types import SimpleNamespace

import pytest

from scrollback.bot import admin, slash
from scrollback.db import get_conn
from scrollback.guild_data import include_channel, remove_channel

G, QA, GEN, MEMES, MODS, HIDDEN = 7, 70, 71, 72, 73, 74


class Perms(SimpleNamespace):
    pass


class Chan:
    def __init__(self, cid, name, pos, bot_reads=True, public=True):
        self.id, self.name, self.position = cid, name, pos
        self.mention = f"<#{cid}>"
        self._bot, self._public = bot_reads, public
        self.guild = None

    def permissions_for(self, who):
        if who is self.guild.default_role:
            return Perms(view_channel=self._public, read_message_history=self._public)
        return Perms(view_channel=self._bot, read_message_history=self._bot)


def _guild():
    g = SimpleNamespace(id=G, name="Test", me=object(), default_role=object())
    g.text_channels = [Chan(QA, "ask-history", 0), Chan(GEN, "general", 1), Chan(MEMES, "memes", 2),
                       Chan(MODS, "mod-chat", 3, public=False), Chan(HIDDEN, "secret", 4, bot_reads=False, public=False)]
    for c in g.text_channels:
        c.guild = g
    return g


class Inter:
    """Enough of discord.Interaction: response, edits, followups, DMs."""

    def __init__(self, guild, user_id=1):
        self.guild, self.guild_id, self.log = guild, guild.id, []
        self.user = SimpleNamespace(id=user_id, send=self._dm)
        self.dms = []
        done = [False]
        log = self.log

        class Response:
            def is_done(self):
                return done[0]

            async def send_message(self, content=None, *, embeds=None, view=None, ephemeral=False):
                done[0] = True
                log.append(("send", content, embeds, view, ephemeral))

            async def defer(self, *, ephemeral=False, thinking=False):
                done[0] = True
                log.append(("defer", ephemeral))

            async def edit_message(self, *, content=None, view=None, embeds=None):
                done[0] = True
                log.append(("edit", content, view))

        self.response = Response()
        self.followup = SimpleNamespace(send=self._followup)

    async def edit_original_response(self, *, content=None, view=None, embeds=None):
        self.log.append(("edit", content, view))

    async def _followup(self, content=None, *, embeds=None, ephemeral=False):
        self.log.append(("followup", content, embeds, None, ephemeral))

    async def _dm(self, text):
        self.dms.append(text)

    def text(self):
        out = []
        for entry in self.log:
            if entry[0] in ("send", "edit", "followup") and entry[1]:
                out.append(entry[1])
            if entry[0] in ("send", "followup") and entry[2]:
                out += [e.description for e in entry[2]]
        return "\n".join(out)

    def view(self):
        return next(e[3 if e[0] == "send" else 2] for e in reversed(self.log) if e[0] in ("send", "edit") and
                    (e[3] if e[0] == "send" else e[2]) is not None)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def server(pool_db, monkeypatch):
    admin._active_jobs.clear()
    g = _guild()
    jobs = []

    async def fake_job(rep, guild, channels, *, rebuild=False):
        jobs.append(([c.id for c in channels], rebuild))
        await rep.finish("done")
    monkeypatch.setattr(slash, "_index_job", fake_job)

    async def fake_estimate(channel, after_id=None, samples=12):
        return {"messages": 1000, "exact": False, "first": None, "last": None, "samples": samples}
    monkeypatch.setattr(slash.est, "estimate_channel", fake_estimate)
    run(slash.cmd_enable(Inter(g), g.text_channels[0]))
    return SimpleNamespace(guild=g, jobs=jobs, ch={c.id: c for c in g.text_channels})


def _state(cid):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT removed_at IS NOT NULL FROM included_channels WHERE guild_id = %s AND channel_id = %s",
                    (G, cid))
        row = cur.fetchone()
        cur.execute("SELECT 1 FROM blocked_channels WHERE guild_id = %s AND channel_id = %s", (G, cid))
        never = cur.fetchone()
    return "never" if never else ("removed" if row and row[0] else "included" if row else "not included")


def test_enable_sets_qa_channel_on_never_list_and_guides_next_steps(server):
    i = Inter(server.guild)
    run(slash.cmd_enable(i, server.ch[QA]))
    assert _state(QA) == "never" and admin._get_config(G)[0] == QA
    t = i.text()
    assert "never list first" in t and "/sb add-all" in t and i.log[0][4] is True   # ephemeral


def test_channels_view_is_private_and_marks_everything(server):
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    i = Inter(server.guild)
    run(slash.cmd_channels(i))
    t = i.text()
    assert i.log[0][4] is True
    assert "✅ <#71>" in t and "➖ <#72>" in t and "⛔ <#70> · Q&A channel" in t
    assert "<#73> · 🔒 private" in t and "<#74> · 🚫 bot can't read it · 🔒 private" in t


def test_add_shows_estimate_and_starts_only_on_confirm(server):
    i = Inter(server.guild)
    run(slash.cmd_add(i, server.ch[GEN]))
    assert "about 1,000 messages" in i.text() and _state(GEN) == "not included" and not server.jobs
    b = Inter(server.guild)
    run(i.view().on_confirm(b))
    assert _state(GEN) == "included" and server.jobs == [([GEN], False)]


def test_add_refuses_never_unreadable_and_warns_on_private(server):
    i = Inter(server.guild)
    run(slash.cmd_add(i, server.ch[QA]))
    assert "on the never list" in i.text()
    i = Inter(server.guild)
    run(slash.cmd_add(i, server.ch[HIDDEN]))
    assert "I can't read" in i.text()
    i = Inter(server.guild)
    run(slash.cmd_add(i, server.ch[MODS]))
    assert "is private. Answers in the Q&A channel could reveal" in i.text()


def test_add_all_is_a_snapshot_of_public_readable_new_channels(server):
    with get_conn() as conn:
        cur = conn.cursor()
        include_channel(cur, G, MEMES)
        remove_channel(cur, G, MEMES)                    # removed stays removed
    i = Inter(server.guild)
    run(slash.cmd_add_all(i))
    t = i.text()
    assert "Add these 1 channels" in t and "<#71>" in t and "Private channels aren't added by add-all" in t
    assert "<#73>" in t and "1 channel(s) the bot can't read" in t
    run(i.view().on_confirm(Inter(server.guild)))
    assert [_state(c) for c in (GEN, MEMES, MODS, HIDDEN)] == ["included", "removed", "not included", "not included"]
    assert server.jobs == [([GEN], False)]


def test_remove_explains_hiding_restore_and_wipe(server):
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    i = Inter(server.guild)
    run(slash.cmd_remove(i, server.ch[GEN]))
    t = i.text()
    assert "answers won't use anything from it from now on" in t and "deleted automatically" in t
    assert "`/sb add` can restore it" in t and "/sb wipe-channel" in t and _state(GEN) == "removed"


def test_wipe_channel_needs_remove_first_then_confirm(server):
    with get_conn() as conn:
        cur = conn.cursor()
        include_channel(cur, G, GEN)
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                    "VALUES (1, %s, %s, 1, 'hi', now())", (G, GEN))
    i = Inter(server.guild)
    run(slash.cmd_wipe_channel(i, server.ch[GEN]))
    assert "Remove it first" in i.text()
    run(slash.cmd_remove(Inter(server.guild), server.ch[GEN]))
    i = Inter(server.guild)
    run(slash.cmd_wipe_channel(i, server.ch[GEN]))
    assert "(1 messages) now?" in i.text()
    b = Inter(server.guild)
    run(i.view().on_confirm(b))
    assert "🗑 Wiped <#71>: 1 messages" in b.text() and _state(GEN) == "not included"


def test_never_add_removes_an_indexed_channel_and_qa_stays_never(server):
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    i = Inter(server.guild)
    run(slash.cmd_never_add(i, server.ch[GEN]))
    assert _state(GEN) == "never" and "answers stop using it now" in i.text()
    i = Inter(server.guild)
    run(slash.cmd_never_remove(i, server.ch[QA]))
    assert "always on the never list" in i.text()


def test_lock_refuses_changes_but_not_views(server):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE guild_config SET locked = TRUE WHERE guild_id = %s", (G,))
        include_channel(cur, G, GEN)
    for cmd, args in [(slash.cmd_add, (server.ch[MEMES],)), (slash.cmd_add_all, ()),
                      (slash.cmd_remove, (server.ch[GEN],)), (slash.cmd_wipe_channel, (server.ch[GEN],)),
                      (slash.cmd_never_add, (server.ch[MEMES],)), (slash.cmd_never_remove, (server.ch[MODS],)),
                      (slash.cmd_sync, ()), (slash.cmd_rebuild, ()), (slash.cmd_wipe, ())]:
        i = Inter(server.guild)
        run(cmd(i, *args))
        assert i.text().startswith("🔒"), cmd.__name__
    for cmd in (slash.cmd_channels, slash.cmd_stats, slash.cmd_status):
        i = Inter(server.guild)
        run(cmd(i))
        assert not i.text().startswith("🔒"), cmd.__name__
    assert _state(GEN) == "included" and not server.jobs


def test_sync_runs_included_channels_and_busy_server_refuses(server):
    i = Inter(server.guild)
    run(slash.cmd_sync(i))
    assert "No channels are being indexed yet" in i.text()
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    run(slash.cmd_sync(Inter(server.guild)))
    assert server.jobs == [([GEN], False)]
    admin._active_jobs[G] = "sync"
    i = Inter(server.guild)
    run(slash.cmd_add(i, server.ch[MEMES]))
    assert "already running" in i.text()


def test_reporter_hands_off_to_dm_near_the_15_minute_limit(monkeypatch):
    g = _guild()
    i = Inter(g)

    async def go():
        rep = slash.Reporter(i, "sync")
        await rep.update("⏳ halfway", force=True)
        rep.start -= slash.HANDOFF_SECONDS + 1           # pretend 14 minutes passed
        await rep.update("⏳ still going")
        await rep.update("⏳ more")                       # not shown any more
        assert slash._status[G]["text"] == "⏳ more"
        await rep.finish("✅ Done")
    run(go())
    edits = [e[1] for e in i.log if e[0] == "edit"]
    assert edits[0] == "⏳ halfway" and "15-minute limit" in edits[1] and "I'll DM you" in edits[1]
    assert len(edits) == 2 and i.dms and i.dms[0].endswith("✅ Done")
    assert G not in slash._status and slash._last[G][1] == "✅ Done"


def test_index_job_fetches_segments_and_indexes(pool_db, monkeypatch):
    g = _guild()
    i = Inter(g)
    monkeypatch.setattr(slash, "_save_names", lambda guild: None)

    async def fake_fetch(ch, guild_id, progress_cb=None):
        progress_cb(50)
        return 120, None
    monkeypatch.setattr(slash, "fetch_channel", fake_fetch)
    monkeypatch.setattr(slash, "segment_guild", lambda gid, rebuild: {GEN: {"episodes": 9, "bursts": 1}})
    monkeypatch.setattr(slash, "enrich_guild", lambda gid, progress: progress("summarizing", 5, 9) or
                        {"summaries": 9, "embeddings": 10, "digests": 2, "unfinished": 0})
    monkeypatch.setattr(slash.admin, "_touch_last_ingest", lambda gid: None)

    async def go():
        rep = slash.Reporter(i, "add")
        await slash._index_job(rep, g, [g.text_channels[1]])
    run(go())
    final = [e[1] for e in i.log if e[0] == "edit"][-1]
    assert final.startswith("✅ Done in") and "120 new messages; 9 conversations + 1 bursts" in final


def test_channels_view_splits_big_servers_into_private_messages(server):
    g = server.guild
    for k in range(800):                             # lines show mentions (~12 chars), not names
        c = Chan(1000 + k, f"channel-{k}", 10 + k)
        c.guild = g
        g.text_channels.append(c)
    i = Inter(g)
    run(slash.cmd_channels(i))
    sizes = [sum(len(e.description) for e in (entry[2] or [])) for entry in i.log]
    assert len(i.log) > 1 and all(entry[4] for entry in i.log) and max(sizes) <= 6000
