#!/usr/bin/env python3
"""Apply infra/schema.sql to the configured database.

Usage:
    python infra/migrate.py                         # uses DB_NAME from .env
    python infra/migrate.py --db other_name         # override DB name only

Safe to re-run: all DDL uses IF NOT EXISTS.
The host/port/user/password always come from .env (or environment).
"""
import sys
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import psycopg2

from scrollback.config import DB_HOST, DB_NAME, DB_PORT, db_dsn

SCHEMA = Path(__file__).parent / "schema.sql"


def main():
    parser = argparse.ArgumentParser(description="Apply the scrollback schema.")
    parser.add_argument("--db", default=None, help="Override DB_NAME from .env")
    args = parser.parse_args()

    dbname = args.db or DB_NAME
    print(f"Applying schema to {DB_HOST}:{DB_PORT}/{dbname}")
    conn = psycopg2.connect(db_dsn(dbname))
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(SCHEMA.read_text())
    cur.close()
    conn.close()

    print("Schema applied successfully.")


if __name__ == "__main__":
    main()
