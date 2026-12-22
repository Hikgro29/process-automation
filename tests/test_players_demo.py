"""The Players demos without n8n.

The builders of the special players run against SQL directly, the checks on
sample rows. The whole demos run against FakeN8n, a stand-in for n8n that
makes the SQL calls of the workflows of tasks 9-12 and writes their journal
rows, at a fixed moment.
"""

import json
import random
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from simulator import players_demo
from simulator.db import connect
from simulator.demo import N8N_URL, main
from simulator.players_demo import (
    CAMPAIGNS,
    DAILY,
    NIGHT,
    PLATINUM_PACKS,
    answer_text,
    due_timezone,
    ids_text,
    last_id,
    make_almost_platinum,
    make_leaving_whale,
    morning_lines,
    morning_rows,
    next_campaign_hour,
    night_and_morning,
    night_and_morning_results,
    used_transaction_ids,
    vip_level_up,
    vip_level_up_results,
    whale_leaving,
    whale_leaving_results,
)

UTC = timezone.utc
# 11:00 studio time on Monday, Dec 21: the campaign hour, 10:00, has come in
# Almaty (05:00 UTC) and Bucharest (08:00 UTC), not yet in London or New York.
MOMENT = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
DAY = date(2026, 12, 21)
EVENINGS = [
    datetime(2026, 11, 1, 18, 0, tzinfo=UTC) + timedelta(days=n) for n in range(50)
]


def as_demo(conn):
    """The connection as the demos use it: autocommit, dict rows.

    The add_* fixtures read rows by position, so this comes after them.
    """
    conn.commit()
    conn.autocommit = True
    conn.row_factory = dict_row
    return conn


def value(conn, query: str, *params):
    return conn.execute(query, params).fetchone()["v"]


def row_of(rows: list[dict], name: str) -> dict:
    """The row of a tab by its first cell, to change it in the test's copy."""
    return next(
        row for row in rows if name in (row.get("Setting"), row.get("Campaign"))
    )


VIP_WORKFLOW = Path(__file__).resolve().parent.parent / "workflows" / "players-vip.json"


def answer_keys() -> set[str]:
    """What the "Answer" node of Players · VIP level sends the game: the keys of
    vip_after_payment() listed in its responseBody, in [...].includes(entry[0]),
    and no others. manager_text holds the link to the sheet."""
    nodes = json.loads(VIP_WORKFLOW.read_text())["nodes"]
    [answer] = [node for node in nodes if node["name"] == "Answer"]
    body = answer["parameters"]["responseBody"]
    listed = re.search(r"\[([^\]]*)\]\.includes", body)
    assert listed, "the Answer node no longer lists its keys in [...].includes"
    return set(re.findall(r"'(\w+)'", listed.group(1)))


ANSWER_KEYS = answer_keys()


def has_player_id(row: dict) -> bool:
    """The filter of the "Sync contacts" node in Players · Night:
    String(row['Player ID'] ?? '').trim() !== ''. A blank line of the tab is not
    sent to vip_sync_contacts, which would count it as an ignored row."""
    player_id = row.get("Player ID")
    return player_id is not None and str(player_id).strip() != ""


class FakeN8n:
    """The Players workflows of tasks 9-12, without n8n.

    Each workflow makes the SQL calls of its Postgres nodes at the moment the
    test gives, in a connection of its own as n8n_app in studio time, as n8n
    does: so it sees only what the demo has committed. It writes the same
    automation_log rows. Telegram is a list of texts (as the workflow takes
    them, before its HTML escaping). The payment webhook answers first, as n8n
    does, with the keys of its "Answer" node; what comes after the answer (the
    message to the VIP manager and the journal) happens when the demo waits:
    sleep(). The tabs of the sheet are the ones the test gives, except the "VIP
    players" tab, which it keeps in memory. It models no Telegram failure: the
    whale_task_failed and vip_reminder_failed rows are not written.
    """

    def __init__(self, db_url, moment, settings, campaigns, levels):
        self.db_url, self.moment = db_url, moment
        self.settings, self.levels = Jsonb(settings), Jsonb(levels)
        self.campaigns_tab = Jsonb(campaigns)
        self.calls: list[str] = []
        self.reported: list[int] = []
        self.telegram: list[str] = []
        self.vip_tab: list[dict] = []
        self.answered: list[dict] = []
        self.sleeps = 0

    @contextmanager
    def database(self):
        conn = connect(self.db_url)
        try:
            conn.autocommit = True
            conn.row_factory = dict_row
            conn.execute("SET ROLE n8n_app")
            conn.execute("SET TIME ZONE 'Europe/Chisinau'")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def log(
        conn,
        workflow,
        action,
        result="ok",
        entity_type=None,
        entity_id=None,
        error=None,
    ):
        conn.execute(
            "INSERT INTO automation_log (workflow, entity_type, entity_id, action, result, "
            "error) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                workflow,
                entity_type,
                None if entity_id is None else str(entity_id),
                action,
                result,
                error,
            ),
        )

    def run(self, workflow_id: str) -> None:
        """n8n execute --id=...: from the "Run now" trigger to the end."""
        self.calls.append(workflow_id)
        {NIGHT: self.night, CAMPAIGNS: self.campaigns, DAILY: self.daily}[workflow_id]()

    def night(self) -> None:
        """Players · Night (Task 10)."""
        with self.database() as conn:
            fresh = value(conn, "SELECT game_data_fresh(%s) AS v", self.moment)
            if fresh["fresh"]:
                counts = value(
                    conn,
                    "SELECT recalculate_segments(%s, %s) AS v",
                    self.moment,
                    self.settings,
                )
                self.log(
                    conn,
                    "players-night",
                    "segments_recalculated",
                    entity_type="segments",
                    entity_id=counts["date"],
                )
            else:
                self.telegram.append(fresh["alert"])
                self.log(conn, "players-night", "stale_data", "skipped")
            self.rewrite_vip_tab(conn)

    def rewrite_vip_tab(self, conn) -> None:
        """The end of Players · Night, after either branch: the VIP manager's
        edits come in, then the tab is written anew from the database."""
        edited = Jsonb([row for row in self.vip_tab if has_player_id(row)])
        synced = value(conn, "SELECT vip_sync_contacts(%s) AS v", edited)
        self.log(
            conn,
            "players-night",
            "vip_contacts_synced",
            entity_id=f"{synced['updated']} updated, {synced['ignored']} ignored",
        )
        self.vip_tab = [
            row["v"]
            for row in conn.execute("SELECT vip_players_rows(%s) AS v", (self.moment,))
        ]
        self.log(conn, "players-night", "vip_tab_written", entity_id=len(self.vip_tab))

    def campaigns(self) -> None:
        """Players · Campaigns (Task 11), "Run now"."""
        with self.database() as conn:
            plan = value(
                conn,
                "SELECT plan_campaigns(%s, true, %s, %s) AS v",
                self.moment,
                self.settings,
                self.campaigns_tab,
            )
            if not plan["ready"]:
                self.log(
                    conn,
                    "players-campaigns",
                    "campaigns_waiting",
                    "skipped",
                    entity_id=plan["day"],
                )
                return
            self.log(
                conn, "players-campaigns", "campaigns_planned", entity_id=plan["day"]
            )
            for task in plan["whale_tasks"]:
                self.telegram.append(task["text"])
                self.log(
                    conn,
                    "players-campaigns",
                    "whale_task_sent",
                    entity_type="player",
                    entity_id=task["player_id"],
                )

    def daily(self) -> None:
        """Players · Daily results (Task 12)."""
        with self.database() as conn:
            evaluated = value(conn, "SELECT evaluate_campaigns(%s) AS v", self.moment)
            self.log(
                conn,
                "players-daily",
                "weeks_evaluated",
                entity_id=evaluated["evaluated"],
            )
            tab = conn.execute("SELECT campaign_results_rows() AS v").fetchall()
            self.log(conn, "players-daily", "results_tab_written", entity_id=len(tab))
            summary = value(
                conn,
                "SELECT campaign_day_summary(%s, %s) AS v",
                self.moment,
                self.settings,
            )
            self.telegram.append(summary["text"])
            self.log(conn, "players-daily", "summary_sent")
            reminders = conn.execute(
                "SELECT * FROM vip_reminders_due(%s, %s)", (self.moment, self.settings)
            ).fetchall()
            for reminder in reminders:
                self.telegram.append(reminder["text"])
                conn.execute(
                    "SELECT mark_vip_reminded(ARRAY[%s]::bigint[], %s)",
                    (reminder["player_id"], self.moment),
                )
                self.log(
                    conn,
                    "players-daily",
                    "vip_reminder_sent",
                    entity_type="player",
                    entity_id=reminder["player_id"],
                )

    def notify(self, payment_id: int) -> tuple[int, dict]:
        """POST /webhook/player-payment: Players · VIP level (Task 9), up to its answer."""
        self.reported.append(payment_id)
        with self.database() as conn:
            answer = value(
                conn,
                "SELECT vip_after_payment(%s, %s, %s, %s, %s) AS v",
                payment_id,
                self.levels,
                self.campaigns_tab,
                self.settings,
                self.moment,
            )
            if not answer["found"]:
                self.log(
                    conn,
                    "players-vip",
                    "unknown_payment",
                    "skipped",
                    error=f"no such payment {payment_id}",
                )
                return 404, {"error": "no such payment"}
        self.answered.append(answer)  # n8n's later nodes read the whole answer
        return 200, {key: val for key, val in answer.items() if key in ANSWER_KEYS}

    def after_answer(self, answer: dict) -> None:
        """Players · VIP level after its answer: the journal and the new VIP message."""
        with self.database() as conn:
            if not answer["changed"]:
                self.log(
                    conn,
                    "players-vip",
                    "no_level_change",
                    entity_type="player",
                    entity_id=answer["player_id"],
                )
                return
            self.log(
                conn,
                "players-vip",
                "level_up",
                entity_type="player",
                entity_id=answer["player_id"],
            )
            if answer["new_vip"]:
                self.telegram.append(answer["manager_text"])
                self.log(
                    conn,
                    "players-vip",
                    "new_vip_sent",
                    entity_type="player",
                    entity_id=answer["player_id"],
                )

    def sleep(self, seconds: float) -> None:
        """Time passes: n8n finishes the runs it has answered."""
        self.sleeps += 1
        while self.answered:
            self.after_answer(self.answered.pop(0))


