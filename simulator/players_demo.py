"""The demos of the Players module: the night and the morning, a whale who is
leaving, a VIP level-up.

Usage (or make demo-night-and-morning, demo-whale-leaving, demo-vip-level-up):
    python -m simulator.demo players-night-and-morning
    python -m simulator.demo players-whale-leaving
    python -m simulator.demo players-vip-level-up

Each demo runs the real workflows in n8n, then checks in the database what
they wrote: a PASS or FAIL line per check, exit code 1 on a failure. A demo
that needs a special player adds a new invented one with a nickname nobody
has, so it can run any number of times.

The demos reach n8n in two ways, and both come in as functions: run(id) runs a
workflow to its end, notify(payment_id) reports a payment as the game does.
So do the clock and the tabs of the sheet: the tests run the demos at a fixed
moment with a stand-in for n8n that makes the workflows' SQL calls.
"""

from __future__ import annotations

import math
import random
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from simulator import config as cfg
from simulator.db import connect
from simulator.demo import N8N_URL, POLL_S, db_now, free_nickname, report, run_workflow
from simulator.live import (
    NOTIFY_TIMEOUT_S,
    PAYMENT_SQL,
    PAYMENT_WEBHOOK,
    notify_payment,
    webhook_token,
)
from simulator.model import money, net_amount, transaction_id
from simulator.partner_history import STUDIO_TIME
from simulator.players_history import count_text, load_tab, session_length

# The workflows the demos run: their ids in n8n and their names.
NIGHT = "ckPlayersNightly"
CAMPAIGNS = "ckPlayersCampgns"
DAILY = "ckPlayersDailyRs"
WORKFLOW_NAMES = {
    NIGHT: "Players · Night",
    CAMPAIGNS: "Players · Campaigns",
    DAILY: "Players · Daily results",
}

STAGES = ("new", "active", "at_risk", "sleeping", "churned")
# The messages of "Players · Campaigns"; vip_level_up comes from the payment webhook.
CAMPAIGN_IDS = ("comeback_gift", "favourite_pack", "whale_at_risk")
PUSH_CAMPAIGNS = ("comeback_gift", "favourite_pack")  # the ones with a control group
# The control group's share of the day's comeback_gift and favourite_pack
# messages must lie within 3 standard deviations of control_share_pct, the
# binomial tolerance: chance alone goes beyond it about once in 370 runs,
# whatever the number of messages. A fixed range would be too tight for a
# morning's 100 or so messages, or too loose for a whole day. The share itself,
# 9-11% of 10,000 keys, is tested on control_group() in SQL.
CONTROL_SIGMAS = 3
CONTROL_MIN_ROWS = 30  # with fewer, the normal approximation does not hold

# The game's largest UTC offset: Almaty's campaign hour comes first every day.
WHALE_HOME = ("Asia/Almaty", "ru", "KZ")  # time zone, language, country
WHALE_NICKNAME = "BrassDuke"
WHALE_AGE_DAYS = 60  # registered so many days ago
WHALE_AWAY_DAYS = 6  # played twice a day until so many days ago
WHALE_PAY_DAYS = range(50, 9, -4)  # crystals_huge 50, 46, ..., 10 days ago: $549.89

PLATINUM_NICKNAME = "GoldenCog"
PLATINUM_AGE_DAYS = 80  # registered so many days ago; plays every day
PLATINUM_PAY_DAYS = range(60, 9, -5)  # a purchase 60, 55, ..., 10 days ago
PLATINUM_PACKS = ("crystals_medium", "crystals_large") + ("crystals_huge",) * 9
NEW_PACK = "crystals_huge"  # the purchase of the demo: $479.89 + $49.99 = $529.88
NEW_VIP_WAIT_S = 30  # n8n answers the game first, then tells the VIP manager

# A demo run takes about a minute. players-night-and-morning does not start when
# a campaign hour begins within this long: the two Campaigns runs would plan
# different players around it, and the cron run of the hour could write too.
# So 5 minutes leave room.
CAMPAIGN_HOUR_MARGIN = timedelta(minutes=5)

GAME_VERSION = cfg.APP_VERSIONS[-1][1]
SHEET_LINK = re.compile(r"(https://docs\.google\.com/spreadsheets/d/)\S+")

