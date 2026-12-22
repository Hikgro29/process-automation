"""The Players part of `make backfill`: what the module computes from the history.

The game history has no VIP levels, segments or campaigns. They are rebuilt
here, in the transaction that writes the history, through the same SQL
functions n8n calls, with the tab templates of sheets/players/:
1. VIP levels from the payments, without messages (vip_backfill), and the VIP
   manager's contacts before the first replayed day;
2. each of the last CAMPAIGN_HISTORY_DAYS days in turn: the Night's segments
   at 03:00 studio time; the hourly campaign runs from 04:00 to 23:00 (every
   game time zone has its campaign hour in between), only those at which some
   player's campaign hour begins: the others would plan nothing; the players'
   response to the day's campaigns; the VIP manager's contacts of the day; at
   11:00, as Players · Daily results does, her reminders, taken as sent, and
   the evaluation of the weeks that can be measured;
3. VIP levels again, for what the response bought, and the VIP manager's
   contacts with the players those purchases put on her list.

The response is simulated with the chances of CAMPAIGN_RESPONSE in
simulator/config.py: a player reaches the goal of the campaign at a random
moment of the 7 days after the message, or not at all. In the generated
history a player who left never comes back on his own, so the comeback gift's
effect comes from this response only; the favourite pack's goal, a purchase,
is also reached by purchases the history already has. The evaluation does not
know the chances: it compares the pushes with the control group.

The VIP manager's work is simulated too, and nothing is sent to anyone: she
contacts a player 1 or 2 days after he needs her (see CONTACTS_SQL). The delay
is a hash, not a draw of the response, so the campaigns stay the same. A need
of the history's last day or two has its contact after the history, so a whale
task of those days is still open in the VIP list.

Each SQL function looks only at what happened before its moment, so the later
history, already in the database, does not leak into a past day.
"""

from __future__ import annotations

import math
import random
from dataclasses import astuple
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from psycopg.types.json import Jsonb

from simulator import config as cfg
from simulator.db import ROOT
from simulator.model import (
    CENT,
    Payment,
    Session,
    money,
    net_amount,
    poisson,
    random_moment,
    transaction_id,
)
from simulator.partner_history import STUDIO_TIME, load_sheet_rows

UTC = timezone.utc
SHEETS_DIR = ROOT / "sheets" / "players"
NIGHT_HOUR = 3  # Players · Night recalculates the segments, studio time
CAMPAIGN_HOURS = range(4, 24)  # the hourly runs of Players · Campaigns
REMINDER_HOUR = 11  # Players · Daily results reminds the VIP manager, judges weeks
GOAL_WINDOW_S = 7 * 86400  # a message reaches its goal within 7 days or not at all

# When the campaign hour begins in each time zone of the game on a studio
# day, as plan_campaigns computes it.
DUE_SQL = """
SELECT DISTINCT (%(day)s::date + make_interval(
           hours => setting_number(%(settings)s, 'campaign_local_hour')::integer))
       AT TIME ZONE timezone
FROM players
"""
# The discount of the favourite pack push. Like plan_campaigns, the Offer is
# read only while the campaign is on.
DISCOUNT_SQL = """
SELECT CASE WHEN campaign_enabled(%(campaigns)s, 'favourite_pack')
            THEN sheet_number('Campaigns tab, favourite_pack Offer',
                              campaign_row(%(campaigns)s, 'favourite_pack') ->> 'Offer')
       END
"""
# The messages of a studio day that have a goal, with what the response needs.
DAY_MESSAGES_SQL = """
SELECT m.player_id, m.campaign, m.is_control, m.created_at, p.platform,
       CASE WHEN m.campaign = 'favourite_pack'
            THEN favourite_pack(m.player_id, m.created_at) END
FROM player_messages AS m
JOIN players AS p ON p.id = m.player_id
WHERE m.campaign = ANY (%(campaigns)s)
  AND m.created_at >= %(start)s AND m.created_at < %(end)s
ORDER BY m.created_at, m.player_id, m.campaign
"""
SESSION_SQL = (
    "INSERT INTO sessions (player_id, started_at, duration_s) VALUES (%s, %s, %s)"
)
PAYMENT_SQL = """
INSERT INTO payments (player_id, paid_at, pack, amount_gross, amount_net, store,
                      transaction_id, status, delivered_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
# The VIP manager's contacts in the history. A player needs her on the studio
# day he joined her list or got a whale task, whichever came later; only the
# needs before %(before)s count. She contacts him 1 or 2 days later, by a hash
# of the player and the day (hashtext() may be negative, hence the double
# modulo). The contacts that fall from %(from)s to %(to)s are written, unless
# she reached him on or after his need day already: a contact on the day of a
# whale task counts for it, as in the "Open task" column of vip_players_rows().
CONTACTS_SQL = """
WITH need AS (
    SELECT v.player_id,
           studio_date(greatest(
               CASE WHEN v.assigned_at < %(before)s THEN v.assigned_at END,
               (SELECT max(m.created_at) FROM player_messages AS m
                WHERE m.player_id = v.player_id AND m.campaign = 'whale_at_risk'
                  AND m.created_at < %(before)s))) AS day
    FROM vip_players AS v
), contact AS (
    SELECT player_id, day, day + 1 + ((h.n %% 2) + 2) %% 2 AS on_day
    FROM need,
         hashtext(player_id::text || ':' || to_char(day, 'YYYY-MM-DD')) AS h (n)
    WHERE day IS NOT NULL
)
UPDATE vip_players AS v SET last_contact = c.on_day
FROM contact AS c
WHERE v.player_id = c.player_id
  AND c.on_day BETWEEN %(from)s AND %(to)s
  AND (v.last_contact IS NULL OR v.last_contact < c.day)
