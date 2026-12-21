"""The building blocks of the Players SQL: tabs, texts, money and counts."""

import json
from datetime import date

import psycopg
import pytest
from psycopg.types.json import Jsonb


# Any rows of the Settings tab: the dead branch never reads them.
PLAYER_ROWS = [{"Setting": "whale_usd_30d", "Value": "100"}]


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def test_settings_are_found_by_name_without_case_or_spaces(conn, player_settings):
    player_settings[4]["Setting"] = " VIP_Manager "
    player_settings[4]["Value"] = " Daria Ceban "
    settings = Jsonb(player_settings)
    assert (
        one(conn, "SELECT setting_text(%s, 'vip_manager')", settings) == "Daria Ceban"
    )
    assert one(conn, "SELECT setting_number(%s, 'whale_usd_30d')", settings) == 100


def test_a_setting_number_may_have_spaces_and_commas(conn, player_settings):
    player_settings[0]["Value"] = "1 000"
    assert (
        one(conn, "SELECT setting_number(%s, 'whale_usd_30d')", Jsonb(player_settings))
        == 1000
    )


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_setting_names_itself(conn, player_settings, value):
    player_settings[1]["Value"] = value
    with pytest.raises(
        psycopg.errors.RaiseException, match='"control_share_pct" is missing or empty'
    ):
        one(
            conn, "SELECT setting_text(%s, 'control_share_pct')", Jsonb(player_settings)
        )


def test_a_missing_setting_names_itself(conn, player_settings):
    with pytest.raises(
        psycopg.errors.RaiseException, match='Settings tab: "fresh_hours"'
    ):
        one(conn, "SELECT setting_text(%s, 'fresh_hours')", Jsonb(player_settings))


def test_a_setting_that_is_not_a_number_names_itself(conn, player_settings):
    player_settings[2]["Value"] = "a week"
    with pytest.raises(
        psycopg.errors.RaiseException, match="Settings tab, message_gap_days"
    ):
        one(
            conn,
            "SELECT setting_number(%s, 'message_gap_days')",
            Jsonb(player_settings),
        )


@pytest.mark.parametrize(
    "moment, day",
    [
        ("2026-12-20 21:59+00", date(2026, 12, 20)),  # 23:59 in Chisinau
        ("2026-12-20 22:00+00", date(2026, 12, 21)),  # midnight in Chisinau
    ],
)
def test_studio_date_is_the_day_in_chisinau(conn, moment, day):
    assert one(conn, "SELECT studio_date(%s::timestamptz)", moment) == day


def test_segments_are_ready_once_the_day_has_rows(conn, add_player, add_segment):
    player_id = add_player()
    assert one(conn, "SELECT segments_ready('2026-12-21')") is False
    add_segment(player_id, "2026-12-21")
    assert one(conn, "SELECT segments_ready('2026-12-21')") is True
    assert one(conn, "SELECT segments_ready('2026-12-22')") is False


def test_campaign_rows_are_found_and_switched_on_or_off(conn, campaign_rows):
    campaign_rows[0]["Campaign"] = " Comeback_Gift "
    campaign_rows[1]["Enabled"] = "No"
    campaign_rows[3]["Enabled"] = "TRUE"
    campaigns = Jsonb(campaign_rows)
    found = one(conn, "SELECT campaign_row(%s, 'comeback_gift') ->> 'Offer'", campaigns)
    assert found == "200"
    enabled = "SELECT campaign_enabled(%s, %s)"
    assert one(conn, enabled, campaigns, "comeback_gift") is True
    assert one(conn, enabled, campaigns, "favourite_pack") is False
    assert one(conn, enabled, campaigns, "vip_level_up") is True


def test_a_missing_campaign_row_names_itself(conn, campaign_rows):
    with pytest.raises(
        psycopg.errors.RaiseException, match='Campaigns tab has no row "lucky_wheel"'
    ):
        one(conn, "SELECT campaign_enabled(%s, 'lucky_wheel')", Jsonb(campaign_rows))


