"""Period digests — what happened in a channel each week and each month.

Built after summaries, from the episodes that started in the period: each
conversation contributes its summary (or its transcript, if too short to have
been summarized) and each collapsed burst its one-line header.  Haiku writes
a short overview whose points cite episode ids, giving the answering model a
zoom level between single conversations and the whole history — for broad
questions like "what has X been up to this year".

A month too busy to fit in one prompt (over DIGEST_MAX_INPUT_CHARS of episode
lines) is written from its weekly digests instead, which keep their (ep N)
citations; weeks are therefore written first.  Anything still too big (a
very busy week) is digested in parts and the parts merged, so no server is
too busy to digest.  A failed digest is retried on the next run.

Digests are regenerated only when their input changes (input_hash), so past
periods are written once and only the current week/month refresh on sync.

Run standalone:
    python -m scrollback.ingest.digests --guild <id> [--db NAME]
"""
from __future__ import annotations

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from .. import bedrock
from ..config import LLM_CONCURRENCY, SUMMARY_MODEL_ID
from ..db import get_conn

_SAVE_EVERY = 50   # digests are written every this many
from ..guild_data import answerable_channel_sql

DIGEST_SYSTEM = """\
You write the {period} digest for one channel of a Discord server: an overview \
of what happened, for a search tool that answers questions about the server's \
history. You get every conversation from the {period}, each as a summary or a \
short transcript, tagged with its episode id.

Write {length} as plain bullet points, no preamble:
- the main things that happened: events, plans and how they turned out, \
announcements, arguments, storylines that ran across several days
- news about members: trips, moves, new jobs, milestones, changes they \
mentioned about themselves
- running jokes and bits that came up, and who was involved
End each bullet with the ids it draws on, like (ep 123, 456).

Write people exactly as they appear, name[tag] (e.g. alex[u3]): the tag \
identifies the person, since people rename and borrow each other's names. \
Keep specific terms (games, places, nicknames) verbatim. Say plainly when something was a joke rather than real. \
Describe only what is in the material."""

_LENGTH = {"week": "8-15 bullets", "month": "12-25 bullets"}
_SHORT_TRANSCRIPT_CHARS = 400
# ~3.15 chars per token on this kind of input; keeps a prompt well under
# Haiku's 200k-token context.
DIGEST_MAX_INPUT_CHARS = 450_000


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def _episode_line(ep: tuple) -> str:
    ep_id, started, burst_type, summary, transcript = ep
    when = f"{started:%a %d %b %H:%M}"
    if burst_type:
        body = f"[{burst_type}] " + transcript.splitlines()[0]
    elif summary:
        body = summary
    else:
        body = " / ".join(transcript.splitlines())[:_SHORT_TRANSCRIPT_CHARS]
    return f"(ep {ep_id}, {when}) {body}"


def _from_weeks_note(start: date) -> str:
    return (f"This month was too busy to list every conversation, so you get its weekly digests "
            f"instead. Cover only {start:%B %Y} (the first and last weeks may spill into the "
            f"neighbouring months), and keep the (ep N) citations from the weekly digests.\n\n")


def _week_lines(weeks: dict[date, str], month: date) -> list[str]:
    """Weekly digests overlapping the month, labelled by week."""
    end = _next_month(month)
    return [f"Week of {w:%a %d %b %Y}:\n{text}" for w, text in sorted(weeks.items())
            if w + timedelta(days=7) > month and w < end]


def _write(period: str, start: date, lines: list[str], note: str = "") -> str | None:
    try:
        resp = bedrock.claude().messages.create(
            model=SUMMARY_MODEL_ID,
            max_tokens=4096,
            system=DIGEST_SYSTEM.format(period=period, length=_LENGTH[period]),
            messages=[{"role": "user", "content":
                       note + f"{period.title()} starting {start:%A %d %B %Y}:\n\n" + "\n".join(lines)}],
        )
    except Exception as e:
        print(f"[DIGEST] {period} {start} failed: {type(e).__name__}: {e}")
        return None
    if resp.stop_reason == "refusal":
        return "(digest unavailable)"
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def _chunks(lines: list[str], limit: int) -> list[list[str]]:
    out, cur, size = [], [], 0
    for line in lines:
        line = line[:limit]
        if cur and size + len(line) + 1 > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    return out + ([cur] if cur else [])


def _write_period(period: str, start: date, lines: list[str], note: str = "") -> str | None:
    """Write a digest; if the input is too big for one prompt, digest it in
    parts and merge them.  None if any call failed (retried next run)."""
    if len("\n".join(lines)) <= DIGEST_MAX_INPUT_CHARS:
        return _write(period, start, lines, note)
    parts = _chunks(lines, DIGEST_MAX_INPUT_CHARS)
    print(f"[DIGEST] {period} {start}: too big for one prompt, writing it in {len(parts)} parts")
    texts = [_write(period, start, part, note + f"This is part {i} of {len(parts)} of the {period}, "
                                              "in time order; digest just this part.\n\n")
             for i, part in enumerate(parts, 1)]
    if any(t is None for t in texts):
        return None
    return _write(period, start, [f"Part {i}:\n{t}" for i, t in enumerate(texts, 1)],
                  f"This {period} was too busy for one pass, so you get digests of its {len(parts)} "
                  "parts in time order. Merge them into one digest of the whole period, keeping "
                  "their (ep N) citations.\n\n")


