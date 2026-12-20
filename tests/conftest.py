"""Fixtures for the tests.

Every test that needs a database gets its own empty one on the project
PostgreSQL (port 5433). The JavaScript of n8n Code nodes and expressions runs
under Node.js; the tests that need it are skipped when Node.js is not installed.
"""

import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from simulator.db import apply_schema, connect

ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://game:game@localhost:5433/postgres"
)
NODE_RUNNER = Path(__file__).parent / "js" / "run_code_node.js"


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


@pytest.fixture
def run_js():
    """Run JavaScript the way n8n runs a Code node: tests/js/run_code_node.js.

    The function takes the code, the json of each input item, the json of the
    earlier nodes by name and the execution id, and returns what the code
    returns. A test that asks for it is skipped when Node.js is not installed.
    """
    if shutil.which("node") is None:
        pytest.skip("Node.js is not installed")

    def run(code: str, items=(), nodes=None, execution_id: str = "1"):
        payload = {
            "code": code,
            "input": list(items),
            "nodes": nodes or {},
            "execution": {"id": execution_id},
        }
        result = subprocess.run(
            ["node", str(NODE_RUNNER)],
            input=json.dumps(payload),
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    return run


@pytest.fixture
def run_code(run_js):
    """The json of the one item an n8n Code node returns, its code as it ships.

    n8n takes a single item or a list of items; both come back as one json.
    """

    def run(node: dict, items=(), nodes=None, execution_id: str = "1") -> dict:
        out = run_js(node["parameters"]["jsCode"], items, nodes, execution_id)
        found = out if isinstance(out, list) else [out]
        assert len(found) == 1 and list(found[0]) == ["json"], found
        return found[0]["json"]

    return run


@pytest.fixture
def query_parameters(run_js):
    """The Query Parameters an n8n Postgres node sends: its expression "={{ ... }}"."""

    def evaluate(node: dict, items=(), nodes=None) -> list:
        expression = node["parameters"]["options"]["queryReplacement"]
        assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
        return run_js(f"return ({expression[4:-3]});", items, nodes)

    return evaluate