class NightWritesNothing(FakeN8n):
    """A Night that ends without an error and without segments."""

    def night(self) -> None:
        pass


class SecondRunWritesAgain(FakeN8n):
    """Campaigns that forget "once per departure" on the second run: the first
    comeback_gift again, under another cycle key."""

    def campaigns(self) -> None:
        super().campaigns()
        if self.calls.count(CAMPAIGNS) == 2:
            with self.database() as conn:
                conn.execute(
                    "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
                    "language, body, created_at) SELECT player_id, campaign, 'again', channel, "
                    "language, body, %s FROM player_messages WHERE campaign = 'comeback_gift' "
                    "ORDER BY id LIMIT 1",
                    (self.moment,),
                )


class CronDuringDaily(FakeN8n):
    """An hourly Campaigns run (the cron) that plans a player while the Daily
    results run: a message that is nobody's fault in the demo."""

    def daily(self) -> None:
        with self.database() as conn:
            conn.execute(
                "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
                "language, body, created_at) SELECT id, 'comeback_gift', 'cron', 'push', "
                "language, 'A cron message', %s FROM players WHERE id NOT IN "
                "(SELECT player_id FROM player_messages) ORDER BY id LIMIT 1",
                (self.moment,),
            )
        super().daily()


class WrongLanguagePush(FakeN8n):
    """Campaigns whose first run also writes a push in a language the player
    does not have: favourite_pack, in "xx", for the first player with no message."""

    def campaigns(self) -> None:
        super().campaigns()
        if self.calls.count(CAMPAIGNS) == 1:
            with self.database() as conn:
                conn.execute(
                    "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
                    "language, body, created_at) SELECT id, 'favourite_pack', 'wrong', "
                    "'push', 'xx', 'A wrong push', %s FROM players WHERE id NOT IN "
                    "(SELECT player_id FROM player_messages) ORDER BY id LIMIT 1",
                    (self.moment,),
                )


class RealTimeN8n(FakeN8n):
    """Each n8n execute starts 10 s after the last, as the CLI does: the clock
    of n8n moves on while the demo runs."""

    def __init__(self, *args):
        super().__init__(*args)
        self.start = self.moment

    def run(self, workflow_id: str) -> None:
        self.moment = self.start + timedelta(seconds=10 * (len(self.calls) + 1))
        super().run(workflow_id)


class SummaryNotLogged(FakeN8n):
    """Daily results whose journal step after the summary is missing."""

    @staticmethod
    def log(
        conn,
        workflow,
        action,
        result="ok",
        entity_type=None,
        entity_id=None,
        error=None,
    ):
        if action != "summary_sent":
            FakeN8n.log(conn, workflow, action, result, entity_type, entity_id, error)


class NewVipNotSent(FakeN8n):
    """The webhook answers, but the message to the VIP manager never goes out."""

    def after_answer(self, answer: dict) -> None:
        super().after_answer({**answer, "new_vip": False})


class LevelsUpTwice(FakeN8n):
    """A webhook that does not see the level it wrote: the same payment again
    gives another vip_history row and another level-up in the answer."""

    def notify(self, payment_id: int) -> tuple[int, dict]:
        status, answer = super().notify(payment_id)
        if self.reported.count(payment_id) == 2:
            with self.database() as conn:
                conn.execute(
                    "INSERT INTO vip_history (player_id, changed_at, old_level, new_level, "
                    "reward_crystals) VALUES (%s, %s, 3, 4, 3000)",
                    (answer["player_id"], self.moment),
                )
            answer = {
                **answer,
                "changed": True,
                "old_level": 3,
                "new_level": 4,
                "level_name": "4 Platinum",
                "reward": 3000,
            }
        return status, answer


@pytest.fixture
def n8n(db_url, player_settings, campaign_rows, vip_level_rows):
    """FakeN8n at MOMENT with the tabs of the test; make(kind, ...) for a broken one."""

    def make(kind=FakeN8n, moment=MOMENT):
        return kind(db_url, moment, player_settings, campaign_rows, vip_level_rows)

    return make


def small_game(
    conn, add_player, add_sessions, add_payment, levels, sleepers: int = 120
):
    """Players of every stage at MOMENT, some of them due for a campaign.

    ActiveAnn plays every evening (active; her one payment failed, so she is
    no payer); NewNed joined 3 days ago (new);
    GoneGus left 41 days ago (churned); PackPat plays every evening and last
    bought 72 days ago (a payer: favourite_pack); the sleepers last played 16
    days ago (sleeping non-payers: comeback_gift). All in Bucharest. Last, the
    whale of make_leaving_whale in Almaty (at risk: a task). Returns the
    connection as the demos use it.
    """
    ann = add_player(nickname="ActiveAnn", registered_at="2026-10-01 10:00+00")
    add_sessions(ann, *EVENINGS)
    add_payment(ann, "2026-12-01 18:05+00", status="failed")
    ned = add_player(nickname="NewNed", registered_at="2026-12-18 10:00+00")
    add_sessions(
        ned, "2026-12-18 11:00+00", "2026-12-19 11:00+00", "2026-12-20 11:00+00"
    )
    add_sessions(
        add_player(nickname="GoneGus"), "2026-11-09 12:00+00", "2026-11-10 12:00+00"
    )
    pat = add_player(nickname="PackPat")
    add_sessions(pat, *EVENINGS)
    add_payment(pat, "2026-10-10 10:00+00")
    for number in range(1, sleepers + 1):
        add_sessions(add_player(nickname=f"Sleeper{number}"), "2026-12-05 12:00+00")
    game = as_demo(conn)
    make_leaving_whale(
        game, MOMENT, random.Random(1), "Asia/Almaty", "ru", "KZ", levels
    )
    return game