# Who should have a segment of the day, and who RFM scores: the players
# registered by the start of the demo, and those of them who had paid by then.
PLAYERS_SQL = """
SELECT count(*) AS players,
       coalesce(array_agg(x.id ORDER BY x.id) FILTER (WHERE NOT x.has_segment), '{}')
           AS no_segment,
       count(*) FILTER (WHERE x.paid) AS payers,
       coalesce(array_agg(x.id ORDER BY x.id) FILTER (WHERE x.paid AND x.rfm < 4), '{}')
           AS payers_without_rfm,
       coalesce(array_agg(x.id ORDER BY x.id) FILTER (WHERE NOT x.paid AND x.rfm > 0), '{}')
           AS rfm_without_payment
FROM (
    SELECT p.id, s.player_id IS NOT NULL AS has_segment,
           EXISTS (SELECT 1 FROM payments AS pay
                   WHERE pay.player_id = p.id AND pay.status = 'success'
                     AND pay.paid_at < %(started)s) AS paid,
           num_nonnulls(s.r_score, s.f_score, s.m_score, s.rfm_group) AS rfm
    FROM players AS p
    LEFT JOIN player_segments AS s ON s.player_id = p.id AND s.segment_date = %(day)s
    WHERE p.registered_at <= %(started)s
) AS x
"""
STAGES_SQL = """
SELECT stage, count(*) AS n FROM player_segments WHERE segment_date = %(day)s GROUP BY stage
"""
# The campaign messages of the studio day, whichever run wrote them: the
# hourly runs may have planned the morning before the demo.
CAMPAIGNS_SQL = """
SELECT campaign, count(*) AS messages,
       count(*) FILTER (WHERE channel = 'push') AS pushes,
       count(*) FILTER (WHERE is_control) AS control,
       count(*) FILTER (WHERE channel = 'telegram_demo') AS tasks,
       count(*) FILTER (WHERE id > %(first)s AND id <= %(second)s) AS this_run
FROM player_messages
WHERE campaign = ANY (%(campaigns)s)
  AND created_at >= %(day_start)s AND created_at < %(day_end)s
GROUP BY campaign
"""
# The second run of Campaigns wrote what came after the first and before the
# Daily results: a cron run during the Daily results is not its doing.
SECOND_RUN_SQL = """
SELECT count(*) AS n FROM player_messages
WHERE campaign = ANY (%(campaigns)s) AND id > %(second)s AND id <= %(third)s
"""
# The pushes of the day that go to a player who turned pushes off or in
# another language than the player's own. A push goes out in players.language,
# and neither it nor push_enabled changes after signup.
BAD_PUSHES_SQL = """
SELECT coalesce(array_agg(DISTINCT m.player_id ORDER BY m.player_id), '{}') AS players
FROM player_messages AS m
JOIN players AS p ON p.id = m.player_id
WHERE m.campaign = ANY (%(pushes)s) AND m.channel = 'push'
  AND m.created_at >= %(day_start)s AND m.created_at < %(day_end)s
  AND (NOT p.push_enabled OR m.language <> p.language)
"""
# The players of the day's messages who also have another campaign message
# in the gap before one of them; vip_level_up is not limited.
TOO_CLOSE_SQL = """
SELECT coalesce(array_agg(DISTINCT m.player_id ORDER BY m.player_id), '{}') AS players
FROM player_messages AS m
JOIN player_messages AS e
  ON e.player_id = m.player_id AND e.id <> m.id AND e.campaign <> 'vip_level_up'
 AND e.created_at > m.created_at - %(gap)s * interval '24 hours'
 AND e.created_at <= m.created_at
WHERE m.campaign = ANY (%(campaigns)s)
  AND m.created_at >= %(day_start)s AND m.created_at < %(day_end)s
"""
EXAMPLE_SQL = """
SELECT language, body FROM player_messages
WHERE campaign = ANY (%(pushes)s) AND channel = 'push'
  AND created_at >= %(day_start)s AND created_at < %(day_end)s
ORDER BY id
LIMIT 1
"""
SUMMARY_SQL = """
SELECT result, error FROM automation_log
WHERE workflow = 'players-daily' AND action = 'summary_sent' AND id > %(log)s
ORDER BY id
"""


@contextmanager
def demo_database() -> Iterator:
    """The game database in autocommit, with dict rows: n8n sees each row at once."""
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        yield conn


def studio_day(moment: datetime) -> date:
    return moment.astimezone(STUDIO_TIME).date()


def day_start(day: date) -> datetime:
    """00:00 of a studio day."""
    return datetime(day.year, day.month, day.day, tzinfo=STUDIO_TIME)


def day_text(day: date) -> str:
    """'Dec 21'."""
    return f"{day:%b} {day.day}"


def moment_text(moment: datetime) -> str:
    """'Dec 21, 14:02', studio time."""
    local = moment.astimezone(STUDIO_TIME)
    return f"{day_text(local.date())}, {local:%H:%M}"


def money_text(amount: Decimal) -> str:
    """'$1,120.00'."""
    return f"${amount:,.2f}"


def ids_text(ids: list[int], shown: int = 5) -> str:
    """'#17, #42', or '#17, #42, #51, #60, #77 and 3 more'."""
    text = ", ".join(f"#{player_id}" for player_id in ids[:shown])
    return text + (f" and {len(ids) - shown} more" if len(ids) > shown else "")


def hide_sheet_link(text: str) -> str:
    """The text without the id of the sheet: the terminal may be recorded."""
    return SHEET_LINK.sub(r"\1…", text)


def journal_problem(action: str, rows: list[dict], missing: str) -> str:
    """Why a journal check failed: missing when there is no row, else the results."""
    if not rows:
        return missing
    return "; ".join(
        f"{action} {row['result']}" + (f": {row['error']}" if row["error"] else "")
        for row in rows
    )


def last_id(conn, table: str) -> int:
    """The newest id of a table: what a run writes comes after it."""
    row = conn.execute(f"SELECT coalesce(max(id), 0) AS id FROM {table}").fetchone()
    return row["id"]


def run_now(run: Callable[[str], None], workflow_id: str, when: str = "now") -> None:
    print(f'Running "{WORKFLOW_NAMES[workflow_id]}" {when} (n8n execute)...')
    run(workflow_id)


def require_fresh_data(conn, now: datetime, command: str) -> datetime:
    """The last session; a stop when the Night would find no fresh game data.

    The Night asks game_data_fresh() first and without fresh data recalculates
    nothing, so the campaigns would wait.
    """
    fresh = conn.execute("SELECT game_data_fresh(%s) AS f", (now,)).fetchone()["f"]
    if fresh["last_session_at"] is None:
        raise SystemExit(
            f"{command}: there is no game data. Run make backfill or make live first."
        )
    last_session = datetime.fromisoformat(fresh["last_session_at"])
    if not fresh["fresh"]:
        raise SystemExit(
            f"{command}: no new game data since {moment_text(last_session)} "
            "(studio time), so the Night would not recalculate the segments. "
            "Run make backfill or make live first."
        )
    return last_session


