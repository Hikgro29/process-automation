"""Live mode: who plays, what a tick writes, how n8n is told and what is printed."""

import io
import json
import random
import re
import urllib.error
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import psycopg
import pytest

from simulator import config as cfg
from simulator import live
from simulator.live import (
    LivePayment,
    LivePlayer,
    LiveSession,
    header_line,
    load_population,
    main,
    notify_payment,
    payment_line,
    population,
    run,
    session_line,
    summary_line,
    tick,
    vip_line,
)

NOW = datetime(2026, 12, 21, 8, 41, 7, tzinfo=timezone.utc)  # 10:41:07 studio time
WEBHOOK = "http://localhost:5678/webhook/player-payment"
IRON = LivePlayer(1, "IronWolf3", "ru", "MD", "android", 1.5, 0.0, ())
COPPER = LivePlayer(
    2, "CopperKnight12", "en", "US", "ios", 0.8, 0.1, ("crystals_medium",)
)


def paid(player: LivePlayer, status: str, at: datetime) -> LiveSession:
    """A session of the player with a crystals_medium payment."""
    delivered_at = None if status == "failed" else at + timedelta(seconds=2)
    payment = LivePayment(
        "crystals_medium",
        Decimal("9.99"),
        Decimal("8.49"),
        "app_store",
        "2000000123456789",
        status,
        at,
        delivered_at,
    )
    return LiveSession(player, at, 300, payment)


def test_lines_have_the_shapes_of_the_example():
    players = [IRON] * 2133 + [COPPER] * 311
    assert header_line(20, players) == (
        "live: 20x speed, 2,444 players who played in the last 7 days, "
        "311 of them payers. Ctrl+C to stop."
    )
    assert session_line(LiveSession(IRON, NOW, 14 * 60 + 10)) == (
        "10:41:07  session   IronWolf3 (ru, MD)         14 min"
    )
    later = NOW + timedelta(seconds=2)
    assert payment_line(paid(COPPER, "success", later), (200, {})) == (
        "10:41:09  payment   CopperKnight12 (en, US)    crystals_medium $9.99 -> n8n 200"
    )
    answer = {"changed": True, "old_level": 1, "new_level": 2}
    assert vip_line(NOW + timedelta(seconds=5), COPPER, answer) == (
        "10:41:12  vip       CopperKnight12             level 1 -> 2"
    )
    assert payment_line(paid(COPPER, "success", later), None).endswith(
        "crystals_medium $9.99 -> n8n unreachable (the nightly check will catch it)"
    )
    assert payment_line(paid(COPPER, "failed", later), (200, {})).endswith(
        "crystals_medium $9.99 failed -> n8n 200"
    )
    counts = {"sessions": 312, "payments": 9, "level_ups": 2}
    assert summary_line(timedelta(minutes=5, seconds=12), counts) == (
        "live: stopped after 5 min: 312 sessions, 9 payments, 2 level-ups"
    )
    counts = {"sessions": 1234, "payments": 1, "level_ups": 1}
    assert summary_line(timedelta(seconds=20.4), counts) == (
        "live: stopped after 20 s: 1,234 sessions, 1 payment, 1 level-up"
    )


def player_row(**columns) -> dict:
    """A row of the population query: a player and what his rates are made of."""
    row = {
        "id": 1,
        "nickname": "IronWolf3",
        "language": "ru",
        "country": "MD",
        "platform": "android",
        "registered_at": NOW - timedelta(days=90),
        "recent_sessions": 42,
        "sessions": 120,
        "packs": [],
    }
    return {**row, **columns}


def test_usual_rates_come_from_the_players_own_history():
    three_days, six_hours = NOW - timedelta(days=3), NOW - timedelta(hours=6)
    old, young, newest, payer, keen = population(
        [
            player_row(),  # 42 sessions in the last 28 days
            player_row(id=2, registered_at=three_days, recent_sessions=6, sessions=6),
            player_row(id=3, registered_at=six_hours, recent_sessions=2, sessions=2),
            player_row(
                id=4,
                sessions=60,
                packs=["starter_pack", "crystals_small", "crystals_small"],
            ),
            player_row(id=5, sessions=2, packs=["crystals_huge"] * 3),
        ],
        NOW,
    )
    assert (old.sessions_per_day, old.pay_chance, old.packs) == (1.5, 0, ())
    assert young.sessions_per_day == 2  # 6 sessions in the 3 days since registration
    assert newest.sessions_per_day == 2  # registered today: counted as one day
    assert payer.pay_chance == 0.05  # 3 successful payments in 60 sessions
    assert payer.packs == ("starter_pack", "crystals_small", "crystals_small")
    assert keen.pay_chance == 1  # more payments than sessions: every session pays


