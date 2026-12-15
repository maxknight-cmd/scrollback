# scrollback

Your Discord server's lore master.  It reads the history of the channels you
choose, remembers every bit, feud and name change, and answers questions
about it in chat:

```
?sb who started the pineapple pizza war, and who won?
  ↪ replying to that answer: ?sb and who's still salty about it?
?sb what was the great emoji ban of 2024 actually about?
?sb how many times has someone said "trust me bro", and who's the worst offender?
?sb when did "skill issue" become a thing here, and who says it most?
?sb does the bot actually say gm back, or are we being ignored?
?sb who used to be called xX_ShadowSniper_Xx?
?sb what was the server like back in 2021?
```

Answers are researched, not guessed: the model searches the indexed
conversations, reads the ones that matter, checks week/month overviews and
runs exact counts in Postgres, then answers with links to the messages it
relied on.

## Features

- **Opt-in indexing.**  Nothing is fetched until an admin adds a channel, and
  a "never" list always wins.  Adding a channel shows an estimated message
  count and fetch time first.
- **Researched answers.**  Hybrid keyword + vector search with reranking,
  date filters, reading whole conversations and their neighbours, week/month
  digests for broad questions, and exact word/phrase counts per person and
  per year.
- **Follow-ups.**  Reply to an answer to dig deeper; the bot keeps the
  earlier question, answer and research.
- **Names over time.**  Members are tracked by Discord ID, so transcripts show
  the name someone used at the time and answers use their current one.
- **Per-server voice.**  An optional style note, written from the server's own
  chat, so answers sound like the place they're in.
- **Privacy defaults.**  Members' private matters (health, money, family,
  legal trouble…) stay out of answers unless an admin opts in; servers are
  strictly partitioned from each other.
- **Operator tools.**  A terminal console to ask questions and manage every
  server without Discord, daily question limits, a usage and cost log, an
  operator lock, daily sync, backups, and an owner log channel for problems.
- **Resumable, cached pipeline.**  Every step records progress, and LLM
  results are cached by content hash, so a crash or rebuild never re-pays for
  unchanged input.

## How it works

```
Discord ──fetch──▶ messages ──segment──▶ conversations ──summarize + embed──▶ search index
                                   (topic boundaries, Haiku)       (Haiku, Titan)      + week/month digests

?sb question ──▶ Claude researches with tools ──▶ answer with links
                  search · read conversation · timeline · count messages
```

- `scrollback/ingest/` — fetching, segmentation into conversations,
  summaries, embeddings and digests.  Runs without the bot online.
- `scrollback/query/` — retrieval, exact counts and answer synthesis.
  No Discord dependency.
- `scrollback/bot/` — the thin Discord layer: slash commands, questions,
  health checks.
- `scrollback/cli.py` — the operator console.

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) walks through each flow with
diagrams; [docs/OPERATING.md](docs/OPERATING.md) covers running it day to day.

## Requirements

- Python 3.12+
- Docker (for Postgres 17 with pgvector)
- An AWS account with Amazon Bedrock in `AWS_REGION`, with model access to:
  - Claude Opus 5.5 (answers) and Claude Opus 4.8 (fallback and failover)
  - Claude Haiku 4.5 (topic boundaries, summaries, digests)
  - Amazon Titan Text Embeddings v2
  - Cohere Rerank 3.5 (via the Bedrock Rerank API)

  Credentials come from the standard boto3 chain (`~/.aws/credentials`,
  `AWS_PROFILE`, or key environment variables).
- A Discord application with a bot token (optional: without one, the console
  works over data restored from a backup).

## Quick start

```bash
git clone https://github.com/maxknight-cmd/scrollback.git
cd scrollback

cp .env.example .env              # set DB_PASSWORD, AWS_REGION and DISCORD_BOT_TOKEN
docker compose up -d              # Postgres on 127.0.0.1:5433, data in ./data/postgres/
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python infra/migrate.py           # create the schema

python -m scrollback.bot.main  # run the bot
```

The database password is fixed when the database is first created; to change
it later, run `ALTER USER … PASSWORD` in Postgres as well as editing `.env`.

### Discord setup

