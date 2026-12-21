import psycopg
import pytest

from simulator.db import apply_schema

EXPECTED_TABLES = {
    "kingdoms",
    "players",
    "sessions",
    "payments",
    "ad_views",
    "game_events",
    "player_segments",
    "vip_history",
    "player_messages",
    "vip_players",
    "campaign_results",
    "partner_inbox",
    "store_reviews",
    "automation_log",
    "partners",
    "app_settings",
    "schema_migrations",
}


def add_player(conn) -> int:
    conn.execute(
        "INSERT INTO kingdoms (id, name, capacity, status, opened_at) "
        "VALUES (1, 'Kingdom 1', 5000, 'open', now())"
    )
    return conn.execute(
        "INSERT INTO players (registered_at, kingdom_id, country, language, timezone, platform, "
        "app_version, push_enabled, source, nickname) "
        "VALUES (now(), 1, 'MD', 'ru', 'Europe/Chisinau', 'android', '2.3.0', true, 'organic', 'IronGear1') "
        "RETURNING id"
    ).fetchone()[0]


def test_schema_creates_all_tables(conn):
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()
    assert {row[0] for row in rows} == EXPECTED_TABLES


def test_schema_can_be_applied_twice(conn):
    player_id = add_player(conn)
    apply_schema(conn)
    rows = conn.execute("SELECT id FROM players").fetchall()
    assert rows == [(player_id,)]


def test_payment_status_is_checked(conn):
    player_id = add_player(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO payments (player_id, paid_at, pack, amount_gross, amount_net, store, "
            "transaction_id, status) "
            "VALUES (%s, now(), 'crystals_small', 4.99, 4.24, 'google_play', 'GPA.1', 'lost')",
            (player_id,),
        )


def test_campaign_message_is_sent_once_per_cycle(conn):
    player_id = add_player(conn)
    insert = (
        "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, body, is_control) "
        "VALUES (%s, 'comeback_gift', '2026-12-01', 'push', 'ru', 'text', false)"
    )
    conn.execute(insert, (player_id,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (player_id,))
