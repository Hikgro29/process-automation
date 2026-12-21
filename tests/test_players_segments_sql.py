"""The nightly recalculation in SQL: fresh data, stage, value, RFM and churn risk."""

from datetime import date, datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

NOW = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)  # 03:00 in Chisinau
DAY = date(2026, 12, 21)  # the studio day of NOW
NO_RFM = {"r_score": None, "f_score": None, "m_score": None, "rfm_group": None}


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def ago(days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
    return NOW - timedelta(days=days, hours=hours, minutes=minutes)


def recalculate(conn, settings: list[dict], at: datetime = NOW) -> dict:
    return one(conn, "SELECT recalculate_segments(%s, %s)", at, Jsonb(settings))


def segments(conn, day: date = DAY) -> dict[str, dict]:
    """The segment rows of a day, by the player's nickname."""
    cursor = conn.cursor(row_factory=dict_row)
    rows = cursor.execute(
        "SELECT p.nickname, s.stage, s.value_tier, s.churn_risk, "
        "s.r_score, s.f_score, s.m_score, s.rfm_group "
        "FROM player_segments AS s JOIN players AS p ON p.id = s.player_id "
        "WHERE s.segment_date = %s",
        (day,),
    ).fetchall()
    return {row.pop("nickname"): row for row in rows}


def rfm(conn) -> dict[str, tuple]:
    """(R, F, M, group) of each player of the day."""
    return {
        name: (row["r_score"], row["f_score"], row["m_score"], row["rfm_group"])
        for name, row in segments(conn).items()
    }


def rusty_raven(add_player, add_sessions) -> int:
    """Registered 40 days ago, played every day, gone for the last 15 days."""
    raven = add_player(nickname="RustyRaven", registered_at=ago(40))
    add_sessions(raven, *(ago(days, hours=2) for days in range(15, 40)))
    return raven


def brass_duke(add_player, add_sessions, add_payment) -> int:
    """A whale who played twice a day for 5 weeks and has been gone for 6 days."""
    duke = add_player(
        nickname="BrassDuke",
        language="ru",
        country="KZ",
        timezone="Asia/Almaty",
        registered_at=ago(60),
    )
    sessions = (ago(days, hours=hours) for days in range(6, 41) for hours in (2, 8))
    add_sessions(duke, *sessions)
    add_payment(duke, ago(9), "156.20")
    add_payment(duke, ago(23), "156.20")  # $312.40 in the last 30 days
    return duke


def test_rusty_raven_sleeps(conn, add_player, add_sessions, player_settings):
    rusty_raven(add_player, add_sessions)
    recalculate(conn, player_settings)
    # 15 days away: sleeping, whatever the risk. The risk is high anyway: no
    # session in the last 7 days against 5 in a usual week before them, and
    # 15 days away against a usual gap of 1 day.
    assert segments(conn)["RustyRaven"] == {
        "stage": "sleeping",
        "value_tier": "non_payer",
        "churn_risk": "high",
        **NO_RFM,
    }


def test_brass_duke_is_a_whale_at_risk(
    conn, add_player, add_sessions, add_payment, player_settings
):
    brass_duke(add_player, add_sessions, add_payment)
    recalculate(conn, player_settings)
    row = segments(conn)["BrassDuke"]
    # Drop: 2 sessions in the last 7 days, 56 in the 28 days before them, so
    # 14 in a usual week, and 2 < 14 / 2. Gap: he played every day, so his
    # usual gap is 1 day, and 6 days away > 3. Two signals: high.
    assert (row["stage"], row["value_tier"], row["churn_risk"]) == (
        "at_risk",
        "whale",
        "high",
    )


@pytest.mark.parametrize("before, last_week", [(8, 1), (24, 3), (32, 4)])
def test_exactly_half_is_never_a_drop(
    conn, add_player, add_sessions, player_settings, before, last_week
):
    # 8 sessions in the 28 days before the last week are 2 a week, and 1 now
    # is exactly half: no drop. Dividing first, 8 / 28 * 7 gives
    # 2.00000000000000000003 in numeric, and 1 looked like less than half.
    player = add_player(nickname="HalfAgain", registered_at=ago(60))
    spread = (ago(7 + 28 * (i + 0.5) / before) for i in range(before))
    recent = (ago(days, hours=2) for days in (1, 3, 5, 6)[:last_week])
    add_sessions(player, *spread, *recent)
    recalculate(conn, player_settings)
    # The last session was a day ago: no gap signal either.
    assert segments(conn)["HalfAgain"]["churn_risk"] == "low"


def test_one_signal_is_medium_and_none_is_low(
    conn, add_player, add_sessions, player_settings
):
    def player(nickname: str, registered_days_ago: int, *sessions: datetime) -> None:
        add_sessions(
            add_player(nickname=nickname, registered_at=ago(registered_days_ago)),
            *sessions,
        )

    twice_a_day = [ago(days, hours=h) for days in range(7, 35) for h in (2, 8)]
    # Twice a day for 4 weeks: 14 sessions in a usual week. Then 3 in the
    # last 7 days, the last one yesterday: 3 < 14 / 2 is a drop, and no gap.
    player("DropOnly", 60, *twice_a_day, *(ago(days, hours=2) for days in (5, 3, 1)))
    # The same 4 weeks, then 7 sessions, exactly half: no drop.
    last_week = [ago(4, hours=2)] + [ago(d, hours=h) for d in (3, 2, 1) for h in (2, 8)]
    player("ExactlyHalf", 60, *twice_a_day, *last_week)
    # Every other day, with one 10-day break: the median gap is 2 days (an
    # average would be 2.6), and he has been away 5 days > 2 x 2: a gap. No
    # drop: 2 sessions in the last 7 days, 10 in the 28 before (2.5 a week).
    every_other_day = (34, 32, 30, 28, 26, 24, 14, 12, 10, 8, 6, 5)
    player("GapOnly", 60, *(ago(days, hours=2) for days in every_other_day))
    # Every day, away for 2.5 days: more than two usual gaps, but a gap
    # signal needs 3 days at least.
    player("ShortBreak", 60, *(ago(days, hours=12) for days in range(2, 35)))
    # Registered 20 days ago: his usual week comes from the 13 days before
    # the last 7 (13 sessions: 7 a week), so 2 sessions now are a drop.
    player("YoungDrop", 20, *(ago(days, hours=2) for days in (*range(7, 20), 2, 1)))
    # Registered 10 days ago, 3 sessions a day at first, one a day since:
    # 3 days before the last 7 say nothing about his usual week.
    busy_start = [ago(days, hours=h) for days in (9, 8, 7) for h in (2, 8, 14)]
    player("YoungBusy", 10, *busy_start, *(ago(days, hours=2) for days in range(1, 7)))
    recalculate(conn, player_settings)
    rows = segments(conn)
    assert {name: row["churn_risk"] for name, row in rows.items()} == {
        "DropOnly": "medium",
        "ExactlyHalf": "low",
        "GapOnly": "medium",
        "ShortBreak": "low",
        "YoungDrop": "medium",
        "YoungBusy": "low",
    }
    assert {row["stage"] for row in rows.values()} == {"active"}


def test_a_player_is_new_for_7_days(conn, add_player, add_sessions, player_settings):
    newbie = add_player(nickname="TinkerTot", registered_at=ago(3))
    add_sessions(newbie, ago(3), ago(1))
    # Exactly 7 days: not new any more. He played every day since: low risk.
    week_old = add_player(nickname="CogSprout", registered_at=ago(7))
    add_sessions(week_old, *(ago(days, hours=2) for days in range(1, 7)))
    recalculate(conn, player_settings)
    rows = segments(conn)
    assert rows["TinkerTot"] == {
        "stage": "new",
        "value_tier": "non_payer",
        "churn_risk": None,  # a new player is not compared with himself yet
        **NO_RFM,
    }
    assert (rows["CogSprout"]["stage"], rows["CogSprout"]["churn_risk"]) == (
        "active",
        "low",
    )


def test_days_without_playing_set_the_stage(
    conn, add_player, add_sessions, player_settings
):
    def weekly(nickname: str, away: timedelta) -> None:
        """Plays once a week; the last time `away` before NOW."""
        player = add_player(nickname=nickname, registered_at=ago(60))
        add_sessions(player, *(NOW - away - timedelta(weeks=k) for k in range(4)))

    weekly("Away13", timedelta(days=13))
    weekly("Away13d23h59m", timedelta(days=14, minutes=-1))
    weekly("Away14", timedelta(days=14))
    weekly("Away29", timedelta(days=29))
    weekly("Away30", timedelta(days=30))
    add_player(nickname="NeverPlayed", registered_at=ago(20))  # 20 days since sign-up
    recalculate(conn, player_settings)
    rows = segments(conn)
    assert {name: row["stage"] for name, row in rows.items()} == {
        "Away13": "active",
        "Away13d23h59m": "active",
        "Away14": "sleeping",
        "Away29": "sleeping",
        "Away30": "churned",
        "NeverPlayed": "sleeping",
    }
    # A weekly player's usual gap is 7 days: 13 and 14 days away are not more
    # than two of them, and the empty last week is a drop: medium. At 29 days
    # his one session in 35 days gives a drop and a gap: high, and a sleeping
    # player keeps it. At 30 days he is churned: no risk any more.
    risks = {
        name: rows[name]["churn_risk"]
        for name in ("Away13", "Away14", "Away29", "Away30")
    }
    assert risks == {
        "Away13": "medium",
        "Away14": "medium",
        "Away29": "high",
        "Away30": None,
    }


def test_a_whale_paid_the_settings_amount_in_30_days(
    conn, add_player, add_payment, player_settings
):
    add_payment(add_player(nickname="Paid100"), ago(5), "100.00")
    add_payment(add_player(nickname="Paid99.99"), ago(5), "99.99")
    edge = add_player(nickname="HalfOf30DaysAgo")
    add_payment(edge, ago(30), "50.00")  # exactly 30 days ago: counts
    add_payment(edge, ago(1), "50.00")
    late = add_player(nickname="BigOne31DaysAgo")
    add_payment(late, ago(31), "500.00")  # 31 days ago: does not count
    add_payment(late, ago(1), "9.99")
    unlucky = add_player(nickname="FailedAndRefunded")
    add_payment(unlucky, ago(1), "500.00", status="failed")
    add_payment(unlucky, ago(2), "500.00", status="refunded")
    add_player(nickname="NeverPaid")
    recalculate(conn, player_settings)
    assert {name: row["value_tier"] for name, row in segments(conn).items()} == {
        "Paid100": "whale",
        "Paid99.99": "payer",
        "HalfOf30DaysAgo": "whale",
        "BigOne31DaysAgo": "payer",
        "FailedAndRefunded": "non_payer",
        "NeverPaid": "non_payer",
    }
    player_settings[0]["Value"] = "99.99"  # whale_usd_30d in the Settings tab
    recalculate(conn, player_settings)
    assert segments(conn)["Paid99.99"]["value_tier"] == "whale"


def test_rfm_scores_rank_the_payers(conn, add_player, add_payment, player_settings):
    def payer(nickname: str, amount: str, *days_ago: int) -> None:
        player = add_player(nickname=nickname)
        for days in days_ago:
            add_payment(player, ago(days), amount)

    # Days since the last payment, payments and money in 90 days:
    payer("SwiftTinker", "49.99", 1)  # 1 day, 1, $49.99
    payer("GoldenCog", "49.99", 5, 15, 25, 35)  # 5 days, 4, $199.96 (a whale)
    payer("IronForge", "4.99", 20, 30, 40, 50, 60)  # 20 days, 5, $24.95
    payer("ShadowSpring", "1.99", 40, 80)  # 40 days, 2, $3.98
    payer("SilentBaron", "9.99", 60, 70, 80)  # 60 days, 3, $29.97
    add_player(nickname="RustyRaven")  # never paid
    recalculate(conn, player_settings)
    # Five payers with different values: percent_rank is 0, 1/4, 2/4, 3/4 and
    # 1, so the scores are 1 to 5. Fewer days is better.
    assert rfm(conn) == {
        "SwiftTinker": (5, 1, 4, "regular"),  # none of the others
        "GoldenCog": (4, 4, 5, "champions"),  # R >= 4 and F >= 4
        "IronForge": (3, 5, 2, "loyal"),  # F >= 4
        "ShadowSpring": (2, 2, 1, "hibernating"),  # R <= 2 and F <= 2
        "SilentBaron": (1, 3, 3, "at_risk"),  # R <= 2 and F >= 3
        "RustyRaven": (None, None, None, None),
    }
    assert segments(conn)["GoldenCog"]["value_tier"] == "whale"


def test_equal_values_share_a_score(conn, add_player, add_payment, player_settings):
    def payer(nickname: str, *moments: datetime) -> None:
        player = add_player(nickname=nickname)
        for moment in moments:
            add_payment(player, moment, "9.99")

    payer("CopperKnight", ago(1))
    payer("CopperQueen", ago(1, hours=20))  # 1.8 days: still 1 whole day
    payer("BrassFox", ago(20), ago(25))
    payer("SteamLance", ago(100))  # nothing in 90 days: F 0 and M $0
    recalculate(conn, player_settings)
    # Four payers: percent_rank is (rank - 1) / 3. The Coppers share rank 3
    # of R (2/3 -> 1 + floor(3.33) = 4) and rank 2 of F and M (1/3 -> 2).
    assert rfm(conn) == {
        "CopperKnight": (4, 2, 2, "regular"),
        "CopperQueen": (4, 2, 2, "regular"),
        "BrassFox": (2, 5, 5, "at_risk"),
        "SteamLance": (1, 1, 1, "hibernating"),
    }


def test_only_what_happened_before_the_moment_counts(
    conn, add_player, add_sessions, add_payment, player_settings
):
    raven = rusty_raven(add_player, add_sessions)
    recalculate(conn, player_settings)
    before = segments(conn)
    add_sessions(raven, NOW, NOW + timedelta(hours=1))
    add_payment(raven, NOW, "49.99")
    add_player(nickname="LateLark", registered_at=NOW + timedelta(minutes=1))
    add_player(nickname="EarlyLark", registered_at=NOW)
    recalculate(conn, player_settings)
    after = segments(conn)
    assert after.pop("EarlyLark")["stage"] == "new"  # registered at the moment
    assert after == before  # no row for LateLark
    assert before["RustyRaven"]["stage"] == "sleeping"


def test_a_rerun_replaces_the_day_and_keeps_other_days(
    conn, add_player, add_sessions, add_segment, player_settings
):
    raven = rusty_raven(add_player, add_sessions)
    add_segment(raven, date(2026, 12, 20), stage="active")
    add_segment(raven, DAY, stage="churned")  # an old result of the same day
    all_rows = "SELECT * FROM player_segments ORDER BY segment_date, player_id"
    first = recalculate(conn, player_settings)
    rows = conn.execute(all_rows).fetchall()
    assert recalculate(conn, player_settings) == first
    assert conn.execute(all_rows).fetchall() == rows
    assert segments(conn)["RustyRaven"]["stage"] == "sleeping"
    assert segments(conn, date(2026, 12, 20))["RustyRaven"]["stage"] == "active"
    # 22:30 UTC on Dec 20 is already Dec 21 in Chisinau
    late = datetime(2026, 12, 20, 22, 30, tzinfo=timezone.utc)
    assert recalculate(conn, player_settings, late)["date"] == "2026-12-21"
    assert segments(conn, date(2026, 12, 20))["RustyRaven"]["stage"] == "active"


def test_the_counts_of_the_day(
    conn, add_player, add_sessions, add_payment, player_settings
):
    rusty_raven(add_player, add_sessions)  # sleeping, non-payer, high
    brass_duke(add_player, add_sessions, add_payment)  # at risk, whale, high
    add_player(nickname="TinkerTot", registered_at=ago(3))  # new, non-payer
    hammer = add_player(nickname="CleverHammer", registered_at=ago(60))
    add_sessions(hammer, *(ago(days, hours=2) for days in range(1, 29)))
    add_payment(hammer, ago(2), "9.99")  # active, payer, low
    gone = add_player(nickname="GoneGear", registered_at=ago(60))
    add_sessions(gone, ago(40))  # churned, non-payer, no risk
    add_player(nickname="LateLark", registered_at=NOW + timedelta(hours=1))
    # The churn risk counts the 3 players who are neither new nor churned.
    # RFM of the two payers: BrassDuke paid 9 days ago, twice, $312.40;
    # CleverHammer 2 days ago, once, $9.99. Duke: R 1, F 5 (at_risk);
    # Hammer: R 5, F 1 (regular).
    assert recalculate(conn, player_settings) == {
        "date": "2026-12-21",
        "players": 5,
        "stage": {"new": 1, "active": 1, "at_risk": 1, "sleeping": 1, "churned": 1},
        "value_tier": {"non_payer": 3, "payer": 1, "whale": 1},
        "churn_risk": {"low": 1, "medium": 0, "high": 2},
        "rfm_group": {
            "champions": 0,
            "loyal": 0,
            "at_risk": 1,
            "hibernating": 0,
            "regular": 1,
        },
    }


def test_days_are_24_hours_whatever_the_session_time_zone(
    conn, add_player, add_payment, player_settings
):
    # On Nov 10 the last 30 days go back across the end of summer time (Oct
    # 25). In a session in studio time, like n8n's, p_at - interval '30 days'
    # would start an hour earlier than 30 x 24 hours.
    at = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)
    fox = add_player(nickname="BrassFox")
    add_payment(fox, at - timedelta(days=30, minutes=30), "100.00")
    add_payment(fox, at - timedelta(days=1), "1.99")
    conn.execute("SET TIME ZONE 'Europe/Chisinau'")
    recalculate(conn, player_settings, at)
    assert segments(conn, date(2026, 11, 10))["BrassFox"]["value_tier"] == "payer"


