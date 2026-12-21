"""VIP levels after each payment and the VIP manager's list, in SQL."""

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from simulator.db import connect

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)  # Monday, 11:00 studio time
LINK = "https://docs.google.com/spreadsheets/d/sheet-2/edit#gid=417"
VIP_TAB_HEADERS = [
    "Player ID", "Nickname", "Language", "Country", "Level", "Paid in all, $",
    "Paid in 30 days, $", "Last login", "Churn risk", "Manager", "VIP since",
    "Last contact", "Notes", "Open task",
]  # fmt: skip
# A history that ends on Dec 20: `make backfill` passes the next midnight.
END = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
HISTORY = (
    "SELECT player_id, changed_at, old_level, new_level, reward_crystals "
    "FROM vip_history ORDER BY player_id, changed_at"
)


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def rows(conn, query: str, *params) -> list[tuple]:
    return conn.execute(query, params).fetchall()


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.fixture
def tabs(vip_level_rows, campaign_rows, player_settings):
    """The three tabs n8n passes to the VIP functions; a test may change them."""
    return SimpleNamespace(
        levels=vip_level_rows, campaigns=campaign_rows, settings=player_settings
    )


@pytest.fixture
def after_payment(conn, tabs):
    """vip_after_payment() with the tabs, at NOW unless told otherwise."""

    def call(payment_id: int, at: datetime = NOW) -> dict:
        return one(
            conn,
            "SELECT vip_after_payment(%s, %s, %s, %s, %s)",
            payment_id,
            Jsonb(tabs.levels),
            Jsonb(tabs.campaigns),
            Jsonb(tabs.settings),
            at,
        )

    return call


def almost_platinum(add_player, add_payment, **columns) -> tuple[int, int]:
    """GoldenCog7 (en, US): $479.89 paid, VIP 3 Gold, buys crystals_huge for
    $49.99 five minutes before NOW. Returns the player and that payment."""
    player_id = add_player(
        **{
            "nickname": "GoldenCog7",
            "language": "en",
            "country": "US",
            "timezone": "America/New_York",
            "vip_level": 3,
            **columns,
        }
    )
    for day in range(1, 10):
        add_payment(player_id, f"2026-11-{day:02d} 18:00+00", "49.99", "crystals_huge")
    add_payment(player_id, "2026-11-20 18:00+00", "19.99", "crystals_large")
    add_payment(player_id, "2026-11-21 18:00+00", "9.99", "crystals_medium")
    payment_id = add_payment(
        player_id, NOW - timedelta(minutes=5), "49.99", "crystals_huge"
    )
    return player_id, payment_id


def set_up_the_sheet(conn) -> None:
    """`make n8n-setup` wrote the ids of the sheet: the texts carry a link."""
    conn.execute(
        "INSERT INTO app_settings (key, value) "
        "VALUES ('players_sheet_id', 'sheet-2'), ('players_vip_gid', '417')"
    )


def add_vip(conn, player_id: int, assigned_at, **columns) -> None:
    """A row of the VIP manager's list."""
    row = {
        "player_id": player_id,
        "manager": "Daria Ceban",
        "assigned_at": assigned_at,
        **columns,
    }
    names = ", ".join(row)
    values = ", ".join(f"%({name})s" for name in row)
    conn.execute(f"INSERT INTO vip_players ({names}) VALUES ({values})", row)


def add_whale_task(conn, player_id: int, created_at: datetime) -> None:
    """A whale-at-risk task, as the campaigns write it."""
    conn.execute(
        "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
        "language, body, created_at) "
        "VALUES (%s, 'whale_at_risk', %s, 'telegram_demo', 'en', 'Whale at risk', %s)",
        (player_id, created_at.isoformat(), created_at),
    )


def test_the_levels_tab_is_read_in_level_order(conn, vip_level_rows):
    bronze, _, gold, platinum = vip_level_rows
    tab = [
        platinum,
        {**gold, "From, $": "200.00", "Reward, crystals": "1 000"},
        {"Level": "", "Name": "", "From, $": "", "Reward, crystals": ""},
        {"Level": 2, "Name": " Silver ", "From, $": 50, "Reward, crystals": 300},
        bronze,
    ]
    levels = Jsonb(tab)
    assert rows(conn, "SELECT * FROM vip_levels_checked(%s)", levels) == [
        (1, "Bronze", Decimal("10"), 100),
        (2, "Silver", Decimal("50"), 300),
        (3, "Gold", Decimal("200"), 1000),
        (4, "Platinum", Decimal("500"), 3000),
    ]
    assert one(conn, "SELECT vip_top_level(%s)", levels) == 4
    assert one(conn, "SELECT vip_level_name(4, %s)", levels) == "4 Platinum"
    assert one(conn, "SELECT vip_level_name(0, %s)", levels) is None
    assert one(conn, "SELECT vip_reward(0, 2, %s)", levels) == 400  # Bronze + Silver


