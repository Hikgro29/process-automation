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
from simulator import players_history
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
# A history like SMALL that ends on Sunday 20.12: its week of 7.12 matures at
# the midnight after the last 11:00, and one of its VIPs joined the list a
# month before the replayed days and needed the manager no more.
SUNDAY = {**SMALL, "end_date": date(2026, 12, 20)}
GOAL_CAMPAIGNS = ("comeback_gift", "favourite_pack")
WEEK = timedelta(days=7)


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def rows(conn, query: str, *params) -> list[tuple]:
    return conn.execute(query, params).fetchall()


def build(params: dict):
    """A database of its own with the history of params and its Players data."""
    name = f"test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    conn = connect(ADMIN_URL.rsplit("/", 1)[0] + f"/{name}")
    try:
        yield SimpleNamespace(conn=conn, history=run(conn, **params))
    finally:
        conn.close()
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="module")
def rebuilt():
    """SMALL and its Players data, built once for the tests that only read them."""
    yield from build(SMALL)


@pytest.fixture(scope="module")
def rebuilt_to_sunday():
    """SUNDAY and its Players data, built once."""
    yield from build(SUNDAY)


@pytest.fixture(scope="module", params=["rebuilt", "rebuilt_to_sunday"])
def each_rebuilt(request):
    """Each of the two histories in turn, for the rules that hold for any."""
    return request.getfixturevalue(request.param)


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


def vip_needs(conn) -> dict[int, list[date]]:
    """The studio days each player on the VIP list needed the manager, in order:
    the day he joined the list and the day of each of his whale tasks."""
    found = defaultdict(list)
    query = (
        "SELECT player_id, studio_date(assigned_at) FROM vip_players "
        "UNION SELECT player_id, studio_date(created_at) FROM player_messages "
        "WHERE campaign = 'whale_at_risk' ORDER BY 1, 2"
    )
    for player, day in rows(conn, query):
        found[player].append(day)
    return found


def contact_delay(conn, player: int, need: date) -> int:
    """Days from a need to the manager's contact: 1 or 2, a hash of the two."""
    query = "SELECT 1 + ((hashtext(%s::text || ':' || %s::text)::bigint %% 2) + 2) %% 2"
    return one(conn, query, player, need.isoformat())


def whale_rows(conn) -> list[tuple]:
    """The whales the campaigns put on the VIP list: task, contact, reminder."""
    return rows(
        conn,
        "SELECT v.assigned_at, v.last_contact, v.reminded_at FROM vip_players AS v "
        "JOIN player_messages AS m ON m.player_id = v.player_id "
        " AND m.campaign = 'whale_at_risk' AND m.created_at = v.assigned_at",
    )


def first_reminder(assigned_at: datetime, days: int) -> datetime:
    """The 11:00 at which Daily results reminds of a VIP with no contact for days."""
    due = (assigned_at + timedelta(days=days)).astimezone(STUDIO)
    day = due.date() if due.time() <= time(11) else due.date() + timedelta(days=1)
    return datetime.combine(day, time(11), STUDIO)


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


def test_the_history_leaves_no_reminder_due(each_rebuilt, player_settings):
    conn = each_rebuilt.conn
    # the last Daily results of the history
    last = datetime.combine(each_rebuilt.history.end_date, time(11), STUDIO)
    due = "SELECT player_id FROM vip_reminders_due(%s, %s)"
    assert rows(conn, due, last, Jsonb(player_settings)) == []
    # whales the campaigns gave the VIP manager: she reached each before the
    # 11:00 that would remind her, or that 11:00 is after the history
    tasks = whale_rows(conn)
    assert tasks
    for assigned_at, contact, reminded_at in tasks:
        reminder = first_reminder(assigned_at, 2)
        assert reminder > last if contact is None else contact <= reminder.date()
        assert reminded_at is None


