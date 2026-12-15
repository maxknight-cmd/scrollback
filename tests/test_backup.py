"""Backup / restore bundles and the shared list of per-server tables."""
import json
import os

import pytest

from scrollback import backup
from scrollback.db import get_conn
from scrollback.guild_data import GUILD_TABLES, REGENERATED_IDS, delete_guild_data, guild_filter

A, B, CH_A, CH_B = 1, 2, 11, 22
VEC = "[" + ",".join(["0.1"] * 1024) + "]"


def _seed():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO guilds VALUES (%s, 'Server A', now()), (%s, 'Server B', now())", (A, B))
        cur.execute("INSERT INTO channels VALUES (%s, %s, 'general', now()), (%s, %s, 'chat', now())", (CH_A, A, CH_B, B))
        cur.execute("INSERT INTO guild_config (guild_id, qa_channel_id, locked, voice, qa_daily_limit) "
                    "VALUES (%s, 99, TRUE, 'talk casual', 5)", (A,))
        cur.execute("INSERT INTO blocked_channels (guild_id, channel_id) VALUES (%s, 99)", (A,))
        cur.execute("INSERT INTO included_channels (guild_id, channel_id, removed_at) VALUES "
                    "(%s, %s, NULL), (%s, 12, '2026-10-01')", (A, CH_A, A))
        cur.execute("INSERT INTO ingest_cursors VALUES (%s, %s, 103, now())", (A, CH_A))
        cur.execute("INSERT INTO channel_profiles (guild_id, channel_id, total_messages) VALUES (%s, %s, 3)", (A, CH_A))
        cur.execute("INSERT INTO identities (user_id, guild_id, username, display_name, tag) VALUES "
                    "(7, %s, 'alex', 'alex', 'u1'), (8, %s, 'sam', 'sam_uk', 'u2'), (7, %s, 'alex', 'al', 'u1')",
                    (A, A, B))
        cur.execute("INSERT INTO identity_names (guild_id, user_id, kind, name, seen_at, source) "
                    "VALUES (%s, 7, 'display', 'alex', now(), 'fetch')", (A,))
        for mid, author, reply, text in [(101, 7, None, "coffee everyday"), (102, 8, 101, "fuck yeah"),
                                         (103, 7, 101, "back to that")]:
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, reply_to_id, content, created_at, "
                        "mention_ids, attachments) VALUES (%s, %s, %s, %s, %s, %s, now(), '{8}', '[]')",
                        (mid, A, CH_A, author, reply, text))
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                    "VALUES (201, %s, %s, 7, 'other server', now())", (B, CH_B))
        for eid, g, ch, first, last, parent in [(10, A, CH_A, 101, 102, None), (11, A, CH_A, 103, 103, 10),
                                                (20, B, CH_B, 201, 201, None)]:
            cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, "
                        "parent_episode_id, started_at, ended_at, message_count, participant_ids, transcript, summary, "
                        "search_tsv) VALUES (%s, %s, %s, %s, %s, %s, now(), now(), 1, '{7}', 't', 's', to_tsvector('t'))",
                        (eid, g, ch, first, last, parent))
        cur.execute("UPDATE messages SET episode_id = CASE WHEN id < 103 THEN 10 WHEN id = 103 THEN 11 ELSE 20 END")
        cur.execute("INSERT INTO episode_embeddings (episode_id, embedding, model_id) VALUES "
                    "(10, %s, 'titan'), (11, %s, 'titan'), (20, %s, 'titan')", (VEC, VEC, VEC))
        cur.execute("INSERT INTO digests (guild_id, channel_id, period, period_start, period_end, episode_count, "
                    "digest, input_hash, model_id) VALUES (%s, %s, 'week', '2024-01-01', '2024-01-08', 2, "
                    "'- coffee talk (ep 10, 11)\n- more (ep 11)', 'h', 'haiku')", (A, CH_A))
        cur.execute("INSERT INTO qa_usage (guild_id, user_id, status, output_tokens) VALUES (%s, 7, 'answered', 50)", (A,))
        cur.execute("INSERT INTO derivation_cache (guild_id, input_hash, model_id, summary) VALUES "
                    "(%s, 'x', 'haiku', 'cached A'), (%s, 'x', 'haiku', 'cached B')", (A, B))


def _snapshot(guild: int) -> dict:
    """Every row stored for a server, minus ids that restore regenerates."""
    out = {}
    with get_conn() as conn:
        cur = conn.cursor()
        for t in GUILD_TABLES:
            cur.execute(f"SELECT row_to_json(x)::jsonb {'- ' + repr('id') if t in REGENERATED_IDS else ''} "
                        f"FROM {t} x WHERE {guild_filter(t)}", {"guilds": [guild]})
            out[t] = sorted(json.dumps(r[0], sort_keys=True) for r in cur.fetchall())
    return out


def _count(table: str) -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT count(*) FROM {table}")
        return cur.fetchone()[0]


def test_every_table_is_in_the_backup_and_wipe_lists(pool_db):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        tables = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT table_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND column_name = 'guild_id'")
        with_guild = {r[0] for r in cur.fetchall()}
    assert tables == set(GUILD_TABLES)
    assert with_guild <= set(GUILD_TABLES)


def test_one_server_survives_backup_wipe_restore(pool_db, tmp_path):
    _seed()
    before_a, before_b = _snapshot(A), _snapshot(B)
    m = backup.backup(tmp_path / "a.zip", [A])
    assert not m["full"] and m["tables"]["derivation_cache"]["rows"] == 1   # A's cache only
    assert [s["name"] for s in m["servers"]] == ["Server A"] and m["tables"]["messages"]["rows"] == 3

    with get_conn() as conn:
        delete_guild_data(conn.cursor(), A)
    assert all(not rows for rows in _snapshot(A).values())              # wipe leaves nothing
    assert _snapshot(B) == before_b

    s = backup.restore(tmp_path / "a.zip")
    assert s["episode_offset"] == 0 and s["rows"]["messages"] == 3
    assert _snapshot(A) == before_a and _snapshot(B) == before_b