def lines(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


# --- the special players, through SQL --------------------------------------


def test_a_leaving_whale_is_at_risk_and_gets_a_task_instead_of_a_push(
    conn, add_player, player_settings, campaign_rows, vip_level_rows
):
    add_player(nickname="BrassDuke")  # taken: the whale gets the next nickname
    game = as_demo(conn)
    whale = make_leaving_whale(
        game, MOMENT, random.Random(1), "Asia/Almaty", "ru", "KZ", vip_level_rows
    )
    assert {key: whale[key] for key in whale if key != "id"} == {
        "nickname": "BrassDuke2",
        "language": "ru",
        "country": "KZ",
        "timezone": "Asia/Almaty",
        "paid": Decimal("549.89"),
        "paid_30_days": Decimal("249.95"),
        "level": 4,
    }
    played = game.execute(
        "SELECT count(*) AS n, max(started_at) AS last FROM sessions WHERE player_id = %s",
        (whale["id"],),
    ).fetchone()
    assert played["n"] == 2 * 54  # twice a day, 59 to 6 days ago
    assert MOMENT - timedelta(days=7) < played["last"] < MOMENT - timedelta(days=6)
    history = game.execute(
        "SELECT old_level, new_level, reward_crystals FROM vip_history WHERE player_id = %s",
        (whale["id"],),
    ).fetchall()
    assert history == [{"old_level": 0, "new_level": 4, "reward_crystals": 4400}]
    # Like the history: the nightly payment check finds nothing to catch up.
    levels = Jsonb(vip_level_rows)
    assert (
        game.execute("SELECT * FROM vip_missed_level_ups(%s)", (levels,)).fetchall()
        == []
    )
    # The whale task puts him on the VIP manager's list, not the builder.
    assert value(game, "SELECT count(*) AS v FROM vip_players") == 0

    value(
        game, "SELECT recalculate_segments(%s, %s) AS v", MOMENT, Jsonb(player_settings)
    )
    segment = game.execute(
        "SELECT stage, value_tier, churn_risk FROM player_segments WHERE player_id = %s",
        (whale["id"],),
    ).fetchone()
    assert segment == {"stage": "at_risk", "value_tier": "whale", "churn_risk": "high"}
    plan = value(
        game,
        "SELECT plan_campaigns(%s, true, %s, %s) AS v",
        MOMENT,
        Jsonb(player_settings),
        Jsonb(campaign_rows),
    )
    [task] = plan["whale_tasks"]
    assert task["player_id"] == whale["id"]
    assert task["text"].splitlines()[1:4] == [
        "BrassDuke2 · ru · KZ · VIP level 4",
        "Paid $249.95 in 30 days, $549.89 in all",
        "Last login 6 days ago. Churn risk: high",
    ]
    messages = game.execute(
        "SELECT campaign, channel FROM player_messages WHERE player_id = %s",
        (whale["id"],),
    ).fetchall()
    assert messages == [{"campaign": "whale_at_risk", "channel": "telegram_demo"}]


def test_one_more_purchase_takes_the_almost_platinum_player_to_the_top_level(
    conn, add_player, player_settings, campaign_rows, vip_level_rows
):
    add_player()  # the game's kingdom
    game = as_demo(conn)
    rng = random.Random(2)
    player = make_almost_platinum(game, MOMENT, rng, vip_level_rows)
    assert {
        key: player[key] for key in ("nickname", "language", "country", "paid", "level")
    } == {
        "nickname": "GoldenCog",
        "language": "en",
        "country": "US",
        "paid": Decimal("479.89"),
        "level": 3,
    }
    packs = game.execute(
        "SELECT pack FROM payments WHERE player_id = %s ORDER BY paid_at",
        (player["id"],),
    ).fetchall()
    assert [row["pack"] for row in packs] == list(PLATINUM_PACKS)
    history = game.execute(
        "SELECT old_level, new_level, reward_crystals FROM vip_history WHERE player_id = %s",
        (player["id"],),
    ).fetchall()
    assert history == [{"old_level": 0, "new_level": 3, "reward_crystals": 1400}]
    levels = Jsonb(vip_level_rows)
    assert (
        game.execute("SELECT * FROM vip_missed_level_ups(%s)", (levels,)).fetchall()
        == []
    )
    # He plays every day: an active player, not a whale at risk on a later morning.
    value(
        game, "SELECT recalculate_segments(%s, %s) AS v", MOMENT, Jsonb(player_settings)
    )
    segment = game.execute(
        "SELECT stage, churn_risk FROM player_segments WHERE player_id = %s",
        (player["id"],),
    ).fetchone()
    assert segment == {"stage": "active", "churn_risk": "low"}

    payment = players_demo.add_payment(
        game, player["id"], MOMENT, "crystals_huge", rng, used_transaction_ids(game)
    )
    answer = value(
        game,
        "SELECT vip_after_payment(%s, %s, %s, %s, %s) AS v",
        payment,
        levels,
        Jsonb(campaign_rows),
        Jsonb(player_settings),
        MOMENT,
    )
    assert {
        key: answer[key] for key in ("old_level", "new_level", "reward", "total")
    } == {
        "old_level": 3,
        "new_level": 4,
        "reward": 3000,
        "total": 529.88,
    }
    assert (answer["changed"], answer["push"], answer["new_vip"]) == (True, True, True)


def test_a_demo_player_takes_the_first_nickname_nobody_has_in_any_case(
    conn, add_player, vip_level_rows
):
    add_player(nickname="GoldenCog")
    add_player(nickname="goldencog2")
    add_player(nickname="GoldenCog12")
    game = as_demo(conn)
    player = make_almost_platinum(game, MOMENT, random.Random(3), vip_level_rows)
    assert player["nickname"] == "GoldenCog3"


def test_the_demo_players_need_a_game(conn, vip_level_rows):
    game = as_demo(conn)
    with pytest.raises(
        SystemExit, match="There is no game yet: run make backfill first"
    ):
        make_almost_platinum(game, MOMENT, random.Random(1), vip_level_rows)
    assert value(game, "SELECT count(*) AS v FROM players") == 0


ALMATY = ("Asia/Almaty", "ru", "KZ")


@pytest.mark.parametrize(
    "moment, home",
    [
        (datetime(2026, 12, 21, 4, 59, tzinfo=UTC), None),  # 06:59 studio time
        (datetime(2026, 12, 21, 5, 0, tzinfo=UTC), ALMATY),  # 07:00, 10:00 in Almaty
        (datetime(2026, 12, 21, 21, 59, tzinfo=UTC), ALMATY),  # 23:59 studio time
        (datetime(2026, 12, 21, 22, 0, tzinfo=UTC), None),  # a new studio day
        (datetime(2026, 7, 15, 4, 59, tzinfo=UTC), None),  # 07:59 studio, summer
        (datetime(2026, 7, 15, 5, 0, tzinfo=UTC), ALMATY),  # 08:00 studio, summer
    ],
)
def test_the_whale_lives_in_almaty_once_its_campaign_hour_has_come(
    conn, player_settings, moment, home
):
    assert due_timezone(as_demo(conn), moment, player_settings) == home


def test_the_campaign_hour_comes_from_the_settings_tab(conn, player_settings):
    row_of(player_settings, "campaign_local_hour")["Value"] = "23"  # 18:00 UTC there
    game = as_demo(conn)
    before = datetime(2026, 12, 21, 17, 59, tzinfo=UTC)
    assert due_timezone(game, before, player_settings) is None
    assert due_timezone(game, before + timedelta(minutes=1), player_settings) == ALMATY


ALMATY_HOUR = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)  # 10:00 in Almaty
CHISINAU_HOUR = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)  # 10:00 in Chisinau


@pytest.mark.parametrize(
    "moment, expected",
    [
        (datetime(2026, 12, 21, 4, 54, 59, tzinfo=UTC), None),  # 5 min 1 s before
        (datetime(2026, 12, 21, 4, 55, tzinfo=UTC), (ALMATY_HOUR, "Asia/Almaty")),
        (datetime(2026, 12, 21, 4, 59, 59, tzinfo=UTC), (ALMATY_HOUR, "Asia/Almaty")),
        (ALMATY_HOUR, None),  # begun: "Run now" takes those players
        (datetime(2026, 12, 21, 5, 0, 30, tzinfo=UTC), None),
        (datetime(2026, 12, 21, 7, 54, 59, tzinfo=UTC), None),
        (datetime(2026, 12, 21, 7, 55, tzinfo=UTC), (CHISINAU_HOUR, "Europe/Chisinau")),
        (CHISINAU_HOUR, None),
        (datetime(2026, 12, 21, 8, 0, 30, tzinfo=UTC), None),
    ],
)
def test_the_next_campaign_hour_is_the_one_that_begins_within_five_minutes(
    conn, add_player, player_settings, moment, expected
):
    add_player(timezone="Europe/Chisinau")
    add_player(timezone="Asia/Almaty")
    assert next_campaign_hour(as_demo(conn), moment, player_settings) == expected


def test_the_next_campaign_hour_looks_at_the_time_zones_with_players_and_the_tab(
    conn, add_player, player_settings
):
    add_player(timezone="Europe/Chisinau")
    game = as_demo(conn)
    almaty = datetime(2026, 12, 21, 4, 57, tzinfo=UTC)
    assert next_campaign_hour(game, almaty, player_settings) is None  # nobody in Almaty
    row_of(player_settings, "campaign_local_hour")["Value"] = "11"
    eleven = datetime(2026, 12, 21, 8, 57, tzinfo=UTC)  # 11:00 in Chisinau: 09:00 UTC
    assert next_campaign_hour(game, eleven, player_settings) == (
        datetime(2026, 12, 21, 9, 0, tzinfo=UTC),
        "Europe/Chisinau",
    )


# --- the checks, on sample rows --------------------------------------------


def morning_sample() -> dict:
    """What a good players-night-and-morning run reads."""
    return {
        "day": DAY,
        "players": 13620,
        "no_segment": [],
        "stages": {"new": 1047, "active": 2019, "at_risk": 319, "sleeping": 2325, "churned": 7910},
        "payers": 617,
        "payers_without_rfm": [],
        "rfm_without_payment": [],
        "campaigns": {
            "comeback_gift": {"messages": 107, "pushes": 96, "control": 11, "tasks": 0, "this_run": 107},
            "favourite_pack": {"messages": 2, "pushes": 2, "control": 0, "tasks": 0, "this_run": 2},
            "whale_at_risk": {"messages": 1, "pushes": 0, "control": 0, "tasks": 1, "this_run": 1},
        },
        "gap_days": Decimal("7"),
        "control_pct": Decimal("10"),
        "bad_pushes": [],
        "too_close": [],
        "second_run": 0,
        "example": {
            "language": "ro",
            "body": "Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale.",
        },
        "summary": [{"result": "ok", "error": None}],
    }  # fmt: skip


