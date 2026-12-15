"""Follow-up questions: replies to an answer build on it; a member's recent
exchange is offered to their next question."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

from scrollback import bedrock
from scrollback.bot import followups, user
from scrollback.query import synthesis
from scrollback.query.synthesis import Exchange
from tests.fakes import FakeClaude, response, text_block

G, BOT_ID = 5, 999


@pytest.fixture(autouse=True)
def _fresh():
    followups.clear()
    yield
    followups.clear()


def _ex(q, a="answer", **kw):
    return Exchange("alex", q, a, **kw)


def test_store_replies_chains_and_expiry():
    followups.remember(G, 1, [100, 101], _ex("q1"), now=0)
    assert [e.question for e in followups.for_reply(G, 101, now=10)] == ["q1"]   # any message of the answer
    assert followups.for_reply(G + 1, 100, now=10) is None                       # another server
    assert followups.for_reply(G, 100, now=followups.TTL + 1) is None            # too old

    chain = followups.for_reply(G, 100, now=10)
    followups.remember(G, 2, [200], _ex("q2"), chain, now=20)
    followups.remember(G, 2, [300], _ex("q3"), followups.for_reply(G, 200, now=30), now=30)
    followups.remember(G, 2, [400], _ex("q4"), followups.for_reply(G, 300, now=40), now=40)
    assert [e.question for e in followups.for_reply(G, 400, now=50)] == ["q2", "q3", "q4"]   # MAX_CHAIN

    assert [e.question for e in followups.recent(G, 2, now=60)] == ["q4"]       # only the last, no chain
    assert followups.recent(G, 2, now=40 + followups.SOFT_WINDOW + 1) is None
    assert followups.recent(G, 1, now=60)[0].question == "q1" and followups.recent(G, 3, now=60) is None


def _run_answer(monkeypatch, question, earlier, replying):
    claude = FakeClaude(response([text_block("Also Sam and Robin.")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    searched = []
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: searched.append(q) or [])
    a = synthesis.answer(G, question, "echo", earlier=earlier, replying=replying)
    return a, searched, claude.calls[0]["messages"][0]["content"]


def test_a_reply_gets_the_earlier_exchange_and_its_research(monkeypatch, pool_db):
    earlier = [_ex("who went to the beach trip?", "Alex and Sam went.", queries=["beach trip"],
                   reads=[12], counts=["beach"], episode_ids=[12, 13, 14])]
    a, searched, first = _run_answer(monkeypatch, "who else?", earlier, True)
    assert searched == ["who went to the beach trip? who else?"] and a.queries == searched
    assert "is a reply to the last answer below" in first
    for part in ['<question asker="alex">who went to the beach trip?</question>',
                 "<answer>Alex and Sam went.</answer>", 'searched: "beach trip"', "counted: beach",
                 "read excerpts: 12", "other excerpts in its results: 13, 14", "echo asks:\n<question>who else?"]:
        assert part in first, part
    assert first.index("<exchange>") < first.index("echo asks")


def test_a_recent_exchange_is_offered_as_possibly_unrelated(monkeypatch, pool_db):
    _, searched, first = _run_answer(monkeypatch, "when was the last meetup?", [_ex("who went?")], False)
    assert searched == ["when was the last meetup?"]                 # first search: the new question only
    assert "It may be unrelated" in first and "<exchange>" in first
    _, _, plain = _run_answer(monkeypatch, "when was the last meetup?", None, False)
    assert "<exchange>" not in plain and "Earlier exchange" not in plain


# ─── through the Discord handler ─────────────────────────────────────────────

class _Typing:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


def _discord(monkeypatch):
    """A fake channel; answer() records what it was given."""
    monkeypatch.setattr(user.usage, "reserve", lambda g, u: (1, 1, 0))
    monkeypatch.setattr(user.usage, "finish", lambda *a: None)
    monkeypatch.setattr(user, "get_allow_sensitive", lambda g: False)
    monkeypatch.setattr(user, "get_voice", lambda g: None)
    asked, sent, ids = [], [], iter(range(1000, 2000))

    def fake_answer(gid, question, asker, allow, voice, earlier, replying):
        asked.append((question, [e.question for e in earlier or []], replying))
        return synthesis.Answer(text=f"answer to {question}", queries=[question])

    monkeypatch.setattr(user, "answer", fake_answer)

    async def send(content=None, *, embed=None, **kw):
        m = SimpleNamespace(id=next(ids), embed=embed)
        sent.append(m)
        return m

    channel = SimpleNamespace(typing=_Typing, send=send, fetch_message=None,
                              permissions_for=lambda m: SimpleNamespace(embed_links=True))
    guild = SimpleNamespace(id=G, me=SimpleNamespace(id=BOT_ID))

    def msg(author_id, reply_to=None):
        ref = SimpleNamespace(message_id=reply_to, resolved=None) if reply_to else None
        return SimpleNamespace(guild=guild, channel=channel, reply=send, reference=ref,
                               author=SimpleNamespace(id=author_id, display_name=f"user{author_id}"))
    return msg, channel, asked, sent


def test_replies_follow_up_and_chain_and_recent_questions_are_offered(monkeypatch):
    msg, _, asked, sent = _discord(monkeypatch)
    asyncio.run(user.handle_question(msg(1), "who went to the beach trip?"))
    first_answer = sent[-1]
    asyncio.run(user.handle_question(msg(2, reply_to=first_answer.id), "who else?"))   # another member replies
    assert sent[-1].embed.footer.text.startswith("follow-up · ")
    asyncio.run(user.handle_question(msg(2, reply_to=sent[-1].id), "and after that?"))
    asyncio.run(user.handle_question(msg(1), "unrelated thing"))                        # member 1, not a reply
    assert asked == [("who went to the beach trip?", [], False),
                     ("who else?", ["who went to the beach trip?"], True),
                     ("and after that?", ["who went to the beach trip?", "who else?"], True),
                     ("unrelated thing", ["who went to the beach trip?"], False)]
    assert not sent[-1].embed.footer.text.startswith("follow-up")


def test_a_reply_to_a_forgotten_answer_is_rebuilt_from_discord(monkeypatch):
    msg, channel, asked, _ = _discord(monkeypatch)
    question = SimpleNamespace(author=SimpleNamespace(display_name="sam"), content="?sb who won the bet?",
                               reference=None)
    old = SimpleNamespace(id=77, author=SimpleNamespace(id=BOT_ID), content="",
                          embeds=[discord.Embed(description="Robin won it.")],
                          reference=SimpleNamespace(message_id=76, resolved=question))
    member_msg = SimpleNamespace(id=78, author=SimpleNamespace(id=3), content="lol", embeds=[], reference=None)

    async def fetch(mid):
        return {76: question, 77: old, 78: member_msg}[mid]
    channel.fetch_message = fetch

    seen = {}
    real_from_discord = user._from_discord

    async def spy(m, ref):
        seen["ex"] = await real_from_discord(m, ref)
        return seen["ex"]
    monkeypatch.setattr(user, "_from_discord", spy)

    asyncio.run(user.handle_question(msg(2, reply_to=77), "how much was it?"))
    assert asked[-1] == ("how much was it?", ["who won the bet?"], True)
    assert (seen["ex"].asker, seen["ex"].answer) == ("sam", "Robin won it.")
    asyncio.run(user.handle_question(msg(4, reply_to=78), "what's this about?"))       # reply to a member: not a follow-up
    assert asked[-1] == ("what's this about?", [], False)


# ─── empty answers and a busy service ────────────────────────────────────────

def test_an_empty_answer_is_asked_for_once_more_with_tools_off(monkeypatch, pool_db):
    claude = FakeClaude(response([]), response([text_block("Alex won.")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    monkeypatch.setattr(synthesis, "retrieve", lambda g, q, **kw: [])
    a = synthesis.answer(G, "who won?")
    assert a.text == "Alex won." and a.usage["calls"] == 2
    retry = claude.calls[1]
    assert retry["tool_choice"] == {"type": "none"}
    assert retry["messages"][-1]["content"].endswith("Now write your answer to the question from what you found.")
    assert "Now write" not in claude.calls[0]["messages"][-1]["content"]        # the original turn is untouched

    claude = FakeClaude(response([], stop_reason="max_tokens"))                   # stays empty
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    a = synthesis.answer(G, "who won?")
    assert a.text == "I couldn't put together an answer for that." and len(claude.calls) == 2


def test_a_busy_service_gets_a_try_again_reply_and_frees_the_slot(monkeypatch):
    import httpx2
    import anthropic
    msg, _, _, sent = _discord(monkeypatch)
    finished = []
    monkeypatch.setattr(user.usage, "finish", lambda row, ok, *a: finished.append(ok))
    replies = []

    async def reply(content=None, **kw):
        replies.append(content)
    overloaded = anthropic.OverloadedError(
        "Overloaded", response=httpx2.Response(529, request=httpx2.Request("POST", "https://bedrock")), body=None)

    def busy(*a):
        raise overloaded
    monkeypatch.setattr(user, "answer", busy)
    m = msg(1)
    m.reply = reply
    asyncio.run(user.handle_question(m, "who won?"))
    assert finished == [False] and replies[0].startswith("😮‍💨 The AI service is overloaded right now.")

    monkeypatch.setattr(user, "answer", lambda *a: 1 / 0)                       # anything else: the usual error
    asyncio.run(user.handle_question(m, "who won?"))
    assert replies[1].startswith("❌ Something went wrong")
