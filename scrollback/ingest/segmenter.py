"""Conversation segmenter.

Reads raw messages from the `messages` table and produces `episodes`.

Pre-passes (both methods):
  - Bursts (burst_detector.py): bot-game / spam runs are pulled out of the
    conversational flow and stored as one collapsed episode each (burst_type
    set).  They don't break the conversation around them.
  - Trigger-only messages ("hi", "stfu", … — BOT_GAME_TRIGGERS plus phrases
    the profiler learned) left over after bursts are rolled up into one
    'greetings_games' episode per channel per UTC day.  Whether greeting or
    game move, they carry almost no information.

SEG_METHOD = "llm" (default) — topic segmentation:
  1. Haiku marks the lines where the conversation moves to a new subject
     (topic_boundaries.py); each topic becomes an episode.
  2. Safety cuts: a gap >= SEG_HARD_GAP_HOURS, or SEG_MAX_EPISODE_MESSAGES
     (the overflow continues in a linked child episode).
  3. Topics shorter than SEG_MIN_FRAGMENT starting within
     SEG_FRAGMENT_MERGE_MIN minutes of the previous one merge into it.
  4. A reply to a message at least SEG_REOPEN_MIN_AGE_HOURS old links the
     episode to the older conversation (parent_episode_id).  Replies to recent
     messages are ordinary context — in a busy channel replies are common,
     and most are to messages only seconds old.

SEG_METHOD = "heuristic" — the original rules, no LLM:
  1. Default: append each message to the single active episode.
  2. Explicit reply to a message in a *different* conversation episode:
     start a new episode linked to that one via parent_episode_id, and make
     it the active episode.  Replies are rare in this server and mean
     "jumping back to an older topic", so this is a deterministic boundary.
  3. Heuristic topic shift: gap >= SEG_TOPIC_SHIFT_GAP_MIN AND the author is
     not among the recent participants AND no reply target -> new episode.
  4. Hard gap >= SEG_HARD_GAP_HOURS -> new episode regardless.
  5. Size cap SEG_MAX_EPISODE_MESSAGES -> continue in a linked child episode.

Why not time-gap chunking (v1 approach):
  Time gaps produce the sleep-schedule fragmentation problem: someone picks up a
  conversation 8 hours later and it's split into an unrelated chunk.  Here a
  gap alone (below the hard cap) never splits; it takes a gap *plus* a change
  of participants.

Incremental runs re-segment only the channel's tail: from the start of the
latest conversation episode onward (everything earlier is closed and can't
change — settled boundaries are frozen; with the llm method the preceding
SEG_LLM_CONTEXT lines are passed as context only).  Episodes in that tail are deleted and rebuilt, so their ids change.
Burst runs that straddle the resume point can be judged slightly differently
than a full rebuild would; `rebuild=True` is authoritative.

System messages (joins, pins, boosts…) are excluded from episodes.

Run standalone (e.g. to tune thresholds without the bot):
    python -m scrollback.ingest.segmenter --guild <id> [--rebuild] [--db NAME]
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg2.extras

from ..config import (
    BOT_GAME_TRIGGERS,
    SEG_FRAGMENT_MERGE_MIN,
    SEG_HARD_GAP_HOURS,
    SEG_LLM_CONTEXT,
    SEG_MAX_EPISODE_MESSAGES,
    SEG_METHOD,
    SEG_MIN_FRAGMENT,
    SEG_RECENT_WINDOW,
    SEG_REOPEN_MIN_AGE_HOURS,
    SEG_TOPIC_SHIFT_GAP_MIN,
)
from ..db import get_conn
from ..identity import NameBook
from .burst_detector import BurstRecord, _make_record, _norm, detect_bursts
from .topic_boundaries import find_topic_starts

# Message types that carry user conversation; everything else is a system event
_CONVERSATIONAL_TYPES = {
    "default", "reply", "chat_input_command", "context_menu_command", "thread_starter_message",
}
_MENTION_RE = re.compile(r"<@!?(\d+)>")
_SNIPPET_CHARS = 80


# ─── Pure segmentation ───────────────────────────────────────────────────────

@dataclass
class EpisodeDraft:
    messages: list[dict] = field(default_factory=list)
    parent_draft: int | None = None        # index of a parent draft in the same run
    parent_episode_id: int | None = None   # id of an existing parent episode in the DB
    burst: BurstRecord | None = None


def trigger_only(messages: list[dict], triggers, exclude: set[int]) -> set[int]:
    """Ids of human messages that are nothing but a trigger phrase."""
    return {
        m["id"] for m in messages
        if m["id"] not in exclude and not m.get("author_is_bot") and _norm(m["content"]) in triggers
    }


def segment_messages(
    messages: list[dict],
    bursts: list[BurstRecord],
    prior_episode_of: dict[int, int] | None = None,
    topic_starts: set[int] | None = None,
    triggers=frozenset(),
    msg_time: dict | None = None,
) -> list[EpisodeDraft]:
    """Group one channel's messages into episode drafts.

    `messages`: chronological dicts with id, author_id, created_at, reply_to_id.
    `bursts`: output of detect_bursts() over the same messages.
    `prior_episode_of`: message id -> existing conversation episode id, for
        reply targets that precede `messages` (incremental runs).
    `topic_starts`: message ids where a new topic starts (llm method); None
        selects the heuristic rules.
    `triggers`: trigger phrases; trigger-only messages are rolled up per day.
    `msg_time`: message id -> created_at for reply targets before `messages`.

    Returns conversation drafts (parents always precede children) followed by
    one draft per burst and per daily trigger rollup.
    """
    prior_episode_of = prior_episode_of or {}
    in_burst = {mid for b in bursts for mid in b.message_ids}
    rolled = trigger_only(messages, triggers, in_burst)
    convo = [m for m in messages if m["id"] not in in_burst and m["id"] not in rolled]

    if topic_starts is None:
        drafts = _segment_heuristic(convo, prior_episode_of)
    else:
        times = {**(msg_time or {}), **{m["id"]: m["created_at"] for m in messages}}
        drafts = _segment_by_topics(convo, topic_starts, prior_episode_of, times)

    by_id = {m["id"]: m for m in messages}
    for b in bursts:
        drafts.append(EpisodeDraft([by_id[i] for i in b.message_ids], burst=b))
    days: dict = {}
    for m in messages:
        if m["id"] in rolled:
            days.setdefault(m["created_at"].date(), []).append(m)
    for day_msgs in days.values():
        drafts.append(EpisodeDraft(day_msgs, burst=_make_record("greetings_games", day_msgs)))
    return drafts


def _segment_by_topics(
    convo: list[dict], topic_starts: set[int], prior_episode_of: dict[int, int], msg_time: dict
) -> list[EpisodeDraft]:
    hard_gap = timedelta(hours=SEG_HARD_GAP_HOURS)
    reopen_age = timedelta(hours=SEG_REOPEN_MIN_AGE_HOURS)
    drafts: list[EpisodeDraft] = []
    draft_of: dict[int, int] = {}

    for m in convo:
        cur = drafts[-1] if drafts else None
        if cur is None or m["id"] in topic_starts or m["created_at"] - cur.messages[-1]["created_at"] >= hard_gap:
            drafts.append(EpisodeDraft([m]))
        elif len(cur.messages) >= SEG_MAX_EPISODE_MESSAGES:
            drafts.append(EpisodeDraft([m], parent_draft=len(drafts) - 1))
        else:
            cur.messages.append(m)
        idx = len(drafts) - 1
        draft_of[m["id"]] = idx

        # A reply to an old message links this episode to that conversation
        target = m["reply_to_id"]
        d = drafts[idx]
        if target and d.parent_draft is None and d.parent_episode_id is None:
            if m["created_at"] - msg_time.get(target, m["created_at"]) >= reopen_age:
                if draft_of.get(target, idx) != idx:
                    d.parent_draft = draft_of[target]
                elif target in prior_episode_of:
                    d.parent_episode_id = prior_episode_of[target]

    # Merge one-line tangents into the topic before them
    merge_gap = timedelta(minutes=SEG_FRAGMENT_MERGE_MIN)
    merged: list[EpisodeDraft] = []
    new_index: dict[int, int] = {}
    for i, d in enumerate(drafts):
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and len(d.messages) < SEG_MIN_FRAGMENT
            and d.parent_draft is None and d.parent_episode_id is None
            and d.messages[0]["created_at"] - prev.messages[-1]["created_at"] < merge_gap
            and len(prev.messages) + len(d.messages) <= SEG_MAX_EPISODE_MESSAGES
        ):
            prev.messages.extend(d.messages)
        else:
            merged.append(d)
        new_index[i] = len(merged) - 1
    for d in merged:
        if d.parent_draft is not None:
            d.parent_draft = new_index[d.parent_draft]
    return merged


def _segment_heuristic(convo: list[dict], prior_episode_of: dict[int, int]) -> list[EpisodeDraft]:
    hard_gap  = timedelta(hours=SEG_HARD_GAP_HOURS)
    shift_gap = timedelta(minutes=SEG_TOPIC_SHIFT_GAP_MIN)

    drafts: list[EpisodeDraft] = []
    draft_of: dict[int, int] = {}   # message id -> draft index
    active: int | None = None

    def start(m: dict, parent_draft: int | None = None, parent_id: int | None = None) -> None:
        nonlocal active
        drafts.append(EpisodeDraft([m], parent_draft, parent_id))
        active = len(drafts) - 1
        draft_of[m["id"]] = active

    for m in convo:
        reply_draft = draft_of.get(m["reply_to_id"]) if m["reply_to_id"] else None
        reply_prior = prior_episode_of.get(m["reply_to_id"]) if m["reply_to_id"] else None

        if active is None:
            start(m, reply_draft, reply_prior)
            continue

        if reply_prior is not None or (reply_draft is not None and reply_draft != active):
            start(m, reply_draft, reply_prior)
            continue

        cur = drafts[active]
        gap = m["created_at"] - cur.messages[-1]["created_at"]
        recent = {x["author_id"] for x in cur.messages[-SEG_RECENT_WINDOW:]}

        if reply_draft is None and gap >= hard_gap:
            start(m)
        elif reply_draft is None and gap >= shift_gap and m["author_id"] not in recent:
            start(m)
        elif len(cur.messages) >= SEG_MAX_EPISODE_MESSAGES:
            start(m, parent_draft=active)
        else:
            cur.messages.append(m)
            draft_of[m["id"]] = active
    return drafts


# ─── Transcript formatting ───────────────────────────────────────────────────

def _render_message(m: dict, book: NameBook, reply_targets: dict[int, dict]) -> str:
    """One transcript line.  People appear as name[tag]: the name they had at
    the time (best known) and their permanent tag (see identity.py)."""
    at = m["created_at"]
    text = _MENTION_RE.sub(lambda mo: "@" + book.label(int(mo.group(1)), at), m["content"]).strip()
    extras = []
    for a in m.get("attachments") or []:
        extras.append(f"[attachment: {a.get('filename', '?')}]")
    for e in m.get("embeds") or []:
        parts = [p for p in (e.get("title"), e.get("description")) if p]
        if parts:
            extras.append(f"[embed: {' — '.join(parts)[:300]}]")
    for s in m.get("stickers") or []:
        extras.append(f"[sticker: {s.get('name', '?')}]")
    body = " ".join([text, *extras]).strip()
    if m.get("forwarded"):
        body = f"[forwarded] {body}"

    reply = ""
    target = reply_targets.get(m["reply_to_id"]) if m["reply_to_id"] else None
    if target:
        snippet = " ".join(target["content"].split())[:_SNIPPET_CHARS]
        reply = f" (↪ {book.label(target['author_id'], target['created_at'])}: {snippet})"
    elif m["reply_to_id"]:
        reply = " (↪ unknown message)"

    return f"[{at:%Y-%m-%d %H:%M}] {book.label(m['author_id'], at)}{reply}: {body}"


def _render_transcript(d: EpisodeDraft, book: NameBook, reply_targets) -> str:
    if d.burst is None:
        return "\n".join(_render_message(m, book, reply_targets) for m in d.messages)

    b = d.burst
    by_id = {m["id"]: m for m in d.messages}
    who = ", ".join(book.label(p, b.started_at) for p in b.participant_ids)
    header = [
        f"[{b.burst_type}] {b.started_at:%Y-%m-%d %H:%M} – {b.ended_at:%Y-%m-%d %H:%M} "
        f"· {b.message_count} messages",
        f"Participants: {who}",
    ]
    if b.trigger_phrases:
        header.append("Common phrases: " + ", ".join(b.trigger_phrases[:5]))
    header.append("Sample:")
    sample = [_render_message(by_id[i], book, reply_targets) for i in b.sample_msg_ids]
    return "\n".join(header + sample)


# ─── DB layer ────────────────────────────────────────────────────────────────

def _resume_point(cur, guild_id: int, channel_id: int) -> tuple[bool, int | None]:
    """Return (has_work, resume_from_message_id).  None = segment everything."""
    cur.execute(
        "SELECT MAX(last_message_id), "
        "       MAX(first_message_id) FILTER (WHERE burst_type IS NULL), "
        "       MAX(first_message_id) "
        "FROM episodes WHERE guild_id = %s AND channel_id = %s",
        (guild_id, channel_id),
    )
    last_seg, last_conv_start, last_any_start = cur.fetchone()
    if last_seg is None:
        return True, None
    cur.execute(
        "SELECT 1 FROM messages WHERE guild_id = %s AND channel_id = %s AND id > %s LIMIT 1",
        (guild_id, channel_id, last_seg),
    )
    if cur.fetchone() is None:
        return False, None
    # Everything before the latest conversation episode is closed.  With no
    # conversation episodes yet, resume from the latest burst.
    return True, last_conv_start if last_conv_start is not None else last_any_start


def _load_messages(cur, guild_id: int, channel_id: int, from_id: int | None,
                   before_id: int | None = None) -> list[dict]:
    cur.execute(
        """
        SELECT m.id, m.channel_id, m.author_id, COALESCE(i.is_bot, FALSE) AS author_is_bot,
               m.content, m.created_at, m.reply_to_id, m.msg_type,
               m.attachments, m.embeds, m.stickers, m.forwarded,
               COALESCE(i.display_name, i.username, m.author_id::text) AS name
        FROM messages m
        LEFT JOIN identities i ON i.user_id = m.author_id AND i.guild_id = m.guild_id
        WHERE m.guild_id = %s AND m.channel_id = %s AND (%s::bigint IS NULL OR m.id >= %s)
          AND (%s::bigint IS NULL OR m.id < %s)
        ORDER BY m.id
        """,
        (guild_id, channel_id, from_id, from_id, before_id, before_id),
    )
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _load_reply_targets(cur, ids: list[int], channel_id: int) -> dict[int, dict]:
    """Reply targets stored before the resume point: name, content, and their
    conversation episode (bursts are never reopened by a reply).  Only from
    the same channel: a reference elsewhere is never followed."""
    if not ids:
        return {}
    cur.execute(
        """
        SELECT m.id, COALESCE(i.display_name, i.username, m.author_id::text), m.content,
               CASE WHEN e.burst_type IS NULL THEN e.id END, m.created_at, m.author_id
        FROM messages m
        LEFT JOIN identities i ON i.user_id = m.author_id AND i.guild_id = m.guild_id
        LEFT JOIN episodes e ON e.id = m.episode_id
        WHERE m.id = ANY(%s) AND m.channel_id = %s
        """,
        (ids, channel_id),
    )
    return {r[0]: {"name": r[1], "content": r[2], "episode_id": r[3], "created_at": r[4], "author_id": r[5]}
            for r in cur.fetchall()}


def _load_context(cur, guild_id: int, channel_id: int, before_id: int, n: int) -> list[dict]:
    """The last n conversational messages before before_id (already segmented)."""
    cur.execute(
        """
        SELECT m.id, m.author_id, COALESCE(i.is_bot, FALSE) AS author_is_bot, m.content,
               m.created_at, m.reply_to_id, m.attachments, m.stickers,
               COALESCE(i.display_name, i.username, m.author_id::text) AS name
        FROM messages m
        LEFT JOIN identities i ON i.user_id = m.author_id AND i.guild_id = m.guild_id
        JOIN episodes e ON e.id = m.episode_id AND e.burst_type IS NULL
        WHERE m.guild_id = %s AND m.channel_id = %s AND m.id < %s
        ORDER BY m.id DESC LIMIT %s
        """,
        (guild_id, channel_id, before_id, n),
    )
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in reversed(cur.fetchall())]


def _as_target(m: dict) -> dict:
    return {"name": m["name"], "content": m["content"], "author_id": m["author_id"], "created_at": m["created_at"]}


def _channel_triggers(cur, guild_id: int, channel_id: int) -> frozenset[str]:
    """Configured trigger phrases plus any the profiler learned for this channel."""
    cur.execute(
        "SELECT detected_patterns -> 'bot_game' -> 'trigger_phrases' "
        "FROM channel_profiles WHERE guild_id = %s AND channel_id = %s",
        (guild_id, channel_id),
    )
    row = cur.fetchone()
    learned = row[0] if row and row[0] else []
    return BOT_GAME_TRIGGERS | {p.lower() for p in learned}


def segment_channel(cur, guild_id: int, channel_id: int, rebuild: bool = False,
                    backfill: bool = False) -> dict:
    """(Re)build episodes for one channel.  Returns {'episodes': n, 'bursts': n}.

    backfill=True segments only messages older than the channel's first
    existing episode (history fetched with backfill_channel); existing
    episodes are left exactly as they are, so nothing is re-indexed.  The
    seam with the existing history is a hard boundary."""
    before_id = None
    if backfill:
        cur.execute("SELECT MIN(first_message_id) FROM episodes WHERE guild_id = %s AND channel_id = %s",
                    (guild_id, channel_id))
        before_id = cur.fetchone()[0]
        if before_id is None:            # nothing segmented yet: an ordinary first run
            backfill = False
    if backfill:
        resume_from = None
        cur.execute("SELECT 1 FROM messages WHERE guild_id = %s AND channel_id = %s AND id < %s "
                    "AND episode_id IS NULL LIMIT 1", (guild_id, channel_id, before_id))
        if cur.fetchone() is None:
            return {"episodes": 0, "bursts": 0}
    elif rebuild:
        resume_from = None
    else:
        has_work, resume_from = _resume_point(cur, guild_id, channel_id)
        if not has_work:
            return {"episodes": 0, "bursts": 0}

    # Drop the part about to be (re)built: the tail, everything, or (backfill)
    # anything partially built before the first existing episode
    if backfill:
        cur.execute("UPDATE messages SET episode_id = NULL WHERE guild_id = %s AND channel_id = %s "
                    "AND id < %s", (guild_id, channel_id, before_id))
        cur.execute("DELETE FROM episodes WHERE guild_id = %s AND channel_id = %s AND first_message_id < %s",
                    (guild_id, channel_id, before_id))
    else:
        cur.execute(
            "UPDATE messages SET episode_id = NULL "
            "WHERE guild_id = %s AND channel_id = %s AND (%s::bigint IS NULL OR id >= %s)",
            (guild_id, channel_id, resume_from, resume_from),
        )
        cur.execute(
            "DELETE FROM episodes "
            "WHERE guild_id = %s AND channel_id = %s AND (%s::bigint IS NULL OR first_message_id >= %s)",
            (guild_id, channel_id, resume_from, resume_from),
        )

    loaded = _load_messages(cur, guild_id, channel_id, resume_from, before_id)
    messages = [m for m in loaded if m["msg_type"] in _CONVERSATIONAL_TYPES]
    if not messages:
        return {"episodes": 0, "bursts": 0}

    by_id = {m["id"]: m for m in loaded}
    outside = list({m["reply_to_id"] for m in messages if m["reply_to_id"] and m["reply_to_id"] not in by_id})
    prior = _load_reply_targets(cur, outside, channel_id)
    reply_targets = {**prior, **{i: _as_target(m) for i, m in by_id.items()}}
    prior_episode_of = {i: t["episode_id"] for i, t in prior.items() if t["episode_id"] is not None}

    book = NameBook(cur, guild_id)

    triggers = _channel_triggers(cur, guild_id, channel_id)
    bursts = detect_bursts(messages, triggers)
    msg_time = {i: t["created_at"] for i, t in prior.items()}

    topic_starts = None
    if SEG_METHOD == "llm":
        excluded = {mid for b in bursts for mid in b.message_ids}
        excluded |= trigger_only(messages, triggers, excluded)
        convo = [m for m in messages if m["id"] not in excluded]
        context = _load_context(cur, guild_id, channel_id, resume_from, SEG_LLM_CONTEXT) if resume_from else []
        reply_names = {i: t["name"] for i, t in reply_targets.items()}
        topic_starts = find_topic_starts(cur, guild_id, context + convo, book.current, reply_names, len(context))

    drafts = segment_messages(messages, bursts, prior_episode_of, topic_starts, triggers, msg_time)

    draft_ids: list[int] = []
    assignments: list[tuple[int, int]] = []
    for d in drafts:
        parent = draft_ids[d.parent_draft] if d.parent_draft is not None else d.parent_episode_id
        transcript = _render_transcript(d, book, reply_targets)
        meta = None
        if d.burst:
            meta = json.dumps({
                "trigger_phrases": d.burst.trigger_phrases,
                "bot_ids":         d.burst.bot_ids,
                "sample_msg_ids":  d.burst.sample_msg_ids,
            })
        cur.execute(
            """
            INSERT INTO episodes
                (guild_id, channel_id, first_message_id, last_message_id, parent_episode_id,
                 started_at, ended_at, message_count, participant_ids,
                 burst_type, burst_meta, transcript, search_tsv)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_tsvector('english', %s))
            RETURNING id
            """,
            (
                guild_id, channel_id, d.messages[0]["id"], d.messages[-1]["id"], parent,
                d.messages[0]["created_at"], d.messages[-1]["created_at"], len(d.messages),
                sorted({m["author_id"] for m in d.messages}),
                d.burst.burst_type if d.burst else None, meta, transcript, transcript,
            ),
        )
        ep_id = cur.fetchone()[0]
        draft_ids.append(ep_id)
        assignments.extend((m["id"], ep_id) for m in d.messages)

    psycopg2.extras.execute_values(
        cur,
        "UPDATE messages m SET episode_id = v.eid FROM (VALUES %s) AS v(mid, eid) WHERE m.id = v.mid",
        assignments,
        page_size=1000,
    )
    n_bursts = sum(1 for d in drafts if d.burst)
    return {"episodes": len(drafts) - n_bursts, "bursts": n_bursts}


def link_reopened(cur, guild_id: int, channel_id: int) -> int:
    """Link conversations to the older conversation they reply into (a reply
    at least SEG_REOPEN_MIN_AGE_HOURS after its target), where not linked yet.
    Catches what a single segmentation run can't see: replies into history
    that was backfilled later, or episodes built by other means.  Free (SQL)."""
    cur.execute(
        """
        WITH links AS (
          SELECT DISTINCT ON (m.episode_id) m.episode_id AS child, t.episode_id AS parent
          FROM messages m
          JOIN messages t ON t.id = m.reply_to_id
          JOIN episodes ce ON ce.id = m.episode_id AND ce.burst_type IS NULL AND ce.parent_episode_id IS NULL
          JOIN episodes pe ON pe.id = t.episode_id AND pe.burst_type IS NULL
          WHERE m.guild_id = %s AND m.channel_id = %s AND t.channel_id = m.channel_id
            AND t.episode_id <> m.episode_id
            AND m.created_at - t.created_at >= %s AND pe.started_at < ce.started_at
          ORDER BY m.episode_id, m.id)
        UPDATE episodes e SET parent_episode_id = l.parent FROM links l WHERE e.id = l.child
        """,
        (guild_id, channel_id, timedelta(hours=SEG_REOPEN_MIN_AGE_HOURS)),
    )
    return cur.rowcount


def rerender_channel(cur, guild_id: int, channel_id: int, only: set[int] | None = None) -> int:
    """Re-render every episode transcript in a channel (or just the episodes
    in `only`) from its messages, without re-segmenting — run after the name
    timeline improves or stored messages were corrected.  Changed
    episodes lose their summary and embedding so enrichment redoes them
    (cached by content hash, so unchanged text costs nothing).  Returns the
    number of transcripts that changed."""
    loaded = _load_messages(cur, guild_id, channel_id, None)
    by_id = {m["id"]: m for m in loaded}
    cur.execute("SELECT id, episode_id FROM messages WHERE guild_id = %s AND channel_id = %s "
                "AND episode_id IS NOT NULL ORDER BY id", (guild_id, channel_id))
    members: dict[int, list[dict]] = {}
    for mid, ep in cur.fetchall():
        members.setdefault(ep, []).append(by_id[mid])
    outside = list({m["reply_to_id"] for m in loaded if m["reply_to_id"] and m["reply_to_id"] not in by_id})
    reply_targets = {**_load_reply_targets(cur, outside, channel_id), **{i: _as_target(m) for i, m in by_id.items()}}
    book = NameBook(cur, guild_id)

    cur.execute("SELECT id, burst_type, transcript FROM episodes WHERE guild_id = %s AND channel_id = %s",
                (guild_id, channel_id))
    changed = 0
    for ep_id, burst_type, old in cur.fetchall():
        msgs = members.get(ep_id)
        if not msgs or (only is not None and ep_id not in only):
            continue
        draft = EpisodeDraft(msgs, burst=_make_record(burst_type, msgs) if burst_type else None)
        new = _render_transcript(draft, book, reply_targets)
        if new != old:
            changed += 1
            cur.execute("UPDATE episodes SET transcript = %s, summary = NULL, "
                        "search_tsv = to_tsvector('english', %s) WHERE id = %s", (new, new, ep_id))
            cur.execute("DELETE FROM episode_embeddings WHERE episode_id = %s", (ep_id,))
    return changed


def rerender_guild(guild_id: int) -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT channel_id FROM episodes WHERE guild_id = %s", (guild_id,))
        channels = [r[0] for r in cur.fetchall()]
    total = 0
    for channel_id in channels:
        with get_conn() as conn:
            total += rerender_channel(conn.cursor(), guild_id, channel_id)
    print(f"[SEGMENT] re-rendered: {total} transcripts changed")
    return total


def segment_guild(guild_id: int, rebuild: bool = False, backfill: bool = False) -> dict[int, dict]:
    """Segment every non-blocked channel with stored messages.  One transaction
    per channel.  Returns {channel_id: {'episodes': n, 'bursts': n}}."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT channel_id FROM messages WHERE guild_id = %s "
            "AND channel_id NOT IN (SELECT channel_id FROM blocked_channels WHERE guild_id = %s)",
            (guild_id, guild_id),
        )
        channels = [r[0] for r in cur.fetchall()]

    results = {}
    for channel_id in channels:
        with get_conn() as conn:
            cur = conn.cursor()
            results[channel_id] = segment_channel(cur, guild_id, channel_id, rebuild, backfill)
            results[channel_id]["linked"] = link_reopened(cur, guild_id, channel_id)
        r = results[channel_id]
        print(f"[SEGMENT] channel {channel_id}: {r['episodes']} episodes, {r['bursts']} bursts, "
              f"{r['linked']} linked to older conversations")
    return results


if __name__ == "__main__":
    from ..db import init_pool

    ap = argparse.ArgumentParser(description="Build episodes from stored messages.")
    ap.add_argument("--guild", type=int, required=True)
    ap.add_argument("--rebuild", action="store_true", help="discard and rebuild all episodes")
    ap.add_argument("--backfill", action="store_true",
                    help="segment only backfilled history older than existing episodes (no re-indexing)")
    ap.add_argument("--rerender", action="store_true",
                    help="only re-render transcripts (after name data changes); no re-segmenting")
    ap.add_argument("--db", help="database name (default: DB_NAME from .env)")
    args = ap.parse_args()

    init_pool(dbname=args.db)
    from .joblock import JobLock, ServerBusy
    try:
        with JobLock(args.guild):
            if args.rerender:
                rerender_guild(args.guild)
            else:
                segment_guild(args.guild, rebuild=args.rebuild, backfill=args.backfill)
    except ServerBusy as e:
        print(e)
