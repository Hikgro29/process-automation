"""Demo commands: partner applications sent to the n8n intake webhook.

Usage: python -m simulator.demo partner-send --channel form|discord|email [--seed N]
"""

from __future__ import annotations

import argparse
import json
import os
import random
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

from simulator.applications import CHANNELS, build_intake_payload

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


def partner_send(channel: str, seed: int | None) -> None:
    token = os.environ.get("PARTNER_INTAKE_TOKEN", "")
    if not token or token.startswith("replace-with"):
        raise SystemExit("Set PARTNER_INTAKE_TOKEN in .env first (see .env.example).")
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
    args = parser.parse_args(argv)
    partner_send(args.channel, args.seed)


if __name__ == "__main__":
    main()