def campaign_hour_at(
    conn, now: datetime, settings: list[dict], timezone: str
) -> datetime:
    """When the campaign hour comes in a time zone on the studio day of now.

    The rule of plan_campaigns(): campaign_local_hour of the Settings tab, in
    the player's own time zone, on the studio day.
    """
    return conn.execute(
        "SELECT (studio_date(%(now)s) + make_interval(hours => "
        "setting_number(%(settings)s, 'campaign_local_hour')::integer)) "
        "AT TIME ZONE %(timezone)s AS due_at",
        {"now": now, "settings": Jsonb(settings), "timezone": timezone},
    ).fetchone()["due_at"]


def due_timezone(
    conn, now: datetime, settings: list[dict]
) -> tuple[str, str, str] | None:
    """WHALE_HOME once its campaign hour has come on the studio day of now, so
    that "Run now" takes the whale; None before that: before 07:00 studio time
    in winter (08:00 in summer), when it is 10:00 in Almaty."""
    if campaign_hour_at(conn, now, settings, WHALE_HOME[0]) <= now:
        return WHALE_HOME
    return None


def require_campaign_hour(
    conn, now: datetime, settings: list[dict], command: str
) -> tuple[str, str, str]:
    """due_timezone(), or a stop: until then "Run now" plans nothing."""
    home = due_timezone(conn, now, settings)
    if home is None:
        first = campaign_hour_at(conn, now, settings, WHALE_HOME[0])
        raise SystemExit(
            f"{command}: too early. The campaigns go out at the campaign hour of each "
            f"player's own time zone; today it comes first in {WHALE_HOME[0]}, at "
            f"{first.astimezone(STUDIO_TIME):%H:%M} studio time. Run the demo after that."
        )
    return home


def next_campaign_hour(
    conn, now: datetime, settings: list[dict]
) -> tuple[datetime, str] | None:
    """The earliest campaign hour that begins within CAMPAIGN_HOUR_MARGIN after
    now, in a time zone that has players, with that time zone; None if none.

    Each time zone's hour is campaign_hour_at(), the rule of plan_campaigns().
    An hour that has begun (due_at <= now) is not "next": "Run now" takes those
    players already.
    """
    coming = []
    for row in conn.execute("SELECT DISTINCT timezone FROM players"):
        due_at = campaign_hour_at(conn, now, settings, row["timezone"])
        if now < due_at <= now + CAMPAIGN_HOUR_MARGIN:
            coming.append((due_at, row["timezone"]))
    return min(coming, default=None)


def player_nickname(conn, base: str) -> str:
    """base, else base2, base3, ...: the first nickname no player has, in any case."""
    taken = {
        row["nickname"]
        for row in conn.execute(
            "SELECT lower(nickname) AS nickname FROM players WHERE lower(nickname) LIKE %s",
            (base.lower() + "%",),
        )
    }
    return free_nickname(base, taken)


def add_demo_player(
    conn,
    base: str,
    registered_at: datetime,
    language: str,
    country: str,
    timezone: str,
) -> dict:
    """A new invented player: Android, pushes on, a nickname nobody has."""
    kingdom = conn.execute("SELECT max(id) AS id FROM kingdoms").fetchone()["id"]
    if kingdom is None:
        raise SystemExit("There is no game yet: run make backfill first.")
    nickname = player_nickname(conn, base)
    player_id = conn.execute(
        "INSERT INTO players (registered_at, kingdom_id, country, language, timezone, "
        "platform, app_version, push_enabled, source, nickname) "
        "VALUES (%s, %s, %s, %s, %s, 'android', %s, true, 'organic', %s) RETURNING id",
        (registered_at, kingdom, country, language, timezone, GAME_VERSION, nickname),
    ).fetchone()["id"]
    return {
        "id": player_id,
        "nickname": nickname,
        "language": language,
        "country": country,
        "timezone": timezone,
    }


def add_session(conn, player_id: int, started_at: datetime, rng: random.Random) -> None:
    conn.execute(
        "INSERT INTO sessions (player_id, started_at, duration_s) VALUES (%s, %s, %s)",
        (player_id, started_at, session_length(rng)),
    )


def used_transaction_ids(conn) -> set[str]:
    return {
        row["transaction_id"]
        for row in conn.execute("SELECT transaction_id FROM payments")
    }


def add_payment(
    conn,
    player_id: int,
    paid_at: datetime,
    pack: str,
    rng: random.Random,
    used: set[str],
) -> int:
    """A successful Google Play payment at the pack's price, as the live game writes it."""
    gross = money(cfg.PACKS[pack])
    return conn.execute(
        PAYMENT_SQL,
        (
            player_id,
            paid_at,
            pack,
            gross,
            net_amount(gross),
            "google_play",
            transaction_id(rng, "google_play", used),
            "success",
            paid_at + timedelta(seconds=rng.randint(1, 5)),
        ),
    ).fetchone()["id"]


