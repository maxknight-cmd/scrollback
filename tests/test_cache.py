"""The per-server derivation cache: lookups mark rows used, expiry, stats, console /cache."""
from scrollback import cli, config
from scrollback.db import get_conn
from scrollback.ingest import cache

A, B = 1, 2


def _seed(cur):
    cur.execute("INSERT INTO guilds VALUES (%s, 'Server A', now())", (A,))
    cache.put(cur, A, "haiku", [("k1", "summary one"), ("k2", "summary two")])
    cache.put(cur, A, "haiku:topics", [("w1", "[0, 12]")])
    cache.put(cur, B, "haiku", [("k1", "B's own summary")])
    cur.execute("UPDATE derivation_cache SET last_used_at = now() - interval '100 days', "
                "created_at = now() - interval '100 days'")


def test_lookups_are_per_server_and_mark_rows_used(pool_db):
    with get_conn() as conn:
        cur = conn.cursor()
        _seed(cur)
        assert cache.get(cur, A, "haiku", ["k1", "nope"]) == {"k1": "summary one"}
        assert cache.get(cur, B, "haiku", ["k1", "k2"]) == {"k1": "B's own summary"}
        cache.put(cur, A, "haiku", [("k1", "would overwrite")])                  # first result stays
        assert cache.get(cur, A, "haiku", ["k1"]) == {"k1": "summary one"}
        cur.execute("SELECT guild_id, input_hash FROM derivation_cache "
                    "WHERE last_used_at > now() - interval '1 minute' ORDER BY 1, 2")
        assert cur.fetchall() == [(A, "k1"), (B, "k1")]


def test_expiry_is_off_by_default_and_deletes_only_unused_rows(pool_db, monkeypatch):
    monkeypatch.setattr(config, "CACHE_EXPIRE_DAYS", 0)
    with get_conn() as conn:
        cur = conn.cursor()
        _seed(cur)
        cache.get(cur, A, "haiku", ["k1"])                                        # used just now
        assert cache.expire(cur) == 0                                             # never, by default
        monkeypatch.setattr(config, "CACHE_EXPIRE_DAYS", 90)
        assert cache.expire(cur) == 3                                             # k2, w1 and B's k1
        cur.execute("SELECT guild_id, input_hash FROM derivation_cache")
        assert cur.fetchall() == [(A, "k1")]


def test_stats_and_console(pool_db, monkeypatch, capsys):
    monkeypatch.setattr(config, "CACHE_EXPIRE_DAYS", 0)
    with get_conn() as conn:
        cur = conn.cursor()
        _seed(cur)
        st = cache.stats(cur)
    by = {(r["name"], r["kind"]): r for r in st["rows"]}
    assert by[("Server A", "summaries")]["rows"] == 2 and by[("Server A", "topic windows")]["rows"] == 1
    assert by[("2", "summaries")]["unused_90"] == 1 and by[("2", "summaries")]["unused_365"] == 0
    assert st["disk_bytes"] > 0 and st["expire_days"] == 0

    cli._cache_cmd("")
    out = capsys.readouterr().out
    assert "Derivation cache: 4 rows" in out and "never expires (CACHE_EXPIRE_DAYS=0)" in out
    assert "Server A                 summaries             2 rows" in out
    cli._cache_cmd("expire")
    assert "Nothing to do: CACHE_EXPIRE_DAYS is 0" in capsys.readouterr().out
    cli._cache_cmd("expire 90")
    assert "Deleted 4 rows unused for 90 days." in capsys.readouterr().out
