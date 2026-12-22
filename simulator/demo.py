"""Demo commands: partner applications sent to the n8n intake webhook.

Usage:
    python -m simulator.demo partner-send --channel form|discord|email [--seed N]
    python -m simulator.demo partner-multichannel
    python -m simulator.demo partner-stream [--count 12] [--interval 3]
    python -m simulator.demo partner-digest-now
    python -m simulator.demo partner-outage [--service telegram|google]
    python -m simulator.demo partner-ai-check [--count 10]
    python -m simulator.demo players-night-and-morning
    python -m simulator.demo players-whale-leaving
    python -m simulator.demo players-vip-level-up

The players-* commands live in simulator/players_demo.py.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from psycopg.rows import dict_row

from simulator.applications import (
    CHANNELS,
    PLATFORM_NAMES,
    Application,
    CreatorProfile,
    build_creator,
    build_intake_payload,
    make_creator,
    render_application,
)
from simulator.db import connect
from simulator.partner_history import STUDIO_TIME

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# n8n on this computer. N8N_URL points the demo at another copy of the stack.
N8N_URL = os.environ.get("N8N_URL", "http://localhost:5678")
INTAKE_URL = f"{N8N_URL}/webhook/partner-intake"

# One fixed application per channel: partner-send shows the intake, the same
# way on every run. form_fields keys are the ones fields_from_inbox() reads:
# form fields, or the sender as the channel reports it (Discord user, email
# From header).
EXAMPLES = {
    "form": {
        "raw_text": "Хочу сделать обзор Clockwork Kingdoms и розыгрыш для зрителей.",
        "form_fields": {
            "nickname": "QuillAndCog",
            "platform": "youtube",
            "channel_url": "https://www.youtube.com/@QuillAndCog",
            "email": "quillandcog@example.com",
            "audience_size": 64000,
            "audience_language": "ru",
            "country": "KZ",
            "offer": "review video and a giveaway",
        },
    },
    "discord": {
        "raw_text": (
            "Salut! Sunt RustyLancer, fac stream-uri pe Twitch "
            "(https://www.twitch.tv/rustylancer, 18.000 de urmăritori, România). "
            "Aș vrea un cod de partener pentru Clockwork Kingdoms."
        ),
        "form_fields": {"discord_user": "rustylancer"},
    },
    "email": {
        "raw_text": (
            "Hello! I make TikTok videos about strategy games "
            "(https://www.tiktok.com/@tinytactician, 22,000 followers, mostly UK). "
            "I would like to do a paid review of Clockwork Kingdoms."
        ),
        "form_fields": {
            "from": "TinyTactician <tinytactician@example.com>",
            "subject": "Paid review of Clockwork Kingdoms",
        },
    },
}

# partner-multichannel: the hot creator of the "how it works" example writes
# through the form, then Discord, then email. All three must merge into one
# partner: one hot alert for the manager, two "wrote again" notes.
MULTICHANNEL_NICKNAME = "SteamWarden"
MULTICHANNEL_CHANNELS = ("form", "discord", "email")
MULTICHANNEL_SEED = 2026
SEND_PAUSE_S = 5
PROCESS_TIMEOUT_S = 120
POLL_S = 2

# partner-stream: new creators write one after another through all three
# channels in all three languages (see stream_plan).
STREAM_COUNT = 12
STREAM_INTERVAL_S = 3
STREAM_MIN_COUNT = 5
STREAM_LANGUAGES = ("ru", "ro", "en")
STREAM_CHANNELS = ("discord", "email", "form")  # new creators take them in turn
STREAM_REPEATED = 2  # index of the first new creator: they write again at the end
STREAM_LABELS = {
    "hot": "hot",
    "no_audience": "no audience",
    "new": "",
    "repeat": "writes again",
}

# partner-digest-now runs "Partners · Morning digest" with the n8n CLI, which
# starts at the workflow's "Run now" trigger. The CLI starts a second n8n in the
# container. Its task broker, which runs the Code nodes, needs a port of its
# own: the running n8n holds the default 5679.
DIGEST_WORKFLOW_ID = "ckPartnersDigest"
N8N_EXECUTE = (
    "docker",
    "compose",
    "exec",
    "-T",
    "-e",
    "N8N_RUNNERS_BROKER_PORT=5690",
    "n8n",
    "n8n",
    "execute",
)

# partner-outage: one hot application while a service is down. The demo gives
# the service's setting a value the service refuses, so the first attempt fails
# after 3 tries and the admin gets one alert. Then it puts the real value back,
# and the dispatcher's retry, about a minute later, processes the application.
OUTAGES = {  # service: (setting, value for the outage, what the service answers)
    "telegram": ("telegram_team_chat_id", "0", 'Telegram answers "chat not found"'),
    "google": ("partners_sheet_id", "broken-sheet-id-for-demo", "Google answers 404"),
}
OUTAGE_SEED = 1010
OUTAGE_FAIL_TIMEOUT_S = 90
OUTAGE_RETRY_TIMEOUT_S = 180
SET_SETTING = "UPDATE app_settings SET value = %s WHERE key = %s"

# partner-ai-check: free-text applications whose answers are known, to see how
# well Claude reads them. Discord and email, ru, ro and en, so that every channel
# meets every language; some applications leave out the link or the audience,
# and the right answer for those is "nothing".
AI_CHECK_COUNT = 10
AI_CHECK_MIN_COUNT = 3  # one application per language
AI_CHECK_INTERVAL_S = 2
AI_CHECK_CHANNELS = ("discord", "email")
AI_CHECK_LANGUAGES = ("ru", "ro", "en")
AI_CHECK_LABELS = {"full": "", "no_link": "no link", "no_audience": "no audience"}
# What the check compares: the fields that decide the score and the duplicates.
AI_CHECK_FIELDS = (
    "channel_url",
    "platform",
    "audience_size",
    "audience_language",
    "audience_country",
)
AI_CHECK_EXACT = ("channel_url", "platform")  # right in every application
AI_CHECK_MIN_SHARE = 0.8  # the other fields: right in at least this share
AI_CHECK_SIZE_TOLERANCE = 0.01  # "about 120k" is within 1% of 120000


def message_id(channel: str, rng: random.Random) -> str:
    """An id that looks like the channel's own message id."""
    if channel == "discord":
        return str(rng.randrange(10**18, 10**19))  # Discord ids are 19-digit numbers
    if channel == "email":
        return f"<{rng.getrandbits(64):016x}@mail.example.com>"  # the Message-ID header
    return f"form-{rng.getrandbits(32):08x}"


