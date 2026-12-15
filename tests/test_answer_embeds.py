"""Answers are sent as embeds (4,096 chars each), with a plain-text fallback."""
import asyncio
from types import SimpleNamespace

from scrollback.bot import user


def _msg(embeds_allowed=True):
    out = []

    async def reply(content=None, *, embed=None, allowed_mentions=None):
        out.append(("reply", content, embed))

    async def send(content=None, *, embed=None, allowed_mentions=None):
        out.append(("send", content, embed))

    msg = SimpleNamespace(guild=SimpleNamespace(me=None), reply=reply,
                          channel=SimpleNamespace(send=send, permissions_for=lambda m: SimpleNamespace(
                              embed_links=embeds_allowed)))
    return msg, out


def _result(text, **kw):
    return SimpleNamespace(text=text, queries=kw.get("queries", ["q", "q2", "q3"]), reads=kw.get("reads", [5]),
                           timelines=kw.get("timelines", []), counts=kw.get("counts", ["coffee"]))


def test_a_2500_char_answer_is_one_embed_with_a_footer():
    msg, out = _msg()
    text = "\n".join(f"- line {k} " + "x" * 40 for k in range(50))       # ~2,500 chars
    asyncio.run(user._send_answer(msg, _result(text)))
    assert len(out) == 1 and out[0][0] == "reply" and out[0][1] is None
    e = out[0][2]
    assert e.description == text and e.footer.text == "searched 3× · read 1 conversation · counted 1×"


def test_very_long_answers_continue_in_more_embeds_split_on_lines():
    msg, out = _msg()
    text = "\n".join("y" * 99 for _ in range(60))                       # 6,000 chars
    asyncio.run(user._send_answer(msg, _result(text, reads=[], counts=[], timelines=["month"])))
    assert [o[0] for o in out] == ["reply", "send"]
    assert all(len(o[2].description) <= 4096 for o in out)
    assert "".join(o[2].description for o in out) == text           # nothing lost or duplicated
    assert out[0][2].footer.text is None and out[1][2].footer.text == "searched 3× · checked the timeline"


def test_without_embed_permission_answers_fall_back_to_plain_messages():
    msg, out = _msg(embeds_allowed=False)
    asyncio.run(user._send_answer(msg, _result("short answer")))
    assert out == [("reply", "short answer", None)]
