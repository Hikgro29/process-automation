from datetime import date

import pytest

from simulator.backfill import main, run
from simulator.db import write_history
from simulator.model import History

SMALL = dict(
    end_date=date(2026, 12, 18), days=20, target_players=600, seed=1, capacity=250
)


def count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_backfill_writes_the_whole_history(conn):
    history = run(conn, **SMALL)
    assert count(conn, "players") == len(history.players)
    # the players who answered a campaign played and paid more: players_history
    assert count(conn, "sessions") >= len(history.sessions)
    assert count(conn, "payments") >= len(history.payments)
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


def test_reset_keeps_module_data(conn):
    run(conn, **SMALL)
    conn.execute(
        "INSERT INTO partner_inbox (channel, external_id, raw_text) "
        "VALUES ('discord', 'discord-1', 'Hi! I stream on Twitch')"
    )
    conn.execute(
        "INSERT INTO partners (nickname, first_application_at, last_application_at) "
        "VALUES ('IronWolf', now(), now())"
    )
    conn.execute(
        "INSERT INTO automation_log (workflow, action, result) "
        "VALUES ('Partners · Dispatch', 'claim', 'ok')"
    )
    conn.commit()
    run(conn, **SMALL, reset=True)
    for table in ("partner_inbox", "partners", "automation_log"):
        assert count(conn, table) == 1


def test_reset_rebuilds_the_players_tables(conn):
    run(conn, **SMALL)
    player_id = conn.execute("SELECT min(id) FROM players").fetchone()[0]
    conn.execute(
        "INSERT INTO vip_players (player_id, manager, assigned_at) "
        "VALUES (%s, 'Old Manager', now())",
        (player_id,),
    )
    conn.execute(
        "INSERT INTO campaign_results (campaign, week_start, goal, sent, control, "
        "sent_reached, control_reached, evaluated_at) "
        "VALUES ('old_campaign', '2026-12-07', 'came_back', 10, 1, 1, 0, now())"
    )
    conn.commit()
    run(conn, **SMALL, reset=True)
    old_rows = conn.execute(
        "SELECT (SELECT count(*) FROM vip_players WHERE manager = 'Old Manager') "
        "+ (SELECT count(*) FROM campaign_results WHERE campaign = 'old_campaign')"
    ).fetchone()[0]
    assert old_rows == 0


def test_failed_generation_keeps_the_old_history(conn, monkeypatch):
    history = run(conn, **SMALL)

    def broken_generator(**kwargs):
        raise RuntimeError("generation failed")

    monkeypatch.setattr("simulator.backfill.generate_history", broken_generator)
    with pytest.raises(RuntimeError, match="generation failed"):
        run(conn, **SMALL, reset=True)
    assert count(conn, "players") == len(history.players)


def test_failed_write_keeps_the_old_history(conn, monkeypatch):
    history = run(conn, **SMALL)

    def broken_writer(conn, history):
        raise RuntimeError("write failed")

    monkeypatch.setattr("simulator.backfill.write_history", broken_writer)
    with pytest.raises(RuntimeError, match="write failed"):
        run(conn, **SMALL, reset=True)
    assert count(conn, "players") == len(history.players)


def test_empty_history_table_starts_from_id_1(conn):
    day = date(2026, 12, 18)
    with conn.transaction():
        write_history(conn, History(day, day, [], [], [], [], [], []))
    conn.execute(
        "INSERT INTO kingdoms (id, name, capacity, status) VALUES (1, 'Kingdom 1', 5000, 'open')"
    )
    new_id = conn.execute(
        "INSERT INTO players (registered_at, kingdom_id, country, language, timezone, platform, "
        "app_version, push_enabled, source, nickname) "
        "VALUES (now(), 1, 'MD', 'ru', 'Europe/Chisinau', 'android', '2.3.0', true, 'organic', 'NewGear1') "
        "RETURNING id"
    ).fetchone()[0]
    assert new_id == 1


@pytest.mark.parametrize("option", ["--days", "--players", "--capacity"])
def test_command_rejects_values_below_one(option, capsys, monkeypatch):
    # Nothing must reach a real database if the check is missing: this port is closed.
    monkeypatch.setenv("GAME_DATABASE_URL", "postgresql://nobody@127.0.0.1:9/nowhere")
    with pytest.raises(SystemExit) as stopped:
        main([option, "0"])
    assert stopped.value.code == 2
    assert (
        f"argument {option}: must be a whole number of 1 or more"
        in capsys.readouterr().err
    )
