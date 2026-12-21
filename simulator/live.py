"""Live mode: the game goes on in real time, faster, until Ctrl+C.

Usage: python -m simulator.live [--speed 20]   (make live, make live SPEED=50)

The players who played in the last 7 days keep playing at their usual rate,
multiplied by the speed: at 20x a player who plays twice a day plays twice in
72 minutes. Payers pay as often per session as in their history and buy the
packs they bought before. Every row gets the real moment it is written. There
are no new installs and no catch-up of the days since the history ended.

Each payment is committed first and then reported to n8n:
POST {N8N_URL}/webhook/player-payment with {"payment_id": N} and the
X-Game-Token header. n8n answers with the result of the VIP level check. When
n8n is down the payment stays in the database, and the nightly payment check
catches it.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial

from dotenv import load_dotenv
from psycopg.rows import dict_row

from simulator import config as cfg
from simulator.cli import positive_int
from simulator.db import ROOT, connect
from simulator.model import money, net_amount, poisson, transaction_id, weighted_choice
from simulator.partner_history import STUDIO_TIME
from simulator.players_history import count_text, session_length

load_dotenv(ROOT / ".env")

UTC = timezone.utc
# n8n on this computer. N8N_URL points the live mode at another copy of the stack.
N8N_URL = os.environ.get("N8N_URL", "http://localhost:5678")
PAYMENT_WEBHOOK = f"{N8N_URL}/webhook/player-payment"
NOTIFY_TIMEOUT_S = 30  # n8n answers after the VIP level check
TICK_S = 1
# No catch-up: at most this much real time is played in one tick. A longer
# gap (the laptop slept, the terminal was paused, n8n answered slowly) is not
# played back as one burst of sessions and payments.
MAX_TICK_S = 10
RATE_DAYS = 28  # the usual rate: sessions per day over the last 4 weeks
NO_PLAYERS = (
    f"No player has played in the last {cfg.LIVE_RECENT_DAYS} days: "
    "run make backfill first."
)

# The players who played in the last recent_days days, with what their usual
# rates are made of. Only what happened by the moment counts. Days are 24
# hours, as in the SQL of the Players module.
POPULATION_SQL = """
SELECT p.id, p.nickname, p.language, p.country, p.platform, p.registered_at,
       count(*) FILTER (
           WHERE s.started_at > %(now)s - %(rate_days)s * interval '24 hours'
       ) AS recent_sessions,
       count(*) AS sessions,
       ARRAY(
           SELECT pay.pack FROM payments pay
           WHERE pay.player_id = p.id AND pay.status = 'success'
             AND pay.paid_at <= %(now)s
           ORDER BY pay.paid_at, pay.id
       ) AS packs
