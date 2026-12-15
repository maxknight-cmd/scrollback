"""Back up and restore servers' data as one bundle file.

    python -m scrollback.backup backup  [--guild ID ...] [--db NAME] [-o FILE]
    python -m scrollback.backup restore FILE [--guild ID ...] [--db NAME] [--replace] [--dry-run]
    python -m scrollback.backup list FILE [-v]

A bundle is a zip: manifest.json (servers, tables, columns, row counts) and
one Postgres COPY dump per table.  Without --guild, backup takes every server.
Each server's derivation cache (ingest/cache.py) goes with it.

Restore loads the chosen servers (default: all in the bundle) into the target
database in one transaction.  A server that already has data there is
refused unless --replace (which deletes it first).  If episode ids clash with
other servers in the target, the restored episodes are renumbered and the
digests' "(ep N)" citations rewritten to match.  The target needs the current
schema: run infra/migrate.py first.

Bundles contain members' messages: keep them out of git (backups/ is ignored)
and delete them under the same rules as the database.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import CHANNEL_REMOVED_WIPE_DAYS
from .db import get_conn, init_pool
from .guild_data import GUILD_TABLES, REGENERATED_IDS, delete_guild_data, guild_filter

FORMAT = 1
_SEQUENCES = ["episodes", *sorted(REGENERATED_IDS)]


class _Counter(io.RawIOBase):
    """Write-through stream that counts COPY rows (lines)."""

    def __init__(self, inner):
        self.inner, self.rows = inner, 0

    def writable(self):
        return True

    def write(self, b):
        data = b.encode() if isinstance(b, str) else bytes(b)
        self.rows += data.count(b"\n")
        return self.inner.write(data)


def _columns(cur, table: str) -> list[str]:
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = %s ORDER BY ordinal_position", (table,))
    return [r[0] for r in cur.fetchall()]


def _all_guilds(cur) -> list[int]:
    cur.execute("SELECT guild_id FROM guilds UNION SELECT guild_id FROM guild_config "
                "UNION SELECT DISTINCT guild_id FROM messages UNION SELECT DISTINCT guild_id FROM qa_usage")
    return sorted(r[0] for r in cur.fetchall())


def _code_version() -> str | None:
    try:
        out = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=Path(__file__).parent,
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except Exception:
        return None


def _details(cur, g: int) -> dict:
    """What a person would want to know about a server's data at a glance."""
    d = {}
    cur.execute("SELECT min(created_at)::date, max(created_at)::date FROM messages WHERE guild_id = %s", (g,))
    first, last = cur.fetchone()
    d["first_message"], d["last_message"] = str(first) if first else None, str(last) if last else None
    cur.execute("SELECT COALESCE(c.name, m.channel_id::text), count(*) FROM messages m "
                "LEFT JOIN channels c ON c.channel_id = m.channel_id WHERE m.guild_id = %s "
                "GROUP BY 1 ORDER BY 2 DESC", (g,))
    d["channels"] = [[n, k] for n, k in cur.fetchall()]
    cur.execute("SELECT count(*) FILTER (WHERE burst_type IS NULL), count(burst_type), count(summary), "
                "(SELECT count(*) FROM episode_embeddings ee JOIN episodes e2 ON e2.id = ee.episode_id "
                " WHERE e2.guild_id = %s) FROM episodes WHERE guild_id = %s", (g, g))
    d["conversations"], d["bursts"], d["summarized"], d["embedded"] = cur.fetchone()
    cur.execute("SELECT count(*) FILTER (WHERE period = 'week'), count(*) FILTER (WHERE period = 'month') "
                "FROM digests WHERE guild_id = %s", (g,))
    d["weekly_digests"], d["monthly_digests"] = cur.fetchone()
    cur.execute("SELECT (SELECT count(*) FROM identities WHERE guild_id = %s), "
                "(SELECT count(*) FROM identity_names WHERE guild_id = %s), "
                "(SELECT count(*) FROM qa_usage WHERE guild_id = %s)", (g, g, g))
    d["members"], d["name_observations"], d["questions_logged"] = cur.fetchone()
    cur.execute("SELECT c.qa_channel_id, ch.name, c.locked, c.allow_sensitive, length(c.voice), "
                "c.qa_daily_limit, c.last_ingest_at::date FROM guild_config c "
                "LEFT JOIN channels ch ON ch.channel_id = c.qa_channel_id WHERE c.guild_id = %s", (g,))
    row = cur.fetchone()
    if row:
        qa_id, qa_name, locked, sensitive, voice_len, limit, last_ingest = row
        d["settings"] = {"qa_channel": qa_name or (str(qa_id) if qa_id else None), "locked": locked,
                         "allow_sensitive": sensitive, "voice_chars": voice_len, "daily_limit": limit,
                         "last_sync": str(last_ingest) if last_ingest else None}
    return d


