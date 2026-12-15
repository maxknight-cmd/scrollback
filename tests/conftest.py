"""Pytest fixtures for database-dependent tests.

Uses the Docker Postgres on port 5433 with a separate `<DB_NAME>_test`
database so tests never touch the real data.

The schema is applied fresh at the start of each test session.
Individual tests that write data should use the `db_conn` fixture which
wraps each test in a transaction that is rolled back on teardown.
"""
import os
import pytest
import psycopg2
from pathlib import Path

from dotenv import load_dotenv

# Connection settings from .env, but always the test DB (set before any
# scrollback import)
load_dotenv(Path(__file__).parent.parent / ".env")
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5433")
os.environ.setdefault("DB_USER", "scrollback")
MAIN_DB = os.environ.get("DB_NAME") or "scrollback"
TEST_DB = f"{MAIN_DB}_test"
os.environ["DB_NAME"] = TEST_DB

SCHEMA = Path(__file__).parent.parent / "infra" / "schema.sql"


def _admin_conn():
    """Connect to the default postgres DB as the service user to create the test DB."""
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=MAIN_DB,              # use the main DB to admin
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )


@pytest.fixture(scope="session", autouse=True)
def test_database():
    """Create the test database and apply schema once per test session."""
    conn = _admin_conn()
    conn.autocommit = True
    cur = conn.cursor()

    cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB}")
    cur.execute(f"CREATE DATABASE {TEST_DB}")
    cur.close()
    conn.close()

    # Apply schema to the test DB
    test_conn = psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=TEST_DB,
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )
    test_conn.autocommit = True
    cur = test_conn.cursor()
    cur.execute(SCHEMA.read_text())
    cur.close()
    test_conn.close()

    yield

    # Teardown: terminate any open connections then drop the test database
    conn = _admin_conn()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = %s AND pid <> pg_backend_pid()",
        (TEST_DB,),
    )
    cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB}")
    cur.close()
    conn.close()


@pytest.fixture
def db_conn(test_database):
    """Yield a DB connection wrapped in a savepoint; rolls back after each test."""
    conn = psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=TEST_DB,
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )
    conn.autocommit = False
    cur = conn.cursor()
    cur.execute("BEGIN")
    cur.execute("SAVEPOINT test_start")
    try:
        yield conn
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT test_start")
        cur.close()
        conn.close()


@pytest.fixture
def pool_db(test_database):
    """Initialise the app's connection pool on the test DB for code that uses
    get_conn().  Pooled writes commit, so tables are truncated afterwards."""
    from scrollback import db

    db.init_pool(minconn=1, maxconn=4, dbname=TEST_DB)
    try:
        yield
    finally:
        with db.get_conn() as conn:
            conn.cursor().execute(
                "TRUNCATE identity_names, digests, episode_embeddings, derivation_cache, episodes, messages, identities, "
                "guild_config, blocked_channels, ingest_cursors, qa_usage, guilds, channels, channel_profiles, "
                "included_channels CASCADE"
            )
        db._pool.closeall()
        db._pool = None


@pytest.fixture(autouse=True)
def owner_log_off(tmp_path, monkeypatch):
    """Tests never post to (or read) the real owner log settings: a fresh,
    empty .env per test and no bot client."""
    from scrollback import config, ownerlog
    env = tmp_path / ".env"
    env.write_text("")
    monkeypatch.setattr(config, "ENV_PATH", str(env))
    ownerlog.clear()
    ownerlog.attach(None)
    yield env
    ownerlog.clear()
    ownerlog.attach(None)
