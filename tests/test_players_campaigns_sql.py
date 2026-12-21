"""Player campaigns in SQL: who is due, which campaign, its text and the limits."""

from datetime import date, datetime, timedelta, timezone

import psycopg
import pytest
from psycopg.types.json import Jsonb

UTC = timezone.utc
# The studio day of the tests, a Monday. Chisinau is UTC+2 in winter: the day
# starts at 22:00 UTC the evening before.
DAY = date(2026, 12, 21)
DAY_START = datetime(2026, 12, 20, 22, 0, tzinfo=UTC)
# 10:00, the campaign hour, in each time zone on DAY, in UTC.
ALMATY_DUE = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)  # UTC+5
BUCHAREST_DUE = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)  # UTC+2
NEW_YORK_DUE = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)  # UTC-5
RUN_NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)  # 11:00 in Chisinau
EVENING = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)  # every time zone is due
# 00:30 on Dec 5 in Chisinau, still Dec 4 in UTC: 16 days before DAY.
LAST_PLAYED = datetime(2026, 12, 4, 22, 30, tzinfo=UTC)

# add_player makes a Romanian player in Europe/Bucharest unless told otherwise.
ALMATY = {"language": "ru", "country": "KZ", "timezone": "Asia/Almaty"}
NEW_YORK = {"language": "en", "country": "US", "timezone": "America/New_York"}
WHALE_AT_RISK = {"stage": "at_risk", "value_tier": "whale", "churn_risk": "high"}

NOTHING = {
    "comeback_gift": {"push": 0, "control": 0},
    "favourite_pack": {"push": 0, "control": 0},
    "whale_at_risk": {"tasks": 0},
}
TEXTS = {
    ("comeback_gift", "ru"): "Мы скучаем! Заходите в игру: вас ждут 200 кристаллов.",
    ("comeback_gift", "ro"): "Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale.",
    ("comeback_gift", "en"): "We miss you! Come back to the game: 200 crystals are waiting for you.",
}  # fmt: skip


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def row_of(rows: list[dict], name: str) -> dict:
    """The row of a tab by its first cell, to change it in the test's copy."""
    return next(
        row for row in rows if name in (row.get("Setting"), row.get("Campaign"))
    )


def messages(conn) -> list[tuple]:
    return conn.execute(
        "SELECT player_id, campaign, cycle_key, channel, language, body, is_control, "
        "created_at FROM player_messages ORDER BY id"
    ).fetchall()


def written_to(conn, at: datetime) -> list[int]:
    """The players who got a message from the run at this moment."""
    return [row[0] for row in messages(conn) if row[7] == at]


def add_message(
    conn,
    player_id: int,
    campaign: str,
    created_at: datetime,
    cycle_key: str = "2026-10-01",
    channel: str = "push",
    is_control: bool = False,
) -> None:
    """A message of an earlier run (another departure unless told otherwise)."""
    conn.execute(
        "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, "
        "body, is_control, created_at) VALUES (%s, %s, %s, %s, 'ro', 'An earlier message', "
        "%s, %s)",
        (player_id, campaign, cycle_key, channel, is_control, created_at),
    )


@pytest.fixture
def run(conn, player_settings, campaign_rows):
    """plan_campaigns with the test's copy of the tabs, changed before the call.

    The control group is off (0%) unless a test sets it: who lands in it
    depends on a hash, so the tests of texts and counts leave it out.
    """
    row_of(player_settings, "control_share_pct")["Value"] = "0"

    def call(at: datetime, run_now: bool = True) -> dict:
        return one(
            conn,
            "SELECT plan_campaigns(%s, %s, %s, %s)",
            at,
            run_now,
            Jsonb(player_settings),
            Jsonb(campaign_rows),
        )

    return call


@pytest.fixture
def sleeper(add_player, add_sessions, add_segment):
    """A sleeping non-payer with pushes on: the segment of DAY says so."""

    def add(last_played: datetime | None = LAST_PLAYED, **columns) -> int:
        player_id = add_player(**columns)
        if last_played:
            add_sessions(player_id, last_played)
        add_segment(player_id, DAY, stage="sleeping")
        return player_id

    return add