@pytest.mark.parametrize(
    "total, level",
    [("0", 0), ("9.99", 0), ("10", 1), ("499.99", 3), ("500", 4), ("5000", 4)],
)
def test_the_level_is_the_highest_one_the_total_reaches(
    conn, vip_level_rows, total, level
):
    query = "SELECT vip_level_for(%s::numeric, %s)"
    assert one(conn, query, total, Jsonb(vip_level_rows)) == level


@pytest.mark.parametrize(
    "row, cells, message",
    [
        (1, {"From, $": "fifty"}, 'VIP levels tab, level 2: "From, $" is not a number'),
        (1, {"From, $": ""}, 'VIP levels tab, level 2: "From, $" is not a number'),
        (1, {"Reward, crystals": "300.5"}, 'VIP levels tab, level 2: "Reward, crystals" is not a whole number'),
        (1, {"Name": " "}, 'VIP levels tab, level 2: "Name" is empty'),
        (1, {"Level": "two"}, 'VIP levels tab, row 2: "Level" is not a whole number'),
        (2, {"Level": "2"}, "VIP levels tab, level 2: the level is in the tab twice"),
        (3, {"From, $": "50"}, 'VIP levels tab, level 4: "From, $" must be more than at level 3'),
    ],
)  # fmt: skip
def test_a_mistake_in_the_levels_tab_names_the_level_and_the_column(
    conn, vip_level_rows, row, cells, message
):
    vip_level_rows[row].update(cells)
    with pytest.raises(psycopg.errors.RaiseException, match=re.escape(message)):
        one(conn, "SELECT vip_level_for(100, %s)", Jsonb(vip_level_rows))


def test_a_levels_tab_without_levels_is_a_mistake(conn):
    empty = [{"Level": "", "Name": "", "From, $": "", "Reward, crystals": ""}]
    with pytest.raises(
        psycopg.errors.RaiseException, match="VIP levels tab has no levels"
    ):
        one(conn, "SELECT vip_level_for(100, %s)", Jsonb(empty))


@pytest.mark.parametrize(
    "call",
    [
        "vip_level_for(100, %s::jsonb)",
        "vip_level_name(1, %s::jsonb)",
        "vip_top_level(%s::jsonb)",
        "vip_reward(0, 1, %s::jsonb)",
    ],
)
def test_a_broken_levels_tab_raises_nothing_in_a_branch_that_never_runs(conn, call):
    # The tab comes as a constant, as from an n8n query parameter: an IMMUTABLE
    # function would be evaluated while planning, even in this dead branch.
    query = f"SELECT CASE WHEN g > 100 THEN {call} END FROM generate_series(1, 3) AS g"
    assert rows(conn, query, "[]") == [(None,), (None,), (None,)]


def test_golden_cog_reaches_platinum(conn, add_player, add_payment, after_payment):
    golden, payment = almost_platinum(add_player, add_payment)
    add_payment(golden, NOW - timedelta(minutes=6), "49.99", status="failed")
    set_up_the_sheet(conn)
    assert after_payment(payment) == {
        "found": True,
        "changed": True,
        "player_id": golden,
        "nickname": "GoldenCog7",
        "old_level": 3,
        "new_level": 4,
        "level_name": "4 Platinum",
        "reward": 3000,
        "total": 529.88,
        "push": True,
        "new_vip": True,
        "manager_text": (
            "👑 New VIP · for Daria Ceban (VIP manager)\n"
            "GoldenCog7 · en · US reached VIP 4 Platinum: $529.88 paid in all\n"
            "Reward: 3000 crystals and a congratulation push (en)\n"
            "Please say hello within 2 days.\n"
            f"VIP players: {LINK}"
        ),
    }
    assert one(conn, "SELECT vip_level FROM players WHERE id = %s", golden) == 4
    assert rows(conn, HISTORY) == [(golden, NOW, 3, 4, 3000)]
    messages = (
        "SELECT player_id, campaign, cycle_key, channel, language, body, is_control, "
        "created_at FROM player_messages"
    )
    congratulation = (
        "Congratulations! Your new VIP level is 4 Platinum. Your reward: 3000 crystals."
    )
    assert rows(conn, messages) == [
        (golden, "vip_level_up", "level-4", "push", "en", congratulation, False, NOW)
    ]
    vip = (
        "SELECT player_id, manager, assigned_at, last_contact, notes, reminded_at "
        "FROM vip_players"
    )
    assert rows(conn, vip) == [(golden, "Daria Ceban", NOW, None, "", None)]


