"""Write a server's voice note from its own chat.

The voice note (guild_config.voice) tells the answering model how this
server talks; synthesis.system_prompt() appends it within the shared rules.
generate() samples ~30 conversations across the indexed channels and the
server's history, measures some style statistics, and has Claude (the
answer model) write the note.  Emotes come only from the server's current
custom emoji, by exact code; anything else in the output is dropped.

Run on demand (admins: /sb voice regenerate; operator: console
/voice generate).  It never runs on its own, so answers don't change tone
unexpectedly.

    python -m scrollback.query.voice --guild ID [--db NAME]    # show only, saves nothing
"""
from __future__ import annotations

import argparse
import random
import re
from collections import Counter

from .. import bedrock
from ..config import CLAUDE_MODEL_ID
from ..db import get_conn
from ..guild_data import answerable_channel_sql

MIN_MESSAGES = 2000            # below this there isn't enough chat to judge a voice
_SAMPLE_CONVERSATIONS = 30
_SAMPLE_CHARS = 1500           # per conversation
_MAX_EMOJI_OFFERED = 15
_MAX_NOTE_CHARS = 1500

_SLANG = ("lol lmao lmfao lfg bro fr ngl tbh idk omg bruh rip based kekw wtf w l yall unc lowkey deadass sus "
          "mid fam dude haha yeah yea nah ok okay smh imo gg pog bet goat gonna wanna gotta sheesh jk welp oof "
          "yikes lmaoo hahaha xd").split()
_SWEAR = re.compile(r"\b(fuck|shit|damn|bitch|ass)\w*", re.I)
_CUSTOM_EMOJI = re.compile(r"<a?:(\w+):\d+>")

VOICE_SYSTEM = """\
You write a short "voice note" for a bot that answers questions about one \
Discord server's history. The bot already has rules for accuracy, privacy \
and format; your note only tells it how this server talks, so its answers \
sound like one of the regulars instead of an assistant.

You get statistics about the server's messages, a sample of real \
conversations, and the server's custom emoji that people actually use.

Write plain text in this shape, under 1,200 characters in total:
1. One short paragraph: what kind of community this is and how its chat \
reads (length of messages, capitalisation, punctuation, common slang, how \
much swearing and teasing). Ground it in the statistics and the samples.
2. One short paragraph: how the bot should talk to fit in. Keep these \
guardrails, in your own words: use the slang lightly, a touch or two per \
answer; teasing only if the server does it, affectionate and never \
punching down, never about anything personal or sensitive; don't borrow \
members' signature phrases as the bot's own; swearing only if the server \
swears; no sexual jokes of its own.
3. Optionally, up to 7 of the provided emoji, one per line as the exact \
code followed by what it's used for, introduced by one sentence saying to \
use at most one per answer, usually none, never as a sign-off.

Don't name any members. Don't describe events or facts from the samples; \
the note is about style only. Only use emoji codes exactly as provided."""


def _rows(cur, sql: str, params) -> list:
    cur.execute(sql, params)
    return cur.fetchall()


def sample_conversations(cur, guild_id: int, n: int = _SAMPLE_CONVERSATIONS, seed: int | None = None) -> list[str]:
    """Random conversations spread evenly over the server's history (by
    quarter), from channels answers may use."""
    rows = _rows(cur, f"""
        SELECT id, date_trunc('quarter', started_at) FROM episodes e
        WHERE e.guild_id = %s AND e.burst_type IS NULL AND e.message_count BETWEEN 12 AND 80
          AND {answerable_channel_sql('e')}""", (guild_id,))
    by_quarter: dict = {}
    for ep_id, q in rows:
        by_quarter.setdefault(q, []).append(ep_id)
    rnd = random.Random(seed)
    quarters = sorted(by_quarter)
    picked: list[int] = []
    while len(picked) < n and any(by_quarter.values()):
        for q in quarters:
            if by_quarter[q] and len(picked) < n:
                picked.append(by_quarter[q].pop(rnd.randrange(len(by_quarter[q]))))
    if not picked:
        return []
    texts = _rows(cur, "SELECT transcript FROM episodes WHERE id = ANY(%s) ORDER BY started_at", (picked,))
    return [t[:_SAMPLE_CHARS] for (t,) in texts]