def set_level(conn, player_id: int, now: datetime, levels: list[dict]) -> dict:
    """Give a demo player the level of their payments, as `make backfill` does.

    So the nightly payment check has nothing to catch up. The history writes a
    vip_history row per level passed; a demo player gets one, 0 -> level, at
    the last payment. Returns paid (in all), paid_30_days and level.
    """
    paid = conn.execute(
        "SELECT sum(amount_gross) AS paid, max(paid_at) AS last_paid_at, "
        "coalesce(sum(amount_gross) FILTER ("
        "WHERE paid_at >= %(now)s - 30 * interval '24 hours'), 0) AS paid_30_days, "
        "vip_level_for(sum(amount_gross), %(levels)s) AS level "
        "FROM payments WHERE player_id = %(id)s AND status = 'success'",
        {"id": player_id, "now": now, "levels": Jsonb(levels)},
    ).fetchone()
    conn.execute(
        "UPDATE players SET vip_level = %s WHERE id = %s", (paid["level"], player_id)
    )
    conn.execute(
        "INSERT INTO vip_history (player_id, changed_at, old_level, new_level, "
        "reward_crystals) VALUES (%(id)s, %(at)s, 0, %(level)s, "
        "vip_reward(0, %(level)s, %(levels)s))",
        {
            "id": player_id,
            "at": paid["last_paid_at"],
            "level": paid["level"],
            "levels": Jsonb(levels),
        },
    )
    return {
        "paid": paid["paid"],
        "paid_30_days": paid["paid_30_days"],
        "level": paid["level"],
    }


def make_leaving_whale(
    conn,
    now: datetime,
    rng: random.Random,
    timezone: str,
    language: str,
    country: str,
    levels: list[dict],
) -> dict:
    """A new whale who played twice a day for weeks and stopped 6 days ago.

    Registered 60 days before now. crystals_huge every 4th day from 50 to 10
    days ago: $249.95 in the last 30 days, $549.89 in all, so VIP level 4 with
    the default tab. The whale task puts him on the VIP manager's list, and the
    demo checks that, so he is not on it before. Returns the player with paid,
    paid_30_days and level.
    """
    with conn.transaction():
        whale = add_demo_player(
            conn,
            WHALE_NICKNAME,
            now - timedelta(days=WHALE_AGE_DAYS),
            language,
            country,
            timezone,
        )
        used = used_transaction_ids(conn)
        for days_ago in range(WHALE_AGE_DAYS - 1, WHALE_AWAY_DAYS - 1, -1):
            day = now - timedelta(days=days_ago)
            add_session(
                conn,
                whale["id"],
                day - timedelta(hours=10, minutes=rng.randrange(60)),
                rng,
            )
            evening = day - timedelta(hours=2, minutes=rng.randrange(60))
            add_session(conn, whale["id"], evening, rng)
            if days_ago in WHALE_PAY_DAYS:
                paid_at = evening + timedelta(minutes=rng.randint(1, 5))
                add_payment(conn, whale["id"], paid_at, "crystals_huge", rng, used)
        whale.update(set_level(conn, whale["id"], now, levels))
    return whale


def make_almost_platinum(
    conn, now: datetime, rng: random.Random, levels: list[dict]
) -> dict:
    """A new player one purchase away from the top level: $479.89 in all, level 3.

    en, US. One session a day for the last 80 days; on every 5th day from 60
    to 10 days ago a purchase: crystals_medium, crystals_large, then
    crystals_huge nine times. Returns the player with paid, paid_30_days and
    level.
    """
    with conn.transaction():
        player = add_demo_player(
            conn,
            PLATINUM_NICKNAME,
            now - timedelta(days=PLATINUM_AGE_DAYS),
            "en",
            "US",
            "America/New_York",
        )
        used = used_transaction_ids(conn)
        packs = iter(PLATINUM_PACKS)
        for days_ago in range(PLATINUM_AGE_DAYS - 1, 0, -1):
            started = now - timedelta(
                days=days_ago, hours=rng.randrange(12), minutes=rng.randrange(60)
            )
            add_session(conn, player["id"], started, rng)
            if days_ago in PLATINUM_PAY_DAYS:
                paid_at = started + timedelta(minutes=rng.randint(1, 5))
                add_payment(conn, player["id"], paid_at, next(packs), rng, used)
        player.update(set_level(conn, player["id"], now, levels))
    return player


# --- players-night-and-morning ---------------------------------------------


def morning_rows(
    conn,
    day: date,
    started: datetime,
    gap_days: Decimal,
    control_pct: Decimal,
    marks: dict,
) -> dict:
    """What players-night-and-morning checks and shows, from the database.

    gap_days and control_pct: message_gap_days and control_share_pct of the
    Settings tab. marks: the newest automation_log id before the Night ("log"),
    the newest player_messages id before the first and before the second
    campaign run ("first", "second"), and after the second ("third").
    """
    params = {
        "day": day,
        "day_start": day_start(day),
        "day_end": day_start(day + timedelta(days=1)),
        "started": started,
        "gap": gap_days,
        "campaigns": list(CAMPAIGN_IDS),
        "pushes": list(PUSH_CAMPAIGNS),
        **marks,
    }
    players = conn.execute(PLAYERS_SQL, params).fetchone()
    campaigns = {
        campaign: {"messages": 0, "pushes": 0, "control": 0, "tasks": 0, "this_run": 0}
        for campaign in CAMPAIGN_IDS
    }
    for row in conn.execute(CAMPAIGNS_SQL, params):
        campaigns[row.pop("campaign")] = row
    return {
        "day": day,
        "players": players["players"],
        "no_segment": players["no_segment"],
        "stages": {row["stage"]: row["n"] for row in conn.execute(STAGES_SQL, params)},
        "payers": players["payers"],
        "payers_without_rfm": players["payers_without_rfm"],
        "rfm_without_payment": players["rfm_without_payment"],
        "campaigns": campaigns,
        "gap_days": gap_days,
        "control_pct": control_pct,
        "bad_pushes": conn.execute(BAD_PUSHES_SQL, params).fetchone()["players"],
        "too_close": conn.execute(TOO_CLOSE_SQL, params).fetchone()["players"],
        "second_run": conn.execute(SECOND_RUN_SQL, params).fetchone()["n"],
        "example": conn.execute(EXAMPLE_SQL, params).fetchone(),
        "summary": conn.execute(SUMMARY_SQL, params).fetchall(),
    }


