"""Campaign effect by weeks and the daily summary for the studio head, in SQL."""

from datetime import date, datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

UTC = timezone.utc
# Weeks run Monday to Sunday in studio time; Chisinau is UTC+2 in winter.
WEEK = date(2026, 12, 7)
# A week is judged 14 days after its Monday: Dec 21, 00:00 in Chisinau.
JUDGED = datetime(2026, 12, 20, 22, 0, tzinfo=UTC)
SENT = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)  # Wednesday, 12:00 in Chisinau
# The summary goes out at 11:00 on Dec 21 and tells about Dec 20, which
# starts at 22:00 UTC on Dec 19.
SUMMARY_AT = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
YESTERDAY = datetime(2026, 12, 19, 22, 0, tzinfo=UTC)

HEADERS = [
    "Campaign", "Week", "Goal", "Sent", "Control", "Reached goal with push, %",
    "Reached goal in control, %", "Effect, pp", "Evaluated",
]  # fmt: skip
GIFT_RO = "Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale."
PACK_EN = "Just for you: Crystals Large at 30% off until the end of the week."
HEADER = "📣 Player campaigns · for Mihai Rotaru (studio head)\nYesterday, Dec 20:\n"


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def evaluate(conn, at: datetime) -> dict:
    return one(conn, "SELECT evaluate_campaigns(%s)", at)


def results(conn) -> list[tuple]:
    return conn.execute(
        "SELECT campaign, week_start, goal, sent, control, sent_reached, control_reached, "
        "evaluated_at FROM campaign_results ORDER BY week_start, campaign"
    ).fetchall()


def add_message(
    conn,
    player_id: int,
    campaign: str,
    created_at: datetime,
    channel: str = "push",
    is_control: bool = False,
    language: str = "ro",
    body: str = "A message",
) -> None:
    key = created_at.isoformat()  # a departure key of its own for every message
    conn.execute(
        "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, "
        "body, is_control, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (player_id, campaign, key, channel, language, body, is_control, created_at),
    )


def add_result(conn, campaign: str, week_start: date, *counts: int) -> None:
    """A measured week; counts: sent, control, sent_reached, control_reached."""
    conn.execute(
        "INSERT INTO campaign_results VALUES (%s, %s, campaign_goal(%s), %s, %s, %s, %s, %s)",
        (campaign, week_start, campaign, *counts, SUMMARY_AT),
    )


@pytest.fixture
def add_messages(conn, add_player):
    """Messages of one campaign at one moment, each to a player of its own."""

    def add(campaign: str, count: int, created_at: datetime, **columns) -> None:
        for _ in range(count):
            add_message(conn, add_player(), campaign, created_at, **columns)

    return add


@pytest.fixture
def summary(conn, player_settings):
    """campaign_day_summary at 11:00 on Dec 21."""

    def call() -> dict:
        query = "SELECT campaign_day_summary(%s, %s)"
        return one(conn, query, SUMMARY_AT, Jsonb(player_settings))

    return call


def test_campaign_titles_and_goals(conn):
    campaigns = ["comeback_gift", "favourite_pack", "whale_at_risk", "vip_level_up"]
    rows = conn.execute(
        "SELECT campaign_title(c), campaign_goal(c) FROM unnest(%s::text[]) AS c",
        (campaigns,),
    ).fetchall()
    assert rows == [
        ("Comeback gift", "came_back"),
        ("Favourite pack", "bought"),
        ("Whale at risk", None),
        ("VIP level up", None),
    ]


@pytest.mark.parametrize(
    "monday, text",
    [
        (date(2026, 12, 7), "Dec 7–13"),
        (date(2026, 11, 30), "Nov 30–Dec 6"),
        (date(2026, 12, 28), "Dec 28–Jan 3"),
    ],
)
def test_week_text(conn, monday, text):
    assert one(conn, "SELECT week_text(%s)", monday) == text