@pytest.mark.parametrize(
    "pack, name",
    [("crystals_medium", "Crystals Medium"), ("starter_pack", "Starter Pack")],
)
def test_pack_name_is_what_players_see(conn, pack, name):
    assert one(conn, "SELECT pack_name(%s)", pack) == name


def test_favourite_pack_is_the_most_bought_then_the_dearest_then_by_name(
    conn, add_player, add_payment
):
    before = RUN_NOW - timedelta(days=3)
    often = add_player()
    add_payment(often, before, "4.99", "crystals_small")
    add_payment(often, before, "4.99", "crystals_small")
    add_payment(often, before, "49.99", "crystals_huge")
    dearer = add_player()
    add_payment(dearer, before, "4.99", "crystals_small")
    add_payment(dearer, before, "19.99", "crystals_large")
    same_price = add_player()  # a sale: two packs at one price
    add_payment(same_price, before, "4.99", "starter_pack")
    add_payment(same_price, before, "4.99", "crystals_small")
    counted = add_player()  # only successful payments before the moment count
    add_payment(counted, before, "4.99", "crystals_small")
    for status in ("failed", "refunded"):
        add_payment(counted, before, "19.99", "crystals_large", status=status)
        add_payment(counted, before, "19.99", "crystals_large", status=status)
    add_payment(counted, RUN_NOW, "1.99", "starter_pack")
    add_payment(counted, RUN_NOW + timedelta(hours=1), "1.99", "starter_pack")
    never_paid = add_player()
    favourite = {
        player_id: one(conn, "SELECT favourite_pack(%s, %s)", player_id, RUN_NOW)
        for player_id in (often, dearer, same_price, counted, never_paid)
    }
    assert favourite == {
        often: "crystals_small",
        dearer: "crystals_large",
        same_price: "crystals_small",
        counted: "crystals_small",
        never_paid: None,
    }


def test_the_control_group_keeps_about_a_tenth(conn):
    in_control = (
        "SELECT count(*) FILTER (WHERE control_group(i, 'comeback_gift', '2026-12-07', %s)) "
        "FROM generate_series(1, 10000) AS i"
    )
    assert 900 <= one(conn, in_control, 10) <= 1100  # 10,000 keys: 9% to 11%
    assert one(conn, in_control, 0) == 0
    assert one(conn, in_control, 100) == 10000


def test_hourly_runs_take_the_players_whose_campaign_hour_starts(conn, run, sleeper):
    almaty = sleeper(**ALMATY)
    bucharest = sleeper()
    new_york = sleeper(**NEW_YORK)
    runs = [
        ALMATY_DUE - timedelta(minutes=1),
        ALMATY_DUE,
        ALMATY_DUE + timedelta(minutes=30),
        ALMATY_DUE + timedelta(hours=1),
        BUCHAREST_DUE,
        NEW_YORK_DUE,
    ]
    assert [run(at, run_now=False)["due"] for at in runs] == [0, 1, 1, 0, 1, 1]
    # at 05:30 Almaty is due again, but already has his push
    assert [written_to(conn, at) for at in runs] == [
        [], [almaty], [], [], [bucharest], [new_york]
    ]  # fmt: skip


def test_run_now_takes_everyone_whose_campaign_hour_has_come(
    conn, run, sleeper, add_player
):
    almaty = sleeper(**ALMATY)
    bucharest = sleeper()
    sleeper(**NEW_YORK)  # 10:00 in New York is 15:00 UTC
    # joined after the Night: due, but without the segment of the day
    add_player(registered_at=DAY_START + timedelta(hours=5))
    assert run(RUN_NOW) == {
        "ready": True,
        "day": "2026-12-21",
        "due": 2,
        "pushes": 2,
        "control": 0,
        "tasks": 0,
        "by_campaign": {**NOTHING, "comeback_gift": {"push": 2, "control": 0}},
        "whale_tasks": [],
    }
    assert written_to(conn, RUN_NOW) == [almaty, bucharest]