def morning_lines(rows: dict) -> list[str]:
    """The night and the morning in numbers, and one push as an example."""
    day = day_text(rows["day"])
    stages = ", ".join(f"{stage} {rows['stages'].get(stage, 0):,}" for stage in STAGES)
    lines = [f"Segments of {day}: {stages}.", f"Campaign messages of {day}:"]
    for campaign, counts in rows["campaigns"].items():
        if campaign == "whale_at_risk":
            what = count_text(counts["tasks"], "task", "tasks") + " for the VIP manager"
        else:
            what = (
                f"{count_text(counts['pushes'], 'push', 'pushes')}, "
                f"{counts['control']:,} in the control group"
            )
        lines.append(f"  {campaign:<16}{what}")
    example = rows["example"]
    lines.append(
        f"Example push ({example['language']}): {example['body']}"
        if example
        else f"No push on {day}."
    )
    return lines


def night_and_morning_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of players-night-and-morning: what it checks and the problem, or None.

    rows: see morning_rows(). "campaigns" holds the campaign messages of the
    day, "this_run" those of the first campaign run of the demo.
    """
    day = day_text(rows["day"])
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    missing = rows["no_segment"]
    check(
        f"a segment of {day} for each of {count_text(rows['players'], 'player', 'players')}",
        not missing,
        f"{count_text(len(missing), 'player', 'players')} without one: {ids_text(missing)}",
    )
    absent = [stage for stage in STAGES if not rows["stages"].get(stage)]
    check(
        "all five stages: " + ", ".join(STAGES),
        not absent,
        f"no player at stage {', '.join(absent)}",
    )
    problems = []
    if rows["payers_without_rfm"]:
        unrated = rows["payers_without_rfm"]
        problems.append(
            f"no RFM for {count_text(len(unrated), 'payer', 'payers')}: {ids_text(unrated)}"
        )
    if rows["rfm_without_payment"]:
        rated = rows["rfm_without_payment"]
        problems.append(
            f"RFM for {count_text(len(rated), 'player', 'players')} who never paid: "
            f"{ids_text(rated)}"
        )
    check(
        f"RFM for each of {count_text(rows['payers'], 'payer', 'payers')} and nobody else",
        not problems,
        "; ".join(problems),
    )

    campaigns = rows["campaigns"].values()
    total = sum(counts["messages"] for counts in campaigns)
    this_run = sum(counts["this_run"] for counts in campaigns)
    check(
        f"campaign messages of {day}: {total:,}, {this_run:,} of them from this run",
        total > 0,
        f"no campaign message on {day}",
    )
    pushes = sum(rows["campaigns"][campaign]["pushes"] for campaign in PUSH_CAMPAIGNS)
    control = sum(rows["campaigns"][campaign]["control"] for campaign in PUSH_CAMPAIGNS)
    messages = pushes + control
    if messages < CONTROL_MIN_ROWS:
        check(
            f"control group: {messages:,} messages, too few to judge "
            f"(fewer than {CONTROL_MIN_ROWS})",
            True,
            "",
        )
    else:
        pct = rows["control_pct"]  # p in %
        share = 100 * control / messages
        spread = CONTROL_SIGMAS * math.sqrt(max(pct * (100 - pct), 0) / messages)
        low, high = max(float(pct) - spread, 0), min(float(pct) + spread, 100)
        check(
            f"control group {share:.1f}% of {messages:,} messages, "
            f"expected {float(pct):g}% ± {spread:.1f}%",
            # |share - p| <= 3 * sqrt(p * (1 - p) / n) in exact numbers, in %:
            # a share right at the edge passes
            (100 * control - messages * pct) ** 2
            <= CONTROL_SIGMAS**2 * messages * pct * (100 - pct),
            f"{share:.1f}% is outside {low:.1f}–{high:.1f}%",
        )
    wrong = rows["bad_pushes"]
    check(
        f"every push of {day} went to a player who allows pushes, in the player's language",
        not wrong,
        f"a push went to {count_text(len(wrong), 'player', 'players')} with pushes off "
        f"or another language: {ids_text(wrong)}",
    )
    close = rows["too_close"]
    check(
        f"no player has two campaign messages within {rows['gap_days']} days",
        not close,
        f"{count_text(len(close), 'player has', 'players have')} two: {ids_text(close)}",
    )
    check(
        "the second run of Campaigns added nothing",
        rows["second_run"] == 0,
        f"it wrote {count_text(rows['second_run'], 'message', 'messages')}",
    )
    check(
        "the daily summary went to Telegram: summary_sent ok",
        any(row["result"] == "ok" for row in rows["summary"]),
        journal_problem(
            "summary_sent",
            rows["summary"],
            "no summary_sent row since the demo started",
        ),
    )
    return results


def night_and_morning(
    conn,
    run: Callable[[str], None],
    clock: Callable[[], datetime],
    settings: list[dict],
) -> None:
    """players-night-and-morning: the Night, the morning campaigns (twice) and the
    daily results now, then the checks.

    conn: autocommit, dict rows. run(workflow_id) runs a workflow to its end,
    clock() gives the database's now, settings is the Settings tab. It stops
    before the first campaign hour, with stale game data, and when a campaign
    hour begins within CAMPAIGN_HOUR_MARGIN.
    """
    command = "players-night-and-morning"
    started = clock()
    last_session = require_fresh_data(conn, started, command)
    require_campaign_hour(conn, started, settings, command)
    coming = next_campaign_hour(conn, started, settings)
    if coming:
        due_at, zone = coming
        at = f"{due_at.astimezone(STUDIO_TIME):%H:%M}"
        raise SystemExit(
            f"{command}: the campaign hour of the players in {zone} begins at {at} "
            "studio time. Two runs of Campaigns around it would plan different players, "
            "and the check that the second run adds nothing would fail without a "
            f"fault. Run the demo after {at}."
        )
    tab = conn.execute(
        "SELECT setting_number(%(tab)s, 'message_gap_days') AS gap_days, "
        "setting_number(%(tab)s, 'control_share_pct') AS control_pct",
        {"tab": Jsonb(settings)},
    ).fetchone()
    print(
        f"Game data is fresh: the last session at {moment_text(last_session)} (studio time)."
    )
    marks = {"log": last_id(conn, "automation_log")}
    run_now(run, NIGHT)
    marks["first"] = last_id(conn, "player_messages")
    run_now(run, CAMPAIGNS)
    marks["second"] = last_id(conn, "player_messages")
    run_now(run, CAMPAIGNS, "again")
    marks["third"] = last_id(conn, "player_messages")
    run_now(run, DAILY)
    rows = morning_rows(
        conn, studio_day(started), started, tab["gap_days"], tab["control_pct"], marks
    )
    print("\n".join(morning_lines(rows)))
    report(command, night_and_morning_results(rows))


# --- players-whale-leaving -------------------------------------------------


def whale_rows(conn, whale: dict, day: date, log_mark: int) -> dict:
    """What players-whale-leaving checks, from the database."""
    player_id = whale["id"]
    return {
        "player": whale,
        "day": day,
        "segment": conn.execute(
            "SELECT stage, value_tier, churn_risk FROM player_segments "
            "WHERE player_id = %s AND segment_date = %s",
            (player_id, day),
        ).fetchone(),
        "messages": conn.execute(
            "SELECT campaign, channel, is_control, body FROM player_messages "
            "WHERE player_id = %s ORDER BY id",
            (player_id,),
        ).fetchall(),
        "listed": conn.execute(
            "SELECT manager FROM vip_players WHERE player_id = %s", (player_id,)
        ).fetchone(),
        "logged": conn.execute(
            "SELECT result, error FROM automation_log WHERE workflow = 'players-campaigns' "
            "AND action = 'whale_task_sent' AND entity_type = 'player' AND entity_id = %s "
            "AND id > %s ORDER BY id",
            (str(player_id), log_mark),
        ).fetchall(),
    }


def whale_leaving_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of players-whale-leaving: what it checks and the problem, or None.

    rows: {"player": {"id", "nickname", ...}, "day": the studio day,
           "segment": {"stage", "value_tier", "churn_risk"} or None,
           "messages": [{"campaign", "channel", "is_control", "body"}, ...],
           "listed": {"manager"} or None (vip_players),
           "logged": [{"result", "error"}, ...]}  (whale_task_sent since the start)
    """
    nickname, day = rows["player"]["nickname"], day_text(rows["day"])
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    segment = rows["segment"]
    check(
        f"segment of {day}: at_risk, whale, churn risk high",
        segment is not None
        and (segment["stage"], segment["value_tier"], segment["churn_risk"])
        == ("at_risk", "whale", "high"),
        f"{segment['stage']}, {segment['value_tier']}, "
        f"churn risk {segment['churn_risk'] or 'none'}"
        if segment
        else f"no segment of {day}",
    )
    tasks = [
        row["channel"] for row in rows["messages"] if row["campaign"] == "whale_at_risk"
    ]
    check(
        "a task for the VIP manager: whale_at_risk via telegram_demo",
        tasks == ["telegram_demo"],
        f"whale_at_risk via {', '.join(tasks)}" if tasks else "no whale_at_risk row",
    )
    pushes = [row["campaign"] for row in rows["messages"] if row["channel"] == "push"]
    check(f"no push to {nickname}", not pushes, f"a push: {', '.join(pushes)}")
    listed = rows["listed"]
    check(
        f"{nickname} is on the VIP manager's list"
        + (f": {listed['manager']}" if listed else ""),
        listed is not None,
        "not in vip_players",
    )
    check(
        "whale_task_sent ok",
        any(row["result"] == "ok" for row in rows["logged"]),
        journal_problem(
            "whale_task_sent", rows["logged"], f"no whale_task_sent row for {nickname}"
        ),
    )
    return results


