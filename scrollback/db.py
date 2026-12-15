"""Database connection pool.

All application code obtains connections via the `get_conn()` context manager.
The pool is initialised once at bot startup (call `init_pool()`).
For standalone scripts (migrate, one-off ingests) use `direct_conn()` instead.
"""
from contextlib import contextmanager
import psycopg2
from psycopg2 import pool as pg_pool
from .config import db_dsn

_pool: pg_pool.ThreadedConnectionPool | None = None
_dbname: str | None = None


def init_pool(minconn: int = 2, maxconn: int = 10, dbname: str | None = None) -> None:
    global _pool, _dbname
    _pool = pg_pool.ThreadedConnectionPool(minconn, maxconn, dsn=db_dsn(dbname))
    _dbname = dbname


def pool_dbname() -> str | None:
    """The database the pool was opened on (None = DB_NAME)."""
    return _dbname


@contextmanager
def get_conn():
    """Yield a pooled connection; commit on exit, rollback on exception."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup")
    conn = _pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _pool.putconn(conn)


def direct_conn(dbname: str | None = None):
    """Return a plain (non-pooled) connection. Caller is responsible for closing."""
    return psycopg2.connect(dsn=db_dsn(dbname))
