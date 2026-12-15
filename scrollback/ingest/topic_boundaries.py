"""Topic boundaries — where the conversation moves to a new subject.

A busy channel rarely goes quiet, so time gaps can't find topic changes
(a channel with ~300 messages a day can go months with only a handful of
gaps over 8h).  Instead Haiku reads the chat in windows and marks the lines
where a new topic starts.

  - Windows of SEG_LLM_CORE lines are decided, with SEG_LLM_CONTEXT lines of
    context either side.  Windows are independent, so they run in parallel.
  - Chat is compacted before sending: links become [gif]/[image]/[link: host],
    custom emoji become :name:, mentions become @name.  Links and emoji codes
    carry no topic signal but cost many tokens.
  - Results are cached per server (ingest/cache.py) by a hash of the window
    text, so re-segmenting unchanged history costs nothing.
  - If a window's call fails, that window falls back to the gap heuristic
    (gap >= SEG_TOPIC_SHIFT_GAP_MIN starts a topic).

On a busy channel (~80k lines): ~$3.3, median topic 16 lines,
and boundaries a human reads as topic changes — much better than embedding
similarity between neighbouring blocks.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from . import cache
from .. import bedrock
from ..config import (
    LLM_CONCURRENCY,
    SEG_LLM_CONTEXT,
    SEG_LLM_CORE,
    SEG_TOPIC_SHIFT_GAP_MIN,
    SUMMARY_MODEL_ID,
)

TOPIC_SYSTEM = """\
You segment a busy Discord channel's chat log into conversation topics for a \
search index. Each line is `number|time|name: message`; `(↪name)` marks a reply \
to that person. Short reactions, emotes, gifs and banter belong to whatever \
conversation they're reacting to.

A new topic starts where the group's conversation moves to a different \
subject, for example from food to someone's stream, or a new arrival starting \
something unrelated. A one-line tangent that nobody picks up is not a new \
topic. Long quiet gaps often, but not always, mean a new topic.

You'll be given context lines before and after the range to decide. Report \
only topic starts whose line number is inside the range, using the \
report_topics tool."""

TOPIC_TOOL = {
    "name": "report_topics",
    "description": "Report the lines where a new conversation topic starts.",
    "input_schema": {
        "type": "object",
        "properties": {
            "starts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "line": {"type": "integer"},
                        "topic": {"type": "string", "description": "the new topic, 3-8 words"},
                    },
                    "required": ["line", "topic"],
                },
            }
        },
        "required": ["starts"],
    },
}

_CACHE_MODEL = SUMMARY_MODEL_ID + ":topics"
_MENTION = re.compile(r"<@!?(\d+)>")
_EMOJI = re.compile(r"<a?:(\w+):\d+>")
_URL = re.compile(r"https?://(?:www\.)?([^/\s]+)\S*")
_GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")


def _compact_url(mo: re.Match) -> str:
    host, url = mo.group(1).lower(), mo.group(0).lower()
    if any(h in host for h in _GIF_HOSTS) or url.endswith(".gif"):
        return "[gif]"
    if "discordapp" in host:
        return "[image]" if re.search(r"\.(png|jpe?g|webp)", url) else "[file]"
    return f"[link: {host}]"


def compact_line(m: dict, names: dict[int, str], reply_name: str | None) -> str:
    """One message as `time|name (↪target): text`, compacted for topic finding."""
    text = _MENTION.sub(lambda mo: "@" + names.get(int(mo.group(1)), "?"), m["content"])
    text = _URL.sub(_compact_url, _EMOJI.sub(r":\1:", text))
    text = " ".join(text.split())[:300]
    if m.get("attachments"):
        text += " [image]"
    if m.get("stickers"):
        text += " [sticker]"
    reply = f" (↪{reply_name})" if m.get("reply_to_id") else ""
    return f"{m['created_at']:%H:%M}|{m['name']}{reply}: {text.strip()}"


def _render(lines: list[str], msgs: list[dict]) -> str:
    out, day = [], None
    for i, (line, m) in enumerate(zip(lines, msgs)):
        if m["created_at"].date() != day:
            day = m["created_at"].date()
            out.append(f"--- {day:%Y-%m-%d} (UTC) ---")
        out.append(f"{i}|{line}")
    return "\n".join(out)


