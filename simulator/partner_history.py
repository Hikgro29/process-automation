"""90 days of partner applications, run through the same SQL functions as n8n.

The history starts with the twelve creators the studio already works with (their
codes are simulator.config.PARTNER_CODES) and adds 5-10 applications a day. Each
application goes into the inbox and through register_application, score_partner
and route_partner with the sheet templates in sheets/partners/. The team's work
happens on the same timeline: first responses and decisions go through
sync_partner_statuses, reminders through mark_partner_reminders, each at its own
moment in the past. At the end partner_results counts the players of each code.

Usage: python -m simulator.partner_history [--reset] [--days 90] [--seed 7]
       [--end-date 2026-12-18]
       python -m simulator.partner_history --csv build/partners/applications.csv

Without --reset the history goes only into an empty partners table. --reset
deletes every partner and the whole inbox first, live applications too.
"""

from __future__ import annotations

import argparse
import csv
import heapq
import itertools
import json
import math
import random
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb, set_json_loads

from simulator import config as cfg
from simulator.applications import (
    CHANNELS,
    NO_AUDIENCE_SHARE,
    Application,
    CreatorProfile,
    build_creator,
    random_application,
    render_application,
)
from simulator.backfill import positive_int
from simulator.db import ROOT, apply_schema, connect
from simulator.model import random_moment

UTC = timezone.utc
SHEETS_DIR = ROOT / "sheets" / "partners"
STUDIO_TIME = ZoneInfo("Europe/Chisinau")
DIGEST_HOUR = 10  # the morning digest of warm and cold applications, studio time
# The columns of the "Applications" tab, in sheet order (see partner_sheet_row).
APPLICATIONS_HEADERS = [
    "Partner ID", "Nickname", "Platform", "Channel", "Audience", "Audience language",
    "Country", "Offer", "Channels", "Applications", "Score", "Score breakdown",
    "Category", "Flag", "Manager", "Status", "First application", "Last application",
    "First response", "Partner code", "Players", "Revenue", "Original text",
]  # fmt: skip

# The partners the studio already works with: platform, audience language,
# country, audience size and what they do. The nickname comes from the code.
EXISTING_FACTS = {
    "IRONWOLF": ("youtube", "ru", "KZ", 185_000, "sponsored integration"),
    "GEARQUEEN": ("twitch", "en", "GB", 64_000, "stream sponsorship"),
    "BARONPLAYS": ("youtube", "ro", "RO", 92_000, "review video"),
    "KNIGHTMD": ("tiktok", "ro", "MD", 41_000, "shorts series"),
    "RAVENRO": ("instagram", "ro", "RO", 28_000, "giveaway"),
    "TINKERTV": ("twitch", "ru", "MD", 23_000, "stream sponsorship"),
    "COGMASTER": ("youtube", "en", "US", 150_000, "review video"),
    "DUKEKZ": ("youtube", "ru", "KZ", 76_000, "sponsored integration"),
    "STEAMLANCE": ("tiktok", "en", "DE", 210_000, "shorts series"),
    "BRASSFOX": ("telegram", "ru", "UZ", 18_000, "sponsored post"),
    "FORGEMAMA": ("instagram", "en", "PL", 35_000, "giveaway"),
    "SPRINGLORD": ("twitch", "ro", "RO", 12_000, "long-term ambassador"),
}
EXISTING_DAYS_BEFORE = (30, 200)  # their first application, before the history

REPEAT_SHARE = 0.15  # creators who write again...
REPEAT_DAYS = (1, 10)  # ...this many days later, through another channel
# The team answers between 09:00 and 21:00 studio time, every day. A hot
# application is answered within hours of its alert, warm and cold ones within
# hours of arrival; what comes at night waits for the morning. The slow ones
# get reminders, as in partner_reminders_due.
WORK_HOURS = (9, 21)
HOT_RESPONSE_HOURS = (0.25, 6.0, 1.0)  # low, high, most likely
RESPONSE_MEDIAN_HOURS = {"warm": 5, "cold": 9}
RESPONSE_SPREAD = 0.8  # lognormal sigma
RESPONSE_MAX_HOURS = 96
# The first reminder, as in partner_reminders_due: a hot application 4 hours
# after it came, warm and cold ones 24 hours after the digest that listed them.
DEADLINE_HOURS = {"hot": 4, "warm": 24, "cold": 24}
ESCALATION_HOURS = 24
# Talks take a week: the team decides 7-9 days after the application, and some
# talks last up to a month. So the last week is all new or in progress.
DECISION_DAYS = 7
DECISION_EXTRA_DAYS = (0, 2)
LONG_TALKS_SHARE = 0.10
LONG_TALKS_EXTRA_DAYS = (2, 21)
AGREE_SHARE = {"hot": 0.45, "warm": 0.15, "cold": 0.03}  # the rest are rejected