def test_days_with_play_are_utc_dates_whatever_the_session_time_zone(
    conn, add_player, add_sessions, player_settings
):
    # Every third evening, 23:00 to 00:30 in Chisinau (21:00 to 22:30 UTC):
    # one UTC date per evening, so his usual gap is 3 days, and 5 days away
    # is not more than two of them. (In studio dates an evening would be two
    # days, and the usual gap 1.5.) The last 7 days hold one evening, 2
    # sessions, against 4.5 in a usual week: a drop. One signal: medium.
    owl = add_player(nickname="NightOwl", registered_at=ago(60))
    last_evening = datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)
    for evening in range(10):
        start = last_evening - timedelta(days=3 * evening)
        add_sessions(owl, start, start + timedelta(minutes=90))
    conn.execute("SET TIME ZONE 'Europe/Chisinau'")
    recalculate(conn, player_settings)
    row = segments(conn)["NightOwl"]
    assert (row["stage"], row["churn_risk"]) == ("active", "medium")


# The last session of the alert example: Dec 18, 23:58 in Chisinau.
LAST_SESSION = datetime(2026, 12, 18, 21, 58, tzinfo=timezone.utc)


def fresh(conn, at: datetime, *max_age: timedelta) -> dict:
    if max_age:
        return one(conn, "SELECT game_data_fresh(%s, %s)", at, max_age[0])
    return one(conn, "SELECT game_data_fresh(%s)", at)


