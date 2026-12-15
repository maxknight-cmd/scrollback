"""/sb: the admin commands, as Discord slash commands.

Replies are ephemeral (only the admin who ran the command sees them), so
channel names, private channels included, are never shown to members.  The
commands need Manage Server by default; server admins can change who sees
them in Server Settings > Integrations.

Channels are opt-in: nothing is fetched until it's added.  The never list
always wins.  Removing a channel hides it from answers at once and keeps its
data for CHANNEL_REMOVED_WIPE_DAYS so re-adding restores it; wipe-channel
deletes it now.

Long jobs (add, sync, rebuild) answer at once, then edit that reply with
progress.  Discord lets a reply be edited for 15 minutes; near the limit
the reply says so and the result goes to the admin by DM (and to
/sb status).

On a locked server (operator setting) add, add-all, remove, wipe-channel,
never, sync, rebuild and wipe are refused.

/sb autosync shows the daily sync schedule (bot/autosync.py) and lets
admins change its hour; only the bot owner turns it on.  The daily sync runs
the same job as /sb sync, reporting to the log and /sb status.

Jobs that don't finish, indexed channels the bot can no longer read, and
daily sync results go to the owner log (ownerlog.py) as well.
"""
from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Literal

import discord
from discord import app_commands

from .. import config, ownerlog
from ..db import get_conn
from ..guild_data import (channel_states, include_channel, never_channel, remove_channel, unnever_channel,
                          wipe_channel)
from ..ingest import estimate as est
from ..ingest.joblock import BUSY_TEXT, JobLock, ServerBusy
from ..ingest.embedder import enrich_guild
from ..ingest.fetcher import fetch_channel, save_names
from ..ingest.segmenter import segment_guild
from ..query import voice as voice_gen
from . import admin, autosync, health

HANDOFF_SECONDS = 14 * 60          # Discord allows edits for 15 minutes
EDIT_EVERY_SECONDS = 5
_EMBED_CHARS = 3900

_status: dict[int, dict] = {}      # guild -> running job {"kind", "text", "started"}
_last: dict[int, tuple] = {}       # guild -> (finished at, result text)
_tasks: set = set()                # keep background jobs referenced


# ─── Permissions ─────────────────────────────────────────────────────────────

bot_can_read = health.can_read


def is_private(channel) -> bool:
    """@everyone can't see it."""
    return not channel.permissions_for(channel.guild.default_role).view_channel


# ─── Progress reporting ──────────────────────────────────────────────────────

class Reporter:
    """Edits the admin's reply with progress (throttled), hands off to DM
    near Discord's 15-minute edit limit, and records status."""

    def __init__(self, interaction: discord.Interaction, kind: str):
        self.i, self.guild_id, self.kind = interaction, interaction.guild_id, kind
        self.start = time.monotonic()
        self.last_edit = 0.0
        self.handed_off = False
        self.loop = asyncio.get_running_loop()
        admin._active_jobs[self.guild_id] = kind
        _status[self.guild_id] = {"kind": kind, "text": "starting", "started": time.time()}

    async def update(self, text: str, force: bool = False) -> None:
        if self.guild_id in _status:
            _status[self.guild_id]["text"] = text
        if self.handed_off:
            return
        now = time.monotonic()
        if now - self.start >= HANDOFF_SECONDS:
            self.handed_off = True
            await self._edit(text + "\n\n⏱ Reached Discord's 15-minute limit for updating this message. "
                             "I'll DM you the result when it's done; `/sb status` shows progress meanwhile.")
        elif force or now - self.last_edit >= EDIT_EVERY_SECONDS:
            self.last_edit = now
            await self._edit(text)

    def update_soon(self, text: str) -> None:
        """For callbacks from worker threads or sync code."""
        asyncio.run_coroutine_threadsafe(self.update(text), self.loop)

    async def finish(self, text: str) -> None:
        admin._active_jobs.pop(self.guild_id, None)
        _status.pop(self.guild_id, None)
        _last[self.guild_id] = (time.time(), text)
        if not self.handed_off:
            await self._edit(text)
            return
        try:
            await self.i.user.send(f"**{self.i.guild.name}** · `/sb {self.kind}`\n{text}"[:2000])
        except discord.HTTPException:
            pass                                    # DMs closed: /sb status still has it

    async def _edit(self, text: str) -> None:
        try:
            await self.i.edit_original_response(content=text[:2000], view=None, embeds=[])
        except discord.HTTPException as e:
            print(f"[SLASH] couldn't update reply: {e}")


