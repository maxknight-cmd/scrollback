"""Central configuration. All values come from environment / .env file."""
import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

load_dotenv()
# The .env file the console's /log writes (owner log settings, see ownerlog.py)
ENV_PATH = find_dotenv() or str(Path(__file__).resolve().parent.parent / ".env")

# ─── Database ────────────────────────────────────────────────────────────────
DB_HOST     = os.environ.get("DB_HOST", "localhost")
DB_PORT     = int(os.environ.get("DB_PORT", "5433"))
DB_NAME     = os.environ.get("DB_NAME", "scrollback")
DB_USER     = os.environ.get("DB_USER", "scrollback")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")          # required; set in .env

# ─── AWS / Bedrock ───────────────────────────────────────────────────────────
AWS_REGION      = os.environ.get("AWS_REGION", "us-east-1")
EMBED_MODEL_ID  = os.environ.get("EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0")
EMBEDDING_DIM   = int(os.environ.get("EMBEDDING_DIM", "1024"))
RERANK_MODEL_ARN = os.environ.get(
    "RERANK_MODEL_ARN", f"arn:aws:bedrock:{AWS_REGION}::foundation-model/cohere.rerank-v3-5:0"
)
# Claude via the Anthropic SDK's Bedrock (Mantle) client — plain model IDs with
# an `anthropic.` prefix, not inference-profile ARNs.
CLAUDE_MODEL_ID   = os.environ.get("CLAUDE_MODEL_ID", "anthropic.claude-opus-5-5")     # answers
SUMMARY_MODEL_ID  = os.environ.get("SUMMARY_MODEL_ID", "anthropic.claude-haiku-4-5")   # bulk summaries
# Used only if the answer model declines a request on policy grounds
FALLBACK_MODEL_ID = os.environ.get("FALLBACK_MODEL_ID", "anthropic.claude-opus-4-8")
# Answers move to this model when CLAUDE_MODEL_ID is overloaded or failing
# (after a couple of quick retries), and new questions start on it for
# FAILOVER_COOLDOWN seconds before the main model is tried again.  Empty = off.
FAILOVER_MODEL_ID = os.environ.get("FAILOVER_MODEL_ID", FALLBACK_MODEL_ID)
FAILOVER_COOLDOWN = int(os.environ.get("FAILOVER_COOLDOWN") or 120)
# Retries per Claude call on overloaded / rate-limited / 5xx responses, with
# exponential backoff (0.5 s doubling to 8 s, or what the service asks for)
CLAUDE_MAX_RETRIES = int(os.environ.get("CLAUDE_MAX_RETRIES") or 5)
# Delete derivation-cache rows not used for this many days (0 = never).  The
# cache only saves money on rebuilds; see ingest/cache.py.
CACHE_EXPIRE_DAYS = int(os.environ.get("CACHE_EXPIRE_DAYS") or 0)

# ─── Discord bot ─────────────────────────────────────────────────────────────
DISCORD_BOT_TOKEN  = os.environ.get("DISCORD_BOT_TOKEN", "")
BOT_COMMAND_PREFIX = os.environ.get("BOT_COMMAND_PREFIX", "?sb")

# ─── Ingest tuning ───────────────────────────────────────────────────────────
INGEST_BATCH_SIZE = int(os.environ.get("INGEST_BATCH_SIZE", "200"))
INGEST_SLEEP_SEC  = float(os.environ.get("INGEST_SLEEP_SEC", "0.3"))

# ─── Online channel profiler ─────────────────────────────────────────────────
# Known trigger phrases for bot-game detection.  Case-insensitive exact match
# against stripped message content.  Extend via BOT_GAME_TRIGGERS env var as
# a comma-separated list.
_default_triggers = "hi,hello there,stfu,helo,helow,hewwo,hewlo"
BOT_GAME_TRIGGERS: frozenset[str] = frozenset(
    p.strip().lower()
    for p in os.environ.get("BOT_GAME_TRIGGERS", _default_triggers).split(",")
    if p.strip()
)

# Thresholds for pattern classification (tune against real data).
PROFILER_BOT_GAME_TTR_THRESHOLD    = float(os.environ.get("PROFILER_BOT_GAME_TTR_THRESHOLD", "0.35"))
PROFILER_BOT_GAME_SHORT_THRESHOLD  = float(os.environ.get("PROFILER_BOT_GAME_SHORT_THRESHOLD", "0.60"))
PROFILER_BOT_HEAVY_RATIO_THRESHOLD = float(os.environ.get("PROFILER_BOT_HEAVY_RATIO_THRESHOLD", "0.70"))

# ─── Segmentation ────────────────────────────────────────────────────────────
# Starting defaults; tune for your server's chat, then `/sb rebuild` to re-segment.

# Gap after which a message from someone outside the recent participant set
# starts a new episode (heuristic topic shift).
SEG_TOPIC_SHIFT_GAP_MIN = float(os.environ.get("SEG_TOPIC_SHIFT_GAP_MIN", "90"))
# Gap after which a new episode always starts, even with the same participants.
# Must stay well above a night's sleep (~8h) — that's the v1 fragmentation bug.
SEG_HARD_GAP_HOURS      = float(os.environ.get("SEG_HARD_GAP_HOURS", "24"))
# How many trailing messages define the "recent participant set".
SEG_RECENT_WINDOW       = int(os.environ.get("SEG_RECENT_WINDOW", "20"))
# Size cap; an oversized episode continues as a linked child episode.
SEG_MAX_EPISODE_MESSAGES = int(os.environ.get("SEG_MAX_EPISODE_MESSAGES", "200"))