def test_restore_refuses_existing_data_unless_replace(pool_db, tmp_path):
    _seed()
    before = _snapshot(A)
    backup.backup(tmp_path / "a.zip", [A])
    with pytest.raises(ValueError, match="already has data"):
        backup.restore(tmp_path / "a.zip")
    assert backup.restore(tmp_path / "a.zip", replace=True)["replaced"] == [A]
    assert _snapshot(A) == before


def test_restore_renumbers_clashing_episodes_and_rewrites_citations(pool_db, tmp_path):
    _seed()
    backup.backup(tmp_path / "a.zip", [A])
    with get_conn() as conn:
        cur = conn.cursor()
        delete_guild_data(cur, A)
        cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                    "VALUES (202, %s, %s, 7, 'x', now())", (B, CH_B))
        cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, started_at, "
                    "ended_at, message_count, participant_ids, transcript) "
                    "VALUES (11, %s, %s, 202, 202, now(), now(), 1, '{7}', 'takes id 11')", (B, CH_B))
    s = backup.restore(tmp_path / "a.zip")
    off = s["episode_offset"]
    assert off == 21 - 10                                                # renumbered above the highest id (20)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, parent_episode_id FROM episodes WHERE guild_id = %s ORDER BY id", (A,))
        assert cur.fetchall() == [(21, None), (22, 21)]
        cur.execute("SELECT id, episode_id FROM messages WHERE guild_id = %s ORDER BY id", (A,))
        assert cur.fetchall() == [(101, 21), (102, 21), (103, 22)]
        cur.execute("SELECT episode_id FROM episode_embeddings WHERE episode_id > 20 ORDER BY 1")
        assert [r[0] for r in cur.fetchall()] == [21, 22]
        cur.execute("SELECT digest FROM digests WHERE guild_id = %s", (A,))
        assert cur.fetchone()[0] == "- coffee talk (ep 21, 22)\n- more (ep 22)"
        cur.execute("SELECT transcript FROM episodes WHERE id = 11")
        assert cur.fetchone()[0] == "takes id 11"                        # the other server's episode untouched


def test_full_bundle_has_cache_and_one_server_can_be_picked_from_it(pool_db, tmp_path):
    _seed()
    before_b = _snapshot(B)
    m = backup.backup(tmp_path / "all.zip")
    assert m["full"] and m["tables"]["derivation_cache"]["rows"] == 2
    assert {s["guild_id"] for s in m["servers"]} == {A, B}

    with get_conn() as conn:
        delete_guild_data(conn.cursor(), B)
    s = backup.restore(tmp_path / "all.zip", guilds=[B])                  # only B; A still in place
    assert s["servers"] == [B] and _snapshot(B) == before_b
    assert _count("derivation_cache") == 2                               # B's row back, A's untouched
    with pytest.raises(ValueError, match="not in this bundle"):
        backup.restore(tmp_path / "all.zip", guilds=[3])


def test_dry_run_changes_nothing(pool_db, tmp_path):
    _seed()
    backup.backup(tmp_path / "a.zip", [A])
    with get_conn() as conn:
        delete_guild_data(conn.cursor(), A)
    assert backup.restore(tmp_path / "a.zip", dry_run=True)["dry_run"]
    assert all(not rows for rows in _snapshot(A).values())


def test_list_shows_details(pool_db, tmp_path):
    _seed()
    path = tmp_path / "a.zip"
    backup.backup(path, [A], os.environ["DB_NAME"])
    short = backup.describe(path)
    assert "Server A  id=1  3 messages," in short and "(-v for details)" in short
    full = backup.describe(path, verbose=True)
    for expected in ["messages   1 channel: #general 3", "included   #general",
                     "removed    #12 on 2026-10-01, hidden from answers; data wiped from 2026-10-31",
                     'voice      custom, 11 chars: "talk casual"', "episodes   2 conversations + 0 bursts; 2 summarized, 2 embedded",
                     "digests    1 weekly, 0 monthly", "members    2 (1 name observations)",
                     "settings   Q&A #99 · locked · sensitive off · limit 5/day",
                     "questions  1 logged",
                     "never      #99 (Q&A channel)",
                     "cursor     #general: fetched up to 2015-01-01 00:00 UTC (last fetch "]:
        assert expected in full, expected

    backup.backup(tmp_path / "b.zip", [B])                 # no settings, no channel choices
    b_text = backup.describe(tmp_path / "b.zip", verbose=True)
    assert "voice      default (no voice note for this server)" in b_text and "included   none" in b_text


def test_restore_refuses_a_bundle_missing_tables(pool_db, tmp_path):
    import zipfile
    _seed()
    path, cut = tmp_path / "a.zip", tmp_path / "cut.zip"
    backup.backup(path, [A])
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(cut, "w") as dst:
        for item in src.infolist():
            if item.filename == "tables/included_channels.copy":
                continue
            data = src.read(item)
            if item.filename == "manifest.json":
                m = json.loads(data)
                m["tables"].pop("included_channels")
                data = json.dumps(m).encode()
            dst.writestr(item, data)
    with get_conn() as conn:
        delete_guild_data(conn.cursor(), A)
    with pytest.raises(ValueError, match=r"missing tables \['included_channels'\].*back up again"):
        backup.restore(cut)