In the [Developer Portal](https://discord.com/developers/applications):
create an application, add a bot, copy its token into `DISCORD_BOT_TOKEN`,
and turn on two **privileged intents**: Message Content and Server Members.
Invite it with the `bot` scope and permissions View Channels, Read Message
History and Send Messages (integer 68608):

```
https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=68608
```

The bot can only index and answer in channels it can see, so private
channels (including the Q&A channel, if private) need the bot or its role
added.

For anything beyond testing, run the bot under a supervisor that restarts it
(systemd, or a container with `restart: unless-stopped`), and back up
regularly: the index costs real money to build.

## Usage

### In Discord

Admins (Manage Server) use `/sb` slash commands; replies are visible only
to them.

```
/sb enable #ask-history   choose the Q&A channel
/sb never add #mod-chat   never index a channel (do this first)
/sb add #general          estimate, then fetch and index a channel
/sb add-all               add every public channel the bot can read
/sb channels              what's indexed, removed, never, unreadable
/sb sync                  fetch and index new messages
/sb stats | status        counts and settings | progress of a running job
/sb sensitive on|off      allow answers about members' private matters
/sb voice …               show, regenerate, edit or turn off the voice note
/sb remove | wipe-channel | rebuild | autosync | wipe
```

Then anyone can ask in the Q&A channel with `?sb <question>`, and reply to
an answer with `?sb <follow-up>`.

### From the console

```bash
python -m scrollback.cli [--guild <guild_id> | --global]
```

Pick a server, then type questions.  Commands start with `/` (type `/` for a
menu, `/help` for the list): settings, limits and credits, usage and cost,
sync and rebuild, backups, the owner log and more.  It works without a
Discord token over restored data.

### Backup and restore

```bash
python -m scrollback.backup backup [--guild <GUILD_ID>]
python -m scrollback.backup restore backups/<file>.zip [--replace] [--dry-run]
```

Bundles hold members' messages: treat them like the database.

See [docs/OPERATING.md](docs/OPERATING.md) for every command, the owner log,
daily sync, limits, voice notes, indexing from a shell and tuning.

## Configuration

All settings come from `.env`; [`.env.example`](.env.example) lists the main
ones with comments, and [`scrollback/config.py`](scrollback/config.py)
has every setting and default.  The most useful:

| Setting | What it does |
|---|---|
| `DB_*` | Postgres connection (also read by `docker compose`) |
| `AWS_REGION`, `CLAUDE_MODEL_ID`, `SUMMARY_MODEL_ID`, `FALLBACK_MODEL_ID` | Bedrock region and models |
| `DISCORD_BOT_TOKEN`, `BOT_COMMAND_PREFIX` | Bot token (empty = console only) and question prefix (`?sb`) |
| `QA_DAILY_LIMIT` | Questions per server per UTC day (0 = unlimited) |
| `QA_EFFORT`, `QA_MAX_TOOL_CALLS` | How hard the answer model researches |
| `LOG_CHANNEL_ID`, `OWNER_USER_ID`, `LOG_LEVEL` | The owner log (set from the console's `/log`) |
| `SEG_*`, `BURST_*`, `RETRIEVAL_*` | Segmentation, bot-game detection and retrieval tuning |

## Costs

Approximate, at Bedrock list prices:

- **Indexing:** about $0.12–0.15 per 1,000 messages (Haiku topic boundaries,
  summaries and digests; Titan embeddings).  Fetching is free but
  rate-limited by Discord (about 100k messages per 20–30 minutes).
- **Questions:** about $0.12 each with Opus 5.5.
- **Daily sync:** roughly $0.10–0.20 a day for a server with about 300 messages a day.

## Privacy

- Only channels an admin added are fetched, and the never list always wins.
- By default, answers won't share members' private matters; admins can opt
  in with `/sb sensitive on`.
- Every search, read, count and digest is filtered to the asking server and
  its usable channels (tested in `tests/test_partition.py`).
- Stored per server: messages and metadata, member IDs and the names they
  used over time, derived transcripts, summaries, embeddings and digests,
  and a log of questions asked (member ID, time, tokens; not the question
  text).  Message text is sent to AWS Bedrock in `AWS_REGION`.

**Known limitations:**
- backup bundles are copies outside the database: delete them too
- removing the bot from a server deletes nothing (the owner log reports it)
- messages edited or deleted on Discord after they were fetched stay in the
  index as they were
- no per-member opt-out or erasure command yet
- threads aren't fetched yet

## Design notes

- **Raw chat stays the evidence.**  GroupMemBench (2026), a benchmark for
  multi-party chat memory, found plain keyword search over raw messages beat
  most "agent memory" systems; fact extraction and graph building lose
  who-said-what and threads.  Machine-written topic labels also tend to
  state jokes as fact.
- **Topic segments are the retrieval unit** (SeCom, ICLR 2025).  A busy
  channel never goes quiet, so time gaps can't find topics; Haiku can.
- **The answering model researches**, the way coding agents search code:
  hybrid search, opening conversations, timeline digests, and exact counts,
  where the model lists spellings and variants and Postgres counts.
- **Digests give a zoom level** for broad questions (TiMem, BEAM — ICLR 2026).

## Development

```bash
pip install -e ".[dev]"
pytest
```

Tests use a separate `<DB_NAME>_test` database on the same Postgres
(connection settings from `.env`), created fresh from `infra/schema.sql`
for each run.  Bedrock and Discord are faked.

## License

[MIT](LICENSE)