def test_a_reminder_due_before_the_contact_goes_out_at_11_00(
    conn, monkeypatch, player_settings
):
    for row in player_settings:  # a reminder after 1 day: before a late contact
        if row["Setting"] == "vip_contact_days":
            row["Value"] = "1"
    monkeypatch.setattr(
        "simulator.players_history.load_tab",
        lambda name: player_settings if name == "settings" else load_tab(name),
    )
    run(conn, **SMALL)
    last = datetime.combine(DAYS[-1], time(11), STUDIO)
    reminded = 0
    for assigned_at, contact, reminded_at in whale_rows(conn):
        reminder = first_reminder(assigned_at, 1)
        if reminder <= last and (contact is None or contact > reminder.date()):
            assert reminded_at == reminder  # taken as sent
            reminded += 1
        else:  # a contact on the day comes before its 11:00
            assert reminded_at is None
    assert reminded


def test_the_vip_manager_reaches_a_player_a_day_or_two_after_he_needs_her(
    each_rebuilt,
):
    conn, last = each_rebuilt.conn, each_rebuilt.history.end_date
    needs = vip_needs(conn)
    contacts = rows(conn, "SELECT player_id, last_contact FROM vip_players")
    assert any(contact for _, contact in contacts)
    for player, contact in contacts:
        if contact is not None:
            # she answered his latest need before that day, 1 or 2 days after it
            earlier = [day for day in needs[player] if day < contact]
            assert earlier, player
            answered = earlier[-1]
            assert 1 <= (contact - answered).days <= 2, player
            delay = timedelta(days=contact_delay(conn, player, answered))
            assert contact == answered + delay <= last, player
        need = needs[player][-1]  # his latest need
        if need + timedelta(days=contact_delay(conn, player, need)) <= last:
            assert contact is not None and contact >= need, player
        else:  # her contact falls after the history: none yet, or an older one
            assert contact is None or contact <= need, player


def test_a_whale_task_stays_open_only_when_its_contact_falls_after_the_history(
    each_rebuilt,
):
    conn, last = each_rebuilt.conn, each_rebuilt.history.end_date
    needs = vip_needs(conn)
    for (row,) in rows(conn, "SELECT * FROM vip_players_rows()"):
        if row["Open task"]:  # a need of the last 2 days: answered after them
            assert needs[row["Player ID"]][-1] >= last - timedelta(days=1), row


def test_a_vip_made_by_a_response_purchase_is_contacted_too(
    conn, add_player, add_payment, monkeypatch
):
    monkeypatch.setitem(
        cfg.CAMPAIGN_RESPONSE, "favourite_pack", {"push": 1.0, "control": 1.0}
    )
    golden = add_player(nickname="GoldenCog7", registered_at="2026-06-01 10:00+00")
    # $469.90 long ago, mostly crystals_huge: the favourite pack push of the
    # first replayed day is bought, at 30% off or not, and lifts him past $500
    for week in range(9):
        paid_at = datetime(2026, 7, 1, 12, tzinfo=UTC) + week * WEEK
        add_payment(golden, paid_at, "49.99", "crystals_huge")
    add_payment(
        golden, datetime(2026, 8, 30, 12, tzinfo=UTC), "19.99", "crystals_large"
    )
    players_history.run(conn, date(2026, 12, 18), seed=1)
    # the response's purchase: the only payment of the replayed days
    replayed = datetime.combine(DAYS[0], time(0), STUDIO)
    [(bought,)] = rows(
        conn, "SELECT paid_at FROM payments WHERE paid_at >= %s", replayed
    )
    [(assigned_at, contact)] = rows(
        conn, "SELECT assigned_at, last_contact FROM vip_players"
    )
    assert assigned_at == bought  # he joined the list with the response's purchase
    need = assigned_at.astimezone(STUDIO).date()
    assert contact == need + timedelta(days=contact_delay(conn, golden, need))