def test_the_players_of_the_last_7_days_play(
    conn, add_player, add_sessions, add_payment
):
    iron = add_player(
        nickname="IronWolf3", language="ru", country="MD", timezone="Europe/Chisinau"
    )
    add_sessions(iron, NOW - timedelta(days=20), NOW - timedelta(days=6, hours=23))
    gone = add_player(nickname="GrimGear5")
    add_sessions(gone, NOW - timedelta(days=7, minutes=1))  # just over 7 days ago
    copper = add_player(
        nickname="CopperKnight12",
        language="en",
        country="US",
        timezone="America/New_York",
        platform="ios",
    )
    add_sessions(copper, *(NOW - timedelta(days=day) for day in range(1, 11)))
    add_sessions(copper, NOW + timedelta(minutes=1))  # after the moment: not counted
    add_payment(copper, NOW - timedelta(days=5), amount="4.99", pack="crystals_small")
    add_payment(copper, NOW - timedelta(days=3))  # crystals_medium
    add_payment(copper, NOW - timedelta(days=2), status="failed")
    add_payment(copper, NOW - timedelta(days=1), status="refunded")
    players = load_population(conn, NOW)
    assert [(p.id, p.nickname, p.language, p.country, p.platform) for p in players] == [
        (iron, "IronWolf3", "ru", "MD", "android"),
        (copper, "CopperKnight12", "en", "US", "ios"),
    ]
    iron_live, copper_live = players
    assert (iron_live.sessions_per_day, iron_live.pay_chance) == (2 / 28, 0)
    assert copper_live.sessions_per_day == 10 / 28
    assert copper_live.pay_chance == 0.2  # 2 successful payments in 10 sessions
    assert copper_live.packs == ("crystals_small", "crystals_medium")


def test_a_tick_plays_at_the_usual_rate_times_the_speed():
    players = [replace(IRON, id=number) for number in range(1, 1001)]
    rng = random.Random(7)
    # 432 s at 20x are 0.1 of a game day: 1,000 players x 1.5 x 0.1 = 150 expected.
    sessions = tick(players, NOW, 432, 20, rng, set())
    assert 120 < len(sessions) < 180
    assert all(s.started_at == NOW and s.payment is None for s in sessions)
    assert tick(players, NOW, 0, 20, rng, set()) == []
    lengths = sorted(session.duration_s for session in sessions)
    low, high = cfg.SESSION_LIMITS_S
    assert low <= lengths[0] and lengths[-1] <= high
    assert 6 * 60 < lengths[len(lengths) // 2] < 10 * 60  # about 8 min, as in history


def test_a_payer_pays_for_his_packs_at_the_store_price():
    golden = LivePlayer(
        3,
        "GoldenCog7",
        "en",
        "US",
        "ios",
        2.0,
        1.0,
        ("crystals_huge", "crystals_large"),
    )
    brass = LivePlayer(
        4, "BrassDuke", "ru", "KZ", "android", 2.0, 1.0, ("starter_pack",)
    )
    taken = "GPA.1111-2222-3333-44444"
    used = {taken}
    sessions = tick([golden, brass], NOW, 50 * 86400, 1, random.Random(7), used)
    payments = [session.payment for session in sessions]
    assert len(payments) > 150 and None not in payments  # every session pays
    for session in sessions:
        payment = session.payment
        assert payment.pack in session.player.packs
        assert payment.amount_gross == Decimal(cfg.PACKS[payment.pack])
        net = (payment.amount_gross * Decimal("0.85")).quantize(
            Decimal("0.01"), ROUND_HALF_UP
        )
        assert payment.amount_net == net
        if session.player is golden:
            assert payment.store == "app_store"
            assert re.fullmatch(r"2000000\d{9}", payment.transaction_id)
        else:
            assert payment.store == "google_play"
            assert re.fullmatch(r"GPA\.\d{4}-\d{4}-\d{4}-\d{5}", payment.transaction_id)
        assert payment.paid_at == NOW
        if payment.status == "failed":
            assert payment.delivered_at is None
        else:
            assert 1 <= (payment.delivered_at - NOW).total_seconds() <= 5
    ids = [payment.transaction_id for payment in payments]
    assert len(set(ids)) == len(ids) and used == {taken, *ids}
    statuses = Counter(payment.status for payment in payments)
    assert set(statuses) <= set(cfg.PAYMENT_STATUSES)
    assert statuses["success"] > 0.85 * len(payments)


class FakeResponse:
    def __init__(self, status: int, body: bytes):
        self.status, self.body = status, body

    def read(self) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_notify_payment_posts_the_payment_id_with_the_token(monkeypatch):
    sent = []
    answer = {"found": True, "changed": True, "old_level": 3, "new_level": 4}

    def urlopen(request, timeout):
        sent.append(request)
        return FakeResponse(200, json.dumps(answer).encode())

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    assert notify_payment(WEBHOOK, "game-secret", 42) == (200, answer)
    [request] = sent
    assert (request.full_url, request.get_method()) == (WEBHOOK, "POST")
    assert request.get_header("X-game-token") == "game-secret"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"payment_id": 42}


