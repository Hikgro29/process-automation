"""make backfill rebuilds the Players data: VIP levels, segments, campaigns, effect."""

import csv
import os
import random
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.types.json import Jsonb

from simulator import config as cfg
from simulator.backfill import main, run
from simulator.db import HISTORY_TABLES, connect
from simulator.players_history import (
    SHEETS_DIR,
    Message,
    format_summary,
    load_tab,
    respond,
    summarize,
)

ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://game:game@localhost:5433/postgres"
)
UTC = timezone.utc
STUDIO = ZoneInfo("Europe/Chisinau")
# 90 days, so that payers whose last purchase was 60 days ago exist
SMALL = dict(
    end_date=date(2026, 12, 18), days=90, target_players=1000, seed=2, capacity=500
)
END = datetime(2026, 12, 19, tzinfo=UTC)  # the moment SMALL ends
DAYS = [date(2026, 11, 19) + timedelta(days=n) for n in range(30)]  # replayed
GOAL_CAMPAIGNS = ("comeback_gift", "favourite_pack")
WEEK = timedelta(days=7)


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def rows(conn, query: str, *params) -> list[tuple]:
    return conn.execute(query, params).fetchall()


@pytest.fixture(scope="module")
def rebuilt():
    """SMALL and its Players data, built once for the tests that only read them."""
    name = f"test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    conn = connect(ADMIN_URL.rsplit("/", 1)[0] + f"/{name}")
    try:
        yield SimpleNamespace(conn=conn, history=run(conn, **SMALL))
    finally:
        conn.close()
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def goal_messages(conn) -> dict[int, list[tuple]]:
    """The messages with a goal, by player: (created_at, campaign, is_control)."""
    found = defaultdict(list)
    query = (
        "SELECT player_id, created_at, campaign, is_control FROM player_messages "
        "WHERE campaign IN ('comeback_gift', 'favourite_pack') ORDER BY created_at"
    )
    for player, *message in rows(conn, query):
        found[player].append(tuple(message))
    return found


def added_rows(conn, history) -> tuple[list[tuple], list[tuple]]:
    """The sessions and payments in the database that the history did not have."""
    sessions = Counter(
        rows(conn, "SELECT player_id, started_at, duration_s FROM sessions")
    )
    generated = Counter(
        (s.player_id, s.started_at, s.duration_s) for s in history.sessions
    )
    assert not generated - sessions  # the history itself is all there, unchanged
    columns = (
        "player_id, paid_at, pack, amount_gross, amount_net, store, transaction_id, "
        "status, delivered_at"
    )
    payments = Counter(rows(conn, f"SELECT {columns} FROM payments"))
    paid = Counter(
        (p.player_id, p.paid_at, p.pack, p.amount_gross, p.amount_net, p.store,
         p.transaction_id, p.status, p.delivered_at)
        for p in history.payments
    )  # fmt: skip
    assert not paid - payments
    return (
        sorted((sessions - generated).elements()),
        sorted((payments - paid).elements()),
    )


def next_midnight(moment: datetime) -> datetime:
    """The start of the UTC day after the moment's."""
    return datetime.combine(moment.date() + timedelta(days=1), time(0), UTC)


def test_the_templates_hold_the_tabs_the_tests_use(
    player_settings, campaign_rows, vip_level_rows
):
    for name, tab in [
        ("settings", player_settings),
        ("campaigns", campaign_rows),
        ("vip_levels", vip_level_rows),
    ]:
        template = load_tab(name)
        assert template == tab
        assert [list(row) for row in template] == [list(row) for row in tab]


def test_the_empty_templates_have_the_columns_n8n_writes(conn, add_player):
    player = add_player(nickname="GoldenCog7")
    conn.execute(
        "INSERT INTO vip_players (player_id, manager, assigned_at) "
        "VALUES (%s, 'Daria Ceban', %s)",
        (player, END),
    )
    conn.execute(
        "INSERT INTO campaign_results (campaign, week_start, goal, sent, control, "
        "sent_reached, control_reached, evaluated_at) "
        "VALUES ('comeback_gift', '2026-11-30', 'came_back', 600, 70, 72, 4, %s)",
        (END,),
    )
    for name, function in [
        ("vip_players", "vip_players_rows"),
        ("campaign_results", "campaign_results_rows"),
    ]:
        [(row,)] = rows(conn, f"SELECT * FROM {function}()")
        with open(SHEETS_DIR / f"{name}.csv", encoding="utf-8", newline="") as file:
            assert list(csv.reader(file)) == [list(row)]  # the header only