def send_application(payload: dict, token: str) -> dict:
    """POST one application to the intake webhook and return its JSON answer."""
    request = urllib.request.Request(
        INTAKE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Intake-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        hints = {
            400: "the webhook rejected the payload",
            403: "check PARTNER_INTAKE_TOKEN in .env, then run make n8n-setup",
            404: "the intake workflow is not published: run make n8n-deploy",
        }
        hint = hints.get(error.code, "see the executions list in n8n")
        detail = error.read().decode("utf-8", "replace")
        raise SystemExit(f"Intake answered {error.code} ({hint}): {detail}") from None
    except urllib.error.URLError as error:
        raise SystemExit(
            f"n8n is not reachable at {N8N_URL} ({error.reason}): run make up"
        ) from None


def intake_token() -> str:
    token = os.environ.get("PARTNER_INTAKE_TOKEN", "")
    if not token or token.startswith("replace-with"):
        raise SystemExit("Set PARTNER_INTAKE_TOKEN in .env first (see .env.example).")
    return token


def partner_send(channel: str, seed: int | None) -> None:
    token = intake_token()
    example = EXAMPLES[channel]
    payload = build_intake_payload(
        channel,
        message_id(channel, random.Random(seed)),
        example["raw_text"],
        example["form_fields"],
        None,
    )
    answer = send_application(payload, token)
    if answer["duplicate"]:
        print(f"{channel} {payload['external_id']}: already in the inbox, skipped.")
    else:
        print(
            f"{channel} {payload['external_id']}: saved to the inbox as #{answer['inbox_id']}."
        )


def free_nickname(base: str, taken_keys: set[str]) -> str:
    """base, else base2, base3, ...: the first one whose lowercase key is not taken.

    A creator with a taken nickname would merge with that partner, so every
    run of the demo needs a creator of its own.
    """
    nickname, number = base, 1
    while nickname.lower() in taken_keys:
        number += 1
        nickname = f"{base}{number}"
    return nickname


def plural(count: int, noun: str) -> str:
    """'1 check', '3 checks'."""
    return f"{count} {noun}{'' if count == 1 else 's'}"


def report(command: str, results: list[tuple[str, str | None]]) -> None:
    """Print a PASS or FAIL line per check, then the verdict; exit 1 on a failure."""
    for check, problem in results:
        print(
            f"{'FAIL' if problem else 'PASS'}  {check}"
            + (f": {problem}" if problem else "")
        )
    failed = sum(1 for _, problem in results if problem)
    if failed:
        print(f"{command}: FAIL ({failed} of {plural(len(results), 'check')} failed)")
        raise SystemExit(1)
    print(f"{command}: PASS ({plural(len(results), 'check')})")


def multichannel_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of partner-multichannel: what it checks and the problem, or None.

    rows: {"inbox": [{"id", "channel", "status", "partner_id"}, ...],
           "partners": [{"id", "nickname", "applications_count", "channels",
                         "category", "manager"}, ...],
           "actions": {"sheet_upserted": 3, ...}}  (journal actions of the inbox rows)
    """
    inbox, partners, actions = rows["inbox"], rows["partners"], rows["actions"]
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    waiting = [
        f"#{row['id']} {row['status']}" for row in inbox if row["status"] != "processed"
    ]
    check(
        "three applications processed",
        len(inbox) == 3 and not waiting,
        f"{len(inbox)} applications, not processed: {', '.join(waiting) or 'none'}",
    )
    partner_ids = sorted({str(row["partner_id"]) for row in inbox})
    partner = partners[0] if len(partners) == 1 else None
    check(
        "one partner for all three",
        partner is not None and partner_ids == [str(partner["id"])],
        f"partner ids: {', '.join(partner_ids)}",
    )
    if partner is None:
        results.append(("the partner's fields", "no single partner to check"))
    else:
        count, channels = partner["applications_count"], partner["channels"]
        check("applications_count = 3", count == 3, f"applications_count = {count}")
        check(
            "channels: form, discord, email",
            sorted(channels) == sorted(MULTICHANNEL_CHANNELS),
            f"channels: {', '.join(channels)}",
        )
        check(
            "category hot",
            partner["category"] == "hot",
            f"category {partner['category']}",
        )
        manager = partner["manager"]
        check(
            f"manager: {manager}" if manager else "manager", bool(manager), "no manager"
        )
    for action, expected in (
        ("notified_hot", 1),
        ("notified_repeat", 2),
        ("sheet_upserted", 3),
    ):
        logged = actions.get(action, 0)
        check(f"{action} x{expected}", logged == expected, f"{action} x{logged}")
    return results


def check_multichannel(rows: dict) -> list[str]:
    """The problems of a partner-multichannel run; an empty list means success."""
    return [problem for _, problem in multichannel_results(rows) if problem]


def multichannel_rows(conn, inbox_ids: list[int]) -> dict:
    """What partner-multichannel checks, read from the database."""
    inbox = conn.execute(
        "SELECT id, channel, status, partner_id FROM partner_inbox "
        "WHERE id = ANY(%s) ORDER BY id",
        (inbox_ids,),
    ).fetchall()
    partner_ids = sorted({row["partner_id"] for row in inbox if row["partner_id"]})
    partners = conn.execute(
        "SELECT id, nickname, applications_count, channels, category, manager "
        "FROM partners WHERE id = ANY(%s) ORDER BY id",
        (partner_ids,),
    ).fetchall()
    actions = conn.execute(
        "SELECT action, count(*) AS n FROM automation_log "
        "WHERE entity_type = 'partner_inbox' AND entity_id = ANY(%s) GROUP BY action",
        ([str(inbox_id) for inbox_id in inbox_ids],),
    ).fetchall()
    return {
        "inbox": inbox,
        "partners": partners,
        "actions": {row["action"]: row["n"] for row in actions},
    }


def wait_until_processed(
    conn, inbox_ids: list[int], timeout_s: float = PROCESS_TIMEOUT_S
) -> float:
    """Poll the inbox until every row is processed or the time is up; seconds waited."""
    started = time.monotonic()
    while time.monotonic() - started < timeout_s:
        done = conn.execute(
            "SELECT count(*) AS n FROM partner_inbox WHERE id = ANY(%s) AND status = 'processed'",
            (inbox_ids,),
        ).fetchone()["n"]
        if done == len(inbox_ids):
            break
        time.sleep(POLL_S)
    return time.monotonic() - started


def partner_multichannel() -> None:
    token = intake_token()
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        taken = {
            row["nickname_key"]
            for row in conn.execute(
                "SELECT nickname_key FROM partners WHERE nickname_key LIKE %s",
                (MULTICHANNEL_NICKNAME.lower() + "%",),
            )
        }
        nickname = free_nickname(MULTICHANNEL_NICKNAME, taken)
        creator = build_creator(
            nickname=nickname,
            handle=nickname,
            platform="youtube",
            audience_size=120_000,
            audience_language="ru",
            audience_country="MD",
            offer="sponsored integration",  # a key of OFFERS in simulator/applications.py
            message_language="ru",
        )
        print(
            f"{nickname} ({PLATFORM_NAMES[creator.platform]}, "
            f"{creator.audience_size:,} subscribers, {creator.audience_language}, "
            f"{creator.audience_country}) writes through "
            f"{', '.join(MULTICHANNEL_CHANNELS)}, {SEND_PAUSE_S} s apart."
        )
        rng = random.Random(MULTICHANNEL_SEED)
        inbox_ids = []
        for seq, channel in enumerate(MULTICHANNEL_CHANNELS, start=1):
            if seq > 1:
                time.sleep(SEND_PAUSE_S)
            application = render_application(
                rng,
                creator,
                channel,
                datetime.now(timezone.utc),
                seq,
                include_link=True,
            )
            answer = send_application(application.to_payload(), token)
            inbox_ids.append(answer["inbox_id"])
            print(
                f"  {channel:<8}{application.external_id}: inbox #{answer['inbox_id']}"
            )
        print(f"Waiting for processing (up to {PROCESS_TIMEOUT_S} s)...")
        waited = wait_until_processed(conn, inbox_ids)
        print(f"  {waited:.0f} s")
        results = multichannel_results(multichannel_rows(conn, inbox_ids))
    report("partner-multichannel", results)


def stream_plan(count: int) -> list[tuple[str, str, str]]:
    """Each application of partner-stream as (kind, channel, language), in order.

    hot          the first one and the next to last: a hot creator, through the form;
    no_audience  the second: the form without the audience size (flag clarify);
    new          the rest: discord, email and form in turn; the language shifts
                 every round, so each channel gets each language;
    repeat       the last: the first new creator (index STREAM_REPEATED)
                 writes again through the next channel.
    Hot creators use the form: there the rules get the audience language and
    country as fields. From free text the rules read only the link and the
    numbers, so a hot creator writing through Discord or email scores 40: warm.
    """
    if count < STREAM_MIN_COUNT:
        raise ValueError(
            f"partner-stream needs at least {STREAM_MIN_COUNT} applications"
        )
    kinds = ["hot", "no_audience"] + ["new"] * (count - 4) + ["hot", "repeat"]
    plan: list[tuple[str, str, str]] = []
    turn = 0
    for index, kind in enumerate(kinds):
        if kind == "repeat":
            _, first_channel, language = plan[STREAM_REPEATED]
            next_index = STREAM_CHANNELS.index(first_channel) + 1
            channel = STREAM_CHANNELS[next_index % len(STREAM_CHANNELS)]
        elif kind == "new":
            channel = STREAM_CHANNELS[turn % len(STREAM_CHANNELS)]
            shift = turn // len(STREAM_CHANNELS)
            language = STREAM_LANGUAGES[(turn + shift) % len(STREAM_LANGUAGES)]
            turn += 1
        else:
            channel = "form"
            language = STREAM_LANGUAGES[index % len(STREAM_LANGUAGES)]
        plan.append((kind, channel, language))
    return plan


def new_creator(
    rng: random.Random,
    taken: set[str],
    message_language: str | None,
    hot: bool | None,
) -> CreatorProfile:
    """A made-up creator whose nickname nobody has: draw again while it is taken.

    taken holds lowercase nicknames: partners.nickname_key and the creators of
    this run. A taken nickname would merge the application with that partner.
    The new nickname is added to taken. message_language None: a random one;
    hot None: hot or not, as it happens.
    """
    creator = make_creator(rng, message_language=message_language, hot=hot)
    while creator.nickname.lower() in taken:
        creator = make_creator(rng, message_language=message_language, hot=hot)
    taken.add(creator.nickname.lower())
    return creator


def stream_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of partner-stream: what it checks and the problem, or None.

    rows: {"inbox": [{"id", "channel", "status", "partner_id"}, ...],
           "partners": [{"id", "nickname", "channels", "applications_count",
                         "category", "flag", "manager", "notified_at"}, ...],
           "repeat": [inbox id of the first application, inbox id of the repeat],
           "no_audience": inbox id of the application without the audience}
    """
    inbox, partners = rows["inbox"], rows["partners"]
    by_id = {partner["id"]: partner for partner in partners}
    partner_of = {row["id"]: by_id.get(row["partner_id"]) for row in inbox}
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    waiting = [
        f"#{row['id']} {row['status']}" for row in inbox if row["status"] != "processed"
    ]
    check(
        f"{plural(len(inbox), 'application')} processed",
        not waiting,
        f"not processed: {', '.join(waiting)}",
    )

    first, again = (partner_of.get(inbox_id) for inbox_id in rows["repeat"])
    if first is None or again is None:
        merged, problem = False, "an application has no partner"
    elif first is not again:
        merged, problem = False, f"two partners: #{first['id']} and #{again['id']}"
    else:
        merged = first["applications_count"] == 2
        problem = f"applications_count = {first['applications_count']}"
    check(
        f"the repeat merged: {first['nickname']} ({', '.join(first['channels'])})"
        if merged and first
        else "the repeat merged",
        merged,
        problem,
    )

    no_manager = [partner["nickname"] for partner in partners if not partner["manager"]]
    check(
        "every partner has a manager",
        not no_manager,
        f"no manager: {', '.join(no_manager)}",
    )

    hot = [partner for partner in partners if partner["category"] == "hot"]
    not_told = [
        partner["nickname"] for partner in hot if partner["notified_at"] is None
    ]
    check(
        "hot partners notified at once"
        + (f": {', '.join(partner['nickname'] for partner in hot)}" if hot else ""),
        len(hot) >= 2 and not not_told,
        f"not notified: {', '.join(not_told)}"
        if not_told
        else f"{plural(len(hot), 'hot partner')}, expected at least 2",
    )

    later = [partner for partner in partners if partner["category"] in ("warm", "cold")]
    told = [partner["nickname"] for partner in later if partner["notified_at"]]
    check(
        f"warm and cold wait for the digest: {plural(len(later), 'partner')}",
        not told,
        f"already notified: {', '.join(told)}",
    )

    partner = partner_of.get(rows["no_audience"])
    check(
        f"no audience: flag clarify ({partner['nickname']})"
        if partner
        else "no audience: flag clarify",
        partner is not None and partner["flag"] == "clarify",
        f"flag {partner['flag'] or 'empty'}"
        if partner
        else "the application has no partner",
    )
    return results


def check_stream(rows: dict) -> list[str]:
    """The problems of a partner-stream run; an empty list means success."""
    return [problem for _, problem in stream_results(rows) if problem]


def stream_rows(conn, plan: list[tuple[str, str, str]], inbox_ids: list[int]) -> dict:
    """What partner-stream checks, read from the database."""
    inbox = conn.execute(
        "SELECT id, channel, status, partner_id FROM partner_inbox "
        "WHERE id = ANY(%s) ORDER BY id",
        (inbox_ids,),
    ).fetchall()
    partner_ids = sorted({row["partner_id"] for row in inbox if row["partner_id"]})
    partners = conn.execute(
        "SELECT id, nickname, channels, applications_count, score, category, flag, "
        "manager, notified_at FROM partners WHERE id = ANY(%s) ORDER BY id",
        (partner_ids,),
    ).fetchall()
    kinds = [kind for kind, _, _ in plan]
    return {
        "inbox": inbox,
        "partners": partners,
        "repeat": [inbox_ids[STREAM_REPEATED], inbox_ids[kinds.index("repeat")]],
        "no_audience": inbox_ids[kinds.index("no_audience")],
    }


def stream_table(partners: list[dict]) -> list[str]:
    """The partners of a partner-stream run, one line each."""
    lines = [
        f"{'Nickname':<20} {'Channels':<16} {'Score':>5}  {'Category':<8}  "
        f"{'Manager':<15} Flag"
    ]
    for partner in partners:
        score = "—" if partner["score"] is None else partner["score"]
        lines.append(
            f"{partner['nickname']:<20} {', '.join(partner['channels']):<16} "
            f"{score:>5}  {partner['category'] or '—':<8}  "
            f"{partner['manager'] or '—':<15} {partner['flag'] or ''}"
        )
    return lines


def partner_stream(count: int, interval: float) -> None:
    token = intake_token()
    plan = stream_plan(count)
    rng = random.Random(time.time_ns())  # new creators on every run
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        taken = {
            row["nickname_key"]
            for row in conn.execute(
                "SELECT nickname_key FROM partners WHERE nickname_key IS NOT NULL"
            )
        }
        creators: list[CreatorProfile] = []
        for kind, _, language in plan:
            if kind == "repeat":
                creators.append(creators[STREAM_REPEATED])
            else:
                creators.append(new_creator(rng, taken, language, hot=kind == "hot"))
        print(f"partner-stream: {count} applications, {interval:g} s apart.")
        inbox_ids = []
        for seq, ((kind, channel, _), creator) in enumerate(
            zip(plan, creators), start=1
        ):
            if seq > 1:
                time.sleep(interval)
            application = render_application(
                rng,
                creator,
                channel,
                datetime.now(timezone.utc),
                seq,
                include_audience=kind != "no_audience",
            )
            answer = send_application(application.to_payload(), token)
            inbox_ids.append(answer["inbox_id"])
            print(
                f"  {seq:>2}  {channel:<8}{creator.message_language}  "
                f"{creator.nickname:<20}{STREAM_LABELS[kind]:<14}"
                f"inbox #{answer['inbox_id']}"
            )
        timeout_s = count * 10 + 60
        print(f"Waiting for processing (up to {timeout_s} s)...")
        waited = wait_until_processed(conn, inbox_ids, timeout_s)
        print(f"  {waited:.0f} s")
        rows = stream_rows(conn, plan, inbox_ids)
    print("\n".join(stream_table(rows["partners"])))
    report("partner-stream", stream_results(rows))


def run_workflow(workflow_id: str) -> None:
    """Run a workflow now with the n8n CLI and wait until it ends."""
    result = subprocess.run(
        [*N8N_EXECUTE, f"--id={workflow_id}", "--rawOutput"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # The output holds the whole run, Telegram answers included; show only
        # the error, which comes last.
        lines = [line for line in (result.stdout + result.stderr).splitlines() if line]
        raise SystemExit(
            f"n8n execute --id={workflow_id} failed: "
            f"{lines[-1] if lines else 'no output'}\n"
            f"See {N8N_URL}/workflow/{workflow_id}/executions"
        )


def digest_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of partner-digest-now: what it checks and the problem, or None.

    rows: {"waiting": [{"partner_id", "manager"}, ...]  (partner_digest() before the run),
           "notified": [ids of the waiting partners that have notified_at now],
           "log": [{"entity_id", "result"}, ...]}  (digest_sent rows of the run)
    """
    waiting, log = rows["waiting"], rows["log"]
    if not waiting:
        skipped = any(row["result"] == "skipped" for row in log)
        return [
            (
                "nothing waited: digest_sent skipped",
                None if skipped else "no digest_sent row with the result skipped",
            )
        ]
    notified = set(rows["notified"])
    missing = [
        str(row["partner_id"]) for row in waiting if row["partner_id"] not in notified
    ]
    managers = sorted({row["manager"] or "" for row in waiting})
    sent = {row["entity_id"] or "" for row in log if row["result"] == "ok"}
    unsent = [manager for manager in managers if manager not in sent]
    names = ", ".join(manager or "no manager" for manager in managers)
    return [
        (
            f"{plural(len(waiting), 'waiting application')} marked as notified",
            f"not marked: {', '.join(missing)}" if missing else None,
        ),
        (
            f"digest_sent for {names}",
            f"no digest_sent for {', '.join(manager or 'no manager' for manager in unsent)}"
            if unsent
            else None,
        ),
    ]


def check_digest(rows: dict) -> list[str]:
    """The problems of a partner-digest-now run; an empty list means success."""
    return [problem for _, problem in digest_results(rows) if problem]


def partner_digest_now() -> None:
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        waiting = conn.execute(
            "SELECT partner_id, manager FROM partner_digest()"
        ).fetchall()
        started = conn.execute("SELECT now() AS moment").fetchone()["moment"]
        per_manager: dict[str, int] = {}
        for row in waiting:
            name = row["manager"] or "no manager"
            per_manager[name] = per_manager.get(name, 0) + 1
        managers = ", ".join(f"{name} {n}" for name, n in sorted(per_manager.items()))
        print(
            f"Waiting for the digest: {plural(len(waiting), 'warm or cold application')}"
            + (f" ({managers})." if managers else ".")
        )
        print('Running "Partners · Morning digest" now (n8n execute)...')
        run_workflow(DIGEST_WORKFLOW_ID)
        notified = conn.execute(
            "SELECT id FROM partners WHERE id = ANY(%s) AND notified_at IS NOT NULL",
            ([row["partner_id"] for row in waiting],),
        ).fetchall()
        log = conn.execute(
            "SELECT entity_id, result FROM automation_log "
            "WHERE workflow = 'partners-digest' AND action = 'digest_sent' "
            "AND logged_at >= %s ORDER BY id",
            (started,),
        ).fetchall()
    rows = {"waiting": waiting, "notified": [row["id"] for row in notified], "log": log}
    report("partner-digest-now", digest_results(rows))


@contextmanager
def broken_setting(conn, key: str, value: str) -> Iterator[None]:
    """app_settings[key] holds value inside the with block, then the old value again.

    The old value comes back whatever ends the block: its end, an error or
    Ctrl+C. conn needs dict rows and autocommit, so that n8n sees each change.
    """
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = %s", (key,)
    ).fetchone()
    if row is None or not row["value"]:
        raise SystemExit(f"app_settings has no {key}: run make n8n-setup first.")
    if row["value"] == value:
        raise SystemExit(
            f'{key} still holds the outage value "{value}": an earlier run was stopped '
            "before it put the real value back. Run make n8n-setup, which writes it from .env."
        )
    conn.execute(SET_SETTING, (value, key))
    try:
        yield
    finally:
        conn.execute(SET_SETTING, (row["value"], key))


def db_now(conn) -> datetime:
    """The database clock: the timeline compares it with journal times."""
    return conn.execute("SELECT now() AS moment").fetchone()["moment"]


def wait_for_alert(
    conn, inbox_id: int, timeout_s: float = OUTAGE_FAIL_TIMEOUT_S
) -> dict:
    """Poll the application until an attempt failed and the admin was alerted.

    Stops early if it was processed instead. Returns its last row.
    """
    started = time.monotonic()
    while True:
        row = conn.execute(
            "SELECT status, attempts, error, alerted_at FROM partner_inbox WHERE id = %s",
            (inbox_id,),
        ).fetchone()
        alerted = row["status"] == "failed" and row["error"] and row["alerted_at"]
        if (
            alerted
            or row["status"] == "processed"
            or time.monotonic() - started > timeout_s
        ):
            return row
        time.sleep(POLL_S)


def outage_results(rows: dict) -> list[tuple[str, str | None]]:
    """Each check of partner-outage: what it checks and the problem, or None.

    rows: {"inbox": {"id", "status", "attempts", "partner_id"},
           "partner": {"id", "nickname", "applications_count"} or None,
           "actions": {"alerted": 1, "notified_hot": 1, ...}}  (journal actions of the application)
    """
    inbox, partner, actions = rows["inbox"], rows["partner"], rows["actions"]
    results: list[tuple[str, str | None]] = []

    def check(name: str, ok: bool, problem: str) -> None:
        results.append((name, None if ok else problem))

    status, attempts = inbox["status"], inbox["attempts"]
    retried = status == "processed" and attempts >= 2
    check(
        f"processed on attempt {attempts}" if retried else "processed after a retry",
        retried,
        f"status {status} after {plural(attempts, 'attempt')}",
    )
    count = partner["applications_count"] if partner else None
    check(
        f"applications_count = 1 ({partner['nickname']})"
        if partner
        else "applications_count = 1",
        count == 1,
        f"applications_count = {count}"
        if partner
        else "the application has no partner",
    )
    for action in ("alerted", "notified_hot"):
        logged = actions.get(action, 0)
        check(f"{action} x1", logged == 1, f"{action} x{logged}")
    upserted = actions.get("sheet_upserted", 0)
    check(
        f"sheet_upserted x{upserted}" if upserted else "sheet_upserted",
        upserted >= 1,
        "sheet_upserted x0",
    )
    return results


def check_outage(rows: dict) -> list[str]:
    """The problems of a partner-outage run; an empty list means success."""
    return [problem for _, problem in outage_results(rows) if problem]


def outage_rows(conn, inbox_id: int) -> dict:
    """What partner-outage checks, and the journal of the application, from the database."""
    inbox = conn.execute(
        "SELECT id, status, attempts, partner_id FROM partner_inbox WHERE id = %s",
        (inbox_id,),
    ).fetchone()
    partner = conn.execute(
        "SELECT id, nickname, applications_count FROM partners WHERE id = %s",
        (inbox["partner_id"],),
    ).fetchone()
    log = conn.execute(
        "SELECT logged_at, workflow, action, error FROM automation_log "
        "WHERE entity_type = 'partner_inbox' AND entity_id = %s ORDER BY id",
        (str(inbox_id),),
    ).fetchall()
    actions: dict[str, int] = {}
    for row in log:
        actions[row["action"]] = actions.get(row["action"], 0) + 1
    return {"inbox": inbox, "partner": partner, "actions": actions, "log": log}


def outage_timeline(events: list[tuple[datetime, str, str]]) -> list[str]:
    """(moment, who, what) as lines in time order: studio time and seconds from the first."""
    events = sorted(events, key=lambda event: event[0])
    return [
        f"  {moment.astimezone(STUDIO_TIME):%H:%M:%S}  "
        f"{(moment - events[0][0]).total_seconds():+5.0f} s  {who:<24}{what}"
        for moment, who, what in events
    ]


def partner_outage(service: str) -> None:
    token = intake_token()
    key, value, answer_text = OUTAGES[service]
    rng = random.Random(OUTAGE_SEED)
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        taken = {
            row["nickname_key"]
            for row in conn.execute(
                "SELECT nickname_key FROM partners WHERE nickname_key IS NOT NULL"
            )
        }
        creator = new_creator(rng, taken, None, hot=True)
        events: list[tuple[datetime, str, str]] = []
        with broken_setting(conn, key, value):
            events.append((db_now(conn), "demo", f'{key} = "{value}"'))
            print(f'partner-outage: {key} = "{value}" for now, so {answer_text}.')
            print(
                f"{creator.nickname} ({PLATFORM_NAMES[creator.platform]}, "
                f"{creator.audience_size:,} subscribers, {creator.audience_language}, "
                f"{creator.audience_country}) sends a hot application through the form."
            )
            application = render_application(
                rng, creator, "form", datetime.now(timezone.utc), 1
            )
            inbox_id = send_application(application.to_payload(), token)["inbox_id"]
            print(f"  form    {application.external_id}: inbox #{inbox_id}")
            print(
                f"Waiting for the first attempt to fail (up to {OUTAGE_FAIL_TIMEOUT_S} s)..."
            )
            row = wait_for_alert(conn, inbox_id)
            if row["status"] == "failed" and row["alerted_at"]:
                print(
                    f"  attempt {row['attempts']} failed after 3 tries: {row['error']}; "
                    "admin alerted"
                )
            else:
                print(
                    f"  no failed attempt with an admin alert: the application is {row['status']}"
                )
        events.append((db_now(conn), "demo", f"{key} restored"))
        print(
            f"{key} restored. Waiting for the retry (up to {OUTAGE_RETRY_TIMEOUT_S} s)..."
        )
        waited = wait_until_processed(conn, [inbox_id], OUTAGE_RETRY_TIMEOUT_S)
        print(f"  {waited:.0f} s")
        rows = outage_rows(conn, inbox_id)
    events += [
        (
            entry["logged_at"],
            entry["workflow"],
            entry["action"] + (f": {entry['error']}" if entry["error"] else ""),
        )
        for entry in rows["log"]
    ]
    print("Timeline (studio time):")
    print("\n".join(outage_timeline(events)))
    report("partner-outage", outage_results(rows))


def ai_check_plan(count: int) -> list[tuple[str, str, str]]:
    """Each application of partner-ai-check as (kind, channel, language), in order.

    Channels and languages take turns, so with two channels and three languages
    all six pairs come up within six applications.
    kind: no_link for the 2nd of every five, no_audience for the 4th, else full.
    """
    if count < AI_CHECK_MIN_COUNT:
        raise ValueError(
            f"partner-ai-check needs at least {AI_CHECK_MIN_COUNT} applications"
        )
    kinds = {1: "no_link", 3: "no_audience"}
    return [
        (
            kinds.get(index % 5, "full"),
            AI_CHECK_CHANNELS[index % len(AI_CHECK_CHANNELS)],
            AI_CHECK_LANGUAGES[index % len(AI_CHECK_LANGUAGES)],
        )
        for index in range(count)
    ]


def same_answer(field: str, expected, actual) -> bool:
    """Whether the partner's field is what the application states.

    An audience size is right within 1%; nothing stated means nothing found.
    """
    if field == "audience_size" and expected is not None and actual is not None:
        return abs(actual - expected) <= expected * AI_CHECK_SIZE_TOLERANCE
    return expected == actual


def score_ai_check(pairs: list[tuple[dict, dict | None]]) -> dict:
    """Compare what each application states with the partner it made.

    pairs: one (expected, actual) per application. expected has the nickname and
    the AI_CHECK_FIELDS as the application states them, None for what it leaves
    out; actual has the partner's fields, or is None: no partner was made.

    Returns {"fields": {field: (right, of)}, "matched", "total", "percent",
             "mismatches": [text], "results": [(check, problem or None)]}.
    channel_url and platform must be right in every application, the other
    fields in at least 80% of them.
    """
    applications = len(pairs)
    right = dict.fromkeys(AI_CHECK_FIELDS, 0)
    mismatches = []
    for expected, actual in pairs:
        if actual is None:
            mismatches.append(f"{expected['nickname']}: no partner was made")
            continue
        for field in AI_CHECK_FIELDS:
            if same_answer(field, expected[field], actual.get(field)):
                right[field] += 1
            else:
                mismatches.append(
                    f"{expected['nickname']} {field}: expected "
                    f"{show_value(expected[field])}, got {show_value(actual.get(field))}"
                )
    results: list[tuple[str, str | None]] = []
    if not applications:
        results.append(("applications", "none to check"))
    for field in AI_CHECK_FIELDS if applications else ():
        exact = field in AI_CHECK_EXACT
        passed = (
            right[field] == applications
            if exact
            else right[field] >= AI_CHECK_MIN_SHARE * applications
        )
        problem = (
            "must be right in every application"
            if exact
            else f"below {AI_CHECK_MIN_SHARE:.0%}"
        )
        results.append(
            (f"{field}: {right[field]} of {applications}", None if passed else problem)
        )
    matched = sum(right.values())
    total = len(AI_CHECK_FIELDS) * applications
    return {
        "fields": {field: (right[field], applications) for field in AI_CHECK_FIELDS},
        "matched": matched,
        "total": total,
        "percent": 100 * matched / total if total else 0.0,
        "mismatches": mismatches,
        "results": results,
    }


def show_value(value) -> str:
    return "nothing" if value is None else str(value)


def ai_check_table(score: dict) -> list[str]:
    """The field table of partner-ai-check: right answers of the applications."""
    lines = [f"{'Field':<20}{'Right':>9}"]
    for field, (right, applications) in score["fields"].items():
        share = f"{right} of {applications}"
        lines.append(f"{field:<20}{share:>9}")
    share = f"{score['matched']} of {score['total']}"
    lines.append(f"{'Total':<20}{share:>9}  ({score['percent']:.0f}%)")
    return lines


def ai_journal_lines(entries: list[dict], applications: int) -> list[str]:
    """What the journal says about the AI step: counts, then why each one failed.

    entries: [{"entity_id", "action", "error"}, ...], the ai_extracted and
    ai_failed rows of the applications, oldest first.
    """
    failed = [entry for entry in entries if entry["action"] == "ai_failed"]
    extracted = len(entries) - len(failed)
    lines = [f"Journal: ai_extracted x{extracted}, ai_failed x{len(failed)}"]
    lines += [f"  inbox #{entry['entity_id']}: {entry['error']}" for entry in failed]
    if len(entries) < applications:
        lines.append(
            f"  {applications - len(entries)} without an AI row: "
            "the AI step did not run for them"
        )
    return lines


def require_ai_enabled(conn) -> None:
    """Stop with a hint when the AI is off: without it the check has nothing to test."""
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'ai_enabled'"
    ).fetchone()
    if row is None or row["value"] != "true":
        raise SystemExit(
            "The AI is off (app_settings.ai_enabled is not true). Put ANTHROPIC_API_KEY "
            "in .env, then run make n8n-setup and make n8n-deploy."
        )


def ai_check_pairs(
    conn, applications: list[Application], inbox_ids: list[int]
) -> list[tuple[dict, dict | None]]:
    """For each application: what it states, and the fields of its partner.

    Links are compared as normalize_channel_url() writes them, so that
    "https://www.youtube.com/@IronWolf" and "youtube.com/@ironwolf" are one.
    """
    pairs = []
    for application, inbox_id in zip(applications, inbox_ids):
        expected = application.stated_fields()
        expected["channel_url"] = conn.execute(
            "SELECT normalize_channel_url(%s) AS url", (expected["channel_url"],)
        ).fetchone()["url"]
        actual = conn.execute(
            "SELECT p.platform, normalize_channel_url(p.channel_url) AS channel_url, "
            "p.audience_size, p.audience_language, p.audience_country "
            "FROM partner_inbox AS i JOIN partners AS p ON p.id = i.partner_id "
            "WHERE i.id = %s",
            (inbox_id,),
        ).fetchone()
        pairs.append((expected, actual))
    return pairs


def partner_ai_check(count: int) -> None:
    token = intake_token()
    seed = time.time_ns()  # new creators and texts on every run
    rng = random.Random(seed)
    plan = ai_check_plan(count)
    with connect() as conn:
        conn.autocommit = True
        conn.row_factory = dict_row
        require_ai_enabled(conn)
        taken = {
            row["nickname_key"]
            for row in conn.execute(
                "SELECT nickname_key FROM partners WHERE nickname_key IS NOT NULL"
            )
        }
        print(
            f"partner-ai-check: {count} applications through "
            f"{' and '.join(AI_CHECK_CHANNELS)}, {AI_CHECK_INTERVAL_S} s apart "
            f"(seed {seed})."
        )
        applications: list[Application] = []
        inbox_ids: list[int] = []
        for seq, (kind, channel, language) in enumerate(plan, start=1):
            if seq > 1:
                time.sleep(AI_CHECK_INTERVAL_S)
            creator = new_creator(rng, taken, language, hot=None)
            application = render_application(
                rng,
                creator,
                channel,
                datetime.now(timezone.utc),
                seq,
                include_link=kind != "no_link",
                include_audience=kind != "no_audience",
            )
            answer = send_application(application.to_payload(), token)
            applications.append(application)
            inbox_ids.append(answer["inbox_id"])
            print(
                f"  {seq:>2}  {channel:<8}{language}  {creator.nickname:<20}"
                f"{AI_CHECK_LABELS[kind]:<12}inbox #{answer['inbox_id']}"
            )
        timeout_s = count * 15 + 60
        print(f"Waiting for processing (up to {timeout_s} s)...")
        waited = wait_until_processed(conn, inbox_ids, timeout_s)
        print(f"  {waited:.0f} s")
        pairs = ai_check_pairs(conn, applications, inbox_ids)
        entries = conn.execute(
            "SELECT entity_id, action, error FROM automation_log "
            "WHERE workflow = 'partners-process' AND entity_type = 'partner_inbox' "
            "AND action IN ('ai_extracted', 'ai_failed') AND entity_id = ANY(%s) "
            "ORDER BY id",
            ([str(inbox_id) for inbox_id in inbox_ids],),
        ).fetchall()
    score = score_ai_check(pairs)
    print("\n".join(ai_journal_lines(entries, count)))
    print("\n".join(ai_check_table(score)))
    if score["mismatches"]:
        print("Mismatches:")
        print("\n".join(f"  {mismatch}" for mismatch in score["mismatches"]))
    report("partner-ai-check", score["results"])


def main(argv: list[str] | None = None) -> None:
    # players_demo imports this module, so it is imported here, not at the top.
    from simulator import players_demo

    parser = argparse.ArgumentParser(description="Demo commands")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser(
        "partner-send", help="send one partner application to n8n"
    )
    send.add_argument("--channel", choices=CHANNELS, required=True)
    send.add_argument(
        "--seed", type=int, help="the same seed gives the same message id: a duplicate"
    )
    commands.add_parser(
        "partner-multichannel",
        help="one hot creator writes through three channels; check the merge",
    )
    stream = commands.add_parser(
        "partner-stream",
        help="new creators write one after another; hot ones are announced at once",
    )
    stream.add_argument(
        "--count",
        type=int,
        default=STREAM_COUNT,
        help=f"applications to send, at least {STREAM_MIN_COUNT}",
    )
    stream.add_argument(
        "--interval",
        type=float,
        default=STREAM_INTERVAL_S,
        help="seconds between applications",
    )
    commands.add_parser(
        "partner-digest-now",
        help="send the morning digest now; check that the waiting applications are marked",
    )
    outage = commands.add_parser(
        "partner-outage",
        help="a hot application while a service is down: retries, one admin alert, nothing lost",
    )
    outage.add_argument(
        "--service",
        choices=OUTAGES,
        default="telegram",
        help="the service that is down while the application comes in",
    )
    ai_check = commands.add_parser(
        "partner-ai-check",
        help="free-text applications with known answers: how well Claude reads them",
    )
    ai_check.add_argument(
        "--count",
        type=int,
        default=AI_CHECK_COUNT,
        help=f"applications to send, at least {AI_CHECK_MIN_COUNT}",
    )
    commands.add_parser(
        "players-night-and-morning",
        help="the Night, the morning campaigns and the daily results now; check them",
    )
    commands.add_parser(
        "players-whale-leaving",
        help="a new whale stops playing: a task for the VIP manager, no push",
    )
    commands.add_parser(
        "players-vip-level-up",
        help="a new player reaches the top VIP level; the same payment again changes nothing",
    )
    args = parser.parse_args(argv)
    if args.command == "partner-stream" and args.count < STREAM_MIN_COUNT:
        parser.error(f"--count must be at least {STREAM_MIN_COUNT}")
    if args.command == "partner-ai-check" and args.count < AI_CHECK_MIN_COUNT:
        parser.error(f"--count must be at least {AI_CHECK_MIN_COUNT}")
    if args.command == "partner-send":
        partner_send(args.channel, args.seed)
    elif args.command == "partner-multichannel":
        partner_multichannel()
    elif args.command == "partner-stream":
        partner_stream(args.count, args.interval)
    elif args.command == "partner-outage":
        partner_outage(args.service)
    elif args.command == "partner-ai-check":
        partner_ai_check(args.count)
    elif args.command == "players-night-and-morning":
        players_demo.night_and_morning_command()
    elif args.command == "players-whale-leaving":
        players_demo.whale_leaving_command()
    elif args.command == "players-vip-level-up":
        players_demo.vip_level_up_command()
    else:
        partner_digest_now()


if __name__ == "__main__":
    main()