# "llm": Haiku marks topic changes (topic_boundaries.py) — the default, since
# busy channels rarely go quiet enough for gaps to find topics.
# "heuristic": gap + participant-change rules only (free, much coarser).
SEG_METHOD             = os.environ.get("SEG_METHOD", "llm")
SEG_LLM_CORE           = int(os.environ.get("SEG_LLM_CORE", "150"))     # lines decided per call
SEG_LLM_CONTEXT        = int(os.environ.get("SEG_LLM_CONTEXT", "15"))   # context lines either side
# Topics shorter than this, starting within SEG_FRAGMENT_MERGE_MIN of the
# previous one, are merged into it (one-line tangents).
SEG_MIN_FRAGMENT       = int(os.environ.get("SEG_MIN_FRAGMENT", "3"))
SEG_FRAGMENT_MERGE_MIN = float(os.environ.get("SEG_FRAGMENT_MERGE_MIN", "10"))
# A reply to a message at least this old links its episode to the older
# conversation (parent_episode_id).  Most replies are seconds old: just context.
SEG_REOPEN_MIN_AGE_HOURS = float(os.environ.get("SEG_REOPEN_MIN_AGE_HOURS", "6"))

# ─── Burst detection ─────────────────────────────────────────────────────────
# Human messages at or under this length are burst candidates (bot messages
# always are).
BURST_SHORT_CHARS     = int(os.environ.get("BURST_SHORT_CHARS", "25"))
# Max gap between consecutive messages inside one burst run.
BURST_MAX_GAP_SEC     = float(os.environ.get("BURST_MAX_GAP_SEC", "300"))
# Adjacent bursts with no real conversation between them merge if within this gap.
BURST_MERGE_GAP_HOURS = float(os.environ.get("BURST_MERGE_GAP_HOURS", "12"))
# Human-only spam runs: minimum size and maximum lexical diversity.
BURST_SPAM_MIN_MESSAGES = int(os.environ.get("BURST_SPAM_MIN_MESSAGES", "5"))
BURST_SPAM_MAX_TTR      = float(os.environ.get("BURST_SPAM_MAX_TTR", "0.35"))

# ─── Enrichment ──────────────────────────────────────────────────────────────
# Episodes with shorter transcripts are embedded as-is, without an LLM summary.
SUMMARY_MIN_CHARS = int(os.environ.get("SUMMARY_MIN_CHARS", "300"))
# Titan v2 accepts ~8k tokens; longer embedding inputs are cut to this prefix.
# (The stored transcript is never truncated.)
EMBED_MAX_CHARS   = int(os.environ.get("EMBED_MAX_CHARS", "20000"))
# Parallel Bedrock calls during enrichment.
LLM_CONCURRENCY   = int(os.environ.get("LLM_CONCURRENCY", "8"))

# ─── Q&A ─────────────────────────────────────────────────────────────────────
QA_MAX_TOOL_CALLS = int(os.environ.get("QA_MAX_TOOL_CALLS", "8"))  # searches + reads per question
# Excerpts longer than this show summary + matching lines; the model reads the
# full episode on demand.
QA_FULL_EXCERPT_CHARS = int(os.environ.get("QA_FULL_EXCERPT_CHARS", "1500"))
QA_EFFORT       = os.environ.get("QA_EFFORT", "medium")            # low | medium | high | xhigh | max
# Questions each server may ask per UTC day; 0 (or unset) = unlimited.  Set by
# the bot's operator here, not by server admins.
QA_DAILY_LIMIT  = int(os.environ.get("QA_DAILY_LIMIT") or 0)
# A channel removed from indexing keeps its data this long (so re-adding it
# restores everything), then it's wiped automatically.
CHANNEL_REMOVED_WIPE_DAYS = int(os.environ.get("CHANNEL_REMOVED_WIPE_DAYS") or 30)

# ─── Retrieval tuning ────────────────────────────────────────────────────────
RETRIEVAL_TOP_K_DENSE   = int(os.environ.get("RETRIEVAL_TOP_K_DENSE", "40"))
RETRIEVAL_TOP_K_SPARSE  = int(os.environ.get("RETRIEVAL_TOP_K_SPARSE", "40"))
RETRIEVAL_TOP_K_RERANK  = int(os.environ.get("RETRIEVAL_TOP_K_RERANK", "15"))
RETRIEVAL_MAX_CHARS     = int(os.environ.get("RETRIEVAL_MAX_CHARS", "150000"))
RETRIEVAL_RECENCY_DAYS  = int(os.environ.get("RETRIEVAL_RECENCY_DAYS", "0"))  # 0 = no recency bias


def db_dsn(dbname: str | None = None) -> str:
    if not DB_PASSWORD:
        raise RuntimeError("DB_PASSWORD is not set: copy .env.example to .env and choose one")
    return (
        f"host={DB_HOST} port={DB_PORT} "
        f"dbname={dbname or DB_NAME} "
        f"user={DB_USER} password={DB_PASSWORD}"
    )