def test_the_same_payment_twice_changes_nothing_the_second_time(
    conn, add_player, add_payment, after_payment
):
    golden, payment = almost_platinum(add_player, add_payment)
    assert after_payment(payment)["changed"] is True
    assert after_payment(payment, NOW + timedelta(minutes=1)) == {
        "found": True,
        "changed": False,
        "player_id": golden,
        "nickname": "GoldenCog7",
        "level": 4,
        "total": 529.88,
    }
    written = conn.execute(
        "SELECT (SELECT count(*) FROM vip_history), "
        "(SELECT count(*) FROM player_messages), (SELECT count(*) FROM vip_players)"
    ).fetchone()
    assert written == (1, 1, 1)


def test_two_webhooks_of_one_player_wait_for_each_other(
    conn, db_url, add_player, add_payment, tabs
):
    golden, payment = almost_platinum(add_player, add_payment)
    failed = add_payment(golden, NOW - timedelta(minutes=6), "49.99", status="failed")
    conn.commit()  # the game saves its payments before it reports them
    query = "SELECT vip_after_payment(%s, %s, %s, %s, %s)"
    tab_args = (Jsonb(tabs.levels), Jsonb(tabs.campaigns), Jsonb(tabs.settings), NOW)
    # The webhook of the failed attempt has not finished: it holds the player.
    first = one(conn, query, failed, *tab_args)
    assert first["reason"] == "the payment is failed"
    with connect(db_url) as other:
        other.execute("SET lock_timeout = '50ms'")
        other.commit()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            other.execute(query, (payment, *tab_args))
        other.rollback()
        conn.commit()  # the first webhook is done, so the second one goes on
        second = other.execute(query, (payment, *tab_args)).fetchone()[0]
        assert (second["changed"], second["new_level"]) == (True, 4)


def test_a_jump_over_a_level_pays_both_rewards_in_one_change(
    conn, add_player, add_payment, after_payment
):
    cog = add_player(
        nickname="IronCog", language="ru", country="KZ", timezone="Asia/Almaty"
    )
    add_payment(cog, "2026-12-01 10:00+00", "1.99", "starter_pack")
    payment = add_payment(cog, NOW, "49.99", "crystals_huge")
    assert after_payment(payment) == {
        "found": True,
        "changed": True,
        "player_id": cog,
        "nickname": "IronCog",
        "old_level": 0,
        "new_level": 2,
        "level_name": "2 Silver",
        "reward": 400,
        "total": 51.98,
        "push": True,
        "new_vip": False,  # below the top level: no VIP manager
        "manager_text": None,
    }
    history = "SELECT old_level, new_level, reward_crystals FROM vip_history"
    assert rows(conn, history) == [(0, 2, 400)]
    assert rows(conn, "SELECT cycle_key, channel, body FROM player_messages") == [
        (
            "level-2",
            "push",
            "Поздравляем! Ваш новый VIP-уровень — 2 Silver. Награда: 400 кристаллов.",
        )
    ]
    assert one(conn, "SELECT count(*) FROM vip_players") == 0


@pytest.mark.parametrize("status", ["failed", "refunded"])
def test_a_payment_that_did_not_go_through_changes_nothing(
    conn, add_player, add_payment, after_payment, status
):
    player_id = add_player(vip_level=1)
    add_payment(player_id, "2026-12-01 10:00+00", "19.99")
    attempt = add_payment(player_id, NOW, "49.99", status=status)
    assert after_payment(attempt) == {
        "found": True,
        "changed": False,
        "player_id": player_id,
        "level": 1,
        "reason": f"the payment is {status}",
    }
    assert one(conn, "SELECT vip_level FROM players") == 1
    assert one(conn, "SELECT count(*) FROM vip_history") == 0


def test_an_unknown_payment_is_not_found(after_payment):
    assert after_payment(424242) == {
        "found": False,
        "changed": False,
        "payment_id": 424242,
    }


def test_with_pushes_off_the_congratulation_is_recorded_not_sent(
    conn, add_player, add_payment, after_payment
):
    _, payment = almost_platinum(add_player, add_payment, push_enabled=False)
    result = after_payment(payment)
    assert (result["changed"], result["push"], result["new_vip"]) == (True, False, True)
    assert result["manager_text"] == (
        "👑 New VIP · for Daria Ceban (VIP manager)\n"
        "GoldenCog7 · en · US reached VIP 4 Platinum: $529.88 paid in all\n"
        "Reward: 3000 crystals (no push: the player turned pushes off)\n"
        "Please say hello within 2 days."
    )  # no link: the sheet is not set up yet
    recorded = "SELECT cycle_key, channel, is_control FROM player_messages"
    assert rows(conn, recorded) == [("level-4", "none", False)]


