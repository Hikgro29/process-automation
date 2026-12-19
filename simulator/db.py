"""Connection to the game database, schema management and writing the history."""

from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "db" / "schema.sql"
load_dotenv(ROOT / ".env")

# Order matters: referenced tables first.
GAME_TABLES = [
    "kingdoms",
    "players",
    "sessions",
    "payments",
    "ad_views",
    "game_events",
    "player_segments",
    "vip_history",
    "player_messages",
    "partner_inbox",
    "store_reviews",
    "automation_log",
]
# Tables filled by the history; their id counters must continue after it.
HISTORY_IDENTITY_TABLES = ["players", "sessions", "payments", "ad_views", "game_events"]


def database_url() -> str:
    return os.environ.get(
        "GAME_DATABASE_URL", "postgresql://game:game@localhost:5433/game"
    )


def connect(url: str | None = None) -> psycopg.Connection:
    """Open a connection that works in UTC, whatever the server settings are."""
    conn = psycopg.connect(url or database_url())
    conn.execute("SET TIME ZONE 'UTC'")
    conn.commit()
    return conn


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()


def reset_game_tables(conn: psycopg.Connection) -> None:
    conn.execute(f"TRUNCATE {', '.join(GAME_TABLES)} RESTART IDENTITY CASCADE")
    conn.commit()


def _copy(conn: psycopg.Connection, table: str, columns: list[str], rows) -> None:
    sql = f"COPY {table} ({', '.join(columns)}) FROM STDIN"
    with conn.cursor() as cur, cur.copy(sql) as copy:
        for row in rows:
            copy.write_row(row)


def write_history(conn: psycopg.Connection, history) -> None:
    """Write a generated History with COPY (fast even for hundreds of thousands of rows)."""
    _copy(
        conn,
        "kingdoms",
        ["id", "name", "capacity", "status", "opened_at"],
        ((k.id, k.name, k.capacity, k.status, k.opened_at) for k in history.kingdoms),
    )
    _copy(
        conn,
        "players",
        [
            "id",
            "registered_at",
            "kingdom_id",
            "country",
            "language",
            "timezone",
            "platform",
            "app_version",
            "push_enabled",
            "source",
            "ad_campaign",
            "partner_code",
            "nickname",
        ],
        (
            (
                p.id,
                p.registered_at,
                p.kingdom_id,
                p.country,
                p.language,
                p.timezone,
                p.platform,
                p.app_version,
                p.push_enabled,
                p.source,
                p.ad_campaign,
                p.partner_code,
                p.nickname,
            )
            for p in history.players
        ),
    )
    _copy(
        conn,
        "sessions",
        ["player_id", "started_at", "duration_s"],
        ((s.player_id, s.started_at, s.duration_s) for s in history.sessions),
    )
    _copy(
        conn,
        "payments",
        [
            "player_id",
            "paid_at",
            "pack",
            "amount_gross",
            "amount_net",
            "store",
            "transaction_id",
            "status",
            "delivered_at",
        ],
        (
            (
                p.player_id,
                p.paid_at,
                p.pack,
                p.amount_gross,
                p.amount_net,
                p.store,
                p.transaction_id,
                p.status,
                p.delivered_at,
            )
            for p in history.payments
        ),
    )
    _copy(
        conn,
        "ad_views",
        ["player_id", "viewed_at", "revenue"],
        ((a.player_id, a.viewed_at, a.revenue) for a in history.ad_views),
    )
    _copy(
        conn,
        "game_events",
        ["player_id", "happened_at", "event_type", "properties"],
        (
            (e.player_id, e.happened_at, e.event_type, json.dumps(e.properties))
            for e in history.events
        ),
    )
    for table in HISTORY_IDENTITY_TABLES:
        conn.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"(SELECT coalesce(max(id), 1) FROM {table}))"
        )
    conn.commit()