def test_a_week_is_judged_two_weeks_after_its_monday(conn, add_player, add_sessions):
    player_id = add_player()
    first_minute = datetime(2026, 12, 6, 22, 0, tzinfo=UTC)  # Mon Dec 7, 00:00
    last_minute = datetime(2026, 12, 13, 21, 59, tzinfo=UTC)  # Sun Dec 13, 23:59
    week_before = datetime(2026, 12, 6, 21, 59, tzinfo=UTC)  # Sun Dec 6, 23:59
    for moment in (first_minute, last_minute, week_before):
        add_message(conn, player_id, "comeback_gift", moment)
    add_sessions(player_id, JUDGED + timedelta(hours=1))  # the game data goes on
    a_minute_early = JUDGED - timedelta(minutes=1)
    assert evaluate(conn, a_minute_early) == {"evaluated": 1, "weeks": ["2026-11-30"]}
    assert evaluate(conn, JUDGED) == {"evaluated": 1, "weeks": ["2026-12-07"]}
    assert evaluate(conn, JUDGED + timedelta(days=1)) == {"evaluated": 0, "weeks": []}
    assert results(conn) == [
        ("comeback_gift", date(2026, 11, 30), "came_back", 1, 0, 0, 0, a_minute_early),
        ("comeback_gift", WEEK, "came_back", 2, 0, 0, 0, JUDGED),
    ]  # fmt: skip


def test_a_stale_database_judges_no_week_it_cannot_see(conn, add_player, add_sessions):
    player_id = add_player()
    add_message(conn, player_id, "comeback_gift", SENT)
    add_sessions(player_id, datetime(2026, 12, 19, 18, 0, tzinfo=UTC))  # data stops
    later = JUDGED + timedelta(days=5)
    assert evaluate(conn, later) == {"evaluated": 0, "weeks": []}
    add_sessions(player_id, JUDGED)  # data up to Dec 21, 00:00 in Chisinau
    assert evaluate(conn, later) == {"evaluated": 1, "weeks": ["2026-12-07"]}


def test_a_goal_counts_in_the_seven_days_after_the_message(
    conn, add_player, add_sessions, add_payment
):
    def got(campaign: str, *, control: bool = False) -> int:
        player_id = add_player()
        channel = "none" if control else "push"
        add_message(conn, player_id, campaign, SENT, channel, control)
        return player_id

    add_sessions(got("comeback_gift"), SENT + timedelta(days=1))  # inside
    add_sessions(got("comeback_gift"), SENT + timedelta(days=7))  # the last moment
    add_sessions(got("comeback_gift"), SENT + timedelta(days=7, minutes=1))  # after
    add_sessions(got("comeback_gift"), SENT - timedelta(hours=1), SENT)  # not after
    add_sessions(got("comeback_gift", control=True), SENT + timedelta(days=2))
    got("comeback_gift", control=True)  # never came back
    add_payment(got("favourite_pack"), SENT + timedelta(days=3))  # bought
    add_payment(got("favourite_pack"), SENT + timedelta(days=3), status="failed")
    add_sessions(got("favourite_pack"), SENT + timedelta(days=1))  # played, did not buy
    add_payment(got("favourite_pack", control=True), SENT + timedelta(days=7))
    add_sessions(add_player(), JUDGED)  # the game data reaches the moment
    assert evaluate(conn, JUDGED) == {"evaluated": 2, "weeks": ["2026-12-07"]}
    assert results(conn) == [
        ("comeback_gift", WEEK, "came_back", 4, 2, 2, 1, JUDGED),
        ("favourite_pack", WEEK, "bought", 3, 1, 1, 1, JUDGED),
    ]


def test_the_seven_days_are_24_hours_whatever_the_session_time_zone(
    conn, add_player, add_sessions, add_payment
):
    # The 7 days of a push on Oct 21 end on Oct 28, after the end of summer
    # time (Oct 25). In a session in studio time, like n8n's, created_at +
    # interval '7 days' would end an hour later than 7 x 24 hours.
    sent = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)
    judged = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    too_late = sent + timedelta(days=7, minutes=30)
    player_id = add_player()
    add_message(conn, player_id, "comeback_gift", sent)
    add_sessions(player_id, too_late, judged)
    buyer = add_player()
    add_message(conn, buyer, "favourite_pack", sent)
    add_payment(buyer, too_late)
    conn.execute("SET TIME ZONE 'Europe/Chisinau'")
    assert evaluate(conn, judged) == {"evaluated": 2, "weeks": ["2026-10-19"]}
    assert results(conn) == [
        ("comeback_gift", date(2026, 10, 19), "came_back", 1, 0, 0, 0, judged),
        ("favourite_pack", date(2026, 10, 19), "bought", 1, 0, 0, 0, judged),
    ]


