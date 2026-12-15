"""Who is who: Discord IDs are people, names are labels that change.

Members rename themselves, and sometimes borrow each other's names as a
joke.  So everything downstream refers to people by Discord ID:

  - identity_names records every name a user was seen with, and when
    (gateway events and live messages exactly; history fetches only as of the
    fetch, since Discord's API returns current names for old messages)
  - each user gets a permanent short tag (u1, u2, …) per guild
  - transcripts label authors and mentions as name[tag], where name is the
    name in effect at the message's time (best known), so two people sharing
    a name stay distinct and one person under many names stays one person
"""
from __future__ import annotations

import bisect
from datetime import datetime



def record_name(cur, guild_id: int, user_id: int, kind: str, name: str | None,
                seen_at: datetime, source: str, evidence_message_id: int | None = None,
                note: str | None = None) -> bool:
    """Add an observation unless the user's latest name of this kind (at or
    before seen_at) is already `name`.  Returns True if a row was added."""
    if not name:
        return False
    # Observed and inferred names are tracked separately, so an inferred guess
    # never suppresses a real observation (and vice versa).
    cur.execute(
        "SELECT name FROM identity_names WHERE guild_id = %s AND user_id = %s AND kind = %s "
        "AND seen_at <= %s AND (source = 'inferred') = %s ORDER BY seen_at DESC, id DESC LIMIT 1",
        (guild_id, user_id, kind, seen_at, source == "inferred"),
    )
    row = cur.fetchone()
    if row and row[0] == name:
        return False
    cur.execute(
        "INSERT INTO identity_names (guild_id, user_id, kind, name, seen_at, source, "
        "evidence_message_id, note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (guild_id, user_id, kind, name, seen_at, source, evidence_message_id, note),
    )
    return True


def ensure_tags(cur, guild_id: int) -> None:
    """Give every identity in the guild a permanent tag, in order of first appearance."""
    cur.execute(
        "SELECT COALESCE(MAX(substring(tag from 2)::int), 0) FROM identities "
        "WHERE guild_id = %s AND tag IS NOT NULL",
        (guild_id,),
    )
    nxt = cur.fetchone()[0] + 1
    cur.execute(
        "SELECT user_id FROM identities WHERE guild_id = %s AND tag IS NULL "
        "ORDER BY first_seen_at NULLS LAST, user_id",
        (guild_id,),
    )
    for (user_id,) in cur.fetchall():
        cur.execute("UPDATE identities SET tag = %s WHERE guild_id = %s AND user_id = %s",
                    (f"u{nxt}", guild_id, user_id))
        nxt += 1


class NameBook:
    """Names for one guild: current names, tags, and display names over time."""

    def __init__(self, cur, guild_id: int):
        ensure_tags(cur, guild_id)
        cur.execute(
            "SELECT user_id, tag, COALESCE(display_name, username, user_id::text) "
            "FROM identities WHERE guild_id = %s",
            (guild_id,),
        )
        self.tags: dict[int, str] = {}
        self.current: dict[int, str] = {}
        for uid, tag, name in cur.fetchall():
            self.tags[uid], self.current[uid] = tag, name
        # Transcripts only use names we actually observed (never 'inferred').
        cur.execute(
            "SELECT user_id, seen_at, name FROM identity_names "
            "WHERE guild_id = %s AND kind = 'display' AND source <> 'inferred' "
            "ORDER BY user_id, seen_at, id",
            (guild_id,),
        )
        self._times: dict[int, list] = {}
        self._names: dict[int, list] = {}
        for uid, at, name in cur.fetchall():
            self._times.setdefault(uid, []).append(at)
            self._names.setdefault(uid, []).append(name)

    def name_at(self, user_id: int, at: datetime | None) -> str:
        """The display name in effect at `at`: the latest observation at or
        before it, else the earliest known after it, else the current name."""
        times = self._times.get(user_id)
        if times and at is not None:
            k = bisect.bisect_right(times, at) - 1
            return self._names[user_id][max(k, 0)]
        return self.current.get(user_id, str(user_id))

    def label(self, user_id: int, at: datetime | None = None) -> str:
        return f"{self.name_at(user_id, at)}[{self.tags.get(user_id, '?')}]"

    def legend(self, user_ids) -> str:
        """'u3=alex, u7=sam_uk' — current names for the given people."""
        return ", ".join(f"{self.tags[u]}={self.current[u]}" for u in sorted(user_ids, key=lambda u: self.tags.get(u, ""))
                         if u in self.tags)
