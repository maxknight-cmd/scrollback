"""One indexing job per server at a time, across processes.

Syncs, rebuilds and wipes can start from the bot (an admin's /sb
command, the daily sync), the operator's console, or the ingest scripts.
Each holds a Postgres advisory lock for its server on a connection of its
own, so two can never re-cut or delete the same server's data at once.  A
second job is refused straight away (not queued), so whoever started it is
told.  The lock goes with its connection: if the process dies, it's released.

    with JobLock(guild_id):          # raises ServerBusy if another job holds it
        ...
"""
from __future__ import annotations

from ..db import direct_conn, pool_dbname

_NAMESPACE = 7301                    # two-key advisory locks: separate from usage.reserve's per-server lock

BUSY_TEXT = ("⏳ Another sync, rebuild or wipe is already running for this server (from the bot, "
             "the operator's console or a script). Try again when it's done.")


class ServerBusy(Exception):
    pass


class JobLock:
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self.conn = None

    def acquire(self) -> bool:
        conn = direct_conn(pool_dbname())
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s))", (_NAMESPACE, str(self.guild_id)))
            got = cur.fetchone()[0]
        if got:
            self.conn = conn
        else:
            conn.close()
        return got

    def release(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()        # closing the session releases its advisory locks
            finally:
                self.conn = None

    def __enter__(self) -> JobLock:
        if not self.acquire():
            raise ServerBusy(BUSY_TEXT)
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def is_busy(guild_id: int) -> bool:
    lock = JobLock(guild_id)
    if lock.acquire():
        lock.release()
        return False
    return True