def test_with_the_campaign_off_there_is_no_congratulation(
    conn, add_player, add_payment, tabs, after_payment
):
    golden, payment = almost_platinum(add_player, add_payment)
    tabs.campaigns[3]["Enabled"] = "no"
    tabs.settings[4]["Value"] = "Ion Rusu"  # vip_manager
    tabs.settings[6]["Value"] = "1"  # vip_contact_days
    result = after_payment(payment)
    assert (result["changed"], result["push"], result["new_vip"]) == (True, False, True)
    assert result["manager_text"] == (
        "👑 New VIP · for Ion Rusu (VIP manager)\n"
        "GoldenCog7 · en · US reached VIP 4 Platinum: $529.88 paid in all\n"
        "Reward: 3000 crystals (no push: the vip_level_up campaign is off)\n"
        "Please say hello within 1 day."
    )
    assert one(conn, "SELECT count(*) FROM player_messages") == 0
    assert one(conn, "SELECT count(*) FROM vip_history") == 1
    assert one(conn, "SELECT manager FROM vip_players") == "Ion Rusu"


def test_a_player_already_in_the_vip_list_is_not_a_new_vip(
    conn, add_player, add_payment, after_payment
):
    golden, payment = almost_platinum(add_player, add_payment)
    # A whale-at-risk task put them on the list three days ago.
    add_vip(conn, golden, NOW - timedelta(days=3))
    result = after_payment(payment)
    assert (result["new_level"], result["new_vip"]) == (4, False)
    assert result["manager_text"] is None
    assigned = one(conn, "SELECT assigned_at FROM vip_players")
    assert assigned == NOW - timedelta(days=3)


def test_missed_level_ups_come_with_the_latest_successful_payment(
    conn, add_player, add_payment, vip_level_rows
):
    behind = add_player(nickname="CopperKnight12")  # $24.98 paid, still level 0
    latest = add_payment(behind, "2026-12-02 10:00+00", "19.99")
    add_payment(behind, "2026-12-01 10:00+00", "4.99")  # recorded later, paid earlier
    add_payment(behind, "2026-12-03 10:00+00", "49.99", status="failed")
    up_to_date = add_player(nickname="SteamBaron", vip_level=2)  # $59.98: level 2
    add_payment(up_to_date, "2026-12-01 10:00+00", "9.99")
    add_payment(up_to_date, "2026-12-02 10:00+00", "49.99")
    far_behind = add_player(nickname="RoyalForge", vip_level=1)  # $599.88: level 4
    same_moment = [
        add_payment(far_behind, "2026-12-05 10:00+00", "49.99") for _ in range(12)
    ]
    ahead = add_player(nickname="OldGold", vip_level=3)  # levels never go down
    add_payment(ahead, "2026-12-01 10:00+00", "9.99")
    add_player(nickname="QuietGear")  # never paid
    missed = "SELECT * FROM vip_missed_level_ups(%s)"
    assert rows(conn, missed, Jsonb(vip_level_rows)) == [
        (behind, latest, 0, 1),
        (far_behind, same_moment[-1], 1, 4),  # same paid_at: the higher id
    ]