def _save_digests(guild_id: int, period: str, chunk: list, texts: list) -> tuple[int, int]:
    """Write a chunk of digests.  Returns (written, failed)."""
    written = failed = 0
    with get_conn() as conn:
        cur = conn.cursor()
        for ((channel_id, _, start), _, _, h, n), text in zip(chunk, texts):
            if text is None:
                failed += 1
                continue
            end = start + timedelta(days=7) if period == "week" else _next_month(start)
            cur.execute(
                """
                INSERT INTO digests (guild_id, channel_id, period, period_start, period_end,
                                     episode_count, digest, input_hash, model_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (guild_id, channel_id, period, period_start) DO UPDATE SET
                    period_end = EXCLUDED.period_end, episode_count = EXCLUDED.episode_count,
                    digest = EXCLUDED.digest, input_hash = EXCLUDED.input_hash,
                    model_id = EXCLUDED.model_id, created_at = NOW()
                """,
                (guild_id, channel_id, period, start, end, n, text, h, SUMMARY_MODEL_ID),
            )
            written += 1
    return written, failed


def build_digests(guild_id: int) -> dict:
    """Create or refresh week and month digests for every channel.
    Returns {'written': n, 'unchanged': n, 'failed': n}."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT channel_id, id, started_at, burst_type, summary, transcript FROM episodes "
            "WHERE guild_id = %s ORDER BY channel_id, started_at",
            (guild_id,),
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT channel_id, period, period_start, input_hash FROM digests WHERE guild_id = %s",
            (guild_id,),
        )
        existing = {(c, p, s): h for c, p, s, h in cur.fetchall()}

    groups: dict[tuple, list[tuple]] = {}
    for channel_id, *ep in rows:
        d = ep[1].date()
        groups.setdefault((channel_id, "week", _week_start(d)), []).append(tuple(ep))
        groups.setdefault((channel_id, "month", _month_start(d)), []).append(tuple(ep))

    written = failed = 0
    unchanged = 0
    weeks: dict[int, dict[date, str]] = {}  # channel_id -> week_start -> digest text
    for period in ("week", "month"):
        if period == "month":               # months may be built from the weeks just written
            with get_conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT channel_id, period_start, digest FROM digests "
                            "WHERE guild_id = %s AND period = 'week'", (guild_id,))
                for c, w, text in cur.fetchall():
                    weeks.setdefault(c, {})[w] = text
        todo = []
        for key, eps in groups.items():
            channel_id, p, start = key
            if p != period:
                continue
            lines, note = [_episode_line(e) for e in eps], ""
            if period == "month" and len("\n".join(lines)) > DIGEST_MAX_INPUT_CHARS:
                lines, note = _week_lines(weeks.get(channel_id, {}), start), _from_weeks_note(start)
            h = hashlib.sha256((note + "\n".join(lines) + DIGEST_SYSTEM + SUMMARY_MODEL_ID).encode()).hexdigest()
            if existing.get(key) != h:
                todo.append((key, lines, note, h, len(eps)))
        unchanged += sum(1 for k in groups if k[1] == period) - len(todo)

        with ThreadPoolExecutor(max_workers=LLM_CONCURRENCY) as pool:
            for c0 in range(0, len(todo), _SAVE_EVERY):     # saved as they go: a crash loses one chunk
                chunk = todo[c0:c0 + _SAVE_EVERY]
                texts = list(pool.map(lambda t: _write_period(t[0][1], t[0][2], t[1], t[2]), chunk))
                written_now, failed_now = _save_digests(guild_id, period, chunk, texts)
                written += written_now
                failed += failed_now
    print(f"[DIGEST] written {written}, unchanged {unchanged}" + (f", FAILED {failed}" if failed else ""))
    return {"written": written, "unchanged": unchanged, "failed": failed}


def get_digests(guild_id: int, period: str, after: str | None, before: str | None) -> list[dict]:
    """Digests overlapping [after, before), oldest first, across all channels."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT channel_id, period_start, period_end, episode_count, digest FROM digests d
            WHERE guild_id = %s AND period = %s
              AND (%s::date IS NULL OR period_end > %s::date)
              AND (%s::date IS NULL OR period_start < %s::date)
              AND {answerable_channel_sql('d')}
            ORDER BY period_start, channel_id
            """,
            (guild_id, period, after, after, before, before),
        )
        cols = ["channel_id", "period_start", "period_end", "episode_count", "digest"]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


if __name__ == "__main__":
    from ..db import init_pool

    ap = argparse.ArgumentParser(description="Build week/month digests.")
    ap.add_argument("--guild", type=int, required=True)
    ap.add_argument("--db", help="database name (default: DB_NAME from .env)")
    args = ap.parse_args()

    init_pool(dbname=args.db)
    from .joblock import JobLock, ServerBusy
    try:
        with JobLock(args.guild):
            build_digests(args.guild)
    except ServerBusy as e:
        print(e)
