"""What the bot needs on each server, checked every few hours by the running
bot, so the owner log hears about lost access before answers go stale."""
from __future__ import annotations

from ..ownerlog import ERROR, WARNING

# Answering needs these in the Q&A channel (a reply needs Read Message History)
QA_NEEDS = {"view_channel": "View Channel", "send_messages": "Send Messages",
            "read_message_history": "Read Message History"}


def can_read(channel) -> bool:
    p = channel.permissions_for(channel.guild.me)
    return bool(p.view_channel and p.read_message_history)


def lost_access(channel) -> tuple[str, str, tuple]:
    """(level, text, key) for an indexed channel the bot can no longer read."""
    return (ERROR, f"Lost access to #{channel.name}: it isn't being updated "
                   "(the bot needs View Channel and Read Message History there).", ("no-access", channel.id))


def qa_missing(channel) -> list[str]:
    p = channel.permissions_for(channel.guild.me)
    return [label for attr, label in QA_NEEDS.items() if not getattr(p, attr)]


def cant_answer(channel, missing: list[str] | None = None) -> tuple[str, str, tuple]:
    missing = qa_missing(channel) if missing is None else missing
    return (ERROR, f"Can't post answers in #{channel.name}" + (f": missing {', '.join(missing)}." if missing else
                                                              ": Discord refused the message."), ("qa-perms",))


def check(guild, qa_channel_id: int | None, states: dict[int, dict],
          names: dict[int, str]) -> list[tuple[str, str, tuple]]:
    """(level, text, key) for each problem on this server.  states: from
    guild_data.channel_states; names: stored channel names (for deleted ones)."""
    out = []
    if qa_channel_id:
        ch = guild.get_channel(qa_channel_id)
        if ch is None:
            out.append((ERROR, "The Q&A channel no longer exists, so nobody can ask questions "
                               "(a server admin sets a new one with /sb enable).", ("qa-gone",)))
        elif qa_missing(ch):
            out.append(cant_answer(ch))
        elif not ch.permissions_for(guild.me).embed_links:
            out.append((WARNING, f"No Embed Links in #{ch.name}: answers go out as plain text.", ("qa-embeds",)))
    for cid, st in sorted(states.items()):
        if st["state"] != "included":
            continue
        ch = guild.get_channel(cid)
        if ch is None:
            out.append((WARNING, f"Indexed channel #{names.get(cid, cid)} was deleted on Discord; its "
                                 f"{st['messages']:,} stored messages are kept (console /remove-channel "
                                 "lets them expire).", ("gone", cid)))
        elif not can_read(ch):
            out.append(lost_access(ch))
    return out