def test_the_vip_tab_row_has_every_column_in_order(
    conn, add_player, add_payment, add_sessions, add_segment
):
    golden, _ = almost_platinum(add_player, add_payment, vip_level=4)
    add_vip(conn, golden, NOW - timedelta(minutes=5))
    brass = add_player(
        nickname="BrassDuke",
        language="ru",
        country="KZ",
        timezone="Asia/Almaty",
        vip_level=4,
    )
    add_payment(brass, "2026-10-15 10:00+00", "500.00")
    add_payment(brass, "2026-11-21 08:59+00", "307.60")  # a minute before the 30 days
    add_payment(brass, "2026-11-21 09:00+00", "200.00")  # the first moment of them
    add_payment(brass, "2026-12-15 10:00+00", "112.40")
    add_payment(brass, "2026-12-16 10:00+00", "49.99", status="failed")
    add_sessions(brass, "2026-12-14 18:00+00", "2026-12-15 10:30+00")
    add_segment(brass, "2026-12-20", value_tier="whale", churn_risk="medium")
    add_segment(brass, "2026-12-21", "at_risk", "whale", "high")
    add_vip(
        conn,
        brass,
        "2026-12-18 22:30+00",  # 00:30 on Dec 19, studio time
        last_contact=date(2026, 12, 19),
        notes="Prefers Telegram",
    )
    add_whale_task(conn, brass, utc("2026-12-20 05:00"))
    tab = [row for (row,) in rows(conn, "SELECT * FROM vip_players_rows(%s)", NOW)]
    assert [list(row) for row in tab] == [VIP_TAB_HEADERS, VIP_TAB_HEADERS]
    assert tab == [
        {
            "Player ID": brass,
            "Nickname": "BrassDuke",
            "Language": "ru",
            "Country": "KZ",
            "Level": 4,
            "Paid in all, $": 1120.00,
            "Paid in 30 days, $": 312.40,
            "Last login": "2026-12-15 12:30",
            "Churn risk": "high",
            "Manager": "Daria Ceban",
            "VIP since": "2026-12-19",
            "Last contact": "2026-12-19",
            "Notes": "Prefers Telegram",
            "Open task": "Whale at risk since 2026-12-20",
        },
        {
            "Player ID": golden,
            "Nickname": "GoldenCog7",
            "Language": "en",
            "Country": "US",
            "Level": 4,
            "Paid in all, $": 529.88,
            "Paid in 30 days, $": 59.98,
            "Last login": "",
            "Churn risk": "",
            "Manager": "Daria Ceban",
            "VIP since": "2026-12-21",
            "Last contact": "",
            "Notes": "",
            "Open task": "",
        },
    ]


def test_an_open_task_closes_with_a_contact_on_or_after_its_day(conn, add_player):
    task_at = utc("2026-12-19 23:30")  # 01:30 on Dec 20, studio time
    contacts = {
        "IronWolf3": None,
        "BrassDuke": date(2026, 12, 19),  # before the task
        "GoldenCog7": date(2026, 12, 20),  # on its day
        "SteamBaron": date(2026, 12, 21),  # after it
    }
    for nickname, contact in contacts.items():
        player_id = add_player(nickname=nickname)
        add_vip(conn, player_id, NOW - timedelta(days=9), last_contact=contact)
        add_whale_task(conn, player_id, task_at - timedelta(days=7))  # an older one
        add_whale_task(conn, player_id, task_at)
    add_vip(conn, add_player(nickname="QuietGear"), NOW - timedelta(days=9))
    tab = rows(conn, "SELECT * FROM vip_players_rows(%s)", NOW)
    assert {row["Nickname"]: row["Open task"] for (row,) in tab} == {
        "IronWolf3": "Whale at risk since 2026-12-20",
        "BrassDuke": "Whale at risk since 2026-12-20",
        "GoldenCog7": "",
        "SteamBaron": "",
        "QuietGear": "",  # never a task
    }


def sync(conn, tab_rows: list[dict]) -> dict:
    return one(conn, "SELECT vip_sync_contacts(%s)", Jsonb(tab_rows))


@pytest.mark.parametrize(
    "cell, contact",
    [
        ("2026-12-20", date(2026, 12, 20)),
        ("2026-12-20 14:30", date(2026, 12, 20)),
        ("2026-12-20T14:30:00", date(2026, 12, 20)),
        (" 20.12.2026 ", date(2026, 12, 20)),
        ("20.12.2026 14:30:00", date(2026, 12, 20)),
        (46376, date(2026, 12, 20)),  # a Sheets serial date
        (46376.6, date(2026, 12, 20)),  # with a time of day
        ("", None),  # cleared
    ],
)
def test_a_contact_date_comes_in_any_form_the_sheet_gives(
    conn, add_player, cell, contact
):
    golden = add_player(nickname="GoldenCog7")
    add_vip(conn, golden, NOW - timedelta(days=30), last_contact=date(2026, 12, 1))
    row = {
        "Player ID": golden,
        "Nickname": "GoldenCog7",
        "Last contact": cell,
        "Notes": "Called, all good",
    }
    assert sync(conn, [row]) == {"updated": 1, "ignored": 0}
    stored = conn.execute("SELECT last_contact, notes FROM vip_players").fetchone()
    assert stored == (contact, "Called, all good")


@pytest.mark.parametrize(
    "cell",
    [
        20122026,  # a date typed without dots: as a serial number, the year 56992
        2,  # 1900-01-01
        "1999-12-31",
        "2100-01-01",
        "01.01.1999",
    ],
)
def test_a_contact_date_outside_reason_is_ignored(conn, add_player, cell):
    golden = add_player(nickname="GoldenCog7")
    add_vip(conn, golden, NOW - timedelta(days=30), last_contact=date(2026, 12, 1))
    row = {"Player ID": golden, "Nickname": "GoldenCog7", "Last contact": cell}
    assert sync(conn, [row]) == {"updated": 0, "ignored": 1}
    assert one(conn, "SELECT last_contact FROM vip_players") == date(2026, 12, 1)