def nickname_from_code(code: str) -> str:
    """'IRONWOLF' -> 'IronWolf', 'KNIGHTMD' -> 'KnightMD'.

    The first word is one of the game's nickname words; a two-letter rest
    (a country or 'TV') stays in capitals.
    """
    words = cfg.NICK_ADJECTIVES + cfg.NICK_NOUNS
    first = next(word for word in words if code.startswith(word.upper()))
    rest = code[len(first) :]
    return first + (rest if len(rest) <= 2 else rest.capitalize())


def existing_partner(code: str) -> CreatorProfile:
    platform, language, country, audience, offer = EXISTING_FACTS[code]
    nickname = nickname_from_code(code)
    handle = nickname if platform in ("youtube", "telegram") else nickname.lower()
    return build_creator(
        nickname, handle, platform, audience, language, country, offer, language
    )


EXISTING_PARTNERS = [existing_partner(code) for code in cfg.PARTNER_CODES]


def load_sheet_rows(path: Path) -> list[dict]:
    """A tab from its CSV template, as n8n reads it from Google Sheets: rows
    keyed by the header, every cell as text."""
    with open(path, encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def generate_applications(
    end_date: date,
    days: int = cfg.HISTORY_DAYS,
    per_day: tuple[int, int] = (5, 10),
    seed: int = 7,
) -> list[Application]:
    """The applications of the history, oldest first.

    Every day brings per_day applications. Most come from new creators. About
    15% of creators write again 1-10 days later through another channel, with
    the same channel link, so the repeat merges with their first application.
    """
    rng = random.Random(seed)
    start = end_date - timedelta(days=days - 1)
    taken = {creator.nickname.lower() for creator in EXISTING_PARTNERS}
    repeats_on = defaultdict(list)  # day -> first applications of those who write again
    applications: list[Application] = []
    for index in range(days):
        day = start + timedelta(days=index)
        repeats = repeats_on.pop(day, [])
        for _ in range(max(rng.randint(*per_day) - len(repeats), 0)):
            # A new creator: one more draw while the nickname is taken.
            application = random_application(
                rng, random_moment(rng, day), len(applications)
            )
            while application.creator.nickname.lower() in taken:
                application = random_application(
                    rng, random_moment(rng, day), len(applications)
                )
            taken.add(application.creator.nickname.lower())
            applications.append(application)
            if application.has_link and rng.random() < REPEAT_SHARE:
                later = day + timedelta(days=rng.randint(*REPEAT_DAYS))
                repeats_on[later].append(application)
        for first in repeats:
            channel = rng.choice([c for c in CHANNELS if c != first.channel])
            free_text = channel != "form"
            applications.append(
                render_application(
                    rng,
                    first.creator,
                    channel,
                    random_moment(rng, day),
                    len(applications),
                    include_audience=not (
                        free_text and rng.random() < NO_AUDIENCE_SHARE
                    ),
                )
            )
    return sorted(applications, key=lambda application: application.received_at)


def existing_applications(rng: random.Random, start: date) -> list[Application]:
    """The form applications of the partners the studio already works with."""
    applications = []
    for seq, creator in enumerate(EXISTING_PARTNERS):
        day = start - timedelta(days=rng.randint(*EXISTING_DAYS_BEFORE))
        moment = random_moment(rng, day)
        applications.append(render_application(rng, creator, "form", moment, seq))
    return applications


def partner_code(nickname: str) -> str:
    """The code players enter in the game: the nickname in capitals."""
    return re.sub(r"[^A-Z0-9]", "", nickname.upper())


def next_digest(moment: datetime) -> datetime:
    """The first morning digest (10:00 studio time) after the moment."""
    local = moment.astimezone(STUDIO_TIME)
    digest = local.replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
    if digest <= local:
        digest += timedelta(days=1)
    return digest.astimezone(UTC)


def at_work(rng: random.Random, moment: datetime) -> datetime:
    """The moment if the team is at work then, else early the next morning."""
    local = moment.astimezone(STUDIO_TIME)
    start, finish = WORK_HOURS
    if start <= local.hour < finish:
        return moment
    day = local.date() if local.hour < start else local.date() + timedelta(days=1)
    opening = datetime.combine(day, time(start), STUDIO_TIME)
    return (opening + timedelta(minutes=rng.randint(5, 120))).astimezone(UTC)


def next_check(moment: datetime) -> datetime:
    """The first hourly deadline check at or after the moment."""
    hour = moment.replace(minute=0, second=0, microsecond=0)
    return hour if hour == moment else hour + timedelta(hours=1)


class Timeline:
    """What happens, in time order: applications and the team's work."""

    def __init__(self, end: datetime):
        self.end = end
        self.events: list[tuple] = []
        self.order = itertools.count()  # same moment: first added, first done

    def add(self, moment: datetime, action: str, *details) -> None:
        if moment <= self.end:  # what would come after the end has not happened yet
            event = (moment, next(self.order), action, details)
            heapq.heappush(self.events, event)

    def __iter__(self):
        while self.events:
            moment, _, action, details = heapq.heappop(self.events)
            yield moment, action, details


def process(
    conn, application: Application, rules: Jsonb, managers: Jsonb, rng: random.Random
) -> tuple[int, bool, str, datetime]:
    """What n8n does with one application: inbox, fields, registration, score
    and manager. A free-text application gets a correct AI reading of its text.

    Returns the partner id, whether it is a repeat, the category and the moment
    the application was processed.
    """
    received_at = application.received_at
    processed_at = received_at + timedelta(seconds=rng.randint(40, 240))
    inbox_id = conn.execute(
        "INSERT INTO partner_inbox (received_at, channel, external_id, raw_text, "
        "form_fields, status, attempts, claimed_at, processed_at) "
        "VALUES (%s, %s, %s, %s, %s, 'processed', 1, %s, %s) RETURNING id",
        (
            received_at,
            application.channel,
            application.external_id,
            application.raw_text,
            Jsonb(application.form_fields),
            received_at + timedelta(seconds=rng.randint(2, 30)),
            processed_at,
        ),
    ).fetchone()[0]
    ai = None if application.channel == "form" else Jsonb(application.stated_fields())
    fields = conn.execute(
        "UPDATE partner_inbox SET extracted = merge_extracted(fields_from_inbox(id), %s) "
        "WHERE id = %s RETURNING extracted",
        (ai, inbox_id),
    ).fetchone()[0]
    registered = conn.execute(
        "SELECT register_application(%s, %s)", (inbox_id, Jsonb(fields))
    ).fetchone()[0]
    partner_id = registered["partner_id"]
    category = conn.execute(
        "SELECT score_partner(%s, %s)->>'category'", (partner_id, rules)
    ).fetchone()[0]
    conn.execute("SELECT route_partner(%s, %s)", (partner_id, managers))
    return partner_id, registered["is_repeat"], category, processed_at


def plan_team_work(
    timeline: Timeline,
    rng: random.Random,
    partner_id: int,
    category: str,
    received_at: datetime,
    processed_at: datetime,
    code: str,
    agreed: bool | None = None,
) -> None:
    """The team's work on a new partner: the alert or the digest, the first
    response, reminders while it waits, and the decision after a week of talks.

    code: the partner code if they agree. agreed: None decides at random.
    """
    if category == "hot":
        notified = processed_at  # the hot alert goes out at once
        hours = rng.triangular(*HOT_RESPONSE_HOURS)
        respond = at_work(rng, processed_at + timedelta(hours=hours))
    else:
        median = RESPONSE_MEDIAN_HOURS[category]
        hours = rng.lognormvariate(math.log(median), RESPONSE_SPREAD)
        hours = min(hours, RESPONSE_MAX_HOURS)
        respond = at_work(rng, received_at + timedelta(hours=hours))
        # In the next digest, unless a manager took it up from the sheet before.
        notified = min(next_digest(processed_at), respond)
    # The deadline counts from the moment the manager heard of the application:
    # the hot alert goes out at once, warm and cold wait for the digest.
    deadline_from = received_at if category == "hot" else notified
    reminder = next_check(deadline_from + timedelta(hours=DEADLINE_HOURS[category]))
    escalation = reminder + timedelta(hours=ESCALATION_HOURS)
    if rng.random() < LONG_TALKS_SHARE:
        extra_days = rng.uniform(*LONG_TALKS_EXTRA_DAYS)
    else:
        extra_days = rng.uniform(*DECISION_EXTRA_DAYS)
    decide = at_work(rng, received_at + timedelta(days=DECISION_DAYS + extra_days))
    if agreed is None:
        agreed = rng.random() < AGREE_SHARE[category]

    timeline.add(notified, "notify", partner_id)
    if reminder < respond:
        timeline.add(reminder, "remind", partner_id, "reminder")
    if escalation < respond:
        timeline.add(escalation, "remind", partner_id, "escalation")
    timeline.add(respond, "sync", partner_id, "in progress", "")
    if agreed:
        timeline.add(max(decide, respond), "sync", partner_id, "agreed", code)
    else:
        timeline.add(max(decide, respond), "sync", partner_id, "rejected", "")


def run(
    conn,
    end_date: date,
    days: int = cfg.HISTORY_DAYS,
    seed: int = 7,
    reset: bool = False,
) -> dict:
    """Write the partner history; with reset=True it replaces partners and inbox.

    The applications are generated first, then one transaction writes them all,
    so a failure leaves the database as it was. Returns a summary.
    """
    apply_schema(conn)
    # A read in its own short transaction, so the write below starts a new one.
    with conn.transaction():
        partners = conn.execute("SELECT count(*) FROM partners").fetchone()[0]
    if partners and not reset:
        raise RuntimeError(
            "The database already has partners. Run with --reset to rebuild the "
            "partner history: it deletes every partner and the whole inbox."
        )
    start = end_date - timedelta(days=days - 1)
    end = datetime.combine(end_date + timedelta(days=1), time(0), UTC)
    applications = generate_applications(end_date, days, seed=seed)
    rng = random.Random(f"{seed}/team")  # the team's choices, apart from the texts
    codes = dict(zip((c.nickname for c in EXISTING_PARTNERS), cfg.PARTNER_CODES))
    rules = Jsonb(load_sheet_rows(SHEETS_DIR / "scoring_rules.csv"))
    managers = Jsonb(load_sheet_rows(SHEETS_DIR / "managers.csv"))

    timeline = Timeline(end)
    for application in existing_applications(rng, start) + applications:
        timeline.add(application.received_at, "apply", application)
    with conn.transaction():
        if reset:
            conn.execute("TRUNCATE partner_inbox, partners RESTART IDENTITY")
        for moment, action, details in timeline:
            if action == "apply":
                (application,) = details
                partner_id, is_repeat, category, processed_at = process(
                    conn, application, rules, managers, rng
                )
                if not is_repeat:
                    nickname = application.creator.nickname
                    plan_team_work(
                        timeline,
                        rng,
                        partner_id,
                        category,
                        application.received_at,
                        processed_at,
                        codes.get(nickname) or partner_code(nickname),
                        agreed=True if nickname in codes else None,
                    )
            elif action == "notify":
                # mark_partner_notified() stamps now(); here the moment is past
                conn.execute(
                    "UPDATE partners SET notified_at = %s WHERE id = %s",
                    (moment, *details),
                )
            elif action == "remind":
                partner_id, kind = details
                conn.execute(
                    "SELECT mark_partner_reminders(%s, %s, %s)",
                    ([partner_id], kind, moment),
                )
            else:  # a manager changed the status in the sheet; n8n syncs it
                partner_id, status, code = details
                row = {
                    "Partner ID": partner_id,
                    "Status": status,
                    "Manager": "",
                    "Partner code": code,
                }
                synced = conn.execute(
                    "SELECT sync_partner_statuses(%s, %s)", (Jsonb([row]), moment)
                ).fetchone()[0]
                if synced["updated"] != 1:
                    raise RuntimeError(f"The status change was not applied: {row}")
        conn.execute("SELECT count(*) FROM partner_results(%s)", (end,))
    return summarize(conn, start, end_date, end, len(applications))


def summarize(
    conn, start: date, end_date: date, end: datetime, applications: int
) -> dict:
    def number(query: str, *params):
        return conn.execute(query, params).fetchone()[0]

    def counts(query: str) -> dict:
        return dict(conn.execute(query).fetchall())

    head = next(
        row["Name"]
        for row in load_sheet_rows(SHEETS_DIR / "managers.csv")
        if row["Role"] == "head"
    )
    return {
        "start_date": start,
        "end_date": end_date,
        "applications": applications,
        "repeats": number("SELECT count(*) FROM partner_inbox WHERE is_repeat"),
        "partners": number("SELECT count(*) FROM partners"),
        "existing_partners": len(EXISTING_PARTNERS),
        "categories": counts(
            "SELECT category, count(*) FROM partners GROUP BY 1 ORDER BY 1"
        ),
        "clarify": number("SELECT count(*) FROM partners WHERE flag = 'clarify'"),
        "statuses": counts(
            "SELECT status, count(*) FROM partners GROUP BY 1 ORDER BY 1"
        ),
        "managers": counts(
            "SELECT manager, count(*) FROM partners GROUP BY 1 ORDER BY 1"
        ),
        "in_work": counts("SELECT manager, in_work FROM manager_load()"),
        "reminded": number(
            "SELECT count(*) FROM partners WHERE reminded_at IS NOT NULL"
        ),
        "escalated": number(
            "SELECT count(*) FROM partners WHERE escalated_at IS NOT NULL"
        ),
        "due_at_end": number(
            "SELECT count(*) FROM partner_reminders_due(%s, %s)", head, end
        ),
        "digest_at_end": number("SELECT count(*) FROM partner_digest(%s)", end),
        "codes": number("SELECT count(partner_code) FROM partners"),
        "players": number("SELECT coalesce(sum(players), 0) FROM partners"),
        "revenue": number("SELECT coalesce(sum(revenue), 0) FROM partners"),
    }


def format_summary(summary: dict) -> str:
    def listing(values: dict) -> str:
        return ", ".join(f"{key.replace('_', ' ')} {n}" for key, n in values.items())

    in_work = summary["in_work"]
    managers = ", ".join(
        f"{name} {total} ({in_work.get(name, 0)} in work)"
        for name, total in summary["managers"].items()
    )
    return "\n".join(
        [
            f"Partner history {summary['start_date']} .. {summary['end_date']}: "
            f"{summary['applications']} applications, "
            f"{summary['repeats']} of them repeats",
            f"Partners: {summary['partners']}, {summary['existing_partners']} of "
            "them already work with the studio",
            f"Categories: {listing(summary['categories'])}; "
            f"{summary['clarify']} to clarify",
            f"Statuses: {listing(summary['statuses'])}",
            f"Managers: {managers}",
            f"Reminders: {summary['reminded']}, escalations: {summary['escalated']}",
            f"Waiting at the end: {summary['statuses'].get('new', 0)} new, "
            f"{summary['due_at_end']} reminders due, "
            f"{summary['digest_at_end']} for the morning digest",
            f"Partner codes: {summary['codes']}, players {summary['players']}, "
            f"revenue ${summary['revenue']}",
        ]
    )


def export_csv(conn, path: Path) -> int:
    """Write the "Applications" tab as CSV, for the first upload to Google Sheets.

    One row per partner, built by partner_sheet_row() as n8n builds it, in the
    sheet's column order. Returns the number of rows.
    """
    with conn.cursor() as cur:
        # Decimals stay exact: revenue 14.90 is written as 14.90.
        set_json_loads(partial(json.loads, parse_float=Decimal), cur)
        rows = cur.execute(
            "SELECT partner_sheet_row(id, true) FROM partners ORDER BY id"
        ).fetchall()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(APPLICATIONS_HEADERS)
        for (row,) in rows:
            if list(row) != APPLICATIONS_HEADERS:
                raise ValueError(f"partner_sheet_row gave other columns: {list(row)}")
            writer.writerow(row.values())
    return len(rows)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Generate the partner application history"
    )
    parser.add_argument(
        "--reset", action="store_true", help="replace the partners and the inbox"
    )
    parser.add_argument("--days", type=positive_int, help=f"default {cfg.HISTORY_DAYS}")
    parser.add_argument("--seed", type=int, help="default 7")
    parser.add_argument(
        "--end-date",
        help="last day of the history, YYYY-MM-DD (default: yesterday, UTC)",
    )
    parser.add_argument(
        "--csv",
        metavar="PATH",
        help="write the Applications tab to a CSV file; alone, it only exports",
    )
    args = parser.parse_args(argv)
    # --csv alone only exports; any other option generates the history first.
    generate = args.csv is None or any(
        (args.reset, args.days, args.seed is not None, args.end_date)
    )
    with connect() as conn:
        if generate:
            end_date = (
                date.fromisoformat(args.end_date)
                if args.end_date
                else datetime.now(UTC).date() - timedelta(days=1)
            )
            summary = run(
                conn,
                end_date,
                args.days or cfg.HISTORY_DAYS,
                7 if args.seed is None else args.seed,
                reset=args.reset,
            )
            print(format_summary(summary))
        if args.csv:
            count = export_csv(conn, Path(args.csv))
            print(f"Wrote {count} partners to {args.csv}")


if __name__ == "__main__":
    main()