def whale_leaving(
    conn,
    run: Callable[[str], None],
    clock: Callable[[], datetime],
    rng: random.Random,
    settings: list[dict],
    levels: list[dict],
) -> None:
    """players-whale-leaving: a new whale stops playing; the Night and the
    campaigns run now; the VIP manager gets a task, the whale no push."""
    command = "players-whale-leaving"
    started = clock()
    require_fresh_data(conn, started, command)
    timezone, language, country = require_campaign_hour(
        conn, started, settings, command
    )
    whale = make_leaving_whale(conn, started, rng, timezone, language, country, levels)
    print(
        f"{whale['nickname']} ({language}, {country}, {timezone}) registered "
        f"{WHALE_AGE_DAYS} days ago and played twice a day until {WHALE_AWAY_DAYS} days "
        f"ago. Paid {money_text(whale['paid_30_days'])} in 30 days, "
        f"{money_text(whale['paid'])} in all: VIP level {whale['level']}."
    )
    log_mark = last_id(conn, "automation_log")
    run_now(run, NIGHT)
    run_now(run, CAMPAIGNS)
    rows = whale_rows(conn, whale, studio_day(started), log_mark)
    for message in rows["messages"]:
        if message["campaign"] == "whale_at_risk":
            print("The task for the VIP manager:")
            print(
                "\n".join(
                    f"  {line}"
                    for line in hide_sheet_link(message["body"]).splitlines()
                )
            )
    report(command, whale_leaving_results(rows))