def test_nothing_is_planned_before_the_segments_of_the_day(
    conn, run, add_player, add_sessions, add_segment
):
    yesterday = DAY - timedelta(days=1)
    sleeping = add_player()
    add_sessions(sleeping, LAST_PLAYED)
    add_segment(sleeping, yesterday, stage="sleeping")
    whale = add_player(**ALMATY)
    add_sessions(whale, LAST_PLAYED)
    add_segment(whale, yesterday, **WHALE_AT_RISK)
    assert run(RUN_NOW) == {
        "ready": False,
        "day": "2026-12-21",
        "due": 0,
        "pushes": 0,
        "control": 0,
        "tasks": 0,
        "by_campaign": NOTHING,
        "whale_tasks": [],
    }
    assert messages(conn) == []
    assert one(conn, "SELECT count(*) FROM vip_players") == 0


def test_comeback_gift_goes_to_sleeping_non_payers_in_their_language(
    conn, run, sleeper, add_player, add_sessions, add_payment, add_segment
):
    ru = sleeper(**ALMATY)
    ro = sleeper()
    en = sleeper(**NEW_YORK)
    # never played: the departure is the day of registration, 01:00 on Dec 4 in Chisinau
    never_played = sleeper(
        last_played=None, registered_at=datetime(2026, 12, 3, 23, 0, tzinfo=UTC)
    )
    sleeper(push_enabled=False)
    payer = add_player()  # sleeping, but a payer: not this campaign
    add_sessions(payer, LAST_PLAYED)
    add_payment(payer, LAST_PLAYED)
    add_segment(payer, DAY, stage="sleeping", value_tier="payer")
    active = add_player()
    add_segment(active, DAY, stage="active")
    run(EVENING)
    assert messages(conn) == [
        (ru, "comeback_gift", "2026-12-05", "push", "ru", TEXTS["comeback_gift", "ru"], False, EVENING),
        (ro, "comeback_gift", "2026-12-05", "push", "ro", TEXTS["comeback_gift", "ro"], False, EVENING),
        (en, "comeback_gift", "2026-12-05", "push", "en", TEXTS["comeback_gift", "en"], False, EVENING),
        (never_played, "comeback_gift", "2026-12-04", "push", "ro", TEXTS["comeback_gift", "ro"], False, EVENING),
    ]  # fmt: skip


def test_favourite_pack_goes_to_payers_who_stopped_buying(
    conn, run, add_player, add_payment, add_segment
):
    def payer(**columns) -> int:
        player_id = add_player(**columns)
        add_segment(player_id, DAY, value_tier="payer")  # plays, but stopped buying
        return player_id

    sixty_days = EVENING - timedelta(days=60)  # Oct 22, 19:00 in Chisinau (UTC+3)
    ru = payer(**ALMATY)
    add_payment(ru, datetime(2026, 9, 10, 12, 0, tzinfo=UTC), "9.99", "crystals_medium")
    add_payment(ru, datetime(2026, 9, 30, 12, 0, tzinfo=UTC), "9.99", "crystals_medium")
    add_payment(ru, sixty_days, "19.99", "crystals_large")  # 60 days before Dec 21
    ro = payer()
    add_payment(ro, datetime(2026, 10, 1, 9, 0, tzinfo=UTC), "19.99", "crystals_large")
    add_payment(ro, EVENING - timedelta(days=1), "19.99", status="failed")
    en = payer(**NEW_YORK)
    add_payment(en, datetime(2026, 9, 2, 14, 0, tzinfo=UTC), "1.99", "starter_pack")
    pushes_off = payer(push_enabled=False)
    add_payment(pushes_off, sixty_days)
    run(EVENING)
    assert messages(conn) == [
        (ru, "favourite_pack", "2026-10-22", "push", "ru",
         "Только для вас: Crystals Medium со скидкой 30% до конца недели.", False, EVENING),
        (ro, "favourite_pack", "2026-10-01", "push", "ro",
         "Doar pentru tine: Crystals Large cu 30% reducere până la sfârșitul săptămânii.", False, EVENING),
        (en, "favourite_pack", "2026-09-02", "push", "en",
         "Just for you: Starter Pack at 30% off until the end of the week.", False, EVENING),
    ]  # fmt: skip