def _parse_starts(raw) -> list[int] | None:
    """Line numbers from report_topics input.  Without strict schemas (Bedrock
    rejects them) Haiku sometimes sends the array as a JSON string, or items
    as bare numbers/strings; accept those.  None if it's unreadable."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, list):
        return None
    lines = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get("line")
        if isinstance(item, str) and item.strip().isdigit():
            item = int(item)
        if isinstance(item, int):
            lines.append(item)
    return lines


def _ask(text: str, a: int, b: int) -> list[int]:
    """One Haiku call: topic-start line numbers within [a, b).  Retries API
    errors and unreadable answers."""
    for attempt in range(3):
        try:
            resp = bedrock.claude().messages.create(
                model=SUMMARY_MODEL_ID, max_tokens=2048, system=TOPIC_SYSTEM, tools=[TOPIC_TOOL],
                tool_choice={"type": "tool", "name": "report_topics"},
                messages=[{"role": "user", "content": f"{text}\n\nDecide topic starts for lines {a} to {b - 1}."}],
            )
            raw = next((blk.input.get("starts") for blk in resp.content if blk.type == "tool_use"), None)
            found = _parse_starts(raw)
            if found is None:
                raise ValueError(f"unreadable report_topics input: {str(raw)[:200]}")
            return sorted({line for line in found if a <= line < b})
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def _gap_starts(msgs: list[dict], a: int, b: int) -> list[int]:
    gap = timedelta(minutes=SEG_TOPIC_SHIFT_GAP_MIN)
    return [i for i in range(max(a, 1), b) if msgs[i]["created_at"] - msgs[i - 1]["created_at"] >= gap]


def find_topic_starts(
    cur,
    guild_id: int,
    msgs: list[dict],
    names: dict[int, str],
    reply_names: dict[int, str],
    n_context_before: int = 0,
) -> set[int]:
    """Message ids in msgs[n_context_before:] where a new topic starts.

    `msgs`: chronological conversational messages (bursts and trigger-only
    lines already removed), the first `n_context_before` of which are already
    segmented and only serve as context.  `reply_names`: reply target message
    id -> author name.
    """
    lines = [compact_line(m, names, reply_names.get(m.get("reply_to_id"))) for m in msgs]
    jobs = []
    for a in range(n_context_before, len(msgs), SEG_LLM_CORE):
        b = min(a + SEG_LLM_CORE, len(msgs))
        lo, hi = max(0, a - SEG_LLM_CONTEXT), min(len(msgs), b + SEG_LLM_CONTEXT)
        text = _render(lines[lo:hi], msgs[lo:hi])
        key = hashlib.sha256(f"{TOPIC_SYSTEM}\0{text}\0{a - lo}\0{b - lo}".encode()).hexdigest()
        jobs.append((lo, a - lo, b - lo, text, key))

    cached = {k: json.loads(v) for k, v in cache.get(cur, guild_id, _CACHE_MODEL, [j[4] for j in jobs]).items()}
    todo = [j for j in jobs if j[4] not in cached]

    if todo:
        print(f"[TOPICS] finding topic boundaries: {len(todo)} windows to ask "
              f"({len(jobs) - len(todo)} cached)", flush=True)
    step, done = max(len(todo) // 10, 20), [0]

    def run(job):
        lo, a, b, text, key = job
        try:
            out = key, _ask(text, a, b), True
        except Exception as e:
            print(f"[TOPICS] window at {lo + a} failed ({type(e).__name__}: {e}); using gap heuristic")
            out = key, [i - lo for i in _gap_starts(msgs, lo + a, lo + b)], False
        done[0] += 1
        if done[0] % step == 0:
            print(f"[TOPICS] windows: {done[0]}/{len(todo)}", flush=True)
        return out

    with ThreadPoolExecutor(max_workers=LLM_CONCURRENCY) as pool:
        results = list(pool.map(run, todo))
    for key, starts, ok in results:
        cached[key] = starts
    cache.put(cur, guild_id, _CACHE_MODEL, [(key, json.dumps(starts)) for key, starts, ok in results if ok])
    if jobs:
        print(f"[TOPICS] {len(jobs)} windows ({len(jobs) - len(todo)} cached)")

    return {msgs[lo + i]["id"] for lo, _, _, _, key in jobs for i in cached[key]}