def test_vip_levels_come_from_the_payments_without_messages(rebuilt, vip_level_rows):
    conn = rebuilt.conn
    levels = rows(conn, "SELECT DISTINCT vip_level FROM players ORDER BY 1")
    assert levels == [(0,), (1,), (2,), (3,), (4,)]
    wrong = (
        "SELECT p.id FROM players AS p WHERE p.vip_level <> vip_level_for("
        "(SELECT coalesce(sum(amount_gross), 0) FROM payments "
        " WHERE player_id = p.id AND status = 'success'), %s)"
    )
    assert rows(conn, wrong, Jsonb(vip_level_rows)) == []
    # the last change in vip_history is the level; no congratulation went out
    last_change = (
        "SELECT p.id FROM players AS p WHERE p.vip_level > 0 AND p.vip_level <> "
        "(SELECT new_level FROM vip_history WHERE player_id = p.id "
        " ORDER BY changed_at DESC, id DESC LIMIT 1)"
    )
    assert rows(conn, last_change) == []
    congratulations = (
        "SELECT count(*) FROM player_messages WHERE campaign = 'vip_level_up'"
    )
    assert one(conn, congratulations) == 0
    platinum = {p for (p,) in rows(conn, "SELECT id FROM players WHERE vip_level = 4")}
    listed = {p for (p,) in rows(conn, "SELECT player_id FROM vip_players")}
    assert platinum <= listed


def test_every_replayed_night_segments_every_registered_player(rebuilt):
    conn = rebuilt.conn
    counts = dict(
        rows(conn, "SELECT segment_date, count(*) FROM player_segments GROUP BY 1")
    )
    assert sorted(counts) == DAYS
    for day in DAYS:
        night = datetime.combine(day, time(3), STUDIO)  # the Night runs at 03:00
        registered = "SELECT count(*) FROM players WHERE registered_at <= %s"
        assert counts[day] == one(conn, registered, night)


def test_the_campaigns_of_the_history_keep_their_limits(rebuilt):
    conn = rebuilt.conn
    messages = rows(
        conn,
        "SELECT m.id, m.player_id, m.campaign, m.cycle_key, m.channel, m.created_at, "
        "p.timezone FROM player_messages AS m JOIN players AS p ON p.id = m.player_id",
    )
    kinds = Counter((campaign, channel) for _, _, campaign, _, channel, *_ in messages)
    for kind in [
        ("comeback_gift", "push"),
        ("comeback_gift", "none"),  # the control group
        ("favourite_pack", "push"),
        ("whale_at_risk", "telegram_demo"),
    ]:
        assert kinds[kind] > 0, kind
    # on a replayed day, at the campaign hour of the player: 10:00 his time,
    # in every time zone of the game
    for *_, created_at, zone in messages:
        assert created_at.astimezone(STUDIO).date() in DAYS
        assert created_at.astimezone(ZoneInfo(zone)).time() == time(10)
    zones = {zone for (zone,) in rows(conn, "SELECT DISTINCT timezone FROM players")}
    assert {zone for *_, zone in messages} == zones
    # once per departure, and no two messages of a player within 7 days
    departures = Counter(
        (player, campaign, key) for _, player, campaign, key, *_ in messages
    )
    assert max(departures.values()) == 1
    by_player = defaultdict(list)
    for message_id, player, *_, created_at, _ in messages:
        by_player[player].append((created_at, message_id))
    for sent in by_player.values():
        sent.sort()
        assert all(b[0] - a[0] >= WEEK for a, b in zip(sent, sent[1:])), sent