def test_notify_payment_returns_errors_and_none_when_n8n_is_down(monkeypatch):
    def answering(code: int, body: bytes):
        def urlopen(request, timeout):
            raise urllib.error.HTTPError(WEBHOOK, code, "", {}, io.BytesIO(body))

        return urlopen

    not_found = b'{"code":404,"message":"The requested webhook is not registered."}'
    monkeypatch.setattr(live.urllib.request, "urlopen", answering(404, not_found))
    assert notify_payment(WEBHOOK, "game-secret", 42) == (
        404,
        {"code": 404, "message": "The requested webhook is not registered."},
    )
    crashed = answering(500, b"Internal Server Error")  # not JSON
    monkeypatch.setattr(live.urllib.request, "urlopen", crashed)
    assert notify_payment(WEBHOOK, "game-secret", 42) == (500, {})

    def refused(request, timeout):
        raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

    monkeypatch.setattr(live.urllib.request, "urlopen", refused)
    assert notify_payment(WEBHOOK, "game-secret", 42) is None


def test_an_error_answer_cut_off_while_reading_is_still_an_answer(monkeypatch):
    class CutOff(io.BytesIO):  # a real file object whose read breaks off
        def read(self, *size):
            raise ConnectionResetError(54, "Connection reset by peer")

    def urlopen(request, timeout):
        raise urllib.error.HTTPError(WEBHOOK, 502, "Bad Gateway", {}, CutOff())

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    # The run must go on: the status is known, the body is lost.
    assert notify_payment(WEBHOOK, "game-secret", 42) == (502, {})


class FakeTime:
    """A clock that moves only while the run sleeps; Ctrl+C after the last tick."""

    def __init__(self, start: datetime, ticks: int):
        self.moment, self.ticks = start, ticks

    def now(self) -> datetime:
        return self.moment

    def sleep(self, seconds: float) -> None:
        if self.ticks == 0:
            raise KeyboardInterrupt  # what Ctrl+C does while the run waits
        self.ticks -= 1
        self.moment += timedelta(seconds=seconds)