FROM players p
JOIN sessions s ON s.player_id = p.id AND s.started_at <= %(now)s
GROUP BY p.id
HAVING max(s.started_at) > %(now)s - %(recent_days)s * interval '24 hours'
ORDER BY p.id
"""
SESSION_SQL = """
INSERT INTO sessions (player_id, started_at, duration_s) VALUES (%s, %s, %s)
"""
PAYMENT_SQL = """
INSERT INTO payments (player_id, paid_at, pack, amount_gross, amount_net, store,
                      transaction_id, status, delivered_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING id
"""


@dataclass(frozen=True)
class LivePlayer:
    """A player of the live game and how often he usually plays and pays."""

    id: int
    nickname: str
    language: str
    country: str
    platform: str
    sessions_per_day: float
    pay_chance: float  # chance that a session brings a payment; 0 for non-payers
    packs: tuple[str, ...]  # the packs of his successful payments, one per payment


@dataclass
class LivePayment:
    pack: str
    amount_gross: Decimal
    amount_net: Decimal
    store: str
    transaction_id: str
    status: str
    paid_at: datetime
    delivered_at: datetime | None
    id: int | None = None  # given by the database


@dataclass
class LiveSession:
    player: LivePlayer
    started_at: datetime
    duration_s: int
    payment: LivePayment | None = None


def population(rows: list[dict], now: datetime) -> list[LivePlayer]:
    """The live players from rows of POPULATION_SQL, with their usual rates.

    Sessions per day: the sessions of the last 28 days over 28 days, or over
    the days since registration for a younger player (at least one day).
    Payment chance: successful payments per session over the whole history.
    """
    players = []
    for row in rows:
        age_days = (now - row["registered_at"]).total_seconds() / 86400
        days = min(RATE_DAYS, max(1.0, age_days))
        packs = tuple(row["packs"])
        players.append(
            LivePlayer(
                id=row["id"],
                nickname=row["nickname"],
                language=row["language"],
                country=row["country"],
                platform=row["platform"],
                sessions_per_day=row["recent_sessions"] / days,
                pay_chance=min(1.0, len(packs) / row["sessions"]),
                packs=packs,
            )
        )
    return players


def load_population(conn, now: datetime) -> list[LivePlayer]:
    """The players who played in the last LIVE_RECENT_DAYS days before now."""
    params = {"now": now, "rate_days": RATE_DAYS, "recent_days": cfg.LIVE_RECENT_DAYS}
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(POPULATION_SQL, params).fetchall()
    return population(rows, now)


def new_payment(
    rng: random.Random, player: LivePlayer, now: datetime, used_ids: set[str]
) -> LivePayment:
    """A payment for one of the player's packs at its store price."""
    pack = rng.choice(player.packs)
    gross = money(cfg.PACKS[pack])
    store = "app_store" if player.platform == "ios" else "google_play"
    status = weighted_choice(rng, cfg.PAYMENT_STATUSES)
    delivered_at = None
    if status != "failed":  # the store delivers the crystals within seconds
        delivered_at = now + timedelta(seconds=rng.randint(1, 5))
    return LivePayment(
        pack,
        gross,
        net_amount(gross),
        store,
        transaction_id(rng, store, used_ids),
        status,
        now,
        delivered_at,
    )


def tick(
    players: list[LivePlayer],
    now: datetime,
    elapsed_s: float,
    speed: int,
    rng: random.Random,
    used_ids: set[str],
) -> list[LiveSession]:
    """What the players do in elapsed_s seconds of real time at this speed.

    Each player plays a Poisson number of sessions: his sessions per day times
    the game time in days. Each session of a payer brings a payment with his
    payment chance. used_ids holds the transaction ids taken; new ones join it.
    """
    game_days = elapsed_s * speed / 86400
    sessions = []
    for player in players:
        for _ in range(poisson(rng, player.sessions_per_day * game_days)):
            session = LiveSession(player, now, session_length(rng))
            if player.packs and rng.random() < player.pay_chance:
                session.payment = new_payment(rng, player, now, used_ids)
            sessions.append(session)
    return sessions


def write_tick(conn, sessions: list[LiveSession]) -> None:
    """Write the sessions and payments of a tick in one transaction.

    The payments get their ids. Called with no transaction open, so the rows
    are committed when it returns, and n8n can read them.
    """
    with conn.transaction():
        for session in sessions:
            player_id = session.player.id
            conn.execute(
                SESSION_SQL, (player_id, session.started_at, session.duration_s)
            )
            payment = session.payment
            if payment is not None:
                payment.id = conn.execute(
                    PAYMENT_SQL,
                    (
                        player_id,
                        payment.paid_at,
                        payment.pack,
                        payment.amount_gross,
                        payment.amount_net,
                        payment.store,
                        payment.transaction_id,
                        payment.status,
                        payment.delivered_at,
                    ),
                ).fetchone()[0]


def notify_payment(url: str, token: str, payment_id: int) -> tuple[int, dict] | None:
    """Tell n8n about a payment: POST {"payment_id": N} with the X-Game-Token header.

    Returns n8n's status code and its JSON answer ({} when the answer is not a
    JSON object), or None when n8n cannot be reached.
    """
    request = urllib.request.Request(
        url,
        data=json.dumps({"payment_id": payment_id}).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Game-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=NOTIFY_TIMEOUT_S) as response:
            return response.status, json_object(response.read())
    except urllib.error.HTTPError as error:
        with error:  # an error answer holds the connection too
            try:
                body = error.read()
            except (OSError, http.client.HTTPException):  # cut off while reading
                body = b""
            return error.code, json_object(body)
    except (OSError, http.client.HTTPException):  # refused, timed out, cut off
        return None


def json_object(body: bytes) -> dict:
    """The JSON object of an answer; {} for anything else."""
    try:
        answer = json.loads(body)
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def line(moment: datetime, kind: str, who: str, what: str) -> str:
    """A line of the run: the studio time, then columns of fixed width."""
    return f"{moment.astimezone(STUDIO_TIME):%H:%M:%S}  {kind:<10}{who:<27}{what}"


def player_text(player: LivePlayer) -> str:
    return f"{player.nickname} ({player.language}, {player.country})"


def header_line(speed: int, players: list[LivePlayer]) -> str:
    payers = sum(1 for player in players if player.pay_chance > 0)
    return (
        f"live: {speed}x speed, {count_text(len(players), 'player', 'players')} "
        f"who played in the last {cfg.LIVE_RECENT_DAYS} days, "
        f"{payers:,} of them payers. Ctrl+C to stop."
    )


def session_line(session: LiveSession) -> str:
    minutes = max(1, round(session.duration_s / 60))
    who = player_text(session.player)
    return line(session.started_at, "session", who, f"{minutes} min")


def payment_line(session: LiveSession, answer: tuple[int, dict] | None) -> str:
    """The payment and what n8n answered; a status other than success is shown."""
    payment = session.payment
    status = "" if payment.status == "success" else f" {payment.status}"
    if answer is None:
        sent = "n8n unreachable (the nightly check will catch it)"
    else:
        sent = f"n8n {answer[0]}"
    what = f"{payment.pack} ${payment.amount_gross}{status} -> {sent}"
    return line(payment.paid_at, "payment", player_text(session.player), what)


def vip_line(moment: datetime, player: LivePlayer, answer: dict) -> str:
    levels = f"level {answer['old_level']} -> {answer['new_level']}"
    return line(moment, "vip", player.nickname, levels)


def summary_line(elapsed: timedelta, counts: dict) -> str:
    seconds = int(elapsed.total_seconds())
    took = f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"
    return (
        f"live: stopped after {took}: "
        f"{count_text(counts['sessions'], 'session', 'sessions')}, "
        f"{count_text(counts['payments'], 'payment', 'payments')}, "
        f"{count_text(counts['level_ups'], 'level-up', 'level-ups')}"
    )


def run(
    conn,
    speed: int,
    rng: random.Random,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    notify: Callable[[int], tuple[int, dict] | None],
    out: Callable[[str], None],
) -> dict:
    """Play live until Ctrl+C, then print the summary and return the counts.

    clock() gives the current moment, sleep(seconds) waits, notify(payment_id)
    reports a payment to n8n (see notify_payment), out(line) prints a line.
    """
    started = clock()
    # A read in its own short transaction, so that every tick below commits.
    with conn.transaction():
        players = load_population(conn, started)
        used_ids = {
            row[0] for row in conn.execute("SELECT transaction_id FROM payments")
        }
    if not players:
        raise SystemExit(NO_PLAYERS)
    out(header_line(speed, players))
    counts = {"sessions": 0, "payments": 0, "level_ups": 0}
    last = started
    try:
        while True:
            sleep(TICK_S)
            now = clock()
            elapsed_s = min((now - last).total_seconds(), MAX_TICK_S)
            last = now
            sessions = tick(players, now, elapsed_s, speed, rng, used_ids)
            write_tick(conn, sessions)
            counts["sessions"] += len(sessions)
            counts["payments"] += sum(1 for s in sessions if s.payment is not None)
            for session in sessions:
                out(session_line(session))
                if session.payment is None:
                    continue
                answer = notify(session.payment.id)
                out(payment_line(session, answer))
                if answer is not None and answer[1].get("changed") is True:
                    counts["level_ups"] += 1
                    out(vip_line(clock(), session.player, answer[1]))
    except KeyboardInterrupt:
        out("")  # Ctrl+C leaves "^C" in the terminal; the summary gets its own line
    out(summary_line(clock() - started, counts))
    return counts


def webhook_token() -> str:
    """The secret n8n expects in the X-Game-Token header: GAME_WEBHOOK_TOKEN."""
    token = os.environ.get("GAME_WEBHOOK_TOKEN", "")
    if not token or token.startswith("replace-with"):
        raise SystemExit("Set GAME_WEBHOOK_TOKEN in .env first (see .env.example).")
    return token


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="The game in real time, faster: sessions and payments until Ctrl+C"
    )
    parser.add_argument(
        "--speed",
        type=positive_int,
        default=cfg.LIVE_SPEED,
        help=f"times faster than the usual game, default {cfg.LIVE_SPEED}",
    )
    args = parser.parse_args(argv)
    token = webhook_token()
    with connect() as conn:
        run(
            conn,
            args.speed,
            random.Random(),
            clock=partial(datetime.now, UTC),
            sleep=time.sleep,
            notify=partial(notify_payment, PAYMENT_WEBHOOK, token),
            out=partial(print, flush=True),
        )


if __name__ == "__main__":
    main()