def problems(results: list[tuple[str, str | None]]) -> list[str]:
    return [problem for _, problem in results if problem]


def test_the_night_and_the_morning_pass_when_every_check_holds():
    results = night_and_morning_results(morning_sample())
    assert results == [
        ("a segment of Dec 21 for each of 13,620 players", None),
        ("all five stages: new, active, at_risk, sleeping, churned", None),
        ("RFM for each of 617 payers and nobody else", None),
        ("campaign messages of Dec 21: 110, 110 of them from this run", None),
        ("control group 10.1% of 109 messages, expected 10% ± 8.6%", None),
        (
            "every push of Dec 21 went to a player who allows pushes, "
            "in the player's language",
            None,
        ),
        ("no player has two campaign messages within 7 days", None),
        ("the second run of Campaigns added nothing", None),
        ("the daily summary went to Telegram: summary_sent ok", None),
    ]


def test_the_morning_in_numbers():
    assert morning_lines(morning_sample()) == [
        "Segments of Dec 21: new 1,047, active 2,019, at_risk 319, sleeping 2,325, "
        "churned 7,910.",
        "Campaign messages of Dec 21:",
        "  comeback_gift   96 pushes, 11 in the control group",
        "  favourite_pack  2 pushes, 0 in the control group",
        "  whale_at_risk   1 task for the VIP manager",
        "Example push (ro): Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale.",
    ]


def test_the_night_fails_on_missing_segments_stages_and_rfm():
    rows = morning_sample()
    rows["no_segment"] = [3, 5, 8, 13, 21, 34, 55]
    rows["stages"].pop("at_risk")
    rows["payers_without_rfm"] = [7]
    rows["rfm_without_payment"] = [9, 11]
    assert problems(night_and_morning_results(rows)) == [
        "7 players without one: #3, #5, #8, #13, #21 and 2 more",
        "no player at stage at_risk",
        "no RFM for 1 payer: #7; RFM for 2 players who never paid: #9, #11",
    ]


def test_the_morning_fails_without_campaign_messages():
    rows = morning_sample()
    for counts in rows["campaigns"].values():
        counts.update(messages=0, pushes=0, control=0, tasks=0, this_run=0)
    results = night_and_morning_results(rows)
    assert problems(results) == ["no campaign message on Dec 21"]
    # The control group check has nothing to judge, and says so.
    assert (
        "control group: 0 messages, too few to judge (fewer than 30)",
        None,
    ) in results


def test_the_control_share_is_judged_within_three_standard_deviations():
    rows = morning_sample()
    gift = rows["campaigns"]["comeback_gift"]  # favourite_pack adds 2 pushes

    def judge(pushes: int, control: int) -> tuple[str, str | None]:
        """The control group check with these comeback_gift rows."""
        gift.update(messages=pushes + control, pushes=pushes, control=control)
        results = night_and_morning_results(rows)
        [found] = [result for result in results if result[0].startswith("control")]
        return found

    # 100 messages: 10% ± 9.0%; the edges themselves, 1% and 19%, pass
    assert judge(79, 19) == (
        "control group 19.0% of 100 messages, expected 10% ± 9.0%",
        None,
    )
    assert judge(97, 1)[1] is None
    assert judge(78, 20)[1] == "20.0% is outside 1.0–19.0%"
    # a broken control group: nobody in it, or half the players
    assert judge(98, 0)[1] == "0.0% is outside 1.0–19.0%"
    assert judge(53, 55)[1] == "50.0% is outside 1.4–18.6%"
    # chance alone: 5 of 108 and 17 of 109 were mornings of the history
    assert (judge(101, 5)[1], judge(90, 17)[1]) == (None, None)
    # 30 messages, the fewest judged: 10% ± 16.4%. 10% of 30 is 3 players, so
    # even an empty control group is within chance.
    assert judge(21, 7) == (
        "control group 23.3% of 30 messages, expected 10% ± 16.4%",
        None,
    )
    assert judge(28, 0)[1] is None
    assert judge(20, 8)[1] == "26.7% is outside 0.0–26.4%"
    assert judge(20, 7) == (
        "control group: 29 messages, too few to judge (fewer than 30)",
        None,
    )
    # the share expected is the one of the Settings tab
    rows["control_pct"] = Decimal("20")
    assert judge(78, 20) == (
        "control group 20.0% of 100 messages, expected 20% ± 12.0%",
        None,
    )


def test_the_morning_fails_on_a_push_against_the_players_settings():
    rows = morning_sample()
    rows["bad_pushes"] = [4, 9]
    assert problems(night_and_morning_results(rows)) == [
        "a push went to 2 players with pushes off or another language: #4, #9"
    ]
    rows["bad_pushes"] = [7]
    assert problems(night_and_morning_results(rows)) == [
        "a push went to 1 player with pushes off or another language: #7"
    ]
    rows["bad_pushes"] = list(range(1, 9))
    assert problems(night_and_morning_results(rows)) == [
        "a push went to 8 players with pushes off or another language: "
        "#1, #2, #3, #4, #5 and 3 more"
    ]


def test_the_morning_fails_on_two_messages_in_a_week_a_second_run_or_no_summary():
    rows = morning_sample()
    rows["too_close"] = [4]
    rows["second_run"] = 3
    rows["summary"] = []
    assert problems(night_and_morning_results(rows)) == [
        "1 player has two: #4",
        "it wrote 3 messages",
        "no summary_sent row since the demo started",
    ]
    rows["summary"] = [{"result": "error", "error": "chat not found"}]
    assert (
        problems(night_and_morning_results(rows))[-1]
        == "summary_sent error: chat not found"
    )


def test_the_day_finds_players_without_a_segment_and_rfm_where_it_does_not_belong(
    conn, add_player, add_payment, add_segment
):
    full = {"r_score": 3, "f_score": 3, "m_score": 3, "rfm_group": "regular"}
    rated = add_player(nickname="Rated")
    add_payment(rated, "2026-12-01 10:00+00")
    add_segment(rated, DAY, value_tier="payer", **full)
    half = add_player(nickname="HalfRated")  # scores without a group
    add_payment(half, "2026-12-01 10:00+00")
    add_segment(half, DAY, value_tier="payer", **{**full, "rfm_group": None})
    failed = add_player(nickname="FailedOnly")  # a failed payment makes no payer
    add_payment(failed, "2026-12-01 10:00+00", status="failed")
    add_segment(failed, DAY)
    stray = add_player(nickname="Stray")  # RFM without a payment
    add_segment(stray, DAY, **full)
    missing = add_player(nickname="Missing")
    add_segment(missing, DAY - timedelta(days=1))  # yesterday's segment only
    add_player(
        nickname="Later", registered_at=MOMENT + timedelta(minutes=1)
    )  # after the start
    marks = {"log": 0, "first": 0, "second": 0, "third": 0}
    rows = morning_rows(as_demo(conn), DAY, MOMENT, Decimal("7"), Decimal("10"), marks)
    assert (rows["players"], rows["no_segment"]) == (5, [missing])
    assert (rows["payers"], rows["payers_without_rfm"]) == (2, [half])
    assert rows["rfm_without_payment"] == [stray]


def test_the_day_counts_campaign_messages_and_the_gap_as_the_campaigns_do(
    conn, add_player
):
    ann, bob, cid = (add_player(nickname=name) for name in ("Ann", "Bob", "Cid"))
    game = as_demo(conn)

    def message(player, campaign, channel, created_at, body="An earlier one"):
        game.execute(
            "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, "
            "body, is_control, created_at) VALUES (%s, %s, %s, %s, 'ro', %s, %s, %s)",
            (
                player,
                campaign,
                f"{campaign}-{body}",
                channel,
                body,
                channel == "none",
                created_at,
            ),
        )

    message(ann, "vip_level_up", "push", MOMENT - timedelta(days=2))  # not limited
    message(
        bob, "comeback_gift", "none", MOMENT - timedelta(days=3)
    )  # control rows count
    message(
        cid, "whale_at_risk", "telegram_demo", MOMENT - timedelta(days=7)
    )  # 7 days: fine
    first = last_id(game, "player_messages")
    message(ann, "vip_level_up", "push", MOMENT, "Congratulations")  # not a campaign
    message(ann, "comeback_gift", "none", MOMENT, "Gift for Ann")  # the control group
    message(bob, "comeback_gift", "push", MOMENT, "Gift for Bob")
    message(cid, "comeback_gift", "push", MOMENT, "Gift for Cid")
    marks = {"log": 0, "first": first, "second": first + 4, "third": first + 4}
    rows = morning_rows(game, DAY, MOMENT, Decimal("7"), Decimal("10"), marks)
    assert rows["campaigns"] == {
        "comeback_gift": {
            "messages": 3,
            "pushes": 2,
            "control": 1,
            "tasks": 0,
            "this_run": 3,
        },
        "favourite_pack": {
            "messages": 0,
            "pushes": 0,
            "control": 0,
            "tasks": 0,
            "this_run": 0,
        },
        "whale_at_risk": {
            "messages": 0,
            "pushes": 0,
            "control": 0,
            "tasks": 0,
            "this_run": 0,
        },
    }
    assert rows["too_close"] == [bob]
    assert rows["example"] == {"language": "ro", "body": "Gift for Bob"}
    assert rows["second_run"] == 0