def backup(path: str | Path, guilds: list[int] | None = None, dbname: str | None = None) -> dict:
    """Write a bundle; returns its manifest."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")   # one consistent snapshot
        full = not guilds
        guilds = guilds or _all_guilds(cur)
        cur.execute("SELECT g, (SELECT name FROM guilds WHERE guild_id = g), "
                    "(SELECT count(*) FROM messages WHERE guild_id = g) FROM unnest(%s::bigint[]) g", (guilds,))
        servers = [{"guild_id": g, "name": n, "messages": m} for g, n, m in cur.fetchall()]
        for srv in servers:
            srv["details"] = _details(cur, srv["guild_id"])
        manifest = {"format": FORMAT, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "database": dbname, "code": _code_version(), "full": full, "servers": servers,
                    "tables": {}}
        tables = GUILD_TABLES
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for table in tables:
                cols = _columns(cur, table)
                where = " WHERE " + guild_filter(table)
                sql = cur.mogrify(f"COPY (SELECT {', '.join(cols)} FROM {table}{where}) TO STDOUT",
                                  {"guilds": guilds}).decode()
                with zf.open(f"tables/{table}.copy", "w", force_zip64=True) as member:
                    counter = _Counter(member)
                    cur.copy_expert(sql, counter)
                manifest["tables"][table] = {"columns": cols, "rows": counter.rows}
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, default=str))
    return manifest


def read_manifest(path: str | Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        return json.loads(zf.read("manifest.json"))


_CITATION = re.compile(r"\(ep [^)]*\)")


def _shift_citations(text: str, offset: int) -> str:
    """'(ep 12, 40)' -> '(ep 112, 140)' for offset 100."""
    return _CITATION.sub(lambda m: re.sub(r"\d+", lambda d: str(int(d.group()) + offset), m.group()), text)


def restore(path: str | Path, guilds: list[int] | None = None, replace: bool = False,
            dry_run: bool = False) -> dict:
    """Load servers from a bundle into the current database.  Returns a
    summary: servers, rows per table, the episode id offset applied."""
    manifest = read_manifest(path)
    if manifest["format"] != FORMAT:
        raise ValueError(f"unsupported bundle format {manifest['format']}")
    absent = [t for t in GUILD_TABLES if t not in manifest["tables"]]
    if absent:
        raise ValueError(f"bundle is missing tables {absent}: it was made by an older version; back up again")
    in_bundle = [s["guild_id"] for s in manifest["servers"]]
    guilds = guilds or in_bundle
    missing = set(guilds) - set(in_bundle)
    if missing:
        raise ValueError(f"not in this bundle: {sorted(missing)} (it has {in_bundle})")
    summary = {"servers": guilds, "rows": {}, "episode_offset": 0, "replaced": []}
    with zipfile.ZipFile(path) as zf, get_conn() as conn:
        cur = conn.cursor()
        for table, info in manifest["tables"].items():
            extra = set(info["columns"]) - set(_columns(cur, table))
            if extra:
                raise ValueError(f"{table}: bundle has columns this database lacks {sorted(extra)}; "
                                 "run infra/migrate.py on it first")
        for g in guilds:
            cur.execute("SELECT EXISTS (SELECT 1 FROM messages WHERE guild_id = %s) "
                        "OR EXISTS (SELECT 1 FROM guild_config WHERE guild_id = %s)", (g, g))
            if cur.fetchone()[0]:
                if not replace:
                    raise ValueError(f"server {g} already has data in this database; use --replace "
                                     "to delete it and restore the bundle's copy")
                delete_guild_data(cur, g)
                summary["replaced"].append(g)

        # stage every table in a temp copy, keeping only the chosen servers
        for table, info in manifest["tables"].items():
            cur.execute(f"CREATE TEMP TABLE r_{table} (LIKE {table} INCLUDING DEFAULTS) ON COMMIT DROP")
            with zf.open(f"tables/{table}.copy") as member:
                cur.copy_expert(f"COPY r_{table} ({', '.join(info['columns'])}) FROM STDIN", member)
            filt = guild_filter(table).replace("FROM episodes", "FROM r_episodes")
            cur.execute(f"DELETE FROM r_{table} WHERE NOT ({filt})", {"guilds": guilds})

        # renumber episodes if their ids are taken in this database
        cur.execute("SELECT EXISTS (SELECT 1 FROM r_episodes r JOIN episodes e ON e.id = r.id)")
        if cur.fetchone()[0]:
            cur.execute("SELECT COALESCE(max(id), 0) FROM episodes")
            top = cur.fetchone()[0]
            cur.execute("SELECT min(id) FROM r_episodes")
            off = top + 1 - cur.fetchone()[0]
            summary["episode_offset"] = off
            cur.execute("UPDATE r_episodes SET id = id + %s, parent_episode_id = parent_episode_id + %s",
                        (off, off))
            cur.execute("UPDATE r_messages SET episode_id = episode_id + %s", (off,))
            for t in ("episode_embeddings", "claims", "notable_moments"):
                cur.execute(f"UPDATE r_{t} SET episode_id = episode_id + %s", (off,))
            cur.execute("SELECT id, digest FROM r_digests")
            for rid, text in cur.fetchall():
                cur.execute("UPDATE r_digests SET digest = %s WHERE id = %s", (_shift_citations(text, off), rid))

        def copy_in(table: str, cols_sql: str | None = None, conflict: str = ""):
            cols = [c for c in manifest["tables"][table]["columns"]
                    if not (c == "id" and table in REGENERATED_IDS)]
            select = cols_sql or ", ".join(cols)
            cur.execute(f"INSERT INTO {table} ({', '.join(cols)}) SELECT {select} FROM r_{table} {conflict}")
            summary["rows"][table] = cur.rowcount

        copy_in("guilds", conflict="ON CONFLICT (guild_id) DO UPDATE SET name = EXCLUDED.name")
        copy_in("channels", conflict="ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name, "
                                     "guild_id = EXCLUDED.guild_id")
        for table in ("guild_config", "blocked_channels", "included_channels", "ingest_cursors",
                      "channel_profiles", "identities", "identity_names"):
            copy_in(table)
        msg_cols = manifest["tables"]["messages"]["columns"]
        copy_in("messages", ", ".join("NULL" if c == "episode_id" else c for c in msg_cols))
        ep_cols = manifest["tables"]["episodes"]["columns"]
        copy_in("episodes", ", ".join("NULL" if c == "parent_episode_id" else c for c in ep_cols))
        cur.execute("UPDATE episodes e SET parent_episode_id = r.parent_episode_id FROM r_episodes r "
                    "WHERE e.id = r.id AND r.parent_episode_id IS NOT NULL")
        cur.execute("UPDATE messages m SET episode_id = r.episode_id FROM r_messages r "
                    "WHERE m.id = r.id AND r.episode_id IS NOT NULL")
        for table in ("episode_embeddings", "digests", "claims", "notable_moments", "qa_usage", "derivation_cache"):
            copy_in(table)
        for table in _SEQUENCES:
            cur.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                        f"GREATEST((SELECT COALESCE(max(id), 0) FROM {table}), 1))")
        if dry_run:
            conn.rollback()
            summary["dry_run"] = True
    return summary


def default_path(guilds: list[int] | None, dbname: str | None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    who = "-".join(str(g) for g in guilds) if guilds else "all"
    return Path("backups") / f"{dbname or 'scrollback'}_{who}_{stamp}.zip"


def _mb(n: int) -> str:
    if n >= 1e5:
        return f"{n / 1e6:,.1f} MB"
    return f"{n / 1e3:,.0f} KB" if n >= 1000 else f"{n} B"


def _settings_text(st: dict) -> str:
    limit = st.get("daily_limit")
    parts = [f"Q&A #{st['qa_channel']}" if st.get("qa_channel") else "no Q&A channel",
             "locked" if st.get("locked") else "unlocked",
             f"sensitive {'on' if st.get('allow_sensitive') else 'off'}",
             "limit default" if limit is None else ("unlimited" if limit == 0 else f"limit {limit}/day")]
    return " · ".join(parts)


def _channel_lines(small: dict, gid: str, chan_name: dict) -> list[str]:
    """The opt-in list: channels included (fetched and answerable) and
    removed ones still waiting to be wiped."""
    rows = [r for r in small["included_channels"] if r["guild_id"] == gid]
    name = lambda r: f"#{chan_name.get(r['channel_id'], r['channel_id'])}"
    included = [name(r) for r in rows if not r.get("removed_at")]
    out = ["    included   " + (", ".join(included) if included else "none (nothing is fetched or answered from)")]
    removed = [r for r in rows if r.get("removed_at")]
    for i, r in enumerate(removed):
        when = datetime.fromisoformat(r["removed_at"][:10])
        wipe = when + timedelta(days=CHANNEL_REMOVED_WIPE_DAYS)
        out.append(f"    {'removed' if i == 0 else '':10s} {name(r)} on {when:%Y-%m-%d}, hidden from answers; "
                   f"data wiped from {wipe:%Y-%m-%d}")
    return out


def _voice_text(small: dict, gid: str) -> str:
    """Whether the server has its own voice note, with its opening words."""
    cfg = next((r for r in small["guild_config"] if r["guild_id"] == gid), None)
    voice = (cfg or {}).get("voice")
    if not voice:
        return "default (no voice note for this server)"
    first = voice.strip().splitlines()[0]
    preview = first if len(first) <= 90 else first[:90].rsplit(" ", 1)[0] + " …"
    return f"custom, {len(voice):,} chars: \"{preview}\""


_COPY_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\"}


def _read_small_table(zf, manifest: dict, table: str) -> list[dict]:
    """Rows of a (small) table from the bundle's COPY text dump."""
    cols = manifest["tables"][table]["columns"]
    rows = []
    for line in zf.read(f"tables/{table}.copy").decode().splitlines():
        vals = [None if v == "\\N" else re.sub(r"\\(.)", lambda e: _COPY_ESCAPES.get(e.group(1), e.group(1)), v)
                for v in line.split("\t")]
        rows.append(dict(zip(cols, vals)))
    return rows


