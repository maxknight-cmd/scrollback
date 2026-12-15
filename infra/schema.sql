-- scrollback schema
-- Apply with: python infra/migrate.py
-- Idempotent: safe to re-run.

CREATE EXTENSION IF NOT EXISTS vector;

-- ─── Channel activity profiles ───────────────────────────────────────────────
-- Updated incrementally during ingest (no LLM — pure statistics).
-- The segmenter and embedder read these profiles to decide how to handle each
-- channel without the operator having to manually classify anything.
--
-- detected_patterns JSONB structure:
--   {
--     "bot_game":  { "confidence": 0.0-1.0, "trigger_phrases": [...],
--                    "known_bot_ids": [...], "first_seen_at": "...", "last_seen_at": "..." },
--     "bot_heavy": { "confidence": 0.0-1.0 },
--     "low_info":  { "confidence": 0.0-1.0 }
--   }
-- Absent keys mean the pattern was not detected.

CREATE TABLE IF NOT EXISTS channel_profiles (
    guild_id            BIGINT NOT NULL,
    channel_id          BIGINT NOT NULL,
    total_messages      INT    NOT NULL DEFAULT 0,
    bot_messages        INT    NOT NULL DEFAULT 0,
    avg_message_length  FLOAT,
    avg_ttr             FLOAT,   -- rolling-average type/token ratio; low = repetitive
    detected_patterns   JSONB  NOT NULL DEFAULT '{}',
    last_profiled_at    TIMESTAMPTZ,
    PRIMARY KEY (guild_id, channel_id)
);

-- ─── Guild configuration ─────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS guild_config (
    guild_id        BIGINT PRIMARY KEY,
    qa_channel_id   BIGINT,                              -- channel where users ask questions
    last_ingest_at  TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Whether Q&A may discuss members' private matters (health, job loss, money,
-- family, legal).  Off by default; admins opt in with `?sb sensitive on`.
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS
    allow_sensitive BOOLEAN NOT NULL DEFAULT FALSE;
-- Operator lock: the bot's operator manages this server's data from the
-- console, so sync / rebuild / wipe / blocklist changes are refused in
-- Discord (questions, stats and the sensitive toggle still work).
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS
    locked BOOLEAN NOT NULL DEFAULT FALSE;
-- How this server talks, written by the operator from samples of its chat
-- (console `/voice load FILE`); appended to the answer prompt.  NULL = the
-- shared default voice.
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS voice TEXT;
-- Operator's per-server daily question limit (console /limit): NULL = the
-- default from QA_DAILY_LIMIT in .env, 0 = unlimited, N = N questions per UTC day.
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS
    qa_daily_limit INT CHECK (qa_daily_limit >= 0);
-- Extra questions the operator granted on top of the limit (console /credit),
-- for one UTC day only: they count while qa_extra_day is today.
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS qa_extra INT CHECK (qa_extra >= 0);
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS qa_extra_day DATE;
-- Daily sync (bot/autosync.py): turned on by the bot owner only (it's a
-- recurring cost); the hour (UTC) can be set by the owner or server admins,
-- NULL = the server's quietest hour, worked out from its recent messages.
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS autosync BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS
    autosync_hour SMALLINT CHECK (autosync_hour BETWEEN 0 AND 23);
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS autosync_last_at TIMESTAMPTZ;
ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS autosync_last TEXT;

-- Channels excluded from ingestion (privacy / noise)
CREATE TABLE IF NOT EXISTS blocked_channels (
    guild_id    BIGINT NOT NULL,
    channel_id  BIGINT NOT NULL,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, channel_id)
);

-- Snowflake cursor: last fetched message ID per channel.
-- Using the message snowflake (not a timestamp) matches Discord's pagination API exactly.
CREATE TABLE IF NOT EXISTS ingest_cursors (
    guild_id        BIGINT NOT NULL,
    channel_id      BIGINT NOT NULL,
    last_message_id BIGINT,           -- NULL = channel never fetched
    last_fetched_at TIMESTAMPTZ,
    PRIMARY KEY (guild_id, channel_id)
);

-- ─── Identity registry ───────────────────────────────────────────────────────
-- One row per (Discord user, guild) pair.
-- Discord's message payload stores the author's username at send time, but
-- display names (server nicknames) reflect whatever the bot can resolve at
-- ingest time.  name_history captures changes we observe across ingests.