class LogReporter(Reporter):
    """Progress for a job nobody is watching (the daily sync): the bot's log
    and /sb status, no Discord reply to edit."""

    def __init__(self, guild, kind: str):
        self.i, self.guild_id, self.kind, self.name = None, guild.id, kind, guild.name
        self.start = time.monotonic()
        self.last_edit = 0.0
        self.handed_off = False
        self.result = None
        self.loop = asyncio.get_running_loop()
        admin._active_jobs[self.guild_id] = kind
        _status[self.guild_id] = {"kind": kind, "text": "starting", "started": time.time()}

    async def update(self, text: str, force: bool = False) -> None:
        if self.guild_id in _status:
            _status[self.guild_id]["text"] = text
        now = time.monotonic()
        if force or now - self.last_edit >= 60:
            self.last_edit = now
            print(f"[AUTOSYNC] {self.name}: {text}")

    async def finish(self, text: str) -> None:
        admin._active_jobs.pop(self.guild_id, None)
        _status.pop(self.guild_id, None)
        _last[self.guild_id] = (time.time(), text)
        self.result = text
        print(f"[AUTOSYNC] {self.name}: {text}")


async def run_autosync(guild) -> str:
    """One server's daily sync: the /sb sync job on its included channels.
    Records and returns the result."""
    states = await asyncio.to_thread(_states, guild.id)
    chans = _sync_channels(guild, states)
    before = (await asyncio.to_thread(autosync.settings, guild.id))["last"] or ""
    if not chans:
        result = "nothing to sync: no included channels the bot can read"
        ownerlog.report(ownerlog.WARNING, "Daily sync is on, but there's nothing it can sync: "
                                          "no included channels the bot can read.", guild, key="autosync-empty")
    else:
        rep = LogReporter(guild, "autosync")
        await _index_job(rep, guild, chans)
        result = rep.result or "no result"
    if result.startswith("✅"):
        ownerlog.report(ownerlog.INFO, f"Daily sync: {result}", guild)
    elif result.startswith("❌") and before.startswith("❌"):
        ownerlog.report(ownerlog.ERROR, f"Daily sync failed twice in a row: {result}", guild, key="autosync-failed")
    await asyncio.to_thread(autosync.record, guild.id, result, not result.startswith(("❌", "⏳")))
    return result


def _sync_channels(guild, states: dict) -> list:
    """The included channels a sync can read; the owner log hears about the rest."""
    chans = []
    for c in guild.text_channels:
        if states.get(c.id, {}).get("state") != "included":
            continue
        if bot_can_read(c):
            chans.append(c)
        else:
            level, text, key = health.lost_access(c)
            ownerlog.report(level, text, guild, key)
    return chans


def _elapsed(start: float) -> str:
    s = int(time.monotonic() - start)
    return f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"