def test_the_day_finds_pushes_that_go_against_the_players_settings(conn, add_player):
    fine = add_player(nickname="Fine")
    silent = add_player(nickname="Silent", push_enabled=False)
    foreign = add_player(nickname="Foreign", language="en")
    # Each row the check must leave out belongs to a player of its own, who
    # would be reported if the filter that leaves the row out were missing.
    quiet = add_player(nickname="Quiet", push_enabled=False)
    whale = add_player(nickname="Whale", push_enabled=False)
    stranger = add_player(nickname="Stranger", language="en")
    other = add_player(nickname="Other")
    later = add_player(nickname="Later")
    game = as_demo(conn)

    def message(player, campaign, channel, created_at=MOMENT, language="ro"):
        game.execute(
            "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, "
            "body, is_control, created_at) VALUES (%s, %s, %s, %s, %s, 'Text', %s, %s)",
            (
                player,
                campaign,
                f"{campaign}-{created_at:%d}",
                channel,
                language,
                channel == "none",
                created_at,
            ),
        )

    message(fine, "comeback_gift", "push")  # in the player's language, pushes on
    message(silent, "comeback_gift", "push")  # pushes off
    message(foreign, "favourite_pack", "push")  # ro for a player of en
    message(quiet, "favourite_pack", "none")  # pushes off, but a control row
    message(whale, "whale_at_risk", "telegram_demo")  # pushes off, but a task
    message(stranger, "vip_level_up", "push")  # ro for en, but not a push campaign
    day = timedelta(days=1)
    message(other, "comeback_gift", "push", MOMENT - day, "xx")  # yesterday
    message(later, "comeback_gift", "push", MOMENT + day, "xx")  # tomorrow
    marks = {"log": 0, "first": 0, "second": 0, "third": 0}
    rows = morning_rows(game, DAY, MOMENT, Decimal("7"), Decimal("10"), marks)
    assert rows["bad_pushes"] == [silent, foreign]


def test_the_second_run_counts_what_came_between_its_marks(conn, add_player):
    players = [add_player(nickname=f"Player{n}") for n in range(4)]
    game = as_demo(conn)
    marks = {"log": 0}
    for name, player in zip(("first", "second", "third"), players):
        game.execute(
            "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
            "language, body, created_at) VALUES (%s, 'comeback_gift', 'k', 'push', "
            "'ro', 'Text', %s)",
            (player, MOMENT),
        )
        marks[name] = last_id(game, "player_messages")  # after the message
    game.execute(
        "INSERT INTO player_messages (player_id, campaign, cycle_key, channel, "
        "language, body, created_at) VALUES (%s, 'comeback_gift', 'k', 'push', "
        "'ro', 'Text', %s)",
        (players[3], MOMENT),
    )  # after the third mark: a cron run during the Daily results
    rows = morning_rows(game, DAY, MOMENT, Decimal("7"), Decimal("10"), marks)
    assert rows["campaigns"]["comeback_gift"]["messages"] == 4
    assert rows["second_run"] == 1  # the one between "second" and "third"


def test_ids_are_shown_five_at_most():
    assert ids_text([1, 2]) == "#1, #2"
    assert ids_text(list(range(1, 9))) == "#1, #2, #3, #4, #5 and 3 more"


def whale_sample() -> dict:
    """What a good players-whale-leaving run reads."""
    return {
        "player": {"id": 13621, "nickname": "BrassDuke"},
        "day": DAY,
        "segment": {"stage": "at_risk", "value_tier": "whale", "churn_risk": "high"},
        "messages": [
            {
                "campaign": "whale_at_risk",
                "channel": "telegram_demo",
                "is_control": False,
            }
        ],
        "listed": {"manager": "Daria Ceban"},
        "logged": [{"result": "ok", "error": None}],
    }


def test_the_whale_passes_when_the_manager_gets_the_task():
    assert whale_leaving_results(whale_sample()) == [
        ("segment of Dec 21: at_risk, whale, churn risk high", None),
        ("a task for the VIP manager: whale_at_risk via telegram_demo", None),
        ("no push to BrassDuke", None),
        ("BrassDuke is on the VIP manager's list: Daria Ceban", None),
        ("whale_task_sent ok", None),
    ]


def test_the_whale_fails_on_the_wrong_segment_or_without_one():
    rows = whale_sample()
    rows["segment"] = {"stage": "sleeping", "value_tier": "whale", "churn_risk": "high"}
    assert problems(whale_leaving_results(rows)) == ["sleeping, whale, churn risk high"]
    rows["segment"] = None
    assert problems(whale_leaving_results(rows)) == ["no segment of Dec 21"]


def test_the_whale_fails_on_a_push_instead_of_the_task():
    rows = whale_sample()
    rows["messages"] = [
        {"campaign": "favourite_pack", "channel": "push", "is_control": False}
    ]
    rows["listed"], rows["logged"] = None, []
    assert problems(whale_leaving_results(rows)) == [
        "no whale_at_risk row",
        "a push: favourite_pack",
        "not in vip_players",
        "no whale_task_sent row for BrassDuke",
    ]


def vip_sample() -> dict:
    """What a good players-vip-level-up run reads."""
    return {
        "player": {"id": 13622, "nickname": "GoldenCog", "language": "en"},
        "expected": {"old": 3, "new": 4, "reward": 3000},
        "first": (
            200,
            {
                "found": True,
                "changed": True,
                "old_level": 3,
                "new_level": 4,
                "level_name": "4 Platinum",
                "reward": 3000,
                "new_vip": True,
            },
        ),
        "level": 4,
        "history": [{"old_level": 3, "new_level": 4, "reward_crystals": 3000}],
        "congratulations": [
            {"cycle_key": "level-4", "channel": "push", "language": "en"}
        ],
        "listed": {"manager": "Daria Ceban"},
        "logged": [{"result": "ok", "error": None}],
        "second": (200, {"found": True, "changed": False, "level": 4}),
        "added": {"vip_history": 0, "player_messages": 0, "vip_players": 0},
    }


def test_the_level_up_passes_when_every_check_holds():
    assert vip_level_up_results(vip_sample()) == [
        ("n8n answered 200 with a level-up", None),
        ("level 3 -> 4", None),
        ("vip_history 3 -> 4, reward 3000 crystals", None),
        ("congratulation push in en", None),
        ("GoldenCog is on the VIP manager's list: Daria Ceban", None),
        ("new_vip_sent ok", None),
        ("the same payment again: no change and no new rows", None),
    ]


def test_the_level_up_fails_when_n8n_does_not_know_the_payment():
    rows = vip_sample()
    rows["first"] = (404, {"error": "no such payment"})
    rows.update(level=3, history=[], congratulations=[], listed=None, logged=None)
    assert problems(vip_level_up_results(rows)) == [
        "n8n 404: no such payment",
        "level 3",
        "no new vip_history row",
        "no congratulation",
        "not in vip_players",
        "no new VIP in the answer of n8n",
    ]


def test_the_level_up_fails_on_a_wrong_reward_or_congratulation():
    rows = vip_sample()
    rows["history"][0]["reward_crystals"] = 1000
    rows["congratulations"][0].update(channel="none", language="ro")
    assert problems(vip_level_up_results(rows)) == [
        "vip_history 3 -> 4, reward 1000 crystals",
        "congratulation via none in ro",
    ]


def test_the_level_up_fails_when_the_same_payment_changes_something_again():
    rows = vip_sample()
    rows["second"] = (200, {**rows["first"][1]})
    rows["added"].update(vip_history=1, player_messages=1)
    assert problems(vip_level_up_results(rows)) == [
        "n8n 200: level 3 -> 4 (4 Platinum), reward 3000 crystals, a new VIP; "
        "new rows: vip_history +1, player_messages +1"
    ]