@pytest.mark.parametrize(
    "since, is_fresh",
    [
        (timedelta(hours=2), True),
        (timedelta(hours=36, minutes=-1), True),
        (timedelta(hours=36), False),
        (timedelta(hours=37), False),
    ],
)
def test_game_data_is_fresh_for_36_hours(
    conn, add_player, add_sessions, since, is_fresh
):
    add_sessions(add_player(), LAST_SESSION - timedelta(days=1), LAST_SESSION)
    result = fresh(conn, LAST_SESSION + since)
    assert result["fresh"] is is_fresh
    assert datetime.fromisoformat(result["last_session_at"]) == LAST_SESSION
    assert (result["alert"] is None) is is_fresh


@pytest.mark.parametrize(
    "last_session, since",
    [
        (LAST_SESSION, "Dec 18, 23:58"),
        (datetime(2026, 12, 8, 7, 5, tzinfo=timezone.utc), "Dec 8, 09:05"),
    ],
)
def test_stale_data_alert_gives_the_last_session_in_studio_time(
    conn, add_player, add_sessions, last_session, since
):
    add_sessions(add_player(), last_session)
    alert = fresh(conn, last_session + timedelta(hours=37))["alert"]
    assert alert == (
        "🚨 Automation alert · for admin\n"
        f"Players · Night: no new game data since {since}. "
        "Segments were not recalculated, so the campaigns wait.\n"
        "Run make backfill or make live."
    )