async def _index_job(rep: Reporter, guild, channels: list, *, rebuild: bool = False) -> None:
    """Fetch new messages from `channels`, then segment and index the server.
    Holds the server's job lock (joblock.py) throughout: if the console or a
    script is already indexing it, this stops at once and says so."""
    g, fetched, problems = guild.id, 0, []
    lock = JobLock(g)
    if not await asyncio.to_thread(lock.acquire):
        await rep.finish(BUSY_TEXT)
        return
    try:
        await asyncio.to_thread(_save_names, guild)
        for k, ch in enumerate(channels, 1):
            def cb(n, ch=ch, k=k, base=fetched):
                rep.update_soon(f"⏳ Fetching #{ch.name} ({k}/{len(channels)}): {base + n:,} messages so far…")
            n, problem = await fetch_channel(ch, g, progress_cb=cb)
            fetched += n
            if problem:
                problems.append(problem)
        await rep.update(f"⏳ Fetched {fetched:,} new messages. Finding conversations…", force=True)
        seg = await asyncio.to_thread(segment_guild, g, rebuild)

        def progress(stage, done, total):
            rep.update_soon(f"⏳ Fetched {fetched:,} new messages; {admin._seg_summary(seg)}. "
                            + (f"{stage.capitalize()} {done:,}/{total:,}…" if total else f"Writing {stage}…"))
        enriched = await asyncio.to_thread(enrich_guild, g, progress)
        await asyncio.to_thread(admin._touch_last_ingest, g)
        note = admin._unfinished_note(problems, enriched)
        if note:
            ownerlog.report(ownerlog.WARNING, f"{_job_name(rep.kind)} didn't finish: "
                            + "; ".join(problems + ([f"{enriched['unfinished']:,} conversations/digests failed "
                                                     "(Bedrock errors)"] if enriched.get("unfinished") else []))
                            + ". The next run picks it up.", guild, key=("unfinished", rep.kind))
        await rep.finish(f"{'⚠ Partly done' if note else '✅ Done'} in {_elapsed(rep.start)}: "
                         f"{fetched:,} new messages; {admin._seg_summary(seg)}; {admin._enrich_summary(enriched)}."
                         + note)
    except Exception as e:
        ownerlog.report(ownerlog.WARNING, f"{_job_name(rep.kind)} failed: {type(e).__name__}: {str(e)[:300]}",
                        guild, key=("failed", rep.kind))
        await rep.finish(f"❌ `/sb {rep.kind}` failed: `{str(e)[:300]}`\n"
                         "Run it again later; it picks up where it stopped.")
    finally:
        await asyncio.to_thread(lock.release)


def _job_name(kind: str) -> str:
    return "Daily sync" if kind == "autosync" else f"/sb {kind}"


def _save_names(guild) -> None:
    with get_conn() as conn:
        save_names(conn.cursor(), guild)


