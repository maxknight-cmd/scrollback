"""Exact counts of a word or phrase across a server's stored messages.

The answering model supplies the spellings and variants people would type
("coffee everyday", "coffee every day"); Postgres does the counting,
case-insensitively on whole words, so "how many times" questions get real
numbers instead of estimates from search results.  With whole=True a
message counts only when it is just the phrase ("hi", "Hi!" but not "hi
alex"), and with a responder, each match is checked for that member's (or
bot's) answer in the channel: did they answer, with what, and whose
matches got answered most.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta

from ..db import get_conn
from ..guild_data import answerable_channel_sql

MAX_PHRASES = 10
MAX_PHRASE_CHARS = 100
_TOP_PEOPLE = 10
_EXAMPLES = 3
_MENTION = re.compile(r"<@!?(\d+)>")
_EDGE = "[[:space:][:punct:]]*"
MAX_WITHIN_SECONDS = 3600


def phrase_pattern(phrase: str) -> str:
    """A Postgres regex matching the phrase as whole words, any case, with any
    run of whitespace between words.  Everything else matches literally."""
    words = phrase.strip().split()
    body = r"\s+".join("".join(c if c.isalnum() or c == "_" else "\\" + c for c in w) for w in words)
    start = r"\m" if re.match(r"\w", words[0]) else ""
    end = r"\M" if re.search(r"\w$", words[-1]) else ""
    return start + body + end


def whole_pattern(phrase: str) -> str:
    """phrase_pattern for a message that is nothing but the phrase, give or
    take spaces and punctuation around it."""
    return f"^{_EDGE}{phrase_pattern(phrase)}{_EDGE}$"


def _link(guild_id: int, channel_id: int, message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


def count_mentions(guild_id: int, phrases: list[str], after: str | None = None,
                   before: str | None = None, by: str = "year", include_bots: bool = False,
                   group_by: str = "speaker", people: list[str] | None = None, whole: bool = False,
                   responder: str | None = None, reply_phrases: list[str] | None = None,
                   within_seconds: float = 120) -> dict:
    """Count stored messages containing any of the phrases (or, with whole,
    consisting of one).  Returns totals, per-phrase and per-person counts,
    counts per year or month, the first and latest examples, and how much
    history the archive covers.  With group_by='target', also who the
    messages were aimed at (see _targets); with a responder, how that member
    answered them (see _responses)."""
    only_people = people                     # 'people' is reused below for the top speakers
    phrases = [p.strip()[:MAX_PHRASE_CHARS] for p in phrases if p and p.strip()][:MAX_PHRASES]
    if not phrases:
        return {"error": "no phrases given"}
    pattern_of = whole_pattern if whole else phrase_pattern
    patterns = [pattern_of(p) for p in phrases]
    combined = "|".join(f"(?:{p})" for p in patterns)
    unit = "month" if by == "month" else "year"
    where = ("m.guild_id = %(g)s AND m.content ~* %(re)s AND NOT m.forwarded "
             "AND (%(after)s::date IS NULL OR m.created_at >= %(after)s::date) "
             "AND (%(before)s::date IS NULL OR m.created_at < %(before)s::date)")
    if not include_bots:
        where += " AND NOT COALESCE(i.is_bot, FALSE)"
    where += f" AND {answerable_channel_sql('m')}"
    params = {"g": guild_id, "re": combined, "after": after, "before": before}
    base = (f"FROM messages m LEFT JOIN identities i ON i.guild_id = m.guild_id AND i.user_id = m.author_id "
            f"WHERE {where}")
    with get_conn() as conn:
        cur = conn.cursor()
        per_phrase = ", ".join(f"count(*) FILTER (WHERE m.content ~* %(p{k})s)" for k in range(len(patterns)))
        params.update({f"p{k}": p for k, p in enumerate(patterns)})
        cur.execute(f"SELECT count(*), COALESCE(sum(regexp_count(m.content, %(re)s, 1, 'i')), 0), "
                    f"{per_phrase} {base}", params)
        row = cur.fetchone()
        total, uses, by_phrase = row[0], row[1], dict(zip(phrases, row[2:]))
        cur.execute(f"SELECT COALESCE(i.display_name, i.username, m.author_id::text), i.tag, count(*) {base} "
                    f"GROUP BY 1, 2 ORDER BY 3 DESC LIMIT {_TOP_PEOPLE}", params)
        people = [(f"{n}[{t}]" if t else n, c) for n, t, c in cur.fetchall()]
        cur.execute(f"SELECT count(DISTINCT m.author_id) {base}", params)
        n_people = cur.fetchone()[0]
        cur.execute(f"SELECT to_char(date_trunc('{unit}', m.created_at), "
                    f"'{'YYYY-MM' if unit == 'month' else 'YYYY'}'), count(*) {base} GROUP BY 1 ORDER BY 1", params)
        periods = cur.fetchall()
        examples = {}
        for label, order in (("first", "ASC"), ("latest", "DESC")):
            cur.execute(f"SELECT m.created_at, COALESCE(i.display_name, i.username, m.author_id::text), i.tag, "
                        f"m.content, m.channel_id, m.id {base} ORDER BY m.id {order} LIMIT {_EXAMPLES}", params)
            examples[label] = [
                {"at": f"{at:%Y-%m-%d}", "who": f"{n}[{t}]" if t else n,
                 "text": " ".join(text.split())[:160], "link": _link(guild_id, ch, mid)}
                for at, n, t, text, ch, mid in cur.fetchall()]
        cur.execute("SELECT count(*), min(created_at)::date, max(created_at)::date FROM messages "
                    "WHERE guild_id = %s", (guild_id,))
        stored, first_day, last_day = cur.fetchone()
        ids = {int(u) for e in examples["first"] + examples["latest"] for u in _MENTION.findall(e["text"])}
        if ids:
            cur.execute("SELECT user_id, COALESCE(display_name, username) FROM identities "
                        "WHERE guild_id = %s AND user_id = ANY(%s)", (guild_id, list(ids)))
            names = dict(cur.fetchall())
            for e in examples["first"] + examples["latest"]:
                e["text"] = _MENTION.sub(lambda m: "@" + names.get(int(m.group(1)), "someone"), e["text"])
        targets = _targets(cur, guild_id, base, params, only_people) if group_by == "target" else None
        responses = (_responses(cur, guild_id, base, params, responder, reply_phrases, pattern_of,
                                within_seconds, unit, only_people) if responder else None)
    return {"phrases": phrases, "messages": total, "uses": int(uses), "by_phrase": by_phrase, "targets": targets,
            "whole": whole, "responses": responses,
            "people": people, "n_people": n_people, "periods": periods, "unit": unit,
            "examples": examples, "include_bots": include_bots,
            "archive": {"messages": stored, "from": str(first_day), "to": str(last_day)},
            "after": after, "before": before}


# ─── Who a message was aimed at ──────────────────────────────────────────────

_TOP_TARGETS = 15
_TOP_DAYS = 4
_NAME_STOPWORDS = set("me you everyone everybody chat bot bro man dude guys all here there the and lol "
                      "yes no ok okay hey hi bye mom dad baby boss king queen".split())


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split())


def _name_variants(raw: str) -> set[str]:
    """How people write a name: in full, without trailing digits
    ('robin13' -> 'robin'), and the first part of user-style names
    ('sam_uk' -> 'sam')."""
    raw = raw.split("#")[0]
    full = _norm(raw)
    out = {full, re.sub(r"\d+$", "", full).strip()}
    if re.search(r"[_.]", raw):
        first = _norm(re.split(r"[_.]", raw)[0])
        if len(first) >= 2:
            out.add(first)
    return {v for v in out if v}


def _name_index(cur, guild_id: int) -> tuple[re.Pattern | None, dict[str, int]]:
    """A regex over members' known names (current and past, display and user
    names, plus _name_variants) and name -> user id.  Names under 3
    characters (except user-name parts like 'sam'), numbers, common words and
    names held by more than one person are left out."""
    cur.execute("SELECT user_id, display_name, username FROM identities WHERE guild_id = %s AND NOT is_bot", (guild_id,))
    owners: dict[str, set[int]] = {}
    short_ok: set[str] = set()
    for uid, *names in cur.fetchall():
        for n in names:
            if n:
                for v in _name_variants(n):
                    owners.setdefault(v, set()).add(uid)
                if re.search(r"[_.]", n):
                    short_ok.add(_norm(re.split(r"[_.]", n)[0]))
    cur.execute("SELECT i.user_id, n.name FROM identity_names n JOIN identities i ON i.guild_id = n.guild_id "
                "AND i.user_id = n.user_id WHERE n.guild_id = %s AND n.source <> 'inferred' AND NOT i.is_bot",
                (guild_id,))
    for uid, n in cur.fetchall():
        for v in _name_variants(n):
            owners.setdefault(v, set()).add(uid)
    names = {n: next(iter(u)) for n, u in owners.items()
             if len(u) == 1 and (len(n) >= 3 or n in short_ok) and not n.isdigit() and n not in _NAME_STOPWORDS}
    if not names:
        return None, {}
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])({alt})(?![a-z0-9])"), names


def _targets(cur, guild_id: int, base: str, params: dict, people: list[str] | None = None) -> list[dict]:
    """Who the matching messages were aimed at: the author of the message
    they reply to, anyone they @mention, and members named in the text.  A
    message aimed at nobody ('happy birthday!!') joins the pile-on: it's
    credited to whoever the other matching messages in that channel within
    12 hours were aimed at.  Per person: messages, distinct senders, and the
    calendar days (month-day, across years) with the most senders, so yearly
    events like birthdays stand out from one-offs.  Days are UTC."""
    cur.execute(f"SELECT m.author_id, m.created_at, m.content, m.mention_ids, t.author_id, m.channel_id "
                f"{base.replace('WHERE', 'LEFT JOIN messages t ON t.id = m.reply_to_id AND t.channel_id = m.channel_id WHERE', 1)} "
                f"ORDER BY m.created_at", params)
    rows = cur.fetchall()
    pattern, names = _name_index(cur, guild_id)
    aimed_at = []
    for author, at, content, mentions, reply_author, channel in rows:
        aimed = set(mentions or []) | ({reply_author} if reply_author else set())
        if pattern:
            aimed |= {names[n] for n in pattern.findall(_norm(content or ""))}
        aimed.discard(author)
        aimed_at.append(aimed)
    window = timedelta(hours=12)
    for k, (author, at, _, _, _, channel) in enumerate(rows):
        if aimed_at[k]:
            continue
        near = Counter(uid for j, row in enumerate(rows) if row[5] == channel and abs(row[1] - at) <= window
                       for uid in aimed_at[j] if j != k)
        if near:
            top = near.most_common(1)[0][0]
            if top != author:
                aimed_at[k] = {top}
    per: dict[int, dict] = {}
    for (author, at, *_), aimed in zip(rows, aimed_at):
        for uid in aimed:
            p = per.setdefault(uid, {"messages": 0, "senders": set(), "days": {}})
            p["messages"] += 1
            p["senders"].add(author)
            day = p["days"].setdefault(f"{at:%m-%d}", {"senders": set(), "years": set()})
            day["senders"].add(author)
            day["years"].add(at.year)
    wanted, unknown = None, []
    if people:
        wanted = []
        for name in people[:20]:
            found = _find_person(cur, guild_id, name)
            if len(found) == 1:
                wanted.append(found[0][0])
            else:
                unknown.append(name)
        for uid in wanted:
            per.setdefault(uid, {"messages": 0, "senders": set(), "days": {}})
    if not per:
        return [{"who": f"(no member matches {n!r})", "messages": 0, "senders": 0, "days": []} for n in unknown]
    cur.execute("SELECT user_id, COALESCE(display_name, username), tag, is_bot FROM identities "
                "WHERE guild_id = %s AND user_id = ANY(%s)", (guild_id, list(per)))
    who = {u: (f"{n}[{t}]" if t else n, bot) for u, n, t, bot in cur.fetchall()}
    out = [{"who": f"(no single member matches {n!r})", "messages": 0, "senders": 0, "days": []} for n in unknown]
    chosen = per.items() if wanted is None else [(u, per[u]) for u in wanted]
    for uid, p in sorted(chosen, key=lambda kv: -len(kv[1]["senders"])):
        label, bot = who.get(uid, (str(uid), False))
        if bot:
            continue
        days = sorted(p["days"].items(), key=lambda kv: (-len(kv[1]["senders"]), kv[0]))[:_TOP_DAYS]
        out.append({"who": label, "messages": p["messages"], "senders": len(p["senders"]),
                    "days": [(d, len(v["senders"]), sorted(v["years"])) for d, v in days]})
        if wanted is None and len(out) >= _TOP_TARGETS:
            break
    return out


# ─── How someone answered ────────────────────────────────────────────────────

def _responses(cur, guild_id: int, base: str, params: dict, responder: str, reply_phrases: list[str] | None,
               pattern_of, within_seconds: float, unit: str, people: list[str] | None = None) -> dict:
    """For each matching message (other than the responder's own), the
    responder's answer in the same channel within the window: a Discord
    reply to it, or else their first message after it that isn't a reply to
    something else.  When one answer follows several matches ("hi" "hii" ->
    "hi"), only the match it replies to, or else the latest, gets it; the
    earlier ones count as unanswered (superseded).  Whether the answer
    matches reply_phrases (matched the same way as the phrases), per period
    and per person who posted the matches (top ones, or the people named).
    Matches from before the responder's first message on the server are
    left out: they couldn't have answered yet."""
    found = _find_person(cur, guild_id, responder)
    if len(found) != 1:
        return {"error": f"no member matches {responder!r}" if not found else
                f"{responder!r} matches several members: " + ", ".join(n for _, n in found[:10])}
    uid, label = found[0]
    within = max(1.0, min(float(within_seconds or 120), MAX_WITHIN_SECONDS))
    replies = [p.strip()[:MAX_PHRASE_CHARS] for p in (reply_phrases or []) if p and p.strip()][:MAX_PHRASES]
    reply_re = "|".join(f"(?:{pattern_of(p)})" for p in replies) or None
    cur.execute("SELECT min(created_at) FROM messages WHERE guild_id = %s AND author_id = %s", (guild_id, uid))
    since = cur.fetchone()[0]
    if since is None:
        return {"error": f"{label} has no stored messages"}
    q = dict(params, resp=uid, within=within, rre=reply_re, since=since)
    lateral = ("LEFT JOIN LATERAL (SELECT r.id, r.content, r.created_at, r.reply_to_id = m.id AS linked "
               "FROM messages r "
               "WHERE r.guild_id = m.guild_id AND r.channel_id = m.channel_id AND r.author_id = %(resp)s "
               "AND r.created_at >= m.created_at AND r.id > m.id "
               "AND r.created_at <= m.created_at + %(within)s * interval '1 second' "
               "AND (r.reply_to_id IS NULL OR r.reply_to_id = m.id) "
               "ORDER BY r.reply_to_id = m.id DESC NULLS LAST, r.created_at, r.id LIMIT 1) r ON TRUE WHERE")
    cur.execute(f"SELECT m.id, m.channel_id, m.created_at, m.author_id, "
                f"COALESCE(i.display_name, i.username, m.author_id::text), i.tag, m.content, "
                f"r.id, r.content, r.created_at, (%(rre)s::text IS NOT NULL AND r.content ~* %(rre)s), r.linked "
                f"{base.replace('WHERE', lateral, 1)} AND m.author_id <> %(resp)s ORDER BY m.id", q)
    rows = cur.fetchall()
    earlier = sum(1 for r in rows if r[2] < since)
    rows = [r for r in rows if r[2] >= since]
    owner: dict[int, tuple] = {}                 # reply id -> (linked, match id) of the match it answers
    for mid, *_, rid, _, _, _, linked in rows:
        if rid is not None:
            owner[rid] = max(owner.get(rid, (False, 0)), (bool(linked), mid))
    periods: dict[str, list[int]] = {}
    per: dict[int, dict] = {}
    hits, misses, other, delays = [], [], [], []
    superseded = linked_replies = 0
    for mid, ch, at, author, name, tag, text, rid, rtext, rat, matched, linked in rows:
        key = f"{at:%Y-%m}" if unit == "month" else f"{at:%Y}"
        p = periods.setdefault(key, [0, 0, 0])
        who = f"{name}[{tag}]" if tag else name
        person = per.setdefault(author, {"who": who, "prompts": 0, "answered": 0, "matched": 0})
        p[0] += 1
        person["prompts"] += 1
        ex = {"at": f"{at:%Y-%m-%d}", "who": who, "text": " ".join(text.split())[:80],
              "link": _link(guild_id, ch, mid)}
        if rid is None:
            misses.append(ex)
            continue
        if owner[rid][1] != mid:
            superseded += 1
            continue
        p[1] += 1
        person["answered"] += 1
        linked_replies += bool(linked)
        delays.append((rat - at).total_seconds())
        ex["reply"] = " ".join((rtext or "(no text: an embed or attachment)").split())[:80]
        ex["reply_link"] = _link(guild_id, ch, rid)
        if matched:
            p[2] += 1
            person["matched"] += 1
            hits.append(ex)
        else:
            other.append(ex)
    delays.sort()
    ranked = sorted(per.items(), key=lambda kv: (-kv[1]["matched" if replies else "answered"],
                                                 -kv[1]["answered"], -kv[1]["prompts"]))
    for rank, (_, v) in enumerate(ranked, 1):
        v["rank"] = rank
    by_person = [v for _, v in ranked[:_TOP_PEOPLE]]
    if people:
        by_person = []
        for name in people[:20]:
            hit = _find_person(cur, guild_id, name)
            if len(hit) != 1:
                by_person.append({"who": f"(no single member matches {name!r})"})
            else:
                by_person.append(per.get(hit[0][0], {"who": hit[0][1], "prompts": 0, "answered": 0,
                                                    "matched": 0, "rank": None}))
    return {"responder": label, "within_seconds": within, "since": f"{since:%Y-%m-%d}", "left_out": earlier,
            "reply_phrases": replies, "prompts": len(rows), "answered": sum(p[1] for p in periods.values()),
            "matched": sum(p[2] for p in periods.values()), "superseded": superseded,
            "linked_replies": linked_replies, "prompters": len(per), "by_person": by_person,
            "median_seconds": round(delays[len(delays) // 2]) if delays else None,
            "periods": sorted((k, *v) for k, v in periods.items()),
            "examples": {"matched": hits[-_EXAMPLES:], "other reply": other[-_EXAMPLES:],
                         "no reply": misses[-_EXAMPLES:]}}


# ─── Activity ────────────────────────────────────────────────────────────────

def _find_person(cur, guild_id: int, text: str) -> list[tuple[int, str]]:
    """Members matching a tag (u12), or a current or past name."""
    t = text.strip().strip("[]@").lower()
    if re.fullmatch(r"u\d+", t):
        cur.execute("SELECT user_id, COALESCE(display_name, username) || '[' || tag || ']' FROM identities "
                    "WHERE guild_id = %s AND tag = %s", (guild_id, t))
        return cur.fetchall()
    key = _norm(t)
    cur.execute("""
        SELECT DISTINCT i.user_id, COALESCE(i.display_name, i.username) || '[' || i.tag || ']'
        FROM identities i LEFT JOIN identity_names n ON n.guild_id = i.guild_id AND n.user_id = i.user_id
        WHERE i.guild_id = %s AND (lower(i.display_name) = %s OR lower(split_part(i.username, '#', 1)) = %s
                                   OR lower(n.name) = %s)""", (guild_id, t, t, t))
    exact = cur.fetchall()
    if exact:
        return exact
    cur.execute("SELECT user_id, COALESCE(display_name, username) || '[' || tag || ']' FROM identities "
                "WHERE guild_id = %s AND (display_name ILIKE %s OR username ILIKE %s)",
                (guild_id, f"%{key}%", f"%{key}%"))
    return cur.fetchall()


def activity(guild_id: int, after: str | None = None, before: str | None = None, by: str = "person",
             person: str | None = None, top: int = 10) -> dict:
    """Exact message counts (bots left out) for a period: top people, top
    channels, or per month; optionally for one person."""
    by = by if by in ("person", "channel", "month") else "person"
    top = max(1, min(int(top or 10), 50))
    where = ("m.guild_id = %(g)s AND NOT COALESCE(i.is_bot, FALSE) "
             "AND (%(after)s::date IS NULL OR m.created_at >= %(after)s::date) "
             "AND (%(before)s::date IS NULL OR m.created_at < %(before)s::date) "
             f"AND {answerable_channel_sql('m')}")
    params = {"g": guild_id, "after": after, "before": before}
    with get_conn() as conn:
        cur = conn.cursor()
        label = None
        if person:
            found = _find_person(cur, guild_id, person)
            if len(found) != 1:
                return {"error": f"no member matches {person!r}" if not found else
                        f"{person!r} matches several members: " + ", ".join(n for _, n in found[:10])}
            where += " AND m.author_id = %(u)s"
            params["u"], label = found[0]
        base = f"FROM messages m LEFT JOIN identities i ON i.guild_id = m.guild_id AND i.user_id = m.author_id WHERE {where}"
        cur.execute(f"SELECT count(*), count(DISTINCT m.author_id), min(m.created_at)::date, max(m.created_at)::date {base}",
                    params)
        total, people, first, last = cur.fetchone()
        if by == "person":
            cur.execute(f"SELECT COALESCE(i.display_name, i.username, m.author_id::text) || "
                        f"COALESCE('[' || i.tag || ']', ''), count(*) {base} GROUP BY 1 ORDER BY 2 DESC LIMIT {top}", params)
        elif by == "channel":
            cur.execute(f"SELECT COALESCE(c.name, m.channel_id::text), count(*) "
                        f"{base.replace('WHERE', 'LEFT JOIN channels c ON c.channel_id = m.channel_id WHERE', 1)} "
                        f"GROUP BY 1 ORDER BY 2 DESC LIMIT {top}", params)
        else:
            cur.execute(f"SELECT to_char(date_trunc('month', m.created_at), 'YYYY-MM'), count(*) {base} "
                        f"GROUP BY 1 ORDER BY 1", params)
        rows = cur.fetchall()
    return {"by": by, "rows": rows, "total": total, "people": people, "person": label,
            "first": str(first) if first else None, "last": str(last) if last else None,
            "after": after, "before": before}