def test_no_game_data_before_the_moment(conn, add_player, add_sessions):
    player_id = add_player()
    add_sessions(player_id, NOW + timedelta(minutes=1))
    assert fresh(conn, NOW) == {
        "fresh": False,
        "last_session_at": None,
        "alert": (
            "🚨 Automation alert · for admin\n"
            "Players · Night: there is no game data. "
            "Segments were not recalculated, so the campaigns wait.\n"
            "Run make backfill or make live."
        ),
    }
    add_sessions(player_id, NOW)  # at the moment itself: seen
    assert fresh(conn, NOW)["fresh"] is True


def test_the_age_limit_can_be_changed(conn, add_player, add_sessions):
    add_sessions(add_player(), ago(hours=3))
    assert fresh(conn, NOW, timedelta(hours=2))["fresh"] is False
    assert fresh(conn, NOW, timedelta(hours=4))["fresh"] is True


def test_n8n_app_runs_both_functions(conn, add_player, player_settings):
    player_id = add_player()
    # n8n calls game_data_fresh() with its defaults: a session an hour before
    # now() is fresh on any date.
    conn.execute(
        "INSERT INTO sessions (player_id, started_at, duration_s) "
        "VALUES (%s, now() - interval '1 hour', 600)",
        (player_id,),
    )
    conn.execute("SET ROLE n8n_app")
    assert one(conn, "SELECT game_data_fresh()")["fresh"] is True
    assert recalculate(conn, player_settings)["players"] == 1
    assert recalculate(conn, player_settings)["players"] == 1  # replaces the day