@pytest.mark.parametrize("column", ["Note", "Contacted", "Comment", "col_15"])
def test_an_unknown_column_stops_the_sync_before_anything_is_lost(
    conn, add_player, column
):
    # n8n leaves out the keys of empty cells, so a renamed "Notes" header would
    # make every note look empty and wipe them all: the sync refuses instead.
    golden = add_player(nickname="GoldenCog7")
    add_vip(conn, golden, NOW - timedelta(days=30), last_contact=date(2026, 12, 1))
    conn.execute("UPDATE vip_players SET notes = 'Prefers Telegram'")
    row = {"Player ID": golden, "Nickname": "GoldenCog7", column: "Prefers Telegram"}
    with pytest.raises(
        psycopg.errors.RaiseException,
        match=f'VIP players tab: unknown column "{column}"',
    ):
        sync(conn, [row])


def test_every_column_of_the_tab_is_known(conn, add_player):
    golden = add_player(nickname="GoldenCog7")
    add_vip(conn, golden, NOW - timedelta(days=30))
    row = {header: "" for header in VIP_TAB_HEADERS}
    row.update(
        {"Player ID": golden, "Nickname": "GoldenCog7", "Last contact": "2026-12-20"}
    )
    row["row_number"] = 2  # n8n adds the row's number in the sheet
    assert sync(conn, [row]) == {"updated": 1, "ignored": 0}


@pytest.mark.parametrize("cell", ["12/21/2026", "today", 20122026])
def test_a_bad_contact_date_keeps_the_note_and_the_old_date(conn, add_player, cell):
    # The manager's note survives a date the sync cannot read; the old date
    # stays and comes back into the tab, so she sees hers was not taken.
    golden = add_player(nickname="GoldenCog7")
    add_vip(conn, golden, NOW - timedelta(days=30), last_contact=date(2026, 12, 1))
    row = {
        "Player ID": golden,
        "Nickname": "GoldenCog7",
        "Last contact": cell,
        "Notes": "Called, promised a gift",
    }
    assert sync(conn, [row]) == {"updated": 1, "ignored": 1}
    stored = conn.execute("SELECT last_contact, notes FROM vip_players").fetchone()
    assert stored == (date(2026, 12, 1), "Called, promised a gift")


def test_rows_that_do_not_fit_the_list_are_ignored(conn, add_player):
    golden = add_player(nickname="GoldenCog7")
    brass = add_player(nickname="BrassDuke")
    stranger = add_player(nickname="QuietGear")  # not in the VIP list
    add_vip(conn, golden, NOW - timedelta(days=3))
    add_vip(conn, brass, NOW - timedelta(days=3), notes="Prefers Telegram")

    def row(player_id, nickname, contact="2026-12-20", notes="Prefers Telegram"):
        return {
            "Player ID": player_id,
            "Nickname": nickname,
            "Last contact": contact,
            "Notes": notes,
        }

    tab = [
        row(f" {golden} ", "GoldenCog7", notes="  Called twice  "),  # an id as text
        row(brass, "BrassDuke", contact=""),  # as it is: neither updated nor ignored
        row(stranger, "QuietGear"),
        row(999999, "GhostKnight"),
        row(brass, "IronWolf3"),  # a row of an older history
        row(brass, "BrassDuke", contact="yesterday"),
        row(brass, "BrassDuke", contact="31.02.2026"),
        row(brass, "BrassDuke", contact="12/20/2026"),
        {"Player ID": "", "Nickname": "", "Last contact": "", "Notes": ""},
    ]
    assert sync(conn, tab) == {"updated": 1, "ignored": 7}
    stored = "SELECT player_id, last_contact, notes FROM vip_players ORDER BY player_id"
    assert rows(conn, stored) == [
        (golden, date(2026, 12, 20), "  Called twice  "),
        (brass, None, "Prefers Telegram"),
    ]


