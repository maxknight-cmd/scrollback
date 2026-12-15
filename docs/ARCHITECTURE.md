# Architecture

How scrollback works, for bot owners running their own instance. Each
section has a diagram and the files that implement it. Setup and commands
are in the [README](../README.md) and [OPERATING.md](OPERATING.md).

Current as of 2026-10-12. The diagrams are maintained by hand: if one
disagrees with the code, the code is right.

1. [System overview](#1-system-overview)
2. [Answering a question](#2-answering-a-question)
3. [Hybrid search](#3-hybrid-search)
4. [Indexing pipeline](#4-indexing-pipeline)
5. [Follow-up questions](#5-follow-up-questions)
6. [Retries and model failover](#6-retries-and-model-failover)
7. [Daily limit and credits](#7-daily-limit-and-credits)
8. [Channel lifecycle](#8-channel-lifecycle)
9. [Long admin jobs](#9-long-admin-jobs)
10. [Owner log](#10-owner-log)
11. [Data model](#11-data-model)

## 1. System overview

One Python process runs the Discord bot. It hands questions to the query
layer and indexing jobs to the ingest layer; neither of those knows about
Discord beyond the fetcher. All state is in one Postgres database (with
pgvector). All AI calls go to AWS Bedrock. The operator console and the
backend scripts use the same layers without the bot.

Servers share the database but never each other's data: every query that
can feed an answer filters by the asking server (and its usable channels),
a conversation id from another server is refused, and stored message
references are never followed outside their own channel.
`tests/test_partition.py` plants a cross-server reference to check this.

```mermaid
flowchart LR
    subgraph Discord
        Members["Members<br/>?sb question"]
        Admins["Server admins<br/>/sb commands"]
    end

    subgraph Bot["Bot process (bot/)"]
        Main["main.py<br/>events and routing"]
        User["user.py<br/>questions"]
        Slash["slash.py<br/>admin commands"]
    end

    subgraph Layers["Shared layers"]
        Query["query/<br/>search, research, answer"]
        Ingest["ingest/<br/>fetch, segment, summarize, embed"]
    end

    Operator["Operator console<br/>cli.py, backup.py,<br/>ingest scripts"]

    DB[("Postgres + pgvector<br/>messages, conversations,<br/>embeddings, digests, settings")]

    subgraph AWS["AWS Bedrock"]
        Opus["Claude Opus 5.5<br/>answers"]
        Haiku["Claude Haiku 4.5<br/>topics, summaries, digests"]
        Titan["Titan v2<br/>embeddings"]
        Cohere["Cohere Rerank 3.5"]
    end

    Members --> Main --> User --> Query
    Admins --> Main --> Slash --> Ingest
    Operator --> Query
    Operator --> Ingest
    Ingest -- "fetch history" --> Discord
    Query --> DB
    Ingest --> DB
    Query --> Opus
    Query --> Titan
    Query --> Cohere
    Ingest --> Haiku
    Ingest --> Titan
```

Files: `bot/main.py`, `bot/user.py`, `bot/slash.py`, `query/`, `ingest/`,
`cli.py`, `backup.py`, `bedrock.py`, `db.py`.

## 2. Answering a question

A question is only answered in the server's Q&A channel. It takes a slot
from the daily limit first, so a burst of questions can't slip past it. The
answer model doesn't get a fixed context: it gets a first search's results
and then researches with tools, the way a coding agent searches a codebase,
until it's ready or hits `QA_MAX_TOOL_CALLS`. An answer that comes back
empty gets one more try with tools off before the bot gives up.

```mermaid
flowchart TD
    Msg["Message in Discord"] --> IsBot{"From a bot?"}
    IsBot -- yes --> Ignore["Ignore"]
    IsBot -- no --> Names["Record the author's current names"]
    Names --> Prefix{"Starts with ?sb"}
    Prefix -- no --> Ignore
    Prefix -- yes --> Admin{"Admin word or help?"}
    Admin -- yes --> Hint["Reply: use /sb"]
    Admin -- no --> QA{"In the Q&A channel?"}
    QA -- no --> Ignore
    QA -- yes --> Reserve{"Daily limit:<br/>take a slot"}
    Reserve -- "limit reached" --> Full["Reply: Daily questions reached.<br/>Try again tomorrow."]
    Reserve -- ok --> Earlier["Look up an earlier exchange<br/>(see 5. Follow-ups)"]
    Earlier --> First["First search with the question<br/>(see 3. Hybrid search)"]
    First --> Loop

    subgraph Loop["Research loop"]
        Model["Answer model reads everything so far"] --> Tool{"Calls a tool?"}
        Tool -- yes --> Run["Run it: search_history, read_episode,<br/>timeline, count_messages, activity"]
        Run --> Cap{"Tool calls<br/>at QA_MAX_TOOL_CALLS?"}
        Cap -- no --> Model
        Cap -- yes --> Force["Next call: tools off,<br/>answer with what you have"]
        Force --> Model
    end

    Tool -- no --> Empty{"Answer text empty?"}
    Empty -- yes --> Nudge["Ask once more, tools off"]
    Nudge --> Send
    Empty -- no --> Send["Send as embeds, 4,096 chars each<br/>footer: how it was researched"]
    Send --> Log["Log usage: tokens, seconds"]
    Log --> Remember["Remember the exchange in memory<br/>for follow-ups"]

    Loop -. "service busy after retries<br/>and failover" .-> Busy["Reply: AI service overloaded,<br/>try again in a few minutes.<br/>Slot given back."]
    Loop -. "any other error" .-> Err["Reply: something went wrong.<br/>Slot given back."]
```

The system prompt is shared, plus two per-server parts: the server's voice
note (how its chat talks), and the privacy rule against discussing members'
private matters, which is left out only if the server's admin turned
sensitive topics on. If the model refuses on policy grounds, the request is
retried on `FALLBACK_MODEL_ID`.

Files: `bot/main.py` (`on_message`), `bot/user.py` (`handle_question`),
`query/synthesis.py` (`answer`, `SYSTEM`, `TOOLS`), `query/counts.py`
(`count_messages`, `activity`), `query/usage.py`.

## 3. Hybrid search

Every search combines meaning and exact words: meaning finds "that night
everyone got food poisoning" from a question about "being sick after the
meetup"; exact words find names, in-jokes and terms that embeddings blur.
The two ranked lists are fused, then a reranker orders the candidates
against the query. For "when did this first come up" the model asks for
date order instead, which returns conversations containing all the query's
words, oldest or newest first.

```mermaid
flowchart TD
    Q["Query, optional after / before dates,<br/>order: relevance, oldest or newest"] --> Order{"Order"}

    Order -- relevance --> Embed["Embed the query<br/>(Titan v2)"]
    Embed --> Dense["Meaning search: nearest conversation<br/>embeddings (pgvector), top 40"]
    Q --> Sparse["Keyword search: any of the query's words<br/>in transcript + summary (Postgres full text), top 40"]
    Dense --> Fuse["Reciprocal rank fusion"]
    Sparse --> Fuse
    Fuse --> Rerank["Rerank against the query<br/>(Cohere Rerank 3.5), keep 15"]
    Rerank -. "rerank fails" .-> Fused["Use the fused order"]

    Order -- "oldest / newest" --> ByDate["Conversations containing every word<br/>(quoted phrases supported), sorted by date"]

    Rerank --> Excerpts
    Fused --> Excerpts
    ByDate --> Excerpts
    Excerpts["Compact excerpts: summary + matching lines,<br/>short conversations whole, people listed by current name"]
    Excerpts --> Budget{"Within the question's<br/>RETRIEVAL_MAX_CHARS budget?"}
    Budget -- yes --> Shown["Shown to the model with ids it can open<br/>with read_episode"]
    Budget -- no --> Omitted["Rest omitted:<br/>excerpt budget used up"]
```

Only channels that are included and not on the never list are searched (see
8. Channel lifecycle).

Files: `query/retrieval.py` (`retrieve`, `read_episode`),
`query/synthesis.py` (`_format_results`), `bedrock.py`.

## 4. Indexing pipeline

History is fetched from Discord, cut into conversations, summarized,
embedded and digested. Haiku results (topic windows, summaries) are cached
per server in `derivation_cache` by a hash of their input and prompt, so
re-running any step, or rebuilding after a change, only pays for text that
actually changed. Embeddings aren't cached: Titan is cheap enough to redo.
Results are saved in chunks as they're made (200 summaries or embeddings, 50
digests), so a crash re-pays for one chunk at most. Only one job indexes a
server at a time, across processes (section 9).
Nothing reads the cache to answer questions; it's rebuild insurance, wiped
and backed up with its server, and optionally expired (`CACHE_EXPIRE_DAYS`). Each step resumes
where it stopped: an interrupted run is picked up by the next.

```mermaid
flowchart TD
    subgraph Fetch["Fetch (ingest/fetcher.py)"]
        Chans["Channels to fetch: included,<br/>not on the never list"] --> Cursor{"New or older history?"}
        Cursor -- new --> Fwd["Forward from the channel's cursor"]
        Cursor -- "older (backfill)" --> Back["From a chosen date up to where<br/>stored history starts; resumes after a crash"]
        Fwd --> Store["Store messages and authors' names.<br/>Forwards: the copy members saw.<br/>Retry Discord 5xx"]
        Back --> Store
    end

    subgraph Segment["Segment (ingest/segmenter.py)"]
        Bursts["Collapse bot games and spam runs<br/>into one record each (burst_detector.py)"]
        Topics["Haiku marks where the topic changes,<br/>windows in parallel (topic_boundaries.py)"]
        Cuts["Safety cuts: long gaps, size cap.<br/>Merge tiny fragments"]
        Reopen["Replies to old messages link back<br/>to the earlier conversation"]
        Bursts --> Topics --> Cuts --> Reopen
    end

    subgraph Enrich["Enrich (ingest/embedder.py, digests.py)"]
        Sum["Summarize each conversation (Haiku)"]
        Emb["Embed summary + transcript (Titan v2)"]
        Dig["Weekly digests, then monthly digests,<br/>citing conversation ids (Haiku)"]
        Sum --> Emb --> Dig
    end

    Store --> Bursts
    Reopen --> Episodes[("Conversations<br/>(episodes table)")]
    Episodes --> Sum
    Dig --> Done["Searchable"]

    Cache[("derivation_cache<br/>per server, by input hash")] <-.-> Topics
    Cache <-.-> Sum
```

Digests: a month too big for one prompt is written from its weekly digests,
and any period still too big is digested in parts and merged, so no server
is too busy to digest. Past periods are written once; only the current week
and month change on a sync.

Costs measured on a busy server: about $0.12–0.15 per 1,000 messages indexed,
mostly Haiku. Fetching is free but rate-limited by Discord.

Runs from `/sb add` and `/sb sync` (section 9), or per step from a
shell: `python -m scrollback.ingest.fetcher`, `.segmenter`, `.embedder`.

Files: `ingest/fetcher.py`, `ingest/segmenter.py`, `ingest/burst_detector.py`,
`ingest/topic_boundaries.py`, `ingest/embedder.py`, `ingest/digests.py`,
`ingest/cache.py`.

## 5. Follow-up questions

A question that replies to one of the bot's answers builds on it: the model
gets the earlier question, answer, and what that answer searched and read,
so it can dig deeper instead of starting over. Exchanges are kept in the
bot's memory only, never in the database, so they're not in backups and
there's nothing to wipe.

```mermaid
flowchart TD
    Q["?sb question"] --> Reply{"A Discord reply<br/>to another message?"}
    Reply -- yes --> Known{"A remembered answer?<br/>(kept 1 hour)"}
    Known -- yes --> Chain["That exchange, plus the ones it<br/>followed up: up to 3, oldest first"]
    Known -- no --> Fetch{"The replied-to message<br/>is from the bot?"}
    Fetch -- yes --> Rebuild["Rebuild from Discord: its answer text<br/>and the question it replied to<br/>(no research details)"]
    Fetch -- no --> Recent
    Reply -- no --> Recent{"Same member asked within<br/>the last 10 minutes?"}
    Recent -- yes --> Soft["That one exchange,<br/>marked as possibly unrelated"]
    Recent -- no --> None["No earlier exchange"]

    Chain --> Firm["Follow-up: first search uses<br/>earlier question + new question.<br/>Footer: follow-up"]
    Rebuild --> Firm
    Firm --> Answer["Answer (section 2)"]
    Soft --> Answer
    None --> Answer
    Answer --> Store["Remember: each message of the answer<br/>-> this exchange and its chain"]
```

Anyone can follow up on any answer. A failure while looking up the earlier
exchange never blocks the question; it's answered without it. Follow-ups
count toward the daily limit like any question.

Files: `bot/followups.py`, `bot/user.py` (`_earlier`, `_from_discord`),
`query/synthesis.py` (`Exchange`, `_format_earlier`).

## 6. Retries and model failover

AI services get overloaded for minutes at a time. Every Claude call retries
with backoff. For answers, the main model gets only a couple of quick
retries before the call moves to the failover model, and new questions
start there for a while, so nobody waits through retries during an outage.
Switching models mid-answer is safe: the failover model doesn't read the
main model's earlier reasoning, but keeps everything it found.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Main
    Main: Main model (CLAUDE_MODEL_ID)
    Failover: Failover model (FAILOVER_MODEL_ID)
    Resting: Main model resting

    Main --> Main: busy, quick retry (2)
    Main --> Failover: still busy
    Failover --> Failover: busy, retry with backoff (CLAUDE_MAX_RETRIES)
    Failover --> Busy: still busy
    Busy: Member told to try again later

    Failover --> Resting: rest of this answer stays on failover
    Resting --> Resting: new questions start on failover
    Resting --> Main: after FAILOVER_COOLDOWN (120 s)
```

"Busy" means overloaded, rate-limited, a server error or a connection
failure. Other errors (a bad request, for example) don't fail over. An
answer written by the failover model says "backup model" in its footer.
Indexing calls retry but don't fail over.

Files: `query/synthesis.py` (`answer`, `_primary_resting`), `bedrock.py`
(`BUSY_ERRORS`, `claude`), `bot/user.py` (`_service_busy`), settings in
`config.py`.

## 7. Daily limit and credits

The bot owner caps questions per server per UTC day. Each question takes a
slot before it's answered, under a per-server lock, so simultaneous
questions can't overrun the limit. A question that fails gives its slot
back. The owner can top up a server for the rest of the day with credits.

```mermaid
flowchart TD
    Q["Question"] --> Lock["Per-server lock"]
    Lock --> Limit["Today's limit = server's limit<br/>(or QA_DAILY_LIMIT)<br/>+ credits granted today"]
    Limit --> Unl{"Unlimited (0)?"}
    Unl -- yes --> Take
    Unl -- no --> Used{"Questions today<br/>(answered or pending)<br/>below today's limit?"}
    Used -- yes --> Take["Take a slot: pending row in qa_usage"]
    Used -- no --> Full["Reply only: Daily questions reached.<br/>Try again tomorrow.<br/>(no count, no reset time)"]
    Take --> Ans{"Answered?"}
    Ans -- yes --> Answered["Row: answered, tokens, seconds"]
    Ans -- "error or busy" --> Freed["Row: error.<br/>Doesn't count: slot given back"]

    Owner["Bot owner console"] -. "/limit N | unlimited | default" .-> Limit
    Owner -. "/credit N: extra for today,<br/>lapse at 00:00 UTC" .-> Limit
```

Members never see the limit or the count. Server admins see them in
`/sb stats`; the owner sees every server in console `/usage`, with
errors, speed and approximate cost per day.

Files: `query/usage.py`, `bot/user.py`, `cli.py` (`/limit`, `/credit`,
`/usage`).

## 8. Channel lifecycle

Channels are opt-in: nothing is fetched until an admin adds it. The never
list always wins: a channel on it can't be added, and putting an included
channel on it removes the channel too. A removed channel disappears from
answers at once but keeps its data for a grace period, so adding it back is
free.

```mermaid
stateDiagram-v2
    [*] --> NotIncluded
    NotIncluded: Not included
    Included: Included (fetched, searchable)
    Removed: Removed (hidden from answers, data kept)
    Never: Never list (never fetched)

    NotIncluded --> Included: /sb add (estimate, then Start)
    Included --> Removed: /sb remove
    Removed --> Included: /sb add (restored, fetch resumes)
    Removed --> NotIncluded: /sb wipe-channel, or auto-wipe after 30 days
    NotIncluded --> Never: /sb never add
    Included --> Never: /sb never add (removes it too)
    Never --> NotIncluded: /sb never remove
```

The Q&A channel goes on the never list when it's set with
`/sb enable`. An auto-wipe check runs every 6 hours
(`CHANNEL_REMOVED_WIPE_DAYS`, default 30). On a server the bot owner has
locked (console `/lock on`), every command that fetches, deletes or changes
channels is refused in Discord: `add`, `add-all`, `remove`, `wipe-channel`,
`never`, `sync`, `rebuild` and `wipe`. Questions, `channels`, `stats` and
the sensitive toggle keep working.

Files: `guild_data.py` (`include_channel`, `remove_channel`,
`never_channel`, `expire_removed_channels`, `answerable_channel_sql`),
`bot/slash.py`, `bot/main.py` (`_housekeeping_loop`).

## 9. Long admin jobs

Indexing a channel can take hours, but Discord only lets a bot edit its
reply to a slash command for 15 minutes. The job replies at once, edits
that reply with progress, and near the limit says it will continue by DM.
One job runs per server at a time, whoever starts it: syncs, rebuilds and
wipes from the bot, the console (`/sync`, `/rebuild`) and the ingest scripts
all take the server's lock in Postgres (`ingest/joblock.py`), and a second one
is refused with a message. The lock is released if a process dies.

The daily sync (`bot/autosync.py`, opt-in per server by the bot owner) runs
the same job with no reply to edit: progress goes to the log and
`/sb status`. The bot checks every 5 minutes for servers whose hour has
come (the server's quietest hour unless one is set) and runs them one after
another; a failed run stays due and is retried.

```mermaid
sequenceDiagram
    actor Admin
    participant D as Discord
    participant B as Bot (slash.py)
    participant P as Pipeline (ingest/)

    Admin->>D: /sb add #channel
    D->>B: interaction
    B->>D: estimate (ephemeral): about N messages, time to fetch and index
    Admin->>D: Start
    B->>P: fetch, segment, summarize, embed, digest
    loop every 5 s while running
        P-->>B: progress
        B->>D: edit the reply: stage, done / total
    end
    alt still running at 14 minutes
        B->>D: edit: reached Discord's 15-minute limit, will DM you
        P-->>B: finished
        B->>Admin: DM with the result
    else finished in time
        P-->>B: finished
        B->>D: edit: result, anything unfinished to retry
    end
    Note over B: /sb status shows progress or the last result at any time
```

If a fetch or a model call fails part-way, the result says what didn't
finish; running `/sb sync` again picks up where it stopped without
repeating or re-paying for finished work.

Files: `bot/slash.py` (`Reporter`, `LogReporter`, `_index_job`, `run_autosync`), `bot/autosync.py`,
`bot/main.py` (`_autosync_loop`), `ingest/fetcher.py`,
`ingest/estimate.py`, `ingest/embedder.py` (`enrich_guild`).

## 10. Owner log

Problems from every server go to one Discord channel that only the bot's
owner reads (server admins never see it). Anything in the bot calls
`ownerlog.report(level, text, server, key)`. The terminal always gets the
line. The channel gets it if the level is at or above `LOG_LEVEL`, and an
error or warning only once a UTC day per `key`, so a broken channel doesn't
post every few minutes. Errors ping `OWNER_USER_ID`.

The settings live in `.env`, not the database: they belong to this install,
so backups never carry them. The console's `/log` writes them (in place,
keeping the rest of the file), and the bot re-reads them when the file's
modified time changes, so no restart is needed.

```mermaid
flowchart LR
    Q["Questions<br/>(user.py)"] --> R
    J["Syncs and daily sync<br/>(slash.py)"] --> R
    H["Every 6 hours:<br/>permission checks (health.py),<br/>wipes, cache expiry"] --> R
    E["Server joined / removed,<br/>loops crashing (main.py)"] --> R
    R["ownerlog.report"] --> T["Terminal: every line"]
    R --> L{"at or above LOG_LEVEL,<br/>and not already posted<br/>today (errors, warnings)?"}
    L -- no --> X["Not posted"]
    L -- yes --> C["Log channel post"]
    C --> P{"error, and<br/>OWNER_USER_ID set?"}
    P -- yes --> Ping["Owner pinged"]
    ENV[".env: LOG_CHANNEL_ID,<br/>OWNER_USER_ID, LOG_LEVEL"] -. re-read when it changes .-> R
    CLI["Console /log"] -- writes --> ENV
```

[OPERATING.md](OPERATING.md#owner-log) lists what each level covers.
Posts name servers and channels and give counts, never message text or
member IDs.

Files: `ownerlog.py`, `envfile.py`, `bot/health.py`, `bot/main.py` (`_check_servers`,
`on_guild_join`, `on_guild_remove`), `cli.py` (`/log`).

## 11. Data model

One Postgres database holds every server. Each table has a `guild_id`
column (or reaches one through its episode), and every query that can
feed an answer filters on it, so servers never see each other's data.
Backups and `/sb wipe` use the same per-server table list
(`guild_data.py`).

The tables fall into three groups: what was fetched from Discord, the
search index derived from it, and settings and usage. Solid lines are
foreign keys in the schema; dotted lines are links by Discord ID (or, for
digests, episode ids cited in the text) that the code keeps rather than the
schema. The boxes show only the columns that link tables or explain
behaviour; all DDL is in [`infra/schema.sql`](../infra/schema.sql).

```mermaid
erDiagram
    guilds ||..o{ channels : "has"
    guilds ||..o| guild_config : "settings"
    guilds ||..o{ identities : "members"
    guilds ||..o{ qa_usage : "questions asked"
    guilds ||..o{ derivation_cache : "cached Haiku results"
    identities ||..o{ identity_names : "names over time"
    identities ||..o{ messages : "writes"
    channels ||..o{ messages : "contains"
    channels ||..o| ingest_cursors : "fetch position"
    channels ||..o| included_channels : "opt-in"
    channels ||..o| blocked_channels : "never list"
    channels ||..o| channel_profiles : "stats"
    channels ||..o{ episodes : "segmented into"
    channels ||..o{ digests : "week / month"
    episodes |o--o{ messages : "groups"
    episodes |o--o{ episodes : "continues"
    episodes ||--o| episode_embeddings : "vector"
    digests }o..o{ episodes : "cites"

    guilds {
        bigint guild_id PK
        text name
    }
    channels {
        bigint channel_id PK
        bigint guild_id
        text name
    }
    guild_config {
        bigint guild_id PK
        bigint qa_channel_id "the Q&A channel"
        boolean allow_sensitive
        boolean locked "operator lock"
        text voice
        int qa_daily_limit
        boolean autosync
    }
    identities {
        bigint user_id PK
        bigint guild_id PK
        text tag "u1, u2 ... permanent per server"
        text display_name
        boolean is_bot
    }
    identity_names {
        bigint id PK
        bigint user_id
        text kind "display, username, alias"
        text name
        timestamptz seen_at
    }
    messages {
        bigint id PK "Discord snowflake"
        bigint channel_id
        bigint author_id
        bigint reply_to_id "same channel only"
        bigint episode_id FK
        boolean forwarded "stored as the copy members saw"
        text content
    }
    ingest_cursors {
        bigint channel_id PK
        bigint last_message_id
    }
    included_channels {
        bigint channel_id PK
        timestamptz removed_at "set = removed, wiped later"
    }
    blocked_channels {
        bigint channel_id PK
    }
    channel_profiles {
        bigint channel_id PK
        jsonb detected_patterns "e.g. bot_game"
    }
    episodes {
        bigint id PK
        bigint channel_id
        bigint first_message_id FK
        bigint last_message_id FK
        bigint parent_episode_id FK
        text burst_type "set = collapsed bot game or spam"
        text transcript
        text summary
        tsvector search_tsv "keyword search"
    }
    episode_embeddings {
        bigint episode_id PK, FK
        vector embedding "pgvector, HNSW index"
    }
    digests {
        bigint id PK
        bigint channel_id
        text period "week or month"
        date period_start
        text digest "cites episode ids"
    }
    derivation_cache {
        bigint guild_id PK
        text input_hash PK
        text model_id PK
        timestamptz last_used_at
    }
    qa_usage {
        bigint id PK
        bigint user_id
        text status
        int output_tokens
    }
```

- **messages**: raw Discord messages with all metadata (reactions,
  attachments, embeds, mentions). `reply_to_id` only points within the same
  channel; a forward is stored as the copy members saw (`forwarded`), never
  as a link to the original, which may be in another server.
- **ingest_cursors**: snowflake-based fetch position per channel.
- **episodes**: conversations, the unit search returns. Collapsed bot-game
  or spam bursts are episodes with `burst_type` set; `messages.episode_id`
  maps each message to its episode, and `parent_episode_id` links a
  conversation to an older one it picked back up.
- **episode_embeddings**: one vector per episode (pgvector, HNSW). Keyword
  search uses `episodes.search_tsv` (transcript + summary).
- **digests**: week and month overviews per channel, citing episode ids in
  their text; rebuilt only when their inputs change.
- **derivation_cache**: per server, Haiku topic windows and summaries by
  input hash (with last use), so re-segmenting doesn't pay again.
- **identities** and **identity_names**: one row per member with a
  permanent tag (u1, u2…), and every display and user name seen and when,
  so transcripts show the name in use at the time.
- **guild_config**: Q&A channel, last ingest, `allow_sensitive`, operator
  `locked`, `voice`, `qa_daily_limit`, today's operator credits
  (`qa_extra`, `qa_extra_day`) and the daily sync schedule.
- **included_channels**: opt-in channels (`removed_at` set = removed,
  hidden from answers, wiped after 30 days). **blocked_channels**: the
  never list.
- **qa_usage**: one row per Discord question (member, time, status,
  tokens, seconds; not the question text).
- **guilds** and **channels**: current names, for the console and logs.
- **channel_profiles**: per-channel statistics used to spot bot-game
  channels.
- **claims** and **notable_moments**: early stubs, not yet used, so not
  drawn.

`tests/test_docs.py` checks this section against the schema: every table
is drawn (or described here as not yet used), and every table and column
in the diagram exists.

Files: `infra/schema.sql`, `infra/migrate.py`, `guild_data.py`
(`GUILD_TABLES`, `delete_guild_data`).