def test_the_answer_of_n8n_in_short():
    assert (
        answer_text(200, {"changed": False, "level": 4})
        == "n8n 200: no change, level 4"
    )
    assert answer_text(403, {}) == (
        "n8n 403: check GAME_WEBHOOK_TOKEN in .env, then run make n8n-setup"
    )
    assert answer_text(
        404, {"code": 404, "message": "The requested webhook is not registered."}
    ) == ("n8n 404: The requested webhook is not registered.")
    assert answer_text(500, {}) == "n8n 500: see the executions in n8n"


# --- the stand-in for n8n, against the workflows as built ---------------------


def journal(conn, workflow: str) -> list[tuple]:
    """The automation_log rows of a workflow: (entity_type, entity_id, action, result)."""
    return [
        (row["entity_type"], row["entity_id"], row["action"], row["result"])
        for row in conn.execute(
            "SELECT entity_type, entity_id, action, result FROM automation_log "
            "WHERE workflow = %s ORDER BY id",
            (workflow,),
        )
    ]


def test_the_fakes_answer_keys_are_read_from_the_workflow():
    assert ANSWER_KEYS  # the Answer node lists its keys
    assert {"found", "changed", "player_id", "new_vip"} <= ANSWER_KEYS
    assert not ANSWER_KEYS & {"manager_text", "reason"}


def test_the_webhook_answers_with_the_keys_of_the_workflow_and_nothing_else(
    conn, add_player, add_payment, vip_level_rows, n8n
):
    """The "Answer" node of Players · VIP level drops manager_text (it holds the
    link to the sheet) and reason; n8n's own nodes still read manager_text."""
    failed = add_payment(
        add_player(nickname="FailedFay"), "2026-12-01 10:00+00", status="failed"
    )
    game = as_demo(conn)
    rng = random.Random(2)
    player = make_almost_platinum(game, MOMENT, rng, vip_level_rows)
    bought = players_demo.add_payment(
        game, player["id"], MOMENT, "crystals_huge", rng, used_transaction_ids(game)
    )
    fake = n8n()
    status, answer = fake.notify(bought)
    assert status == 200
    assert set(answer) == ANSWER_KEYS - {"level"}  # a level-up answer has no "level"
    assert fake.answered[0]["manager_text"].startswith("👑 New VIP · for Daria Ceban")
    assert "manager_text" not in answer
    # A payment that failed comes back with a reason, which the game never sees.
    status, answer = fake.notify(failed)
    assert fake.answered[1]["reason"] == "the payment is failed"
    assert answer == {
        "found": True,
        "changed": False,
        "player_id": fake.answered[1]["player_id"],
        "level": 0,
    }