def test_days_are_studio_days_so_a_second_run_the_same_day_adds_nothing(
    conn, run, add_player, add_payment, add_segment
):
    # Dec 21 minus 60 days is Oct 22: a purchase on Oct 22 in Chisinau, at any
    # hour, is old enough all day on Dec 21; one on Oct 23 is not yet.
    def payer(paid_at: datetime) -> int:
        player_id = add_player()
        add_payment(player_id, paid_at)
        add_segment(player_id, DAY, value_tier="payer")
        return player_id

    last_minute = payer(datetime(2026, 10, 22, 20, 59, tzinfo=UTC))  # Oct 22, 23:59
    evening = payer(datetime(2026, 10, 22, 16, 0, tzinfo=UTC))  # Oct 22, 19:00
    payer(datetime(2026, 10, 22, 21, 1, tzinfo=UTC))  # Oct 23, 00:01 in Chisinau
    run(RUN_NOW)
    first = messages(conn)
    run(EVENING)  # later the same day: nobody new
    assert messages(conn) == first
    assert [row[0] for row in first] == [last_minute, evening]


def test_favourite_pack_waits_for_a_day_without_purchases(
    conn, run, campaign_rows, add_player, add_payment, add_segment
):
    row_of(campaign_rows, "favourite_pack")["Days"] = "0"
    bought_today = add_player()  # 01:00 in Chisinau
    add_payment(bought_today, DAY_START + timedelta(hours=1))
    bought_yesterday = add_player()  # 23:00 in Chisinau
    add_payment(bought_yesterday, DAY_START - timedelta(hours=1))
    for player_id in (bought_today, bought_yesterday):
        add_segment(player_id, DAY, value_tier="payer")
    run(RUN_NOW)
    assert written_to(conn, RUN_NOW) == [bought_yesterday]


def test_a_whale_at_risk_becomes_a_task_for_the_vip_manager(
    conn, run, add_player, add_sessions, add_payment, add_segment
):
    # pushes off: it does not matter, the VIP manager calls
    brass = add_player(nickname="BrassDuke", vip_level=4, push_enabled=False, **ALMATY)
    first_day = datetime(2026, 11, 9, 9, 0, tzinfo=UTC)
    add_sessions(brass, *(first_day + timedelta(days=day) for day in range(36)))
    # the last session is on Dec 14, 11:00 in Chisinau: 6 days and 20 hours ago
    month_ago = ALMATY_DUE - timedelta(days=30)
    add_payment(brass, month_ago - timedelta(minutes=1), "807.60")  # before the 30 days
    add_payment(brass, month_ago, "262.41")  # exactly 30 days ago: in
    add_payment(brass, datetime(2026, 12, 13, 9, 5, tzinfo=UTC), "49.99")
    add_payment(
        brass, datetime(2026, 12, 14, 9, 5, tzinfo=UTC), "49.99", status="failed"
    )
    add_segment(brass, DAY, **WHALE_AT_RISK)
    calm = add_player(nickname="GoldenCog7", **ALMATY)
    add_segment(calm, DAY, stage="active", value_tier="whale", churn_risk="medium")
    task = (
        "🐋 Whale at risk · for Daria Ceban (VIP manager)\n"
        "BrassDuke · ru · KZ · VIP level 4\n"
        "Paid $312.40 in 30 days, $1,120.00 in all\n"
        "Last login 6 days ago. Churn risk: high\n"
        "No push was sent: please reach out in person."
    )
    assert run(ALMATY_DUE, run_now=False) == {
        "ready": True,
        "day": "2026-12-21",
        "due": 2,
        "pushes": 0,
        "control": 0,
        "tasks": 1,
        "by_campaign": {**NOTHING, "whale_at_risk": {"tasks": 1}},
        "whale_tasks": [{"player_id": brass, "nickname": "BrassDuke", "text": task}],
    }
    assert messages(conn) == [
        (brass, "whale_at_risk", "2026-12-14", "telegram_demo", "en", task, False, ALMATY_DUE)
    ]  # fmt: skip
    assert conn.execute("SELECT * FROM vip_players").fetchall() == [
        (brass, "Daria Ceban", ALMATY_DUE, None, "", None)
    ]


