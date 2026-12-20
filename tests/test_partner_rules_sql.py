"""Partner scoring, routing and the CRM row in SQL."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

# The "Scoring rules" tab as n8n reads it: every cell comes as text.
SCORING_RULES = [
    {"Rule": "Big audience", "Field": "audience_size", "Operator": ">=", "Value": "50000", "Points": "30"},
    {"Rule": "Mid audience", "Field": "audience_size", "Operator": "between", "Value": "10000..49999", "Points": "15"},
    {"Rule": "Small audience", "Field": "audience_size", "Operator": "<", "Value": "1000", "Points": "-10"},
    {"Rule": "Game language", "Field": "audience_language", "Operator": "in", "Value": "ru, ro, en", "Points": "20"},
    {"Rule": "Outside markets", "Field": "audience_country", "Operator": "not_in", "Value": "MD, RO, KZ, UZ, GB, US, DE, PL", "Points": "-20"},
    {"Rule": "Video platform", "Field": "platform", "Operator": "in", "Value": "youtube, twitch", "Points": "10"},
    {"Rule": "hot", "Field": "category", "Operator": ">=", "Value": "60", "Points": ""},
    {"Rule": "warm", "Field": "category", "Operator": ">=", "Value": "30", "Points": ""},
]  # fmt: skip
THRESHOLDS = SCORING_RULES[-2:]  # a tab needs them, or scoring is an error

# The "Managers" tab.
MANAGERS = [
    {"Name": "Irina Volkova", "Role": "manager", "Languages": "ru", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Andrei Popescu", "Role": "manager", "Languages": "ro, ru", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Emily Carter", "Role": "manager", "Languages": "en", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Victor Moraru", "Role": "head", "Languages": "ru, ro, en", "Max": "100", "On vacation": "no", "In work": ""},
]  # fmt: skip

HEADERS = [
    "Partner ID", "Nickname", "Platform", "Channel", "Audience", "Audience language",
    "Country", "Offer", "Channels", "Applications", "Score", "Score breakdown",
    "Category", "Flag", "Manager", "Status", "First application", "Last application",
    "First response", "Partner code", "Players", "Revenue", "Original text",
]  # fmt: skip
PEOPLE_COLUMNS = [
    "Manager",
    "Status",
    "First response",
    "Partner code",
    "Players",
    "Revenue",
]


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def score(conn, partner_id: int, rules: list[dict] = SCORING_RULES) -> dict:
    return one(conn, "SELECT score_partner(%s, %s)", partner_id, Jsonb(rules))


def route(conn, partner_id: int, managers: list[dict] = MANAGERS) -> dict:
    return one(conn, "SELECT route_partner(%s, %s)", partner_id, Jsonb(managers))


def manager(name: str, **cells) -> dict:
    row = next(row for row in MANAGERS if row["Name"] == name)
    return {**row, **cells}


def test_hot_partner_gets_points_with_a_breakdown(conn, add_partner):
    steam_warden = add_partner(
        nickname="SteamWarden",
        platform="youtube",
        audience_size=120000,
        audience_language="ru",
        audience_country="MD",
    )
    assert score(conn, steam_warden) == {
        "score": 60,
        "breakdown": "Big audience +30; Game language +20; Video platform +10",
        "category": "hot",
        "flag": None,
    }
    stored = conn.execute(
        "SELECT score, score_breakdown, category, flag FROM partners WHERE id = %s",
        (steam_warden,),
    ).fetchone()
    assert stored == (
        60,
        "Big audience +30; Game language +20; Video platform +10",
        "hot",
        None,
    )


OPERATOR_CASES = [
    # field, operator, value in the sheet, the partner's value, matches?
    ("audience_size", ">=", "50 000", 50000, True),
    ("audience_size", ">=", "50000", 49999, False),
    ("audience_size", "<", "1000", 999, True),
    ("audience_size", "=", "5000", 5000, True),
    ("audience_size", "between", "10000..49999", 10000, True),
    ("audience_size", "between", "10000..49999", 49999, True),
    ("audience_size", "between", "10000..49999", 50000, False),
    ("platform", "=", "YouTube", "youtube", True),
    ("audience_language", "in", " ru, RO ,en", "ro", True),
    ("audience_country", "not_in", "MD, RO", "FR", True),
    ("audience_country", "not_in", "MD, RO", "MD", False),
    (
        "offer",
        "contains",
        "review, integration",
        "Sponsored INTEGRATION in a stream",
        True,
    ),
    ("offer", "contains", "review, integration", "A banner on the stream", False),
]


def test_each_operator(conn, add_partner):
    results = {}
    for field, operator, value, actual, _ in OPERATOR_CASES:
        partner_id = add_partner(**{field: actual})
        rule = {
            "Rule": "R",
            "Field": field,
            "Operator": operator,
            "Value": value,
            "Points": 5,
        }
        results[f"{actual} {operator} {value}"] = (
            score(conn, partner_id, [rule, *THRESHOLDS])["score"] == 5
        )
    assert results == {f"{c[3]} {c[1]} {c[2]}": c[4] for c in OPERATOR_CASES}


def test_highest_threshold_reached_gives_the_category(conn, add_partner):
    categories = {}
    for points in (75, 60, 59, 30, 29, -10):
        rules = [
            {"Rule": "warm", "Field": "category", "Operator": ">=", "Value": 30},
            {
                "Rule": "Base",
                "Field": "platform",
                "Operator": "=",
                "Value": "other",
                "Points": points,
            },
            {"Rule": "hot", "Field": "category", "Operator": ">=", "Value": 60},
        ]
        categories[points] = score(conn, add_partner(), rules)["category"]
    assert categories == {
        75: "hot",
        60: "hot",
        59: "warm",
        30: "warm",
        29: "cold",
        -10: "cold",
    }


def test_unknown_audience_neither_adds_nor_takes_points_and_asks_to_clarify(
    conn, add_partner
):
    partner_id = add_partner(platform="twitch", audience_language="ro")
    assert score(conn, partner_id) == {
        "score": 30,
        "breakdown": "Game language +20; Video platform +10",
        "category": "warm",
        "flag": "clarify",
    }
    conn.execute("UPDATE partners SET audience_size = 800 WHERE id = %s", (partner_id,))
    assert score(conn, partner_id)["flag"] is None  # the audience is known now
    unread = add_partner(flag="manual_review")
    assert score(conn, unread)["flag"] == "manual_review"


def test_partner_without_matching_rules(conn, add_partner):
    assert score(conn, add_partner(audience_size=5000, audience_country="MD")) == {
        "score": 0,
        "breakdown": "no rules matched",
        "category": "cold",
        "flag": None,
    }


@pytest.mark.parametrize(
    "cells, message",
    [
        (
            {"Field": "audiense_size"},
            'Scoring rule "Typo": unknown field "audiense_size"',
        ),
        ({"Operator": "=>"}, 'Scoring rule "Typo": unknown operator "=>"'),
        ({"Value": "fifty"}, 'Scoring rule "Typo": "fifty" is not a number'),
        ({"Operator": "between"}, 'Scoring rule "Typo": between needs a range'),
        ({"Points": "ten"}, 'Scoring rule "Typo": "ten" is not a number'),
        (
            {"Field": "platform"},
            'Scoring rule "Typo": operator >= works only with audience_size',
        ),
        (
            {"Field": "category", "Rule": "lukewarm"},
            'Scoring rule "lukewarm": a category must be',
        ),
    ],
)
def test_broken_rule_is_an_error_that_names_it(conn, add_partner, cells, message):
    rule = {
        "Rule": "Typo",
        "Field": "audience_size",
        "Operator": ">=",
        "Value": "1000",
        "Points": "5",
    }
    partner_id = add_partner()  # no audience: a broken rule still fails
    with pytest.raises(psycopg.errors.RaiseException, match=message):
        score(conn, partner_id, [{**rule, **cells}])


@pytest.mark.parametrize(
    "rules",
    [
        [{}],  # an empty tab, as n8n reads it
        [],
        SCORING_RULES[:-2],  # rules, but the threshold rows were deleted
    ],
)
def test_rules_without_category_thresholds_are_an_error(conn, add_partner, rules):
    # Without thresholds every partner would be cold: no hot alert, no 4-hour
    # deadline, and nobody would notice.
    partner_id = add_partner(
        platform="youtube",
        audience_size=500000,
        audience_language="ru",
        audience_country="MD",
    )
    with pytest.raises(
        psycopg.errors.RaiseException,
        match='The "Scoring rules" tab has no category thresholds',
    ):
        score(conn, partner_id, rules)


def test_manager_speaks_the_language_and_has_the_lowest_load(conn, add_partner):
    add_partner(manager="Irina Volkova")
    add_partner(manager="Irina Volkova", status="in_progress")
    add_partner(manager="Andrei Popescu")
    add_partner(manager="Andrei Popescu", status="agreed")  # done: not counted
    ru = add_partner(audience_language="ru")
    assert route(conn, ru) == {
        "manager": "Andrei Popescu",  # ru is his second language, but he has less work
        "reason": "speaks ru, lowest load",
        "load": 1,
    }
    english_message = add_partner(audience_language="other", message_language="en")
    assert route(conn, english_message)["manager"] == "Emily Carter"
    ro = add_partner(audience_language="ro")
    assert route(conn, ro)["manager"] == "Andrei Popescu"
    stored = one(conn, "SELECT manager FROM partners WHERE id = %s", ru)
    assert stored == "Andrei Popescu"


def test_equal_load_prefers_the_main_language_then_the_name(conn, add_partner):
    # Irina Volkova speaks ru first, Andrei Popescu speaks ro first
    first = add_partner(audience_language="ru")
    assert route(conn, first)["manager"] == "Irina Volkova"
    add_partner(manager="Boris Lungu")  # Irina and Boris now have one partner each
    boris = manager("Irina Volkova", Name="Boris Lungu", Languages="ru, en")
    team = [manager("Irina Volkova"), boris]
    second = add_partner(audience_language="ru")
    assert route(conn, second, team)["manager"] == "Boris Lungu"


def test_vacation_and_a_full_plate_send_the_partner_to_the_head(conn, add_partner):
    add_partner(manager="Andrei Popescu")
    team = [
        manager("Irina Volkova", **{"On vacation": "Yes"}),
        manager("Andrei Popescu", Max="1"),
        manager("Emily Carter"),
        manager("Victor Moraru"),
    ]
    assert route(conn, add_partner(audience_language="ru"), team) == {
        "manager": "Victor Moraru",
        "reason": "no manager available for ru",
        "load": 0,
    }


def test_partner_keeps_the_manager_they_have(conn, add_partner):
    partner_id = add_partner(manager="Emily Carter", audience_language="ru")
    assert route(conn, partner_id) == {
        "manager": "Emily Carter",
        "reason": "already assigned",
        "load": 1,
    }


def test_no_manager_and_no_head_is_an_error(conn, add_partner):
    partner_id = add_partner(audience_language="other")  # language unknown
    with pytest.raises(
        psycopg.errors.RaiseException, match="no head in the Managers sheet"
    ):
        route(conn, partner_id, MANAGERS[:3])


def test_crm_row_has_every_column_in_sheet_order(conn, add_partner):
    partner_id = add_partner(
        nickname="SteamWarden",
        platform="youtube",
        channel_url="https://www.youtube.com/@SteamWarden",
        audience_size=120000,
        audience_language="ru",
        audience_country="MD",
        offer="Sponsored integration in a weekly stream",
        channels=["form", "discord"],
        applications_count=2,
        texts="[form · 2026-12-19 10:00] Hi!\n\n[discord · 2026-12-19 10:01] Hi again!",
        score=60,
        score_breakdown="Big audience +30; Game language +20; Video platform +10",
        category="hot",
        manager="Irina Volkova",
        status="in_progress",
        first_application_at="2026-12-19 08:00+00",
        last_application_at="2026-12-19 08:01+00",
        first_response_at="2026-12-19 09:30+00",
        partner_code="STEAM1",
        players=3,
        revenue=14.98,
    )
    row = one(conn, "SELECT partner_sheet_row(%s, true)", partner_id)
    assert list(row) == HEADERS
    assert row == {
        "Partner ID": partner_id,
        "Nickname": "SteamWarden",
        "Platform": "youtube",
        "Channel": "https://www.youtube.com/@SteamWarden",
        "Audience": 120000,
        "Audience language": "ru",
        "Country": "MD",
        "Offer": "Sponsored integration in a weekly stream",
        "Channels": "form, discord",
        "Applications": 2,
        "Score": 60,
        "Score breakdown": "Big audience +30; Game language +20; Video platform +10",
        "Category": "hot",
        "Flag": "",
        "Manager": "Irina Volkova",
        "Status": "in progress",
        "First application": "2026-12-19 10:00",
        "Last application": "2026-12-19 10:01",
        "First response": "2026-12-19 11:30",
        "Partner code": "STEAM1",
        "Players": 3,
        "Revenue": 14.98,
        "Original text": "[form · 2026-12-19 10:00] Hi!\n\n[discord · 2026-12-19 10:01] Hi again!",
    }


def test_row_for_a_repeat_leaves_out_the_columns_people_own(conn, add_partner):
    row = one(conn, "SELECT partner_sheet_row(%s, false)", add_partner())
    assert list(row) == [header for header in HEADERS if header not in PEOPLE_COLUMNS]
    assert (row["Channel"], row["Audience"], row["First application"]) == (
        "",
        "",
        "2026-12-18 10:00",
    )


def test_long_original_text_keeps_the_newest_part(conn, add_partner):
    partner_id = add_partner(texts="A" * 10 + "B" * 45000)
    text = one(conn, "SELECT partner_sheet_row(%s, true)->>'Original text'", partner_id)
    assert text == "…" + "B" * 45000