# --- players-vip-level-up --------------------------------------------------


def answer_text(status: int, answer: dict) -> str:
    """n8n's answer to the payment webhook, in short. Never the VIP manager's text."""
    if status != 200:
        detail = answer.get("error") or answer.get("message")
        if not detail and status == 403:
            detail = "check GAME_WEBHOOK_TOKEN in .env, then run make n8n-setup"
        return f"n8n {status}: {detail or 'see the executions in n8n'}"
    if answer.get("changed"):
        return (
            f"n8n 200: level {answer.get('old_level')} -> {answer.get('new_level')} "
            f"({answer.get('level_name')}), reward {answer.get('reward')} crystals"
            + (", a new VIP" if answer.get("new_vip") else "")
        )
    return f"n8n 200: no change, level {answer.get('level')}"


def report_payment(
    notify: Callable[[int], tuple[int, dict] | None], payment_id: int, command: str
) -> tuple[int, dict]:
    """The game reports the payment to n8n; a stop when n8n cannot be reached."""
    answer = notify(payment_id)
    if answer is None:
        raise SystemExit(
            f"{command}: n8n did not answer at {N8N_URL} (it is down, or no answer "
            f"came within {NOTIFY_TIMEOUT_S} s). Payment #{payment_id} stays in the "
            "database; the nightly payment check will raise the level."
        )
    print(f"  {answer_text(*answer)}")
    return answer


def wait_for_journal(
    conn,
    sleep: Callable[[float], None],
    action: str,
    player_id: int,
    after_id: int,
    timeout_s: float = NEW_VIP_WAIT_S,
) -> list[dict]:
    """The rows of a players-vip action about a player newer than after_id.

    n8n answers the webhook first; the message to the VIP manager and its row
    come a moment later. Waits up to timeout_s for the first row.
    """
    waited = 0.0
    while True:
        rows = conn.execute(
            "SELECT result, error FROM automation_log WHERE workflow = 'players-vip' "
            "AND action = %s AND entity_type = 'player' AND entity_id = %s AND id > %s "
            "ORDER BY id",
            (action, str(player_id), after_id),
        ).fetchall()
        if rows or waited >= timeout_s:
            return rows
        sleep(POLL_S)
        waited += POLL_S


def player_counts(conn, player_id: int) -> dict:
    """Rows of the player in the tables a level-up writes."""
    return conn.execute(
        "SELECT (SELECT count(*) FROM vip_history WHERE player_id = %(id)s) AS vip_history, "
        "(SELECT count(*) FROM player_messages WHERE player_id = %(id)s) AS player_messages, "
        "(SELECT count(*) FROM vip_players WHERE player_id = %(id)s) AS vip_players",
        {"id": player_id},
    ).fetchone()


def vip_rows(conn, player_id: int, history_mark: int) -> dict:
    """The level, the new vip_history rows, the congratulations and the VIP list row."""
    return {
        "level": conn.execute(
            "SELECT vip_level FROM players WHERE id = %s", (player_id,)
        ).fetchone()["vip_level"],
        "history": conn.execute(
            "SELECT old_level, new_level, reward_crystals FROM vip_history "
            "WHERE player_id = %s AND id > %s ORDER BY id",
            (player_id, history_mark),
        ).fetchall(),
        "congratulations": conn.execute(
            "SELECT cycle_key, channel, language, body FROM player_messages "
            "WHERE player_id = %s AND campaign = 'vip_level_up' ORDER BY id",
            (player_id,),
        ).fetchall(),
        "listed": conn.execute(
            "SELECT manager FROM vip_players WHERE player_id = %s", (player_id,)
        ).fetchone(),
    }