def test_a_new_vip_without_a_contact_is_reminded_once(
    conn, add_player, player_settings
):
    golden = add_player(nickname="GoldenCog7", vip_level=4)
    add_vip(conn, golden, NOW - timedelta(days=2))
    set_up_the_sheet(conn)

    def due(at: datetime) -> list[tuple]:
        query = "SELECT * FROM vip_reminders_due(%s, %s)"
        return rows(conn, query, at, Jsonb(player_settings))

    assert due(NOW - timedelta(minutes=1)) == []  # 1 day 23:59 since assigned
    assert due(NOW) == [
        (
            golden,
            "Daria Ceban",
            "⏰ VIP reminder · for Daria Ceban (VIP manager)\n"
            "GoldenCog7 (VIP level 4) has had no contact for 2 days.\n"
            f"VIP players: {LINK}",
        )
    ]
    [(_, _, later)] = due(NOW + timedelta(days=1, hours=5))
    assert later.splitlines()[1] == (
        "GoldenCog7 (VIP level 4) has had no contact for 3 days."
    )
    mark = "SELECT mark_vip_reminded(%s, %s)"
    assert one(conn, mark, [golden], NOW) == 1
    assert one(conn, mark, [golden], NOW + timedelta(hours=1)) == 0  # the date stays
    assert one(conn, "SELECT reminded_at FROM vip_players") == NOW
    assert due(NOW + timedelta(days=5)) == []


def test_a_contacted_vip_is_not_reminded_and_the_text_names_their_manager(
    conn, add_player, player_settings
):
    contacted = add_player(nickname="BrassDuke", vip_level=4)
    add_vip(conn, contacted, NOW - timedelta(days=5), last_contact=date(2026, 12, 17))
    handed_over = add_player(nickname="IronWolf3", vip_level=4)
    add_vip(conn, handed_over, NOW - timedelta(days=2), manager="Ion Rusu")
    query = "SELECT * FROM vip_reminders_due(%s, %s)"
    assert rows(conn, query, NOW, Jsonb(player_settings)) == [
        (
            handed_over,
            "Ion Rusu",
            "⏰ VIP reminder · for Ion Rusu (VIP manager)\n"
            "IronWolf3 (VIP level 4) has had no contact for 2 days.",
        )
    ]


def test_days_do_not_depend_on_the_session_time_zone(
    conn, add_player, add_payment, player_settings
):
    # Summer time ends in Chisinau on Oct 25, so that day is 25 hours long
    # there. The 30 days of the tab and the 2 days of the reminder are days of
    # 24 hours in any session time zone.
    conn.execute("SET TIME ZONE 'Europe/Chisinau'")
    at = utc("2026-10-26 12:00")
    golden = add_player(nickname="GoldenCog7", vip_level=4)
    add_vip(conn, golden, at - timedelta(hours=48))
    add_payment(golden, at - timedelta(days=30, minutes=30), "49.99")
    paid = one(conn, "SELECT * FROM vip_players_rows(%s)", at)["Paid in 30 days, $"]
    assert paid == 0
    query = "SELECT player_id FROM vip_reminders_due(%s, %s)"
    assert rows(conn, query, at, Jsonb(player_settings)) == [(golden,)]


def crafted_history(conn, add_player, add_payment) -> SimpleNamespace:
    """Players with their payments, as the game history has them, and one
    Platinum player the webhook has already handled."""
    steam = add_player(nickname="SteamBaron")  # $6.98: no level
    add_payment(steam, "2026-12-01 10:00+00", "4.99")
    add_payment(steam, "2026-12-02 10:00+00", "1.99")
    add_payment(steam, END, "4.99")  # at the end: after the history
    copper = add_player(nickname="CopperKnight12")  # Bronze on Dec 3
    add_payment(copper, "2026-12-01 10:00+00", "4.99")
    add_payment(copper, "2026-12-03 10:00+00", "9.99")
    add_payment(copper, "2026-12-04 10:00+00", "49.99", status="failed")
    royal = add_player(nickname="RoyalForge")  # 0 -> 2 -> 3 -> 4 in November
    add_payment(royal, "2026-11-01 10:00+00", "1.99")
    for day in range(2, 12):
        add_payment(royal, f"2026-11-{day:02d} 10:00+00", "49.99")
    add_payment(royal, "2026-11-20 10:00+00", "49.99")  # Platinum already
    golden = add_player(nickname="GoldenCog7", vip_level=3)  # Gold since November
    for day in range(1, 10):
        add_payment(golden, f"2026-11-{day:02d} 18:00+00", "49.99")
    add_payment(golden, "2026-11-20 18:00+00", "19.99")
    add_payment(golden, "2026-11-21 18:00+00", "9.99")
    add_payment(golden, "2026-12-20 12:00+00", "49.99")  # Platinum half a day ago
    brass = add_player(nickname="BrassDuke", vip_level=4)
    add_payment(brass, "2026-12-10 10:00+00", "600.00")
    add_vip(conn, brass, "2026-12-10 10:00+00", last_contact=date(2026, 12, 11))
    return SimpleNamespace(
        steam=steam, copper=copper, royal=royal, golden=golden, brass=brass
    )