def test_the_task_links_the_vip_tab_and_a_known_vip_keeps_their_row(
    conn, run, add_player, add_sessions, add_payment, add_segment
):
    conn.execute(
        "INSERT INTO app_settings (key, value) "
        "VALUES ('players_sheet_id', 'sheet-2'), ('players_vip_gid', '417')"
    )
    # a whale whose level-up waits for the nightly payment check
    swift = add_player(
        nickname="SwiftForge", country="MD", timezone="Europe/Chisinau", vip_level=0
    )
    for day in (9, 10, 11):
        add_sessions(swift, datetime(2026, 12, day, 9, 0, tzinfo=UTC))
        add_payment(swift, datetime(2026, 12, day, 9, 5, tzinfo=UTC), "49.99")
    add_segment(swift, DAY, **WHALE_AT_RISK)
    brass = add_player(nickname="BrassDuke", vip_level=4, **ALMATY)
    add_sessions(brass, datetime(2026, 12, 15, 4, 0, tzinfo=UTC))
    add_segment(brass, DAY, **WHALE_AT_RISK)
    assigned = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)  # a VIP since a level-up
    conn.execute(
        "INSERT INTO vip_players (player_id, manager, assigned_at, last_contact, notes) "
        "VALUES (%s, 'Daria Ceban', %s, '2026-12-01', 'Prefers Telegram')",
        (brass, assigned),
    )
    tasks = run(RUN_NOW)["whale_tasks"]
    assert [task["nickname"] for task in tasks] == ["SwiftForge", "BrassDuke"]
    assert tasks[0]["text"] == (
        "🐋 Whale at risk · for Daria Ceban (VIP manager)\n"
        "SwiftForge · ro · MD · no VIP level yet\n"
        "Paid $149.97 in 30 days, $149.97 in all\n"
        "Last login 10 days ago. Churn risk: high\n"
        "No push was sent: please reach out in person.\n"
        "VIP players: https://docs.google.com/spreadsheets/d/sheet-2/edit#gid=417"
    )
    assert conn.execute("SELECT * FROM vip_players ORDER BY player_id").fetchall() == [
        (swift, "Daria Ceban", RUN_NOW, None, "", None),
        (brass, "Daria Ceban", assigned, date(2026, 12, 1), "Prefers Telegram", None),
    ]


@pytest.mark.parametrize(
    "whale_enabled, written",
    [("yes", ("whale_at_risk", "telegram_demo")), ("no", ("favourite_pack", "push"))],
)
def test_one_campaign_per_player_the_whale_task_first(
    conn,
    run,
    campaign_rows,
    add_player,
    add_sessions,
    add_payment,
    add_segment,
    whale_enabled,
    written,
):
    row_of(campaign_rows, "whale_at_risk")["Enabled"] = whale_enabled
    row_of(campaign_rows, "favourite_pack")["Days"] = "20"
    whale = add_player(nickname="BrassDuke")  # fits both: a whale who stopped buying
    add_sessions(whale, LAST_PLAYED)
    add_payment(whale, LAST_PLAYED - timedelta(days=5), "149.99", "crystals_huge")
    add_segment(whale, DAY, **WHALE_AT_RISK)
    run(RUN_NOW)
    assert [(row[1], row[3]) for row in messages(conn)] == [written]


def test_a_campaign_done_for_this_departure_gives_way_to_the_next(
    conn, run, campaign_rows, add_player, add_sessions, add_payment, add_segment
):
    row_of(campaign_rows, "favourite_pack")["Days"] = "20"
    whale = add_player(nickname="BrassDuke")
    add_sessions(whale, LAST_PLAYED)
    add_payment(whale, LAST_PLAYED - timedelta(days=5), "149.99", "crystals_huge")
    add_segment(whale, DAY, **WHALE_AT_RISK)
    # the VIP manager got him 10 days ago, for this departure; he did not come back
    add_message(
        conn,
        whale,
        "whale_at_risk",
        RUN_NOW - timedelta(days=10),
        "2026-12-05",
        "telegram_demo",
    )
    run(RUN_NOW)
    assert [(row[1], row[2], row[3]) for row in messages(conn)] == [
        ("whale_at_risk", "2026-12-05", "telegram_demo"),
        ("favourite_pack", "2026-11-30", "push"),
    ]


