"""Hybrid retrieval.

Pipeline:
  1. Embed the query with Titan (same model as episodes).
  2. Dense search: ANN over episode_embeddings (cosine distance).
  3. Sparse search: OR of the query's lexemes against episodes.search_tsv
     (transcript + summary), ranked by ts_rank_cd.  OR, not AND: a natural
     language question rarely has every word in the conversation it means.
  4. Reciprocal rank fusion of the two lists.
  5. Rerank the fused candidates with Bedrock Rerank (Cohere 3.5).
  6. Return the top episodes, best first.

Optional date filters apply to every step.  order="oldest"/"newest" instead
returns episodes containing all the query's words (quoted phrases supported),
sorted by date — for "when did this first/last come up".  read_episode()
fetches one episode in full with its neighbours, so callers can show compact
excerpts and expand only what they need.

Iterative / reformulated search for oblique callbacks lives in synthesis.py:
the answering model can call retrieve() again with its own rewordings.
"""
from __future__ import annotations

from .. import bedrock
from ..config import (
    RETRIEVAL_TOP_K_DENSE,
    RETRIEVAL_TOP_K_RERANK,
    RETRIEVAL_TOP_K_SPARSE,
)
from ..db import get_conn
from ..guild_data import answerable_channel_sql

_RRF_K = 60                 # standard RRF damping constant
_RERANK_CANDIDATES = 40     # fused candidates sent to the reranker
_RERANK_DOC_CHARS = 4000    # Cohere scores ~4k tokens per query+doc; a prefix ranks fine

_EPISODE_COLS = (
    "id, guild_id, channel_id, first_message_id, parent_episode_id, started_at, ended_at, "
    "message_count, participant_ids, burst_type, summary, transcript"
)


def rrf(*rankings: list[int], k: int = _RRF_K) -> list[int]:
    """Reciprocal rank fusion: ids ordered by sum of 1/(k + rank) across lists."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, ep_id in enumerate(ranking, start=1):
            scores[ep_id] = scores.get(ep_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda i: -scores[i])


# Date range, and only channels that may be used in answers (not removed or
# on the never list).
_DATE_FILTER = "(%(after)s::date IS NULL OR e.ended_at >= %(after)s::date) " \
               "AND (%(before)s::date IS NULL OR e.started_at < %(before)s::date) " \
               f"AND {answerable_channel_sql('e')}"


def _dense(cur, guild_id: int, query_vec: list[float], k: int, after=None, before=None) -> list[int]:
    cur.execute(
        "SELECT e.id FROM episode_embeddings ee JOIN episodes e ON e.id = ee.episode_id "
        f"WHERE e.guild_id = %(g)s AND {_DATE_FILTER} "
        "ORDER BY ee.embedding <=> %(v)s::vector LIMIT %(k)s",
        {"g": guild_id, "v": str(query_vec), "k": k, "after": after, "before": before},
    )
    return [r[0] for r in cur.fetchall()]


def _by_date(cur, guild_id: int, query: str, k: int, newest: bool, after=None, before=None) -> list[int]:
    """Episodes containing all the query's words (websearch syntax: "quoted
    phrases", -exclusions), oldest or newest first."""
    cur.execute(
        f"""
        SELECT e.id FROM episodes e
        WHERE e.guild_id = %(g)s AND {_DATE_FILTER}
          AND e.search_tsv @@ websearch_to_tsquery('english', %(q)s)
        ORDER BY e.started_at {"DESC" if newest else "ASC"} LIMIT %(k)s
        """,
        {"g": guild_id, "q": query, "k": k, "after": after, "before": before},
    )
    return [r[0] for r in cur.fetchall()]


def _sparse(cur, guild_id: int, query: str, k: int, after=None, before=None) -> list[int]:
    # Lexemes come out of the english parser already stemmed, so the OR query
    # is assembled with 'simple' to avoid stemming them twice.
    cur.execute(
        f"""
        WITH q AS (
            SELECT to_tsquery('simple', string_agg(quote_literal(lexeme), ' | ')) AS q
            FROM unnest(to_tsvector('english', %(q)s))
        )
        SELECT e.id FROM episodes e, q
        WHERE e.guild_id = %(g)s AND q.q IS NOT NULL AND e.search_tsv @@ q.q AND {_DATE_FILTER}
        ORDER BY ts_rank_cd(e.search_tsv, q.q) DESC
        LIMIT %(k)s
        """,
        {"q": query, "g": guild_id, "k": k, "after": after, "before": before},
    )
    return [r[0] for r in cur.fetchall()]


