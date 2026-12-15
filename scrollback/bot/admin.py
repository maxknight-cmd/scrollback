"""Server settings and admin helpers shared by the /sb slash commands
(bot/slash.py), the question handler and the console.

Admin commands are slash commands only (replies only the admin can see);
`?sb <admin command>` just points there.  See slash.py for the commands.

A server can be locked by the bot operator (console `/lock on`, or
guild_config.locked): commands that fetch, delete or change which channels
are indexed are then refused, so operator-managed data can't be wiped or
re-fetched by accident.
"""
import re

from ..db import get_conn
from ..guild_data import delete_guild_data
from ..query import usage

# Per-server job lock: one sync/rebuild/add/wipe at a time; value is the job kind
_active_jobs: dict[int, str] = {}

# ?sb words that used to be admin commands; they now point to /sb
ADMIN_WORDS = {"enable", "sync", "rebuild", "stats", "status", "blocklist", "sensitive", "wipe",
               "channels", "add", "remove", "never"}


def _ensure_guild(guild_id: int) -> None:
    with get_conn() as conn:
        conn.cursor().execute("INSERT INTO guild_config (guild_id) VALUES (%s) ON CONFLICT DO NOTHING",
                              (guild_id,))


def _get_config(guild_id: int) -> tuple[int | None, object]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT qa_channel_id, last_ingest_at FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return row if row else (None, None)


def get_allow_sensitive(guild_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT allow_sensitive FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return bool(row and row[0])


def get_voice(guild_id: int) -> str | None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT voice FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return row[0] if row else None


def is_locked(guild_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT locked FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return bool(row and row[0])


def _set_allow_sensitive(guild_id: int, allow: bool) -> None:
    with get_conn() as conn:
        conn.cursor().execute("UPDATE guild_config SET allow_sensitive = %s WHERE guild_id = %s", (allow, guild_id))


def _set_qa_channel(guild_id: int, channel_id: int) -> None:
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO guild_config (guild_id, qa_channel_id) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET qa_channel_id = EXCLUDED.qa_channel_id", (guild_id, channel_id))


def set_voice(guild_id: int, text: str | None) -> None:
    """The server's voice note; None or empty = the shared default voice."""
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO guild_config (guild_id, voice) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET voice = EXCLUDED.voice", (guild_id, (text or "").strip() or None))


def _touch_last_ingest(guild_id: int) -> None:
    with get_conn() as conn:
        conn.cursor().execute("UPDATE guild_config SET last_ingest_at = NOW() WHERE guild_id = %s", (guild_id,))


def _wipe_guild(guild_id: int) -> None:
    """Everything stored for the server (see guild_data.py)."""
    with get_conn() as conn:
        delete_guild_data(conn.cursor(), guild_id)


def _guild_stats(guild_id: int) -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM messages WHERE guild_id = %s", (guild_id,))
        msgs = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FILTER (WHERE burst_type IS NULL), COUNT(burst_type) "
                    "FROM episodes WHERE guild_id = %s", (guild_id,))
        episodes, bursts = cur.fetchone()
        cur.execute("SELECT COUNT(*) FROM episode_embeddings ee JOIN episodes e ON e.id = ee.episode_id "
                    "WHERE e.guild_id = %s", (guild_id,))
        embedded = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM identities WHERE guild_id = %s", (guild_id,))
        identities = cur.fetchone()[0]
    return {"messages": msgs, "episodes": episodes, "bursts": bursts, "embedded": embedded,
            "identities": identities}


def _autosync_on(guild_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT autosync FROM guild_config WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return bool(row and row[0])


def stats_lines(guild_id: int) -> list[str]:
    qa_ch, last_ingest = _get_config(guild_id)
    s = _guild_stats(guild_id)
    lines = [
        "📊 **scrollback stats**",
        f"Messages stored: {s['messages']:,}",
        f"Conversations: {s['episodes']:,}  (+ {s['bursts']:,} collapsed bot-game/spam bursts)",
        f"Searchable (embedded): {s['embedded']:,} of {s['episodes'] + s['bursts']:,}",
        f"Members seen: {s['identities']:,}",
        f"Q&A channel: {f'<#{qa_ch}>' if qa_ch else '(not set: /sb enable)'}",
        f"Last sync: {f'{last_ingest:%Y-%m-%d %H:%M} UTC' if last_ingest else 'never'}",
        f"Sensitive topics: {'on' if get_allow_sensitive(guild_id) else 'off'}",
        f"Questions today: {usage.used_today(guild_id)} "
        f"(limit: {usage.limit_text(usage.limit_for(guild_id)[0], usage.extra_today(guild_id))}, resets 00:00 UTC)",
        "Channels: `/sb channels`",
        f"Daily sync: {'on' if _autosync_on(guild_id) else 'off'} (`/sb autosync`)",
    ]
    if is_locked(guild_id):
        lines.append("🔒 Locked by the bot operator: syncing, wiping and changing channels are disabled.")
    return lines


def _seg_summary(seg: dict[int, dict]) -> str:
    eps = sum(r["episodes"] for r in seg.values())
    bursts = sum(r["bursts"] for r in seg.values())
    return f"{eps:,} conversations + {bursts:,} bursts"


def _unfinished_note(problems: list[str], enriched: dict) -> str:
    """Tell the admin what didn't finish; everything resumes on the next run."""
    lines = [f"• Couldn't finish fetching {p}" for p in problems[:5]]
    if len(problems) > 5:
        lines.append(f"• … and {len(problems) - 5} more channels")
    if enriched.get("unfinished"):
        lines.append(f"• {enriched['unfinished']:,} conversations/digests couldn't be processed "
                     "(Bedrock errors)")
    if not lines:
        return ""
    return ("\n⚠ Not everything finished — run `/sb sync` again later to pick up where it "
            "stopped. Nothing already done is repeated or charged twice.\n" + "\n".join(lines) + "\n")


def _enrich_summary(enriched: dict) -> str:
    return (f"Summarized {enriched['summaries']:,}, embedded {enriched['embeddings']:,}, "
            f"digests updated {enriched['digests']:,}")


def _channel_key(name: str) -> str:
    """'🛡┃mod-chat' and '#mod-chat' both -> 'mod-chat'."""
    return re.sub(r"^[^a-z0-9]+", "", name.split("┃")[-1].strip().lstrip("#").lower())


def prefix_reply(command: str, qa_channel_id: int | None) -> str | None:
    """What `?sb <word …>` gets instead of an answer, or None to answer it
    as a question.  Admin commands are slash-only, so their replies stay
    private; this never names channels other than the Q&A one."""
    if command == "help":
        if qa_channel_id is None:
            return "👋 Not set up here yet. A server admin can start with `/sb enable`."
        return (f"Ask about this server's history in <#{qa_channel_id}>: `?sb <question>`.\n"
                "Admins: `/sb` (replies are only visible to you).")
    if command in ADMIN_WORDS:
        return "⚙️ Admin commands are slash commands now: type `/sb` (the replies are only visible to you)."
    if qa_channel_id is None:
        return "⚠ Not set up here yet. A server admin can start with `/sb enable`."
    return None