def _snowflake_time(message_id: str | int) -> str:
    ms = (int(message_id) >> 22) + 1420070400000
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def describe(path: str | Path, verbose: bool = False) -> str:
    """Human-readable summary of a bundle."""
    path = Path(path)
    m = read_manifest(path)
    with zipfile.ZipFile(path) as zf:
        sizes = {i.filename: (i.compress_size, i.file_size) for i in zf.infolist()}
        small = {t: _read_small_table(zf, m, t) for t in ("channels", "blocked_channels", "included_channels",
                                                          "ingest_cursors", "guild_config")} if verbose else {}
    chan_name = {r["channel_id"]: r["name"] for r in small["channels"]} if verbose else {}
    made = m["created_at"].replace("T", " ").replace("+00:00", " UTC")
    lines = [f"{path}  {_mb(path.stat().st_size)}, made {made} from {m.get('database') or 'default db'}, "
             f"{'whole database' if m['full'] else 'selected servers'}"]
    for srv in m["servers"]:
        d = srv["details"]
        span = f", {d['first_message']} → {d['last_message']}" if d["first_message"] else ""
        lines.append(f"  {srv['name'] or '(name unknown)'}  id={srv['guild_id']}  {srv['messages']:,} messages{span}")
        if not verbose:
            continue
        gid = str(srv["guild_id"])
        blocked = [chan_name.get(r["channel_id"], r["channel_id"]) for r in small["blocked_channels"]
                   if r["guild_id"] == gid]
        st = d.get("settings")                         # absent: never set up in Discord
        qa = st and st["qa_channel"]
        lines += _channel_lines(small, gid, chan_name)
        lines.append("    never      " + (", ".join(f"#{b}" + (" (Q&A channel)" if b == qa else "") for b in blocked)
                                          if blocked else "none"))
        cursors = [r for r in small["ingest_cursors"] if r["guild_id"] == gid]
        if cursors:
            for i, r in enumerate(cursors):
                fetched = (r.get("last_fetched_at") or "")[:16]
                lines.append(f"    {'cursor' if i == 0 else '':10s} #{chan_name.get(r['channel_id'], r['channel_id'])}: "
                             f"fetched up to {_snowflake_time(r['last_message_id'])}"
                             + (f" (last fetch {fetched} UTC)" if fetched else ""))
        else:
            lines.append("    cursor     none (no forward sync yet)")
        lines.append("    voice      " + _voice_text(small, gid))
        chans = d["channels"]
        shown = ", ".join(f"#{n} {k:,}" for n, k in chans[:8]) + (f", … {len(chans) - 8} more" if len(chans) > 8 else "")
        lines.append(f"    messages   {len(chans)} channel{'s' if len(chans) != 1 else ''}: {shown}" if chans
                     else "    messages   none")
        lines.append(f"    episodes   {d['conversations']:,} conversations + {d['bursts']:,} bursts; "
                     f"{d['summarized']:,} summarized, {d['embedded']:,} embedded")
        lines.append(f"    digests    {d['weekly_digests']:,} weekly, {d['monthly_digests']:,} monthly")
        lines.append(f"    members    {d['members']:,} ({d['name_observations']:,} name observations)")
        lines.append(f"    settings   {_settings_text(st)}" if st else "    settings   not set up in Discord")
        last = st["last_sync"] if st else None
        lines.append(f"    questions  {d['questions_logged']:,} logged" + (f" · last sync {last}" if last else ""))
    if verbose:
        lines.append("  tables (rows, compressed / uncompressed)")
        for t, info in m["tables"].items():
            comp, raw = sizes.get(f"tables/{t}.copy", (0, 0))
            lines.append(f"    {t:20s} {info['rows']:>10,}   {_mb(comp):>9s} / {_mb(raw)}")
        lines.append(f"  format {m['format']} · code {m['code'] or 'unknown'}")
    else:
        rows = sum(i["rows"] for i in m["tables"].values())
        lines.append(f"  {rows:,} rows in {len(m['tables'])} tables (-v for details)")
    return "\n".join(lines)