def test_the_response_only_adds_goals_after_campaign_messages(rebuilt):
    conn = rebuilt.conn
    sessions, payments = added_rows(conn, rebuilt.history)
    assert sessions  # some sleeping players came back
    messages = goal_messages(conn)
    for player, started_at, _ in sessions:
        assert started_at < END
        # within 7 days of a message, or later on the day of the comeback
        assert any(
            sent < started_at < next_midnight(sent + WEEK)
            for sent, *_ in messages[player]
        ), (player, started_at)
    for player, paid_at, *_ in payments:
        assert paid_at < END
        assert any(
            campaign == "favourite_pack" and sent < paid_at <= sent + WEEK
            for sent, campaign, _ in messages[player]
        ), (player, paid_at)


def test_the_reminders_of_the_history_count_as_sent(rebuilt, player_settings):
    conn = rebuilt.conn
    last = datetime.combine(DAYS[-1], time(11), STUDIO)  # the last Daily results
    due = "SELECT player_id FROM vip_reminders_due(%s, %s)"
    assert rows(conn, due, last, Jsonb(player_settings)) == []
    # whales the campaigns gave the VIP manager: reminded at the first 11:00
    # two days after the task, unless those two days are not over
    tasks = rows(
        conn,
        "SELECT v.assigned_at, v.reminded_at FROM vip_players AS v "
        "JOIN player_messages AS m ON m.player_id = v.player_id "
        " AND m.campaign = 'whale_at_risk' AND m.created_at = v.assigned_at",
    )
    assert tasks
    for assigned_at, reminded_at in tasks:
        if assigned_at + timedelta(days=2) > last:
            assert reminded_at is None
        else:
            assert reminded_at.astimezone(STUDIO).time() == time(11)
            assert timedelta(days=2) <= reminded_at - assigned_at < timedelta(days=3)


def test_only_complete_weeks_are_measured(rebuilt):
    conn = rebuilt.conn
    weekly = rows(
        conn,
        "SELECT campaign, "
        "       date_trunc('week', created_at AT TIME ZONE 'Europe/Chisinau')::date, "
        "       count(*) FILTER (WHERE channel = 'push'), "
        "       count(*) FILTER (WHERE is_control) "
        "FROM player_messages WHERE campaign IN ('comeback_gift', 'favourite_pack') "
        "GROUP BY 1, 2 ORDER BY 2, 1",
    )
    last_session = one(conn, "SELECT max(started_at) FROM sessions")
    complete = []
    for campaign, monday, *counts in weekly:
        ready_at = datetime.combine(monday + timedelta(days=14), time(0), STUDIO)
        if ready_at <= last_session:  # the week's last message had its 7 days
            complete.append((campaign, monday, *counts))
    measured = rows(
        conn,
        "SELECT campaign, week_start, sent, control FROM campaign_results "
        "ORDER BY week_start, campaign",
    )
    assert measured == complete
    assert [week for _, week, *_ in measured][-1] == date(2026, 11, 30)
    assert len(complete) < len(weekly)  # the last two weeks wait for their 7 days


def test_when_everyone_responds_the_evaluation_finds_every_goal(
    conn, monkeypatch, vip_level_rows
):
    for campaign in GOAL_CAMPAIGNS:
        monkeypatch.setitem(
            cfg.CAMPAIGN_RESPONSE, campaign, {"push": 1.0, "control": 1.0}
        )
    history = run(conn, **SMALL)
    measured = rows(
        conn,
        "SELECT campaign, sent, control, sent_reached, control_reached "
        "FROM campaign_results",
    )
    assert {campaign for campaign, *_ in measured} == set(GOAL_CAMPAIGNS)
    for _, sent, control, sent_reached, control_reached in measured:
        assert (sent_reached, control_reached) == (sent, control)
    # every favourite pack message: a session, then its pack bought during it
    sessions, payments = added_rows(conn, history)
    offers = rows(
        conn,
        "SELECT m.player_id, m.created_at, m.is_control, p.platform, "
        "favourite_pack(m.player_id, m.created_at) "
        "FROM player_messages AS m JOIN players AS p ON p.id = m.player_id "
        "WHERE m.campaign = 'favourite_pack' "
        "  AND m.created_at + 7 * interval '24 hours' < %s",
        END,
    )
    assert offers
    for player, sent, is_control, platform, pack in offers:
        [payment] = [
            p for p in payments if p[0] == player and sent < p[1] <= sent + WEEK
        ]
        _, paid_at, bought, gross, net, store, _, status, delivered_at = payment
        price = Decimal(cfg.PACKS[pack])
        if not is_control:  # 30% off: the Offer of the push
            price = (price * Decimal("0.7")).quantize(Decimal("0.01"))
        assert (bought, gross) == (pack, price)
        assert net == (gross * Decimal("0.85")).quantize(Decimal("0.01"))
        assert store == ("app_store" if platform == "ios" else "google_play")
        assert status == "success"
        assert timedelta(seconds=1) <= delivered_at - paid_at <= timedelta(seconds=5)
        assert any(
            s[0] == player and sent < s[1] < paid_at <= s[1] + timedelta(seconds=s[2])
            for s in sessions
        )
    # the levels count the purchases too
    wrong = (
        "SELECT p.id FROM players AS p WHERE p.vip_level <> vip_level_for("
        "(SELECT coalesce(sum(amount_gross), 0) FROM payments "
        " WHERE player_id = p.id AND status = 'success'), %s)"
    )
    assert rows(conn, wrong, Jsonb(vip_level_rows)) == []


