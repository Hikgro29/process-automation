from datetime import date

import pytest

from simulator.backfill import run

SMALL = dict(
    end_date=date(2026, 12, 18), days=20, target_players=600, seed=1, capacity=250
)


def count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_backfill_writes_the_whole_history(conn):
    history = run(conn, **SMALL)
    assert count(conn, "players") == len(history.players)
    assert count(conn, "sessions") == len(history.sessions)
    assert count(conn, "payments") == len(history.payments)
    assert count(conn, "ad_views") == len(history.ad_views)
    assert count(conn, "game_events") == len(history.events)
    statuses = [
        row[0]
        for row in conn.execute("SELECT status FROM kingdoms ORDER BY id").fetchall()
    ]
    assert statuses == ["full"] * (len(statuses) - 1) + ["open"]


def test_new_rows_get_ids_after_backfill(conn):
    history = run(conn, **SMALL)
    new_id = conn.execute(
        "INSERT INTO players (registered_at, kingdom_id, country, language, timezone, platform, "
        "app_version, push_enabled, source, nickname) "
        "VALUES (now(), 1, 'MD', 'ru', 'Europe/Chisinau', 'android', '2.3.0', true, 'organic', 'NewGear1') "
        "RETURNING id"
    ).fetchone()[0]
    assert new_id == len(history.players) + 1


def test_backfill_refuses_to_overwrite_without_reset(conn):
    run(conn, **SMALL)
    with pytest.raises(RuntimeError, match="--reset"):
        run(conn, **SMALL)


def test_backfill_with_reset_replaces_history(conn):
    run(conn, **SMALL)
    history = run(conn, **SMALL, reset=True)
    assert count(conn, "players") == len(history.players)
