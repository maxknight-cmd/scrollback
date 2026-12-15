"""Episode enrichment: summaries, embeddings, digests.

Runs after segmentation, over episodes that still need work:

  1. Summarize: conversation episodes with transcripts of at least
     SUMMARY_MIN_CHARS get a short summary from SUMMARY_MODEL_ID (Haiku).
     The summary is searchable (folded into search_tsv) and leads the
     embedding input, so a long rambling episode still embeds by its gist.
     Short episodes and collapsed bursts skip this (nothing to summarize).
  2. Embed: every episode whose summary is settled gets a Titan embedding of
     "summary + transcript" (truncated to EMBED_MAX_CHARS for the embedding
     input only).
  3. Digests: week/month overviews built from the summaries (digests.py).

Summaries check the server's derivation cache first (ingest/cache.py: keyed
by a hash of the exact input + model), so re-segmenting — which deletes and
recreates episodes — only pays for episodes whose text actually changed.
Embeddings aren't cached: Titan is cheap enough to redo.

Backfill note: this calls Bedrock on demand with LLM_CONCURRENCY workers.
For a multi-year backfill, Bedrock Batch Inference is ~half price; worth
switching once real per-episode costs are known from a pilot.

Run standalone:
    python -m scrollback.ingest.embedder --guild <id> [--db NAME]
"""
from __future__ import annotations

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor

import psycopg2.extras

from .. import bedrock
from ..config import (
    EMBED_MAX_CHARS,
    EMBED_MODEL_ID,
    LLM_CONCURRENCY,
    SUMMARY_MIN_CHARS,
    SUMMARY_MODEL_ID,
)
from ..db import get_conn
from . import cache

SUMMARY_SYSTEM = """\
You summarize one segment of a Discord server's chat log for a search index. \
Later, people will ask questions like "when did we talk about X", "what did Y \
say about Z", or "what's the story behind that joke", and your summary is how \
this segment gets found.

Write 2-4 plain sentences, no preamble:
- what was discussed, and any outcome, decision, or plan
- who said what notable things, using the names exactly as they appear
- facts people stated about themselves (jobs, moves, purchases, preferences)
- running jokes, bits, or memorable lines — and say plainly when something \
was a joke or sarcasm rather than a sincere statement

Keep names and specific terms (games, places, products, nicknames) verbatim \
so keyword search can match them. People appear as name[tag] (e.g. alex[u3]): \
the tag identifies the person, so write each person as name[tag] too — people \
sometimes rename or borrow each other's names. Describe only what is in the log."""


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\0")
    return h.hexdigest()


def _summarize(transcript: str) -> str | None:
    """Return a summary, '' if the model declined, None on error (retry next run)."""
    try:
        resp = bedrock.claude().messages.create(
            model=SUMMARY_MODEL_ID,
            max_tokens=1024,
            system=SUMMARY_SYSTEM,
            messages=[{"role": "user", "content": f"<chat_log>\n{transcript}\n</chat_log>"}],
        )
    except Exception as e:
        print(f"[ENRICH] summary failed: {type(e).__name__}: {e}")
        return None
    if resp.stop_reason == "refusal":
        return ""
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def _embed(text: str) -> str | None:
    try:
        return str(bedrock.embed(text))
    except Exception as e:
        print(f"[ENRICH] embedding failed: {type(e).__name__}: {e}")
        return None


SAVE_EVERY = 200   # results are written every this many, so a crash loses at most one chunk