def test_a_goal_comes_within_7_days_and_never_after_the_end(monkeypatch):
    for campaign in GOAL_CAMPAIGNS:
        monkeypatch.setitem(
            cfg.CAMPAIGN_RESPONSE, campaign, {"push": 1.0, "control": 1.0}
        )
    sent = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    late = END - timedelta(days=1)  # most of its 7 days are after the end
    messages = [
        Message(n, campaign, n % 2 == 1, at, "ios" if n % 3 else "android", pack)
        for n, (campaign, at, pack) in enumerate(
            [("comeback_gift", sent, None)] * 200
            + [("favourite_pack", sent, "crystals_large")] * 200
            + [("comeback_gift", late, None)] * 200,
            start=1,
        )
    ]
    used = {"GPA.1111-2222-3333-44444"}
    sessions, payments = respond(random.Random(5), messages, END, Decimal(30), used)
    by_player = defaultdict(list)
    for session in sessions:
        by_player[session.player_id].append(session)
    came_back = [m for m in messages if m.campaign == "comeback_gift"]
    for message in came_back:
        played = by_player[message.player_id]
        if message.created_at == late and not played:
            continue  # the goal fell after the end: it has not happened
        first = played[0]
        assert message.created_at < first.started_at <= message.created_at + WEEK
        assert first.started_at < END
        assert all(s.started_at.date() == first.started_at.date() for s in played)
        assert [s.started_at for s in played] == sorted(s.started_at for s in played)
        assert all(30 <= s.duration_s <= 7200 for s in played)
    dropped = sum(1 for m in came_back if not by_player[m.player_id])
    assert 100 < dropped < 200  # about 6 in 7 of the late ones
    assert len(payments) == 200
    for payment in payments:
        message = messages[payment.player_id - 1]
        [session] = by_player[payment.player_id]
        assert message.created_at < session.started_at < payment.paid_at
        assert payment.paid_at <= message.created_at + WEEK
        assert payment.paid_at <= session.started_at + timedelta(
            seconds=session.duration_s
        )
        assert payment.amount_gross == (
            Decimal("19.99") if message.is_control else Decimal("13.99")
        )
        assert payment.amount_net == (
            Decimal("16.99") if message.is_control else Decimal("11.89")
        )
        assert payment.store == (
            "app_store" if message.platform == "ios" else "google_play"
        )
    ids = {payment.transaction_id for payment in payments}
    assert len(ids) == 200
    assert used == ids | {"GPA.1111-2222-3333-44444"}  # new ids, kept as taken


def test_the_response_follows_the_chances_of_the_config():
    sent = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    groups = [(c, control) for c in GOAL_CAMPAIGNS for control in (False, True)]
    messages = [
        Message(n, campaign, control, sent, "android", "crystals_small")
        for n, (campaign, control) in enumerate(
            [group for group in groups for _ in range(5000)]
        )
    ]
    sessions, _ = respond(random.Random(7), messages, END, Decimal(30), set())
    reached = {s.player_id for s in sessions}
    for index, (campaign, control) in enumerate(groups):
        group = range(index * 5000, (index + 1) * 5000)
        share = sum(1 for n in group if n in reached) / 5000
        chance = cfg.CAMPAIGN_RESPONSE[campaign]["control" if control else "push"]
        assert abs(share - chance) < 0.01, (campaign, control, share)