def _load(cur, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    cur.execute(f"SELECT {_EPISODE_COLS} FROM episodes WHERE id = ANY(%s)", (ids,))
    cols = [c.name for c in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def _rerank_text(ep: dict) -> str:
    text = f"{ep['summary']}\n\n{ep['transcript']}" if ep["summary"] else ep["transcript"]
    return text[:_RERANK_DOC_CHARS]


def retrieve(
    guild_id: int,
    query: str,
    top_k: int = RETRIEVAL_TOP_K_RERANK,
    after: str | None = None,
    before: str | None = None,
    order: str = "relevance",
) -> list[dict]:
    """Retrieve episodes for a query: best first, or by date when order is
    "oldest"/"newest".  `after`/`before` are ISO dates (YYYY-MM-DD).

    Each dict has the episode columns plus 'score' (rerank relevance, or None
    if reranking failed or order is by date), plus 'parent_summary' and
    'parent_started_at' for the conversation this one reopened (else None).
    """
    if order in ("oldest", "newest"):
        with get_conn() as conn:
            cur = conn.cursor()
            ids = _by_date(cur, guild_id, query, top_k, order == "newest", after, before)
            episodes = _load(cur, ids)
        return _with_parents([{**episodes[i], "score": None} for i in ids])

    query_vec = bedrock.embed(query)
    with get_conn() as conn:
        cur = conn.cursor()
        fused = rrf(
            _dense(cur, guild_id, query_vec, RETRIEVAL_TOP_K_DENSE, after, before),
            _sparse(cur, guild_id, query, RETRIEVAL_TOP_K_SPARSE, after, before),
        )[:_RERANK_CANDIDATES]
        episodes = _load(cur, fused)

    candidates = [episodes[i] for i in fused]
    if not candidates:
        return []
    try:
        ranked = bedrock.rerank(query, [_rerank_text(e) for e in candidates], top_k)
        results = [{**candidates[i], "score": score} for i, score in ranked]
    except Exception as e:
        print(f"[RETRIEVE] rerank failed, using fused order: {type(e).__name__}: {e}")
        results = [{**e, "score": None} for e in candidates[:top_k]]
    return _with_parents(results)


def _with_parents(results: list[dict]) -> list[dict]:
    parent_ids = [r["parent_episode_id"] for r in results if r["parent_episode_id"]]
    with get_conn() as conn:
        parents = _load(conn.cursor(), parent_ids)
    for r in results:
        p = parents.get(r["parent_episode_id"])
        r["parent_summary"] = (p["summary"] or p["transcript"][:300]) if p else None
        r["parent_started_at"] = p["started_at"] if p else None
    return results


def read_episode(guild_id: int, episode_id: int) -> dict | None:
    """One episode in full, plus the ids of the episodes just before and after
    it in the same channel ('previous_id' / 'next_id', None at the ends)."""
    with get_conn() as conn:
        cur = conn.cursor()
        ep = _load(cur, [episode_id]).get(episode_id)
        if ep is None or ep["guild_id"] != guild_id:
            return None
        cur.execute(f"SELECT {answerable_channel_sql('e')} FROM episodes e WHERE e.id = %s", (episode_id,))
        if not cur.fetchone()[0]:
            return None
        cur.execute(
            "(SELECT id FROM episodes WHERE channel_id = %(c)s AND started_at < %(t)s "
            " ORDER BY started_at DESC LIMIT 1) UNION ALL "
            "(SELECT -id FROM episodes WHERE channel_id = %(c)s AND started_at > %(t)s "
            " ORDER BY started_at ASC LIMIT 1)",
            {"c": ep["channel_id"], "t": ep["started_at"]},
        )
        ids = [r[0] for r in cur.fetchall()]
    ep["previous_id"] = next((i for i in ids if i > 0), None)
    ep["next_id"] = next((-i for i in ids if i < 0), None)
    return _with_parents([ep])[0]
