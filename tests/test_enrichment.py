"""Tests for enrichment (summaries + embeddings), retrieval, and
answer synthesis.  Bedrock is replaced by tests/fakes.py throughout."""
from datetime import datetime, timedelta, timezone

import pytest

from scrollback import bedrock
from scrollback.bot.user import _split
from scrollback.db import get_conn
from scrollback.ingest import digests, embedder
from scrollback.query import retrieval, synthesis
from scrollback.query.retrieval import retrieve, rrf

from .fakes import FakeClaude, fake_embed, response, text_block, tool_use

GUILD, CHANNEL = 7, 1
T0 = datetime(2024, 6, 1, 20, 0, tzinfo=timezone.utc)
LONG = " ".join(["we argued about whether pineapple belongs on pizza"] * 10)


@pytest.fixture
def fake_bedrock(monkeypatch, pool_db):
    claude = FakeClaude(response([text_block("Alice and Bob debated pineapple pizza.")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(bedrock, "embed", fake_embed)
    monkeypatch.setattr(bedrock, "rerank", lambda q, docs, n: [(i, 1.0 - i / 100) for i in range(min(n, len(docs)))])
    # digests have their own tests; keep them out of the summary/embedding call counts
    monkeypatch.setattr("scrollback.ingest.digests.build_digests", lambda g: {"written": 0, "failed": 0})
    return claude


def _episode(ep_id: int, transcript: str, burst_type=None, parent=None, summary=None) -> int:
    """Insert one message + one episode; returns the episode id."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
            "VALUES (%s, %s, %s, 1, 'x', %s)",
            (ep_id, GUILD, CHANNEL, T0 + timedelta(days=ep_id)),
        )
        cur.execute(
            """
            INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id,
                parent_episode_id, started_at, ended_at, message_count, burst_type, transcript,
                summary, search_tsv)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, to_tsvector('english', %s))
            """,
            (ep_id, GUILD, CHANNEL, ep_id, ep_id, parent, T0 + timedelta(days=ep_id),
             T0 + timedelta(days=ep_id), burst_type, transcript, summary, transcript),
        )
    return ep_id


def _query(sql, *args):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, args)
        return cur.fetchall()


# ─── Enrichment ──────────────────────────────────────────────────────────────

def test_only_long_conversations_get_summaries(fake_bedrock):
    _episode(1, LONG)
    _episode(2, "[2024-06-02 20:00] Alice: lol")
    _episode(3, "[bot_game] 40 messages of fishing", burst_type="bot_game")

    assert embedder.enrich_guild(GUILD) == {"summaries": 1, "embeddings": 3, "digests": 0, "unfinished": 0}
    assert len(fake_bedrock.calls) == 1
    assert _query("SELECT id FROM episodes WHERE summary IS NOT NULL") == [(1,)]
    # the summary is keyword-searchable
    assert _query("SELECT id FROM episodes WHERE search_tsv @@ to_tsquery('english', 'debated')") == [(1,)]


def test_second_run_is_a_noop(fake_bedrock):
    _episode(1, LONG)
    embedder.enrich_guild(GUILD)
    assert embedder.enrich_guild(GUILD) == {"summaries": 0, "embeddings": 0, "digests": 0, "unfinished": 0}
    assert len(fake_bedrock.calls) == 1


def test_resegmented_episode_reuses_its_cached_summary(fake_bedrock, monkeypatch):
    _episode(1, LONG)
    embedder.enrich_guild(GUILD)
    embeds = []
    monkeypatch.setattr(bedrock, "embed", lambda t: embeds.append(t) or fake_embed(t))

    # Re-segmentation deletes and recreates the episode with identical text
    with get_conn() as conn:
        conn.cursor().execute("DELETE FROM episodes")
    _episode(2, LONG)

    assert embedder.enrich_guild(GUILD) == {"summaries": 1, "embeddings": 1, "digests": 0, "unfinished": 0}
    assert len(fake_bedrock.calls) == 1   # summary came from the cache
    assert len(embeds) == 1               # embeddings aren't cached: cheap to redo

    # the same text in another server isn't served from this server's cache
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE episodes SET guild_id = %s, summary = NULL", (GUILD + 1,))
        cur.execute("DELETE FROM episode_embeddings")
    embedder.enrich_guild(GUILD + 1)
    assert len(fake_bedrock.calls) == 2
    assert _query("SELECT guild_id FROM derivation_cache ORDER BY 1") == [(GUILD,), (GUILD + 1,)]


def test_failed_summary_is_retried_and_not_embedded_meanwhile(fake_bedrock):
    fake_bedrock.responses = [RuntimeError("throttled"), response([text_block("ok summary")])]
    _episode(1, LONG)

    assert embedder.enrich_guild(GUILD) == {"summaries": 0, "embeddings": 0, "digests": 0, "unfinished": 1}  # the failed summary, retried next run
    assert embedder.enrich_guild(GUILD) == {"summaries": 1, "embeddings": 1, "digests": 0, "unfinished": 0}


def test_declined_summary_is_settled_as_empty(fake_bedrock):
    fake_bedrock.responses = [response([], stop_reason="refusal")]
    _episode(1, LONG)
    assert embedder.enrich_guild(GUILD) == {"summaries": 1, "embeddings": 1, "digests": 0, "unfinished": 0}
    assert _query("SELECT summary FROM episodes") == [("",)]


# ─── Retrieval ───────────────────────────────────────────────────────────────

def test_rrf_rewards_agreement():
    assert rrf([1, 2, 3], [3, 1, 4]) == [1, 3, 2, 4]


def test_retrieve_finds_by_meaning_and_by_keyword(fake_bedrock):
    _episode(1, "Alice: the pineapple pizza debate continues")
    _episode(2, "Bob: anyone up for zelda tonight")
    _episode(3, "Cara: my cat knocked over the plant again")
    embedder.enrich_guild(GUILD)

    ids = [r["id"] for r in retrieve(GUILD, "pineapple pizza", top_k=3)]
    assert ids[0] == 1
    # sparse search ORs lexemes, so one matching word in a long question still hits
    ids = [r["id"] for r in retrieve(GUILD, "what was that thing about zelda last year?", top_k=3)]
    assert ids[0] == 2


def test_retrieve_falls_back_to_fused_order_if_rerank_fails(fake_bedrock, monkeypatch):
    _episode(1, "Alice: the pineapple pizza debate continues")
    embedder.enrich_guild(GUILD)

    def broken(*a):
        raise RuntimeError("rerank down")
    monkeypatch.setattr(bedrock, "rerank", broken)
    [r] = retrieve(GUILD, "pizza")
    assert r["id"] == 1 and r["score"] is None


def test_retrieve_attaches_reopened_parent_summary(fake_bedrock):
    _episode(1, "Alice: who has the speaker", summary="Planning who brings the speaker.")
    _episode(2, "Alice (↪ Bob: i can bring mine): did we sort the speaker", parent=1)
    embedder.enrich_guild(GUILD)
    r = next(r for r in retrieve(GUILD, "did we sort the speaker") if r["id"] == 2)
    assert r["parent_summary"] == "Planning who brings the speaker."


# ─── Synthesis ───────────────────────────────────────────────────────────────

def _ep(i, transcript="Alice: hello", summary=None):
    return {"id": i, "guild_id": GUILD, "channel_id": CHANNEL, "first_message_id": 100 + i,
            "started_at": T0, "ended_at": T0, "burst_type": None, "summary": summary,
            "message_count": transcript.count("\n") + 1, "transcript": transcript,
            "parent_summary": None, "parent_started_at": None}


LONG_CHAT = "\n".join(
    [f"[2024-06-0{1 + i % 5} 20:{i:02d}] Bob: filler line number {i} about nothing" for i in range(40)]
    + ["[2024-06-06 21:00] Alice: the pineapple pizza debate is back"]
    + [f"[2024-06-06 21:{i:02d}] Bob: more filler {i}" for i in range(1, 20)]
)


def test_short_excerpts_shown_whole_long_ones_as_summary_and_matches():
    ctx = synthesis._Context(GUILD)
    out = synthesis._format_results([_ep(1), _ep(2, LONG_CHAT, summary="Pizza argument.")], ctx, "pineapple pizza")
    assert 'link="https://discord.com/channels/7/1/101"' in out
    assert "<transcript>\nAlice: hello\n</transcript>" in out
    assert "<summary>Pizza argument.</summary>" in out
    assert "Alice: the pineapple pizza debate is back" in out
    assert "filler line number 3 " not in out          # unmatched lines are left out
    assert ctx.shown == [1, 2]


def test_format_results_dedupes_and_respects_budget():
    ctx = synthesis._Context(GUILD, budget=600)
    synthesis._format_results([_ep(1), _ep(2)], ctx)
    out = synthesis._format_results([_ep(1), _ep(3)], ctx)
    assert "(already shown above): excerpts 1" in out
    assert "1 more matches omitted" in out


def test_matching_lines_marks_skipped_stretches():
    out = synthesis._matching_lines(LONG_CHAT, "what about the pizza?")
    assert out.splitlines() == ["…", "[2024-06-06 21:00] Alice: the pineapple pizza debate is back", "…"]


def test_answer_runs_follow_up_search_then_answers(monkeypatch):
    claude = FakeClaude(
        response([tool_use("pineapple")], stop_reason="tool_use"),
        response([text_block("You argued about [pizza](link).")]),
    )
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    searched = []
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: searched.append(q) or [_ep(len(searched))])

    a = synthesis.answer(GUILD, "what did we argue about?", "Mia")
    assert a.text == "You argued about [pizza](link)."
    assert searched == ["what did we argue about?", "pineapple"]
    assert a.episode_ids == [1, 2]
    assert a.usage["calls"] == 2
    tool_result = claude.calls[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and 'id="2"' in tool_result["content"]


def test_answer_turns_tools_off_at_search_limit(monkeypatch):
    monkeypatch.setattr(synthesis, "QA_MAX_TOOL_CALLS", 1)
    claude = FakeClaude(
        response([tool_use("a")], stop_reason="tool_use"),
        response([text_block("done")]),
    )
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])

    assert synthesis.answer(GUILD, "q").text == "done"
    assert [c["tool_choice"] for c in claude.calls] == [{"type": "auto"}, {"type": "none"}]


def test_answer_handles_refusal(monkeypatch):
    monkeypatch.setattr(bedrock, "claude", lambda: FakeClaude(response([], stop_reason="refusal")))
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])
    assert "can't help" in synthesis.answer(GUILD, "q").text


def test_split_respects_discord_limit():
    text = "\n".join(f"line {i} " + "x" * 90 for i in range(60))
    chunks = _split(text)
    assert all(len(c) <= 2000 for c in chunks)
    assert "".join(chunks) == text
    assert all(len(c) <= 2000 for c in _split("y" * 4500))


def test_answer_can_read_an_episode_and_search_by_date(monkeypatch):
    claude = FakeClaude(
        response([tool_use("pizza party tonight", order="oldest")], stop_reason="tool_use"),
        response([tool_use(5, id="tu_2", name="read_episode")], stop_reason="tool_use"),
        response([text_block("It started in March.")]),
    )
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    calls = []
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: calls.append((q, kw)) or [_ep(5)])
    monkeypatch.setattr(synthesis, "read_episode",
                        lambda g, i: {**_ep(i, "Alice: full chat"), "previous_id": 4, "next_id": None})

    a = synthesis.answer(GUILD, "where did pizza party tonight come from?")
    assert a.text == "It started in March."
    assert calls[1] == ("pizza party tonight", {"after": None, "before": None, "order": "oldest"})
    assert a.reads == [5]
    read_result = claude.calls[2]["messages"][-1]["content"][0]["content"]
    assert 'previous_id="4"' in read_result and "Alice: full chat" in read_result


def test_retrieve_by_date_and_read_episode_neighbours(fake_bedrock):
    _episode(1, "Alice: pizza party tonight lets go")
    _episode(2, "Bob: unrelated chatter about pizza")
    _episode(3, "Cara: pizza party tonight again")
    embedder.enrich_guild(GUILD)

    assert [r["id"] for r in retrieve(GUILD, '"party tonight"', order="oldest")] == [1, 3]
    assert [r["id"] for r in retrieve(GUILD, '"party tonight"', order="newest")] == [3, 1]
    after_day_2 = (T0 + timedelta(days=2)).date().isoformat()
    assert [r["id"] for r in retrieve(GUILD, '"party tonight"', order="oldest", after=after_day_2)] == [3]

    ep = retrieval.read_episode(GUILD, 2)
    assert (ep["previous_id"], ep["next_id"]) == (1, 3)
    assert retrieval.read_episode(GUILD + 1, 2) is None   # other guilds' episodes are not readable


def test_privacy_rule_applies_unless_server_opts_in(monkeypatch):
    claude = FakeClaude(response([text_block("ok")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])
    synthesis.answer(GUILD, "q")
    synthesis.answer(GUILD, "q", allow_sensitive=True)
    assert "Personal matters" in claude.calls[0]["system"]
    assert "Personal matters" not in claude.calls[1]["system"]


# ─── Digests ─────────────────────────────────────────────────────────────────

def test_digests_built_per_week_and_month_and_only_rewritten_on_change(monkeypatch, pool_db):
    claude = FakeClaude(response([text_block("- things happened (ep 1)")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    _episode(1, "Alice: day one chat", summary="Alice said hi.")   # T0 + 1 day: Sun 2 Jun 2024
    _episode(2, "Bob: day two chat")                                 # Mon 3 Jun: next week

    assert digests.build_digests(GUILD) == {"written": 3, "unchanged": 0, "failed": 0}   # 2 weeks + 1 month
    prompt = next(c for c in claude.calls if "Month" in c["messages"][0]["content"])
    assert "(ep 1, Sun 02 Jun" in prompt["messages"][0]["content"] and "Alice said hi." in prompt["messages"][0]["content"]

    assert digests.build_digests(GUILD) == {"written": 0, "unchanged": 3, "failed": 0}
    _episode(3, "Cara: day three chat")                              # changes week 2 + the month
    assert digests.build_digests(GUILD) == {"written": 2, "unchanged": 1, "failed": 0}

    weeks = digests.get_digests(GUILD, "week", "2024-06-03", None)
    assert [str(d["period_start"]) for d in weeks] == ["2024-06-03"]
    assert weeks[0]["episode_count"] == 2



def test_month_too_big_for_one_prompt_is_built_from_its_weeks(monkeypatch, pool_db):
    claude = FakeClaude(response([text_block("- things happened (ep 1)")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(digests, "DIGEST_MAX_INPUT_CHARS", 400)       # each week fits, the month doesn't
    _episode(1, "Alice: chat", summary="Alice said hi. " + "a" * 300)  # week of Mon 27 May
    _episode(2, "Bob: " + "b" * 330)                                  # week of Mon 3 Jun

    assert digests.build_digests(GUILD) == {"written": 3, "unchanged": 0, "failed": 0}
    assert len(claude.calls) == 3
    month = claude.calls[-1]["messages"][0]["content"]               # months come after weeks
    assert month.startswith("This month was too busy to list every conversation")
    assert "Week of Mon 27 May 2024:\n- things happened (ep 1)" in month
    assert "Week of Mon 03 Jun 2024:" in month and "Alice said hi." not in month

    assert digests.build_digests(GUILD) == {"written": 0, "unchanged": 3, "failed": 0}


def test_week_too_big_for_one_prompt_is_written_in_parts_and_merged(monkeypatch, pool_db):
    claude = FakeClaude(response([text_block("- part happened (ep 2)")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(digests, "DIGEST_MAX_INPUT_CHARS", 400)
    _episode(2, "Bob: " + "b" * 330)                                  # Mon 3 Jun
    _episode(3, "Cara: " + "c" * 330)                                 # Tue 4 Jun, same week

    assert digests.build_digests(GUILD) == {"written": 2, "unchanged": 0, "failed": 0}
    week_calls = [c["messages"][0]["content"] for c in claude.calls if "Week starting" in c["messages"][0]["content"]]
    assert [c[:28] for c in week_calls] == ["This is part 1 of 2 of the w", "This is part 2 of 2 of the w",
                                            "This week was too busy for o"]
    assert "bbb" in week_calls[0] and "ccc" in week_calls[1]
    assert "Part 1:\n- part happened (ep 2)" in week_calls[2]


def test_failed_digest_is_counted_and_retried(monkeypatch, pool_db):
    claude = FakeClaude(RuntimeError("throttled"), response([text_block("- ok (ep 2)")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    _episode(2, "Bob: hi")
    first = digests.build_digests(GUILD)
    assert first["failed"] == 1 and first["written"] == 1
    assert digests.build_digests(GUILD) == {"written": 1, "unchanged": 1, "failed": 0}


def test_answer_timeline_tool(monkeypatch):
    claude = FakeClaude(
        response([tool_use(None, name="timeline", after="2024-01-01")], stop_reason="tool_use"),
        response([text_block("Busy year.")]),
    )
    claude.responses[0].content[0].input = {"after": "2024-01-01", "period": "month"}
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])
    seen = []
    monkeypatch.setattr(synthesis, "get_digests", lambda g, p, a, b: seen.append((p, a, b)) or [
        {"channel_id": CHANNEL, "period_start": "2024-01-01", "period_end": "2024-02-01",
         "episode_count": 12, "digest": "- sam went to a concert (ep 9)"}])

    a = synthesis.answer(GUILD, "what happened this year?")
    assert a.text == "Busy year." and seen == [("month", "2024-01-01", None)]
    result = claude.calls[1]["messages"][-1]["content"][0]["content"]
    assert "sam went to a concert (ep 9)" in result and 'conversations="12"' in result


def test_server_voice_is_added_before_the_privacy_rule():
    p = synthesis.system_prompt(False, "talk like a pirate\n")
    assert synthesis.SYSTEM in p
    assert p.index("This server's voice") < p.index("talk like a pirate") < p.index("Personal matters")
    assert "This server's voice" not in synthesis.system_prompt(True)


# ─── Counting ────────────────────────────────────────────────────────────────

def test_count_mentions_whole_words_variants_people_and_bots(pool_db):
    from scrollback.query.counts import count_mentions
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, is_bot, tag) VALUES "
                    "(1, %s, 'alex', 'alex', FALSE, 'u1'), (2, %s, 'echo', 'Echo_', FALSE, 'u2'), "
                    "(3, %s, 'bot', 'Nightbot', TRUE, 'u3')", (GUILD, GUILD, GUILD))
        rows = [(1, 1, "Coffee everyday", "2022-07-22"), (2, 1, "coffee  EVERYDAY <@2>", "2023-01-01"),
                (3, 2, "coffee every day x2, coffee every day", "2024-05-05"),
                (4, 2, "coffee everydayyy (not a whole word)", "2024-06-01"),
                (5, 3, "coffee everyday", "2024-06-02"), (6, 1, "c++ is (fine)?", "2024-07-01")]
        for mid, author, text, day in rows:
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", (mid, GUILD, CHANNEL, author, text, day))

    c = count_mentions(GUILD, ["coffee everyday", "coffee every day"])
    assert (c["messages"], c["uses"]) == (3, 4)              # bot and "everydayyy" left out
    assert c["by_phrase"] == {"coffee everyday": 2, "coffee every day": 1}
    assert c["people"] == [("alex[u1]", 2), ("Echo_[u2]", 1)]
    assert c["periods"] == [("2022", 1), ("2023", 1), ("2024", 1)]
    assert [e["at"] for e in c["examples"]["first"]] == ["2022-07-22", "2023-01-01", "2024-05-05"]
    assert c["examples"]["first"][1]["text"] == "coffee EVERYDAY @Echo_"   # mentions shown as names
    assert count_mentions(GUILD, ["coffee everyday"], include_bots=True)["messages"] == 3
    assert count_mentions(GUILD, ["coffee everyday"], after="2023-01-01")["messages"] == 1
    assert count_mentions(GUILD, ["c++", "(fine)?"])["messages"] == 1         # regex characters are literal
    assert count_mentions(GUILD, ["  "]) == {"error": "no phrases given"}


def test_answer_count_tool(monkeypatch):
    claude = FakeClaude(
        response([tool_use(None, name="count_messages", phrases=["pizza party tonight", "pizza party tonite"])],
                 stop_reason="tool_use"),
        response([text_block("about 300 times")]),
    )
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])
    seen = []
    monkeypatch.setattr(synthesis, "count_mentions", lambda g, phrases, *a: seen.append(phrases) or {
        "phrases": phrases, "messages": 300, "uses": 310, "by_phrase": {p: 150 for p in phrases},
        "people": [("alex[u3]", 280)], "n_people": 5, "periods": [("2024", 300)], "unit": "year",
        "examples": {"first": [], "latest": []}, "include_bots": False, "after": None, "before": None,
        "archive": {"messages": 1000, "from": "2020-04-04", "to": "2026-10-05"}})
    a = synthesis.answer(GUILD, "how many times has pizza party tonight been said?")
    assert seen == [["pizza party tonight", "pizza party tonite"]] and a.counts == ["pizza party tonight | pizza party tonite"]
    result = claude.calls[1]["messages"][-1]["content"][0]["content"]
    assert "300 messages contain it (310 uses in total)" in result and "alex[u3] 280" in result
