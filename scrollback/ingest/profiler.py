"""Online channel activity profiler.

Called by the fetcher after each batch of messages is stored.  Updates
`channel_profiles` with accumulated statistics and pattern classifications.
No LLM involved — everything here is rule-based statistics.

The goal is to build up a reliable picture of each channel's character
automatically, so the segmenter and embedder can treat different channels
appropriately without any manual classification by the operator.

Detected patterns
-----------------
bot_game
    The channel is used for a bot-trigger game (e.g. users spamming "hi" to
    get a random response from a bot).  Signals: low type/token ratio,
    mostly short messages, mix of human and bot authors, known trigger phrases.

bot_heavy
    The channel is dominated by bot output (announcement bots, RSS bots,
    logging bots).  Signal: very high bot-author ratio with little human reply.

low_info
    The channel carries very little information content despite human messages
    (e.g. a reaction channel, a counting channel).  Signal: very low TTR and
    very short average message length without a high bot ratio.

Confidence scores are accumulated across batches using a weighted rolling
average, so confidence increases as more evidence arrives.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from ..config import (
    BOT_GAME_TRIGGERS,
    PROFILER_BOT_GAME_TTR_THRESHOLD,
    PROFILER_BOT_GAME_SHORT_THRESHOLD,
    PROFILER_BOT_HEAVY_RATIO_THRESHOLD,
)
from ..db import get_conn

_SHORT_MSG_CHARS = 25   # messages at or under this length count as "short"


# ─── Statistics ──────────────────────────────────────────────────────────────

def _type_token_ratio(texts: list[str]) -> float:
    """Lexical diversity: unique words / total words.  1.0 = maximally diverse."""
    words: list[str] = []
    for t in texts:
        words.extend(re.findall(r"\w+", t.lower()))
    if not words:
        return 1.0
    return len(set(words)) / len(words)


def _batch_stats(messages: list[dict]) -> dict:
    """Compute lightweight statistics over a batch of normalised message dicts.

    Each dict must have 'content' (str) and 'author_is_bot' (bool).
    """
    n = len(messages)
    if n == 0:
        return {}

    contents = [m["content"] for m in messages]
    ttr = _type_token_ratio(contents)

    bot_count   = sum(1 for m in messages if m.get("author_is_bot", False))
    short_count = sum(1 for m in messages if len(m["content"]) <= _SHORT_MSG_CHARS)
    avg_len     = sum(len(m["content"]) for m in messages) / n

    matched_triggers: set[str] = set()
    trigger_count = 0
    known_bot_ids: set[int] = set()

    for m in messages:
        normalised = m["content"].strip().lower()
        if normalised in BOT_GAME_TRIGGERS:
            matched_triggers.add(normalised)
            trigger_count += 1
        if m.get("author_is_bot"):
            known_bot_ids.add(m["author_id"])

    return {
        "n":               n,
        "ttr":             ttr,
        "bot_ratio":       bot_count / n,
        "short_ratio":     short_count / n,
        "avg_len":         avg_len,
        "trigger_ratio":   trigger_count / n,
        "matched_triggers": matched_triggers,
        "known_bot_ids":   known_bot_ids,
        "window_start":    min(m["created_at"] for m in messages),
        "window_end":      max(m["created_at"] for m in messages),
    }


# ─── Pattern classification ───────────────────────────────────────────────────

def _score_bot_game(stats: dict) -> float:
    """Return a 0–1 confidence score that this batch looks like a bot-trigger game."""
    score = 0.0
    weight = 0.0

    # Low TTR is the strongest signal
    ttr = stats["ttr"]
    score  += (1.0 - min(ttr / PROFILER_BOT_GAME_TTR_THRESHOLD, 1.0)) * 3
    weight += 3

    # High short-message ratio
    score  += (stats["short_ratio"] / PROFILER_BOT_GAME_SHORT_THRESHOLD) * 2
    weight += 2

    # Known trigger phrases present
    if stats["trigger_ratio"] > 0:
        score  += min(stats["trigger_ratio"] * 10, 1.0) * 3
        weight += 3

    # Bot author interleaved (not dominant — dominant = bot_heavy, not bot_game)
    bot_r = stats["bot_ratio"]
    if 0.05 < bot_r < 0.7:
        score  += 1.0
        weight += 1

    return min(score / weight, 1.0) if weight else 0.0


def _score_bot_heavy(stats: dict) -> float:
    return min(stats["bot_ratio"] / PROFILER_BOT_HEAVY_RATIO_THRESHOLD, 1.0)


def _score_low_info(stats: dict) -> float:
    if stats["bot_ratio"] > 0.4:
        return 0.0   # covered by bot_heavy instead
    if stats["ttr"] < 0.25 and stats["avg_len"] < 15:
        return 0.8
    return 0.0


def _merge_patterns(existing: dict, stats: dict, batch_weight: float) -> dict:
    """Merge new batch evidence into the accumulated pattern dict.

    Uses a weighted rolling average so confidence drifts toward the truth
    as more data arrives rather than snapping to each batch.
    """
    patterns = dict(existing)

    def _update(key: str, new_conf: float) -> None:
        prev = patterns.get(key, {})
        prev_conf = prev.get("confidence", 0.0)
        # Weight the new batch proportionally to its size vs accumulated history
        merged = prev_conf * (1 - batch_weight) + new_conf * batch_weight
        if merged < 0.05:
            patterns.pop(key, None)
            return
        entry: dict = {"confidence": round(merged, 3)}
        if key == "bot_game":
            entry["trigger_phrases"] = sorted(
                set(prev.get("trigger_phrases", [])) | stats["matched_triggers"]
            )
            entry["known_bot_ids"] = sorted(
                set(prev.get("known_bot_ids", [])) | stats["known_bot_ids"]
            )
            entry["first_seen_at"] = prev.get(
                "first_seen_at",
                stats["window_start"].isoformat() if stats["window_start"] else None,
            )
            entry["last_seen_at"] = (
                stats["window_end"].isoformat() if stats["window_end"] else None
            )
        patterns[key] = entry

    _update("bot_game",  _score_bot_game(stats))
    _update("bot_heavy", _score_bot_heavy(stats))
    _update("low_info",  _score_low_info(stats))

    return patterns


# ─── Public API ───────────────────────────────────────────────────────────────

def profile_batch(guild_id: int, channel_id: int, messages: list[dict]) -> None:
    """Update the channel profile for one batch of newly ingested messages.

    Should be called by the fetcher after each batch is committed.
    Thread-safe: uses the pool's get_conn() context manager.
    """
    if not messages:
        return

    stats = _batch_stats(messages)

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT total_messages, bot_messages, avg_message_length, avg_ttr, detected_patterns "
            "FROM channel_profiles WHERE guild_id = %s AND channel_id = %s",
            (guild_id, channel_id),
        )
        row = cur.fetchone()

        n = stats["n"]

        if row is None:
            total    = n
            bots     = int(stats["bot_ratio"] * n)
            avg_len  = stats["avg_len"]
            avg_ttr  = stats["ttr"]
            existing = {}
        else:
            prev_total, prev_bots, prev_avg_len, prev_avg_ttr, existing = row
            total   = prev_total + n
            bots    = prev_bots + int(stats["bot_ratio"] * n)
            # Weighted rolling averages
            w       = n / total
            avg_len = (prev_avg_len or 0) * (1 - w) + stats["avg_len"] * w
            avg_ttr = (prev_avg_ttr or 1.0) * (1 - w) + stats["ttr"] * w
            existing = existing or {}

        # batch_weight: how much to weight the new batch vs. accumulated history
        batch_weight = n / total

        new_patterns = _merge_patterns(existing, stats, batch_weight)

        cur.execute(
            """
            INSERT INTO channel_profiles
                (guild_id, channel_id, total_messages, bot_messages,
                 avg_message_length, avg_ttr, detected_patterns, last_profiled_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (guild_id, channel_id) DO UPDATE SET
                total_messages     = EXCLUDED.total_messages,
                bot_messages       = EXCLUDED.bot_messages,
                avg_message_length = EXCLUDED.avg_message_length,
                avg_ttr            = EXCLUDED.avg_ttr,
                detected_patterns  = EXCLUDED.detected_patterns,
                last_profiled_at   = EXCLUDED.last_profiled_at
            """,
            (guild_id, channel_id, total, bots,
             avg_len, avg_ttr, json.dumps(new_patterns)),
        )
