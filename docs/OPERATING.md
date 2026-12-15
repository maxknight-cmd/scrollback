# Operating scrollback

The detail behind the [README](../README.md): restoring backups, the
console, the owner log, daily sync, limits, voice notes, indexing from a
shell, backups, upgrading, tuning and the data model.  How each flow works
internally, with diagrams, is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Contents

1. [Restore a backup](#restore-a-backup)
2. [Local-only mode](#local-only-mode)
3. [Owner log](#owner-log)
4. [Discord admin commands in detail](#discord-admin-commands-in-detail)
5. [Questions, follow-ups and failover](#questions-follow-ups-and-failover)
6. [The operator console](#the-operator-console)
7. [Limits, credits and the operator lock](#limits-credits-and-the-operator-lock)
8. [Voice notes](#voice-notes)
9. [Indexing from a shell](#indexing-from-a-shell)
10. [Backup and restore](#backup-and-restore)
11. [Upgrading](#upgrading)
12. [Tuning segmentation](#tuning-segmentation)
13. [Data model](#data-model)

## Restore a backup

```bash
python -m scrollback.backup list backups/<file>.zip -v      # what's in it
python -m scrollback.backup restore backups/<file>.zip      # into DB_NAME
```

This brings back the server's settings with its data: Q&A channel, never
list and included channels, voice note, sensitive toggle, daily limit and
operator lock.  If another copy of the bot already answers in that server,
give yours a different `BOT_COMMAND_PREFIX` (and Q&A channel) or both will
reply to every question.  More under [Backup and restore](#backup-and-restore).

## Local-only mode

Leave `DISCORD_BOT_TOKEN` empty and use the console over restored data:

```bash
python -m scrollback.cli                     # pick a server, then ask questions
```

Each answer prints the searches and conversations it used, token usage and
approximate cost.  Settings (`/sensitive`, `/voice`, `/lock`, `/limit`) and
re-indexing what's stored (`/rebuild`, the segmenter/embedder commands in
[Indexing from a shell](#indexing-from-a-shell)) work without Discord;
fetching new messages needs the token.  `/voice generate` works too but
can't offer the server's custom emoji.

## Owner log

The bot can report to one Discord channel that only you, the bot's owner,
read (server admins never see it).  Set it from the console, in any mode:

```
/log channel          pick a server, then a channel (warns if the bot can't post or everyone can see it)
/log owner            pick who's pinged, from that server's members
/log level warnings   errors | warnings (default) | all
/log test             post a test message (and ping)
/log off              stop posting;  /log shows the current settings
```

`/log owner` lists each member as display name, @username and ID, puts the
account that owns the bot application first, flags names that look like
another member's (look-alike letters, accents, punctuation), and asks you to
confirm before saving.  The settings are written to `.env`
(`LOG_CHANNEL_ID`, `OWNER_USER_ID`, `LOG_LEVEL`), not the database: they
belong to this install, so backups never carry them and a restored copy
elsewhere doesn't post to your channel.  The running bot picks up changes on
its next post, without a restart.

What's posted (each problem at most once a UTC day; the terminal gets every
occurrence):

| Level | You're pinged | What |
|---|---|---|
| error | yes | lost access to an indexed channel; can't post answers in the Q&A channel (the question doesn't count); the Q&A channel was deleted; the bot was removed from a server; housekeeping or the daily sync loop crashed; daily sync failed twice in a row |
| warning | no | the bot was added to a server; a sync didn't finish; a server reached its daily limit; a question failed; the backup model answered; an indexed channel was deleted; no Embed Links in the Q&A channel |
| info (`all` only) | no | each daily sync's result; removed channels wiped; cache rows expired; the bot started |

Every 6 hours the bot also checks each server: the Q&A channel's
permissions and that it can still read every indexed channel.  Posts name
servers and channels and give counts, never message text or member IDs.
Without a log channel, all of this goes only to the bot's terminal output.
The bot can't report that it has stopped: run it under a supervisor, and
consider an outside uptime check.

## Discord admin commands in detail

Admin commands are slash commands under `/sb`, visible to members with
Manage Server (changeable in Server Settings → Integrations).  Their replies
are ephemeral: only the admin who ran the command sees them, so channel
names, private ones included, never show up in public.  `?sb <admin word>`
just points to `/sb`.

```
/sb enable #ask-history   — Q&A channel (always on the never list)
/sb never add #mod-chat   — never index this (do this first, for safety); never remove
/sb add #general          — estimate (counted or sampled), then [Start] / [Cancel]
/sb add-all               — snapshot of every public channel the bot can read that isn't
                            added, removed or never; private channels are left to `add`
/sb channels              — ✅ indexed ⏸ removed ⛔ never ➖ not included, 🔒 private, 🚫 unreadable
/sb remove #memes         — stop fetching; answers stop using it at once; data kept 30 days
                            (CHANNEL_REMOVED_WIPE_DAYS) so `add` restores it, then auto-wiped
/sb wipe-channel #memes   — delete a removed channel's data now (asks to confirm)
/sb sync                  — fetch and index new messages from indexed channels
/sb rebuild               — re-cut and re-index everything stored (asks to confirm)
/sb stats | status        — counts and settings | progress of a running job, or the last result
/sb sensitive on|off      — let answers cover members' private matters (default off)
/sb voice show|regenerate|edit|off — how answers talk here (regenerate: from your chat)
/sb autosync [hour]       — daily sync schedule (in your own time); set its hour, or auto
/sb wipe                  — delete everything for the server (asks to confirm)
```

**Daily sync.**  The bot owner turns it on per server (console `/autosync on`;
off by default, since it's a recurring cost: roughly $0.10–0.20 a day for a
server with about 300 messages a day).  It runs `/sb sync` once a day at the
server's quietest hour, the middle of its quietest 3 hours over the last 90
days (10:00 UTC with too little history), or at an hour the owner
(`/autosync hour N`) or an admin (`/sb autosync`) sets.  Servers run one
after another, never alongside a sync an admin started; a failed run is
retried within the hour, then the next day.  Each sync re-opens the
conversation that was still going at the last one, so nothing is cut off.
It runs on locked servers too: the lock only stops admins.

**Long jobs** reply at once and edit that reply with progress.  Discord
allows edits for 15 minutes; near the limit the reply says so and the result
is sent to the admin by DM (and kept for `/sb status`).  Adding a
private (🔒) channel warns that answers in the Q&A channel could reveal its
content.  Threads aren't fetched yet.

## Questions, follow-ups and failover

Anyone can ask in the Q&A channel: `?sb what was that song someone posted in 2024?`
Answers come back as an embed (up to 4,096 characters, so most fit in one
message) with a footer on how they were researched; longer ones continue in
more embeds, and without Embed Links permission they fall back to plain text.

**Follow-ups.**  Reply to an answer with `?sb who else was there?` and the
bot builds on it: it gets the earlier question, answer, and the conversations
that answer used, so it can dig deeper instead of starting over (footer:
"follow-up").  Anyone can reply to any answer; replies to replies carry up
to three exchanges.  A question that isn't a reply gets the same member's
exchange from the last 10 minutes, marked as possibly unrelated.  Exchanges
are kept in the bot's memory only (an hour for replies) and never stored; a
reply to an answer it no longer remembers is rebuilt from the two Discord
messages, without the research.  Follow-ups count toward the daily limit.

**When the AI service is busy.**  Each Claude call retries with backoff
(`CLAUDE_MAX_RETRIES`).  If the answer model is still overloaded after a
couple of quick retries, the answer carries on with `FAILOVER_MODEL_ID`
(Opus 4.8 by default; footer: "backup model"), and new questions start on
it for `FAILOVER_COOLDOWN` seconds (2 minutes) before the main model is tried
again.  If that fails too, the member is told to try again in a few minutes,
and the question doesn't count toward the daily limit.  Costs in `/usage`
are estimated at Opus 5.5 prices whichever model answered.

## The operator console

```bash
python -m scrollback.cli [--guild <guild_id> | --global] [--db <name>]
```

Pick a server with the arrow keys (or **🌐 All servers**, global mode: an
overview of every server, usage, cache, daily sync schedules and
whole-database backups; `/guild` and `/global` switch), then ask questions.
Commands start with `/`: type `/` and a menu lists them with a one-line
description, narrowing as you type (Tab or the arrow keys pick, and it
suggests arguments such as `on|off`, `detailed` or channel names); `/help`
prints the list.  Lines can be edited with the arrow keys, and ↑/↓ recall
this session's lines.  History is kept in memory only, never written to
disk, since lines can be questions about members.  Ctrl+C clears the line;
Ctrl+D or `quit` exits.

## Limits, credits and the operator lock

`QA_DAILY_LIMIT` in `.env` caps questions per server per UTC day (0 =
unlimited); console `/limit N`, `/limit unlimited` or `/limit default`
overrides it for one server, immediately, and `/credit N` gives it N extra
questions for the rest of today (UTC; they lapse at midnight, `/credit
clear` removes them).  These are operator settings, not something server
admins can change.  Over the limit the bot only says "Daily questions
reached. Try again tomorrow.": it never shows the limit, how many are left,
or when it resets, so nobody can plan around it.  Every Discord question is
logged in `qa_usage` (server, member, time, tokens, seconds; not the
question text), and `/usage` shows questions, errors, speed and approximate
cost per server per day.

`/lock on` hands a server's data to the operator: in Discord, `sync`,
`rebuild`, `wipe`, `add`, `add-all`, `remove`, `wipe-channel` and `never`
are refused, while questions, `channels`, `stats` and the sensitive toggle
keep working.  Use it for servers you index from the backend, so a server
admin can't wipe the data or start a full-server fetch by accident.

## Voice notes

Each server can have a voice note: how its chat talks, appended to the
answer prompt within the shared rules.  It's written from the server's own
chat on demand only (`/sb voice regenerate` in Discord, with a preview
and a **Use this** button; console `/voice generate`): about 30 conversations sampled across
the indexed channels and the server's history, style statistics (message
length, lowercase, punctuation, slang, swearing), and the server's current
custom emoji by exact code, written by the answer model (about $0.10).  It never
names members and describes style only.  `/sb voice show | edit | off`:
edit opens a Discord form pre-filled with the note.  Console: `/voice`,
`/voice load FILE`, `/voice clear`, `/voice generate`.

## Indexing from a shell

The same pipeline `/sb sync` runs can be driven per channel from a
shell, without the bot (it logs in REST-only, so it's safe while the bot
runs).  Useful for history older than what's indexed, and for catching up a
locked server:

```bash
# new messages since the last fetch
python -m scrollback.ingest.fetcher --channel <CHANNEL_ID>
# older history, from a date back to where indexed history starts; rerunning
# the same command after a crash resumes where it stopped
python -m scrollback.ingest.fetcher --channel <CHANNEL_ID> --since 2024-01-01

python -m scrollback.ingest.segmenter --guild <GUILD_ID>              # new tail
python -m scrollback.ingest.segmenter --guild <GUILD_ID> --backfill   # only history older than what's segmented
python -m scrollback.ingest.segmenter --guild <GUILD_ID> --rerender   # refresh transcripts whose reply targets arrived
python -m scrollback.ingest.embedder --guild <GUILD_ID>               # summaries, embeddings, digests
```

All take `--db NAME`.  The console's `/sync` does the whole update for the
server you're on (fetch the included channels, segment, index), the same as
`/sb sync`.

**One job per server, and recovery.**  Every route that indexes or wipes a
server (admin commands, the daily sync, the console, these scripts) holds a
per-server lock in Postgres, so two can't run at once even from different
processes; the second is refused with a message.  The lock is released if a
process dies.  Each step records its progress in the database, so an
interrupted run loses nothing and the next one carries on: fetch cursors
move with every 200 stored messages, segmentation commits per channel, and
summaries, embeddings and digests are saved every 200 (digests: 50) as
they're made, so a crash re-pays for one chunk at most.

Indexing costs roughly $0.12–0.15 per 1,000 messages (Haiku boundaries +
summaries + digests, Titan embeddings); fetching is free but rate-limited
(about 100k messages per 20–30 minutes).  Haiku results (topic windows,
summaries) are cached per server by content hash, so re-running a step never
re-pays for unchanged input; embeddings are cheap enough to redo.

**Derivation cache.**  The cache is insurance for rebuilds, not data: every
result is also stored where it's used, and nothing reads the cache to answer
questions, so deleting rows only means a later rebuild pays again.  It's per
server: `/sb wipe` removes a server's rows and backups include them.
Set `CACHE_EXPIRE_DAYS` to delete rows unused for that many days (checked
every 6 hours by the bot; default 0 = never).  Console `/cache` shows rows,
size and last use per server; `/cache expire [DAYS]` deletes unused rows now.

## Backup and restore

```bash
python -m scrollback.backup backup                                  # every server
python -m scrollback.backup backup --guild <GUILD_ID> [--guild …]   # chosen servers only
python -m scrollback.backup list backups/<file>.zip [-v]             # -v: included/never channels, cursors, voice, settings, table sizes
python -m scrollback.backup restore backups/<file>.zip [--guild <GUILD_ID>] [--db NAME] [--replace] [--dry-run]
```

A bundle is one zip (manifest + a COPY dump per table) in `backups/`, which
is gitignored: bundles hold members' messages, so treat them like the
database.  Each server's derivation cache goes with it.  Restore runs in one
transaction, refuses a server that already has data unless `--replace`, and
renumbers episodes (rewriting digest citations) if their ids are taken in
the target.  The target needs the current schema (`infra/migrate.py`).
Console `/backup` saves the server you're on.  As a rough guide, a server
with several hundred thousand messages backs up in under a minute and
restores into an empty database in a few minutes.

`/sb wipe` and backups share one list of per-server tables
(`scrollback/guild_data.py`); a test fails if a table is added to the
schema without being added there.

## Upgrading

```bash
git pull
pip install -e ".[dev]"
python infra/migrate.py          # schema changes are additive and idempotent
# then restart the bot
```

## Tuning segmentation

All segmentation and burst thresholds are `SEG_*` / `BURST_*` settings in
`scrollback/config.py`, overridable from `.env`.  `SEG_METHOD=llm`
(default) cuts episodes where Haiku sees the topic change;
`SEG_METHOD=heuristic` uses gap/participant rules (free, much coarser — a
busy channel rarely goes quiet).  Re-segment without the bot:

```bash
python -m scrollback.ingest.segmenter --guild <guild_id> --rebuild [--db NAME]
python -m scrollback.ingest.embedder  --guild <guild_id>     # summaries, embeddings, digests (cached)
python -m scrollback.query.synthesis  --guild <guild_id> "question"
```

Rebuilding is cheap after the first run: topic windows and summaries are
cached per server by content hash, so only changed text costs a Haiku call
(unless `CACHE_EXPIRE_DAYS` has expired them).

## Data model

All DDL is in [`infra/schema.sql`](../infra/schema.sql).

- **messages** — raw Discord messages with all metadata (reactions, attachments, etc.).  `reply_to_id`
  only points within the same channel; a forward is stored as the copy members saw (`forwarded`),
  never as a link to the original, which may be in another server
- **ingest_cursors** — snowflake-based fetch position per channel
- **episodes** — conversation units; the primary retrieval unit.  Collapsed bot-game/spam
  bursts are episodes with `burst_type` set; `messages.episode_id` maps each message to its episode
- **episode_embeddings** — pgvector HNSW; keyword search uses `episodes.search_tsv` (transcript + summary)
- **digests** — week/month overviews per channel, citing episode ids; rebuilt only when inputs change
- **derivation_cache** — per server, Haiku topic windows and summaries by input hash (with last use), so
  re-segmentation doesn't re-pay
- **identities** / **identity_names** — one row per member with a permanent tag (u1, u2…);
  every display/user name seen and when, so transcripts show the name in use at the time
- **guild_config** — Q&A channel, last ingest, `allow_sensitive`, operator `locked`, `voice`,
  `qa_daily_limit`, today's operator credits (`qa_extra`, `qa_extra_day`); **blocked_channels** — the
  never list; **included_channels** — opt-in channels (`removed_at` set = removed, hidden from answers,
  auto-wiped after 30 days)
- **qa_usage** — one row per Discord question (member, time, status, tokens, seconds)
- **guilds** / **channels** — current names, for the console and logs
- **channel_profiles** — per-channel stats used to spot bot-game channels
- **claims**, **notable_moments** — early stubs, not yet used