"""
# Players · Daily results sends these reminders at 11:00; in the history they
# went out.
REMINDERS_SQL = """
SELECT mark_vip_reminded(
    array(SELECT player_id FROM vip_reminders_due(%(at)s, %(settings)s)), %(at)s)
"""
BY_LEVEL_SQL = """
SELECT l.level, (SELECT count(*) FROM players AS p WHERE p.vip_level >= l.level)
FROM vip_levels_checked(%s) AS l
ORDER BY l.level
"""
COUNTS_SQL = """
SELECT (SELECT count(DISTINCT segment_date) FROM player_segments),
       count(*) FILTER (WHERE campaign IN ('comeback_gift', 'favourite_pack')
                          AND channel = 'push'),
       count(*) FILTER (WHERE is_control),
       count(*) FILTER (WHERE campaign = 'whale_at_risk'),
       (SELECT count(DISTINCT week_start) FROM campaign_results)
FROM player_messages
"""


class Message(NamedTuple):
    """A campaign message with a goal, as the response needs it."""

    player_id: int
    campaign: str
    is_control: bool
    created_at: datetime
    platform: str
    pack: str | None  # favourite_pack: the pack the push offers


def load_tab(name: str) -> list[dict]:
    """A tab of the "Players and reports" sheet from its template, as n8n reads it."""
    return load_sheet_rows(SHEETS_DIR / f"{name}.csv")


def studio_moment(day: date, hour: int) -> datetime:
    """A whole hour of a studio day, in UTC."""
    return datetime.combine(day, time(hour), STUDIO_TIME).astimezone(UTC)


def session_length(rng: random.Random) -> int:
    """Seconds, as in the history (simulator.model): about 8 min, 30 s to 2 h."""
    seconds = rng.lognormvariate(math.log(cfg.SESSION_MEDIAN_S), cfg.SESSION_SIGMA)
    low, high = cfg.SESSION_LIMITS_S
    return int(min(max(seconds, low), high))


def goal_moment(rng: random.Random, sent_at: datetime, lead_s: int = 0) -> datetime:
    """A moment in (sent_at + lead_s seconds, sent_at + 7 days], to the second."""
    return sent_at + timedelta(seconds=rng.randint(lead_s + 1, GOAL_WINDOW_S))


def respond(
    rng: random.Random,
    messages: list[Message],
    end: datetime,
    discount: Decimal | None,
    used_ids: set[str],
) -> tuple[list[Session], list[Payment]]:
    """The players' response to campaign messages: the sessions and payments it adds.

    A message reaches its goal with the chance of CAMPAIGN_RESPONSE for its
    group (push or control) at a moment uniform in the 7 days after it; a goal
    at or after end, the end of the history, has not happened. Came back: a
    session at that moment and Poisson(1.2) more later that day, as on a day of
    play in the history. Bought: at that moment a successful payment for the
    favourite pack, during a session that began a little earlier; with the
    push's discount, at the full price in the control group, which never saw
    the offer. used_ids holds the transaction ids taken; new ones join it.
    """
    sessions: list[Session] = []
    payments: list[Payment] = []
    for message in messages:
        group = "control" if message.is_control else "push"
        if rng.random() >= cfg.CAMPAIGN_RESPONSE[message.campaign][group]:
            continue
        sent_at = message.created_at.astimezone(UTC)
        if message.campaign == "comeback_gift":
            came_at = goal_moment(rng, sent_at)
            if came_at >= end:
                continue
            starts = [came_at] + [
                random_moment(rng, came_at.date(), not_before=came_at)
                for _ in range(poisson(rng, cfg.EXTRA_SESSIONS_MEAN))
            ]
            sessions += [
                Session(message.player_id, start, session_length(rng))
                for start in sorted(starts)
            ]
        else:
            duration = session_length(rng)
            # paid during the session, as in the history
            paid_after = rng.randint(10, duration)
            paid_at = goal_moment(rng, sent_at, lead_s=paid_after)
            if paid_at >= end:
                continue
            started_at = paid_at - timedelta(seconds=paid_after)
            sessions.append(Session(message.player_id, started_at, duration))
            gross = money(cfg.PACKS[message.pack])
            if not message.is_control:
                gross = (gross * (100 - discount) / 100).quantize(
                    CENT, rounding=ROUND_HALF_UP
                )
            store = "app_store" if message.platform == "ios" else "google_play"
            payments.append(
                Payment(
                    message.player_id,
                    paid_at,
                    message.pack,
                    gross,
                    net_amount(gross),
                    store,
                    transaction_id(rng, store, used_ids),
                    "success",
                    paid_at + timedelta(seconds=rng.randint(1, 5)),
                )
            )
    return sessions, payments


def run(conn, end_date: date, seed: int, history_days: int = cfg.HISTORY_DAYS) -> dict:
    """Rebuild the Players data of the history that ends on end_date.

    simulator.backfill.run calls it right after writing the history, in the
    same transaction; history_days is the length of that history. The same
    seed gives the same result. Returns the summary (see summarize).
    """
    rng = random.Random(f"{seed}/players")
    settings = Jsonb(load_tab("settings"))
    campaigns = Jsonb(load_tab("campaigns"))
    levels = Jsonb(load_tab("vip_levels"))
    end = datetime.combine(end_date + timedelta(days=1), time(0), UTC)
    days = min(cfg.CAMPAIGN_HISTORY_DAYS, history_days)
    first = end_date - timedelta(days=days - 1)  # the first replayed day
    conn.execute("SELECT vip_backfill(%s, %s, %s)", (levels, settings, end))
    # the VIP manager's contacts before the first replayed day: she worked
    # before the campaigns began
    conn.execute(
        CONTACTS_SQL,
        {
            "before": studio_moment(first, 0),
            "from": date.min,
            "to": first - timedelta(days=1),
        },
    )
    discount = conn.execute(DISCOUNT_SQL, {"campaigns": campaigns}).fetchone()[0]
    used_ids = {row[0] for row in conn.execute("SELECT transaction_id FROM payments")}

    for offset in range(days - 1, -1, -1):
        day = end_date - timedelta(days=offset)
        # the Night
        conn.execute(
            "SELECT recalculate_segments(%s, %s)",
            (studio_moment(day, NIGHT_HOUR), settings),
        )
        # the hourly campaign runs that have players due
        due = conn.execute(DUE_SQL, {"day": day, "settings": settings}).fetchall()
        for hour in CAMPAIGN_HOURS:  # all before the end: 23:00 is 21:00 UTC at most
            at = studio_moment(day, hour)
            if any(at - timedelta(hours=1) < due_at <= at for (due_at,) in due):
                conn.execute(
                    "SELECT plan_campaigns(%s, false, %s, %s)",
                    (at, settings, campaigns),
                )
        # the players' response to the day's campaigns
        found = conn.execute(
            DAY_MESSAGES_SQL,
            {
                "campaigns": list(cfg.CAMPAIGN_RESPONSE),
                "start": studio_moment(day, 0),
                "end": studio_moment(day + timedelta(days=1), 0),
            },
        ).fetchall()
        sessions, payments = respond(
            rng, [Message(*row) for row in found], end, discount, used_ids
        )
        with conn.cursor() as cur:
            cur.executemany(SESSION_SQL, [astuple(s) for s in sessions])
            cur.executemany(PAYMENT_SQL, [astuple(p) for p in payments])
        # the VIP manager's contacts of the day: before 11:00, so a player she
        # reached gets no reminder
        conn.execute(
            CONTACTS_SQL, {"before": studio_moment(day, 0), "from": day, "to": day}
        )
        # 11:00: Daily results reminds her and judges the weeks that matured
        daily_results = studio_moment(day, REMINDER_HOUR)
        conn.execute(REMINDERS_SQL, {"at": daily_results, "settings": settings})
        conn.execute("SELECT evaluate_campaigns(%s)", (daily_results,))

    conn.execute("SELECT vip_backfill(%s, %s, %s)", (levels, settings, end))
    # the contacts with the players the response's purchases put on the list:
    # they joined it after their day was replayed
    conn.execute(CONTACTS_SQL, {"before": end, "from": first, "to": end_date})
    return summarize(conn)


def summarize(conn) -> dict:
    """The Players data now in the database, as `make backfill` reports it."""
    levels = Jsonb(load_tab("vip_levels"))
    by_level = dict(conn.execute(BY_LEVEL_SQL, (levels,)).fetchall())
    days, pushes, control, tasks, weeks = conn.execute(COUNTS_SQL).fetchone()
    return {
        "segment_days": days,
        "vip_by_level": by_level,
        "pushes": pushes,
        "control": control,
        "tasks": tasks,
        "weeks": weeks,
    }


def count_text(count: int, one: str, many: str) -> str:
    """'1 push', '2,953 pushes'."""
    return f"{count:,} {one if count == 1 else many}"


def format_summary(summary: dict) -> str:
    """The Players line of `make backfill`."""
    levels = ", ".join(
        f"{level}+ {count:,}" for level, count in summary["vip_by_level"].items()
    )
    return (
        f"Players: {count_text(summary['segment_days'], 'day', 'days')} of segments; "
        f"VIP {levels}; {count_text(summary['pushes'], 'push', 'pushes')}, "
        f"{summary['control']:,} in control groups, "
        f"{count_text(summary['tasks'], 'task', 'tasks')} for the VIP manager; "
        f"{count_text(summary['weeks'], 'campaign week', 'campaign weeks')} measured"
    )