def _run_parallel(fn, inputs: list, label: str = "", progress=None, save=None) -> list:
    """Run fn over inputs in parallel, in chunks of SAVE_EVERY; after each
    chunk, save(chunk_inputs, chunk_results) if given.  Prints progress every
    ~10%; progress(label, done, total), if given, is called every ~5% (from
    worker threads)."""
    total = len(inputs)
    step = max(total // 10, 50)
    pstep = max(total // 20, 10)
    done = [0]

    def tracked(x):
        r = fn(x)
        done[0] += 1
        if label and (done[0] % step == 0 or done[0] == total):
            print(f"[ENRICH] {label}: {done[0]}/{total}", flush=True)
        if progress and (done[0] % pstep == 0 or done[0] == total):
            progress(label, done[0], total)
        return r

    out = []
    with ThreadPoolExecutor(max_workers=LLM_CONCURRENCY) as pool:
        for start in range(0, total, SAVE_EVERY):
            chunk = inputs[start:start + SAVE_EVERY]
            results = list(pool.map(tracked, chunk))
            if save:
                save(chunk, results)
            out.extend(results)
    return out


def summarize_pending(guild_id: int, progress=None) -> int:
    """Summarize conversation episodes that need it.  Returns count summarized."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, transcript FROM episodes WHERE guild_id = %s AND burst_type IS NULL "
            "AND summary IS NULL AND length(transcript) >= %s",
            (guild_id, SUMMARY_MIN_CHARS),
        )
        rows = cur.fetchall()
        keys = [_hash(SUMMARY_SYSTEM, t) for _, t in rows]
        cached = cache.get(cur, guild_id, SUMMARY_MODEL_ID, keys)

    def save(summaries: dict[int, str], new_cache: list[tuple[str, str]]) -> None:
        if not summaries:
            return
        with get_conn() as conn:
            cur = conn.cursor()
            cache.put(cur, guild_id, SUMMARY_MODEL_ID, new_cache)
            psycopg2.extras.execute_values(
                cur,
                "UPDATE episodes e SET summary = v.summary, "
                "search_tsv = to_tsvector('english', v.summary || ' ' || e.transcript) "
                "FROM (VALUES %s) AS v(id, summary) WHERE e.id = v.id",
                list(summaries.items()),
            )

    from_cache = {i: cached[k] for (i, _), k in zip(rows, keys) if k in cached}
    save(from_cache, [])
    misses = [(i, t, k) for (i, t), k in zip(rows, keys) if k not in cached]
    written = [0]

    def save_chunk(chunk, summaries):
        done = {i: s for (i, _, _), s in zip(chunk, summaries) if s is not None}
        save(done, [(k, s) for (_, _, k), s in zip(chunk, summaries) if s is not None])
        written[0] += len(done)

    _run_parallel(lambda m: _summarize(m[1]), misses, "summarizing", progress, save_chunk)
    print(f"[ENRICH] summaries: {len(from_cache) + written[0]} ({len(from_cache)} cached)")
    return len(from_cache) + written[0]


def _embed_input(summary: str | None, transcript: str) -> str:
    text = f"{summary}\n\n{transcript}" if summary else transcript
    return text[:EMBED_MAX_CHARS]


def embed_pending(guild_id: int, progress=None) -> int:
    """Embed episodes with no embedding whose summary is settled.  Returns count."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT e.id, e.summary, e.transcript FROM episodes e
            LEFT JOIN episode_embeddings ee ON ee.episode_id = e.id
            WHERE e.guild_id = %s AND ee.episode_id IS NULL
              AND NOT (e.burst_type IS NULL AND e.summary IS NULL AND length(e.transcript) >= %s)
            """,
            (guild_id, SUMMARY_MIN_CHARS),
        )
        rows = [(i, _embed_input(s, t)) for i, s, t in cur.fetchall()]

    written = [0]

    def save_chunk(chunk, vecs):
        done = [(i, vec, EMBED_MODEL_ID) for (i, _), vec in zip(chunk, vecs) if vec is not None]
        if not done:
            return
        with get_conn() as conn:
            psycopg2.extras.execute_values(
                conn.cursor(),
                "INSERT INTO episode_embeddings (episode_id, embedding, model_id) VALUES %s "
                "ON CONFLICT (episode_id) DO NOTHING",
                done,
                template="(%s, %s::vector, %s)",
            )
        written[0] += len(done)

    _run_parallel(lambda r: _embed(r[1]), rows, "embedding", progress, save_chunk)
    print(f"[ENRICH] embeddings: {written[0]}")
    return written[0]


def _unfinished(guild_id: int) -> int:
    """Episodes still waiting for a summary or an embedding (a call failed)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT count(*) FROM episodes e
            WHERE e.guild_id = %s AND NOT EXISTS (SELECT 1 FROM episode_embeddings ee WHERE ee.episode_id = e.id)
            """,
            (guild_id,),
        )
        return cur.fetchone()[0]


def enrich_guild(guild_id: int, progress=None) -> dict:
    """Summarize, embed, then refresh week/month digests for a guild.
    'unfinished' counts episodes and digests whose calls failed; they are
    retried on the next run.  progress(stage, done, total) reports along
    the way (stage: summarizing, embedding, digests)."""
    from .digests import build_digests

    summaries = summarize_pending(guild_id, progress)
    embeddings = embed_pending(guild_id, progress)
    if progress:
        progress("digests", 0, 0)
    d = build_digests(guild_id)
    return {"summaries": summaries, "embeddings": embeddings, "digests": d["written"],
            "unfinished": _unfinished(guild_id) + d["failed"]}


if __name__ == "__main__":
    from ..db import init_pool

    ap = argparse.ArgumentParser(description="Summarize and embed pending episodes.")
    ap.add_argument("--guild", type=int, required=True)
    ap.add_argument("--db", help="database name (default: DB_NAME from .env)")
    args = ap.parse_args()

    init_pool(dbname=args.db)
    from .joblock import JobLock, ServerBusy
    try:
        with JobLock(args.guild):
            print(enrich_guild(args.guild))
    except ServerBusy as e:
        print(e)