def test_three_ticks_write_report_and_print(
    conn, db_url, add_player, add_sessions, add_payment
):
    iron = add_player(
        nickname="IronWolf3", language="ru", country="MD", timezone="Europe/Chisinau"
    )
    golden = add_player(
        nickname="GoldenCog7",
        language="en",
        country="US",
        timezone="America/New_York",
        platform="ios",
    )
    # Both played once a day for 4 weeks, and GoldenCog7 paid every time.
    for day in range(28):
        moment = NOW - timedelta(days=day, hours=1)
        add_sessions(iron, moment)
        add_sessions(golden, moment)
        add_payment(golden, moment)
    conn.commit()  # the run commits each tick; n8n reads with its own connection
    notified = []
    answers = [(200, {"changed": True, "old_level": 1, "new_level": 2}), None]

    def notify(payment_id: int):
        with psycopg.connect(db_url) as n8n:  # n8n already sees the payment
            found = n8n.execute("SELECT 1 FROM payments WHERE id = %s", (payment_id,))
            assert found.fetchone() == (1,)
        notified.append(payment_id)
        return answers.pop(0) if answers else (200, {"changed": False})

    clock = FakeTime(NOW, ticks=3)
    lines = []
    # At 86,400x each one-second tick is a game day: each player plays about once.
    rng = random.Random(3)
    counts = run(conn, 86400, rng, clock.now, clock.sleep, notify, lines.append)

    header, *events, empty, summary = lines
    assert header == (
        "live: 86400x speed, 2 players who played in the last 7 days, "
        "1 of them payers. Ctrl+C to stop."
    )
    assert sorted({line[:8] for line in events}) == ["10:41:08", "10:41:09", "10:41:10"]
    sessions = conn.execute(
        "SELECT count(*) FROM sessions WHERE started_at > %s", (NOW,)
    ).fetchone()[0]
    payments = conn.execute(
        "SELECT id FROM payments WHERE paid_at > %s ORDER BY id", (NOW,)
    ).fetchall()
    assert [line[10:20] for line in events].count("session   ") == sessions > 0
    assert notified == [payment_id for (payment_id,) in payments]
    payment_lines = [line for line in events if line[10:20] == "payment   "]
    assert len(payment_lines) == len(notified) >= 3
    first, second, *others = payment_lines
    assert first.endswith("GoldenCog7 (en, US)        crystals_medium $9.99 -> n8n 200")
    vip = events[events.index(first) + 1]
    assert vip == first[:8] + "  vip       GoldenCog7                 level 1 -> 2"
    assert second.endswith(" -> n8n unreachable (the nightly check will catch it)")
    assert all(line.endswith(" -> n8n 200") for line in others)  # the run went on
    assert counts == {"sessions": sessions, "payments": len(notified), "level_ups": 1}
    assert (empty, summary) == (
        "",
        f"live: stopped after 3 s: {sessions} sessions, "
        f"{len(notified)} payments, 1 level-up",
    )


def test_a_long_pause_is_not_played_back(conn, add_player, add_sessions):
    # 10 players who played once a day for 4 weeks: a usual day each.
    for number in range(10):
        player = add_player(nickname=f"SteadyGear{number}")
        add_sessions(player, *(NOW - timedelta(days=day, hours=1) for day in range(28)))
    conn.commit()

    class SleepingLaptop(FakeTime):
        def sleep(self, seconds: float) -> None:
            if self.ticks == 0:
                raise KeyboardInterrupt
            self.ticks -= 1
            self.moment += timedelta(hours=8)  # the laptop slept during this tick

    clock = SleepingLaptop(NOW, ticks=1)
    counts = run(
        conn, 20, random.Random(5), clock.now, clock.sleep, lambda _: None, [].append
    )
    # Played back, 8 hours at 20x would be 6.7 game days: about 67 sessions.
    # At most MAX_TICK_S of real time is played: 200 game seconds, about none.
    assert counts["sessions"] <= 2


def test_without_recent_players_there_is_nothing_to_play(
    conn, add_player, add_sessions
):
    add_sessions(add_player(), NOW - timedelta(days=8))
    clock = FakeTime(NOW, ticks=1)
    lines = []
    with pytest.raises(SystemExit) as stop:
        run(conn, 20, random.Random(1), clock.now, clock.sleep, None, lines.append)
    assert stop.value.code == (
        "No player has played in the last 7 days: run make backfill first."
    )
    assert lines == []


@pytest.mark.parametrize("token", [None, "replace-with-a-random-string"])
def test_live_needs_the_webhook_token(monkeypatch, token):
    # Nothing must reach a real database if the check is missing: this port is closed.
    monkeypatch.setenv("GAME_DATABASE_URL", "postgresql://nobody@127.0.0.1:9/nowhere")
    if token is None:
        monkeypatch.delenv("GAME_WEBHOOK_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GAME_WEBHOOK_TOKEN", token)
    with pytest.raises(SystemExit) as stop:
        main([])
    assert stop.value.code == "Set GAME_WEBHOOK_TOKEN in .env first (see .env.example)."


def test_speed_is_a_whole_number_of_1_or_more(monkeypatch, capsys):
    monkeypatch.setenv("GAME_DATABASE_URL", "postgresql://nobody@127.0.0.1:9/nowhere")
    monkeypatch.setenv("GAME_WEBHOOK_TOKEN", "game-secret")
    with pytest.raises(SystemExit) as stop:
        main(["--speed", "0"])
    assert stop.value.code == 2
    assert "argument --speed: must be a whole number of 1 or more" in (
        capsys.readouterr().err
    )
