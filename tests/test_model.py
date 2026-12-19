import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest

from simulator import config as cfg
from simulator.model import generate_history

END = date(2026, 12, 18)


@pytest.fixture(scope="module")
def history():
    return generate_history(end_date=END, seed=42)


def retention(history, n: int) -> float:
    days_played = defaultdict(set)
    for session in history.sessions:
        days_played[session.player_id].add(session.started_at.date())
    cohort = [
        p
        for p in history.players
        if p.registered_at.date() + timedelta(days=n) <= history.end_date
    ]
    returned = sum(
        1
        for p in cohort
        if p.registered_at.date() + timedelta(days=n) in days_played[p.id]
    )
    return returned / len(cohort)


def test_same_seed_gives_same_history():
    a = generate_history(end_date=END, days=10, target_players=300, seed=7)
    b = generate_history(end_date=END, days=10, target_players=300, seed=7)
    assert len(a.players) == len(b.players)
    assert a.players[0] == b.players[0]
    assert len(a.sessions) == len(b.sessions)
    assert a.payments == b.payments


def test_history_covers_requested_days(history):
    assert history.start_date == END - timedelta(days=cfg.HISTORY_DAYS - 1)
    assert min(p.registered_at.date() for p in history.players) >= history.start_date
    assert max(s.started_at.date() for s in history.sessions) <= END


def test_player_count_is_close_to_target(history):
    assert abs(len(history.players) - cfg.TARGET_PLAYERS) / cfg.TARGET_PLAYERS < 0.05


def test_kingdoms_fill_one_after_another(history):
    counts = Counter(p.kingdom_id for p in history.players)
    assert len(history.kingdoms) == 3
    *full, last = history.kingdoms
    for kingdom in full:
        assert kingdom.status == "full"
        assert counts[kingdom.id] == cfg.KINGDOM_CAPACITY
    assert last.status == "open"
    assert 0.60 <= counts[last.id] / cfg.KINGDOM_CAPACITY <= 0.90


def test_retention_looks_like_a_mobile_game(history):
    assert 0.25 <= retention(history, 1) <= 0.40
    assert 0.09 <= retention(history, 7) <= 0.20
    assert 0.03 <= retention(history, 30) <= 0.09


def test_about_four_percent_of_players_pay(history):
    payers = {payment.player_id for payment in history.payments}
    assert 0.03 <= len(payers) / len(history.players) <= 0.055


def test_payments_are_consistent(history):
    players = {p.id: p for p in history.players}
    transaction_ids = [p.transaction_id for p in history.payments]
    assert len(transaction_ids) == len(set(transaction_ids))
    net_share = Decimal(1) - Decimal(str(cfg.STORE_COMMISSION))
    for payment in history.payments:
        player = players[payment.player_id]
        assert payment.store == (
            "app_store" if player.platform == "ios" else "google_play"
        )
        assert payment.amount_gross == Decimal(cfg.PACKS[payment.pack])
        assert payment.amount_net == (payment.amount_gross * net_share).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if payment.store == "app_store":
            assert re.fullmatch(r"2000000\d{9}", payment.transaction_id)
        else:
            assert re.fullmatch(r"GPA\.\d{4}-\d{4}-\d{4}-\d{5}", payment.transaction_id)
        if payment.status == "failed":
            assert payment.delivered_at is None


def test_some_successful_payments_were_not_delivered(history):
    success = [p for p in history.payments if p.status == "success"]
    undelivered = [p for p in success if p.delivered_at is None]
    assert 0 < len(undelivered) / len(success) < 0.02


def test_player_attributes_are_consistent(history):
    for player in history.players:
        assert player.timezone == cfg.TIMEZONES[player.country]
        assert player.country in cfg.COUNTRIES[player.language]
        assert (player.source == "ads") == (player.ad_campaign is not None)
        assert (player.source == "partner") == (player.partner_code is not None)


def test_first_session_is_the_registration_moment(history):
    first = {}
    for session in history.sessions:
        if (
            session.player_id not in first
            or session.started_at < first[session.player_id]
        ):
            first[session.player_id] = session.started_at
    for player in history.players:
        assert first[player.id] == player.registered_at


def test_tutorial_funnel_drops_off(history):
    completed = {
        e.player_id for e in history.events if e.event_type == "tutorial_completed"
    }
    assert 0.55 <= len(completed) / len(history.players) <= 0.75
