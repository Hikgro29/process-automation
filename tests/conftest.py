"""Fixtures for the tests.

Every test that needs a database gets its own empty one on the project
PostgreSQL (port 5433). The JavaScript of n8n Code nodes and expressions runs
under Node.js; the tests that need it are skipped when Node.js is not installed.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import uuid
from decimal import Decimal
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


# The tabs of the "Players and reports" sheet as n8n reads them: rows keyed by
# the header, every cell as text. sheets/players/ holds the same rows.
PLAYER_SETTINGS = [
    {"Setting": "whale_usd_30d", "Value": "100", "Meaning": "A whale paid at least this much in 30 days, in $ before the store fee"},
    {"Setting": "control_share_pct", "Value": "10", "Meaning": "Share of the chosen players kept as the control group, in %"},
    {"Setting": "message_gap_days", "Value": "7", "Meaning": "At most one campaign message per player in this many days"},
    {"Setting": "campaign_local_hour", "Value": "10", "Meaning": "Campaigns go out at this hour of the player's local time"},
    {"Setting": "vip_manager", "Value": "Daria Ceban", "Meaning": "Gets the tasks about whales at risk and new VIPs"},
    {"Setting": "studio_head", "Value": "Mihai Rotaru", "Meaning": "Gets the daily campaign results"},
    {"Setting": "vip_contact_days", "Value": "2", "Meaning": "A reminder comes when a new VIP had no contact for this many days"},
]  # fmt: skip
CAMPAIGN_ROWS = [
    {
        "Campaign": "comeback_gift",
        "Enabled": "yes",
        "Who": "Sleeping non-payers: 14-29 days without playing. Offer: crystals",
        "Offer": "200",
        "Days": "",
        "Goal": "came back within 7 days",
        "Text ru": "Мы скучаем! Заходите в игру: вас ждут {gift} кристаллов.",
        "Text ro": "Ne e dor de tine! Intră în joc: te așteaptă {gift} de cristale.",
        "Text en": "We miss you! Come back to the game: {gift} crystals are waiting for you.",
    },
    {
        "Campaign": "favourite_pack",
        "Enabled": "yes",
        "Who": "Payers with no purchase for Days days. Offer: % off their most bought pack",
        "Offer": "30",
        "Days": "60",
        "Goal": "bought within 7 days",
        "Text ru": "Только для вас: {pack} со скидкой {discount}% до конца недели.",
        "Text ro": "Doar pentru tine: {pack} cu {discount}% reducere până la sfârșitul săptămânii.",
        "Text en": "Just for you: {pack} at {discount}% off until the end of the week.",
    },
    {
        "Campaign": "whale_at_risk",
        "Enabled": "yes",
        "Who": "Whales with a high churn risk: a task for the VIP manager, no push",
        "Offer": "",
        "Days": "",
        "Goal": "",
        "Text ru": "",
        "Text ro": "",
        "Text en": "",
    },
    {
        "Campaign": "vip_level_up",
        "Enabled": "yes",
        "Who": "Players who reached a new VIP level: the reward is in VIP levels",
        "Offer": "",
        "Days": "",
        "Goal": "",
        "Text ru": "Поздравляем! Ваш новый VIP-уровень — {level}. Награда: {reward} кристаллов.",
        "Text ro": "Felicitări! Noul tău nivel VIP: {level}. Recompensa: {reward} de cristale.",
        "Text en": "Congratulations! Your new VIP level is {level}. Your reward: {reward} crystals.",
    },
]
VIP_LEVEL_ROWS = [
    {"Level": "1", "Name": "Bronze", "From, $": "10", "Reward, crystals": "100"},
    {"Level": "2", "Name": "Silver", "From, $": "50", "Reward, crystals": "300"},
    {"Level": "3", "Name": "Gold", "From, $": "200", "Reward, crystals": "1000"},
    {"Level": "4", "Name": "Platinum", "From, $": "500", "Reward, crystals": "3000"},
]  # fmt: skip


@pytest.fixture
def player_settings():
    """The "Settings" tab; a test may change its copy."""
    return copy.deepcopy(PLAYER_SETTINGS)


@pytest.fixture
def campaign_rows():
    """The "Campaigns" tab; a test may change its copy."""
    return copy.deepcopy(CAMPAIGN_ROWS)


@pytest.fixture
def vip_level_rows():
    """The "VIP levels" tab; a test may change its copy."""
    return copy.deepcopy(VIP_LEVEL_ROWS)


@pytest.fixture
def add_player(conn):
    """Insert a player directly; columns that are not given get simple defaults.

    The one kingdom the players live in is created on first use.
    """

    def add(**columns) -> int:
        conn.execute(
            "INSERT INTO kingdoms (id, name, status, opened_at) "
            "VALUES (1, 'Kingdom 1', 'open', '2026-09-01 00:00+00') "
            "ON CONFLICT (id) DO NOTHING"
        )
        row = {
            "registered_at": "2026-09-01 10:00+00",
            "kingdom_id": 1,
            "country": "RO",
            "language": "ro",
            "timezone": "Europe/Bucharest",
            "platform": "android",
            "app_version": "2.3.0",
            "push_enabled": True,
            "source": "organic",
            "nickname": "RustyRaven",
            **columns,
        }
        names = ", ".join(row)
        values = ", ".join(f"%({name})s" for name in row)
        query = f"INSERT INTO players ({names}) VALUES ({values}) RETURNING id"
        return conn.execute(query, row).fetchone()[0]

    return add


@pytest.fixture
def add_sessions(conn):
    """Sessions of a player, 10 minutes each, that start at the given moments."""

    def add(player_id: int, *started_at) -> None:
        for moment in started_at:
            conn.execute(
                "INSERT INTO sessions (player_id, started_at, duration_s) "
                "VALUES (%s, %s, 600)",
                (player_id, moment),
            )

    return add


@pytest.fixture
def add_payment(conn):
    """A payment of a player; the store keeps 15%. Returns its id."""

    def add(
        player_id: int,
        paid_at,
        amount: str = "9.99",
        pack: str = "crystals_medium",
        status: str = "success",
    ) -> int:
        gross = Decimal(amount)
        net = (gross * Decimal("0.85")).quantize(Decimal("0.01"))
        delivered_at = None if status == "failed" else paid_at
        return conn.execute(
            "INSERT INTO payments (player_id, paid_at, pack, amount_gross, amount_net, "
            "store, transaction_id, status, delivered_at) "
            "VALUES (%s, %s, %s, %s, %s, 'google_play', %s, %s, %s) RETURNING id",
            (
                player_id,
                paid_at,
                pack,
                gross,
                net,
                f"GPA.test-{uuid.uuid4().hex}",
                status,
                delivered_at,
            ),
        ).fetchone()[0]

    return add


@pytest.fixture
def add_segment(conn):
    """A row of player_segments, as the nightly recalculation writes it."""

    def add(
        player_id: int,
        segment_date,
        stage: str = "active",
        value_tier: str = "non_payer",
        churn_risk: str | None = "low",
        **scores,
    ) -> None:
        row = {
            "player_id": player_id,
            "segment_date": segment_date,
            "stage": stage,
            "value_tier": value_tier,
            "churn_risk": churn_risk,
            **scores,
        }
        names = ", ".join(row)
        values = ", ".join(f"%({name})s" for name in row)
        conn.execute(f"INSERT INTO player_segments ({names}) VALUES ({values})", row)

    return add