def test_only_complete_weeks_are_measured(each_rebuilt):
    conn = each_rebuilt.conn
    weekly = rows(
        conn,
        "SELECT campaign, "
        "       date_trunc('week', created_at AT TIME ZONE 'Europe/Chisinau')::date, "
        "       count(*) FILTER (WHERE channel = 'push'), "
        "       count(*) FILTER (WHERE is_control) "
        "FROM player_messages WHERE campaign IN ('comeback_gift', 'favourite_pack') "
        "GROUP BY 1, 2 ORDER BY 2, 1",
    )
    # the last Daily results of the history
    last = datetime.combine(each_rebuilt.history.end_date, time(11), STUDIO)
    complete = []
    for campaign, monday, *counts in weekly:
        ready_at = datetime.combine(monday + timedelta(days=14), time(0), STUDIO)
        if ready_at <= last:  # the week's last message had its 7 days by then
            complete.append((campaign, monday, *counts))
    measured = rows(
        conn,
        "SELECT campaign, week_start, sent, control FROM campaign_results "
        "ORDER BY week_start, campaign",
    )
    assert measured == complete
    assert [week for _, week, *_ in measured][-1] == date(2026, 11, 30)
    assert len(complete) < len(weekly)  # the last two weeks wait for their 7 days


def test_each_week_is_judged_at_11_00_on_the_day_it_matures(each_rebuilt):
    conn, last_day = each_rebuilt.conn, each_rebuilt.history.end_date
    last = datetime.combine(last_day, time(11), STUDIO)  # the last Daily results
    judged = {
        (campaign, monday): at
        for campaign, monday, at in rows(
            conn, "SELECT campaign, week_start, evaluated_at FROM campaign_results"
        )
    }
    weeks = rows(
        conn,
        "SELECT DISTINCT campaign, "
        "       date_trunc('week', created_at AT TIME ZONE 'Europe/Chisinau')::date "
        "FROM player_messages WHERE campaign IN ('comeback_gift', 'favourite_pack')",
    )
    assert judged and set(judged) <= set(weeks)
    for week in weeks:
        # the week's last message had its 7 days at 00:00, 14 days after Monday
        matured = datetime.combine(week[1] + timedelta(days=14), time(0), STUDIO)
        if matured > last:  # left to the first live Daily results
            assert week not in judged, week
        else:  # judged by Daily results at 11:00 that day, a replayed one
            assert judged[week] == matured.replace(hour=11), week
            assert matured.date() >= last_day - timedelta(days=29), week


def test_the_contacts_and_the_hour_of_judging_change_no_campaign(rebuilt):
    """The campaigns of SMALL, the response and its effect, pinned: the VIP
    manager's contacts and the evaluation at 11:00 must not move them."""
    conn = rebuilt.conn
    sent = Counter(rows(conn, "SELECT campaign, channel FROM player_messages"))
    assert dict(sent) == {
        ("comeback_gift", "push"): 324,
        ("comeback_gift", "none"): 41,  # the control group
        ("favourite_pack", "push"): 7,
        ("whale_at_risk", "telegram_demo"): 3,
    }
    sessions, payments = added_rows(conn, rebuilt.history)
    assert len(sessions) == 100
    assert sum(duration for *_, duration in sessions) == 63171
    assert payments == []
    measured = rows(
        conn,
        "SELECT campaign, week_start, goal, sent, control, sent_reached, "
        "control_reached FROM campaign_results ORDER BY week_start, campaign",
    )
    assert measured == [
        ("comeback_gift", date(2026, 11, 16), "came_back", 123, 12, 20, 0),
        ("comeback_gift", date(2026, 11, 23), "came_back", 49, 9, 6, 0),
        ("favourite_pack", date(2026, 11, 23), "bought", 1, 0, 0, 0),
        ("comeback_gift", date(2026, 11, 30), "came_back", 56, 8, 6, 4),
        ("favourite_pack", date(2026, 11, 30), "bought", 2, 0, 0, 0),
    ]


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