def main() -> None:
    from .config import DB_NAME

    ap = argparse.ArgumentParser(description="Back up / restore servers' data as one bundle file.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="write a bundle (default: every server)")
    b.add_argument("--guild", type=int, action="append", help="server id; repeat for several")
    b.add_argument("--db", help="database name (default: DB_NAME from .env)")
    b.add_argument("-o", "--output", help="bundle path (default: backups/<db>_<servers>_<time>.zip)")
    r = sub.add_parser("restore", help="load servers from a bundle")
    r.add_argument("file")
    r.add_argument("--guild", type=int, action="append", help="server id from the bundle; repeat for several")
    r.add_argument("--db", help="target database (default: DB_NAME from .env)")
    r.add_argument("--replace", action="store_true", help="delete a server's existing data first")
    r.add_argument("--dry-run", action="store_true", help="do everything, then roll back")
    ls = sub.add_parser("list", help="show what's in a bundle")
    ls.add_argument("file")
    ls.add_argument("-v", "--verbose", action="store_true",
                    help="per-server channels, episodes, digests, members, settings; per-table sizes")
    args = ap.parse_args()

    if args.cmd == "list":
        print(describe(args.file, args.verbose))
        return
    init_pool(dbname=args.db)
    if args.cmd == "backup":
        out = args.output or default_path(args.guild, args.db or DB_NAME)
        backup(out, args.guild, args.db or DB_NAME)
        print(describe(out))
    else:
        s = restore(args.file, args.guild, args.replace, args.dry_run)
        print(("DRY RUN, rolled back: " if s.get("dry_run") else "restored ")
              + f"servers {s['servers']} into {args.db or DB_NAME}"
              + (f" (replaced existing data for {s['replaced']})" if s["replaced"] else ""))
        if s["episode_offset"]:
            print(f"  episode ids were taken here: renumbered by +{s['episode_offset']}, digest citations updated")
        print("  " + ", ".join(f"{t} {n:,}" for t, n in s["rows"].items() if n))


if __name__ == "__main__":
    main()
