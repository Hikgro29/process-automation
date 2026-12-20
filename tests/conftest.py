"""Every test gets its own empty database on the project PostgreSQL (port 5433)."""

import os
import re
import uuid

import psycopg
import pytest
from psycopg.rows import dict_row

from simulator.db import apply_schema, connect

ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://game:game@localhost:5433/postgres"
)


@pytest.fixture
def db_url():
    name = f"test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def conn(db_url):
    connection = connect(db_url)
    try:
        apply_schema(connection)
        yield connection
    finally:
        connection.rollback()
        connection.close()


@pytest.fixture
def add_partner(conn):
    """Insert a partner directly; columns that are not given get simple defaults."""

    def add(**columns) -> int:
        row = {
            "nickname": "IronWolf",
            "first_application_at": "2026-12-18 08:00+00",
            "last_application_at": "2026-12-18 08:00+00",
            **columns,
        }
        names = ", ".join(row)
        values = ", ".join(f"%({name})s" for name in row)
        query = f"INSERT INTO partners ({names}) VALUES ({values}) RETURNING id"
        return conn.execute(query, row).fetchone()[0]

    return add


@pytest.fixture
def run_node(conn):
    """Run the query of an n8n Postgres node as it stands in its workflow file.

    $1, $2, ... are the node's Query Parameters, given after the node.
    """

    def run(node: dict, *params) -> list[dict]:
        query = re.sub(r"\$(\d+)", r"%(p\1)s", node["parameters"]["query"])
        cursor = conn.cursor(row_factory=dict_row)
        cursor.execute(query, {f"p{i}": value for i, value in enumerate(params, 1)})
        return cursor.fetchall() if cursor.description else []

    return run