def vip_level_up_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of players-vip-level-up: what it checks and the problem, or None.

    rows: {"player": {"id", "nickname", "language", ...},
           "expected": {"old", "new", "reward"}  (from the VIP levels tab),
           "first": (status, answer) of the payment's report,
           "level", "history", "congratulations", "listed": see vip_rows(),
           "logged": [{"result", "error"}, ...]  (new_vip_sent after the report;
                     None when the answer had no new VIP, so nothing was awaited),
           "second": (status, answer) of the same report again,
           "added": {"vip_history": n, "player_messages": n, "vip_players": n}}
    """
    player, expected = rows["player"], rows["expected"]
    old, new, reward = expected["old"], expected["new"], expected["reward"]
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    status, answer = rows["first"]
    check(
        "n8n answered 200 with a level-up",
        status == 200 and answer.get("changed") is True,
        answer_text(status, answer),
    )
    check(f"level {old} -> {new}", rows["level"] == new, f"level {rows['level']}")
    history = [
        f"vip_history {row['old_level']} -> {row['new_level']}, "
        f"reward {row['reward_crystals']} crystals"
        for row in rows["history"]
    ]
    wanted = f"vip_history {old} -> {new}, reward {reward} crystals"
    check(wanted, history == [wanted], "; ".join(history) or "no new vip_history row")
    language = player["language"]
    found = [
        (row["channel"], row["language"])
        for row in rows["congratulations"]
        if row["cycle_key"] == f"level-{new}"
    ]
    check(
        f"congratulation push in {language}",
        found == [("push", language)],
        "; ".join(f"congratulation via {channel} in {lang}" for channel, lang in found)
        or "no congratulation",
    )
    listed = rows["listed"]
    check(
        f"{player['nickname']} is on the VIP manager's list"
        + (f": {listed['manager']}" if listed else ""),
        listed is not None,
        "not in vip_players",
    )
    logged = rows["logged"]
    check(
        "new_vip_sent ok",
        logged is not None and any(row["result"] == "ok" for row in logged),
        "no new VIP in the answer of n8n"
        if logged is None
        else journal_problem(
            "new_vip_sent",
            logged,
            f"no new_vip_sent row within {NEW_VIP_WAIT_S} s of the answer",
        ),
    )
    status, answer = rows["second"]
    problems = []
    if status != 200 or answer.get("changed") is not False:
        problems.append(answer_text(status, answer))
    added = [f"{table} +{count}" for table, count in rows["added"].items() if count]
    if added:
        problems.append("new rows: " + ", ".join(added))
    check(
        "the same payment again: no change and no new rows",
        not problems,
        "; ".join(problems),
    )
    return results


def vip_level_up(
    conn,
    notify: Callable[[int], tuple[int, dict] | None],
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    rng: random.Random,
    levels: list[dict],
) -> None:
    """players-vip-level-up: a new player one purchase from the top level buys
    it; the game reports the payment to n8n, then the same payment again.

    notify(payment_id) is the game's report (see simulator.live.notify_payment),
    sleep(seconds) waits for the message n8n sends after its answer.
    """
    command = "players-vip-level-up"
    player = make_almost_platinum(conn, clock(), rng, levels)
    price = money(cfg.PACKS[NEW_PACK])
    expected = conn.execute(
        "SELECT vip_level_for(%(paid)s, %(levels)s) AS new, "
        "vip_reward(%(old)s, vip_level_for(%(paid)s, %(levels)s), %(levels)s) AS reward",
        {
            "paid": player["paid"] + price,
            "old": player["level"],
            "levels": Jsonb(levels),
        },
    ).fetchone()
    print(
        f"{player['nickname']} ({player['language']}, {player['country']}) has paid "
        f"{money_text(player['paid'])} in all: VIP level {player['level']}."
    )
    log_mark, history_mark = (
        last_id(conn, "automation_log"),
        last_id(conn, "vip_history"),
    )
    with conn.transaction():
        now = clock()
        add_session(conn, player["id"], now, rng)
        payment_id = add_payment(
            conn, player["id"], now, NEW_PACK, rng, used_transaction_ids(conn)
        )
    print(
        f"{player['nickname']} buys {NEW_PACK} for {money_text(price)}: payment "
        f"#{payment_id}. The game tells n8n..."
    )
    first = report_payment(notify, payment_id, command)
    logged = None  # no new VIP in the answer: no message to wait for
    if first[0] == 200 and first[1].get("new_vip"):
        logged = wait_for_journal(conn, sleep, "new_vip_sent", player["id"], log_mark)
    rows = {
        "player": player,
        "expected": {"old": player["level"], **expected},
        "first": first,
        "logged": logged,
        **vip_rows(conn, player["id"], history_mark),
    }
    for message in rows["congratulations"]:
        print(
            f"Congratulation ({message['channel']}, {message['language']}): "
            f"{message['body']}"
        )
    before = player_counts(conn, player["id"])
    print("The game tells n8n about the same payment again...")
    rows["second"] = report_payment(notify, payment_id, command)
    after = player_counts(conn, player["id"])
    rows["added"] = {table: after[table] - before[table] for table in after}
    report(command, vip_level_up_results(rows))


# --- the commands ----------------------------------------------------------

# n8n reads the tabs of the "Players and reports" sheet. The demos need a few
# of the same numbers and take them from the templates, as `make backfill`
# does (players_history.load_tab).


def night_and_morning_command() -> None:
    with demo_database() as conn:
        night_and_morning(
            conn, run_workflow, partial(db_now, conn), load_tab("settings")
        )


def whale_leaving_command() -> None:
    with demo_database() as conn:
        whale_leaving(
            conn,
            run_workflow,
            partial(db_now, conn),
            random.Random(),
            load_tab("settings"),
            load_tab("vip_levels"),
        )


def vip_level_up_command() -> None:
    notify = partial(notify_payment, PAYMENT_WEBHOOK, webhook_token())
    with demo_database() as conn:
        vip_level_up(
            conn,
            notify,
            partial(db_now, conn),
            time.sleep,
            random.Random(),
            load_tab("vip_levels"),
        )