def test_whale_tasks_and_congratulations_are_not_measured(
    conn, add_player, add_sessions
):
    player_id = add_player()
    add_message(conn, player_id, "whale_at_risk", SENT, "telegram_demo")
    add_message(conn, player_id, "vip_level_up", SENT)
    add_sessions(player_id, SENT + timedelta(days=1), JUDGED)
    assert evaluate(conn, JUDGED) == {"evaluated": 0, "weeks": []}
    assert results(conn) == []


def test_the_rows_of_the_results_tab(conn):
    # 79 of 635 is 12.44%, 4 of 76 is 5.26%: the effect is the difference of
    # the shares as shown, 12.4 - 5.3 = 7.1 (7.18 unrounded would give 7.2)
    add_result(conn, "favourite_pack", WEEK, 18, 1, 2, 0)
    add_result(conn, "comeback_gift", WEEK, 635, 76, 79, 4)
    add_result(conn, "comeback_gift", WEEK - timedelta(days=7), 600, 77, 24, 4)
    add_result(conn, "favourite_pack", WEEK - timedelta(days=7), 300, 30, 30, 1)
    rows = [row[0] for row in conn.execute("SELECT * FROM campaign_results_rows()")]
    assert [list(row) for row in rows] == [HEADERS] * 4
    assert rows == [
        {
            "Campaign": "Comeback gift",
            "Week": "2026-11-30",
            "Goal": "came back",
            "Sent": 600,
            "Control": 77,
            "Reached goal with push, %": 4.0,
            "Reached goal in control, %": 5.2,
            "Effect, pp": -1.2,
            "Evaluated": "2026-12-21 11:00",
        },
        {
            "Campaign": "Favourite pack",
            "Week": "2026-11-30",
            "Goal": "bought",
            "Sent": 300,
            "Control": 30,  # just enough to measure
            "Reached goal with push, %": 10.0,
            "Reached goal in control, %": 3.3,
            "Effect, pp": 6.7,
            "Evaluated": "2026-12-21 11:00",
        },
        {
            "Campaign": "Comeback gift",
            "Week": "2026-12-07",
            "Goal": "came back",
            "Sent": 635,
            "Control": 76,
            "Reached goal with push, %": 12.4,
            "Reached goal in control, %": 5.3,
            "Effect, pp": 7.1,
            "Evaluated": "2026-12-21 11:00",
        },
        {
            "Campaign": "Favourite pack",
            "Week": "2026-12-07",
            "Goal": "bought",
            "Sent": 18,
            "Control": 1,
            "Reached goal with push, %": 11.1,
            "Reached goal in control, %": 0.0,
            "Effect, pp": "too few players to measure",
            "Evaluated": "2026-12-21 11:00",
        },
    ]


