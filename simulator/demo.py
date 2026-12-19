"""Demo commands: partner applications sent to the n8n intake webhook.

Usage:
    python -m simulator.demo partner-send --channel form|discord|email [--seed N]
    python -m simulator.demo partner-multichannel
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from psycopg.rows import dict_row

from simulator.applications import (
    CHANNELS,
    PLATFORM_NAMES,
    build_creator,
    build_intake_payload,
    render_application,
)
from simulator.db import connect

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


def wait_until_processed(conn, inbox_ids: list[int]) -> float:
    """Poll the inbox until every row is processed or the time is up; seconds waited."""
    started = time.monotonic()
    while time.monotonic() - started < PROCESS_TIMEOUT_S:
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
    for check, problem in results:
        print(
            f"{'FAIL' if problem else 'PASS'}  {check}"
            + (f": {problem}" if problem else "")
        )
    failed = sum(1 for _, problem in results if problem)
    if failed:
        print(f"partner-multichannel: FAIL ({failed} of {len(results)} checks failed)")
        raise SystemExit(1)
    print(f"partner-multichannel: PASS ({len(results)} checks)")


def main(argv: list[str] | None = None) -> None:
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
    args = parser.parse_args(argv)
    if args.command == "partner-send":
        partner_send(args.channel, args.seed)
    else:
        partner_multichannel()


if __name__ == "__main__":
    main()