def snapshot(conn) -> dict:
    """Everything a rebuild writes, to compare two databases."""
    tables = {
        "players": "SELECT id, nickname, vip_level FROM players ORDER BY id",
        "sessions": "SELECT * FROM sessions ORDER BY id",
        "payments": "SELECT * FROM payments ORDER BY id",
        "player_segments": "SELECT * FROM player_segments ORDER BY 1, 2",
        "vip_history": "SELECT * FROM vip_history ORDER BY id",
        "player_messages": "SELECT * FROM player_messages ORDER BY id",
        "vip_players": "SELECT * FROM vip_players ORDER BY player_id",
        "campaign_results": "SELECT * FROM campaign_results ORDER BY 1, 2",
    }
    return {table: rows(conn, query) for table, query in tables.items()}


def test_the_same_seed_gives_the_same_players_data(rebuilt, conn):
    run(conn, **SMALL)
    assert snapshot(conn) == snapshot(rebuilt.conn)


def test_a_failure_in_the_players_part_keeps_the_old_history(conn, monkeypatch):
    run(conn, **SMALL)
    before = snapshot(conn)
    counts = {
        table: one(conn, f"SELECT count(*) FROM {table}") for table in HISTORY_TABLES
    }

    def broken(conn):  # the last step, after everything is written
        raise RuntimeError("summary failed")

    monkeypatch.setattr("simulator.players_history.summarize", broken)
    with pytest.raises(RuntimeError, match="summary failed"):
        run(conn, **{**SMALL, "seed": 3}, reset=True)
    assert snapshot(conn) == before
    assert {
        table: one(conn, f"SELECT count(*) FROM {table}") for table in HISTORY_TABLES
    } == counts


def test_the_summary_counts_what_the_rebuild_wrote(rebuilt):
    conn = rebuilt.conn
    sent = Counter(rows(conn, "SELECT campaign, channel FROM player_messages"))
    levels = Counter(level for (level,) in rows(conn, "SELECT vip_level FROM players"))
    assert summarize(conn) == {
        "segment_days": 30,
        "vip_by_level": {
            level: sum(n for at, n in levels.items() if at >= level)
            for level in (1, 2, 3, 4)
        },
        "pushes": sent["comeback_gift", "push"] + sent["favourite_pack", "push"],
        "control": sent["comeback_gift", "none"] + sent["favourite_pack", "none"],
        "tasks": sent["whale_at_risk", "telegram_demo"],
        "weeks": 3,  # Nov 16, 23 and 30
    }


def test_make_backfill_prints_what_the_players_part_rebuilt(
    db_url, monkeypatch, capsys
):
    monkeypatch.setenv("GAME_DATABASE_URL", db_url)
    main(["--reset", "--end-date", "2026-12-18", "--days", "31", "--players", "300"])
    history_line, players_line = capsys.readouterr().out.splitlines()
    assert history_line.startswith("History 2026-11-18 .. 2026-12-18: ")
    with connect(db_url) as conn:
        assert players_line == format_summary(summarize(conn))
    assert players_line.startswith("Players: 30 days of segments; VIP 1+ ")


def test_the_summary_line_counts_in_words():
    summary = {
        "segment_days": 30,
        "vip_by_level": {1: 169, 2: 104, 3: 30, 4: 16},
        "pushes": 2953,
        "control": 327,
        "tasks": 4,
        "weeks": 3,
    }
    assert format_summary(summary) == (
        "Players: 30 days of segments; VIP 1+ 169, 2+ 104, 3+ 30, 4+ 16; "
        "2,953 pushes, 327 in control groups, 4 tasks for the VIP manager; "
        "3 campaign weeks measured"
    )
    single = {**summary, "segment_days": 1, "pushes": 1, "tasks": 1, "weeks": 1}
    assert format_summary(single) == (
        "Players: 1 day of segments; VIP 1+ 169, 2+ 104, 3+ 30, 4+ 16; "
        "1 push, 327 in control groups, 1 task for the VIP manager; "
        "1 campaign week measured"
    )