CREATE TABLE IF NOT EXISTS identities (
    user_id      BIGINT NOT NULL,
    guild_id     BIGINT NOT NULL,
    username     TEXT,                          -- global Discord username (from message payload)
    display_name TEXT,                          -- nickname or display name seen most recently
    is_bot       BOOLEAN NOT NULL DEFAULT FALSE,
    name_history JSONB   NOT NULL DEFAULT '[]', -- [{name, recorded_at}] append-only log
    first_seen_at TIMESTAMPTZ,
    last_seen_at  TIMESTAMPTZ,
    PRIMARY KEY (user_id, guild_id)
);

-- Short permanent per-guild handle shown next to names in transcripts
-- ("alex[u3]"), so the model can tell people apart whatever they're called.
ALTER TABLE identities ADD COLUMN IF NOT EXISTS tag TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS identities_tag ON identities (guild_id, tag) WHERE tag IS NOT NULL;

-- Name timeline: "this Discord user was seen with this name at this time".
-- Names change and get borrowed as jokes; the Discord ID is the person.
--   source = 'event'    nickname/username change event from the gateway (exact)
--            'message'  name on a live message as it was sent (exact)
--            'fetch'    name when history was fetched (true at seen_at only;
--                       Discord's API returns current names for old messages)
--            'inferred' recovered from chat by a model, with evidence
-- The name in effect at time t is the latest observation at or before t.
CREATE TABLE IF NOT EXISTS identity_names (
    id                  BIGSERIAL PRIMARY KEY,
    guild_id            BIGINT NOT NULL,
    user_id             BIGINT NOT NULL,
    kind                TEXT   NOT NULL,
    name                TEXT   NOT NULL,
    seen_at             TIMESTAMPTZ NOT NULL,
    source              TEXT   NOT NULL CHECK (source IN ('event', 'message', 'fetch', 'inferred')),
    evidence_message_id BIGINT,
    note                TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- kind: 'display' / 'username' = names they had; 'alias' = what people called
-- them (nicknames).  Constraint kept separate so existing tables pick it up.
ALTER TABLE identity_names DROP CONSTRAINT IF EXISTS identity_names_kind_check;
ALTER TABLE identity_names ADD CONSTRAINT identity_names_kind_check
    CHECK (kind IN ('display', 'username', 'alias'));
CREATE INDEX IF NOT EXISTS identity_names_user ON identity_names (guild_id, user_id, seen_at);
CREATE INDEX IF NOT EXISTS identity_names_name ON identity_names (guild_id, lower(name));

-- ─── Raw messages ────────────────────────────────────────────────────────────
-- Stores everything Discord exposes.  Nothing is discarded; downstream
-- processing decisions (segmentation, extraction) read from here.

CREATE TABLE IF NOT EXISTS messages (
    id           BIGINT PRIMARY KEY,           -- Discord snowflake
    guild_id     BIGINT       NOT NULL,
    channel_id   BIGINT       NOT NULL,
    author_id    BIGINT       NOT NULL,
    reply_to_id  BIGINT,                       -- referenced message in the same channel (a reply, pin
                                               -- notice, poll result); never a forward or another channel
    thread_id    BIGINT,                       -- thread snowflake if message lives in / starts a thread
    msg_type     TEXT         NOT NULL DEFAULT 'default',  -- MessageType name: default, reply, thread_created, …
    content      TEXT         NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ  NOT NULL,
    edited_at    TIMESTAMPTZ,
    is_pinned    BOOLEAN      NOT NULL DEFAULT FALSE,
    mention_ids  BIGINT[]     NOT NULL DEFAULT '{}',       -- user snowflakes from @mentions
    attachments  JSONB        NOT NULL DEFAULT '[]',       -- [{id,filename,url,content_type,size}]
    embeds       JSONB        NOT NULL DEFAULT '[]',       -- [{type,title,description,url}]
    reactions    JSONB        NOT NULL DEFAULT '[]',       -- [{emoji,count}]
    stickers     JSONB        NOT NULL DEFAULT '[]',       -- [{id,name}]
    fetched_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- A forwarded message: content/attachments/embeds are the forwarded copy, as
-- members of this server saw it.  The original isn't followed.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS forwarded BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS messages_guild_channel_time ON messages (guild_id, channel_id, created_at);
CREATE INDEX IF NOT EXISTS messages_reply_to           ON messages (reply_to_id) WHERE reply_to_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_author             ON messages (author_id, guild_id);

-- ─── Episodes ────────────────────────────────────────────────────────────────
-- Processed conversation units built from messages.
-- The primary retrieval unit: one episode = one coherent conversation segment.

CREATE TABLE IF NOT EXISTS episodes (
    id               BIGSERIAL PRIMARY KEY,
    guild_id         BIGINT NOT NULL,
    channel_id       BIGINT NOT NULL,
    first_message_id BIGINT REFERENCES messages(id),
    last_message_id  BIGINT REFERENCES messages(id),
    -- Non-NULL when this episode is a reply-continuation of an older episode
    parent_episode_id BIGINT REFERENCES episodes(id),
    started_at       TIMESTAMPTZ NOT NULL,
    ended_at         TIMESTAMPTZ NOT NULL,
    message_count    INT         NOT NULL,
    participant_ids  BIGINT[]    NOT NULL DEFAULT '{}',
    -- NULL for normal conversation; populated for collapsed bot-game / spam bursts
    burst_type       TEXT,
    burst_meta       JSONB,
    transcript       TEXT,        -- formatted message log (populated by segmenter)
    summary          TEXT,        -- LLM-generated summary
    search_tsv       TSVECTOR,    -- BM25 / full-text index over transcript + summary
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS episodes_guild_channel ON episodes (guild_id, channel_id, started_at);
CREATE INDEX IF NOT EXISTS episodes_parent        ON episodes (parent_episode_id) WHERE parent_episode_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS episodes_search        ON episodes USING GIN (search_tsv);

-- Derived: which episode each message was segmented into (NULL = unsegmented,
-- or a system message excluded from episodes).  The only derived column on
-- messages; raw content is never modified.  Used to resolve reply targets to
-- their episode and to find where incremental segmentation resumes.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS
    episode_id BIGINT REFERENCES episodes(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS messages_episode ON messages (episode_id) WHERE episode_id IS NOT NULL;

-- ─── Episode embeddings ──────────────────────────────────────────────────────
-- Dense vector per episode.  HNSW index for fast ANN search.

CREATE TABLE IF NOT EXISTS episode_embeddings (
    episode_id  BIGINT  PRIMARY KEY REFERENCES episodes(id) ON DELETE CASCADE,
    embedding   vector(1024),
    model_id    TEXT        NOT NULL,
    embedded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Build HNSW index after bulk load (DROP + recreate is faster than incremental).
-- m=16, ef_construction=64 are good defaults for sub-million vectors.
CREATE INDEX IF NOT EXISTS episode_embeddings_hnsw
    ON episode_embeddings USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- ─── Digests ─────────────────────────────────────────────────────────────────
-- Model-written overviews of what happened in a channel per week and per
-- month, built from episode summaries.  Each point cites episode ids so the
-- answering model can drill down.  Rebuilt only when their input changes
-- (input_hash), so finished periods are written once.

CREATE TABLE IF NOT EXISTS digests (
    id            BIGSERIAL PRIMARY KEY,
    guild_id      BIGINT NOT NULL,
    channel_id    BIGINT NOT NULL,
    period        TEXT   NOT NULL CHECK (period IN ('week', 'month')),
    period_start  DATE   NOT NULL,
    period_end    DATE   NOT NULL,          -- exclusive
    episode_count INT    NOT NULL,
    digest        TEXT   NOT NULL,
    input_hash    TEXT   NOT NULL,
    model_id      TEXT   NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (guild_id, channel_id, period, period_start)
);

-- ─── Derivation cache ────────────────────────────────────────────────────────
-- Per server: Haiku results (conversation summaries, topic-boundary windows)
-- keyed by a hash of their exact input and the model.  Re-segmenting or
-- rebuilding only pays for text that changed.  Nothing reads it to answer
-- questions, and every result is also stored where it's used (episodes), so
-- deleting rows only loses rebuild insurance.  Embeddings aren't cached:
-- they're cheap to redo.  Rows unused for CACHE_EXPIRE_DAYS are deleted
-- (0 = never).  See ingest/cache.py.
CREATE TABLE IF NOT EXISTS derivation_cache (
    guild_id     BIGINT NOT NULL,       -- the server whose text this was derived from
    input_hash   TEXT NOT NULL,         -- sha256 of the prompt + input text
    model_id     TEXT NOT NULL,
    summary      TEXT,                  -- the result (a summary, or topic starts as JSON)
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, input_hash, model_id)
);
-- Upgrade from the shared, untagged cache: rows that couldn't be tagged with a
-- server (and cached embeddings) are dropped; it's only a cache.
ALTER TABLE derivation_cache ADD COLUMN IF NOT EXISTS guild_id BIGINT;
ALTER TABLE derivation_cache ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.key_column_usage
                   WHERE table_name = 'derivation_cache' AND constraint_name = 'derivation_cache_pkey'
                     AND column_name = 'guild_id') THEN
        DELETE FROM derivation_cache WHERE guild_id IS NULL OR summary IS NULL;
        ALTER TABLE derivation_cache DROP CONSTRAINT derivation_cache_pkey;
        ALTER TABLE derivation_cache ALTER COLUMN guild_id SET NOT NULL;
        ALTER TABLE derivation_cache ADD PRIMARY KEY (guild_id, input_hash, model_id);
    END IF;
END $$;
ALTER TABLE derivation_cache DROP COLUMN IF EXISTS embedding;

-- ─── Claims ──────────────────────────────────────────────────────────────────
-- Structured facts about people extracted from episodes (not yet used).
-- Uses statement reification: each claim is a row with provenance + trust metadata,
-- so conflicting claims (self-report vs third-party, sincere vs joking) coexist.

CREATE TABLE IF NOT EXISTS claims (
    id              BIGSERIAL PRIMARY KEY,
    guild_id        BIGINT NOT NULL,
    subject_id      BIGINT NOT NULL,    -- user the claim is about
    predicate       TEXT   NOT NULL,    -- e.g. 'likes', 'dislikes', 'is', 'prefers'
    object          TEXT   NOT NULL,    -- e.g. 'Adidas', 'dark mode'
    asserted_by_id  BIGINT NOT NULL,    -- user who said it
    self_report     BOOLEAN NOT NULL,   -- TRUE when subject == asserted_by
    register        TEXT    NOT NULL DEFAULT 'literal'
                    CHECK (register IN ('literal', 'joking', 'uncertain')),
    episode_id      BIGINT REFERENCES episodes(id),
    asserted_at     TIMESTAMPTZ NOT NULL,
    invalidated_at  TIMESTAMPTZ,        -- NULL = still believed valid
    source_quote    TEXT                -- verbatim text supporting this claim
);

CREATE INDEX IF NOT EXISTS claims_subject  ON claims (guild_id, subject_id, predicate);
CREATE INDEX IF NOT EXISTS claims_episode  ON claims (episode_id);

-- ─── Notable moments ─────────────────────────────────────────────────────────
-- High-signal episodes: reaction spikes, running jokes, lore moments (not yet used).
-- Kept small so they can be searched with a loose threshold separately from
-- the full corpus.

CREATE TABLE IF NOT EXISTS notable_moments (
    id             BIGSERIAL PRIMARY KEY,
    episode_id     BIGINT REFERENCES episodes(id),
    guild_id       BIGINT NOT NULL,
    moment_type    TEXT   NOT NULL,  -- 'reaction_spike', 'running_joke', 'milestone', 'lore'
    reaction_count INT,
    card           JSONB  NOT NULL,  -- {title, quote, who, when, why_notable}
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS notable_moments_guild ON notable_moments (guild_id, moment_type);

-- ─── Server and channel names ────────────────────────────────────────────────
-- Human-readable labels, refreshed by the bot (on start / rename) and fetcher.
-- Channels a server has opted in to indexing (nothing is fetched otherwise).
-- removed_at set = the admin removed it: no longer fetched or used in answers,
-- data kept so re-adding restores it, wiped automatically after
-- CHANNEL_REMOVED_WIPE_DAYS (or at once with /sb wipe-channel).
-- blocked_channels is the "never" list and always wins over this one.
CREATE TABLE IF NOT EXISTS included_channels (
    guild_id    BIGINT NOT NULL,
    channel_id  BIGINT NOT NULL,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    removed_at  TIMESTAMPTZ,
    PRIMARY KEY (guild_id, channel_id)
);

-- One row per question asked in Discord: for the operator's daily limit
-- (QA_DAILY_LIMIT) and to watch usage and cost.  No question text is kept.
CREATE TABLE IF NOT EXISTS qa_usage (
    id                 BIGSERIAL PRIMARY KEY,
    guild_id           BIGINT NOT NULL,
    user_id            BIGINT,
    asked_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'answered', 'error')),
    seconds            REAL,
    input_tokens       INT,
    cache_write_tokens INT,
    cache_read_tokens  INT,
    output_tokens      INT,
    calls              INT
);
CREATE INDEX IF NOT EXISTS qa_usage_guild_time ON qa_usage (guild_id, asked_at);

CREATE TABLE IF NOT EXISTS guilds (
    guild_id    BIGINT PRIMARY KEY,
    name        TEXT   NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS channels (
    channel_id  BIGINT PRIMARY KEY,
    guild_id    BIGINT NOT NULL,
    name        TEXT   NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