def test_the_night_logs_what_the_sync_took_and_ignored_and_skips_blank_rows(
    conn, add_player, add_sessions, add_payment, vip_level_rows, n8n
):
    """Players · Night: the VIP manager's edits come in, rows with no Player ID
    do not go to vip_sync_contacts (a blank line is not an ignored row), and
    "Log synced" writes "N updated, M ignored"."""
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=1
    )
    fake = n8n()
    fake.night()
    fake.campaigns()  # the whale task puts the whale on the VIP manager's list
    fake.night()
    [whale_row] = fake.vip_tab
    assert (whale_row["Last contact"], whale_row["Notes"]) == ("", "")

    # The manager calls the whale and writes a note; the tab has blank lines.
    whale_row.update({"Last contact": "2026-12-21", "Notes": "Called, will return"})
    blank = {header: "" for header in whale_row}
    fake.vip_tab = [
        whale_row,
        blank,
        {**blank, "Player ID": None},
        {**blank, "Player ID": "  "},
    ]
    fake.night()
    # The date is one the sync cannot read: the note is taken, the date not.
    fake.vip_tab[0]["Last contact"] = "someday"
    fake.vip_tab[0]["Notes"] = "Called again"
    fake.night()
    assert [
        row
        for row in journal(game, "players-night")
        if row[2] != "segments_recalculated"
    ] == [
        (None, "0 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "0", "vip_tab_written", "ok"),
        (None, "0 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "1", "vip_tab_written", "ok"),
        (None, "1 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "1", "vip_tab_written", "ok"),
        (None, "1 updated, 1 ignored", "vip_contacts_synced", "ok"),
        (None, "1", "vip_tab_written", "ok"),
    ]


def test_a_night_on_old_game_data_still_takes_in_the_contacts_and_rewrites_the_tab(
    conn, add_player, add_sessions, add_payment, vip_level_rows, n8n
):
    """Players · Night without fresh game data: the alert and stale_data, no
    segments, then the "VIP players" tab as on a fresh night. A VIP who came
    after the last fresh night appears in the tab, and the VIP manager's
    contact reaches the database."""
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=1
    )
    fresh = n8n()
    fresh.night()  # the list is empty
    fresh.campaigns()  # the whale task puts the whale on the VIP manager's list
    stale = n8n(moment=MOMENT + timedelta(days=2))  # no session in 36 hours
    stale.night()
    [whale_row] = stale.vip_tab
    assert whale_row["Nickname"] == players_demo.WHALE_NICKNAME
    whale_row.update({"Last contact": "2026-12-22", "Notes": "Called, will return"})
    stale.night()
    assert journal(game, "players-night") == [
        ("segments", DAY.isoformat(), "segments_recalculated", "ok"),
        (None, "0 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "0", "vip_tab_written", "ok"),
        (None, None, "stale_data", "skipped"),
        (None, "0 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "1", "vip_tab_written", "ok"),
        (None, None, "stale_data", "skipped"),
        (None, "1 updated, 0 ignored", "vip_contacts_synced", "ok"),
        (None, "1", "vip_tab_written", "ok"),
    ]
    contact = value(game, "SELECT last_contact AS v FROM vip_players")
    assert contact == date(2026, 12, 22)
    assert value(game, "SELECT max(segment_date) AS v FROM player_segments") == DAY
    assert [text.splitlines()[0] for text in stale.telegram] == [
        "🚨 Automation alert · for admin",
        "🚨 Automation alert · for admin",
    ]


def test_the_daily_results_journal_and_reminders_are_those_of_the_workflow(
    conn, add_player, add_sessions, add_payment, vip_level_rows, n8n
):
    """Players · Daily results: weeks_evaluated, results_tab_written and
    summary_sent are about no player; each reminder is about its player and is
    marked once."""
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=1
    )
    first = n8n()
    first.night()
    first.campaigns()  # the whale is on the list from MOMENT
    whale = value(game, "SELECT id AS v FROM players WHERE nickname = 'BrassDuke'")
    later = MOMENT + timedelta(days=3)  # vip_contact_days is 2
    daily = n8n(moment=later)
    daily.daily()
    daily.daily()  # the reminder was marked: the second run sends the summary only
    assert journal(game, "players-daily") == [
        (None, "0", "weeks_evaluated", "ok"),
        (None, "0", "results_tab_written", "ok"),
        (None, None, "summary_sent", "ok"),
        ("player", str(whale), "vip_reminder_sent", "ok"),
        (None, "0", "weeks_evaluated", "ok"),
        (None, "0", "results_tab_written", "ok"),
        (None, None, "summary_sent", "ok"),
    ]
    assert [text.splitlines()[0] for text in daily.telegram] == [
        "📣 Player campaigns · for Mihai Rotaru (studio head)",
        "⏰ VIP reminder · for Daria Ceban (VIP manager)",
        "📣 Player campaigns · for Mihai Rotaru (studio head)",
    ]
    assert value(game, "SELECT reminded_at AS v FROM vip_players") == later


# --- the whole demos, with the stand-in for n8n -----------------------------


def test_the_night_and_the_morning_pass_with_the_workflows_doing_their_job(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(conn, add_player, add_sessions, add_payment, vip_level_rows)
    fake = n8n()
    night_and_morning(game, fake.run, lambda: MOMENT, player_settings)
    assert fake.calls == [NIGHT, CAMPAIGNS, CAMPAIGNS, DAILY]
    assert lines(capsys) == [
        "Game data is fresh: the last session at Dec 20, 20:00 (studio time).",
        'Running "Players · Night" now (n8n execute)...',
        'Running "Players · Campaigns" now (n8n execute)...',
        'Running "Players · Campaigns" again (n8n execute)...',
        'Running "Players · Daily results" now (n8n execute)...',
        "Segments of Dec 21: new 1, active 2, at_risk 1, sleeping 120, churned 1.",
        "Campaign messages of Dec 21:",
        "  comeback_gift   110 pushes, 10 in the control group",
        "  favourite_pack  1 push, 0 in the control group",
        "  whale_at_risk   1 task for the VIP manager",
        "Example push (ro): Doar pentru tine: Crystals Medium cu 30% reducere până la "
        "sfârșitul săptămânii.",
        "PASS  a segment of Dec 21 for each of 125 players",
        "PASS  all five stages: new, active, at_risk, sleeping, churned",
        "PASS  RFM for each of 2 payers and nobody else",
        "PASS  campaign messages of Dec 21: 122, 122 of them from this run",
        "PASS  control group 8.3% of 121 messages, expected 10% ± 8.2%",
        "PASS  every push of Dec 21 went to a player who allows pushes, "
        "in the player's language",
        "PASS  no player has two campaign messages within 7 days",
        "PASS  the second run of Campaigns added nothing",
        "PASS  the daily summary went to Telegram: summary_sent ok",
        "players-night-and-morning: PASS (9 checks)",
    ]
    # Telegram: the whale task, then the summary of yesterday, which had no campaigns.
    assert [text.splitlines()[0] for text in fake.telegram] == [
        "🐋 Whale at risk · for Daria Ceban (VIP manager)",
        "📣 Player campaigns · for Mihai Rotaru (studio head)",
    ]


def test_the_morning_counts_the_whole_day_when_an_hourly_run_came_first(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    hourly = n8n(moment=MOMENT - timedelta(minutes=30))  # 10:30 studio time
    hourly.night()
    hourly.campaigns()
    night_and_morning(game, n8n().run, lambda: MOMENT, player_settings)
    out = lines(capsys)
    assert "PASS  campaign messages of Dec 21: 5, 0 of them from this run" in out
    assert out[-1] == "players-night-and-morning: PASS (9 checks)"


def test_the_night_and_the_morning_fail_when_the_night_writes_nothing(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    with pytest.raises(SystemExit) as stopped:
        night_and_morning(
            game, n8n(NightWritesNothing).run, lambda: MOMENT, player_settings
        )
    assert stopped.value.code == 1
    out = lines(capsys)
    assert [line for line in out if line.startswith("FAIL")] == [
        "FAIL  a segment of Dec 21 for each of 8 players: 8 players without one: "
        "#1, #2, #3, #4, #5 and 3 more",
        "FAIL  all five stages: new, active, at_risk, sleeping, churned: no player at stage "
        "new, active, at_risk, sleeping, churned",
        "FAIL  RFM for each of 2 payers and nobody else: no RFM for 2 payers: #4, #8",
        "FAIL  campaign messages of Dec 21: 0, 0 of them from this run: "
        "no campaign message on Dec 21",
    ]
    assert out[-1] == "players-night-and-morning: FAIL (4 of 9 checks failed)"


def test_the_night_and_the_morning_fail_when_a_second_run_writes_again(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    with pytest.raises(SystemExit):
        night_and_morning(
            game, n8n(SecondRunWritesAgain).run, lambda: MOMENT, player_settings
        )
    out = lines(capsys)
    assert "PASS  campaign messages of Dec 21: 6, 5 of them from this run" in out
    assert [line for line in out if line.startswith("FAIL")] == [
        "FAIL  no player has two campaign messages within 7 days: 1 player has two: #5",
        "FAIL  the second run of Campaigns added nothing: it wrote 1 message",
    ]


def test_the_night_and_the_morning_fail_without_the_summary_in_the_journal(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    with pytest.raises(SystemExit):
        night_and_morning(
            game, n8n(SummaryNotLogged).run, lambda: MOMENT, player_settings
        )
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  the daily summary went to Telegram: summary_sent ok: "
        "no summary_sent row since the demo started"
    ]


def test_the_night_and_the_morning_fail_on_a_summary_row_from_before_the_demo(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    game.execute(
        "INSERT INTO automation_log (workflow, action, result) "
        "VALUES ('players-daily', 'summary_sent', 'ok')"
    )  # yesterday's
    with pytest.raises(SystemExit):
        night_and_morning(
            game, n8n(SummaryNotLogged).run, lambda: MOMENT, player_settings
        )
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  the daily summary went to Telegram: summary_sent ok: "
        "no summary_sent row since the demo started"
    ]


def test_the_night_and_the_morning_fail_when_a_push_goes_against_the_players_language(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    with pytest.raises(SystemExit):
        night_and_morning(
            game, n8n(WrongLanguagePush).run, lambda: MOMENT, player_settings
        )
    out = lines(capsys)
    assert [line for line in out if line.startswith("FAIL")] == [
        "FAIL  every push of Dec 21 went to a player who allows pushes, in the player's "
        "language: a push went to 1 player with pushes off or another language: #1"
    ]
    assert out[-1] == "players-night-and-morning: FAIL (1 of 9 checks failed)"


def test_the_night_and_the_morning_pass_when_a_cron_run_plans_players_during_the_daily_results(
    conn,
    add_player,
    add_sessions,
    add_payment,
    player_settings,
    vip_level_rows,
    n8n,
    capsys,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=3
    )
    night_and_morning(game, n8n(CronDuringDaily).run, lambda: MOMENT, player_settings)
    out = lines(capsys)
    assert "PASS  the second run of Campaigns added nothing" in out
    assert out[-1] == "players-night-and-morning: PASS (9 checks)"


def test_the_night_and_the_morning_stop_on_stale_game_data(
    conn, add_player, add_sessions, player_settings, n8n
):
    add_sessions(add_player(), "2026-12-19 17:00+00")  # 40 hours before MOMENT
    fake = n8n()
    with pytest.raises(SystemExit) as stopped:
        night_and_morning(as_demo(conn), fake.run, lambda: MOMENT, player_settings)
    assert str(stopped.value) == (
        "players-night-and-morning: no new game data since Dec 19, 19:00 (studio time), "
        "so the Night would not recalculate the segments. Run make backfill or make live first."
    )
    assert fake.calls == []


def test_the_night_and_the_morning_stop_before_the_first_campaign_hour(
    conn, add_player, add_sessions, player_settings, n8n
):
    add_sessions(add_player(), *EVENINGS)
    early = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # 06:30 studio time
    fake = n8n(moment=early)
    with pytest.raises(SystemExit, match="players-night-and-morning: too early"):
        night_and_morning(as_demo(conn), fake.run, lambda: early, player_settings)
    assert fake.calls == []


def test_the_night_and_the_morning_stop_just_before_a_campaign_hour(
    conn, add_player, add_sessions, player_settings, n8n
):
    add_sessions(add_player(timezone="Europe/Chisinau"), *EVENINGS)
    near = datetime(2026, 12, 21, 7, 58, tzinfo=UTC)  # 09:58 studio time
    fake = n8n(moment=near)
    with pytest.raises(SystemExit) as stopped:
        night_and_morning(as_demo(conn), fake.run, lambda: near, player_settings)
    assert str(stopped.value) == (
        "players-night-and-morning: the campaign hour of the players in Europe/Chisinau "
        "begins at 10:00 studio time. Two runs of Campaigns around it would plan "
        "different players, and the check that the second run adds nothing would fail "
        "without a fault. Run the demo after 10:00."
    )
    assert fake.calls == []


@pytest.mark.parametrize(
    "start",
    [
        datetime(
            2026, 12, 21, 7, 54, 30, tzinfo=UTC
        ),  # 09:54:30, the run ends before 10:00
        datetime(2026, 12, 21, 8, 0, 30, tzinfo=UTC),  # 10:00:30, the hour has begun
    ],
)
def test_the_night_and_the_morning_run_outside_the_margin_while_n8n_takes_its_time(
    conn,
    add_player,
    add_sessions,
    add_payment,
    db_url,
    player_settings,
    campaign_rows,
    vip_level_rows,
    capsys,
    start,
):
    game = small_game(
        conn, add_player, add_sessions, add_payment, vip_level_rows, sleepers=40
    )
    fake = RealTimeN8n(db_url, start, player_settings, campaign_rows, vip_level_rows)
    night_and_morning(game, fake.run, lambda: start, player_settings)
    assert lines(capsys)[-1] == "players-night-and-morning: PASS (9 checks)"


def test_the_whale_leaving_stops_on_stale_game_data(
    conn, add_player, add_sessions, player_settings, vip_level_rows, n8n
):
    add_sessions(add_player(), "2026-12-19 17:00+00")  # 40 hours before MOMENT
    fake = n8n()
    game = as_demo(conn)
    with pytest.raises(SystemExit) as stopped:
        whale_leaving(
            game,
            fake.run,
            lambda: MOMENT,
            random.Random(1),
            player_settings,
            vip_level_rows,
        )
    assert str(stopped.value) == (
        "players-whale-leaving: no new game data since Dec 19, 19:00 (studio time), "
        "so the Night would not recalculate the segments. "
        "Run make backfill or make live first."
    )
    assert fake.calls == []
    assert value(game, "SELECT count(*) AS v FROM players") == 1  # no whale made


def test_the_whale_leaving_stops_before_the_first_campaign_hour(
    conn, add_player, add_sessions, player_settings, vip_level_rows, n8n
):
    add_sessions(add_player(), *EVENINGS)
    early = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # 06:30 studio time
    fake = n8n(moment=early)
    game = as_demo(conn)
    with pytest.raises(SystemExit) as stopped:
        whale_leaving(
            game,
            fake.run,
            lambda: early,
            random.Random(1),
            player_settings,
            vip_level_rows,
        )
    assert str(stopped.value) == (
        "players-whale-leaving: too early. The campaigns go out at the campaign hour of "
        "each player's own time zone; today it comes first in Asia/Almaty, at 07:00 "
        "studio time. Run the demo after that."
    )
    assert fake.calls == []
    assert value(game, "SELECT count(*) AS v FROM players") == 1  # no whale made


def test_the_whale_leaving_passes_and_hides_the_sheet_in_the_task(
    conn, add_player, add_sessions, player_settings, vip_level_rows, n8n, capsys
):
    add_sessions(add_player(nickname="ActiveAnn"), *EVENINGS)
    game = as_demo(conn)
    game.execute(
        "INSERT INTO app_settings (key, value) VALUES ('players_sheet_id', 'secret-sheet-id'), "
        "('players_vip_gid', '7')"
    )
    fake = n8n()
    whale_leaving(
        game,
        fake.run,
        lambda: MOMENT,
        random.Random(1),
        player_settings,
        vip_level_rows,
    )
    assert fake.calls == [NIGHT, CAMPAIGNS]
    assert lines(capsys) == [
        "BrassDuke (ru, KZ, Asia/Almaty) registered 60 days ago and played twice a day "
        "until 6 days ago. Paid $249.95 in 30 days, $549.89 in all: VIP level 4.",
        'Running "Players · Night" now (n8n execute)...',
        'Running "Players · Campaigns" now (n8n execute)...',
        "The task for the VIP manager:",
        "  🐋 Whale at risk · for Daria Ceban (VIP manager)",
        "  BrassDuke · ru · KZ · VIP level 4",
        "  Paid $249.95 in 30 days, $549.89 in all",
        "  Last login 6 days ago. Churn risk: high",
        "  No push was sent: please reach out in person.",
        "  VIP players: https://docs.google.com/spreadsheets/d/…",
        "PASS  segment of Dec 21: at_risk, whale, churn risk high",
        "PASS  a task for the VIP manager: whale_at_risk via telegram_demo",
        "PASS  no push to BrassDuke",
        "PASS  BrassDuke is on the VIP manager's list: Daria Ceban",
        "PASS  whale_task_sent ok",
        "players-whale-leaving: PASS (5 checks)",
    ]
    # The manager gets the link itself.
    assert fake.telegram[0].endswith(
        "VIP players: https://docs.google.com/spreadsheets/d/secret-sheet-id/edit#gid=7"
    )


def test_the_whale_leaving_fails_when_the_campaign_is_switched_off(
    conn,
    add_player,
    add_sessions,
    db_url,
    player_settings,
    campaign_rows,
    vip_level_rows,
    capsys,
):
    add_sessions(add_player(), *EVENINGS)
    row_of(campaign_rows, "whale_at_risk")["Enabled"] = "no"
    fake = FakeN8n(db_url, MOMENT, player_settings, campaign_rows, vip_level_rows)
    # A row of an older history: make backfill --reset gives the ids out again.
    conn.execute(
        "INSERT INTO automation_log (workflow, entity_type, entity_id, action, result) "
        "VALUES ('players-campaigns', 'player', '2', 'whale_task_sent', 'ok')"
    )
    with pytest.raises(SystemExit):
        whale_leaving(
            as_demo(conn), fake.run, lambda: MOMENT, random.Random(1), player_settings,
            vip_level_rows,
        )  # fmt: skip
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  a task for the VIP manager: whale_at_risk via telegram_demo: no whale_at_risk row",
        "FAIL  BrassDuke is on the VIP manager's list: not in vip_players",
        "FAIL  whale_task_sent ok: no whale_task_sent row for BrassDuke",
    ]


def test_the_vip_level_up_passes_and_waits_for_the_message_to_the_manager(
    conn, add_player, vip_level_rows, n8n, capsys
):
    add_player()  # the game's kingdom
    game = as_demo(conn)
    fake = n8n()
    vip_level_up(
        game, fake.notify, lambda: MOMENT, fake.sleep, random.Random(2), vip_level_rows
    )
    assert fake.reported == [
        12,
        12,
    ]  # 11 payments of the history, then the new one, twice
    assert fake.sleeps == 1  # the message comes after the answer
    assert lines(capsys) == [
        "GoldenCog (en, US) has paid $479.89 in all: VIP level 3.",
        "GoldenCog buys crystals_huge for $49.99: payment #12. The game tells n8n...",
        "  n8n 200: level 3 -> 4 (4 Platinum), reward 3000 crystals, a new VIP",
        "Congratulation (push, en): Congratulations! Your new VIP level is 4 Platinum. "
        "Your reward: 3000 crystals.",
        "The game tells n8n about the same payment again...",
        "  n8n 200: no change, level 4",
        "PASS  n8n answered 200 with a level-up",
        "PASS  level 3 -> 4",
        "PASS  vip_history 3 -> 4, reward 3000 crystals",
        "PASS  congratulation push in en",
        "PASS  GoldenCog is on the VIP manager's list: Daria Ceban",
        "PASS  new_vip_sent ok",
        "PASS  the same payment again: no change and no new rows",
        "players-vip-level-up: PASS (7 checks)",
    ]
    assert fake.telegram == [
        "👑 New VIP · for Daria Ceban (VIP manager)\n"
        "GoldenCog · en · US reached VIP 4 Platinum: $529.88 paid in all\n"
        "Reward: 3000 crystals and a congratulation push (en)\n"
        "Please say hello within 2 days."
    ]


def test_the_vip_level_up_fails_when_the_manager_message_never_comes(
    conn, add_player, vip_level_rows, n8n, capsys
):
    add_player()
    fake = n8n(NewVipNotSent)
    with pytest.raises(SystemExit):
        vip_level_up(
            as_demo(conn), fake.notify, lambda: MOMENT, fake.sleep, random.Random(2),
            vip_level_rows,
        )  # fmt: skip
    assert fake.sleeps == 15  # 30 s, polled every 2 s
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  new_vip_sent ok: no new_vip_sent row within 30 s of the answer"
    ]


def test_the_vip_level_up_fails_on_a_new_vip_row_from_before_the_demo(
    conn, add_player, vip_level_rows, n8n, capsys
):
    add_player()  # the game's kingdom: player 1, so GoldenCog becomes player 2
    conn.execute(
        "INSERT INTO automation_log (workflow, entity_type, entity_id, action, result) "
        "VALUES ('players-vip', 'player', '2', 'new_vip_sent', 'ok')"
    )  # a row of an older history, for the id the new player gets
    fake = n8n(NewVipNotSent)
    with pytest.raises(SystemExit):
        vip_level_up(
            as_demo(conn), fake.notify, lambda: MOMENT, fake.sleep, random.Random(2),
            vip_level_rows,
        )  # fmt: skip
    assert fake.sleeps == 15
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  new_vip_sent ok: no new_vip_sent row within 30 s of the answer"
    ]


def test_the_vip_level_up_fails_when_the_same_payment_levels_up_again(
    conn, add_player, vip_level_rows, n8n, capsys
):
    add_player()
    fake = n8n(LevelsUpTwice)
    with pytest.raises(SystemExit):
        vip_level_up(
            as_demo(conn), fake.notify, lambda: MOMENT, fake.sleep, random.Random(2),
            vip_level_rows,
        )  # fmt: skip
    assert [line for line in lines(capsys) if line.startswith("FAIL")] == [
        "FAIL  the same payment again: no change and no new rows: n8n 200: level 3 -> 4 "
        "(4 Platinum), reward 3000 crystals; new rows: vip_history +1"
    ]


def test_the_vip_level_up_stops_when_n8n_is_unreachable(
    conn, add_player, vip_level_rows
):
    add_player()
    game = as_demo(conn)
    with pytest.raises(SystemExit) as stopped:
        vip_level_up(
            game,
            lambda payment_id: None,
            lambda: MOMENT,
            None,
            random.Random(2),
            vip_level_rows,
        )
    assert str(stopped.value) == (
        f"players-vip-level-up: n8n did not answer at {N8N_URL} (it is down, or no "
        "answer came within 30 s). Payment #12 stays in the database; the nightly "
        "payment check will raise the level."
    )
    assert (
        value(game, "SELECT vip_level AS v FROM players WHERE nickname = 'GoldenCog'")
        == 3
    )


def test_the_players_demos_are_commands_of_simulator_demo(monkeypatch):
    ran = []
    for name in (
        "night_and_morning_command",
        "whale_leaving_command",
        "vip_level_up_command",
    ):
        monkeypatch.setattr(players_demo, name, lambda name=name: ran.append(name))
    for command in (
        "players-night-and-morning",
        "players-whale-leaving",
        "players-vip-level-up",
    ):
        main([command])
    assert ran == [
        "night_and_morning_command",
        "whale_leaving_command",
        "vip_level_up_command",
    ]