def test_one_campaign_message_in_seven_days(conn, run, sleeper):
    six = sleeper()
    seven = sleeper()
    eight = sleeper()
    level_up = sleeper()
    in_control = sleeper()
    whale_task = sleeper()
    add_message(conn, six, "favourite_pack", EVENING - timedelta(days=6))
    # the limit is (p_at - 7 days, p_at]: exactly 7 days ago is out of it
    add_message(conn, seven, "comeback_gift", EVENING - timedelta(days=7))
    add_message(conn, eight, "comeback_gift", EVENING - timedelta(days=8))
    add_message(conn, level_up, "vip_level_up", EVENING - timedelta(days=1), "level-2")
    add_message(
        conn,
        in_control,
        "comeback_gift",
        EVENING - timedelta(days=3),
        channel="none",
        is_control=True,
    )
    add_message(
        conn,
        whale_task,
        "whale_at_risk",
        EVENING - timedelta(days=2),
        channel="telegram_demo",
    )
    run(EVENING)
    assert written_to(conn, EVENING) == [seven, eight, level_up]


def test_days_are_24_hours_whatever_the_session_time_zone(
    conn, run, add_player, add_sessions, add_payment, add_segment
):
    # On Oct 28 the last 7 and 30 days go back across the end of summer time
    # (Oct 25). In a session in studio time, like n8n's, p_at - interval
    # '7 days' would start an hour earlier than 7 x 24 hours.
    at = datetime(2026, 10, 28, 9, 0, tzinfo=UTC)  # 11:00 in Chisinau
    day = date(2026, 10, 28)
    freed = add_player()  # his last message is 7 days and 30 minutes old
    add_sessions(freed, at - timedelta(days=16))
    add_segment(freed, day, stage="sleeping")
    add_message(conn, freed, "comeback_gift", at - timedelta(days=7, minutes=30))
    whale = add_player(nickname="BrassDuke")
    add_sessions(whale, at - timedelta(days=6))
    add_payment(whale, at - timedelta(days=30, minutes=30), "100.00")  # not in 30 days
    add_payment(whale, at - timedelta(days=3), "49.99")
    add_segment(whale, day, **WHALE_AT_RISK)
    conn.execute("SET TIME ZONE 'Europe/Chisinau'")
    tasks = run(at)["whale_tasks"]
    assert written_to(conn, at) == [freed, whale]
    assert "Paid $49.99 in 30 days, $149.99 in all" in tasks[0]["text"]


def test_each_campaign_once_per_departure(
    conn, run, player_settings, sleeper, add_sessions, add_segment
):
    # without the 7-day limit only the departure rule can stop a repeat
    row_of(player_settings, "message_gap_days")["Value"] = "0"
    player_id = sleeper()  # left on Dec 5
    assert run(EVENING)["pushes"] == 1
    assert run(EVENING)["pushes"] == 0  # the same run again
    add_segment(player_id, DAY + timedelta(days=1), stage="sleeping")
    assert run(EVENING + timedelta(days=1))["pushes"] == 0  # the next day
    # back on Dec 23, gone again: 15 days later he sleeps again
    add_sessions(player_id, datetime(2026, 12, 23, 18, 0, tzinfo=UTC))
    add_segment(player_id, date(2027, 1, 7), stage="sleeping")
    assert run(datetime(2027, 1, 7, 16, 0, tzinfo=UTC))["pushes"] == 1
    assert [row[2] for row in messages(conn)] == ["2026-12-05", "2026-12-23"]


