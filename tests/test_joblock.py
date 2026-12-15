"""One indexing job per server across processes, and enrichment that saves as it goes."""
import asyncio

import pytest

from scrollback import config
from scrollback.bot import autosync, slash
from scrollback.db import get_conn
from scrollback.ingest import embedder
from scrollback.ingest.joblock import BUSY_TEXT, JobLock, ServerBusy, is_busy
from scrollback.query import usage
from tests.test_slash import _guild

G = 7


def test_a_second_job_on_the_same_server_is_refused(pool_db):
    with JobLock(G):
        assert is_busy(G) and not is_busy(G + 1)
        with pytest.raises(ServerBusy):
            with JobLock(G):
                pass
        with JobLock(G + 1):                                   # other servers aren't affected
            pass
        assert usage.reserve(G, 1)[0]                          # nor is the daily-limit lock
    assert not is_busy(G)                                      # released when the job ends


def test_admin_jobs_and_the_daily_sync_see_a_busy_server(pool_db, monkeypatch):
    with get_conn() as conn:
        conn.cursor().execute("INSERT INTO guild_config (guild_id, qa_channel_id, autosync, autosync_hour) "
                              "VALUES (%s, 70, TRUE, 3)", (G,))
    from scrollback.guild_data import include_channel
    from tests.test_slash import GEN
    with get_conn() as conn:
        include_channel(conn.cursor(), G, GEN)
    with JobLock(G):                                           # e.g. the console is syncing
        result = asyncio.run(slash.run_autosync(_guild()))
    assert result == BUSY_TEXT
    st = autosync.settings(G)
    assert st["last"] == BUSY_TEXT and st["last_at"] is None   # not counted as run: retried


def _episodes(n):
    with get_conn() as conn:
        cur = conn.cursor()
        for k in range(1, n + 1):
            cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                        "VALUES (%s, %s, 1, 1, 'x', now())", (k, G))
            cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, "
                        "started_at, ended_at, message_count, participant_ids, transcript, search_tsv) VALUES "
                        "(%s, %s, 1, %s, %s, now(), now(), 1, '{1}', %s, to_tsvector('x'))",
                        (k, G, k, k, f"conversation {k} " + "words " * 200))


def test_summaries_are_saved_as_they_go_so_a_crash_loses_one_chunk(pool_db, monkeypatch):
    _episodes(5)
    monkeypatch.setattr(embedder, "SAVE_EVERY", 2)
    monkeypatch.setattr(embedder, "LLM_CONCURRENCY", 1)
    calls = []

    def summarize(text):
        calls.append(text)
        if len(calls) == 5:
            raise SystemExit("process killed")                 # not an ordinary error: the run dies
        return f"summary of {text[:14]}"

    monkeypatch.setattr(embedder, "_summarize", summarize)
    with pytest.raises(SystemExit):
        embedder.summarize_pending(G)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM episodes WHERE summary IS NOT NULL")
        assert cur.fetchone()[0] == 4                          # the two finished chunks were kept
    calls.clear()
    monkeypatch.setattr(embedder, "_summarize", lambda t: calls.append(t) or "late summary")
    assert embedder.summarize_pending(G) == 1 and len(calls) == 1   # only the unfinished one is redone


def test_console_sync_needs_a_token_and_respects_the_lock(pool_db, monkeypatch, capsys):
    from scrollback import cli
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "")
    cli._sync_cmd(G)
    assert "/sync needs DISCORD_BOT_TOKEN" in capsys.readouterr().out
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "x")
    cli._sync_cmd(G)
    assert "No channels are included" in capsys.readouterr().out
    from scrollback.guild_data import include_channel
    with get_conn() as conn:
        include_channel(conn.cursor(), G, 71)
    with JobLock(G):
        cli._sync_cmd(G)
    assert BUSY_TEXT in capsys.readouterr().out