@pytest.mark.parametrize(
    "campaign, language, values, text",
    [
        (
            "comeback_gift",
            "ro",
            {"gift": "200"},
            "Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale.",
        ),
        (
            "favourite_pack",
            "ru",
            {"pack": "Crystals Medium", "discount": 30},
            "Только для вас: Crystals Medium со скидкой 30% до конца недели.",
        ),
        (
            "vip_level_up",
            "en",
            {"level": "4 Platinum", "reward": 3000},
            "Congratulations! Your new VIP level is 4 Platinum. Your reward: 3000 crystals.",
        ),
    ],
)
def test_campaign_text_fills_the_placeholders(
    conn, campaign_rows, campaign, language, values, text
):
    query = "SELECT campaign_text(%s, %s, %s, %s)"
    assert (
        one(conn, query, Jsonb(campaign_rows), campaign, language, Jsonb(values))
        == text
    )


def test_an_empty_campaign_text_names_the_cell(conn, campaign_rows):
    with pytest.raises(
        psycopg.errors.RaiseException, match='whale_at_risk has no "Text en"'
    ):
        one(
            conn,
            "SELECT campaign_text(%s, 'whale_at_risk', 'en', '{}')",
            Jsonb(campaign_rows),
        )


def test_a_placeholder_typo_never_reaches_players(conn, campaign_rows):
    campaign_rows[0]["Text en"] = "We miss you! {gfit} crystals are waiting."
    with pytest.raises(
        psycopg.errors.RaiseException, match="unknown placeholder {gfit}"
    ):
        one(
            conn,
            "SELECT campaign_text(%s, 'comeback_gift', 'en', %s)",
            Jsonb(campaign_rows),
            Jsonb({"gift": "200"}),
        )


def test_an_empty_placeholder_value_names_itself(conn, campaign_rows):
    # A JSON null would make replace() return NULL: no text and no clear error.
    with pytest.raises(psycopg.errors.RaiseException, match="no value for {pack}"):
        one(
            conn,
            "SELECT campaign_text(%s, 'favourite_pack', 'en', %s)",
            Jsonb(campaign_rows),
            Jsonb({"pack": None, "discount": 30}),
        )


@pytest.mark.parametrize(
    "call",
    [
        "campaign_text(%s::jsonb, 'whale_at_risk', 'en', '{}')",  # it has no texts
        "campaign_row(%s::jsonb, 'lucky_wheel')",  # no such row
        "setting_number(%s::jsonb, 'fresh_hours')",  # no such setting
    ],
)
def test_a_branch_that_never_runs_raises_nothing(conn, campaign_rows, call):
    # The tab comes as a constant, as from an n8n query parameter. An IMMUTABLE
    # function would be evaluated while planning, even in this dead branch.
    tab = json.dumps(campaign_rows if "campaign" in call else PLAYER_ROWS)
    rows = conn.execute(
        f"SELECT CASE WHEN g > 100 THEN {call} END FROM generate_series(1, 3) AS g",
        (tab,),
    ).fetchall()
    assert rows == [(None,), (None,), (None,)]


def test_the_vip_tab_link_waits_for_the_sheet(conn):
    assert one(conn, "SELECT vip_tab_link()") is None
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('players_sheet_id', 'sheet-2')"
    )
    assert one(conn, "SELECT vip_tab_link()") == (
        "https://docs.google.com/spreadsheets/d/sheet-2/edit#gid=0"
    )
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('players_vip_gid', '417')"
    )
    assert one(conn, "SELECT vip_tab_link()") == (
        "https://docs.google.com/spreadsheets/d/sheet-2/edit#gid=417"
    )


@pytest.mark.parametrize(
    "amount, text",
    [("1120", "$1,120.00"), ("9.99", "$9.99"), ("0.5", "$0.50"), (None, "$0.00")],
)
def test_money_text(conn, amount, text):
    assert one(conn, "SELECT money_text(%s::numeric)", amount) == text


@pytest.mark.parametrize(
    "count, text", [(0, "0 pushes"), (1, "1 push"), (96, "96 pushes")]
)
def test_count_text(conn, count, text):
    assert one(conn, "SELECT count_text(%s, 'push', 'pushes')", count) == text