def _start(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ─── Shared checks and views ─────────────────────────────────────────────────

async def _say(i: discord.Interaction, text: str, **kw) -> None:
    if i.response.is_done():
        await i.edit_original_response(content=text, **kw)
    else:
        await i.response.send_message(text, ephemeral=True, **kw)


async def _refused(i: discord.Interaction, what: str, *, needs_setup: bool = True, changes: bool = True) -> bool:
    """Common refusals: not set up yet, locked by the operator, job running."""
    if needs_setup and admin._get_config(i.guild_id)[0] is None:
        await _say(i, "Set up first: `/sb enable` with your Q&A channel.")
        return True
    if changes and admin.is_locked(i.guild_id):
        await _say(i, f"🔒 `/sb {what}` is disabled: this server's data is managed by the bot's operator. "
                      "Questions, `/sb channels`, `stats` and `status` still work.")
        return True
    if changes and i.guild_id in admin._active_jobs:
        await _say(i, f"⚠ A `{admin._active_jobs[i.guild_id]}` job is already running; `/sb status` shows progress.")
        return True
    return False


class Confirm(discord.ui.View):
    """[Start] [Cancel] (or another label) for the admin who asked."""

    def __init__(self, owner_id: int, on_confirm, label: str = "Start", danger: bool = False):
        super().__init__(timeout=600)
        self.owner_id, self.on_confirm = owner_id, on_confirm
        self.go.label = label
        if danger:
            self.go.style = discord.ButtonStyle.danger

    async def interaction_check(self, i: discord.Interaction) -> bool:
        return i.user.id == self.owner_id

    @discord.ui.button(label="Start", style=discord.ButtonStyle.primary)
    async def go(self, i: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await self.on_confirm(i)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, i: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await i.response.edit_message(content="Cancelled; nothing changed.", view=None, embeds=[])


def _states(guild_id: int) -> dict[int, dict]:
    with get_conn() as conn:
        return channel_states(conn.cursor(), guild_id)


def _cursor(guild_id: int, channel_id: int) -> int | None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT last_message_id FROM ingest_cursors WHERE guild_id = %s AND channel_id = %s",
                    (guild_id, channel_id))
        row = cur.fetchone()
    return row[0] if row else None


def _wipe_date(removed_at) -> str:
    return f"{removed_at + timedelta(days=config.CHANNEL_REMOVED_WIPE_DAYS):%Y-%m-%d}"


# ─── Commands ────────────────────────────────────────────────────────────────

async def cmd_enable(i: discord.Interaction, channel: discord.TextChannel) -> None:
    await asyncio.to_thread(admin._set_qa_channel, i.guild_id, channel.id)

    def never():
        with get_conn() as conn:
            never_channel(conn.cursor(), i.guild_id, channel.id)
    await asyncio.to_thread(never)
    await _say(i, f"✅ Q&A channel: {channel.mention}. Members ask there with `?sb <question>`; "
                  "it's never indexed itself.\n\n"
                  "**Next steps** (nothing is indexed until you add channels):\n"
                  "1. Put channels that must never be indexed on the never list first, for safety: "
                  "`/sb never add` (mod chat, private channels).\n"
                  "2. Then `/sb add-all`, or `/sb add` for each channel you want indexed. "
                  "You'll see an estimate before anything starts.\n"
                  "`/sb channels` shows where everything stands.")


async def cmd_channels(i: discord.Interaction) -> None:
    states = await asyncio.to_thread(_states, i.guild_id)
    qa = admin._get_config(i.guild_id)[0]
    icons = {"included": "✅", "removed": "⏸", "never": "⛔", "not included": "➖"}
    lines, counts = [], {}
    for ch in sorted(i.guild.text_channels, key=lambda c: c.position):
        st = states.get(ch.id, {"state": "not included", "messages": 0, "removed_at": None})
        counts[st["state"]] = counts.get(st["state"], 0) + 1
        notes = []
        if ch.id == qa:
            notes.append("Q&A channel")
        if st["state"] == "removed":
            notes.append(f"removed; data auto-wiped {_wipe_date(st['removed_at'])}")
        if st["messages"]:
            notes.append(f"{st['messages']:,} messages stored")
        if not bot_can_read(ch):
            notes.append("🚫 bot can't read it")
        if is_private(ch):
            notes.append("🔒 private")
        lines.append(f"{icons[st['state']]} {ch.mention}" + (f" · {' · '.join(notes)}" if notes else ""))
    gone = [cid for cid, st in states.items() if st["messages"] and cid not in {c.id for c in i.guild.text_channels}]
    for cid in gone:
        lines.append(f"🗑 deleted channel {cid} · {states[cid]['messages']:,} messages stored "
                     "(ask the bot owner to wipe it)")
    head = (f"Indexing {counts.get('included', 0)} · removed {counts.get('removed', 0)} · "
            f"never {counts.get('never', 0)} · not included {counts.get('not included', 0)}\n"
            "✅ indexed  ⏸ removed (restorable)  ⛔ never  ➖ not included  🔒 private  🚫 bot can't read\n")
    chunks, cur = [], head
    for line in lines:
        if len(cur) + len(line) + 1 > _EMBED_CHARS:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    # one embed per message: Discord caps a message's embeds at 6,000 characters in total
    embeds = [discord.Embed(description=c) for c in chunks]
    await i.response.send_message(embeds=embeds[:1], ephemeral=True)
    for e in embeds[1:]:
        await i.followup.send(embeds=[e], ephemeral=True)


async def cmd_add(i: discord.Interaction, channel: discord.TextChannel) -> None:
    if await _refused(i, "add"):
        return
    st = (await asyncio.to_thread(_states, i.guild_id)).get(channel.id, {}).get("state")
    if st == "never":
        await _say(i, f"⛔ {channel.mention} is on the never list. Take it off with `/sb never remove` first.")
        return
    if st == "included":
        await _say(i, f"{channel.mention} is already indexed; `/sb sync` fetches its new messages.")
        return
    if not bot_can_read(channel):
        await _say(i, f"🚫 I can't read {channel.mention}. Give the bot View Channel and Read Message History "
                      "there, then try again.")
        return
    await i.response.defer(ephemeral=True, thinking=True)
    after = await asyncio.to_thread(_cursor, i.guild_id, channel.id) if st == "removed" else None
    e = await est.estimate_channel(channel, after)
    lines = []
    if st == "removed":
        lines.append(f"↩ Re-adding {channel.mention} restores what's already stored, without re-fetching it. "
                     "New since it was removed:")
    lines.append(est.describe(e, channel.mention))
    if is_private(channel):
        lines.append(f"🔒 {channel.mention} is private. Answers in the Q&A channel could reveal its content to "
                     "members who can't see it.")

    async def start(bi: discord.Interaction):
        def include():
            with get_conn() as conn:
                include_channel(conn.cursor(), i.guild_id, channel.id)
        await asyncio.to_thread(include)
        await bi.response.edit_message(content=f"⏳ Adding {channel.mention}…", view=None, embeds=[])
        _start(_index_job(Reporter(bi, "add"), i.guild, [channel]))

    await i.edit_original_response(content="\n\n".join(lines), view=Confirm(i.user.id, start, "Start"))


async def cmd_add_all(i: discord.Interaction) -> None:
    if await _refused(i, "add-all"):
        return
    states = await asyncio.to_thread(_states, i.guild_id)
    picked, private, unreadable = [], [], []
    for ch in sorted(i.guild.text_channels, key=lambda c: c.position):
        if states.get(ch.id, {}).get("state", "not included") != "not included":
            continue                                # included, removed or never: left as they are
        if not bot_can_read(ch):
            unreadable.append(ch)
        elif is_private(ch):
            private.append(ch)
        else:
            picked.append(ch)
    skipped = []
    if private:
        skipped.append("🔒 Private channels aren't added by add-all; add them one at a time if you want them: "
                       + ", ".join(c.mention for c in private))
    if unreadable:
        skipped.append(f"🚫 {len(unreadable)} channel(s) the bot can't read were skipped.")
    if not picked:
        await _say(i, "Nothing new to add: every channel is already indexed, removed, on the never list, "
                      "private or unreadable.\n" + "\n".join(skipped))
        return
    await i.response.defer(ephemeral=True, thinking=True)
    sem = asyncio.Semaphore(4)

    async def one(ch):
        async with sem:
            return await est.estimate_channel(ch, samples=6)
    estimates = await asyncio.gather(*(one(ch) for ch in picked))
    each = [f"• {ch.mention}: {'' if e['exact'] else '~'}{e['messages']:,} messages" for ch, e in zip(picked, estimates)]
    text = (f"Add these {len(picked)} channels (a snapshot: channels created later aren't added "
            "automatically)?\n" + "\n".join(each)[:1200] + "\n\n" + est.describe(est.total(estimates), "In total")
            + ("\n\n" + "\n".join(skipped) if skipped else ""))

    async def start(bi: discord.Interaction):
        def include():
            with get_conn() as conn:
                cur = conn.cursor()
                for ch in picked:
                    include_channel(cur, i.guild_id, ch.id)
        await asyncio.to_thread(include)
        await bi.response.edit_message(content=f"⏳ Adding {len(picked)} channels…", view=None, embeds=[])
        _start(_index_job(Reporter(bi, "add-all"), i.guild, picked))

    await i.edit_original_response(content=text[:2000], view=Confirm(i.user.id, start, f"Add {len(picked)} channels"))


async def cmd_remove(i: discord.Interaction, channel: discord.TextChannel) -> None:
    if await _refused(i, "remove"):
        return

    def remove():
        with get_conn() as conn:
            return remove_channel(conn.cursor(), i.guild_id, channel.id)
    when = await asyncio.to_thread(remove)
    if when is None:
        await _say(i, f"{channel.mention} isn't being indexed, so there's nothing to remove.")
        return
    await _say(i, f"⏸ Removed {channel.mention}. It won't be fetched any more, and answers won't use "
                  "anything from it from now on.\n"
                  f"Its stored data is kept until **{when:%Y-%m-%d}** so `/sb add` can restore it without "
                  "re-fetching; after that it's deleted automatically.\n"
                  f"To delete it now: `/sb wipe-channel` {channel.mention}.")


async def cmd_wipe_channel(i: discord.Interaction, channel: discord.TextChannel) -> None:
    if await _refused(i, "wipe-channel"):
        return
    st = (await asyncio.to_thread(_states, i.guild_id)).get(channel.id)
    if not st or (st["state"] in ("never", "not included") and not st["messages"]):
        await _say(i, f"Nothing is stored for {channel.mention}.")
        return
    if st["state"] == "included":
        await _say(i, f"{channel.mention} is still indexed. Remove it first with `/sb remove`, then wipe it.")
        return

    async def wipe(bi: discord.Interaction):
        def go():
            with JobLock(i.guild_id), get_conn() as conn:
                return wipe_channel(conn.cursor(), i.guild_id, channel.id)
        try:
            n = await asyncio.to_thread(go)
        except ServerBusy:
            await bi.response.edit_message(content=BUSY_TEXT, view=None)
            return
        await bi.response.edit_message(content=f"🗑 Wiped {channel.mention}: {n['messages']:,} messages and "
                                               f"{n['episodes']:,} conversations deleted.", view=None)

    await _say(i, f"Delete everything stored for {channel.mention} ({st['messages']:,} messages) now? "
                  "This can't be undone; adding it later fetches it from scratch.",
               view=Confirm(i.user.id, wipe, "Wipe", danger=True))


async def cmd_never_add(i: discord.Interaction, channel: discord.TextChannel) -> None:
    if await _refused(i, "never add", needs_setup=False):
        return

    def go():
        with get_conn() as conn:
            return never_channel(conn.cursor(), i.guild_id, channel.id)
    when = await asyncio.to_thread(go)
    text = f"⛔ {channel.mention} will never be indexed."
    if when:
        text += (f"\nIt was being indexed, so it's removed too: answers stop using it now, and its data is "
                 f"deleted on {when:%Y-%m-%d} (or now with `/sb wipe-channel`).")
    await _say(i, text)


async def cmd_never_remove(i: discord.Interaction, channel: discord.TextChannel) -> None:
    if await _refused(i, "never remove", needs_setup=False):
        return
    if channel.id == admin._get_config(i.guild_id)[0]:
        await _say(i, f"{channel.mention} is the Q&A channel; it's always on the never list.")
        return

    def go():
        with get_conn() as conn:
            return unnever_channel(conn.cursor(), i.guild_id, channel.id)
    if await asyncio.to_thread(go):
        await _say(i, f"{channel.mention} is off the never list. It isn't indexed unless you `/sb add` it.")
    else:
        await _say(i, f"{channel.mention} wasn't on the never list.")


async def cmd_stats(i: discord.Interaction) -> None:
    lines = await asyncio.to_thread(admin.stats_lines, i.guild_id)
    await _say(i, "\n".join(lines))


async def cmd_sensitive(i: discord.Interaction, setting: str | None) -> None:
    if setting in ("on", "off"):
        await asyncio.to_thread(admin._set_allow_sensitive, i.guild_id, setting == "on")
    state = "ON" if admin.get_allow_sensitive(i.guild_id) else "OFF"
    await _say(i, f"🔒 Sensitive topics are **{state}**.\n"
                  "When off, answers won't share members' private matters: health, job loss, money problems, "
                  "family emergencies, legal trouble, addiction. Openly celebrated news (new job, birthday) is "
                  "still fine.")


async def cmd_sync(i: discord.Interaction) -> None:
    if await _refused(i, "sync"):
        return
    states = await asyncio.to_thread(_states, i.guild_id)
    chans = _sync_channels(i.guild, states)
    if not chans:
        await _say(i, "No channels are being indexed yet: `/sb add` or `/sb add-all` first.")
        return
    await i.response.send_message(f"⏳ Syncing {len(chans)} channel(s)…", ephemeral=True)
    _start(_index_job(Reporter(i, "sync"), i.guild, chans))


async def cmd_rebuild(i: discord.Interaction) -> None:
    if await _refused(i, "rebuild"):
        return

    async def go(bi: discord.Interaction):
        await bi.response.edit_message(content="⏳ Rebuilding conversations from stored messages…", view=None)
        _start(_index_job(Reporter(bi, "rebuild"), i.guild, [], rebuild=True))

    await _say(i, "Re-cut every stored message into conversations and re-index them? Unchanged ones come from "
                  "cache, but on a big server this takes a while.", view=Confirm(i.user.id, go, "Rebuild"))


async def cmd_wipe(i: discord.Interaction) -> None:
    if await _refused(i, "wipe", needs_setup=False):
        return

    async def go(bi: discord.Interaction):
        def wipe():
            with JobLock(i.guild_id):
                admin._wipe_guild(i.guild_id)
        try:
            await asyncio.to_thread(wipe)
        except ServerBusy:
            await bi.response.edit_message(content=BUSY_TEXT, view=None)
            return
        await bi.response.edit_message(content="🗑 Wiped. Everything stored for this server is gone; "
                                               "`/sb enable` starts again.", view=None)

    await _say(i, "Delete **everything** stored for this server: all messages, conversations, settings and "
                  "channel choices? This can't be undone.", view=Confirm(i.user.id, go, "Wipe everything", danger=True))


async def cmd_autosync(i: discord.Interaction, hour: str | None) -> None:
    """Show the daily sync schedule; admins may set its hour (also on a locked
    server: it changes no data).  Only the bot owner turns it on or off."""
    if admin._get_config(i.guild_id)[0] is None:
        await _say(i, "Set up first: `/sb enable` with your Q&A channel.")
        return
    if hour is not None:
        await asyncio.to_thread(autosync.set_hour, i.guild_id, None if hour == "auto" else int(hour))
    text = await asyncio.to_thread(autosync.describe, i.guild_id, True)
    if not (await asyncio.to_thread(autosync.settings, i.guild_id))["on"]:
        text += "\nThe bot owner turns daily sync on; until then `/sb sync` updates by hand."
    await _say(i, ("✅ Saved. " if hour is not None else "") + text)


async def cmd_status(i: discord.Interaction) -> None:
    job = _status.get(i.guild_id)
    if job:
        mins = int((time.time() - job["started"]) // 60)
        await _say(i, f"`{job['kind']}` running for {mins} min:\n{job['text']}")
        return
    last = _last.get(i.guild_id)
    if last:
        await _say(i, f"No job running. Last one finished <t:{int(last[0])}:R>:\n{last[1]}"[:2000])
    else:
        await _say(i, "No job running.")


async def cmd_voice_show(i: discord.Interaction) -> None:
    note = admin.get_voice(i.guild_id)
    if not note:
        await _say(i, "Answers use the default voice (no voice note for this server). "
                      "`/sb voice regenerate` writes one from your server's chat.")
        return
    await _say(i, f"**Voice note** (how answers talk here):\n>>> {note}"[:2000])


def _server_emoji(guild) -> dict[str, str]:
    return {e.name: str(e) for e in getattr(guild, "emojis", []) if getattr(e, "available", True)}


async def cmd_voice_regenerate(i: discord.Interaction) -> None:
    if admin._get_config(i.guild_id)[0] is None:
        await _say(i, "Set up first: `/sb enable` with your Q&A channel.")
        return
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        r = await asyncio.to_thread(voice_gen.generate, i.guild_id, _server_emoji(i.guild))
    except Exception as e:
        print(f"[SLASH] voice regenerate failed guild={i.guild_id}: {type(e).__name__}: {e}")
        await i.edit_original_response(content="❌ Couldn't write a voice note just now; try again later.")
        return
    if "error" in r:
        await i.edit_original_response(content=f"Not yet: {r['error']}.")
        return
    note = r["note"]

    async def use(bi: discord.Interaction):
        await asyncio.to_thread(admin.set_voice, i.guild_id, note)
        await bi.response.edit_message(content="✅ Using the new voice note from the next question. "
                                               "`/sb voice edit` to adjust it.", view=None)

    await i.edit_original_response(
        content=(f"New voice note, written from {r['samples']} sampled conversations:\n>>> {note}")[:1900]
        + "\n\nUse it? (Your current note stays until you choose.)",
        view=Confirm(i.user.id, use, "Use this"))


class VoiceModal(discord.ui.Modal, title="Voice note"):
    """Edit the voice note in a pop-up form (Discord modal)."""

    def __init__(self, guild_id: int, current: str | None):
        super().__init__()
        self.guild_id = guild_id
        self.note = discord.ui.TextInput(label="How answers should talk on this server",
                                         style=discord.TextStyle.paragraph, default=current or "",
                                         max_length=4000, required=False)
        self.add_item(self.note)

    async def on_submit(self, i: discord.Interaction) -> None:
        text = (self.note.value or "").strip()
        await asyncio.to_thread(admin.set_voice, self.guild_id, text)
        await i.response.send_message("✅ Voice note saved." if text else
                                      "Voice note cleared: answers use the default voice.", ephemeral=True)


async def cmd_voice_edit(i: discord.Interaction) -> None:
    await i.response.send_modal(VoiceModal(i.guild_id, admin.get_voice(i.guild_id)))


async def cmd_voice_off(i: discord.Interaction) -> None:
    if not admin.get_voice(i.guild_id):
        await _say(i, "Already using the default voice.")
        return

    async def off(bi: discord.Interaction):
        await asyncio.to_thread(admin.set_voice, i.guild_id, None)
        await bi.response.edit_message(content="Voice note removed: answers use the default voice.", view=None)

    await _say(i, "Remove this server's voice note and go back to the default voice? "
                  "(`/sb voice show` first if you want a copy.)", view=Confirm(i.user.id, off, "Remove", danger=True))


# ─── Registration ────────────────────────────────────────────────────────────

sb = app_commands.Group(name="sb", description="Set up and manage the history bot (admins)",
                            guild_only=True, default_permissions=discord.Permissions(manage_guild=True))
never = app_commands.Group(name="never", description="Channels that must never be indexed", parent=sb)
voice = app_commands.Group(name="voice", description="How answers talk on this server", parent=sb)


@sb.command(name="enable", description="Set the Q&A channel (never indexed itself)")
@app_commands.describe(channel="Where members ask questions with ?sb")
async def _enable(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_enable(i, channel)


@sb.command(name="channels", description="Which channels are indexed, removed, never, or not included")
async def _channels(i: discord.Interaction):
    await cmd_channels(i)


@sb.command(name="add", description="Index a channel (shows an estimate first)")
@app_commands.describe(channel="Channel to index")
async def _add(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_add(i, channel)


@sb.command(name="add-all", description="Index every public channel not yet added (a snapshot)")
async def _add_all(i: discord.Interaction):
    await cmd_add_all(i)


@sb.command(name="remove", description="Stop indexing a channel; answers stop using it at once")
@app_commands.describe(channel="Channel to remove")
async def _remove(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_remove(i, channel)


@sb.command(name="wipe-channel", description="Delete a removed channel's stored data now")
@app_commands.describe(channel="A removed channel")
async def _wipe_channel(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_wipe_channel(i, channel)


@never.command(name="add", description="Never index this channel (removes it if it was indexed)")
@app_commands.describe(channel="Channel to keep out")
async def _never_add(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_never_add(i, channel)


@never.command(name="remove", description="Take a channel off the never list (doesn't add it)")
@app_commands.describe(channel="Channel to take off the never list")
async def _never_remove(i: discord.Interaction, channel: discord.TextChannel):
    await cmd_never_remove(i, channel)


@sb.command(name="stats", description="What's stored and searchable")
async def _stats(i: discord.Interaction):
    await cmd_stats(i)


@sb.command(name="sensitive", description="Let answers cover members' private matters (default off)")
async def _sensitive(i: discord.Interaction, setting: Literal["on", "off"] | None = None):
    await cmd_sensitive(i, setting)


@sb.command(name="sync", description="Fetch and index new messages from the indexed channels")
async def _sync(i: discord.Interaction):
    await cmd_sync(i)


@sb.command(name="rebuild", description="Re-cut and re-index all stored messages")
async def _rebuild(i: discord.Interaction):
    await cmd_rebuild(i)


@sb.command(name="wipe", description="Delete everything stored for this server")
async def _wipe(i: discord.Interaction):
    await cmd_wipe(i)


_HOUR_CHOICES = ([app_commands.Choice(name="auto: this server's quietest hour", value="auto")]
                 + [app_commands.Choice(name=f"{h:02d}:00 UTC", value=str(h)) for h in range(24)])


@sb.command(name="autosync", description="Daily sync: show the schedule, or change the hour it runs")
@app_commands.describe(hour="When to sync each day, in UTC (the reply shows it in your own time)")
@app_commands.choices(hour=_HOUR_CHOICES)
async def _autosync(i: discord.Interaction, hour: app_commands.Choice[str] | None = None):
    await cmd_autosync(i, hour.value if hour else None)


@sb.command(name="status", description="Progress of a running sync/add, or the last result")
async def _status_cmd(i: discord.Interaction):
    await cmd_status(i)


@voice.command(name="show", description="Show this server's voice note")
async def _voice_show(i: discord.Interaction):
    await cmd_voice_show(i)


@voice.command(name="regenerate", description="Write a new voice note from your server's chat (preview first)")
async def _voice_regenerate(i: discord.Interaction):
    await cmd_voice_regenerate(i)


@voice.command(name="edit", description="Edit the voice note in a form")
async def _voice_edit(i: discord.Interaction):
    await cmd_voice_edit(i)


@voice.command(name="off", description="Go back to the default voice")
async def _voice_off(i: discord.Interaction):
    await cmd_voice_off(i)