def test_who_played_today_is_left_alone(
    conn, run, sleeper, add_player, add_sessions, add_segment
):
    came_back = sleeper()
    add_sessions(came_back, DAY_START + timedelta(hours=6))  # 06:00 in Chisinau
    whale = add_player(nickname="BrassDuke")
    add_sessions(whale, LAST_PLAYED, DAY_START + timedelta(hours=6))
    add_segment(whale, DAY, **WHALE_AT_RISK)
    comes_later = sleeper()
    add_sessions(comes_later, RUN_NOW + timedelta(minutes=30))  # after the run
    run(RUN_NOW)
    assert written_to(conn, RUN_NOW) == [comes_later]
    assert one(conn, "SELECT count(*) FROM vip_players") == 0


def test_a_campaign_that_is_off_is_skipped_and_its_cells_are_not_read(
    conn, run, campaign_rows, sleeper, add_player, add_sessions, add_segment
):
    row_of(campaign_rows, "comeback_gift").update(Enabled="no", Offer="lots")
    row_of(campaign_rows, "whale_at_risk")["Enabled"] = "No"
    sleeper()
    whale = add_player()
    add_sessions(whale, LAST_PLAYED)
    add_segment(whale, DAY, **WHALE_AT_RISK)
    assert run(RUN_NOW) == {
        "ready": True,
        "day": "2026-12-21",
        "due": 2,
        "pushes": 0,
        "control": 0,
        "tasks": 0,
        "by_campaign": NOTHING,
        "whale_tasks": [],
    }
    assert messages(conn) == []
    assert one(conn, "SELECT count(*) FROM vip_players") == 0


@pytest.mark.parametrize(
    "campaign, column, value, message",
    [
        (
            "comeback_gift",
            "Offer",
            "lots",
            'Campaigns tab, comeback_gift Offer: "lots"',
        ),
        (
            "favourite_pack",
            "Offer",
            "30%",
            'Campaigns tab, favourite_pack Offer: "30%"',
        ),
        ("favourite_pack", "Days", "", 'Campaigns tab, favourite_pack Days: ""'),
    ],
)
def test_a_bad_number_in_the_campaigns_tab_names_the_cell(
    conn, run, campaign_rows, campaign, column, value, message
):
    row_of(campaign_rows, campaign)[column] = value
    with pytest.raises(
        psycopg.errors.RaiseException, match=message + " is not a number"
    ):
        run(RUN_NOW)


def test_the_control_group_is_written_but_gets_no_push(
    conn, run, player_settings, sleeper
):
    row_of(player_settings, "control_share_pct")["Value"] = "100"
    player_id = sleeper()
    result = run(RUN_NOW)
    assert (result["pushes"], result["control"]) == (0, 1)
    assert result["by_campaign"]["comeback_gift"] == {"push": 0, "control": 1}
    assert messages(conn) == [
        (player_id, "comeback_gift", "2026-12-05", "none", "ro", TEXTS["comeback_gift", "ro"], True, RUN_NOW)
    ]  # fmt: skip


def test_the_control_group_is_chosen_by_the_hash(conn, run, player_settings, sleeper):
    row_of(player_settings, "control_share_pct")["Value"] = "10"
    for _ in range(40):
        sleeper()
    result = run(RUN_NOW)
    rows = conn.execute(
        "SELECT channel, is_control, "
        "((hashtext(player_id || ':' || campaign || ':' || cycle_key)::bigint % 100) + 100) "
        "% 100 < 10 FROM player_messages"
    ).fetchall()
    assert len(rows) == 40
    assert all(
        (channel, is_control) == (("none", True) if hashed else ("push", False))
        for channel, is_control, hashed in rows
    )
    in_control = sum(1 for row in rows if row[2])
    assert (result["pushes"], result["control"]) == (40 - in_control, in_control)


def test_n8n_app_can_plan_campaigns(
    conn, run, sleeper, add_player, add_sessions, add_segment
):
    sleeper()
    whale = add_player(**ALMATY)
    add_sessions(whale, LAST_PLAYED)
    add_segment(whale, DAY, **WHALE_AT_RISK)
    conn.execute("SET ROLE n8n_app")
    result = run(RUN_NOW)
    assert (result["pushes"], result["tasks"]) == (1, 1)
    assert len(result["whale_tasks"]) == 1