def test_the_daily_summary_for_the_studio_head(conn, add_messages, summary):
    noon = YESTERDAY + timedelta(hours=12)
    # the example is the campaign push with the smallest id: not a
    # congratulation, not a control row, and not the earlier favourite pack
    add_messages("vip_level_up", 2, YESTERDAY + timedelta(hours=1))
    # pushes off: the congratulation is recorded, not sent, and still counts
    add_messages("vip_level_up", 1, YESTERDAY + timedelta(hours=2), channel="none")
    add_messages(
        "comeback_gift", 11, noon, channel="none", is_control=True, body=GIFT_RO
    )
    add_messages("comeback_gift", 96, noon, body=GIFT_RO)
    add_messages("favourite_pack", 2, YESTERDAY + timedelta(hours=9), language="en")
    add_messages("whale_at_risk", 1, noon, channel="telegram_demo", language="en")
    add_result(conn, "comeback_gift", WEEK, 635, 76, 79, 4)
    add_result(conn, "favourite_pack", WEEK, 18, 1, 2, 0)
    add_result(conn, "comeback_gift", WEEK - timedelta(days=7), 600, 77, 24, 4)
    assert summary() == {
        "text": HEADER + (
            "• Comeback gift: 96 pushes, 11 in the control group\n"
            "• Favourite pack: 2 pushes, 0 in the control group\n"
            "• Whale at risk: 1 task for the VIP manager\n"
            "• VIP level up: 3 congratulations\n"
            "Last measured week, Dec 7–13:\n"
            "• Comeback gift: 12.4% came back with a push, 5.3% without → +7.1 pp (635 and 76 players)\n"
            "• Favourite pack: too few players to measure (control group 1, needs 30)\n"
            "Example push (ro): Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale."
        ),
        "day": "2026-12-20",
        "pushes": 98,
        "control": 11,
        "tasks": 1,
    }  # fmt: skip


def test_a_quiet_day_before_any_week_was_measured(conn, add_messages, summary):
    add_messages("comeback_gift", 1, YESTERDAY - timedelta(minutes=1))  # Dec 19, 23:59
    add_messages("comeback_gift", 1, YESTERDAY + timedelta(days=1))  # Dec 21, 00:00
    quiet = HEADER + (
        "• No campaign messages\n"
        "No week has been measured yet: a week is measured 7 days after it ends."
    )
    assert summary() == {
        "text": quiet,
        "day": "2026-12-20",
        "pushes": 0,
        "control": 0,
        "tasks": 0,
    }


def test_one_of_each_at_the_edges_of_the_day_and_a_negative_effect(
    conn, add_messages, summary
):
    add_messages("whale_at_risk", 1, YESTERDAY, channel="telegram_demo")  # 00:00
    add_messages("vip_level_up", 1, YESTERDAY + timedelta(hours=23, minutes=59))
    morning = YESTERDAY + timedelta(hours=9)
    add_messages("favourite_pack", 1, morning, language="en", body=PACK_EN)
    november = date(2026, 11, 30)
    add_result(conn, "comeback_gift", november, 600, 77, 24, 4)
    add_result(conn, "favourite_pack", november, 300, 30, 30, 1)
    assert summary()["text"] == HEADER + (
        "• Favourite pack: 1 push, 0 in the control group\n"
        "• Whale at risk: 1 task for the VIP manager\n"
        "• VIP level up: 1 congratulation\n"
        "Last measured week, Nov 30–Dec 6:\n"
        "• Comeback gift: 4.0% came back with a push, 5.2% without → -1.2 pp (600 and 77 players)\n"
        "• Favourite pack: 10.0% bought with a push, 3.3% without → +6.7 pp (300 and 30 players)\n"
        "Example push (en): Just for you: Crystals Large at 30% off until the end of the week."
    )  # fmt: skip


def test_a_week_without_pushes_has_nothing_to_compare(conn, summary):
    add_result(conn, "comeback_gift", WEEK, 0, 40, 0, 2)  # a 100% control group
    row = one(conn, "SELECT * FROM campaign_results_rows()")
    assert (row["Reached goal with push, %"], row["Effect, pp"]) == ("", "")
    assert summary()["text"].endswith(
        "Last measured week, Dec 7–13:\n"
        "• Comeback gift: no pushes were sent (40 in the control group)"
    )


def test_n8n_app_judges_the_weeks_and_writes_the_summary(
    conn, add_player, add_sessions, summary
):
    player_id = add_player()
    add_message(conn, player_id, "comeback_gift", SENT)
    add_sessions(player_id, SENT + timedelta(days=1), JUDGED)
    conn.execute("SET ROLE n8n_app")
    assert evaluate(conn, JUDGED) == {"evaluated": 1, "weeks": ["2026-12-07"]}
    assert one(conn, "SELECT count(*) FROM campaign_results_rows()") == 1
    assert summary()["text"].startswith(HEADER)
    # n8n calls it without a moment: now()
    assert one(conn, "SELECT evaluate_campaigns()") == {"evaluated": 0, "weeks": []}
