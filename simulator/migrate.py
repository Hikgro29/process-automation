"""Bring the database up to date: stage 1 schema, migrations, SQL functions.

Usage: python -m simulator.migrate
"""

from __future__ import annotations

from simulator.db import apply_schema, connect


def main() -> None:
    with connect() as conn:
        applied = apply_schema(conn)
    if applied:
        print("Applied migrations: " + ", ".join(applied))
    else:
        print("Database is up to date")


if __name__ == "__main__":
    main()
