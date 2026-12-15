"""User question-answering commands.

Handles `?sb <question>` in the configured Q&A channel.
Routes to scrollback.query.synthesis, which does retrieval + answering.

Answers go out as embeds (up to 4,096 characters each, so most answers fit
in one message), with a small footer on how the answer was researched.
Longer answers continue in further embeds, one per message (Discord caps a
message's embeds at 6,000 characters in total).  Without Embed Links
permission in the channel, answers fall back to plain messages.

Follow-ups (see followups.py): a question that replies to one of the bot's
answers builds on that answer; otherwise the member's own exchange from the
last few minutes is passed along as possibly related.

The owner log (ownerlog.py) hears about a server reaching its daily limit,
failed questions, the backup model in use, and answers Discord wouldn't let
the bot post (that question is given back to the server's daily allowance).
"""
import asyncio
import time

import botocore.exceptions
import discord

from .. import ownerlog
from ..bedrock import BUSY_ERRORS
from ..config import BOT_COMMAND_PREFIX, CLAUDE_MODEL_ID
from ..query import usage
from ..query.synthesis import Exchange, answer
from . import followups
from .admin import get_allow_sensitive, get_voice

_DISCORD_LIMIT = 2000
_EMBED_LIMIT = 4096
_EMBED_COLOR = 0x5865F2


_BUSY_AWS = {"ThrottlingException", "ServiceUnavailableException", "ModelNotReadyException",
             "InternalServerException"}         # Titan embeddings and rerank, via boto3


def _service_busy(e: Exception) -> bool:
    if isinstance(e, BUSY_ERRORS):
        return True
    return (isinstance(e, botocore.exceptions.ClientError)
            and e.response.get("Error", {}).get("Code") in _BUSY_AWS)


def _split(text: str, limit: int = _DISCORD_LIMIT) -> list[str]:
    """Split on paragraph/line boundaries to fit Discord's message limit."""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:                      # a single over-long line
            chunks += [current, line[:limit]]
            current, line = "", line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current.strip():
        chunks.append(current)
    return [c for c in chunks if c.strip()]


async def handle_question(msg: discord.Message, question: str) -> None:
    """Answer a user question from the episode index, within the server's
    daily question limit.  Raises discord.Forbidden if Discord won't let the
    bot post in the channel (the question doesn't count)."""
    row, used, limit = await asyncio.to_thread(usage.reserve, msg.guild.id, msg.author.id)
    if row is None:
        # Says neither the limit nor when it resets, so nobody can plan around it
        ownerlog.report(ownerlog.WARNING, f"Daily question limit reached ({used}/{limit}). "
                                          "Console /credit gives extra questions for today.", msg.guild, key="limit")
        await msg.reply("⏳ Daily questions reached. Try again tomorrow.",
                        allowed_mentions=discord.AllowedMentions.none())
        return
    start = time.monotonic()
    spent = {}
    try:
        await _answer_question(msg, question, row, start, spent)
    except discord.Forbidden:
        await asyncio.to_thread(usage.finish, row, False, spent.get("usage"), time.monotonic() - start)
        raise


async def _answer_question(msg: discord.Message, question: str, row: int, start: float, spent: dict) -> None:
    async with msg.channel.typing():
        try:
            try:
                earlier, replying = await _earlier(msg)
            except Exception as e:                   # answer without it rather than not at all
                print(f"[QA] couldn't look up the earlier exchange: {type(e).__name__}: {e}")
                earlier, replying = None, False
            allow = await asyncio.to_thread(get_allow_sensitive, msg.guild.id)
            voice = await asyncio.to_thread(get_voice, msg.guild.id)
            result = await asyncio.to_thread(
                answer, msg.guild.id, question, msg.author.display_name, allow, voice, earlier, replying
            )
        except Exception as e:
            busy = _service_busy(e)
            ownerlog.report(ownerlog.WARNING, "A question failed: the AI service was overloaded." if busy else
                            f"A question failed: {type(e).__name__}: {str(e)[:300]}", msg.guild,
                            key=("qa-failed", "busy" if busy else type(e).__name__))
            await asyncio.to_thread(usage.finish, row, False, None, time.monotonic() - start)
            if busy:
                await msg.reply("😮‍💨 The AI service is overloaded right now. Try again in a few minutes.",
                                allowed_mentions=discord.AllowedMentions.none())
            else:
                await msg.reply("❌ Something went wrong answering that. Try again later.",
                                allowed_mentions=discord.AllowedMentions.none())
            return
    spent["usage"] = result.usage
    await asyncio.to_thread(usage.finish, row, True, result.usage, time.monotonic() - start)
    if getattr(result, "model", CLAUDE_MODEL_ID) != CLAUDE_MODEL_ID:
        ownerlog.report(ownerlog.WARNING, f"Answered with the backup model ({result.model}): "
                                          "the main model was overloaded or failing.", msg.guild, key="failover")

    print(f"[QA] guild={msg.guild.id} searches={result.queries} usage={result.usage}"
          + (f" follow-up of {len(earlier)}" + (" (reply)" if replying else " (recent)") if earlier else ""))
    sent = await _send_answer(msg, result, follow_up=replying)
    followups.remember(msg.guild.id, msg.author.id, [m.id for m in sent if m is not None],
                       Exchange.of(msg.author.display_name, question, result), earlier if replying else None)


