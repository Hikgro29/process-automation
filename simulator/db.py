"""Connection to the game database and schema management."""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "db" / "schema.sql"
load_dotenv(ROOT / ".env")

# Order matters: referenced tables first.
GAME_TABLES = [
    "kingdoms", "players", "sessions", "payments", "ad_views", "game_events",
    "player_segments", "vip_history", "player_messages", "partner_inbox",
    "store_reviews", "automation_log",
]


def database_url() -> str:
    return os.environ.get("GAME_DATABASE_URL", "postgresql://game:game@localhost:5433/game")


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