def style_stats(cur, guild_id: int) -> dict:
    """Simple measures of how people write, over human messages in usable channels."""
    msgs = [r[0] for r in _rows(cur, f"""
        SELECT m.content FROM messages m
        LEFT JOIN identities i ON i.guild_id = m.guild_id AND i.user_id = m.author_id
        WHERE m.guild_id = %s AND NOT COALESCE(i.is_bot, FALSE) AND m.content <> ''
          AND {answerable_channel_sql('m')}
        ORDER BY random() LIMIT 50000""", (guild_id,))]
    if not msgs:
        return {"messages": 0}
    words = [w for m in msgs for w in re.findall(r"[a-z']+", m.lower())]
    counts = Counter(words)
    letters = [m for m in msgs if re.search("[A-Za-z]", m)] or msgs
    lens = sorted(len(m) for m in msgs)
    return {
        "messages": len(msgs),
        "median_chars": lens[len(lens) // 2],
        "all_lowercase_pct": round(100 * sum(m == m.lower() for m in letters) / len(letters)),
        "ends_with_period_pct": round(100 * sum(m.rstrip().endswith(".") for m in letters) / len(letters)),
        "swearing_pct": round(100 * sum(bool(_SWEAR.search(m)) for m in msgs) / len(msgs), 1),
        "custom_emoji_pct": round(100 * sum(bool(_CUSTOM_EMOJI.search(m)) for m in msgs) / len(msgs), 1),
        "slang_per_1000_words": {w: round(1000 * counts[w] / len(words), 1)
                                 for w in sorted(_SLANG, key=lambda w: -counts[w])[:15] if counts[w]},
        "emoji_use": Counter(e for m in msgs for e in _CUSTOM_EMOJI.findall(m)),
    }


def offered_emoji(emoji_use: Counter, available: dict[str, str]) -> dict[str, str]:
    """The most-used custom emoji that still exist on the server: name -> exact code."""
    out = {}
    for name, _ in emoji_use.most_common():
        if name in available:
            out[name] = available[name]
        if len(out) >= _MAX_EMOJI_OFFERED:
            break
    return out


def _clean(note: str, allowed_codes: set[str]) -> str:
    """Drop lines with emoji codes we didn't offer; cap the length at a line
    break (never mid-line)."""
    lines, size = [], 0
    for line in note.strip().splitlines():
        codes = re.findall(r"<a?:\w+:\d+>", line)
        if any(c not in allowed_codes for c in codes):
            continue
        if size + len(line) + 1 > _MAX_NOTE_CHARS:
            break
        lines.append(line.rstrip())
        size += len(line) + 1
    return "\n".join(lines).strip()


def generate(guild_id: int, available_emoji: dict[str, str], seed: int | None = None) -> dict:
    """Write a voice note.  available_emoji: the server's current custom emoji,
    name -> code ('<:KEKW:123>' / '<a:x:456>').  Returns {'note', 'stats',
    'samples', 'emoji', 'usage'}, or {'error'} when there isn't enough chat."""
    with get_conn() as conn:
        cur = conn.cursor()
        stats = style_stats(cur, guild_id)
        if stats["messages"] < MIN_MESSAGES:
            return {"error": f"only {stats['messages']:,} messages indexed; a voice note needs about "
                             f"{MIN_MESSAGES:,} to judge how the server talks"}
        samples = sample_conversations(cur, guild_id, seed=seed)
    emoji = offered_emoji(stats.pop("emoji_use"), available_emoji)
    stat_lines = "\n".join(f"- {k.replace('_', ' ')}: {v}" for k, v in stats.items())
    emoji_lines = "\n".join(f"- {code} (used {name})" for name, code in emoji.items()) or "(none in regular use)"
    convo = "\n\n".join(f"<conversation>\n{t}\n</conversation>" for t in samples)
    resp = bedrock.claude().messages.create(
        model=CLAUDE_MODEL_ID, max_tokens=4000, system=VOICE_SYSTEM,
        messages=[{"role": "user", "content":
                   f"Statistics (human messages):\n{stat_lines}\n\nCustom emoji in use, most used first:\n"
                   f"{emoji_lines}\n\nSample conversations (names are name[tag]):\n\n{convo}\n\n"
                   "Write the voice note."}])
    text = "".join(b.text for b in resp.content if b.type == "text")
    u = resp.usage
    return {"note": _clean(text, set(emoji.values())), "stats": stats, "samples": len(samples), "emoji": emoji,
            "usage": {"input": u.input_tokens, "output": u.output_tokens}}


def _emoji_via_rest(guild_id: int) -> dict[str, str]:
    import json
    import os
    import urllib.request
    req = urllib.request.Request(f"https://discord.com/api/v10/guilds/{guild_id}/emojis",
                                 headers={"Authorization": "Bot " + os.environ["DISCORD_BOT_TOKEN"],
                                          "User-Agent": "scrollback (voice, 1)"})
    return {e["name"]: f"<{'a' if e['animated'] else ''}:{e['name']}:{e['id']}>"
            for e in json.load(urllib.request.urlopen(req)) if e.get("available", True)}


if __name__ == "__main__":
    from ..db import init_pool

    ap = argparse.ArgumentParser(description="Write a voice note from a server's chat (shows it; saves nothing).")
    ap.add_argument("--guild", type=int, required=True)
    ap.add_argument("--db")
    ap.add_argument("--seed", type=int)
    args = ap.parse_args()
    init_pool(dbname=args.db)
    r = generate(args.guild, _emoji_via_rest(args.guild), args.seed)
    if "error" in r:
        print(r["error"])
    else:
        print(r["note"])
        print(f"\n--- {r['samples']} conversations sampled; emoji offered: {', '.join(r['emoji']) or 'none'}; "
              f"tokens {r['usage']}")