async def _earlier(msg: discord.Message) -> tuple[list[Exchange] | None, bool]:
    """(earlier exchanges, replying): what this question may follow up."""
    ref = getattr(msg, "reference", None)
    if ref and ref.message_id:
        found = followups.for_reply(msg.guild.id, ref.message_id)
        if found:
            return found, True
        rebuilt = await _from_discord(msg, ref)
        if rebuilt:
            return [rebuilt], True
    return followups.recent(msg.guild.id, msg.author.id), False


def _strip_prefix(text: str) -> str:
    text = text.strip()
    return text[len(BOT_COMMAND_PREFIX):].strip() if text.startswith(BOT_COMMAND_PREFIX) else text


async def _from_discord(msg: discord.Message, ref) -> Exchange | None:
    """A reply to a bot answer the bot no longer remembers (restarted, or
    older than followups.TTL): rebuild the exchange from the messages, without
    its research."""
    try:
        target = ref.resolved if isinstance(ref.resolved, discord.Message) else \
            await msg.channel.fetch_message(ref.message_id)
    except discord.HTTPException:
        return None
    if target.author.id != msg.guild.me.id:
        return None                                   # a reply to a member, not to an answer
    text = (target.embeds[0].description if target.embeds else target.content) or ""
    if not text.strip():
        return None
    asker, question = "someone", "(not available)"
    if target.reference and target.reference.message_id:
        try:
            q = target.reference.resolved if isinstance(target.reference.resolved, discord.Message) else \
                await msg.channel.fetch_message(target.reference.message_id)
            asker, question = q.author.display_name, _strip_prefix(q.content)
        except discord.HTTPException:
            pass
    return Exchange(asker, question, text)


def _footer(result, follow_up: bool = False) -> str:
    """'searched 3× · read 1 conversation · counted 1×'"""
    parts = ["follow-up"] if follow_up else []
    searches = len(result.queries)              # the question itself is the first search
    parts.append(f"searched {searches}×")
    if result.reads:
        parts.append(f"read {len(result.reads)} conversation{'s' if len(result.reads) != 1 else ''}")
    if getattr(result, "timelines", None):
        parts.append("checked the timeline")
    if getattr(result, "counts", None):
        parts.append(f"counted {len(result.counts)}×")
    if getattr(result, "model", CLAUDE_MODEL_ID) != CLAUDE_MODEL_ID:
        parts.append("backup model")
    return " · ".join(parts)


async def _send_answer(msg: discord.Message, result, follow_up: bool = False) -> list:
    """Send the answer; returns the messages sent."""
    no_pings = discord.AllowedMentions.none()
    perms = msg.channel.permissions_for(msg.guild.me)
    if not perms.embed_links:
        chunks = _split(result.text)
        sent = [await msg.reply(chunks[0], allowed_mentions=no_pings)]
        for chunk in chunks[1:]:
            sent.append(await msg.channel.send(chunk, allowed_mentions=no_pings))
        return sent
    chunks = _split(result.text, _EMBED_LIMIT)
    embeds = [discord.Embed(description=c, color=_EMBED_COLOR) for c in chunks]
    embeds[-1].set_footer(text=_footer(result, follow_up))
    sent = [await msg.reply(embed=embeds[0], allowed_mentions=no_pings)]
    for e in embeds[1:]:
        sent.append(await msg.channel.send(embed=e, allowed_mentions=no_pings))
    return sent
