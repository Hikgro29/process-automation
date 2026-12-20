"""Partner control in SQL: statuses from the sheet, deadlines, digest, results."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.types.json import Jsonb

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
HEAD = "Victor Moraru"
STUDIO = ZoneInfo("Europe/Chisinau")


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def hours_ago(hours: float) -> datetime:
    return NOW - timedelta(hours=hours)


def sync(conn, rows: list[dict]) -> dict:
    return one(conn, "SELECT sync_partner_statuses(%s, %s)", Jsonb(rows), NOW)


def due(conn, now: datetime = NOW) -> list[tuple]:
    return conn.execute(
        "SELECT partner_id, kind, recipient, waiting_hours FROM partner_reminders_due(%s, %s)",
        (HEAD, now),
    ).fetchall()


def test_statuses_from_the_sheet_are_synced(conn, add_partner):
    taken = add_partner(nickname="IronWolf")
    agreed = add_partner(
        nickname="GearQueen", status="in_progress", first_response_at=hours_ago(30)
    )
    untouched = add_partner(nickname="BaronPlays")
    rows = [
        {
            "Partner ID": taken,
            "Status": "In Progress",
            "Manager": "",
            "Partner code": "",
        },
        {
            "Partner ID": str(agreed),
            "Status": "agreed",
            "Manager": "Andrei Popescu",
            "Partner code": " gearqueen ",
        },
        {"Partner ID": untouched, "Status": "new", "Manager": "", "Partner code": ""},
        {"Partner ID": 999999, "Status": "new", "Manager": "", "Partner code": ""},
        {"Partner ID": untouched, "Status": "maybe", "Manager": "", "Partner code": ""},
        {"Partner ID": "", "Status": "", "Manager": "", "Partner code": ""},
    ]
    assert sync(conn, rows) == {
        "updated": 2,
        "ignored": 3,
        "first_responses": [
            {"Partner ID": taken, "First response": "2026-12-19 14:00"}
        ],
    }
    stored = conn.execute(
        "SELECT id, status, manager, partner_code, first_response_at "
        "FROM partners ORDER BY id"
    ).fetchall()
    assert stored == [
        (taken, "in_progress", None, None, NOW),
        (agreed, "agreed", "Andrei Popescu", "GEARQUEEN", hours_ago(30)),
        (untouched, "new", None, None, None),
    ]


def test_code_of_another_partner_is_ignored(conn, add_partner):
    add_partner(partner_code="IRONWOLF")
    other = add_partner(nickname="GearQueen")
    row = {
        "Partner ID": other,
        "Status": "agreed",
        "Manager": "",
        "Partner code": "ironwolf",
    }
    assert sync(conn, [row]) == {"updated": 0, "ignored": 1, "first_responses": []}
    assert one(conn, "SELECT status FROM partners WHERE id = %s", other) == "new"


def test_manager_load_counts_new_and_in_progress(conn, add_partner):
    add_partner(manager="Irina Volkova")
    add_partner(manager="Irina Volkova", status="in_progress")
    add_partner(manager="Irina Volkova", status="agreed")
    add_partner(manager="Andrei Popescu", status="rejected")
    add_partner()  # no manager yet
    load = conn.execute("SELECT manager, in_work FROM manager_load()").fetchall()
    assert load == [("Andrei Popescu", 0), ("Irina Volkova", 2)]


def test_reminders_and_escalations_come_at_their_deadlines(conn, add_partner):
    def new(category, waited_hours, **columns):
        return add_partner(
            category=category,
            first_application_at=hours_ago(waited_hours),
            last_application_at=hours_ago(waited_hours),
            **columns,
        )

    hot_late = new("hot", 4, manager="Irina Volkova")
    new("hot", 3.99, manager="Irina Volkova")  # not yet
    warm_late = new("warm", 24, manager="Emily Carter")
    new("cold", 23.99, manager="Emily Carter")  # not yet
    unscored_late = new(None, 30)  # no manager yet: the head is reminded
    new("hot", 10, manager="Irina Volkova", status="in_progress")  # taken
    new("hot", 30, manager="Irina Volkova", reminded_at=hours_ago(23.99))  # waits
    escalate = new("hot", 52, manager="Irina Volkova", reminded_at=hours_ago(24))
    new("hot", 80, reminded_at=hours_ago(50), escalated_at=hours_ago(26))  # done
    assert due(conn) == [
        (hot_late, "reminder", "Irina Volkova", 4),
        (warm_late, "reminder", "Emily Carter", 24),
        (unscored_late, "reminder", HEAD, 30),
        (escalate, "escalation", HEAD, 52),
    ]


def studio_time(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=STUDIO)


def test_warm_and_cold_wait_24_hours_after_the_digest_that_listed_them(
    conn, add_partner
):
    # A warm application at 10:01, a minute after the morning digest: the
    # manager first hears of it in the next day's digest.
    applied = studio_time(18, 10, 1)
    warm = add_partner(
        category="warm",
        manager="Emily Carter",
        first_application_at=applied,
        last_application_at=applied,
    )
    digest = "SELECT partner_id FROM partner_digest(%s)"
    assert conn.execute(digest, (studio_time(18, 10, 0),)).fetchall() == []
    assert conn.execute(digest, (studio_time(19, 10, 0),)).fetchall() == [(warm,)]
    # mark_partner_notified() stamps now(); here the digest is in the past
    conn.execute(
        "UPDATE partners SET notified_at = %s WHERE id = %s",
        (studio_time(19, 10, 0), warm),
    )
    assert due(conn, studio_time(19, 10, 5)) == []  # told 5 minutes ago
    assert due(conn, studio_time(20, 9, 5)) == []
    # Due a day after the digest; the creator has waited two days.
    assert due(conn, studio_time(20, 10, 5)) == [(warm, "reminder", "Emily Carter", 48)]


def test_hot_waits_4_hours_and_no_digest_means_the_application_counts(
    conn, add_partner
):
    # A hot application is announced at once: 4 hours after the application.
    hot = add_partner(
        category="hot",
        manager="Irina Volkova",
        first_application_at=hours_ago(4),
        last_application_at=hours_ago(4),
        notified_at=hours_ago(3.99),
    )
    # A cold one that no digest has listed (it failed, say): 24 hours after
    # the application, as before.
    cold = add_partner(
        category="cold",
        manager="Emily Carter",
        first_application_at=hours_ago(24),
        last_application_at=hours_ago(24),
    )
    assert due(conn) == [
        (hot, "reminder", "Irina Volkova", 4),
        (cold, "reminder", "Emily Carter", 24),
    ]


def test_marked_reminders_are_not_due_again(conn, add_partner):
    partner_id = add_partner(category="hot", first_application_at=hours_ago(5))
    mark = "SELECT mark_partner_reminders(%s, %s, %s)"
    assert [row[1] for row in due(conn)] == ["reminder"]
    assert one(conn, mark, [partner_id], "reminder", NOW) == 1
    assert one(conn, mark, [partner_id], "reminder", NOW) == 0
    assert due(conn) == []
    a_day_later = NOW + timedelta(hours=24)
    assert [row[1] for row in due(conn, a_day_later)] == ["escalation"]
    assert one(conn, mark, [partner_id], "escalation", a_day_later) == 1
    assert due(conn, a_day_later) == []
    with pytest.raises(psycopg.errors.RaiseException, match='unknown kind "nudge"'):
        one(conn, mark, [partner_id], "nudge", NOW)


def test_digest_lists_new_warm_and_cold_applications_per_manager(conn, add_partner):
    def scored(nickname, manager, category, score, **columns):
        return add_partner(
            nickname=nickname,
            manager=manager,
            category=category,
            score=score,
            **columns,
        )

    pixel = scored(
        "PixelBard", "Emily Carter", "warm", 35, platform="tiktok", audience_size=22000
    )
    quill = scored("QuillFox", "Emily Carter", "cold", 10)
    rust = scored("RustyLance", "Andrei Popescu", "warm", 45)
    scored("SteamWarden", "Irina Volkova", "hot", 60)  # hot: alerted at once
    scored("CogMaster", "Emily Carter", "warm", 40, notified_at=hours_ago(20))
    scored("TinkerTV", "Emily Carter", "warm", 50, status="in_progress")
    scored(
        "FutureFan",
        "Emily Carter",
        "warm",
        55,
        first_application_at=NOW + timedelta(hours=1),
    )
    digest = conn.execute(
        "SELECT manager, partner_id, nickname, platform, audience_size, score, category "
        "FROM partner_digest(%s)",
        (NOW,),
    ).fetchall()
    assert digest == [
        ("Andrei Popescu", rust, "RustyLance", "other", None, 45, "warm"),
        ("Emily Carter", pixel, "PixelBard", "tiktok", 22000, 35, "warm"),
        ("Emily Carter", quill, "QuillFox", "other", None, 10, "cold"),
    ]


def add_player(conn, partner_code: str | None) -> int:
    return one(
        conn,
        "INSERT INTO players (registered_at, kingdom_id, country, language, timezone, platform, "
        "app_version, push_enabled, source, partner_code, nickname) "
        "VALUES (now(), 1, 'MD', 'ru', 'Europe/Chisinau', 'android', '2.3.0', true, 'partner', %s, "
        "'GearKnight1') RETURNING id",
        partner_code,
    )


def add_payment(conn, player_id: int, amount: str, status: str) -> None:
    conn.execute(
        "INSERT INTO payments (player_id, paid_at, pack, amount_gross, amount_net, store, "
        "transaction_id, status) VALUES (%s, now(), 'crystals', %s, %s * 0.85, 'google_play', "
        "gen_random_uuid()::text, %s)",
        (player_id, amount, amount, status),
    )


def test_results_count_players_and_what_they_paid(conn, add_partner):
    conn.execute(
        "INSERT INTO kingdoms (id, name, capacity, status) VALUES (1, 'Kingdom 1', 5000, 'open')"
    )
    first, second = add_player(conn, "IRONWOLF"), add_player(conn, "ironwolf")
    add_player(conn, None)
    add_payment(conn, first, "4.99", "success")
    add_payment(conn, second, "9.99", "success")
    add_payment(conn, second, "19.99", "failed")
    add_payment(conn, first, "1.99", "refunded")
    iron_wolf = add_partner(nickname="IronWolf", partner_code="IRONWOLF")
    gear_queen = add_partner(nickname="GearQueen", partner_code="GEARQUEEN")
    add_partner(nickname="NoCodeYet")
    results = conn.execute("SELECT * FROM partner_results(%s)", (NOW,)).fetchall()
    assert results == [
        (iron_wolf, "IRONWOLF", 2, Decimal("14.98")),
        (gear_queen, "GEARQUEEN", 0, Decimal("0")),
    ]
    stored = conn.execute(
        "SELECT players, revenue, results_at FROM partners WHERE id = %s", (iron_wolf,)
    ).fetchone()
    assert stored == (2, Decimal("14.98"), NOW)


def test_n8n_app_can_run_scoring_routing_and_control(conn, add_partner):
    partner_id = add_partner(audience_language="en", audience_size=5000)
    rules = [
        {
            "Rule": "Any",
            "Field": "audience_size",
            "Operator": ">=",
            "Value": 1,
            "Points": 5,
        },
        {"Rule": "hot", "Field": "category", "Operator": ">=", "Value": 60},
    ]
    managers = [
        {"Name": "Emily Carter", "Role": "manager", "Languages": "en", "Max": 30}
    ]
    conn.execute("SET ROLE n8n_app")
    assert (
        one(conn, "SELECT score_partner(%s, %s)", partner_id, Jsonb(rules))["score"]
        == 5
    )
    assert (
        one(conn, "SELECT route_partner(%s, %s)", partner_id, Jsonb(managers))["load"]
        == 0
    )
    assert (
        one(conn, "SELECT partner_sheet_row(%s, true)", partner_id)["Manager"]
        == "Emily Carter"
    )
    row = {
        "Partner ID": partner_id,
        "Status": "agreed",
        "Manager": "",
        "Partner code": "EM1",
    }
    # n8n calls it without p_now: the first response is now()
    synced = one(conn, "SELECT sync_partner_statuses(%s)", Jsonb([row]))
    assert synced["updated"] == 1
    assert conn.execute("SELECT * FROM manager_load()").fetchall() == [
        ("Emily Carter", 0)
    ]
    assert due(conn) == []
    assert one(conn, "SELECT mark_partner_reminders(%s, 'reminder')", [partner_id]) == 1
    assert conn.execute("SELECT * FROM partner_digest()").fetchall() == []
    assert len(conn.execute("SELECT * FROM partner_results()").fetchall()) == 1
