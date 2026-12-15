"""Bot-game / repetitive-burst detector.

Runs as a pre-pass before segmentation.  Identifies runs of low-information
messages (bot trigger games, bot commands, spam) so the segmenter can collapse
them into a single lightweight record instead of wasting expensive LLM
extraction on each message.  Raw messages are untouched.

Algorithm (rule-based, no LLM, no DB access — pure function over messages):

  1. Candidates: every bot-authored message, and every human message at or
     under BURST_SHORT_CHARS.  Anything longer is real conversation.
  2. Runs: maximal sequences of consecutive candidates where each gap is
     at most BURST_MAX_GAP_SEC.
  3. Qualify each run:
       bot_game — bot interleaved with at least one game-like human
                  message: a known trigger phrase, a command prefix
                  (`>fishy`, `!roll`), or a string repeated within the run.
                  The burst takes the bot and game-like messages; other short
                  human messages in the run ("lol", "nice") stay conversation.
       spam     — humans only, >= BURST_SPAM_MIN_MESSAGES messages, >= 2
                  authors, lexical diversity (TTR) <= BURST_SPAM_MAX_TTR.
     Bot-only runs (reminders, feed posts) don't qualify on their own: they
     are absorbed into an adjacent bot_game burst from the same bot(s), and
     otherwise left as ordinary content.
  4. Merge: consecutive bursts with no real conversation between them and a
     gap of at most BURST_MERGE_GAP_HOURS become one record, so an evening
     of fishing is one burst rather than thirty.

Varied text never qualifies, so a genuine reaction spike (lots of people
saying different things fast) stays as conversation — the same TTR signal
a future notable-moments indexer uses to tell the two apart.

Detection is local: whether a message is part of a burst depends only on
nearby messages.  That keeps incremental re-segmentation of a channel's
tail identical to a full rebuild.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..config import (
    BURST_MAX_GAP_SEC,
    BURST_MERGE_GAP_HOURS,
    BURST_SHORT_CHARS,
    BURST_SPAM_MAX_TTR,
    BURST_SPAM_MIN_MESSAGES,
)
from .profiler import _type_token_ratio

_SAMPLE_SIZE = 5
# A command is a prefix symbol immediately followed by a letter: >fishy, !roll, $bal
_COMMAND_RE = re.compile(r"^[>!/$?.\-+%=~;,&][a-z]")


@dataclass
class BurstRecord:
    burst_type: str          # 'bot_game' or 'spam'
    channel_id: int
    start_msg_id: int
    end_msg_id: int
    started_at: datetime
    ended_at: datetime
    message_ids: list[int] = field(default_factory=list)
    participant_ids: list[int] = field(default_factory=list)
    bot_ids: list[int] = field(default_factory=list)
    trigger_phrases: list[str] = field(default_factory=list)   # most common first
    message_count: int = 0
    sample_msg_ids: list[int] = field(default_factory=list)


def _norm(content: str) -> str:
    return " ".join(content.lower().split())


def _is_candidate(m: dict) -> bool:
    return m["author_is_bot"] or len(m["content"].strip()) <= BURST_SHORT_CHARS


def _is_gamelike(text: str, triggers: frozenset[str] | set[str], repeats: Counter) -> bool:
    if not text:
        return False   # image-only / empty human message: not a game signal
    return text in triggers or bool(_COMMAND_RE.match(text)) or repeats[text] >= 2


def _qualify(run: list[dict], triggers) -> tuple[str | None, list[dict]]:
    """Classify a run.  Returns (kind, burst members):
      ('bot_game', bots + game-like humans) — other short human messages in
          the run (a "lol" between commands) stay in the conversation
      ('spam', whole run)
      ('bot_only', whole run) — absorbable into an adjacent bot_game burst
      (None, []) — ordinary content
    """
    humans = [m for m in run if not m["author_is_bot"]]
    has_bot = len(humans) < len(run)

    if has_bot and not humans:
        return "bot_only", run

    texts = [_norm(m["content"]) for m in humans]
    if has_bot:
        repeats = Counter(texts)
        members = [
            m for m in run
            if m["author_is_bot"] or _is_gamelike(_norm(m["content"]), triggers, repeats)
        ]
        if len(members) > len(run) - len(humans):   # at least one game-like human
            return "bot_game", members
        return None, []

    if (
        len(run) >= BURST_SPAM_MIN_MESSAGES
        and len({m["author_id"] for m in run}) >= 2
        and _type_token_ratio(texts) <= BURST_SPAM_MAX_TTR
    ):
        return "spam", run
    return None, []


def _make_record(kind: str, msgs: list[dict]) -> BurstRecord:
    human_texts = Counter(
        _norm(m["content"]) for m in msgs if not m["author_is_bot"] and m["content"].strip()
    )
    ids = [m["id"] for m in msgs]
    # Sample the start, the end, and a spread in between for provenance
    step = max(len(ids) // _SAMPLE_SIZE, 1)
    sample = sorted(set(ids[::step][:_SAMPLE_SIZE - 1] + [ids[-1]]))
    return BurstRecord(
        burst_type=kind,
        channel_id=msgs[0]["channel_id"],
        start_msg_id=ids[0],
        end_msg_id=ids[-1],
        started_at=msgs[0]["created_at"],
        ended_at=msgs[-1]["created_at"],
        message_ids=ids,
        participant_ids=sorted({m["author_id"] for m in msgs}),
        bot_ids=sorted({m["author_id"] for m in msgs if m["author_is_bot"]}),
        trigger_phrases=[t for t, _ in human_texts.most_common(10)],
        message_count=len(msgs),
        sample_msg_ids=sample,
    )


def detect_bursts(
    messages: list[dict],
    triggers: frozenset[str] | set[str] = frozenset(),
) -> list[BurstRecord]:
    """Identify bot-game / spam bursts in one channel's messages.

    `messages` must be in chronological order, each a dict with at least
    id, channel_id, author_id, author_is_bot, content, created_at.
    `triggers` are known game trigger phrases (lowercased).
    """
    max_gap   = timedelta(seconds=BURST_MAX_GAP_SEC)
    merge_gap = timedelta(hours=BURST_MERGE_GAP_HOURS)

    # 1–2. Split into runs of candidates; None marks real conversation between runs
    segments: list[list[dict] | None] = []
    run: list[dict] = []
    for m in messages:
        if not _is_candidate(m):
            if run:
                segments.append(run)
                run = []
            segments.append(None)
            continue
        if run and m["created_at"] - run[-1]["created_at"] > max_gap:
            segments.append(run)
            run = []
        run.append(m)
    if run:
        segments.append(run)

    # 3–4. Qualify runs and merge adjacent bursts
    bursts: list[BurstRecord] = []
    open_kind: str | None = None
    open_msgs: list[dict] = []
    open_bots: set[int] = set()

    def close() -> None:
        nonlocal open_kind, open_msgs, open_bots
        if open_kind:
            bursts.append(_make_record(open_kind, open_msgs))
        open_kind, open_msgs, open_bots = None, [], set()

    for seg in segments:
        if seg is None:
            close()
            continue
        kind, members = _qualify(seg, triggers)
        if kind is None:
            close()
            continue
        near = bool(open_msgs) and members[0]["created_at"] - open_msgs[-1]["created_at"] <= merge_gap
        seg_bots = {m["author_id"] for m in members if m["author_is_bot"]}

        if kind == "bot_only":
            if open_kind == "bot_game" and near and seg_bots <= open_bots:
                open_msgs.extend(members)
            else:
                close()
            continue
        if open_kind == kind and near:
            open_msgs.extend(members)
            open_bots |= seg_bots
        else:
            close()
            open_kind, open_msgs, open_bots = kind, list(members), seg_bots
    close()

    return bursts
