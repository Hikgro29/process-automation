"""Every test gets its own empty database on the project PostgreSQL (port 5433)."""

import os
import uuid

import psycopg
import pytest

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