def backfill(conn, tabs, at: datetime = END) -> dict:
    query = "SELECT vip_backfill(%s, %s, %s)"
    return one(conn, query, Jsonb(tabs.levels), Jsonb(tabs.settings), at)


def test_vip_backfill_replays_each_crossing_without_messages(
    conn, add_player, add_payment, tabs
):
    h = crafted_history(conn, add_player, add_payment)
    assert backfill(conn, tabs) == {
        "players": 3,
        "level_ups": 5,
        "by_level": {"1": 4, "2": 3, "3": 3, "4": 3},
        "vip_players": 3,
    }
    assert rows(conn, HISTORY) == [
        (h.copper, utc("2026-12-03 10:00"), 0, 1, 100),
        (h.royal, utc("2026-11-02 10:00"), 0, 2, 400),
        (h.royal, utc("2026-11-05 10:00"), 2, 3, 1000),
        (h.royal, utc("2026-11-11 10:00"), 3, 4, 3000),
        (h.golden, utc("2026-12-20 12:00"), 3, 4, 3000),
    ]
    levels = "SELECT nickname, vip_level FROM players ORDER BY id"
    assert rows(conn, levels) == [
        ("SteamBaron", 0),
        ("CopperKnight12", 1),
        ("RoyalForge", 4),
        ("GoldenCog7", 4),
        ("BrassDuke", 4),
    ]
    vip = (
        "SELECT player_id, manager, assigned_at, last_contact, reminded_at "
        "FROM vip_players ORDER BY player_id"
    )
    assert rows(conn, vip) == [
        # the reminder would have come two days later: it is taken as sent
        (
            h.royal,
            "Daria Ceban",
            utc("2026-11-11 10:00"),
            None,
            utc("2026-11-13 10:00"),
        ),
        # the two days are not over yet: the reminder is still to come
        (h.golden, "Daria Ceban", utc("2026-12-20 12:00"), None, None),
        (h.brass, "Daria Ceban", utc("2026-12-10 10:00"), date(2026, 12, 11), None),
    ]
    assert one(conn, "SELECT count(*) FROM player_messages") == 0


def test_vip_backfill_twice_changes_nothing_and_later_adds_only_new_crossings(
    conn, add_player, add_payment, tabs
):
    h = crafted_history(conn, add_player, add_payment)
    first = backfill(conn, tabs)
    assert backfill(conn, tabs) == {**first, "players": 0, "level_ups": 0}
    assert one(conn, "SELECT count(*) FROM vip_history") == 5
    add_payment(h.copper, "2026-12-21 10:00+00", "49.99")  # a day of live play
    assert backfill(conn, tabs, END + timedelta(days=1)) == {
        "players": 2,
        "level_ups": 2,
        "by_level": {"1": 5, "2": 4, "3": 3, "4": 3},
        "vip_players": 3,
    }
    since = (
        "SELECT player_id, changed_at, old_level, new_level, reward_crystals "
        "FROM vip_history WHERE changed_at >= %s ORDER BY player_id"
    )
    assert rows(conn, since, END) == [
        (h.steam, END, 0, 1, 100),  # the payment at the old end counts now
        (h.copper, utc("2026-12-21 10:00"), 1, 2, 300),
    ]


def test_n8n_app_runs_the_vip_functions(conn, add_player, add_payment, tabs):
    golden, payment = almost_platinum(add_player, add_payment)
    behind = add_player(nickname="CopperKnight12")
    add_payment(behind, "2026-12-01 10:00+00", "19.99")
    levels, settings = Jsonb(tabs.levels), Jsonb(tabs.settings)
    conn.execute("SET ROLE n8n_app")
    missed = "SELECT player_id, due_level FROM vip_missed_level_ups(%s)"
    assert rows(conn, missed, levels) == [(golden, 4), (behind, 1)]
    # n8n calls it without p_at: the level changes at now()
    result = one(
        conn,
        "SELECT vip_after_payment(%s, %s, %s, %s)",
        payment,
        levels,
        Jsonb(tabs.campaigns),
        settings,
    )
    assert (result["changed"], result["new_vip"]) == (True, True)
    [(row,)] = rows(conn, "SELECT * FROM vip_players_rows()")
    assert row["Nickname"] == "GoldenCog7"
    contact = {
        "Player ID": golden,
        "Nickname": "GoldenCog7",
        "Last contact": "2026-12-21",
        "Notes": "Said hello",
    }
    assert sync(conn, [contact]) == {"updated": 1, "ignored": 0}
    due = "SELECT * FROM vip_reminders_due(now() + interval '3 days', %s)"
    assert rows(conn, due, settings) == []  # contacted
    assert one(conn, "SELECT mark_vip_reminded(%s)", [golden]) == 1
